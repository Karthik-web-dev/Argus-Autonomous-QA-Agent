"""Budget manager and credential isolation (D-08).

Two complementary safety controls for autonomous QA runs:

1. **BudgetManager**: Enforces per-run limits across browser steps, LLM calls,
   token spend, estimated dollar cost (``USD``), and wall-clock duration, while
   tracking live per-model token and rolling 60-second RPM/TPM telemetry. When a
   limit is hit, the kill switch emits a validated ``budget_update`` event and
   raises :class:`BudgetKillSwitch` (subclass of :class:`BudgetExceeded`) so the
   supervisor can stop cleanly with partial results.

2. **CredentialStore**: Keeps secrets (passwords, API keys, tokens) isolated
   from LLM prompts, model cassettes, logs, and event streams. Prompts and
   steps reference symbolic placeholders (``{{secret:<name>}}`` or
   ``{{credential:<name>}}``) that Playwright resolves only at the final
   ``fill``/``type_text`` sink.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal
from uuid import uuid4

from argus_contracts.artifacts import RunArtifactLayout
from argus_contracts.models import RunEvent

from argus.interfaces import EventBus
from argus.models import BudgetExceeded, ModelRoute, ModelSettings

logger = logging.getLogger("argus.safety.budget")

BudgetLimitKind = Literal["steps", "calls", "tokens", "dollars", "wall_time"]

SECRET_PLACEHOLDER_RE = re.compile(
    r"\{\{\s*(?:secret|credential)\s*:\s*([A-Za-z0-9_.-]+)\s*\}\}"
)


class CredentialLeakError(RuntimeError):
    """Raised when a plaintext secret is detected inside LLM prompt context."""

    def __init__(self, secret_names: Iterable[str], *, context: str = "LLM prompt") -> None:
        names = ", ".join(sorted(set(secret_names)))
        super().__init__(f"Credential isolation violation ({context}): exposed secret(s): {names}")
        self.secret_names = tuple(sorted(set(secret_names)))
        self.context = context


class BudgetKillSwitch(BudgetExceeded):
    """Raised when a run hits any configured D-08 budget limit."""

    def __init__(
        self,
        *,
        limit: BudgetLimitKind,
        reason: str,
        snapshot: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(reason)
        self.limit: BudgetLimitKind = limit
        self.reason = reason
        self.snapshot = snapshot or {}


def placeholder_for(name: str) -> str:
    """Return the safe placeholder token for credential ``name``."""
    clean = name.strip()
    if not clean or not re.fullmatch(r"[A-Za-z0-9_.-]+", clean):
        raise ValueError(f"Invalid credential name: {name!r}")
    return f"{{{{secret:{clean}}}}}"


class CredentialStore:
    """Isolated store mapping symbolic credential names to raw secret strings."""

    def __init__(self, secrets: Mapping[str, str] | None = None) -> None:
        self._secrets: dict[str, str] = {}
        self._lock = threading.Lock()
        if secrets:
            for key, value in secrets.items():
                self.set(key, value)

    @classmethod
    def from_env(cls) -> CredentialStore:
        """Load credentials from ``ARGUS_CREDENTIAL_<NAME>`` and ``ARGUS_CREDENTIALS_JSON``."""
        secrets: dict[str, str] = {}
        raw_json = os.getenv("ARGUS_CREDENTIALS_JSON", "").strip()
        if raw_json:
            parsed = json.loads(raw_json)
            if not isinstance(parsed, Mapping):
                raise ValueError("ARGUS_CREDENTIALS_JSON must decode to a JSON object")
            for key, value in parsed.items():
                if isinstance(value, str) and value:
                    secrets[str(key)] = value
        prefix = "ARGUS_CREDENTIAL_"
        for env_key, env_value in os.environ.items():
            if env_key.startswith(prefix) and env_value:
                name = env_key[len(prefix) :].strip().lower()
                if name:
                    secrets[name] = env_value
        return cls(secrets)

    def set(self, name: str, secret: str) -> None:
        clean = name.strip()
        if not clean or not re.fullmatch(r"[A-Za-z0-9_.-]+", clean):
            raise ValueError(f"Invalid credential name: {name!r}")
        if not isinstance(secret, str) or not secret:
            raise ValueError(f"Secret value for {clean!r} must be a non-empty string")
        with self._lock:
            self._secrets[clean] = secret

    def has(self, name: str) -> bool:
        with self._lock:
            return name.strip() in self._secrets

    def names(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(sorted(self._secrets))

    def values(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(self._secrets.values())

    def _snapshot_items(self) -> list[tuple[str, str]]:
        with self._lock:
            # Longest secret first prevents partial masking when one secret embeds another.
            return sorted(self._secrets.items(), key=lambda item: len(item[1]), reverse=True)

    @staticmethod
    def has_placeholder(value: str | None) -> bool:
        return bool(value and SECRET_PLACEHOLDER_RE.search(value))

    def resolve_for_fill(self, value: str | None) -> str:
        """Expand ``{{secret:<name>}}`` placeholders for Playwright ``fill`` only."""
        raw = value or ""
        if not SECRET_PLACEHOLDER_RE.search(raw):
            return raw

        def replace(match: re.Match[str]) -> str:
            name = match.group(1)
            with self._lock:
                secret = self._secrets.get(name)
                if secret is None:
                    secret = self._secrets.get(name.lower())
            if secret is None:
                raise KeyError(f"Unknown credential placeholder: {name!r}")
            return secret

        return SECRET_PLACEHOLDER_RE.sub(replace, raw)

    def contains_secret(self, text: str) -> str | None:
        if not text:
            return None
        for name, secret in self._snapshot_items():
            if secret in text:
                return name
        return None

    def find_exposed_secrets(self, payload: Any) -> list[str]:
        """Return names of any registered secrets found inside nested text/JSON structures."""
        items = self._snapshot_items()
        if not items:
            return []
        found: set[str] = set()
        stack: list[Any] = [payload]
        seen_ids: set[int] = set()
        while stack:
            current = stack.pop()
            if current is None:
                continue
            if isinstance(current, str):
                for name, secret in items:
                    if secret in current:
                        found.add(name)
                continue
            if isinstance(current, (int, float, bool)):
                continue
            obj_id = id(current)
            if obj_id in seen_ids:
                continue
            seen_ids.add(obj_id)
            if isinstance(current, Mapping):
                stack.extend(current.values())
                stack.extend(k for k in current if isinstance(k, str))
            elif isinstance(current, (list, tuple, set, frozenset)):
                stack.extend(current)
            elif hasattr(current, "model_dump"):
                stack.append(current.model_dump(mode="python"))
        return sorted(found)

    def assert_no_secrets(self, payload: Any, *, context: str = "LLM prompt") -> None:
        """Raise :class:`CredentialLeakError` if any plaintext secret appears in ``payload``."""
        exposed = self.find_exposed_secrets(payload)
        if exposed:
            raise CredentialLeakError(exposed, context=context)

    def redact(self, text: str) -> str:
        """Replace literal secret values in logs/events/evidence with redacted markers."""
        masked = text
        for name, secret in self._snapshot_items():
            if secret in masked:
                masked = masked.replace(secret, f"***REDACTED:{name}***")
        return masked

    def redact_structure(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.redact(value)
        if isinstance(value, Mapping):
            return {k: self.redact_structure(v) for k, v in value.items()}
        if isinstance(value, list):
            return [self.redact_structure(item) for item in value]
        if isinstance(value, tuple):
            return tuple(self.redact_structure(item) for item in value)
        return value


@dataclass(frozen=True)
class ModelPricing:
    """USD price per 1M tokens for input (prompt) and output (completion)."""

    input_per_million: float
    output_per_million: float


# Approximate published list prices ($ / 1M tokens) for common Argus model routes.
DEFAULT_MODEL_PRICING: tuple[tuple[str, ModelPricing], ...] = (
    ("llama-3.1-8b-instant", ModelPricing(0.05, 0.08)),
    ("llama-3.3-70b-versatile", ModelPricing(0.59, 0.79)),
    ("meta-llama/llama-3.3-70b", ModelPricing(0.12, 0.30)),
    ("gpt-4o-mini", ModelPricing(0.15, 0.60)),
    ("gpt-4o", ModelPricing(2.50, 10.00)),
    ("claude-3-5-sonnet", ModelPricing(3.00, 15.00)),
    ("claude-3.5-sonnet", ModelPricing(3.00, 15.00)),
    ("gemini-2.0-flash", ModelPricing(0.10, 0.40)),
    ("gemini-2.5-flash", ModelPricing(0.15, 0.60)),
    ("deepseek", ModelPricing(0.27, 1.10)),
    ("qwen", ModelPricing(0.20, 0.60)),
)
FALLBACK_PRICING = ModelPricing(0.50, 1.50)


def _pricing_from_env() -> dict[str, ModelPricing]:
    raw = os.getenv("ARGUS_MODEL_PRICING_JSON", "").strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        logger.warning("Ignoring invalid ARGUS_MODEL_PRICING_JSON")
        return {}
    custom: dict[str, ModelPricing] = {}
    if isinstance(parsed, Mapping):
        for model_key, prices in parsed.items():
            if isinstance(prices, Mapping):
                custom[str(model_key).lower()] = ModelPricing(
                    float(prices.get("input_per_million", 0.5)),
                    float(prices.get("output_per_million", 1.5)),
                )
    return custom


def resolve_model_pricing(
    model: str,
    *,
    custom_pricing: Mapping[str, ModelPricing] | None = None,
) -> ModelPricing:
    lowered = model.strip().lower()
    if lowered.endswith(":free"):
        return ModelPricing(0.0, 0.0)
    merged = _pricing_from_env()
    if custom_pricing:
        merged.update({k.lower(): v for k, v in custom_pricing.items()})
    if lowered in merged:
        return merged[lowered]
    for prefix, pricing in merged.items():
        if prefix in lowered:
            return pricing
    for prefix, pricing in DEFAULT_MODEL_PRICING:
        if prefix in lowered:
            return pricing
    return FALLBACK_PRICING


def estimate_cost_usd(
    model: str,
    *,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    total_tokens: int = 0,
    reported_cost: float | None = None,
    custom_pricing: Mapping[str, ModelPricing] | None = None,
) -> float:
    """Calculate estimated USD spend from actual split usage or provider-reported cost."""
    if reported_cost is not None:
        return max(0.0, float(reported_cost))
    pricing = resolve_model_pricing(model, custom_pricing=custom_pricing)
    if prompt_tokens > 0 or completion_tokens > 0:
        cost = (
            max(0, prompt_tokens) * pricing.input_per_million
            + max(0, completion_tokens) * pricing.output_per_million
        ) / 1_000_000.0
        return round(cost, 8)
    blended = (pricing.input_per_million + pricing.output_per_million) / 2.0
    return round(max(0, total_tokens) * blended / 1_000_000.0, 8)


@dataclass(frozen=True)
class BudgetPolicy:
    """Per-run safety limits covering steps, calls, tokens, dollars, and wall time."""

    max_steps: int = 1500  # a full run uses ~500 browser steps; this stops a runaway loop
    max_calls: int = 100
    max_tokens: int = 100_000
    max_dollars: float = 2.0
    max_wall_seconds: float = 900.0

    def __post_init__(self) -> None:
        if self.max_steps < 1:
            raise ValueError("max_steps must be >= 1")
        if self.max_calls < 1:
            raise ValueError("max_calls must be >= 1")
        if self.max_tokens < 1:
            raise ValueError("max_tokens must be >= 1")
        if self.max_dollars <= 0:
            raise ValueError("max_dollars must be > 0")
        if self.max_wall_seconds <= 0:
            raise ValueError("max_wall_seconds must be > 0")

    @classmethod
    def from_env(cls, model_settings: ModelSettings | None = None) -> BudgetPolicy:
        ms = model_settings or ModelSettings.from_env()
        return cls(
            max_steps=int(os.getenv("ARGUS_BUDGET_MAX_STEPS", "1500")),
            max_calls=ms.max_calls_per_run,
            max_tokens=ms.max_tokens_per_run,
            max_dollars=float(os.getenv("ARGUS_BUDGET_MAX_DOLLARS", "2.0")),
            max_wall_seconds=float(os.getenv("ARGUS_BUDGET_MAX_WALL_SECONDS", "900.0")),
        )


@dataclass
class _ModelTelemetryState:
    model: str
    provider: str
    tier: str
    rpm_limit: int
    calls: int = 0
    tokens_used: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    estimated_cost_usd: float = 0.0
    request_timestamps: deque[float] = field(default_factory=deque)
    token_samples: deque[tuple[float, int]] = field(default_factory=deque)

    def prune(self, now: float) -> None:
        cutoff = now - 60.0
        while self.request_timestamps and self.request_timestamps[0] <= cutoff:
            self.request_timestamps.popleft()
        while self.token_samples and self.token_samples[0][0] <= cutoff:
            self.token_samples.popleft()

    def to_payload(self, now: float) -> dict[str, Any]:
        self.prune(now)
        rpm_used = len(self.request_timestamps)
        rpm_remaining = max(0, self.rpm_limit - rpm_used)
        pct = round((rpm_remaining / self.rpm_limit) * 100.0, 1) if self.rpm_limit > 0 else 0.0
        tpm_used = sum(tokens for _, tokens in self.token_samples)
        return {
            "model": self.model,
            "provider": self.provider,
            "tier": self.tier,
            "calls": self.calls,
            "tokens_used": self.tokens_used,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "rpm_used": rpm_used,
            "rpm_limit": self.rpm_limit,
            "rpm_remaining": rpm_remaining,
            "rpm_remaining_pct": pct,
            "tpm_used": tpm_used,
            "estimated_cost_usd": round(self.estimated_cost_usd, 6),
        }


def configured_model_specs(model_settings: ModelSettings | None = None) -> list[dict[str, Any]]:
    """Return all configured non-empty model routes initialized to 0 tokens & 100% RPM left."""
    ms = model_settings or ModelSettings.from_env()
    specs: dict[tuple[str, str], dict[str, Any]] = {}
    for tier in ("cheap", "strong", "strong_alt", "vlm"):
        for route in ms.pool(tier):  # type: ignore[arg-type]
            if not route.model:
                continue
            key = (route.provider, route.model)
            if key not in specs:
                specs[key] = {
                    "model": route.model,
                    "provider": route.provider,
                    "tier": tier,
                    "tiers": [tier],
                    "calls": 0,
                    "tokens_used": 0,
                    "prompt_tokens": 0,
                    "completion_tokens": 0,
                    "rpm_used": 0,
                    "rpm_limit": ms.requests_per_minute,
                    "rpm_remaining": ms.requests_per_minute,
                    "rpm_remaining_pct": 100.0,
                    "tpm_used": 0,
                    "estimated_cost_usd": 0.0,
                }
            elif tier not in specs[key]["tiers"]:
                specs[key]["tiers"].append(tier)
    return list(specs.values())


class BudgetManager:
    """Thread-safe per-run budget enforcer, real-time model telemetry tracker, and kill switch."""

    def __init__(
        self,
        *,
        run_id: str,
        policy: BudgetPolicy | None = None,
        event_bus: EventBus | None = None,
        layout: RunArtifactLayout | None = None,
        clock: Callable[[], float] | None = None,
        custom_pricing: Mapping[str, ModelPricing] | None = None,
        default_rpm_limit: int = 60,
    ) -> None:
        self.run_id = run_id
        self.policy = policy or BudgetPolicy.from_env()
        self.event_bus = event_bus
        self.layout = layout
        self._clock = clock or time.monotonic
        self._custom_pricing = custom_pricing
        self._default_rpm_limit = max(1, default_rpm_limit)
        self._started_at = self._clock()
        self._lock = threading.Lock()

        self.steps_used = 0
        self.calls_used = 0
        self.tokens_used = 0
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self.dollars_used = 0.0

        self.killed = False
        self.limit_hit: BudgetLimitKind | None = None
        self.kill_reason: str | None = None
        self._kill_event_emitted = False
        self._models: dict[tuple[str, str], _ModelTelemetryState] = {}

    def seed_models(self, routes: Iterable[tuple[ModelRoute, str, int]] | None = None) -> None:
        """Initialize model entries at 0 tokens and 100% RPM left before the first LLM call."""
        if routes is None:
            specs = configured_model_specs()
            with self._lock:
                for spec in specs:
                    key = (spec["provider"], spec["model"])
                    self._models.setdefault(
                        key,
                        _ModelTelemetryState(
                            model=spec["model"],
                            provider=spec["provider"],
                            tier=spec["tier"],
                            rpm_limit=int(spec["rpm_limit"]),
                        ),
                    )
            return

        with self._lock:
            for route, tier, rpm_limit in routes:
                if not route.model:
                    continue
                key = (route.provider, route.model)
                self._models.setdefault(
                    key,
                    _ModelTelemetryState(
                        model=route.model,
                        provider=route.provider,
                        tier=tier,
                        rpm_limit=max(1, rpm_limit),
                    ),
                )

    def _model_entry_locked(
        self,
        *,
        provider: str,
        model: str,
        tier: str,
        rpm_limit: int | None,
    ) -> _ModelTelemetryState:
        key = (provider or "model", model or tier or "default")
        entry = self._models.get(key)
        if entry is None:
            entry = _ModelTelemetryState(
                model=key[1],
                provider=key[0],
                tier=tier,
                rpm_limit=max(1, rpm_limit or self._default_rpm_limit),
            )
            self._models[key] = entry
        elif rpm_limit and rpm_limit > 0:
            entry.rpm_limit = rpm_limit
        return entry

    def _snapshot_locked(self, now: float, *, phase: str = "budget") -> dict[str, Any]:
        elapsed = max(0.0, now - self._started_at)
        models = [state.to_payload(now) for state in self._models.values()]
        return {
            "phase": phase,
            "steps_used": self.steps_used,
            "steps_remaining": max(0, self.policy.max_steps - self.steps_used),
            "max_steps": self.policy.max_steps,
            "calls_used": self.calls_used,
            "calls_remaining": max(0, self.policy.max_calls - self.calls_used),
            "max_calls": self.policy.max_calls,
            "tokens_used": self.tokens_used,
            "tokens_remaining": max(0, self.policy.max_tokens - self.tokens_used),
            "max_tokens": self.policy.max_tokens,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "estimated_cost_usd": round(self.dollars_used, 6),
            "max_dollars": self.policy.max_dollars,
            "elapsed_seconds": round(elapsed, 3),
            "max_wall_seconds": self.policy.max_wall_seconds,
            "killed": self.killed,
            "limit_hit": self.limit_hit,
            "reason": self.kill_reason,
            "models": models,
        }

    def snapshot(self, *, phase: str = "budget") -> dict[str, Any]:
        with self._lock:
            return self._snapshot_locked(self._clock(), phase=phase)

    def _emit_payload(self, payload: dict[str, Any]) -> RunEvent | None:
        if self.event_bus is None and self.layout is None:
            return None
        event = RunEvent(
            id=uuid4().hex,
            run_id=self.run_id,
            agent="supervisor",
            correlation_id=self.run_id,
            type="budget_update",
            payload=payload,
        )
        if self.event_bus is not None:
            self.event_bus.emit(event)
        elif self.layout is not None:
            self.layout.append_event(event)
        return event

    def emit_update(self, *, phase: str = "budget") -> dict[str, Any]:
        snap = self.snapshot(phase=phase)
        self._emit_payload(snap)
        return snap

    def _trip_locked(
        self,
        *,
        now: float,
        limit: BudgetLimitKind,
        reason: str,
        phase: str,
    ) -> dict[str, Any]:
        if not self.killed:
            self.killed = True
            self.limit_hit = limit
            self.kill_reason = reason
        snap = self._snapshot_locked(now, phase=phase)
        should_emit = not self._kill_event_emitted
        self._kill_event_emitted = True
        return {"snapshot": snap, "should_emit": should_emit}

    def _check_limits_locked(self, now: float) -> tuple[BudgetLimitKind, str] | None:
        if self.killed and self.limit_hit and self.kill_reason:
            return self.limit_hit, self.kill_reason
        elapsed = max(0.0, now - self._started_at)
        if elapsed >= self.policy.max_wall_seconds:
            return (
                "wall_time",
                (
                    f"Run {self.run_id!r} exceeded the {self.policy.max_wall_seconds:g}s wall-time budget "
                    f"({elapsed:.1f}s elapsed)."
                ),
            )
        if self.steps_used > self.policy.max_steps:
            return (
                "steps",
                f"Run {self.run_id!r} exceeded the {self.policy.max_steps}-step budget.",
            )
        if self.calls_used > self.policy.max_calls:
            return (
                "calls",
                f"Run {self.run_id!r} exceeded the {self.policy.max_calls}-call model budget.",
            )
        if self.tokens_used > self.policy.max_tokens:
            return (
                "tokens",
                f"Run {self.run_id!r} exceeded the {self.policy.max_tokens}-token budget.",
            )
        if self.dollars_used > self.policy.max_dollars:
            return (
                "dollars",
                (
                    f"Run {self.run_id!r} exceeded the ${self.policy.max_dollars:.4f} spend budget "
                    f"(${self.dollars_used:.4f} spent)."
                ),
            )
        return None

    def check(self, *, phase: str = "supervisor") -> dict[str, Any]:
        """Raise :class:`BudgetKillSwitch` and emit ``budget_update`` if any limit was reached."""
        trip_data: dict[str, Any] | None = None
        with self._lock:
            now = self._clock()
            breach = self._check_limits_locked(now)
            if breach is not None:
                trip_data = self._trip_locked(now=now, limit=breach[0], reason=breach[1], phase=phase)
            else:
                snap = self._snapshot_locked(now, phase=phase)
        if trip_data is not None:
            if trip_data["should_emit"]:
                self._emit_payload(trip_data["snapshot"])
            raise BudgetKillSwitch(
                limit=trip_data["snapshot"]["limit_hit"],
                reason=trip_data["snapshot"]["reason"],
                snapshot=trip_data["snapshot"],
            )
        return snap

    def record_step(self, count: int = 1, *, phase: str = "step", emit: bool = False) -> dict[str, Any]:
        """Increment browser/execution steps and enforce wall-time and step caps."""
        if count < 0:
            raise ValueError("step count cannot be negative")
        trip_data: dict[str, Any] | None = None
        with self._lock:
            now = self._clock()
            breach = self._check_limits_locked(now)
            if breach is None and self.steps_used + count > self.policy.max_steps:
                breach = (
                    "steps",
                    f"Run {self.run_id!r} exceeded the {self.policy.max_steps}-step budget.",
                )
            if breach is not None:
                trip_data = self._trip_locked(now=now, limit=breach[0], reason=breach[1], phase=phase)
            else:
                self.steps_used += count
                snap = self._snapshot_locked(now, phase=phase)
        if trip_data is not None:
            if trip_data["should_emit"]:
                self._emit_payload(trip_data["snapshot"])
            raise BudgetKillSwitch(
                limit=trip_data["snapshot"]["limit_hit"],
                reason=trip_data["snapshot"]["reason"],
                snapshot=trip_data["snapshot"],
            )
        if emit:
            self._emit_payload(snap)
        return snap

    def reserve_llm_call(
        self,
        *,
        model: str,
        provider: str = "",
        tier: str = "",
        rpm_limit: int | None = None,
        reserved_tokens: int = 0,
        phase: str = "llm",
    ) -> dict[str, Any]:
        """Reserve an LLM call before sending a provider request."""
        trip_data: dict[str, Any] | None = None
        with self._lock:
            now = self._clock()
            breach = self._check_limits_locked(now)
            if breach is None and self.calls_used + 1 > self.policy.max_calls:
                breach = (
                    "calls",
                    f"Run {self.run_id!r} exceeded the {self.policy.max_calls}-call model budget.",
                )
            elif breach is None and reserved_tokens > 0 and self.tokens_used + reserved_tokens > self.policy.max_tokens:
                breach = (
                    "tokens",
                    f"Run {self.run_id!r} would exceed the {self.policy.max_tokens}-token budget.",
                )
            if breach is not None:
                trip_data = self._trip_locked(now=now, limit=breach[0], reason=breach[1], phase=phase)
            else:
                self.calls_used += 1
                self.tokens_used += max(0, reserved_tokens)
                entry = self._model_entry_locked(
                    provider=provider, model=model, tier=tier, rpm_limit=rpm_limit,
                )
                entry.calls += 1
                entry.request_timestamps.append(now)
                snap = self._snapshot_locked(now, phase=phase)
        if trip_data is not None:
            if trip_data["should_emit"]:
                self._emit_payload(trip_data["snapshot"])
            raise BudgetKillSwitch(
                limit=trip_data["snapshot"]["limit_hit"],
                reason=trip_data["snapshot"]["reason"],
                snapshot=trip_data["snapshot"],
            )
        return snap

    def record_llm_usage(
        self,
        *,
        model: str,
        provider: str = "",
        tier: str = "",
        rpm_limit: int | None = None,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        total_tokens: int | None = None,
        reported_cost: float | None = None,
        reserved_tokens: int = 0,
        count_call: bool = False,
        phase: str = "llm",
        emit: bool = True,
    ) -> dict[str, Any]:
        """Reconcile actual tokens/cost after a provider response and emit ``budget_update``."""
        actual_total = (
            max(0, total_tokens)
            if total_tokens is not None
            else max(0, prompt_tokens) + max(0, completion_tokens)
        )
        cost_usd = estimate_cost_usd(
            model,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=actual_total,
            reported_cost=reported_cost,
            custom_pricing=self._custom_pricing,
        )

        trip_data: dict[str, Any] | None = None
        with self._lock:
            now = self._clock()
            if count_call:
                self.calls_used += 1
            self.tokens_used = max(0, self.tokens_used - max(0, reserved_tokens)) + actual_total
            self.prompt_tokens += max(0, prompt_tokens)
            self.completion_tokens += max(0, completion_tokens)
            self.dollars_used = round(self.dollars_used + cost_usd, 8)

            entry = self._model_entry_locked(
                provider=provider, model=model, tier=tier, rpm_limit=rpm_limit,
            )
            if count_call:
                entry.calls += 1
                entry.request_timestamps.append(now)
            entry.tokens_used += actual_total
            entry.prompt_tokens += max(0, prompt_tokens)
            entry.completion_tokens += max(0, completion_tokens)
            entry.estimated_cost_usd = round(entry.estimated_cost_usd + cost_usd, 8)
            if actual_total > 0:
                entry.token_samples.append((now, actual_total))

            breach = self._check_limits_locked(now)
            if breach is not None:
                trip_data = self._trip_locked(now=now, limit=breach[0], reason=breach[1], phase=phase)
            else:
                snap = self._snapshot_locked(now, phase=phase)

        if trip_data is not None:
            if trip_data["should_emit"]:
                self._emit_payload(trip_data["snapshot"])
            raise BudgetKillSwitch(
                limit=trip_data["snapshot"]["limit_hit"],
                reason=trip_data["snapshot"]["reason"],
                snapshot=trip_data["snapshot"],
            )
        if emit:
            self._emit_payload(snap)
        return snap


# ------------------------------------------------------------------- per-run registries

_RUN_BUDGETS: dict[str, BudgetManager] = {}
_RUN_CREDENTIALS: dict[str, CredentialStore] = {}
_REGISTRY_LOCK = threading.Lock()
_MAX_TRACKED = 256


def register_run_budget(run_id: str, manager: BudgetManager) -> BudgetManager:
    with _REGISTRY_LOCK:
        if len(_RUN_BUDGETS) >= _MAX_TRACKED:
            _RUN_BUDGETS.pop(next(iter(_RUN_BUDGETS)))
        _RUN_BUDGETS[run_id] = manager
        return manager


def get_run_budget(run_id: str) -> BudgetManager | None:
    with _REGISTRY_LOCK:
        return _RUN_BUDGETS.get(run_id)


def release_run_budget(run_id: str) -> None:
    with _REGISTRY_LOCK:
        _RUN_BUDGETS.pop(run_id, None)


def register_run_credentials(run_id: str, store: CredentialStore) -> CredentialStore:
    with _REGISTRY_LOCK:
        if len(_RUN_CREDENTIALS) >= _MAX_TRACKED:
            _RUN_CREDENTIALS.pop(next(iter(_RUN_CREDENTIALS)))
        _RUN_CREDENTIALS[run_id] = store
        return store


def get_run_credentials(run_id: str) -> CredentialStore | None:
    with _REGISTRY_LOCK:
        return _RUN_CREDENTIALS.get(run_id)


def release_run_credentials(run_id: str) -> None:
    with _REGISTRY_LOCK:
        _RUN_CREDENTIALS.pop(run_id, None)


__all__ = [
    "DEFAULT_MODEL_PRICING",
    "SECRET_PLACEHOLDER_RE",
    "BudgetKillSwitch",
    "BudgetLimitKind",
    "BudgetManager",
    "BudgetPolicy",
    "CredentialLeakError",
    "CredentialStore",
    "ModelPricing",
    "configured_model_specs",
    "estimate_cost_usd",
    "get_run_budget",
    "get_run_credentials",
    "placeholder_for",
    "register_run_budget",
    "register_run_credentials",
    "release_run_budget",
    "release_run_credentials",
    "resolve_model_pricing",
]
