"""Temporal observer: running -> settled trajectories, no page changes, low overhead."""

from __future__ import annotations

import asyncio
import importlib.util
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import ThreadingHTTPServer
from pathlib import Path

from argus.perception.temporal import (
    install_temporal_observer,
    read_timeline,
    wait_for_settle,
)
from playwright.async_api import async_playwright

REPO_ROOT = Path(__file__).resolve().parents[3]
RIG_HTML = (REPO_ROOT / "apps" / "temporal-rig" / "settle_rig.html").read_text(encoding="utf-8")
RIG_URL = "http://rig.test/"


async def _rig_page(browser, *, observer: bool):
    context = await browser.new_context()
    if observer:
        await install_temporal_observer(context)
    await context.route(RIG_URL, lambda route: route.fulfill(status=200, content_type="text/html", body=RIG_HTML))
    page = await context.new_page()
    await page.goto(RIG_URL)
    return context, page


def _run(scenario):
    async def main():
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch()
            try:
                return await scenario(browser)
            finally:
                await browser.close()
    return asyncio.run(asyncio.wait_for(main(), timeout=120))


def test_reports_running_then_finished_and_settles_within_100ms_of_finish():
    async def scenario(browser):
        context, page = await _rig_page(browser, observer=True)
        try:
            assert (await wait_for_settle(page, timeout=3)).settled  # the page at rest first
            await page.click("#save")
            result = await wait_for_settle(page, timeout=3)
            finished_at = await page.evaluate("window.__finishedAt")
            return result, finished_at, await read_timeline(page)
        finally:
            await context.close()

    result, finished_at, timeline = _run(scenario)
    assert result.settled
    assert finished_at is not None
    assert 0 <= result.at_ms - finished_at <= 100, (result.at_ms, finished_at)
    assert timeline.went_running_to_settled()
    assert timeline.phase == "settled"
    # The save showed up as busy, then as a status message.
    assert any(entry["busy"] == "true" for entry in timeline.live)
    assert any(entry["text"] == "Saved" for entry in timeline.live)
    assert any(entry["running"] > 0 for entry in timeline.animations)


def test_focus_changes_are_recorded():
    async def scenario(browser):
        context, page = await _rig_page(browser, observer=True)
        try:
            await page.click("#note")
            await page.click("#save")
            return await read_timeline(page)
        finally:
            await context.close()

    timeline = _run(scenario)
    focused = [entry["element"]["id"] for entry in timeline.focus if entry["type"] == "focus"]
    assert focused[:2] == ["note", "save"]


def test_observer_adds_no_dom_nodes_styles_or_animations():
    probe = """() => ({
      nodes: document.getElementsByTagName('*').length,
      sheets: document.styleSheets.length,
      styled: document.querySelectorAll('[style]').length,
      animations: document.getAnimations().length,
      html: document.documentElement.outerHTML,
    })"""

    async def scenario(browser):
        states = {}
        for observer in (False, True):
            context, page = await _rig_page(browser, observer=observer)
            try:
                if observer:
                    await wait_for_settle(page, timeout=3)
                    await read_timeline(page)
                states[observer] = await page.evaluate(probe)
            finally:
                await context.close()
        return states

    states = _run(scenario)
    assert states[True] == states[False]


@contextmanager
def _conduit() -> Iterator[str]:
    loader = importlib.util.spec_from_file_location("temporal_realworld", REPO_ROOT / "apps" / "sample-realworld" / "app.py")
    assert loader is not None and loader.loader is not None
    module = importlib.util.module_from_spec(loader)
    loader.loader.exec_module(module)
    module.BUGS = module.BugRegistry("")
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


# A burst of real-world page work on Conduit: build and tear down a feed of article
# previews, toggle classes and text, and let observers run (the macrotask flushes them).
_WORKLOAD = """async () => {
  const host = document.querySelector('main') || document.body;
  const started = performance.now();
  for (let round = 0; round < 20; round += 1) {
    const feed = document.createElement('div');
    for (let i = 0; i < 100; i += 1) {
      const item = document.createElement('article');
      item.className = 'article-preview';
      item.innerHTML = '<h2>Title ' + i + '</h2><p>Body text ' + i + '</p><span>Read more</span>';
      feed.appendChild(item);
    }
    host.appendChild(feed);
    for (const item of feed.children) { item.classList.toggle('active'); item.firstChild.textContent += '!'; }
    await new Promise((resolve) => setTimeout(resolve, 0));
    feed.remove();
    await new Promise((resolve) => setTimeout(resolve, 0));
  }
  return performance.now() - started;
}"""


def test_overhead_under_5_percent_on_conduit():
    async def scenario(browser):
        timings: dict[bool, list[float]] = {False: [], True: []}
        with _conduit() as url:
            pages = {}
            for observer in (False, True):
                context = await browser.new_context()
                if observer:
                    await install_temporal_observer(context)
                page = await context.new_page()
                await page.goto(url, wait_until="load")
                pages[observer] = (context, page)
            try:
                for _ in range(3):  # warm up both pages
                    for observer, (_, page) in pages.items():
                        await page.evaluate(_WORKLOAD)
                for _ in range(15):  # interleave so machine noise hits both equally
                    for observer, (_, page) in pages.items():
                        timings[observer].append(await page.evaluate(_WORKLOAD))
            finally:
                for context, _ in pages.values():
                    await context.close()
        return timings

    # The machine's speed jumps between levels mid-run (CPU boost, other load), which makes
    # medians land on different levels. The fastest run of each is the cost of the work
    # itself, so compare those; measure once more before failing, since a real slowdown
    # fails both measurements while a noise spike does not repeat.
    for attempt in range(2):
        timings = _run(scenario)
        without, with_observer = min(timings[False]), min(timings[True])
        if with_observer <= without * 1.05:
            break
    assert with_observer <= without * 1.05, (attempt, with_observer, without, timings)


def test_tester_waits_for_the_page_to_settle_after_each_step(tmp_path):
    """After clicking "Save" (slowed to 1.5 s), the click step lasts until the save has
    finished, so the next step sees the finished page; without settling it ends at once."""
    import json

    from argus.agents.tester import execute_case
    from argus.browser.session import BrowserSessionFactory
    from argus_contracts.artifacts import RunArtifactLayout
    from argus_contracts.models import Step, TestCase

    layout = RunArtifactLayout(tmp_path / "runs", "run-settle").initialize()
    slow_rig = RIG_HTML.replace("duration: 400", "duration: 1500").replace("}, 400);", "}, 1500);")
    assert slow_rig != RIG_HTML
    case = TestCase(id="settle", journey="Save a note", description="d", steps=[
        Step(action="click", locator='role=button[name="Save"]', timeout_ms=4000),
        Step(action="assert", value="Saved", timeout_ms=4000),
    ])

    async def scenario():
        async with BrowserSessionFactory(artifact_dir=layout.artifacts_dir) as factory:
            session, _ = await factory.new_context("chromium", artifact_id="settle")
            await session.context.route(
                RIG_URL, lambda route: route.fulfill(status=200, content_type="text/html", body=slow_rig))
            try:
                return await execute_case(session, case, layout, initial_url=RIG_URL)
            finally:
                await session.close()

    verdict, evidence, _ = asyncio.run(asyncio.wait_for(scenario(), timeout=120))
    assert verdict == "PASS", evidence.actual
    events = [json.loads(line) for line in (layout.run_dir / "events.ndjson").read_text(encoding="utf-8").splitlines()]
    click = next(event["payload"] for event in events if event["type"] == "action"
                 and event["payload"].get("action") == "click" and event["payload"].get("phase") == "completed")
    assert click["duration_ms"] >= 1500, click
