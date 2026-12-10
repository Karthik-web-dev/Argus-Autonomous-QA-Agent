"""Deterministic issue grouping by symptom and affected surface."""

from __future__ import annotations

import re
from collections import OrderedDict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

from argus_contracts.models import BugReport, Evidence, Finding

from argus.oracles.common import crash_input
from argus.oracles.headers import RULE_IDS as HEADER_RULE_IDS
from argus.oracles.performance import RULE_IDS as PERFORMANCE_RULE_IDS


@dataclass(frozen=True)
class DeduplicatedGroup:
    """One representative report with the union of reports' affected paths."""

    report: BugReport | dict[str, Any]
    duplicate_ids: tuple[str, ...]


def deduplicate(
    reports: Iterable[BugReport | Mapping[str, Any]],
    *,
    findings: Mapping[str, Finding] | None = None,
) -> list[DeduplicatedGroup]:
    """Group reports by ``symptom_signature`` and affected surface.

    Pass findings keyed by finding ID to resolve signatures via the evidence
    finding ID. Otherwise legacy reports use their title as a
    compatibility fallback. Paths are merged as an ordered, de-duplicated
    union. The first report remains the representative and receives merged
    paths without mutating its input.
    """
    groups: OrderedDict[tuple[str, str], list[BugReport | dict[str, Any]]] = OrderedDict()
    for value in reports:
        report = value if isinstance(value, BugReport) else dict(value)
        if isinstance(report, BugReport):
            report_evidence = report.evidence.finding_id
        else:
            evidence_data = report.get("evidence")
            report_evidence = evidence_data.get("finding_id") if isinstance(evidence_data, Mapping) else None
        source_finding = (findings or {}).get(report_evidence or "")
        signature = (
            _get(report, "symptom_signature")
            or (source_finding.symptom_signature if source_finding else None)
            or _get(report, "title")
            or ""
        )
        paths = _get(report, "affected_paths", []) or []
        surface = _get(report, "affected_surface") or _surface_from_paths(paths)
        surface_key = _surface_from_paths(paths) or str(surface).casefold().strip()
        groups.setdefault((str(signature).casefold().strip(), surface_key), []).append(report)

    result: list[DeduplicatedGroup] = []
    for group in groups.values():
        representative = group[0]
        paths = list(dict.fromkeys(
            str(path)
            for item in group
            for path in (_get(item, "affected_paths", []) or [])
        ))
        if isinstance(representative, BugReport):
            merged = representative.model_copy(update={"affected_paths": paths})
        else:
            merged = {**representative, "affected_paths": paths}
        ids = tuple(str(_get(item, "id")) for item in group[1:] if _get(item, "id") is not None)
        result.append(DeduplicatedGroup(report=merged, duplicate_ids=ids))
    return result


def deduplicate_findings(
    findings: Iterable[Finding],
    evidence: Mapping[str, Evidence] | None = None,
) -> list[list[Finding]]:
    """Group findings by exact symptom and surface, then by root cause when evidence is given.

    One broken resource is often seen several ways: a console "Failed to load resource
    (404)", the broken-images check, the console-errors check. With ``evidence`` (keyed by
    finding id), groups whose findings point at the same failing request (method-free path
    and status) are merged, and the most descriptive finding leads the group (see
    ``_ORACLE_RANK``). Findings with no failing request keep their own group.
    """
    groups: OrderedDict[tuple[str, str], list[Finding]] = OrderedDict()
    for finding in findings:
        surface = _surface_from_paths(finding.affected_paths)
        groups.setdefault((finding.symptom_signature.casefold().strip(), surface), []).append(finding)
    if not evidence:
        return [sorted(group, key=lambda item: _ORACLE_RANK.get(item.oracle_id, 5))
                for group in _fold_console_symptoms(list(groups.values()))]

    merged: list[list[Finding]] = []
    by_cause: dict[tuple[str, int], int] = {}
    for group in groups.values():
        causes = set()
        for finding in group:
            item = evidence.get(finding.id)
            if item is not None and finding.oracle_id not in _PASSIVE_ORACLES:
                causes |= root_causes(finding, item) | script_error_causes(finding, item)
        target = next((by_cause[cause] for cause in sorted(causes) if cause in by_cause), None)
        if target is None:
            merged.append(list(group))
            target = len(merged) - 1
        else:
            merged[target].extend(group)
        for cause in causes:
            by_cause.setdefault(cause, target)
    merged = _fold_console_symptoms(merged)
    # Most descriptive first; Python's sort is stable, so ties keep discovery order.
    return [sorted(group, key=lambda item: _ORACLE_RANK.get(item.oracle_id, 5)) for group in merged]


#: Which finding best describes a shared root cause: "the page said it worked but the
#: order failed" beats "HTTP 500", which beats a named check, which beats a console line.
_ORACLE_RANK = {"blank-error-page": 0, "correlation": 0, "http-status": 1, "spec-assertion": 2, "invariant": 3, "console-error": 4}
#: Origin-wide and performance rules that any test can trip: never a side effect or cause of that test's failure.
_PASSIVE_ORACLES = frozenset({*HEADER_RULE_IDS, *PERFORMANCE_RULE_IDS})
_URL = re.compile(r"(?:https?://)?(?:localhost|127\.0\.0\.1|[\w.-]+\.\w{2,})(?::\d+)?(/[^\s'\"),;]*)")
#: A path named right after an HTTP method, with no host ("POST /api/tickets returned 500").
_METHOD_PATH = re.compile(r"\b(?:GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\s+(/[^\s'\"),;?#]*)")
_STATUS = re.compile(r"(?:status of|HTTP)\s*(\d{3})")


_CASE_DIR = re.compile(r"[\\/]artifacts[\\/]+([^\\/]+)[\\/]+[^\\/]+$")


def _case_of(finding: Finding) -> str | None:
    match = _CASE_DIR.search(str(finding.evidence_ref or ""))
    return match.group(1) if match else None


def _fold_console_symptoms(groups: list[list[Finding]]) -> list[list[Finding]]:
    """A console-only group ("Failed to load resource: 400") raised by the same test as a
    stronger finding is a side effect of that finding, not a bug of its own: fold it in."""
    lead_by_case: dict[str, int] = {}
    for index, group in enumerate(groups):
        if any(item.oracle_id != "console-error" and item.oracle_id not in _PASSIVE_ORACLES for item in group):
            for item in group:
                case = _case_of(item)
                if case:
                    lead_by_case.setdefault(case, index)
    folded: dict[int, list[Finding]] = {index: list(group) for index, group in enumerate(groups)}
    for index, group in enumerate(groups):
        if all(item.oracle_id == "console-error" and item.actual.startswith("Failed to load resource")
               for item in group):
            cases = {_case_of(item) for item in group}
            # Only when one test raised it; a resource failing across many tests is its own bug.
            target = lead_by_case.get(next(iter(cases))) if len(cases) == 1 and None not in cases else None
            if target is not None and target != index:
                folded[target].extend(folded.pop(index))
    return [group for _, group in sorted(folded.items())]


#: "one click sent POST /api/orders 2 times": the bug is the repeat, however each request ended.
_REPEATED_REQUEST = re.compile(r"\bsent (?:GET|POST|PUT|PATCH|DELETE) \S+ \d+ times|\bsent duplicate [A-Z]+ requests")


def root_causes(finding: Finding, evidence: Evidence) -> set[tuple[str, int]]:
    """The failing requests (path, status) a finding is about; empty when it is not about one.

    A crash on special input (a quote, say) names it after the path, so two different
    crashes of one endpoint stay two bugs."""
    if _REPEATED_REQUEST.search(finding.actual or ""):
        return set()
    failing = [event for event in evidence.network
               if event.status is not None and event.status >= 400]
    if not failing:
        return set()
    text = f"{finding.actual} {evidence.actual or ''}"
    named_paths = {match.rstrip(".") for match in _URL.findall(text) + _METHOD_PATH.findall(text)}
    if named_paths:
        chosen = [event for event in failing if urlparse(event.url).path in named_paths]
    else:
        statuses = {int(code) for code in _STATUS.findall(text)}
        if statuses:
            chosen = [event for event in failing if event.status in statuses]
        elif finding.oracle_id == "correlation":
            chosen = [event for event in failing if event.status >= 500]
        else:
            chosen = []
    return {(" ".join(filter(None, (urlparse(event.url).path, crash_input(event)))), int(event.status))
            for event in chosen}


_SCRIPT_ERROR_PREFIX = re.compile(r"^(?:Uncaught\s+)?(?:TypeError|ReferenceError|RangeError|SyntaxError|Error):\s*")


def script_error_causes(finding: Finding, evidence: Evidence) -> set[tuple[str, int]]:
    """Uncaught script errors (not failed loads) the finding reports, as shared root causes.

    The same exception is often caught twice, by a payload check ("New browser error
    after test input: ...") and by the console oracle; both name the same message.
    """
    text = finding.actual or ""
    causes = set()
    for event in evidence.console:
        if event.level != "error" or event.message.startswith("Failed to load resource"):
            continue
        message = _SCRIPT_ERROR_PREFIX.sub("", event.message.strip())[:160]
        if len(message) >= 12 and message in text:
            causes.add((f"script-error:{message}", 0))
    return causes


def _get(report: BugReport | Mapping[str, Any], name: str, default: Any = None) -> Any:
    if isinstance(report, BugReport):
        if name == "symptom_signature":
            return getattr(report, name, None)
        if name == "affected_surface":
            return None
        return getattr(report, name, default)
    return report.get(name, default)


def _surface_from_paths(paths: Iterable[str] | None) -> str:
    """Return a stable surface key, using the first path segment as boundary."""
    normalized = sorted({str(path).strip().casefold().strip("/") for path in (paths or []) if str(path).strip()})
    return "/".join(path.split("/")[0] for path in normalized)
