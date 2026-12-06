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


def test_bundle_zips_reports_and_the_playwright_project(tmp_path):
    import io
    import zipfile

    from argus.reporter.bundle import build_bundle

    run_dir = tmp_path / "run"
    _run(run_dir / "reports", [_report()])
    (run_dir / "reports" / "bug_report.pdf").write_bytes(b"%PDF-1.4")
    (run_dir / "package.json").write_text("{}", "utf-8")
    (run_dir / "playwright.config.ts").write_text("export default {}", "utf-8")
    for rel in ("tests/repro/checkout.spec.ts", "tests/generated/browse.spec.ts",
                ".github/workflows/argus-tests.yml", "tests/node_modules/x/index.js"):
        (run_dir / rel).parent.mkdir(parents=True, exist_ok=True)
        (run_dir / rel).write_text("x", "utf-8")
    (run_dir / "artifacts").mkdir()
    (run_dir / "artifacts" / "trace.zip").write_bytes(b"big")

    names = set(zipfile.ZipFile(io.BytesIO(build_bundle(run_dir, run_id="r1", target_url=TARGET))).namelist())
    assert {"README.md", "bug_report.pdf", "bug_report.html", "bug_reports.md", "bug_reports.json",
            "junit.xml", "tests/package.json", "tests/playwright.config.ts",
            "tests/tests/repro/checkout.spec.ts", "tests/tests/generated/browse.spec.ts",
            "tests/.github/workflows/argus-tests.yml"} <= names
    assert any(name.startswith("github_issues/01-") for name in names)
    assert not any("node_modules" in name or name.startswith("artifacts") for name in names)


def test_pdf_points_at_the_failing_request_instead_of_generic_advice(tmp_path):
    _run(tmp_path, [_report()])
    page = (tmp_path / "bug_report.html").read_text("utf-8")
    assert "Where to look" in page and "Recommended action" not in page
    assert "The request <code>POST /api/orders</code> (HTTP 500)" in page


def test_where_to_look_ignores_unrelated_page_load_failures():
    from argus.reporter.document import _where, _where_to_look

    evidence = Evidence(network=[
        NetworkEvent(method="GET", url="http://shop.test/static/img/loaf.png", status=404),
        NetworkEvent(method="POST", url="http://shop.test/api/saved-baskets", status=201, step_index=0),
        NetworkEvent(method="POST", url="http://shop.test/api/saved-baskets", status=201, step_index=0)])
    report = BugReport(id="r", severity="P2", title="Double submit", category="functional",
                       expected="One save", evidence=evidence,
                       actual="Double activation sent duplicate POST requests to http://shop.test/api/saved-baskets")
    assert _where(report, TARGET) == "/api/saved-baskets"
    hint = _where_to_look(report, TARGET)
    assert "2 requests to <code>POST /api/saved-baskets</code>" in hint and "loaf" not in hint
