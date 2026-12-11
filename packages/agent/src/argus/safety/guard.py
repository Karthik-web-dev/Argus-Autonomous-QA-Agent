"""Action guard (D-07): safe by construction.

Every browser action passes through :meth:`ActionGuard.check` before it runs.
Decisions are plain code over the action and the URL, never an LLM call, so page
content cannot talk its way past them. Four policies, evaluated in this order:

1. **action allowlist**: deny by default; only known verbs run.
2. **domain allowlist**: navigation targets must be on an allowed domain. The same
   rule is also enforced at the network layer (:func:`install_navigation_guard`),
   which catches navigations the guard cannot see, such as a click on a link or a
   page script assigning ``location``.
3. **destructive actions**: delete / pay / send controls need ARGUS_ALLOW_DESTRUCTIVE=1.
4. **per-target rate limit**: a sliding one-minute window per host.

Denials are logged (``argus.safety``), kept in :attr:`ActionGuard.audit`, and passed
to an optional callback so the run's event stream can show them.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote, urljoin, urlsplit

if TYPE_CHECKING:
    from playwright.async_api import BrowserContext, Route

logger = logging.getLogger("argus.safety")

# The action allowlist from the spec. Anything not listed here is denied.
STRICT_ACTIONS = frozenset({"click", "fill", "hover", "goto", "press"})
# Engine-level variants and non-interactive steps that Argus's own deterministic
# tester needs. A model-driven agent should use the "strict" profile instead.
TESTER_EXTRA_ACTIONS = frozenset({
    "type_text", "double_click", "wait", "back", "reload",
    "set_viewport", "set_offline", "throttle_network",
})
PROFILES = {"strict": STRICT_ACTIONS, "tester": STRICT_ACTIONS | TESTER_EXTRA_ACTIONS}

# Actions that load or act on the target (counted against the rate limit).
_RATE_COUNTED = frozenset({"click", "fill", "hover", "goto", "press", "type_text", "double_click",
                           "back", "reload", "assert_double_submit", "assert_empty_action_rejected",
                           "assert_sort_stability", "assert_no_open_redirect", "assert_csrf_protected",
                           "assert_session_invalidated", "assert_control_responds",
                           "assert_missing_page_explained", "assert_single_submit", "assert_keyboard_operable",
                           "assert_refresh_consistent", "assert_row_identity", "assert_threshold_message"})
# Actions that click something, so the destructive-action policy reads their target.
_CLICKING = frozenset({"click", "double_click", "press", "assert_double_submit", "assert_empty_action_rejected",
                       "assert_sort_stability", "assert_control_responds", "assert_single_submit",
                       "assert_keyboard_operable"})

_DESTRUCTIVE: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("delete", re.compile(
        r"\b(delete|destroy|erase|wipe|deactivate|terminate)\b"
        r"|\b(close|remove|cancel)\s+(my\s+|your\s+|the\s+)?account\b", re.IGNORECASE)),
    ("pay", re.compile(
        r"\bpay(\s+now)?\b|\bpurchase\b|\bbuy\s+now\b|\bplace\s+(your\s+|my\s+)?order\b"
        r"|\bconfirm\s+(payment|purchase)\b|\bcomplete\s+(payment|purchase)\b|\bdonate\b", re.IGNORECASE)),
    ("send", re.compile(
        r"\bsend\b|\btransfer\s+(funds|money)\b|\bwire\s+(funds|money)\b", re.IGNORECASE)),
)
_ROLE_LOCATOR = re.compile(r"^role=[\w-]+(?:\[name=(.+?)\])?(?:\s*>>\s*nth=\d+)?$")
_CSS_HREF = re.compile(r"""^css=a\[href=(["']?)(.+?)\1\]$""")

_ALLOWED_SCHEMES = {"http", "https"}


@dataclass(frozen=True)
class ProposedAction:
    """An action as a model or the tester proposes it, before anything runs."""

    action: str
    locator: str = ""
    value: str | None = None


@dataclass(frozen=True)
class GuardDecision:
    allowed: bool
    policy: str = "ok"  # "action" | "domain" | "destructive" | "rate_limit" | "ok"
    reason: str = ""
    retry_after: float = 0.0


ALLOWED = GuardDecision(True)


class SafetyViolation(RuntimeError):
    """Raised by :meth:`ActionGuard.enforce` when an action is denied."""

    def __init__(self, decision: GuardDecision) -> None:
        super().__init__(f"Blocked by safety policy ({decision.policy}): {decision.reason}")
        self.decision = decision


def _host(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").strip().lower().rstrip(".")
    except ValueError:
        return ""


def describe_destructive(text: str) -> str | None:
    """Return ``"delete"``, ``"pay"`` or ``"send"`` when ``text`` names such a control."""
    for category, pattern in _DESTRUCTIVE:
        if pattern.search(text or ""):
            return category
    return None


def _target_text(locator: str) -> str:
    """The human-readable target of a locator: its accessible name, text or link path."""
    locator = (locator or "").strip()
    match = _ROLE_LOCATOR.match(locator)
    if match:
        raw = match.group(1) or ""
        try:
            return str(json.loads(raw))
        except (json.JSONDecodeError, TypeError):
            return raw.strip("'\"")
    match = _CSS_HREF.match(locator)
    if match:
        return unquote(urlsplit(match.group(2)).path)
    if locator.startswith("text="):
        return locator.removeprefix("text=").strip("'\"")
    return locator


class ActionGuard:
    """Code-owned policy gate for browser actions. See the module docstring."""

    def __init__(
        self,
        *,
        allowed_domains: Iterable[str] = (),
        target_url: str | None = None,
        profile: str = "tester",
        allow_destructive: bool = False,
        max_actions_per_minute: int = 600,
        clock: Callable[[], float] = time.monotonic,
        on_violation: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        if profile not in PROFILES:
            raise ValueError(f"unknown guard profile {profile!r}; choose from {sorted(PROFILES)}")
        if max_actions_per_minute < 1:
            raise ValueError("max_actions_per_minute must be at least 1")
        self.profile = profile
        self.allowed_actions = PROFILES[profile]
        self.allow_destructive = allow_destructive
        self.max_actions_per_minute = max_actions_per_minute
        self.target_url = target_url or ""
        # The target the user chose is in scope by definition; everything else
        # must be listed explicitly.
        domains = {domain.strip().lower().rstrip(".") for domain in allowed_domains if domain.strip()}
        if self.target_url and _host(self.target_url):
            domains.add(_host(self.target_url))
        self.allowed_domains = frozenset(domains)
        self._clock = clock
        self._on_violation = on_violation
        self._windows: dict[str, deque[float]] = {}
        self._lock = threading.Lock()
        self.audit: list[dict[str, Any]] = []

    @classmethod
    def for_target(cls, target_url: str | None = None, **overrides: Any) -> ActionGuard:
        """Build a guard from the environment settings (ARGUS_ALLOWED_DOMAINS, ...)."""
        from argus.config import settings

        params: dict[str, Any] = {
            "allowed_domains": settings.allowed_domains,
            "allow_destructive": settings.allow_destructive,
            "max_actions_per_minute": settings.guard_max_actions_per_minute,
        }
        params.update(overrides)
        return cls(target_url=target_url, **params)

    # ------------------------------------------------------------------ policies

    def is_domain_allowed(self, url: str) -> bool:
        host = _host(url)
        return bool(host) and any(host == d or host.endswith("." + d) for d in self.allowed_domains)

    def check_navigation(self, url: str, *, current_url: str = "") -> GuardDecision:
        """Domain policy for one navigation target (used by the network layer too)."""
        decision = self._domain_decision(url, current_url)
        return self._deny(decision, ProposedAction("goto", value=url)) if not decision.allowed else decision

    def check(self, action: Any, *, current_url: str = "") -> GuardDecision:
        """Run all policies; return the first denial, or ALLOWED (and count the action)."""
        proposed = ProposedAction(
            action=str(getattr(action, "action", "") or ""),
            locator=str(getattr(action, "locator", "") or ""),
            value=getattr(action, "value", None),
        )
        for policy in (self._action_decision, self._navigation_decision, self._destructive_decision):
            decision = policy(proposed, current_url)
            if not decision.allowed:
                return self._deny(decision, proposed)
        decision = self._rate_decision(proposed, current_url)
        return self._deny(decision, proposed) if not decision.allowed else decision

    def enforce(self, action: Any, *, current_url: str = "") -> None:
        decision = self.check(action, current_url=current_url)
        if not decision.allowed:
            raise SafetyViolation(decision)

    def _action_decision(self, proposed: ProposedAction, _current_url: str) -> GuardDecision:
        name = proposed.action
        if name in self.allowed_actions or (self.profile == "tester" and name.startswith("assert")):
            return ALLOWED
        return GuardDecision(False, "action", f"action {name!r} is not on the {self.profile} allowlist")

    def _domain_decision(self, url: str, current_url: str) -> GuardDecision:
        base = current_url if _host(current_url) else self.target_url
        try:
            resolved = urljoin(base, url) if base else url
            parts = urlsplit(resolved)
        except ValueError:
            return GuardDecision(False, "domain", f"malformed URL {url!r}")
        if not parts.scheme and not parts.netloc:
            return ALLOWED  # relative path with no known base: stays on the current page's origin
        if parts.scheme.lower() not in _ALLOWED_SCHEMES:
            return GuardDecision(False, "domain", f"scheme {parts.scheme!r} is not allowed ({resolved})")
        if not self.is_domain_allowed(resolved):
            return GuardDecision(False, "domain", f"{_host(resolved) or resolved!r} is not an allowed domain")
        return ALLOWED

    def _navigation_decision(self, proposed: ProposedAction, current_url: str) -> GuardDecision:
        if proposed.action == "goto":
            return self._domain_decision(proposed.value or proposed.locator, current_url)
        match = _CSS_HREF.match(proposed.locator.strip())
        if match and proposed.action in _CLICKING:
            return self._domain_decision(match.group(2), current_url)  # a click on a link navigates
        return ALLOWED

    def _destructive_decision(self, proposed: ProposedAction, _current_url: str) -> GuardDecision:
        if self.allow_destructive:
            return ALLOWED
        if proposed.action == "goto":
            text = unquote(urlsplit(proposed.value or proposed.locator).path)
        elif proposed.action in _CLICKING:
            text = _target_text(proposed.locator)
        else:
            return ALLOWED
        category = describe_destructive(text)
        if category is None:
            return ALLOWED
        return GuardDecision(
            False, "destructive",
            f"{proposed.action} on {text!r} looks like a {category} action; "
            "set ARGUS_ALLOW_DESTRUCTIVE=1 to permit it",
        )

    def _rate_decision(self, proposed: ProposedAction, current_url: str) -> GuardDecision:
        if proposed.action not in _RATE_COUNTED:
            return ALLOWED
        destination = proposed.value or proposed.locator if proposed.action == "goto" else ""
        key = _host(urljoin(current_url, destination)) if destination and current_url else ""
        key = key or _host(current_url) or _host(self.target_url) or "*"
        now = self._clock()
        with self._lock:
            window = self._windows.setdefault(key, deque())
            while window and now - window[0] >= 60.0:
                window.popleft()
            if len(window) >= self.max_actions_per_minute:
                retry = max(0.0, 60.0 - (now - window[0]))
                return GuardDecision(
                    False, "rate_limit",
                    f"more than {self.max_actions_per_minute} actions/minute against {key}; "
                    f"retry in {retry:.1f}s",
                    retry_after=retry,
                )
            window.append(now)
        return ALLOWED

    # ------------------------------------------------------------------- logging

    def _deny(self, decision: GuardDecision, proposed: ProposedAction) -> GuardDecision:
        record = {
            "ts": time.time(),
            "policy": decision.policy,
            "reason": decision.reason,
            "action": proposed.action,
            "target": proposed.value or proposed.locator,
        }
        with self._lock:
            self.audit.append(record)
        logger.warning("Safety guard blocked %s (%s): %s", proposed.action, decision.policy, decision.reason)
        if self._on_violation is not None:
            self._on_violation(record)
        return decision


# --------------------------------------------------------------------- network layer

_BLOCKED_URLS: set[str] = set()
_BLOCKED_LOCK = threading.Lock()


def was_blocked(url: str) -> bool:
    """True when the guard aborted a navigation to ``url`` (so oracles can ignore it)."""
    with _BLOCKED_LOCK:
        return url in _BLOCKED_URLS


async def install_navigation_guard(context: BrowserContext, guard: ActionGuard) -> None:
    """Abort any top-level navigation to a domain the guard does not allow.

    Catches what step-level checks cannot: clicks on links, redirects, and page
    scripts that assign ``location``. Sub-resources (images, scripts, analytics)
    are left alone, since blocking them would break ordinary pages.
    """

    async def handle(route: Route) -> None:
        request = route.request
        try:
            is_document = request.is_navigation_request() and request.frame.parent_frame is None
        except Exception:  # noqa: BLE001 - frame can be detached mid-request; treat as sub-resource
            is_document = False
        if is_document and not guard.check_navigation(request.url).allowed:
            with _BLOCKED_LOCK:
                _BLOCKED_URLS.add(request.url)
            try:
                # "aborted" cancels the navigation and keeps the current page; a hard
                # network error could instead commit a browser error page.
                await route.abort("aborted")
            except Exception as exc:  # noqa: BLE001 - the page may already be closed
                logger.debug("Could not abort blocked navigation %s: %s", request.url, exc)
            return
        try:
            # fallback(), not continue_(): continue_() sends the request straight to the
            # network and would skip every route handler registered before this one
            # (for example fault injection). fallback() passes it down the chain and,
            # when none is left, to the network.
            await route.fallback()
        except Exception as exc:  # noqa: BLE001 - the page may already be closed
            logger.debug("Could not continue request %s: %s", request.url, exc)

    await context.route("**/*", handle)


# ------------------------------------------------------------------- per-run sharing

_RUN_GUARDS: dict[str, ActionGuard] = {}
_RUN_GUARDS_LOCK = threading.Lock()
_MAX_TRACKED_RUNS = 256


def get_run_guard(run_id: str, target_url: str | None = None) -> ActionGuard:
    """One guard per run, shared by the tester, replays and flake checks.

    Sharing makes the per-target rate limit and the audit trail cover the whole
    run rather than each browser context.
    """
    with _RUN_GUARDS_LOCK:
        guard = _RUN_GUARDS.get(run_id)
        if guard is None:
            if len(_RUN_GUARDS) >= _MAX_TRACKED_RUNS:
                _RUN_GUARDS.pop(next(iter(_RUN_GUARDS)))
            guard = _RUN_GUARDS[run_id] = ActionGuard.for_target(target_url)
        return guard


def release_run_guard(run_id: str) -> None:
    with _RUN_GUARDS_LOCK:
        _RUN_GUARDS.pop(run_id, None)
