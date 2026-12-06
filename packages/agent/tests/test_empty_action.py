"""SH-09: a judgment check. Saving an empty basket is reported, then left to the Red Team."""

from __future__ import annotations

import asyncio
import importlib.util
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest
from argus_contracts.artifacts import RunArtifactLayout
from argus_contracts.models import ElementCatalogEntry, Finding, Step, TestCase

from argus.agents.red_team import needs_judgment
from argus.agents.tester import execute_case
from argus.browser.session import BrowserSessionFactory
from argus.spec.playbook import generate

REPO_ROOT = Path(__file__).resolve().parents[3]
SAVE = 'role=button[name="Save basket for later"]'


@contextmanager
def demo_shop(flags: str) -> Iterator[str]:
    loader = importlib.util.spec_from_file_location(f"empty_action_shop_{flags.replace(',', '_')}",
                                                    REPO_ROOT / "apps" / "demo-shop" / "app.py")
    assert loader is not None and loader.loader is not None
    module = importlib.util.module_from_spec(loader)
    loader.loader.exec_module(module)
    module.BUGS = module.BugRegistry(flags)
    module.reset_state()
    server = ThreadingHTTPServer(("127.0.0.1", 0), module.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def _run(url: str, steps: list[Step], tmp_path: Path, name: str, *, step_delay_ms: int = 0):
    case = TestCase(id=f"playbook-form-empty-action-{name}", journey=name, description=name, steps=steps)
    layout = RunArtifactLayout(tmp_path / "runs", f"run-{name}").initialize()

    async def scenario():
        async with BrowserSessionFactory(artifact_dir=layout.artifacts_dir) as factory:
            session, _ = await factory.new_context("chromium", artifact_id=name)
            try:
                return await execute_case(session, case, layout, initial_url=url, step_delay_ms=step_delay_ms)
            finally:
                await session.close()

    verdict, evidence, _ = asyncio.run(asyncio.wait_for(scenario(), timeout=120))
    return verdict, evidence


@pytest.mark.parametrize("step_delay_ms", [0, 350])
def test_sh09_saving_an_empty_basket_is_reported(tmp_path, step_delay_ms):
    # 350 ms is the watched case's pacing: the page is already idle before the click, so
    # the check must wait for the save's own response (it once read the result too early).
    with demo_shop("SH-09") as url:
        verdict, evidence = _run(url, [Step(action="assert_empty_action_rejected", locator=SAVE)], tmp_path,
                                 f"sh09-{step_delay_ms}", step_delay_ms=step_delay_ms)
    assert verdict == "FAIL"
    assert '"Save basket for later" was accepted: POST' in evidence.actual
    assert "/api/saved-baskets returned HTTP 201" in evidence.actual


@pytest.mark.parametrize("step_delay_ms", [0, 350])
def test_clean_shop_refuses_an_empty_save(tmp_path, step_delay_ms):
    with demo_shop("none") as url:
        verdict, evidence = _run(url, [Step(action="assert_empty_action_rejected", locator=SAVE)], tmp_path,
                                 f"clean-{step_delay_ms}", step_delay_ms=step_delay_ms)
    assert verdict == "PASS", evidence.actual


def test_sh06_double_submit_is_still_caught_when_empty_saves_are_refused(tmp_path):
    with demo_shop("SH-06") as url:
        verdict, evidence = _run(url, [Step(action="assert_double_submit", locator=SAVE)], tmp_path, "sh06")
    assert verdict == "FAIL" and "duplicate POST" in evidence.actual


def test_non_empty_page_is_inconclusive(tmp_path):
    with demo_shop("SH-09") as url:
        steps = [Step(action="click", locator='role=button[name="Add Oat Milk to basket"]', timeout_ms=5000),
                 Step(action="wait", timeout_ms=300),
                 Step(action="assert_empty_action_rejected", locator=SAVE)]
        verdict, _ = _run(url, steps, tmp_path, "full")
    assert verdict == "INCONCLUSIVE"


def test_check_is_generated_for_save_buttons_and_sent_to_the_red_team():
    save = ElementCatalogEntry(id="save", role="button", name="Save basket for later",
                               semantic_locator=SAVE, visible=True, enabled=True, in_viewport=True)
    from argus_contracts.models import Spec

    cases = [case for case in generate(Spec(description="a shop", journeys=[]), [save])
             if case.id.startswith("playbook-form-empty-action-")]
    assert [case.steps[0].action for case in cases] == ["assert_empty_action_rejected"]
    finding = Finding(id="f", oracle_id="spec-assertion", symptom_signature="s", confidence=0.95,
                      evidence_ref="e", actual="accepted")
    assert needs_judgment(finding, cases[0].id) is True
    assert needs_judgment(finding, "playbook-form-double-submit-save") is False
