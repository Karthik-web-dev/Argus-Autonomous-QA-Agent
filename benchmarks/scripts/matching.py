"""Benchmark matching and metrics: which planted bug, if any, each reported bug is.

Pure functions with no I/O, so the rule can be unit-tested (see
packages/agent/tests/test_benchmark_matching.py) and documented in docs/benchmark.md.

A report MATCHES a manifest bug when all of these hold:
  1. same app;
  2. same place: one of the report's routes matches one of the bug's routes, or the
     report and the bug name the same journey;
  3. same symptom class: the report shows at least one signal of the bug's class
     (benchmarks/classes.json).
A matched bug is FOUND when the report also reproduced in at least 4 of 5 replays.
A human override (benchmarks/overrides.json) beats the rule either way.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

MIN_REPLAYS = 5
MIN_REPRODUCED = 4

_METHOD = re.compile(r"^(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\s+", re.IGNORECASE)
_PARAM = re.compile(r"^(:[^/]+|\{[^/]+\})$")


# --------------------------------------------------------------------------- routes

def normalize_route(value: str) -> str:
    """Path only: no method, origin, query, fragment or trailing slash; lower-case."""
    text = _METHOD.sub("", (value or "").strip())
    if "://" in text:
        text = urlsplit(text).path
    text = text.split("?", 1)[0].split("#", 1)[0]
    if not text.startswith("/"):
        text = "/" + text
    if len(text) > 1:
        text = text.rstrip("/")
    return text.lower()


def route_matches(pattern: str, route: str) -> bool:
    """``pattern`` may use ':param' or '{param}' for one non-empty path segment."""
    want = normalize_route(pattern).split("/")
    got = normalize_route(route).split("/")
    if len(want) != len(got):
        return False
    return all(_PARAM.match(w) and g or w == g for w, g in zip(want, got))


# ------------------------------------------------------------------------- reports

@dataclass(frozen=True)
class Candidate:
    """What the matcher needs from one reported bug."""

    id: str
    app: str
    routes: frozenset[str]
    signals: frozenset[str]
    journey: str | None = None
    replay_attempts: int = 0
    replay_successes: int = 0


def report_signals(report: Mapping[str, Any]) -> set[str]:
    """Signals a BugReport shows: its oracle/check ids, assertion actions and derived tags."""
    signals: set[str] = set()
    for key in ("oracle_id", "check_id", "category"):
        if report.get(key):
            signals.add(str(report[key]))
    evidence = report.get("evidence") or {}
    steps = evidence.get("steps") or report.get("steps") or []
    failed = evidence.get("failed_step_index")
    if isinstance(failed, int) and 0 <= failed < len(steps):
        chosen = [steps[failed]]
    else:
        chosen = steps
    signals.update(step["action"] for step in chosen
                   if str(step.get("action", "")).startswith("assert"))
    if any((event.get("status") or 0) >= 500 for event in evidence.get("network") or []):
        signals.add("http-5xx")
    if any(event.get("level") in ("error", "pageerror") or event.get("type") in ("error", "pageerror")
           for event in evidence.get("console") or []):
        signals.add("console-error")
    return signals


def report_routes(report: Mapping[str, Any]) -> set[str]:
    """Routes a BugReport touched: goto targets, affected paths and failing requests."""
    routes = {str(path) for path in report.get("affected_paths") or []}
    evidence = report.get("evidence") or {}
    for step in evidence.get("steps") or report.get("steps") or []:
        if step.get("action") == "goto" and step.get("value"):
            routes.add(str(step["value"]))
    for event in evidence.get("network") or []:
        if (event.get("status") or 0) >= 400 and event.get("url"):
            routes.add(str(event["url"]))
    return {normalize_route(route) for route in routes}


def candidate_from_report(report: Mapping[str, Any], app: str) -> Candidate:
    reproduction = (report.get("evidence") or {}).get("reproduction") or {}
    return Candidate(
        id=str(report["id"]),
        app=app,
        routes=frozenset(report_routes(report)),
        signals=frozenset(report_signals(report)),
        journey=report.get("journey_id"),
        replay_attempts=int(reproduction.get("attempts") or 0),
        replay_successes=int(reproduction.get("successes") or 0),
    )


# ------------------------------------------------------------------------ matching

def class_signals(classes: Iterable[Mapping[str, Any]]) -> dict[str, frozenset[str]]:
    return {entry["id"]: frozenset(entry["signals"]) for entry in classes}


def same_place(bug: Mapping[str, Any], candidate: Candidate) -> bool:
    if bug.get("journey") and candidate.journey and bug["journey"] == candidate.journey:
        return True
    return any(route_matches(pattern, route)
               for pattern in bug["routes"] for route in candidate.routes)


def same_symptom(bug: Mapping[str, Any], candidate: Candidate,
                 signals_by_class: Mapping[str, frozenset[str]]) -> bool:
    return bool(signals_by_class.get(bug["class"], frozenset()) & candidate.signals)


def matches(bug: Mapping[str, Any], candidate: Candidate,
            signals_by_class: Mapping[str, frozenset[str]]) -> bool:
    """The matching rule: same app AND same place AND same symptom class."""
    return (bug["app"] == candidate.app
            and same_place(bug, candidate)
            and same_symptom(bug, candidate, signals_by_class))


def reproduced(candidate: Candidate, *, min_replays: int = MIN_REPLAYS,
               min_reproduced: int = MIN_REPRODUCED) -> bool:
    return candidate.replay_attempts >= min_replays and candidate.replay_successes >= min_reproduced


# ------------------------------------------------------------------------ outcomes

SecondOpinion = Callable[[Mapping[str, Any], Candidate], bool | None]


@dataclass
class Outcome:
    candidate_id: str
    kind: str  # "match", "duplicate", "bonus", "false_positive", "needs_review"
    bug_id: str | None = None
    found: bool = False
    source: str = "rule"  # "rule", "override", "second_opinion"


@dataclass
class Assignment:
    outcomes: list[Outcome] = field(default_factory=list)

    def by_kind(self, kind: str) -> list[Outcome]:
        return [outcome for outcome in self.outcomes if outcome.kind == kind]


def assign(bugs: list[Mapping[str, Any]], candidates: list[Candidate],
           classes: Iterable[Mapping[str, Any]], *,
           overrides: Iterable[Mapping[str, Any]] = (),
           second_opinion: SecondOpinion | None = None) -> Assignment:
    """Label every candidate.

    Order: a human override wins; otherwise the rule; if the rule finds no match but some
    bug is in the same place, the optional second opinion may match it, else the
    candidate is marked ``needs_review`` (it counts as a false positive until a human
    adds an override). A second report of an already-matched bug is a ``duplicate``.
    """
    signals_by_class = class_signals(classes)
    bug_by_id = {bug["id"]: bug for bug in bugs}
    override_by_id = {str(entry["report_id"]): entry for entry in overrides}
    matched: set[str] = set()
    result = Assignment()

    for candidate in candidates:
        override = override_by_id.get(candidate.id)
        bug_id: str | None = None
        source = "rule"
        if override is not None:
            decision = override["decision"]
            source = "override"
            if decision in ("bonus", "false_positive"):
                result.outcomes.append(Outcome(candidate.id, decision, source=source))
                continue
            bug_id = override.get("bug_id") if decision == "match" else None
            if decision == "match" and bug_id not in bug_by_id:
                raise ValueError(f"override for {candidate.id} names unknown bug {bug_id!r}")
        else:
            hits = [bug for bug in bugs if matches(bug, candidate, signals_by_class)]
            # Prefer a bug nobody matched yet, then manifest order.
            hits.sort(key=lambda bug: bug["id"] in matched)
            if hits:
                bug_id = hits[0]["id"]
            else:
                nearby = [bug for bug in bugs
                          if bug["app"] == candidate.app and same_place(bug, candidate)]
                if nearby and second_opinion is not None:
                    for bug in nearby:
                        if second_opinion(bug, candidate):
                            bug_id, source = bug["id"], "second_opinion"
                            break
                if bug_id is None:
                    kind = "needs_review" if nearby else "false_positive"
                    result.outcomes.append(Outcome(candidate.id, kind, source=source))
                    continue

        if bug_id is None:  # override "no_match"
            result.outcomes.append(Outcome(candidate.id, "false_positive", source=source))
            continue
        kind = "duplicate" if bug_id in matched else "match"
        matched.add(bug_id)
        result.outcomes.append(Outcome(candidate.id, kind, bug_id=bug_id,
                                       found=reproduced(candidate), source=source))
    return result


# ------------------------------------------------------------------------- metrics

def _ratio(numerator: int, denominator: int) -> float:
    return numerator / denominator if denominator else 0.0


def metrics(bugs: list[Mapping[str, Any]], assignment: Assignment,
            classes: Iterable[Mapping[str, Any]] = ()) -> dict[str, Any]:
    """Every metric in docs/benchmark.md, for the bugs given (pass one split at a time)."""
    total_bugs = len(bugs)
    bug_ids = {bug["id"] for bug in bugs}
    matched_outcomes = [o for o in assignment.outcomes if o.kind in ("match", "duplicate")]
    matched_bugs = {o.bug_id for o in matched_outcomes if o.bug_id in bug_ids}
    found_bugs = {o.bug_id for o in matched_outcomes if o.found and o.bug_id in bug_ids}
    reports = len(assignment.outcomes)
    bonus = len(assignment.by_kind("bonus"))
    false_pos = len(assignment.by_kind("false_positive")) + len(assignment.by_kind("needs_review"))
    duplicates = len(assignment.by_kind("duplicate"))

    recall = _ratio(len(found_bugs), total_bugs)
    precision = _ratio(len(matched_outcomes) + bonus, reports)
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0

    per_class: dict[str, dict[str, int]] = {}
    for bug in bugs:
        row = per_class.setdefault(bug["class"], {"bugs": 0, "found": 0})
        row["bugs"] += 1
        row["found"] += bug["id"] in found_bugs
    family = {entry["id"]: entry["family"] for entry in classes}
    per_family: dict[str, dict[str, int]] = {}
    for cls, row in per_class.items():
        agg = per_family.setdefault(family.get(cls, "unknown"), {"bugs": 0, "found": 0})
        agg["bugs"] += row["bugs"]
        agg["found"] += row["found"]

    return {
        "bugs": total_bugs,
        "reports": reports,
        "found": len(found_bugs),
        "matched": len(matched_bugs),
        "matched_not_reproduced": len(matched_bugs - found_bugs),
        "bonus": bonus,
        "false_positives": false_pos,
        "needs_review": len(assignment.by_kind("needs_review")),
        "duplicates": duplicates,
        "recall": recall,
        "detection_rate": _ratio(len(matched_bugs), total_bugs),
        "precision": precision,
        "f1": f1,
        "false_positive_rate": _ratio(false_pos, reports),
        "duplicate_rate": _ratio(duplicates, len(matched_outcomes)),
        "classes_proven": sorted(cls for cls, row in per_class.items() if row["found"]),
        "per_class": per_class,
        "per_family": per_family,
        "missed": sorted(bug_ids - found_bugs),
    }
