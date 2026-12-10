"""Performance rules (Bug-10): slow answers, and the same data fetched again and again.

Limits come from config (``ARGUS_SLOW_RESPONSE_MS``, ``ARGUS_REDUNDANT_REQUESTS``).
"""

from __future__ import annotations

from datetime import datetime
from urllib.parse import urlsplit

from argus_contracts.models import Evidence, Finding, NetworkEvent

from argus import config

from .common import (
    Execution,
    is_ignored_resource,
    make_finding,
    normalize_endpoint,
    replay_ref_for,
)
from .signals import MUTATING_METHODS, is_api_event, request_failed

SLOW_RESPONSE = "perf-slow-response"
REDUNDANT_REQUESTS = "perf-redundant-requests"
RULE_IDS = (SLOW_RESPONSE, REDUNDANT_REQUESTS)

#: Repeats caused by one action come together; a page that polls spaces them out.
BURST_SECONDS = 0.7
#: Steps that are one user action. Typing is one action per key, and most checks do several things.
_SINGLE_ACTIONS = frozenset({"goto", "click", "press", "fill", "hover", "assert_control_responds"})
#: Steps after which Argus itself slows the network down.
_SLOWED_BY_ARGUS = frozenset({"throttle_network", "set_offline"})


def _action(evidence: Evidence, index: int | None) -> str:
    """The step's action; opening the start page counts as a ``goto``."""
    return "goto" if index is None or index >= len(evidence.steps) else evidence.steps[index].action


def _path(url: str) -> str:
    return urlsplit(url).path or "/"


class PerformanceOracle:
    """``perf-slow-response`` and ``perf-redundant-requests``."""

    oracle_id = "performance"

    def evaluate(self, execution: Execution) -> list[Finding]:
        return [*self._slow(execution), *self._redundant(execution)]

    @staticmethod
    def _finding(execution: Execution, step_index: int | None, **details: str) -> Finding:
        # The signature leaves the step out, so every test that meets the problem reports the same one.
        finding = make_finding(execution, step_index=None, **details)
        return finding.model_copy(update={
            "replay_ref": replay_ref_for(execution.result.evidence.replay, step_index)})

    def _slow(self, execution: Execution) -> list[Finding]:
        evidence, limit = execution.result.evidence, config.settings.slow_response_ms
        if any(step.action in _SLOWED_BY_ARGUS for step in evidence.steps):
            return []
        findings: dict[str, Finding] = {}
        for event in evidence.network:
            if (event.duration_ms is None or event.duration_ms < limit or not is_api_event(event)
                    or is_ignored_resource(event.url)):
                continue
            method, endpoint = event.method.upper(), normalize_endpoint(event.url)
            findings.setdefault(f"{method} {endpoint}", self._finding(
                execution, event.step_index, oracle_id=SLOW_RESPONSE, normalized_signal=f"{method} {endpoint}",
                expected=f"The server answers within {limit / 1000:g} s.",
                actual=f"{method} {_path(event.url)} took {event.duration_ms / 1000:.1f} s to answer.",
                affected_path=_path(event.url)))
        for chunk in evidence.animation_timeline or []:
            page = chunk.get("page") if isinstance(chunk, dict) else None
            painted = (page or {}).get("first_paint_ms")
            if painted is None or painted < limit or _action(evidence, chunk.get("step_index")) not in _SINGLE_ACTIONS:
                continue
            url = str(page.get("url") or execution.target_url)
            findings.setdefault(f"page {normalize_endpoint(url)}", self._finding(
                execution, chunk.get("step_index"), oracle_id=SLOW_RESPONSE,
                normalized_signal=f"page {normalize_endpoint(url)}",
                expected=f"A page shows something within {limit / 1000:g} s.",
                actual=f"The page {_path(url)} stayed empty for {painted / 1000:.1f} s before showing anything.",
                affected_path=_path(url)))
        return list(findings.values())

    def _redundant(self, execution: Execution) -> list[Finding]:
        evidence, limit = execution.result.evidence, config.settings.redundant_requests
        findings: dict[str, Finding] = {}
        sent: dict[str, list[NetworkEvent]] = {}
        step: int | None = None
        for event in evidence.network:
            # A new step, page or write is a reason to read the data again.
            if (event.step_index != step or event.resource_type == "document"
                    or event.method.upper() in MUTATING_METHODS):
                sent, step = {}, event.step_index
            if (event.method.upper() != "GET" or not is_api_event(event) or request_failed(event)
                    or is_ignored_resource(event.url) or _action(evidence, step) not in _SINGLE_ACTIONS):
                continue  # a failed request may rightly be retried
            sent.setdefault(event.url, []).append(event)
            times = _burst_size(sent[event.url])
            if times >= limit:
                endpoint = normalize_endpoint(event.url)
                cause = "Opening the page" if _action(evidence, step) == "goto" else "One action"
                findings[endpoint] = self._finding(
                    execution, step, oracle_id=REDUNDANT_REQUESTS, normalized_signal=endpoint,
                    expected="One user action loads the same data once.",
                    actual=f"{cause} sent GET {_path(event.url)} {times} times with the same parameters.",
                    affected_path=_path(event.url))
        return list(findings.values())


def _burst_size(events: list[NetworkEvent]) -> int:
    """How many of the events came within BURST_SECONDS of the latest one."""
    if any(event.timestamp is None for event in events):
        return 0
    times = [datetime.fromisoformat(event.timestamp) for event in events if event.timestamp]
    return sum((times[-1] - moment).total_seconds() <= BURST_SECONDS for moment in times)


__all__ = ["REDUNDANT_REQUESTS", "RULE_IDS", "SLOW_RESPONSE", "PerformanceOracle"]
