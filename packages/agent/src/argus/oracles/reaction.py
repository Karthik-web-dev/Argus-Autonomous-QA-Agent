"""Page reaction rules (Bug-08): controls that do nothing, and errors shown as an empty page.

Both read the per-step chunks the tester collects from the temporal observer
(``argus.perception.temporal``) together with the recorded network events.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Any
from urllib.parse import urlsplit

from argus_contracts.models import Evidence, Finding, NetworkEvent

from .common import (
    Execution,
    is_ignored_resource,
    make_finding,
    normalize_endpoint,
    replay_ref_for,
)

DEAD_CONTROL = "dead-control"
BLANK_ERROR_PAGE = "blank-error-page"
RULE_IDS = (DEAD_CONTROL, BLANK_ERROR_PAGE)

#: "Nothing happened" is a judgement about what the observer can see, so the Red Team decides.
DEAD_CONTROL_CONFIDENCE = 0.5
#: Steps whose failure is reported here instead of by the spec oracle.
REACTION_STEPS = frozenset({"assert_control_responds", "assert_missing_page_explained"})
_CLICK_STEPS = frozenset({"click", "assert_control_responds"})
# These can work without changing anything on the page.
_INVISIBLE_RESULT = re.compile(r"\b(copy|print|share)\b", re.IGNORECASE)


def _chunks(evidence: Evidence) -> Iterator[tuple[int, dict[str, Any]]]:
    for chunk in evidence.animation_timeline or []:
        if isinstance(chunk, dict) and isinstance(index := chunk.get("step_index"), int) and index < len(evidence.steps):
            yield index, chunk


def control_label(trigger: dict[str, Any]) -> str:
    role = trigger.get("role") or {"a": "link"}.get(str(trigger.get("tag")), trigger.get("tag") or "control")
    name = str(trigger.get("name") or "").strip()
    return f'the "{name}" {role}' if name else f"an unnamed {role}"


def shows_effect(url: str) -> bool:
    """Whether a request to ``url`` means the control works. Analytics do not count; a
    navigation that Argus itself blocked (another site, a generated file) does."""
    from argus.safety.guard import was_blocked

    return was_blocked(url) or not is_ignored_resource(url)


def is_silent(click: dict[str, Any]) -> bool:
    """The observer saw no reaction to this click, and one was to be expected."""
    return (not click.get("changed") and not click.get("exempt")
            and not _INVISIBLE_RESULT.search(str((click.get("trigger") or {}).get("name") or "")))


def is_blank(page: dict[str, Any], status: int) -> bool:
    """An error needs words (or a described picture); any other page only has to show something."""
    if page.get("text") or page.get("described"):
        return False
    return status >= 400 or not page.get("drawn")


class ReactionOracle:
    """``dead-control`` and ``blank-error-page``."""

    oracle_id = "page-reaction"

    def evaluate(self, execution: Execution) -> list[Finding]:
        return [*self._dead_controls(execution), *self._blank_pages(execution)]

    @staticmethod
    def _finding(execution: Execution, step_index: int, **details: Any) -> Finding:
        # The signature leaves the step out: any test that meets the problem reports the same finding.
        finding = make_finding(execution, step_index=None, **details)
        return finding.model_copy(update={
            "replay_ref": replay_ref_for(execution.result.evidence.replay, step_index)})

    def _dead_controls(self, execution: Execution) -> list[Finding]:
        evidence = execution.result.evidence
        # Anything the app sent, and any error its handler raised (the console oracle reports that).
        busy_steps = {event.step_index for event in evidence.network if shows_effect(event.url)}
        busy_steps |= {event.step_index for event in evidence.console if event.level == "error"}
        silent: dict[str, tuple[int, dict[str, Any]]] = {}
        worked: set[str] = set()
        for index, chunk in _chunks(evidence):
            for click in chunk.get("clicks") or []:
                label = control_label(click.get("trigger") or {})
                if not is_silent(click) or index in busy_steps or chunk.get("side_effects"):
                    worked.add(label)
                elif evidence.steps[index].action in _CLICK_STEPS:
                    silent.setdefault(label, (index, click))
        return [self._finding(
            execution, index, oracle_id=DEAD_CONTROL, normalized_signal=label.casefold(),
            expected="Clicking an enabled button or link does something the user can notice.",
            actual=f"Clicking {label} did nothing: no request was sent, and the page, its address and the "
                   "keyboard focus did not change.",
            affected_path=urlsplit(str(click.get("url") or "")).path or "/",
            confidence=DEAD_CONTROL_CONFIDENCE,
        ) for label, (index, click) in silent.items() if label not in worked]

    def _blank_pages(self, execution: Execution) -> list[Finding]:
        evidence = execution.result.evidence
        findings: dict[str, Finding] = {}
        for index, chunk in _chunks(evidence):
            page = chunk.get("page")
            document = _last_document(evidence.network, index)
            if not page or document is None or not is_blank(page, document.status or 0):
                continue
            if document.status < 400 and not _is_known_page(evidence.steps[index].action, document):
                continue
            path = urlsplit(document.url).path or "/"
            findings.setdefault(path, self._finding(
                execution, index, oracle_id=BLANK_ERROR_PAGE,
                normalized_signal=normalize_endpoint(document.url),
                expected="Every page shows something, and an error page says what went wrong.",
                actual=f"GET {path} returned HTTP {document.status} and the page was empty.",
                affected_path=path,
            ))
        return list(findings.values())


def _last_document(network: list[NetworkEvent], step_index: int) -> NetworkEvent | None:
    """The page the step ended on. Headers are recorded only for the main page's own document."""
    documents = [event for event in network if event.step_index == step_index and event.response_headers is not None
                 and event.status is not None and not 300 <= event.status < 400]
    return documents[-1] if documents and documents[-1].status not in {204, 205} else None


def _is_known_page(action: str, document: NetworkEvent) -> bool:
    """A 200 counts only where the app itself led. A URL typed by a test may not be a page."""
    return action != "goto" and "html" in (document.response_headers or {}).get("content-type", "").lower()


__all__ = ["BLANK_ERROR_PAGE", "DEAD_CONTROL", "REACTION_STEPS", "RULE_IDS", "ReactionOracle",
           "control_label", "is_blank", "is_silent", "shows_effect"]
