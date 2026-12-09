"""A run stopped by its budget still reports the findings the evidence gate accepted."""

from __future__ import annotations

from argus.graph.build import _salvage_reports
from argus.safety.budget import BudgetPolicy
from argus_contracts.models import BugReport, Evidence, Finding, GateResult, Step


def _finding(fid: str, signal: str) -> dict:
    return Finding(id=fid, oracle_id="http-status", symptom_signature=signal, confidence=0.95,
                   steps=[Step(action="goto", value="/")], evidence_ref=f"ev-{fid}",
                   actual=f"broken {signal}").model_dump(mode="json")


def _gate(fid: str, verdict: str) -> dict:
    return GateResult(finding_id=fid, verdict=verdict, attempts=3,
                      successes=3 if verdict == "ACCEPTED" else 0, threshold=2 / 3).model_dump(mode="json")


class RecordingReporter:
    def __init__(self) -> None:
        self.calls = []

    def build(self, findings, gates, verifications, evidence):
        self.calls.append((findings, verifications))
        return [BugReport(id=f"report-{item.id}", severity="P2", title=item.id, category="functional",
                          expected="", actual=item.actual, evidence=evidence[item.id]) for item in findings]


def _result(**overrides) -> dict:
    result = {
        "findings": [_finding("a", "sig-a"), _finding("b", "sig-b"), _finding("c", "sig-c")],
        "gates": [_gate("a", "ACCEPTED"), _gate("b", "ACCEPTED"), _gate("c", "REJECTED")],
        "accepted_finding_ids": ["a", "b"],
        "gated_evidence_by_finding": {fid: Evidence(finding_id=fid).model_dump(mode="json") for fid in "abc"},
        "verifications": [{"finding_id": "b", "verdict": "CONFIRMED", "attempts": 1, "reason": "seen"}],
    }
    result.update(overrides)
    return result


def test_gate_accepted_findings_become_reports():
    reporter = RecordingReporter()
    reports = _salvage_reports(_result(), {"reporter": reporter})
    assert sorted(report.id for report in reports) == ["report-a", "report-b"]   # c was rejected
    (findings, verifications), = reporter.calls
    verdicts = {item.finding_id: item.verdict for item in verifications}
    assert verdicts == {"a": "SKIPPED", "b": "CONFIRMED"}   # unreviewed vs. a real Red Team verdict
    assert "budget" in next(item.reason for item in verifications if item.finding_id == "a")


def test_nothing_to_salvage_before_the_gate_ran():
    reporter = RecordingReporter()
    assert _salvage_reports(_result(gates=[], accepted_finding_ids=[]), {"reporter": reporter}) == []
    assert reporter.calls == []


def test_a_failing_reporter_does_not_break_the_run_summary():
    class Broken:
        def build(self, *args):
            raise RuntimeError("boom")

    assert _salvage_reports(_result(), {"reporter": Broken()}) == []


def test_default_step_budget_fits_a_full_run(monkeypatch):
    monkeypatch.delenv("ARGUS_BUDGET_MAX_STEPS", raising=False)
    assert BudgetPolicy().max_steps == 1500
    assert BudgetPolicy.from_env().max_steps == 1500
