"""The Evidence Gate records a sample of its replays for the live view, without slowing the rest."""

from __future__ import annotations

from argus.api.screencast import ScreencastHub
from argus.state.test_case import Step
from argus.state.test_case import TestCase as Case
from argus.supervisor.live_components import LiveGate
from argus_contracts.artifacts import RunArtifactLayout
from argus_contracts.models import Finding

PAGE = "data:text/html,<title>T</title><button>Go</button>"


def _gate(tmp_path, on_clip):
    layout = RunArtifactLayout(tmp_path, "gate").initialize()
    cases, findings = {}, []
    for index in range(3):
        case = Case(id=f"case-{index}", journey="j", description="d", expected="ok",
                    steps=[Step(action="wait", timeout_ms=50)])
        finding = Finding(id=f"finding-{index}", oracle_id="o", symptom_signature=f"s{index}",
                          confidence=1.0, evidence_ref="e")
        cases[finding.id] = case
        findings.append(finding)
    return layout, LiveGate(PAGE, layout, cases, on_clip=on_clip), findings


def test_the_gate_sends_one_whole_replay_per_interval_and_saves_none(tmp_path, monkeypatch):
    monkeypatch.setattr(LiveGate, "CLIP_INTERVAL_SECONDS", 600.0)
    clips: list[dict] = []
    layout, gate, findings = _gate(tmp_path, clips.append)
    results = gate.evaluate_many(findings)
    assert [(result.verdict, result.attempts) for result in results] == [("REJECTED", 2)] * 3
    assert len(clips) == 1
    assert clips[0]["finding_id"] in {finding.id for finding in findings} and clips[0]["attempt"] == 1
    assert 2 in {event["type"] for event in clips[0]["events"]}, "has the page's full snapshot"
    assert not list(layout.run_dir.glob("replays/*")), "the test's own saved replay is never replaced"


def test_a_clip_reaches_slow_and_late_viewers():
    hub = ScreencastHub("run")
    slow = hub.subscribe()
    hub.publish_clip({"case_id": "c", "finding_id": "f", "attempt": 1, "events": [{"type": 2}]})
    for _ in range(10):
        hub.publish_frame({"data": "x"})
    late = hub.subscribe()
    for queue in (slow, late):
        kinds = [queue.get_nowait()["kind"] for _ in range(queue.qsize())]
        assert kinds.count("clip") == 1
