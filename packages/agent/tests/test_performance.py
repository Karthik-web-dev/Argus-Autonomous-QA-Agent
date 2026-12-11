"""Bug-10: slow responses and redundant requests.

Unit tests on recorded data, small pages in a real browser, then the planted bugs: each must
be caught in at least 4 of 5 replays, and the clean builds must give no finding.
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from argus import config
from argus.agents.red_team import needs_judgment, requires_red_team_confirmation
from argus.oracles import Execution
from argus.oracles.performance import (
    REDUNDANT_REQUESTS,
    RULE_IDS,
    SLOW_RESPONSE,
    PerformanceOracle,
)
from argus.reporter.plain_language import _FIXED_TITLES
from argus_contracts.models import Evidence, NetworkEvent, Step, TestCase, TestResult
from test_b06_integration import _sweep, demo_app
from test_input_validation_bugs import run_check

REPLAYS, NEEDED = 5, 4
SITE = "http://app.test/"
START = datetime(2026, 1, 1, tzinfo=UTC)


# ------------------------------------------------------------------ rules on recorded data


def _rules(network=(), *, chunks=(), action="click"):
    steps = [Step(action=action, locator="#x"), Step(action=action, locator="#x")]
    case = TestCase(id="c", journey="j", description="d", steps=steps)
    evidence = Evidence(steps=steps, network=list(network), animation_timeline=list(chunks))
    result = TestResult(test_id="c", verdict="PASS", evidence=evidence, duration_ms=1)
    return PerformanceOracle().evaluate(Execution(test_case=case, result=result, target_url=SITE))


def _get(at_ms=0, *, url="api/items", step=0, **fields):
    values = {"method": "GET", "status": 200, "resource_type": "fetch", **fields}
    return NetworkEvent(url=url if "://" in url else SITE + url, step_index=step,
                        timestamp=(START + timedelta(milliseconds=at_ms)).isoformat(), **values)


def test_slow_api_response_is_a_low_severity_finding_that_needs_no_model():
    [finding] = _rules([_get(duration_ms=4100), _get(duration_ms=5000, step=1)])
    assert finding.oracle_id == SLOW_RESPONSE and finding.actual == "GET /api/items took 4.1 s to answer."
    assert not needs_judgment(finding) and not requires_red_team_confirmation(finding)
    assert {_FIXED_TITLES[rule][1] for rule in RULE_IDS} == {"P3"}


@pytest.mark.parametrize("event, action", [
    (_get(duration_ms=2900), "click"),
    (_get(), "click"),  # not measured
    (_get(duration_ms=9000, resource_type="image"), "click"),
    (_get(duration_ms=9000, url="https://www.google-analytics.com/collect"), "click"),
    (_get(duration_ms=9000), "throttle_network"),  # Argus slowed it down
])
def test_response_that_is_not_judged_slow(event, action):
    assert _rules([event], action=action) == []


@pytest.mark.parametrize("painted, step, found", [(3500, None, True), (3500, 0, True), (400, None, False), (None, None, False)])
def test_slow_page(painted, step, found):
    chunk = {"step_index": step, "page": {"text": "Hi", "url": SITE + "shop", "first_paint_ms": painted}}
    assert [f.actual for f in _rules(chunks=[chunk])] == (
        ["The page /shop stayed empty for 3.5 s before showing anything."] if found else [])


@pytest.mark.parametrize("step", [0, None])
def test_same_get_three_times_for_one_action(step):
    [finding] = _rules([_get(at, step=step) for at in (0, 10, 20, 30)])
    assert finding.oracle_id == REDUNDANT_REQUESTS
    assert finding.actual.endswith("sent GET /api/items 4 times with the same parameters.")


@pytest.mark.parametrize("events, action", [
    ([_get(0), _get(10)], "click"),
    ([_get(0), _get(10), _get(20, step=1)], "click"),
    ([_get(at, url=f"api/items?page={at}") for at in range(3)], "click"),
    ([_get(0), _get(1000), _get(2000)], "click"),  # polling
    ([_get(0, status=503), _get(10, status=503), _get(20)], "click"),  # retries
    ([_get(0), _get(10), _get(15, method="POST"), _get(20)], "click"),  # reload after a write
    ([_get(0), _get(10), _get(15, url="", resource_type="document"), _get(20)], "click"),
    ([_get(0), _get(10), _get(20)], "type_text"),  # one action per key
    ([_get(0), _get(10), _get(20)], "assert_sort_stability"),
])
def test_requests_that_are_not_redundant(events, action):
    assert _rules(events, action=action) == []


def test_limits_come_from_config(monkeypatch):
    monkeypatch.setattr(config, "settings", replace(config.settings, slow_response_ms=500, redundant_requests=2))
    assert [f.oracle_id for f in _rules([_get(0, duration_ms=600), _get(10)])] == [SLOW_RESPONSE, REDUNDANT_REQUESTS]


# ------------------------------------------------------------- real browser


def _browse(tmp_path, body, *steps, delay=0.0, page_delay=0.0, hold=0.0):
    """Serve ``body`` and a JSON endpoint from a real server; ``hold`` delays requests in the browser."""

    async def serve(reader, writer):
        line = (await reader.readline()).decode()
        while (await reader.readline()).strip():
            pass
        api = " /api" in line
        await asyncio.sleep(delay if api else page_delay)
        payload = b"{}" if api else f"<!doctype html><body>{body}".encode()
        kind = "application/json" if api else "text/html"
        writer.write(f"HTTP/1.1 200 OK\r\nContent-Type: {kind}\r\nContent-Length: {len(payload)}\r\n"
                     "Connection: close\r\n\r\n".encode() + payload)
        await writer.drain()
        writer.close()

    async def install(context):
        server = await asyncio.start_server(serve, "127.0.0.1", 0)

        async def forward(route):
            if "/api" in route.request.url:
                await asyncio.sleep(hold)
            await route.continue_()

        await context.route("**/*", forward)
        ports.append(server.sockets[0].getsockname()[1])

    ports: list[int] = []
    return _with_server(install, ports, tmp_path, list(steps))


def _with_server(install, ports, tmp_path, steps):
    from argus.agents.tester import execute_case
    from argus.browser.session import BrowserSessionFactory
    from argus.oracles import evaluate
    from argus_contracts.artifacts import RunArtifactLayout

    layout = RunArtifactLayout(tmp_path / "runs", "run-perf").initialize()
    case = TestCase(id="case", journey="j", description="d", steps=steps, expected="It works")

    async def scenario():
        async with BrowserSessionFactory(artifact_dir=layout.artifacts_dir) as factory:
            session, _ = await factory.new_context("chromium", artifact_id="case")
            await install(session.context)
            url = f"http://127.0.0.1:{ports[0]}/"
            try:
                return url, await execute_case(session, case, layout, initial_url=url)
            finally:
                await session.close()

    url, (verdict, evidence, elapsed) = asyncio.run(asyncio.wait_for(scenario(), timeout=60))
    result = TestResult(test_id=case.id, verdict=verdict, evidence=evidence, duration_ms=elapsed)
    findings = evaluate(Execution(test_case=case, result=result, target_url=url))
    return [f.oracle_id for f in findings if f.oracle_id in RULE_IDS]


GO = Step(action="click", locator='role=button[name="Go"]', timeout_ms=5000)


def _button(code):
    return f"<button onclick=\"{code}; this.after('ok')\">Go</button>"


@pytest.mark.parametrize("body, options, rules", [
    (_button("fetch('/api/a')"), {"delay": 3.5}, [SLOW_RESPONSE]),
    (_button("fetch('/api/a')"), {"delay": 0.2}, []),
    (_button("fetch('/api/a')"), {"hold": 3.5}, []),  # held back by Argus, not by the server
    (_button("for (let i = 0; i < 3; i++) fetch('/api/a')"), {}, [REDUNDANT_REQUESTS]),
    (_button("for (let i = 0; i < 3; i++) fetch('/api/' + i)"), {}, []),
    (_button("setInterval(() => fetch('/api/a'), 600)"), {}, []),
    (_button("0"), {"page_delay": 3.5}, [SLOW_RESPONSE]),
    ("<script>setTimeout(() => { document.body.innerHTML = '<button>Go</button>' }, 3500)</script>", {}, [SLOW_RESPONSE]),
])
def test_rules_in_a_real_browser(tmp_path, body, options, rules):
    assert _browse(tmp_path, body, GO, **options) == rules


# ------------------------------------------------------------------- planted bugs

PLANTED = [
    ("page-dead-control", "demo-helpdesk", "HD-30", REDUNDANT_REQUESTS, r"sent GET /api/tickets 3 times"),
    ("form-keyboard-submit", "demo-shop", "SH-26", SLOW_RESPONSE, r"POST /api/coupon took 4\.\d s"),
]


@pytest.mark.parametrize("check_id, app, flag, rule, text", PLANTED, ids=[c[2] for c in PLANTED])
def test_planted_bug_is_caught_in_four_of_five_replays(check_id, app, flag, rule, text, tmp_path):
    caught = 0
    for replay in range(REPLAYS):
        found = [f for _, _, findings in run_check(app, flag, check_id, tmp_path / str(replay))
                 for f in findings if f.oracle_id in RULE_IDS]
        assert all(f.oracle_id == rule and re.search(text, f.actual) for f in found), [f.actual for f in found]
        caught += bool(found)
    assert caught >= NEEDED


@pytest.mark.parametrize("app", ["demo-shop", "demo-helpdesk", "sample-realworld"])
def test_clean_app_gives_no_finding(app, tmp_path):
    with demo_app(app, "none") as url:
        results = _sweep(url, tmp_path, app)
    assert len(results) >= 10
    assert [(case_id, f.actual) for case_id, findings in results for f in findings if f.oracle_id in RULE_IDS] == []
