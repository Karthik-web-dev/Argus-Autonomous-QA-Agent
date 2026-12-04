"""B-06 fault-injection helpers, exercised on a tiny server whose /count increments per real hit."""

from __future__ import annotations

import asyncio
import json
import re
import threading
import time
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from argus.perception.faults import (
    abort_requests,
    delay_responses,
    drop_responses,
    fail_requests,
    stale_responses,
)
from argus.safety import ActionGuard, install_navigation_guard
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import async_playwright

FETCH = """(url) => fetch(url).then(async (r) => ({status: r.status, body: await r.text()}))
    .catch((e) => ({error: String(e)}))"""


@contextmanager
def _counter_server() -> Iterator[tuple[str, dict[str, int]]]:
    state = {"hits": 0}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):  # noqa: N802
            if self.path.startswith("/count"):
                state["hits"] += 1
                body = json.dumps({"n": state["hits"]}).encode()
                content_type = "application/json"
            else:
                body, content_type = b"<!doctype html><title>t</title>ok", "text/html"
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):  # noqa: N802
            self.send_response(204)
            self.end_headers()

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", state
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def _with_page(scenario: Callable[..., Awaitable]):
    async def run(base: str):
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch()
            try:
                context = await browser.new_context()
                page = await context.new_page()
                await page.goto(base + "/")
                return await scenario(context, page, base)
            finally:
                await browser.close()

    return run


def _run(scenario) -> object:
    with _counter_server() as (base, state):
        return asyncio.run(_with_page(scenario)(base)), state


def test_fail_requests_answers_with_an_error_counts_hits_and_can_be_limited():
    async def scenario(context, page, base):
        handle = await fail_requests(context, "**/count", status=503, body={"error": "boom"}, times=1)
        first = await page.evaluate(FETCH, base + "/count")
        second = await page.evaluate(FETCH, base + "/count")  # past the limit: reaches the server
        return handle, first, second

    (handle, first, second), state = _run(scenario)
    assert first["status"] == 503 and json.loads(first["body"]) == {"error": "boom"}
    assert second["status"] == 200 and json.loads(second["body"]) == {"n": 1}
    assert handle.hits == 1 and handle.urls[0].endswith("/count")
    assert state["hits"] == 1  # the faulted request never reached the server


def test_faults_can_target_a_method_and_skip_the_first_matches():
    async def scenario(context, page, base):
        post_only = await fail_requests(context, "**/count", method="POST")
        get_ok = await page.evaluate(FETCH, base + "/count")
        await post_only.remove()
        skipping = await fail_requests(context, "**/count", skip=1)
        passed = await page.evaluate(FETCH, base + "/count")
        failed = await page.evaluate(FETCH, base + "/count")
        return post_only, get_ok, passed, failed

    (post_only, get_ok, passed, failed), _ = _run(scenario)
    assert post_only.hits == 0 and get_ok["status"] == 200  # GET is not the targeted method
    assert passed["status"] == 200 and failed["status"] == 500


def test_abort_requests_produces_a_network_failure_with_no_response():
    async def scenario(context, page, base):
        handle = await abort_requests(context, "**/count")
        return handle, await page.evaluate(FETCH, base + "/count")

    (handle, result), state = _run(scenario)
    assert "Failed to fetch" in result["error"] and handle.hits == 1
    assert state["hits"] == 0


def test_delay_responses_holds_back_the_real_response_and_can_target_the_nth():
    async def scenario(context, page, base):
        handle = await delay_responses(context, "**/count", delay_ms=500, nth=2)
        timings = []
        for _ in range(3):
            started = time.perf_counter()
            result = await page.evaluate(FETCH, base + "/count")
            timings.append((time.perf_counter() - started, result))
        return handle, timings

    (handle, timings), _ = _run(scenario)
    fast_first, slow_second, fast_third = (elapsed for elapsed, _ in timings)
    assert slow_second >= 0.45 and fast_first < 0.4 and fast_third < 0.4
    assert [json.loads(result["body"])["n"] for _, result in timings] == [1, 2, 3]  # real data, just late
    assert handle.hits == 1


def test_drop_responses_leaves_the_request_hanging():
    async def scenario(context, page, base):
        handle = await drop_responses(context, "**/count")
        race = """(url) => Promise.race([fetch(url).then(() => 'answered'),
                  new Promise((resolve) => setTimeout(() => resolve('timeout'), 400))])"""
        return handle, await page.evaluate(race, base + "/count")

    (handle, outcome), state = _run(scenario)
    assert outcome == "timeout" and handle.hits == 1 and state["hits"] == 0


def test_stale_responses_replay_the_first_answer_and_remove_restores_the_server():
    async def scenario(context, page, base):
        handle = await stale_responses(context, "**/count")
        first = await page.evaluate(FETCH, base + "/count")   # real, cached
        second = await page.evaluate(FETCH, base + "/count")  # replayed from cache
        await handle.remove()
        third = await page.evaluate(FETCH, base + "/count")   # the real server again
        return first, second, third

    (first, second, third), state = _run(scenario)
    assert json.loads(first["body"]) == json.loads(second["body"]) == {"n": 1}
    assert json.loads(third["body"]) == {"n": 2}
    assert state["hits"] == 2  # the replay never hit the server


def test_a_fault_registered_before_the_guard_still_applies():
    """execute_case installs the guard after a test's faults; the guard must not shadow them."""

    async def scenario(context, page, base):
        faulted = await fail_requests(context, "**/count", status=502)  # registered first
        guard = ActionGuard(allowed_domains=("127.0.0.1",), target_url=base)
        await install_navigation_guard(context, guard)                  # registered second
        return faulted, await page.evaluate(FETCH, base + "/count")

    (faulted, result), state = _run(scenario)
    assert result["status"] == 502 and faulted.hits == 1
    assert state["hits"] == 0


def test_faults_coexist_with_the_safety_guards_navigation_blocker():
    """Unmatched requests fall back to the guard's handler instead of bypassing it."""

    async def scenario(context, page, base):
        guard = ActionGuard(allowed_domains=("127.0.0.1",), target_url=base)
        await install_navigation_guard(context, guard)
        handle = await fail_requests(context, re.compile(r"/nothing-matches"))
        ok = await page.evaluate(FETCH, base + "/count")
        with pytest.raises(PlaywrightError):
            await page.goto("http://evil.example/")  # still blocked by the guard
        return handle, ok, guard

    (handle, ok, guard), _ = _run(scenario)
    assert ok["status"] == 200 and handle.hits == 0
    assert any("evil.example" in entry["target"] for entry in guard.audit)
