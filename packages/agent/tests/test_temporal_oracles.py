"""Temporal oracles: each rule finds its planted bug on the rig and stays quiet on the clean version."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from argus.agents.tester import execute_case
from argus.browser.session import BrowserSessionFactory
from argus.oracles import Execution, evaluate
from argus.oracles.temporal import RULE_IDS, TEMPORAL_CONFIDENCE, TemporalOracle
from argus_contracts.artifacts import RunArtifactLayout
from argus_contracts.models import Evidence, Step, TestCase, TestResult

REPO_ROOT = Path(__file__).resolve().parents[3]
RIG_HTML = (REPO_ROOT / "apps" / "temporal-rig" / "oracle_rig.html").read_text(encoding="utf-8")
RIG = "http://rig.test/"


def _run(tmp_path: Path, query: str, steps: list[Step]) -> list[str]:
    """Run the steps on the rig (with ``query``) and return the temporal rule ids found."""
    layout = RunArtifactLayout(tmp_path / "runs", "run-temporal").initialize()
    case = TestCase(id="temporal-case", journey="Temporal rig", description="d", steps=steps)

    async def scenario():
        async with BrowserSessionFactory(artifact_dir=layout.artifacts_dir) as factory:
            session, _ = await factory.new_context("chromium", artifact_id="temporal")
            await session.context.route(f"{RIG}**", lambda route: route.fulfill(
                status=200, content_type="text/html", body=RIG_HTML))
            try:
                return await execute_case(session, case, layout, initial_url=RIG + query)
            finally:
                await session.close()

    verdict, evidence, elapsed = asyncio.run(asyncio.wait_for(scenario(), timeout=120))
    assert verdict == "PASS", evidence.actual
    result = TestResult(test_id=case.id, verdict=verdict, evidence=evidence, duration_ms=elapsed)
    findings = evaluate(Execution(test_case=case, result=result, target_url=RIG))
    temporal = [item for item in findings if item.oracle_id.startswith("temporal-")]
    assert all(item.confidence == TEMPORAL_CONFIDENCE for item in temporal)
    return sorted(item.oracle_id for item in temporal)


def _click(name: str) -> Step:
    return Step(action="click", locator=f'role=button[name="{name}"]', timeout_ms=4000)


# (planted bug, the control to click, the rule that must find it)
RIG_CASES = [
    ("TR-01", "Load report", "temporal-stuck-loader"),
    ("TR-02", "Save draft", "temporal-silent-update"),
    ("TR-03", "Show details", "temporal-stale-expanded"),
    ("TR-04", "Open settings", "temporal-focus-dialog"),
    ("TR-05", "Actions", "temporal-focus-menu"),
    ("TR-06", "How do refunds work?", "temporal-focus-disclosure"),
]


@pytest.mark.parametrize(("bug", "control", "rule"), RIG_CASES, ids=[case[0] for case in RIG_CASES])
def test_rule_finds_its_planted_bug(tmp_path, bug, control, rule):
    assert _run(tmp_path, f"?bugs={bug}", [_click(control)]) == [rule]


@pytest.mark.parametrize(("bug", "control", "rule"), RIG_CASES, ids=[case[0] for case in RIG_CASES])
def test_rule_is_quiet_on_the_clean_widget(tmp_path, bug, control, rule):
    assert _run(tmp_path, "?clean", [_click(control)]) == []


def test_every_rule_has_a_planted_bug():
    assert sorted(rule for _, _, rule in RIG_CASES) == sorted(RULE_IDS)


def test_whole_clean_rig_gives_zero_findings(tmp_path):
    steps = [_click(control) for _, control, _ in RIG_CASES]
    steps.insert(4, _click("Close"))  # close the settings dialog before using the next widgets
    assert _run(tmp_path, "?clean", steps) == []


# --- Rule edge cases on recorded data ------------------------------------------------

def _oracle(chunks: list[dict]) -> list[str]:
    case = TestCase(id="c", journey="j", description="d", steps=[Step(action="click", locator="#x")])
    evidence = Evidence(steps=case.steps, animation_timeline=chunks)
    result = TestResult(test_id="c", verdict="PASS", evidence=evidence, duration_ms=1)
    return sorted(item.oracle_id for item in TemporalOracle().evaluate(Execution(test_case=case, result=result)))


def _tracked(**item) -> dict:
    base = {"kind": "animation", "element": {"tag": "div", "id": "x", "role": None, "name": ""},
            "loader": False, "declared_ms": None, "name": None, "running_ms": 0, "active": True}
    return {"step_index": 0, "tracked": [{**base, **item}], "text_updates": [], "reveals": []}


def test_finite_animation_stuck_at_ten_times_its_duration():
    assert _oracle([_tracked(declared_ms=300, running_ms=3100)]) == ["temporal-stuck-loader"]
    assert _oracle([_tracked(declared_ms=300, running_ms=2900)]) == []


def test_endless_decorative_animation_is_never_stuck():
    assert _oracle([_tracked(declared_ms=None, loader=False, running_ms=60000)]) == []


def test_loader_is_stuck_only_after_five_seconds():
    assert _oracle([_tracked(loader=True, running_ms=5000)]) == ["temporal-stuck-loader"]
    assert _oracle([_tracked(loader=True, running_ms=4900)]) == []


def _reveal(**item) -> dict:
    base = {"trigger": {"tag": "button", "id": "t", "role": None, "name": "T"}, "connected": True,
            "haspopup": None, "expanded_before": None, "expanded_after": None,
            "controlled_visible_before": None, "controlled_visible_after": None, "controlled_role": None,
            "opened": None, "focus": None, "focus_in_opened": False, "focus_on_trigger": False,
            "focus_on_body": False}
    return {"step_index": 0, "tracked": [], "text_updates": [], "reveals": [{**base, **item}]}


def test_no_universal_focus_rule():
    """Focus moving away after a plain click (no dialog, menu or disclosure) is not a finding,
    and keeping focus on the trigger is right for a disclosure but wrong for a dialog."""
    assert _oracle([_reveal(focus={"tag": "input", "id": "q", "role": None, "name": ""})]) == []
    disclosure = {"expanded_before": "false", "expanded_after": "true",
                  "controlled_visible_before": False, "controlled_visible_after": True}
    assert _oracle([_reveal(**disclosure, focus_on_trigger=True)]) == []
    assert _oracle([_reveal(opened="dialog", focus_on_trigger=True)]) == ["temporal-focus-dialog"]


def test_announced_or_focused_messages_are_not_silent():
    def update(**flags):
        return {"step_index": 0, "tracked": [], "reveals": [], "text_updates": [
            {"text": "Saved", "element": {"tag": "p", "id": None, "role": None, "name": "Saved"}, **flags}]}
    assert _oracle([update(announced=False, focused=False)]) == ["temporal-silent-update"]
    assert _oracle([update(announced=True, focused=False)]) == []
    assert _oracle([update(announced=False, focused=True)]) == []
