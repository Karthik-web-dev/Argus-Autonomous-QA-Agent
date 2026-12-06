from __future__ import annotations

import json
import re
from xml.etree import ElementTree as ET

from argus_contracts.models import (
    BugReport,
    ConsoleEvent,
    Evidence,
    NetworkEvent,
    ReproductionResult,
    Step,
    TestCase,
    TestResult,
)

from argus.reporter.exporters import MARKDOWN_SECTIONS, report_markdown, write_exports

TARGET = "http://shop.test/"


def _evidence(case_id: str, actual: str) -> Evidence:
    return Evidence(
        steps=[Step(action="fill", locator='role=textbox[name="Email"]', value="a@b.test"),
               Step(action="click", locator='role=button[name="Submit order"]')],
        expected="The order is saved.", actual=actual, failure_kind="assertion",
        network=[NetworkEvent(method="POST", url="http://shop.test/api/orders", status=500)],
        console=[ConsoleEvent(level="error", message="Failed to load resource: 500")],
        screenshots=[f"C:/runs/r1/artifacts/{case_id}/screenshots/step-001.png"],
        trace_path=f"C:/runs/r1/artifacts/{case_id}/trace.zip",
        reproduction=ReproductionResult(attempts=2, successes=2),
    )


def _report(case_id: str = "checkout", title: str = "Order fails | silently") -> BugReport:
    return BugReport(id=f"report-{case_id}", severity="P1", title=title, category="functional",
                     steps=_evidence(case_id, "x").steps, expected="The order is saved.",
                     actual="POST /api/orders returned HTTP 500.", evidence=_evidence(case_id, "HTTP 500"),
                     playwright_repro_path=f"tests/repro/{case_id}.spec.ts", affected_paths=["/api/orders"])


def _case(case_id: str, source: str = "spec") -> TestCase:
    return TestCase(id=case_id, journey=f"Journey {case_id}", description="d", source=source,
                    category="journey" if source == "spec" else "edge_case")


def _run(tmp_path, reports):
    results = [TestResult(test_id="checkout", verdict="FAIL", evidence=_evidence("checkout", "HTTP 500"),
                          duration_ms=1500),
               TestResult(test_id="browse", verdict="PASS", evidence=Evidence(), duration_ms=800),
               TestResult(test_id="playbook-x", verdict="INCONCLUSIVE",
                          evidence=Evidence(actual="Page does not exist (HTTP 404)"), duration_ms=10)]
    cases = [_case("checkout"), _case("browse"), _case("playbook-x", "playbook")]
    return write_exports(reports, tmp_path, target_url=TARGET, run_id="r1", results=results, cases=cases)


def test_every_export_is_written_per_run(tmp_path):
    written = _run(tmp_path, [_report()])
    for name in ("bug_reports.json", "bug_reports.md", "junit.xml", "bug_report.html"):
        assert (tmp_path / name).is_file(), name
    issues = list((tmp_path / "github_issues").glob("*.md"))
    assert len(issues) == 1 and issues[0].name.startswith("01-order-fails")
    assert json.loads((tmp_path / "bug_reports.json").read_text("utf-8"))[0]["id"] == "report-checkout"
    assert set(written) >= {"json", "markdown", "junit", "html"}


def test_run_with_no_bugs_still_writes_every_file(tmp_path):
    _run(tmp_path, [])
    assert "No bug passed" in (tmp_path / "bug_reports.md").read_text("utf-8")
    assert json.loads((tmp_path / "bug_reports.json").read_text("utf-8")) == []
    assert (tmp_path / "junit.xml").is_file() and (tmp_path / "bug_report.html").is_file()


def test_markdown_conforms_to_the_report_schema():
    report = _report()
    text = report_markdown(report, target_url=TARGET)
    headings = re.findall(r"^### (.+)$", text, re.MULTILINE)
    assert headings == list(MARKDOWN_SECTIONS)
    assert text.startswith(f"## [{report.severity}] {report.title}\n")
    fields = dict(re.findall(r"^\| ([^|]+?) \| (.+) \|$", text, re.MULTILINE))
    assert fields["ID"] == f"`{report.id}`"
    assert fields["Severity"].startswith(report.severity)
    assert fields["Reproduced"].startswith("2/2")
    steps = re.findall(r"^\d+\. ", text, re.MULTILINE)
    assert len(steps) == len(report.steps)
    section = {name: body.strip() for name, body in re.findall(r"^### (.+?)\n\n(.*?)(?=^### |\Z)", text, re.MULTILINE | re.DOTALL)}
    assert section["Expected"] == report.expected
    assert section["Actual"] == report.actual
    assert "`POST http://shop.test/api/orders` returned HTTP 500" in section["Evidence"]
    # Raw report text must not break the Markdown table.
    assert "Order fails | silently" in text.splitlines()[0]


def test_github_issue_has_title_and_labels_front_matter(tmp_path):
    _run(tmp_path, [_report()])
    issue = next((tmp_path / "github_issues").glob("*.md")).read_text("utf-8")
    front = issue.split("---\n")[1]
    assert json.loads(front.split("title: ", 1)[1].splitlines()[0]) == "[P1] Order fails | silently"
    assert json.loads(front.split("labels: ", 1)[1].splitlines()[0]) == [
        "bug", "argus", "severity:high", "functional"]
    assert "## Steps to reproduce" in issue and "run `r1`" in issue


def test_junit_xml_has_the_shape_github_actions_reporters_read(tmp_path):
    _run(tmp_path, [_report()])
    root = ET.parse(tmp_path / "junit.xml").getroot()
    assert root.tag == "testsuites"
    assert (root.get("tests"), root.get("failures"), root.get("skipped"), root.get("errors")) == ("3", "1", "1", "0")
    suites = {suite.get("name"): suite for suite in root.findall("testsuite")}
    assert set(suites) == {"journeys", "edge-cases"}
    for suite in suites.values():
        assert int(suite.get("tests")) == len(suite.findall("testcase"))
        for case in suite.findall("testcase"):
            assert case.get("classname") and case.get("name") and float(case.get("time")) >= 0
    failure = suites["journeys"].find("testcase/failure")
    assert failure.get("message") == "HTTP 500" and failure.get("type") == "assertion"
    assert "Bug report: report-checkout [P1]" in failure.text
    skipped = suites["edge-cases"].find("testcase/skipped")
    assert "HTTP 404" in skipped.get("message")


def test_html_summary_follows_the_document_layout(tmp_path):
    _run(tmp_path, [_report(), _report("other", "Broken image")])
    page = (tmp_path / "bug_report.html").read_text("utf-8")
    assert page.count('class="page"') == 3  # overview + one page per bug
    for text in ("Bugs in this report", "Bugs at a glance", "BUG-01", "BUG-02", "How it was verified",
                 "Severity levels", "Steps to reproduce"):
        assert text in page
