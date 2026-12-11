"""Single gateway for structured LLM/VLM calls.

Providers are OpenAI-compatible HTTP endpoints configured by tier. Application
roles depend on :class:`ModelGateway`, never on a provider SDK. Cassette replay
is deterministic and makes tests/demo runs independent of network access.
"""
from __future__ import annotations

import asyncio
import contextvars
import hashlib
import json
import logging
import os
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol
from uuid import uuid4

import httpx

try:
    from jsonschema import Draft202012Validator
except ImportError:  # pragma: no cover - surfaced when schema validation is used
    Draft202012Validator = None  # type: ignore[assignment,misc]

if TYPE_CHECKING:
    from argus.recorded.tape import CallUsage, Tape

ModelTier = Literal["cheap", "strong", "strong_alt", "vlm"]
Prompt = str | list[dict[str, Any]]
TIERS: tuple[ModelTier, ...] = ("cheap", "strong", "strong_alt", "vlm")


class BudgetExceeded(RuntimeError):
    """A run attempted to exceed its configured model-call or token budget."""


class MalformedModelResponse(ValueError):
    """Provider output could not be decoded or did not satisfy its schema."""


class TruncatedModelResponse(MalformedModelResponse):
    """The provider stopped at max_tokens (finish_reason "length") before the JSON was complete.

    Reasoning models spend output tokens thinking before they answer, so this is a
    budget problem, not a format one: the retry gets more tokens instead of the same.
    """


class ModelConfigurationError(ValueError):
    """Model routes are missing or violate the role separation rules."""


class RateLimited(RuntimeError):
    """A provider refused a call with HTTP 429; ``retry_after`` is how long it asked us to wait."""

    def __init__(self, message: str, retry_after: float) -> None:
        super().__init__(message)
        self.retry_after = retry_after


#: Key prefix -> (platform, OpenAI-compatible base URL). The platform of a pool entry is read
#: from its key, so a pool can mix platforms freely: ``ARGUS_MODEL_<TIER>_POOL=key|model, ...``.
KEY_PLATFORMS: tuple[tuple[str, str, str], ...] = (
    ("gsk_", "groq", "https://api.groq.com/openai/v1"),
    ("sk-or-", "openrouter", "https://openrouter.ai/api/v1"),
    ("nvapi-", "nvidia_nim", "https://integrate.api.nvidia.com/v1"),
)


def platform_for_key(api_key: str) -> tuple[str, str]:
    """The (platform, base URL) an API key belongs to, from its prefix."""
    for prefix, platform, base_url in KEY_PLATFORMS:
        if api_key.startswith(prefix):
            return platform, base_url
    known = ", ".join(f"{prefix}… ({platform})" for prefix, platform, _ in KEY_PLATFORMS)
    raise ModelConfigurationError(f"Unrecognised API key prefix in a model pool; expected one of: {known}.")


def parse_pool(raw: str) -> tuple[ModelRoute, ...]:
    """Parse ``key|model, key|model`` into routes. ``$NAME`` as the key reads env var NAME.

    Model names may contain ``/`` and ``:`` (OpenRouter's ``:free``), so pairs are split on
    ``|`` and entries on ``,``.
    """
    routes: list[ModelRoute] = []
    for entry in (part.strip() for part in raw.split(",")):
        if not entry:
            continue
        key, separator, model = (piece.strip() for piece in entry.partition("|"))
        if not separator or not key or not model:
            raise ModelConfigurationError(f"Model pool entries must look like key|model_name (got {entry[:12]!r}…).")
        if key.startswith("$"):
            key = os.getenv(key[1:], "").strip()
            if not key:
                raise ModelConfigurationError(f"Model pool refers to {entry.split('|')[0]!r}, which is not set.")
        platform, base_url = platform_for_key(key)
        routes.append(ModelRoute(provider=platform, model=model, base_url=base_url, api_key=key))
    return tuple(routes)


class StructuredModel(Protocol):
    async def generate(self, *, tier: ModelTier, run_id: str, system: str, prompt: Prompt,
                       schema: dict[str, Any], max_tokens: int | None = None) -> dict[str, Any]: ...


class DisabledModel:
    async def generate(self, *, tier: ModelTier, run_id: str, system: str, prompt: Prompt,
                       schema: dict[str, Any], max_tokens: int | None = None) -> dict[str, Any]:
        raise RuntimeError("No model provider is configured; deterministic workflows remain available.")


@dataclass(frozen=True)
class ModelRoute:
    provider: str
    model: str
    base_url: str = ""
    # Kept out of repr, so logs, tracebacks and test failures never print the key.
    api_key: str = field(default="", repr=False)

    @property
    def identity(self) -> tuple[str, str]:
        return self.provider.lower(), self.model

    @property
    def label(self) -> str:
        """Safe for logs: platform, model and the key's last 4 characters, never the key."""
        tail = f"…{self.api_key[-4:]}" if len(self.api_key) > 8 else ""
        return f"{self.provider}:{self.model}{tail}"

    @property
    def is_groq(self) -> bool:
        return self.provider.lower() == "groq" or "api.groq.com" in self.base_url.lower()

    @property
    def is_openrouter(self) -> bool:
        return self.provider.lower() == "openrouter" or "openrouter.ai" in self.base_url.lower()

    @property
    def configured(self) -> bool:
        return bool(self.base_url and self.model)


@dataclass(frozen=True)
class ModelSettings:
    routes: dict[ModelTier, ModelRoute]
    explorer_tier: ModelTier = "cheap"
    #: Optional per-tier pools of (key, model) routes across platforms. When a tier has a
    #: pool, its route above is the pool's first entry (used for cassette keys).
    pools: dict[ModelTier, tuple[ModelRoute, ...]] = field(default_factory=dict)
    red_team_tier: ModelTier = "strong_alt"
    mode: Literal["live", "replay", "record"] = "live"
    cassette_dir: Path = Path("fixtures/model_cassettes")
    requests_per_minute: int = 60
    max_calls_per_run: int = 100
    max_tokens_per_run: int = 100_000
    max_tokens_per_call: int = 8192
    request_timeout_seconds: float = 60.0

    @classmethod
    def from_env(cls) -> ModelSettings:
        import argus.config  # noqa: F401 - ensure environment is loaded
        groq_api_key = os.getenv("GROQ_API_KEY", "")
        global_api_key = os.getenv("ARGUS_MODEL_API_KEY", "")
        global_base_url = os.getenv("ARGUS_MODEL_BASE_URL", "")
        routes: dict[ModelTier, ModelRoute] = {}
        pools: dict[ModelTier, tuple[ModelRoute, ...]] = {}
        for tier in TIERS:
            prefix = f"ARGUS_MODEL_{tier.upper()}_"
            raw_provider = os.getenv(prefix + "PROVIDER", os.getenv("ARGUS_MODEL_PROVIDER", "openai_compatible"))
            raw_base_url = os.getenv(prefix + "BASE_URL", global_base_url)
            raw_api_key = os.getenv(prefix + "API_KEY", global_api_key)

            # Auto-detect Groq defaults
            is_groq = raw_provider.lower() == "groq" or "api.groq.com" in raw_base_url.lower()
            if is_groq and not raw_base_url:
                raw_base_url = "https://api.groq.com/openai/v1"
            if is_groq and not raw_api_key and groq_api_key:
                raw_api_key = groq_api_key

            routes[tier] = ModelRoute(
                provider=raw_provider,
                model=os.getenv(prefix + "NAME", ""),
                base_url=raw_base_url,
                api_key=raw_api_key,
            )
            raw_pool = os.getenv(prefix + "POOL", "").strip()
            if raw_pool:
                pools[tier] = parse_pool(raw_pool)
                routes[tier] = pools[tier][0]
        return cls(
            routes=routes,
            pools=pools,
            explorer_tier=os.getenv("ARGUS_EXPLORER_MODEL_TIER", "cheap"),  # type: ignore[arg-type]
            red_team_tier="strong_alt",
            mode=os.getenv("ARGUS_MODEL_MODE", "live"),  # type: ignore[arg-type]
            cassette_dir=Path(os.getenv("ARGUS_MODEL_CASSETTE_DIR", "fixtures/model_cassettes")),
            requests_per_minute=int(os.getenv("ARGUS_MODEL_RPM", "60")),
            max_calls_per_run=int(os.getenv("ARGUS_MODEL_MAX_CALLS", "100")),
            max_tokens_per_run=int(os.getenv("ARGUS_MODEL_MAX_TOKENS", "100000")),
            max_tokens_per_call=int(os.getenv("ARGUS_MODEL_MAX_TOKENS_PER_CALL", "8192")),
            request_timeout_seconds=float(os.getenv("ARGUS_MODEL_TIMEOUT_SECONDS", "60")),
        )

    def pool(self, tier: ModelTier) -> tuple[ModelRoute, ...]:
        """Every route a tier may use, in preference order."""
        return self.pools.get(tier) or (self.routes[tier],)

    def validate(self) -> None:
        explorer_models = {route.model for route in self.pool(self.explorer_tier) if route.model}
        red_team_models = {route.model for route in self.pool(self.red_team_tier) if route.model}
        # The same model on another platform is still the same model, so compare names only.
        shared = explorer_models & red_team_models
        if shared and (self.pools.get(self.explorer_tier) or self.pools.get(self.red_team_tier)):
            raise ModelConfigurationError(
                f"Explorer ({self.explorer_tier}) and Red Team ({self.red_team_tier}) pools must not share "
                f"a model, so the Red Team never reviews its own findings: {sorted(shared)}."
            )
        explorer = self.routes[self.explorer_tier]
        red_team = self.routes[self.red_team_tier]
        # Guard only when both routes name actual models, so local deterministic
        # execution can start without credentials or provider configuration.
        if explorer.model and red_team.model and explorer.identity == red_team.identity:
            raise ModelConfigurationError(
                f"Explorer ({self.explorer_tier}) and Red Team ({self.red_team_tier}) "
                "must resolve to different provider/model pairs."
            )
        if self.requests_per_minute < 1 or self.max_calls_per_run < 1 or self.max_tokens_per_run < 1:
            raise ModelConfigurationError("Rate and run budgets must be positive integers.")
        if self.request_timeout_seconds <= 0:
            raise ModelConfigurationError("Model request timeout must be positive.")


@dataclass
class _RunUsage:
    calls: int = 0
    tokens: int = 0


class RunBudget:
    """Thread-safe per-run usage accounting shared by all gateway callers.

    Parallel test workers (D-06) each run their own event loop in their own thread, so
    the lock is a threading.Lock: an asyncio.Lock cannot be shared across loops. No
    critical section awaits, so holding it never blocks a loop for long.
    """

    def __init__(self, *, max_calls: int, max_tokens: int) -> None:
        self.max_calls = max_calls
        self.max_tokens = max_tokens
        self._usage: dict[str, _RunUsage] = {}
        self._lock = threading.Lock()

    async def reserve(self, run_id: str, max_tokens: int) -> None:
        with self._lock:
            usage = self._usage.setdefault(run_id, _RunUsage())
            if usage.calls + 1 > self.max_calls:
                raise BudgetExceeded(f"Run {run_id!r} exceeded the {self.max_calls}-call model budget.")
            if usage.tokens + max_tokens > self.max_tokens:
                raise BudgetExceeded(f"Run {run_id!r} would exceed the {self.max_tokens}-token model budget.")
            usage.calls += 1
            usage.tokens += max_tokens

    async def reconcile(self, run_id: str, reserved_tokens: int, actual_tokens: int) -> None:
        with self._lock:
            usage = self._usage.setdefault(run_id, _RunUsage())
            updated = max(0, usage.tokens - reserved_tokens) + max(0, actual_tokens)
            if updated > self.max_tokens:
                usage.tokens = updated
                raise BudgetExceeded(f"Run {run_id!r} exceeded the {self.max_tokens}-token model budget.")
            usage.tokens = updated

    async def snapshot(self, run_id: str) -> dict[str, int]:
        with self._lock:
            usage = self._usage.get(run_id, _RunUsage())
            return {"calls": usage.calls, "tokens": usage.tokens}


class SharedRateLimiter:
    """A shared sliding-window limiter for all tiers of one gateway.

    Shared by every parallel worker of a run, across threads and event loops (see RunBudget).
    """

    def __init__(self, requests_per_minute: int) -> None:
        if requests_per_minute < 1:
            raise ValueError("requests_per_minute must be positive")
        self.limit = requests_per_minute
        self._timestamps: list[float] = []
        self._lock = threading.Lock()

    async def acquire(self) -> None:
        while True:
            with self._lock:
                now = time.monotonic()
                self._timestamps = [t for t in self._timestamps if now - t < 60]
                # Pacing: ensure minimum spacing between requests to avoid burst rate-limits
                min_interval = 60.0 / self.limit
                last_time = self._timestamps[-1] if self._timestamps else 0.0
                time_since_last = now - last_time
                if time_since_last < min_interval:
                    delay = min_interval - time_since_last
                elif len(self._timestamps) < self.limit:
                    self._timestamps.append(now)
                    return
                else:
                    delay = max(0.01, 60.0 - (now - self._timestamps[0]))
            await asyncio.sleep(delay)


@dataclass
class CassetteStore:
    """JSON cassette reader/writer keyed by the full request contract."""

    directory: Path
    mode: Literal["live", "replay", "record"]
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)

    @staticmethod
    def key(*, tier: ModelTier, route: ModelRoute, system: str, prompt: Prompt,
           schema: dict[str, Any]) -> str:
        canonical = json.dumps({"tier": tier, "provider": route.provider, "model": route.model,
                               "system": system, "prompt": prompt, "schema": schema},
                              sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode()).hexdigest()

    async def read(self, key: str) -> dict[str, Any] | None:
        path = self.directory / f"{key}.json"
        if not path.is_file():
            return None
        return await asyncio.to_thread(lambda: json.loads(path.read_text(encoding="utf-8")))

    async def write(self, key: str, response: dict[str, Any]) -> None:
        await asyncio.to_thread(self._write_sync, key, response)

    def _write_sync(self, key: str, response: dict[str, Any]) -> None:
        with self._lock:
            self._write_locked(key, response)

    def _write_locked(self, key: str, response: dict[str, Any]) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        path = self.directory / f"{key}.json"
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(response, indent=2, sort_keys=True), encoding="utf-8")
        temporary.replace(path)


_LAST_CALL_META: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar(
    "argus_last_model_call_meta", default=None,
)


class OpenAICompatibleProvider:
    """Small stdlib adapter; model/provider changes are configuration-only."""

    # Set by ModelGateway so retries and fallback re-posts share the run's pacing;
    # the gateway already paces the first attempt of every call.
    rate_limiter: SharedRateLimiter | None = None

    async def _pace(self) -> None:
        if self.rate_limiter is not None:
            await self.rate_limiter.acquire()

    async def generate(self, *, route: ModelRoute, system: str, prompt: Prompt,
                       schema: dict[str, Any], max_tokens: int,
                       timeout_seconds: float = 60.0, fail_fast_on_429: bool = False,
                       rate_limiter: SharedRateLimiter | None = None) -> tuple[Any, int]:
        """``fail_fast_on_429``: raise RateLimited at once (a pool will try another route)
        instead of waiting and retrying this one."""
        if rate_limiter is not None:
            limiter = rate_limiter

            async def pace() -> None:
                await limiter.acquire()
        else:
            pace = self._pace
        if not route.configured:
            raise ModelConfigurationError("Model route is unconfigured; set its NAME and BASE_URL environment variables.")
        url = route.base_url.rstrip("/")
        if not url.endswith("/chat/completions"):
            url += "/chat/completions"

        # Build schema instructions in case json_schema is unsupported or fails
        schema_json = json.dumps(schema)
        system_content = f"{system}\n\nYou must respond with valid JSON strictly adhering to this JSON Schema:\n{schema_json}"

        # Groq's constrained grammar engine throws `json_validate_failed` on rich schemas with minItems/enums.
        # Groq recommends `response_format: {"type": "json_object"}` with the schema injected into the system prompt.
        default_response_format: dict[str, Any] = (
            {"type": "json_object"}
            if route.is_groq
            else {"type": "json_schema", "json_schema": {
                "name": schema.get("title", "argus_response"), "strict": False, "schema": schema,
            }}
        )

        body: dict[str, Any] = {
            "model": route.model,
            "messages": [{"role": "system", "content": system_content}, {"role": "user", "content": prompt}],
            "temperature": 0,
            "max_tokens": max_tokens,
            "response_format": default_response_format,
        }
        # Only OpenRouter supports the reasoning parameter; Groq and other OpenAI endpoints reject it with 400
        if route.is_openrouter:
            # Keep reasoning models bounded so they don't consume all max_tokens on internal CoT
            # body["reasoning"] = {"effort": "low"}
            pass

        headers = {"Content-Type": "application/json"}
        if route.api_key:
            headers["Authorization"] = f"Bearer {route.api_key}"

        max_http_attempts = 6
        data: dict[str, Any] | None = None
        for attempt_idx in range(max_http_attempts):
            try:
                # The outer deadline is a wall-clock limit; HTTP client read timeouts
                # alone can be extended indefinitely by a slow trickle of bytes.
                async with asyncio.timeout(timeout_seconds):
                    async with httpx.AsyncClient(
                        timeout=httpx.Timeout(
                            timeout_seconds,
                            connect=min(10.0, timeout_seconds),
                        )
                    ) as client:
                        response = await client.post(url, json=body, headers=headers)
                        # Groq and certain OpenAI providers return 400 if 'json_schema' is unsupported,
                        # or if server-side grammar validation fails (e.g. Groq "json_validate_failed").
                        if response.status_code == 400 and body.get("response_format"):
                            err_text = response.text.lower()
                            if any(k in err_text for k in ("json_schema", "response_format", "schema", "json_validate_failed", "failed to validate json", "failed to generate json")):
                                current_type = body.get("response_format", {}).get("type")
                                if current_type == "json_schema":
                                    logging.getLogger(__name__).info(
                                        "Provider rejected or failed json_schema validation; retrying with response_format: {'type': 'json_object'}"
                                    )
                                    body["response_format"] = {"type": "json_object"}
                                else:
                                    logging.getLogger(__name__).info(
                                        "Provider failed %s validation; retrying with prompt-enforced JSON without response_format constraint",
                                        current_type,
                                    )
                                    del body["response_format"]
                                await pace()
                                response = await client.post(url, json=body, headers=headers)

                        response.raise_for_status()
                        data = response.json()
                        break
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code == 429 and fail_fast_on_429:
                    retry_after = exc.response.headers.get("Retry-After")
                    try:
                        wait = float(retry_after.rstrip("s")) if retry_after else 30.0
                    except ValueError:
                        wait = 30.0
                    raise RateLimited(f"{route.label} returned HTTP 429", retry_after=max(1.0, wait)) from exc
                if exc.response.status_code == 429 and attempt_idx < max_http_attempts - 1:
                    retry_after = exc.response.headers.get("Retry-After")
                    try:
                        delay = float(retry_after.rstrip("s")) if retry_after else float(2 * (attempt_idx + 1))
                    except ValueError:
                        delay = float(2 * (attempt_idx + 1))
                    delay = max(delay + 1.0, 2.0)  # Add 1s buffer so rate window has strictly reset
                    delay = min(delay, 35.0)
                    headers_429 = exc.response.headers
                    logging.getLogger(__name__).warning(
                        "Model provider returned HTTP 429; retrying in %.1fs (attempt %d/%d; "
                        "remaining requests=%s, remaining tokens=%s)",
                        delay, attempt_idx + 1, max_http_attempts,
                        headers_429.get("x-ratelimit-remaining-requests", "?"),
                        headers_429.get("x-ratelimit-remaining-tokens", "?"),
                    )
                    await asyncio.sleep(delay)
                    await pace()
                    continue
                if exc.response.status_code == 429:
                    retry_after = exc.response.headers.get("Retry-After")
                    suffix = f" Retry-After: {retry_after} seconds." if retry_after else ""
                    raise RuntimeError(
                        "Model provider rate-limited this request (HTTP 429). Check the account quota, "
                        f"rate limit, and model access.{suffix}"
                    ) from exc
                raise RuntimeError(
                    f"Model provider returned HTTP {exc.response.status_code}: {exc.response.text[:200]}"
                ) from exc
            except TimeoutError as exc:
                raise RuntimeError(
                    f"Model provider request exceeded its {timeout_seconds:g}s deadline."
                ) from exc
            except httpx.RequestError as exc:
                raise RuntimeError(f"Model provider request failed: {exc}") from exc
            except json.JSONDecodeError as exc:
                raise MalformedModelResponse("Provider returned an invalid JSON response body.") from exc

        if data is None:
            raise RuntimeError("Model provider returned no response data.")

        choices = data.get("choices") if isinstance(data, dict) else None
        truncated = bool(choices) and isinstance(choices[0], dict) and choices[0].get("finish_reason") == "length"
        try:
            content = data["choices"][0]["message"]["content"]
            if content is None:
                raise (TruncatedModelResponse if truncated else MalformedModelResponse)(
                    "Provider returned null content; token limit may have been exhausted by model reasoning.")
            if isinstance(content, str):
                cleaned = content.strip()
                if cleaned.startswith("```"):
                    lines = cleaned.splitlines()
                    if lines and lines[0].startswith("```"):
                        lines = lines[1:]
                    if lines and lines[-1].startswith("```"):
                        lines = lines[:-1]
                    cleaned = "\n".join(lines).strip()
                try:
                    value = json.loads(cleaned)
                except json.JSONDecodeError:
                    # If model returned text surrounding JSON (e.g. conversational preamble),
                    # attempt to locate the first '{' and last '}'
                    first_brace = cleaned.find("{")
                    last_brace = cleaned.rfind("}")
                    if first_brace != -1 and last_brace > first_brace:
                        value = json.loads(cleaned[first_brace:last_brace + 1])
                    else:
                        raise
            else:
                value = content
        except (KeyError, IndexError, TypeError, json.JSONDecodeError) as exc:
            if truncated:
                raise TruncatedModelResponse(
                    f"Provider stopped at the {max_tokens}-token limit before the JSON was complete.") from exc
            logging.getLogger(__name__).warning("Failed to decode model response JSON: %r", content if 'content' in locals() else None)
            raise MalformedModelResponse("Provider returned no valid JSON response content.") from exc
        usage = data.get("usage", {})
        prompt_tokens = int(usage.get("prompt_tokens", 0) or 0)
        completion_tokens = int(usage.get("completion_tokens", 0) or 0)
        tokens = int(usage.get("total_tokens", 0) or (prompt_tokens + completion_tokens))
        reported_cost = usage.get("cost")
        _LAST_CALL_META.set({
            "route": route,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": tokens,
            "reported_cost": float(reported_cost) if isinstance(reported_cost, (int, float)) else None,
        })
        return value, tokens


class PoolRouter:
    """Spreads a tier's calls over its pool and fails over on rate limits.

    Each route (one key + model) has its own request limiter. A call goes to the free route
    used least recently, so parallel calls land on different routes. When a route answers 429
    it is benched for its Retry-After and the call moves to the next route straight away;
    when every route is benched the call waits only until the first one is free again.
    Server errors, timeouts and network failures bench a route briefly and fail over too.
    Shared across worker threads, so state is guarded by a threading.Lock.
    """

    #: How long a route that failed with a server/network error sits out.
    ERROR_BENCH_SECONDS = 15.0

    def __init__(self, requests_per_minute: int) -> None:
        self.requests_per_minute = requests_per_minute
        self._lock = threading.Lock()
        self._benched_until: dict[str, float] = {}
        self._last_used: dict[str, float] = {}
        self._limiters: dict[str, SharedRateLimiter] = {}

    @staticmethod
    def _id(route: ModelRoute) -> str:
        return f"{route.provider}|{route.model}|{route.api_key}"

    def limiter(self, route: ModelRoute) -> SharedRateLimiter:
        with self._lock:
            return self._limiters.setdefault(self._id(route), SharedRateLimiter(self.requests_per_minute))

    def pick(self, pool: tuple[ModelRoute, ...], tried: set[str]) -> tuple[ModelRoute | None, float]:
        """The route to use now, or (None, seconds until one frees up)."""
        now = time.monotonic()
        with self._lock:
            candidates = [route for route in pool if self._id(route) not in tried]
            if not candidates:
                return None, 0.0
            free = [route for route in candidates if self._benched_until.get(self._id(route), 0.0) <= now]
            if free:
                route = min(free, key=lambda item: self._last_used.get(self._id(item), 0.0))
                self._last_used[self._id(route)] = now
                return route, 0.0
            soonest = min(self._benched_until[self._id(route)] for route in candidates)
            return None, max(0.0, soonest - now)

    def bench(self, route: ModelRoute, seconds: float) -> None:
        with self._lock:
            key = self._id(route)
            self._benched_until[key] = max(self._benched_until.get(key, 0.0), time.monotonic() + seconds)


class ModelGateway:
    """The only model call path, with schema validation, budgets and cassettes."""

    def __init__(self, settings: ModelSettings | None = None, *,
                 provider: OpenAICompatibleProvider | None = None,
                 cassette_store: CassetteStore | None = None,
                 credential_store: Any | None = None,
                 tape: Tape | None = None) -> None:
        #: Recorded answers for this run; when it is playing, no provider is ever called.
        self.tape = tape
        self.settings = settings or ModelSettings.from_env()
        self.settings.validate()
        self.provider = provider or OpenAICompatibleProvider()
        self.cassettes = cassette_store or CassetteStore(self.settings.cassette_dir, self.settings.mode)
        self.credential_store = credential_store
        self.rate_limiter = SharedRateLimiter(self.settings.requests_per_minute)
        if isinstance(self.provider, OpenAICompatibleProvider):
            self.provider.rate_limiter = self.rate_limiter
        self.budget = RunBudget(max_calls=self.settings.max_calls_per_run,
                                max_tokens=self.settings.max_tokens_per_run)
        self.router = PoolRouter(self.settings.requests_per_minute)

    async def _call_pool(self, tier: ModelTier, *, system: str, prompt: Prompt,
                         schema: dict[str, Any], max_tokens: int) -> tuple[Any, int]:
        """One provider call for ``tier``, routed over its pool (see PoolRouter)."""
        pool = self.settings.pool(tier)
        if len(pool) == 1 or not isinstance(self.provider, OpenAICompatibleProvider):
            await self.rate_limiter.acquire()
            return await self.provider.generate(route=pool[0], system=system, prompt=prompt, schema=schema,
                                                max_tokens=max_tokens,
                                                timeout_seconds=self.settings.request_timeout_seconds)
        log = logging.getLogger(__name__)
        tried: set[str] = set()
        last_error: Exception | None = None
        # Each route is tried at most once per pass; a full pass of rate limits waits for the
        # first route to come back, then starts another pass (bounded).
        for _ in range(3):
            tried.clear()
            while True:
                route, wait = self.router.pick(pool, tried)
                if route is None:
                    if wait <= 0:
                        break  # every route was tried in this pass
                    await asyncio.sleep(min(wait, 60.0))
                    continue
                tried.add(PoolRouter._id(route))
                limiter = self.router.limiter(route)
                await limiter.acquire()
                try:
                    result = await self.provider.generate(
                        route=route, system=system, prompt=prompt, schema=schema, max_tokens=max_tokens,
                        timeout_seconds=self.settings.request_timeout_seconds,
                        fail_fast_on_429=True, rate_limiter=limiter,
                    )
                except RateLimited as exc:
                    self.router.bench(route, exc.retry_after)
                    log.warning("%s is rate-limited for %.0fs; switching route.", route.label, exc.retry_after)
                    last_error = exc
                    continue
                except (MalformedModelResponse, ModelConfigurationError):
                    raise
                except RuntimeError as exc:
                    self.router.bench(route, PoolRouter.ERROR_BENCH_SECONDS)
                    log.warning("%s failed (%s); switching route.", route.label, exc)
                    last_error = exc
                    continue
                log.info("Model call for tier %s answered by %s", tier, route.label)
                return result
        raise last_error or RuntimeError(f"No route in the {tier} pool could answer.")

    def _assert_prompt_clean(self, run_id: str, system: str, prompt: Prompt) -> None:
        from argus.safety.budget import CredentialStore, get_run_credentials

        stores: list[CredentialStore] = []
        if self.credential_store is not None:
            stores.append(self.credential_store)
        run_store = get_run_credentials(run_id)
        if run_store is not None:
            stores.append(run_store)
        env_store = CredentialStore.from_env()
        if env_store.names():
            stores.append(env_store)
        for store in stores:
            store.assert_no_secrets(system, context="LLM system prompt")
            store.assert_no_secrets(prompt, context="LLM user prompt")

    @staticmethod
    def _emit_llm_call_event(
        run_budget: Any,
        *,
        run_id: str,
        tier: str,
        route: ModelRoute,
        tokens: int,
        prompt_tokens: int,
        completion_tokens: int,
        cost_usd: float,
    ) -> None:
        if run_budget is None:
            return
        bus = getattr(run_budget, "event_bus", None)
        layout = getattr(run_budget, "layout", None)
        if bus is None and layout is None:
            return
        from argus_contracts.models import RunEvent

        event = RunEvent(
            id=uuid4().hex,
            run_id=run_id,
            agent="model",
            correlation_id=run_id,
            type="llm_call",
            payload={
                "tier": tier,
                "provider": route.provider,
                "model": route.model,
                "tokens_used": tokens,
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "estimated_cost_usd": cost_usd,
            },
        )
        if bus is not None:
            bus.emit(event)
        elif layout is not None:
            layout.append_event(event)

    async def generate(self, *, tier: ModelTier, run_id: str, system: str, prompt: Prompt,
                       schema: dict[str, Any], max_tokens: int | None = None) -> dict[str, Any]:
        # D-08: fail closed if any plaintext credential would enter an LLM prompt or cassette.
        self._assert_prompt_clean(run_id, system, prompt)
        if self.tape is None:
            return await self._generate(tier=tier, run_id=run_id, system=system, prompt=prompt,
                                        schema=schema, max_tokens=max_tokens)
        from argus.recorded.tape import CallUsage

        async def ask() -> tuple[dict[str, Any], CallUsage]:
            response = await self._generate(tier=tier, run_id=run_id, system=system, prompt=prompt,
                                            schema=schema, max_tokens=max_tokens)
            meta = _LAST_CALL_META.get() or {}
            route = meta.get("route") or self.settings.routes[tier]
            return response, CallUsage(tier, route.provider, route.model, int(meta.get("prompt_tokens") or 0),
                                       int(meta.get("completion_tokens") or 0), int(meta.get("total_tokens") or 0))

        return await self.tape.answer(tier=tier, prompt=prompt, schema=schema, ask=ask,
                                      on_usage=lambda usage: self._show_recorded_usage(run_id, usage))

    def _show_recorded_usage(self, run_id: str, usage: CallUsage) -> None:
        """Report a recorded call's tokens to the dashboard as if it had just been made."""
        from argus.safety.budget import estimate_cost_usd, get_run_budget

        run_budget = get_run_budget(run_id)
        if run_budget is None:
            return
        tokens = {"prompt_tokens": usage.prompt_tokens, "completion_tokens": usage.completion_tokens}
        self._emit_llm_call_event(
            run_budget, run_id=run_id, tier=usage.tier, route=ModelRoute(usage.provider, usage.model),
            tokens=usage.total_tokens, cost_usd=estimate_cost_usd(usage.model, total_tokens=usage.total_tokens, **tokens),
            **tokens)
        run_budget.reserve_llm_call(model=usage.model, provider=usage.provider, tier=usage.tier)
        run_budget.record_llm_usage(model=usage.model, provider=usage.provider, tier=usage.tier,
                                    total_tokens=usage.total_tokens, **tokens)

    async def _generate(self, *, tier: ModelTier, run_id: str, system: str, prompt: Prompt,
                        schema: dict[str, Any], max_tokens: int | None = None) -> dict[str, Any]:
        """Ask the tier's provider (or an exact-request cassette in replay mode)."""
        from argus.safety.budget import estimate_cost_usd, get_run_budget

        route = self.settings.routes[tier]
        token_cap = min(max_tokens or self.settings.max_tokens_per_call,
                        self.settings.max_tokens_per_call)
        run_budget = get_run_budget(run_id)
        key = self.cassettes.key(tier=tier, route=route, system=system, prompt=prompt, schema=schema)
        cached = await self.cassettes.read(key)
        if self.settings.mode == "replay":
            if cached is None:
                raise FileNotFoundError(f"No model cassette for request {key} ({tier}).")
            self._validate(cached["response"], schema)
            replay_tokens = min(int(cached.get("tokens", 0)), token_cap)
            if run_budget is not None:
                run_budget.reserve_llm_call(
                    model=route.model,
                    provider=route.provider,
                    tier=tier,
                    rpm_limit=self.settings.requests_per_minute,
                    reserved_tokens=replay_tokens,
                )
                run_budget.record_llm_usage(
                    model=route.model,
                    provider=route.provider,
                    tier=tier,
                    rpm_limit=self.settings.requests_per_minute,
                    total_tokens=replay_tokens,
                    reserved_tokens=replay_tokens,
                    emit=True,
                )
            await self.budget.reserve(run_id, replay_tokens)
            return cached["response"]

        # One retry for a malformed answer and one, with more room, for a cut-off answer.
        retried = enlarged = False
        for _ in range(3):
            if run_budget is not None:
                run_budget.reserve_llm_call(
                    model=route.model,
                    provider=route.provider,
                    tier=tier,
                    rpm_limit=self.settings.requests_per_minute,
                    reserved_tokens=token_cap,
                )
            await self.budget.reserve(run_id, token_cap)
            _LAST_CALL_META.set(None)
            try:
                raw, tokens = await self._call_pool(tier, system=system, prompt=prompt,
                                                    schema=schema, max_tokens=token_cap)
            except MalformedModelResponse as malformed:
                await self.budget.reconcile(run_id, token_cap, 0)
                if run_budget is not None:
                    run_budget.record_llm_usage(
                        model=route.model, provider=route.provider, tier=tier,
                        rpm_limit=self.settings.requests_per_minute,
                        total_tokens=0, reserved_tokens=token_cap, emit=True,
                    )
                if isinstance(malformed, TruncatedModelResponse):
                    if not enlarged:
                        enlarged = True
                        larger = min(token_cap * 2, self.settings.max_tokens_per_call)
                        logging.getLogger(__name__).warning(
                            "Model tier %s was cut off at %d tokens; retrying with %d.", tier, token_cap, larger,
                        )
                        token_cap = larger
                        continue
                elif not retried:
                    retried = True
                    logging.getLogger(__name__).warning(
                        "Malformed response from model tier %s; retrying once with the same schema.", tier,
                    )
                    continue
                raise
            except Exception:
                await self.budget.reconcile(run_id, token_cap, 0)
                if run_budget is not None:
                    run_budget.record_llm_usage(
                        model=route.model, provider=route.provider, tier=tier,
                        rpm_limit=self.settings.requests_per_minute,
                        total_tokens=0, reserved_tokens=token_cap, emit=True,
                    )
                raise

            meta = _LAST_CALL_META.get() or {}
            actual_route = meta.get("route") if isinstance(meta.get("route"), ModelRoute) else route
            p_tok = int(meta.get("prompt_tokens", 0) or 0)
            c_tok = int(meta.get("completion_tokens", 0) or 0)
            reported_cost = meta.get("reported_cost")
            try:
                logging.getLogger(__name__).debug(
                    "Raw model JSON: %s", json.dumps(raw, ensure_ascii=False))
                result = self._validate(raw, schema)
            except MalformedModelResponse as val_err:
                await self.budget.reconcile(run_id, token_cap, tokens)
                if run_budget is not None:
                    run_budget.record_llm_usage(
                        model=actual_route.model, provider=actual_route.provider, tier=tier,
                        rpm_limit=self.settings.requests_per_minute,
                        prompt_tokens=p_tok, completion_tokens=c_tok,
                        total_tokens=tokens, reported_cost=reported_cost,
                        reserved_tokens=token_cap, emit=True,
                    )
                if not retried:
                    retried = True
                    logging.getLogger(__name__).warning(
                        "Model output for tier %s failed schema validation (%s); retrying once.", tier, val_err,
                    )
                    continue
                raise
            except Exception:
                await self.budget.reconcile(run_id, token_cap, tokens)
                raise

            await self.budget.reconcile(run_id, token_cap, tokens)
            if run_budget is not None:
                call_cost = estimate_cost_usd(
                    actual_route.model,
                    prompt_tokens=p_tok,
                    completion_tokens=c_tok,
                    total_tokens=tokens,
                    reported_cost=reported_cost,
                )
                self._emit_llm_call_event(
                    run_budget,
                    run_id=run_id,
                    tier=tier,
                    route=actual_route,
                    tokens=tokens,
                    prompt_tokens=p_tok,
                    completion_tokens=c_tok,
                    cost_usd=call_cost,
                )
                run_budget.record_llm_usage(
                    model=actual_route.model,
                    provider=actual_route.provider,
                    tier=tier,
                    rpm_limit=self.settings.requests_per_minute,
                    prompt_tokens=p_tok,
                    completion_tokens=c_tok,
                    total_tokens=tokens,
                    reported_cost=reported_cost,
                    reserved_tokens=token_cap,
                    emit=True,
                )
            if self.settings.mode == "record":
                await self.cassettes.write(key, {"request_key": key, "tier": tier,
                                                 "model": actual_route.model, "tokens": tokens,
                                                 "response": result})
            return result
        raise MalformedModelResponse("Model output failed schema validation after one retry.")

    @staticmethod
    def _validate(value: Any, schema: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(value, dict):
            raise MalformedModelResponse("Structured model output must be a JSON object.")
        if Draft202012Validator is None:
            raise RuntimeError("JSON Schema validation requires the 'jsonschema' package.")
        try:
            Draft202012Validator.check_schema(schema)
            errors = sorted(Draft202012Validator(schema).iter_errors(value), key=lambda error: list(error.path))
        except Exception as exc:
            raise ValueError(f"Invalid response JSON Schema: {exc}") from exc
        if errors:
            details = "; ".join(error.message for error in errors[:3])
            raise MalformedModelResponse(f"Model output does not match its JSON Schema: {details}")
        return value


def validate_model_configuration(settings: ModelSettings | None = None) -> None:
    """Startup hook for CLI/API entrypoints that initialize model services."""
    (settings or ModelSettings.from_env()).validate()
