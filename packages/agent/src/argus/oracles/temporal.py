"""Temporal oracles: findings from how a page behaved over time (A-05 observer data).

Each rule reads ``Evidence.animation_timeline``: per-step chunks collected by the tester
(``argus.perception.temporal.collect_temporal``). Every finding is low-confidence, so it
is only reported once the Red Team confirms it. The WAI-ARIA basis of each rule is in
``docs/temporal-rules.md``.

Focus rules are scoped by widget type on purpose: a dialog or menu must take focus, a
disclosure must keep it on its button. There is no rule that applies to every click.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from argus_contracts.models import Finding

from argus.perception.temporal import STUCK_LOADER_MS

from .common import Execution, make_finding

#: Temporal findings are heuristics about timing and intent; never report them unconfirmed.
TEMPORAL_CONFIDENCE = 0.5
#: A finite animation running this many times its declared duration is stuck.
STUCK_ANIMATION_FACTOR = 10
#: ...but never flag one that has run less than this, whatever it declared.
STUCK_ANIMATION_FLOOR_MS = 1000

RULE_IDS = (
    "temporal-stuck-loader",
    "temporal-silent-update",
    "temporal-stale-expanded",
    "temporal-focus-dialog",
    "temporal-focus-menu",
    "temporal-focus-disclosure",
)


def _chunks(execution: Execution) -> Iterator[dict[str, Any]]:
    for chunk in execution.result.evidence.animation_timeline or []:
        if isinstance(chunk, dict) and "page" not in chunk:
            yield chunk


def _label(element: dict[str, Any] | None) -> str:
    if not element:
        return "an element"
    name = (element.get("name") or "").strip()
    role = element.get("role") or element.get("tag") or "element"
    if name:
        return f'{role} "{name[:50]}"'
    return f"{role}#{element['id']}" if element.get("id") else role


def _key(element: dict[str, Any] | None) -> str:
    if not element:
        return "?"
    return f"{element.get('tag')}#{element.get('id') or ''}[{element.get('role') or ''}]{element.get('name') or ''}"


class TemporalOracle:
    """Stuck loaders, silent updates, stale aria-expanded, and widget-scoped focus rules."""

    oracle_id = "temporal"

    def evaluate(self, execution: Execution) -> list[Finding]:
        findings: list[Finding] = []
        for rule in (self._stuck, self._silent_updates, self._stale_expanded, self._focus):
            findings.extend(rule(execution))
        return findings

    def _finding(self, execution: Execution, rule: str, signal: str, step_index: int | None,
                 expected: str, actual: str) -> Finding:
        return make_finding(execution, oracle_id=rule, normalized_signal=signal, step_index=step_index,
                            expected=expected, actual=actual, confidence=TEMPORAL_CONFIDENCE)

    # Rule 1 -------------------------------------------------------------------------
    def _stuck(self, execution: Execution) -> list[Finding]:
        worst: dict[str, tuple[int, dict[str, Any]]] = {}
        for chunk in _chunks(execution):
            for item in chunk.get("tracked", []):
                running = float(item.get("running_ms") or 0)
                declared = item.get("declared_ms")
                if item.get("loader"):
                    stuck = running >= STUCK_LOADER_MS
                elif declared:
                    stuck = running >= max(STUCK_ANIMATION_FACTOR * float(declared), STUCK_ANIMATION_FLOOR_MS)
                else:
                    stuck = False  # an endless decorative animation is not a loader
                # A spinner inside an aria-busy region is one symptom: keep one loader per step.
                step = int(chunk.get("step_index", 0))
                key = f"loader@{step}" if item.get("loader") else f"{item.get('kind')}:{_key(item.get('element'))}"
                if stuck and (key not in worst or running > worst[key][1]["running_ms"]):
                    worst[key] = (step, item)
        findings = []
        for key, (step_index, item) in worst.items():
            what = {"busy": "A busy indicator (aria-busy)", "progressbar": "A progress bar"}.get(
                item.get("kind"), "A loading animation" if item.get("loader") else "An animation")
            seconds = item["running_ms"] / 1000
            declared = item.get("declared_ms")
            limit = (f"more than {STUCK_LOADER_MS / 1000:.0f} s" if item.get("loader")
                     else f"{STUCK_ANIMATION_FACTOR}x its declared {declared / 1000:.1f} s")
            findings.append(self._finding(
                execution, "temporal-stuck-loader", f"{item.get('kind')}:{_key(item.get('element'))}", step_index,
                expected="Loading indicators stop once the work finishes.",
                actual=(f"{what} on {_label(item.get('element'))} was still running after {seconds:.1f} s "
                        f"({limit})."),
            ))
        return findings

    # Rule 2 -------------------------------------------------------------------------
    def _silent_updates(self, execution: Execution) -> list[Finding]:
        findings, seen = [], set()
        for chunk in _chunks(execution):
            for update in chunk.get("text_updates", []):
                if update.get("announced") or update.get("focused"):
                    continue
                text = (update.get("text") or "").strip()
                if not text or text.casefold() in seen:
                    continue
                seen.add(text.casefold())
                findings.append(self._finding(
                    execution, "temporal-silent-update", f"{_key(update.get('element'))}:{text.casefold()}",
                    int(chunk.get("step_index", 0)),
                    expected="A message reporting the result of an action is announced to screen readers "
                             "(inside an aria-live, status or alert region, or focused).",
                    actual=f'"{text}" appeared after the action outside any live region, so screen-reader '
                           "users are not told.",
                ))
        return findings

    # Rule 3 -------------------------------------------------------------------------
    def _stale_expanded(self, execution: Execution) -> list[Finding]:
        findings = []
        for chunk in _chunks(execution):
            for reveal in chunk.get("reveals", []):
                before, after = reveal.get("expanded_before"), reveal.get("expanded_after")
                if before not in {"true", "false"} or after != before:
                    continue
                shown_before, shown_after = reveal.get("controlled_visible_before"), reveal.get("controlled_visible_after")
                toggled = shown_before is not None and shown_after is not None and shown_before != shown_after
                opened_popup = reveal.get("opened") in {"dialog", "menu"} and before == "false"
                if not (toggled or opened_popup):
                    continue
                state_now = "shown" if (shown_after if toggled else True) else "hidden"
                findings.append(self._finding(
                    execution, "temporal-stale-expanded", _key(reveal.get("trigger")),
                    int(chunk.get("step_index", 0)),
                    expected="A control's aria-expanded matches whether the content it controls is shown.",
                    actual=(f"After clicking {_label(reveal.get('trigger'))} the content it controls was "
                            f'{state_now}, but aria-expanded stayed "{after}".'),
                ))
        return findings

    # Rule 4 -------------------------------------------------------------------------
    def _focus(self, execution: Execution) -> list[Finding]:
        findings = []
        for chunk in _chunks(execution):
            step_index = int(chunk.get("step_index", 0))
            for reveal in chunk.get("reveals", []):
                trigger = _label(reveal.get("trigger"))
                where = "the page body (focus was lost)" if reveal.get("focus_on_body") else _label(reveal.get("focus"))
                opened = reveal.get("opened")
                if opened == "dialog" and not reveal.get("focus_in_opened"):
                    findings.append(self._finding(
                        execution, "temporal-focus-dialog", _key(reveal.get("trigger")), step_index,
                        expected="Opening a dialog moves keyboard focus into the dialog.",
                        actual=f"After {trigger} opened a dialog, focus stayed on {where}, outside the dialog.",
                    ))
                elif opened == "menu" and not reveal.get("focus_in_opened"):
                    findings.append(self._finding(
                        execution, "temporal-focus-menu", _key(reveal.get("trigger")), step_index,
                        expected="Opening a menu moves keyboard focus to an item in the menu.",
                        actual=f"After {trigger} opened a menu, focus stayed on {where}, outside the menu.",
                    ))
                elif opened is None and self._is_disclosure(reveal) and not reveal.get("focus_on_trigger"):
                    findings.append(self._finding(
                        execution, "temporal-focus-disclosure", _key(reveal.get("trigger")), step_index,
                        expected="Showing or hiding a disclosure keeps focus on its button.",
                        actual=f"After toggling {trigger}, focus moved to {where}.",
                    ))
        return findings

    @staticmethod
    def _is_disclosure(reveal: dict[str, Any]) -> bool:
        """A button with aria-expanded that shows/hides inline content (not a popup)."""
        if reveal.get("expanded_before") not in {"true", "false"}:
            return False
        if (reveal.get("haspopup") or "false") not in {"false", ""}:
            return False
        before, after = reveal.get("controlled_visible_before"), reveal.get("controlled_visible_after")
        return before is not None and after is not None and before != after


__all__ = ["RULE_IDS", "TEMPORAL_CONFIDENCE", "TemporalOracle"]
