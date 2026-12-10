"""Stop must interrupt work in progress, and a crashed page must not hang the run.

A live run froze for good when Chromium ran out of memory: calls on the dead page never
returned, and the stop flag was only read between steps.
"""

from __future__ import annotations

import asyncio
import threading
import time

import pytest
from argus.agents import tester
from argus.agents.tester import browser_lost, execute_case
from argus.browser.session import BrowserSessionFactory
from argus.cancellation import RunCancelled, cancel, clear, run_stoppable
from argus.state.test_case import Step
from argus.state.test_case import TestCase as Case
from argus.supervisor.live_components import LiveTester
from argus_contracts.artifacts import RunArtifactLayout
from playwright.async_api import Error as PlaywrightError

PAGE = "data:text/html,<title>T</title><button>Go</button>"


def _case(case_id="c", timeout_ms=1000):
    return Case(id=case_id, journey="j", description="d", expected="ok",
                steps=[Step(action="wait", timeout_ms=timeout_ms)])


@pytest.fixture
def stop_after():
    timers = []

    def arm(run_id, seconds):
        timer = threading.Timer(seconds, cancel, [run_id])
        timers.append((timer, run_id))
        timer.start()

    yield arm
    for timer, run_id in timers:
        timer.cancel()
        clear(run_id)


def test_stop_interrupts_work_that_never_returns(stop_after):
    cleaned = []

    async def stuck():
        try:
            await asyncio.Event().wait()
        finally:
            cleaned.append(True)

    stop_after("stuck", 0.3)
    started = time.monotonic()
    with pytest.raises(RunCancelled):
        run_stoppable("stuck", stuck())
    assert time.monotonic() - started < 3 and cleaned == [True]


def test_results_and_errors_pass_through():
    async def value():
        return 7

    async def error():
        raise ValueError("no")

    assert run_stoppable("plain", value()) == 7
    with pytest.raises(ValueError, match="no"):
        run_stoppable("plain", error())


def test_stop_interrupts_a_test_step(tmp_path, stop_after, monkeypatch):
    async def frozen(*_args, **_kwargs):
        stop_after("frozen", 0.5)
        await asyncio.Event().wait()

    monkeypatch.setattr(tester, "collect_temporal", frozen)
    layout = RunArtifactLayout(tmp_path, "frozen").initialize()
    started = time.monotonic()
    with pytest.raises(RunCancelled):
        LiveTester(layout).run_shard([_case(timeout_ms=100)], PAGE, worker_id=0)
    assert time.monotonic() - started < 25


def test_a_crashed_page_ends_only_its_own_case(tmp_path, monkeypatch):
    real = tester._run_step
    crashed = []

    async def crash_first(page, step, **kwargs):
        if not crashed:
            crashed.append(True)
            try:
                await page.goto("chrome://crash")
            except PlaywrightError:
                pass
            await asyncio.Event().wait()  # what a call on the dead page does
        return await real(page, step, **kwargs)

    monkeypatch.setattr(tester, "_run_step", crash_first)
    layout = RunArtifactLayout(tmp_path, "crash").initialize()
    # Long step timeout: only noticing the crash can end the first case early.
    first, second = run_stoppable("crash", _two_cases(layout))
    assert first[0] == "INCONCLUSIVE" and browser_lost(first[1]) and "crashed" in first[1].actual
    assert first[2] < 20_000
    assert second[0] == "PASS"


async def _two_cases(layout):
    results = []
    async with BrowserSessionFactory(artifact_dir=layout.artifacts_dir) as factory:
        for name, timeout in (("first", 30_000), ("second", 100)):
            session, _ = await factory.new_context(record={"trace": True}, artifact_id=name)
            try:
                results.append(await execute_case(session, _case(name, timeout), layout, initial_url=PAGE))
            finally:
                await session.close()
    return results


def test_a_frozen_page_hits_the_case_limit(tmp_path, monkeypatch):
    async def frozen(*_args, **_kwargs):
        await asyncio.Event().wait()

    monkeypatch.setattr(tester, "_execute_case", frozen)
    monkeypatch.setattr(tester, "_CASE_GRACE_SECONDS", 0.2)
    monkeypatch.setattr(tester, "_STEP_GRACE_SECONDS", 0.0)

    class Page:
        def on(self, *_args):
            pass

    class Session:
        page = Page()

    verdict, evidence, _ = asyncio.run(execute_case(Session(), _case(timeout_ms=100), None))
    assert verdict == "INCONCLUSIVE" and browser_lost(evidence)
