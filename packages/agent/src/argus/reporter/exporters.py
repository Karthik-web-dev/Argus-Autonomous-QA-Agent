"""Export a run's reports in formats that can leave the tool (C-09).

Every run writes, into its ``reports/`` folder:

* ``bug_reports.json``   machine-readable reports (the ``BugReport`` contract)
* ``bug_reports.md``     every report as Markdown, one section per bug
* ``github_issues/``     one GitHub-issue-ready Markdown file per bug
* ``junit.xml``          every executed test as JUnit, failures carry the bug report
* ``bug_report.html``    static HTML summary (and ``bug_report.pdf`` from it)

The Markdown follows one fixed layout (see ``MARKDOWN_SECTIONS``) so other tools and
the tests can read it back.
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from xml.etree import ElementTree as ET

from argus_contracts.models import BugReport, TestCase, TestResult

from argus.recorded.runs import recorded_marker
from argus.reporter.plain_language import describe_step

#: Section headings every Markdown report has, in this order.
MARKDOWN_SECTIONS = ("Summary", "Steps to reproduce", "Expected", "Actual", "Evidence")

_SEVERITY_LABELS = {"P0": "critical", "P1": "high", "P2": "medium", "P3": "low"}


# --------------------------------------------------------------------------- Markdown

def report_markdown(report: BugReport, *, target_url: str = "", heading: str = "##") -> str:
    """One bug as Markdown with the fixed sections in ``MARKDOWN_SECTIONS``."""
    evidence = report.evidence
    reproduction = evidence.reproduction
    lines = [f"{heading} [{report.severity}] {report.title}", ""]
    lines += [
        f"{heading}# Summary", "",
        "| Field | Value |", "| --- | --- |",
        f"| ID | `{report.id}` |",
        f"| Severity | {report.severity} ({_SEVERITY_LABELS[report.severity]}) |",
        f"| Category | {_cell(report.category)} |",
        f"| Reproduced | {reproduction.successes}/{reproduction.attempts} in fresh browser contexts |",
        f"| Verified by | {'Red Team' if report.verified_by == 'red_team' else 'Evidence Gate'} |",
    ]
    if report.affected_paths:
        lines.append(f"| Affected paths | {_cell(', '.join(report.affected_paths))} |")
    lines += ["", f"{heading}# Steps to reproduce", ""]
    if report.steps:
        lines += [f"{index}. {describe_step(step, target_url)}" for index, step in enumerate(report.steps, 1)]
    else:
        lines.append("No reproduction steps were captured.")
    lines += ["", f"{heading}# Expected", "", report.expected or "Not stated.",
              "", f"{heading}# Actual", "", report.actual or evidence.actual or "Not recorded.",
              "", f"{heading}# Evidence", ""]
    failed = [event for event in evidence.network if event.status is not None and event.status >= 400]
    errors = [event for event in evidence.console if event.level == "error"]
    lines += [f"- Failed request: `{event.method} {event.url}` returned HTTP {event.status}" for event in failed[:5]]
    lines += [f"- Console error: `{_inline(event.message[:300])}`" for event in errors[:5]]
    lines += [f"- Screenshot: `{path}`" for path in evidence.screenshots[-3:]]
    if evidence.trace_path:
        lines.append(f"- Playwright trace: `{evidence.trace_path}`")
    if report.playwright_repro_path:
        lines.append(f"- Repro test: `{report.playwright_repro_path}`")
    if not (failed or errors or evidence.screenshots or evidence.trace_path or report.playwright_repro_path):
        lines.append("- No extra evidence was captured.")
    return "\n".join(lines) + "\n"


def reports_markdown(reports: Sequence[BugReport], *, target_url: str, run_id: str, note: str = "") -> str:
    header = [f"# Argus bug report: {target_url}", "",
              f"Run `{run_id}`, generated {_now()}. {len(reports)} bug(s) found.", ""]
    if note:
        header += [f"_{note}_", ""]
    if not reports:
        header.append("No bug passed the Evidence Gate in this run.")
    return "\n".join(header) + "\n" + "\n".join(
        report_markdown(report, target_url=target_url) for report in reports)


def github_issue_markdown(report: BugReport, *, target_url: str, run_id: str) -> str:
    """A file ``gh issue create --title ... --body-file`` (or a paste) can use as is.

    The YAML front matter carries the title and labels; the body is the report."""
    labels = ["bug", "argus", f"severity:{_SEVERITY_LABELS[report.severity]}", report.category]
    front = ["---", f"title: {json.dumps(f'[{report.severity}] {report.title}')}",
             f"labels: {json.dumps(labels)}", "---", ""]
    body = report_markdown(report, target_url=target_url, heading="##").split("\n", 2)[2]
    footer = ["", "---", f"_Filed by Argus from run `{run_id}` against {target_url}._", ""]
    return "\n".join(front) + body + "\n".join(footer)


# --------------------------------------------------------------------------- JUnit

def junit_xml(results: Sequence[TestResult], cases: Sequence[TestCase], reports: Sequence[BugReport],
              *, run_id: str, target_url: str) -> str:
    """JUnit XML in the shape GitHub Actions test reporters read.

    FAIL is a ``<failure>``, INCONCLUSIVE is ``<skipped>`` with the reason, PASS is empty.
    A failure names the bug report filed for it when there is one."""
    from argus.reporter.outcome import explained

    results = explained(results, cases, target_url)
    by_case = {case.id: case for case in cases}
    report_by_case: dict[str, BugReport] = {}
    for report in reports:
        case_id = _case_of(report)
        if case_id:
            report_by_case.setdefault(case_id, report)
    suites: dict[str, list[TestResult]] = {}
    for result in results:
        case = by_case.get(result.test_id)
        suites.setdefault(_suite_name(case), []).append(result)

    root = ET.Element("testsuites", name=f"Argus run {run_id}")
    totals = {"tests": 0, "failures": 0, "skipped": 0, "time": 0.0}
    for suite_name, items in suites.items():
        suite = ET.SubElement(root, "testsuite", name=suite_name)
        failures = skipped = 0
        seconds = 0.0
        for result in items:
            case = by_case.get(result.test_id)
            elapsed = result.duration_ms / 1000
            seconds += elapsed
            node = ET.SubElement(suite, "testcase", classname=f"argus.{suite_name}",
                                 name=_clean(case.journey if case else result.test_id),
                                 time=f"{elapsed:.3f}")
            node.set("file", result.test_id)
            message = _clean(result.evidence.actual or "")
            if result.verdict == "FAIL":
                failures += 1
                report = report_by_case.get(result.test_id)
                failure = ET.SubElement(node, "failure", message=message[:500] or "Test failed",
                                        type=result.evidence.failure_kind or "assertion")
                detail = [f"Target: {target_url}", f"Test: {result.test_id}"]
                if report is not None:
                    detail.append(f"Bug report: {report.id} [{report.severity}] {report.title}")
                detail += [f"{index}. {describe_step(step, target_url)}"
                           for index, step in enumerate(result.evidence.steps, 1)]
                detail.append(f"Expected: {result.evidence.expected}")
                detail.append(f"Actual: {result.evidence.actual}")
                failure.text = _clean("\n".join(detail))
            elif result.verdict == "INCONCLUSIVE":
                skipped += 1
                ET.SubElement(node, "skipped", message=message[:500] or "Inconclusive")
        suite.set("tests", str(len(items)))
        suite.set("failures", str(failures))
        suite.set("errors", "0")
        suite.set("skipped", str(skipped))
        suite.set("time", f"{seconds:.3f}")
        totals["tests"] += len(items)
        totals["failures"] += failures
        totals["skipped"] += skipped
        totals["time"] += seconds
    root.set("tests", str(totals["tests"]))
    root.set("failures", str(totals["failures"]))
    root.set("errors", "0")
    root.set("skipped", str(totals["skipped"]))
    root.set("time", f"{totals['time']:.3f}")
    ET.indent(root)
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="unicode") + "\n"


# --------------------------------------------------------------------------- all files

def write_exports(reports: Sequence[BugReport], reports_dir: Path, *, target_url: str, run_id: str,
                  results: Sequence[TestResult] = (), cases: Sequence[TestCase] = ()) -> dict[str, Path]:
    """Write every export for a run. The PDF is rendered by ``reporter.document``."""
    reports_dir.mkdir(parents=True, exist_ok=True)
    written: dict[str, Path] = {}
    marker = recorded_marker(reports_dir.parent)
    note = f"Recorded model responses from {marker['recorded_at'][:10]}. The browser tests ran live." if marker else ""

    def put(key: str, path: Path, text: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        written[key] = path

    put("json", reports_dir / "bug_reports.json",
        json.dumps([item.model_dump(mode="json") for item in reports], indent=2) + "\n")
    put("markdown", reports_dir / "bug_reports.md",
        reports_markdown(reports, target_url=target_url, run_id=run_id, note=note))
    issues = reports_dir / "github_issues"
    for stale in issues.glob("*.md") if issues.is_dir() else ():
        stale.unlink()
    for index, report in enumerate(reports, 1):
        put(f"issue:{report.id}", issues / f"{index:02d}-{_slug(report.title)}.md",
            github_issue_markdown(report, target_url=target_url, run_id=run_id))
    put("junit", reports_dir / "junit.xml",
        junit_xml(results, cases, reports, run_id=run_id, target_url=target_url))
    from argus.reporter.document import build_report_html

    put("html", reports_dir / "bug_report.html",
        build_report_html(list(reports), target_url=target_url, run_id=run_id, note=note))
    return written


# --------------------------------------------------------------------------- helpers

_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def _case_of(report: BugReport) -> str | None:
    for path in (report.evidence.trace_path, *report.evidence.screenshots):
        if path:
            parts = re.split(r"[\\/]+", path)
            if "artifacts" in parts:
                index = len(parts) - 1 - parts[::-1].index("artifacts")
                if index + 1 < len(parts):
                    return parts[index + 1]
    return None


def _suite_name(case: TestCase | None) -> str:
    if case is None:
        return "tests"
    if case.source == "playbook":
        return "security" if case.category == "security" else "edge-cases"
    return "journeys"


def _clean(text: str) -> str:
    """XML 1.0 cannot carry most control characters; drop them."""
    return _CONTROL.sub("", text)


def _cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


def _inline(text: str) -> str:
    return text.replace("`", "'").replace("\n", " ")


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.casefold()).strip("-")[:60] or "bug"


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC")
