from argus_contracts.models import BugReport, Evidence, Finding, ReplayRef

from argus.graph.build import _attach_other_screencasts


def _finding(case: str) -> Finding:
    return Finding(id="finding-same", oracle_id="correlation", symptom_signature="same", confidence=0.9,
                   evidence_ref=f"C:/runs/r/artifacts/{case}/trace.zip", actual="success shown on 500",
                   replay_ref=ReplayRef(path=f"replays/{case}.json.gz", offset_ms=100))


def _report() -> BugReport:
    return BugReport(id="report-finding-same", severity="P1", title="t", category="functional",
                     expected="e", actual="a", evidence=Evidence(finding_id="finding-same"),
                     replay_ref=ReplayRef(path="replays/sql.json.gz", offset_ms=0))


def test_other_tests_that_hit_the_bug_add_their_screencasts():
    [report] = _attach_other_screencasts([_report()], [_finding("sql"), _finding("xss")], {})
    assert [ref.path for ref in report.also_seen] == ["replays/xss.json.gz"]


def test_a_bug_seen_by_one_test_has_no_extra_screencasts():
    [report] = _attach_other_screencasts([_report()], [_finding("sql")], {})
    assert report.also_seen == []
