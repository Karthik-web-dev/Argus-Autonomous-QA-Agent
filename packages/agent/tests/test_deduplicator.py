from __future__ import annotations

from argus.reporter.deduplicator import deduplicate, deduplicate_findings
from argus.reporter.severity import apply_severity, confidence_score, severity_for
from argus_contracts.models import (
    BugReport,
    Evidence,
    Finding,
    GateResult,
    VerificationResult,
)


def _finding(finding_id: str, signature: str, paths: list[str], confidence: float = 0.8) -> Finding:
    return Finding(
        id=finding_id, oracle_id="http-status", symptom_signature=signature,
        confidence=confidence, evidence_ref=f"evidence/{finding_id}", affected_paths=paths,
    )


def _report(report_id: str, finding_id: str, title: str, paths: list[str]) -> BugReport:
    return BugReport(
        id=report_id, severity="P2", title=title, category="functional",
        expected="Expected", actual="Actual", evidence=Evidence(finding_id=finding_id),
        affected_paths=paths,
    )


def test_ten_duplicate_500_findings_merge_all_paths_into_one_group():
    findings = [
        _finding(f"finding-{index}", "POST /orders returned 500", [f"/orders/{index}"])
        for index in range(10)
    ]
    reports = [
        _report(f"BUG-{index}", finding.id, f"500 on request {index}", finding.affected_paths)
        for index, finding in enumerate(findings)
    ]

    groups = deduplicate(reports, findings={finding.id: finding for finding in findings})

    assert len(groups) == 1
    assert len(groups[0].report.affected_paths) == 10
    assert len(groups[0].duplicate_ids) == 9


def test_same_signature_on_different_surfaces_is_not_merged():
    findings = [
        _finding("one", "500", ["/orders/1"]),
        _finding("two", "500", ["/profiles/1"]),
    ]
    groups = deduplicate_findings(findings)
    assert len(groups) == 2


def test_fixture_category_severity_is_deterministic_and_override_wins():
    assert [severity_for(category) for category in (
        "security", "data_loss", "state_persistence", "functional", "cosmetic", "unknown",
    )] == ["P1", "P1", "P1", "P1", "P3", "P1"]
    assert severity_for("core_journey") == "P0"
    assert severity_for("edge_case") == "P2"
    assert severity_for("security", manual_override="P3") == "P3"


def test_confidence_combines_oracle_gate_and_red_team_verdict():
    finding = _finding("x", "symptom", ["/x"], confidence=0.8)
    gate = GateResult(
        finding_id="x", verdict="ACCEPTED", attempts=3, successes=2,
        threshold=2 / 3,
    )
    verification = VerificationResult(
        finding_id="x", verdict="CONFIRMED", attempts=1,
    )
    assert confidence_score(finding, gate, verification) == 0.8

    report = _report("r", "x", "failure", ["/x"])
    revised = apply_severity(
        report, finding=finding, gate=gate, verification=verification,
        manual_override="P1",
    )
    assert revised.severity == "P1"
    assert report.severity == "P2"


def _root_cause_case():
    from argus_contracts.models import ConsoleEvent, Evidence, NetworkEvent

    image = NetworkEvent(url="http://localhost:3101/static/img/loaf.png", status=404)
    orders = NetworkEvent(url="http://localhost:3101/api/orders", method="POST", status=500)
    deals = NetworkEvent(url="http://localhost:3101/deals", status=404)
    findings = [
        Finding(id="console-404", oracle_id="console-error", symptom_signature="s1", confidence=0.95,
                evidence_ref="e", actual="Failed to load resource: the server responded with a status of 404"),
        Finding(id="broken-image", oracle_id="spec-assertion", symptom_signature="s2", confidence=0.95,
                evidence_ref="e", actual="AssertionError: Broken images found: http://localhost:3101/static/img/loaf.png"),
        Finding(id="http-500", oracle_id="http-status", symptom_signature="s3", confidence=0.95,
                evidence_ref="e", actual="POST localhost:3101/api/orders returned HTTP 500."),
        Finding(id="false-success", oracle_id="correlation", symptom_signature="s4", confidence=0.9,
                evidence_ref="e", actual='The page showed a success message ("Order placed!")'),
        Finding(id="broken-link", oracle_id="spec-assertion", symptom_signature="s5", confidence=0.95,
                evidence_ref="e", actual="AssertionError: Internal links failed (1): http://localhost:3101/deals: HTTP 404"),
        Finding(id="coupon", oracle_id="console-error", symptom_signature="s6", confidence=0.95,
                evidence_ref="e", actual="Cannot read properties of undefined (reading 'percent')"),
    ]
    evidence = {
        "console-404": Evidence(network=[image], console=[ConsoleEvent(level="error", message="404")]),
        "broken-image": Evidence(network=[image]),
        "http-500": Evidence(network=[orders]),
        "false-success": Evidence(network=[orders]),
        "broken-link": Evidence(network=[deals]),
        "coupon": Evidence(),
    }
    return findings, evidence


def test_findings_about_the_same_failing_request_merge_into_one_bug():
    findings, evidence = _root_cause_case()
    groups = deduplicate_findings(findings, evidence)
    assert [[item.id for item in group] for group in groups] == [
        ["broken-image", "console-404"],     # the named check leads, the console line joins it
        ["false-success", "http-500"],       # "said it worked but failed" leads
        ["broken-link"],                     # a different 404 stays separate
        ["coupon"],                          # no failing request: its own bug
    ]


def test_without_evidence_grouping_is_by_exact_symptom_only():
    findings, _ = _root_cause_case()
    assert len(deduplicate_findings(findings)) == 6


def test_resource_error_raised_by_a_failing_test_folds_into_that_test_finding():
    def made(fid, oracle, actual, case):
        return Finding(id=fid, oracle_id=oracle, symptom_signature=fid, confidence=0.95,
                       evidence_ref=f"C:/runs/r1/artifacts/{case}/trace.zip", actual=actual)

    findings = [
        made("a", "spec-assertion", "Expected Full name to be invalid", "empty-name"),
        made("b", "console-error", "Failed to load resource: the server responded with a status of 400", "empty-name"),
        made("c", "console-error", "Failed to load resource: the server responded with a status of 404", "other"),
        made("d", "console-error", "Cannot read properties of undefined", "empty-name"),
    ]
    groups = [[item.id for item in group] for group in deduplicate_findings(findings)]
    assert groups == [["a", "b"], ["c"], ["d"]]


def test_finding_naming_a_bare_path_is_tied_to_that_request_only():
    """"POST /api/tickets returned 500" must not also claim another 500 on the page, which
    would merge two unrelated bugs and split this one from its own HTTP 500 finding."""
    from argus_contracts.models import NetworkEvent

    tickets = NetworkEvent(url="http://localhost:3102/api/tickets", method="POST", status=500)
    popular = NetworkEvent(url="http://localhost:3102/api/kb/popular", status=500)
    findings = [
        Finding(id="popular-console", oracle_id="console-error", symptom_signature="p", confidence=0.95,
                evidence_ref="e", actual="Failed to load resource: http://localhost:3102/api/kb/popular"),
        Finding(id="no-feedback", oracle_id="correlation", symptom_signature="c", confidence=0.9,
                evidence_ref="e", actual="POST /api/tickets returned HTTP 500 but the page gave no feedback"),
        Finding(id="http-500", oracle_id="http-status", symptom_signature="h", confidence=0.95,
                evidence_ref="e", actual="POST localhost:3102/api/tickets returned HTTP 500."),
    ]
    evidence = {
        "popular-console": Evidence(network=[popular]),
        "no-feedback": Evidence(network=[popular, tickets]),
        "http-500": Evidence(network=[popular, tickets]),
    }
    groups = deduplicate_findings(findings, evidence)
    assert [[item.id for item in group] for group in groups] == [
        ["popular-console"], ["no-feedback", "http-500"]]
