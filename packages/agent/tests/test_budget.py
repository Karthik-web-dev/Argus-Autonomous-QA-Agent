"""D-08: Budgets and credential isolation unit and integration tests."""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from argus import api
from argus.agents.tester import execute_case
from argus.browser.session import BrowserSessionFactory
from argus.graph.build import run_supervisor
from argus.models import ModelGateway, ModelRoute, ModelSettings, TIERS
from argus.safety import (
    BudgetKillSwitch,
    BudgetManager,
    BudgetPolicy,
    CredentialLeakError,
    CredentialStore,
    configured_model_specs,
    estimate_cost_usd,
    placeholder_for,
    register_run_budget,
    register_run_credentials,
    release_run_budget,
    release_run_credentials,
)
from argus.stubs import GoldenFixtures, build_demo_registry
from argus_contracts.artifacts import RunArtifactLayout
from argus_contracts.models import RunEvent, Step, TestCase
from fastapi.testclient import TestClient


class _FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now


class _RecordingBus:
    def __init__(self) -> None:
        self.events: list[RunEvent] = []

    def emit(self, event: RunEvent) -> None:
        self.events.append(RunEvent.model_validate(event.model_dump()))


def _manager(
    *,
    max_steps: int = 50,
    max_calls: int = 20,
    max_tokens: int = 50_000,
    max_dollars: float = 1.0,
    max_wall_seconds: float = 300.0,
    clock: _FakeClock | None = None,
) -> tuple[BudgetManager, _RecordingBus, _FakeClock]:
    bus = _RecordingBus()
    clk = clock or _FakeClock()
    mgr = BudgetManager(
        run_id="run-budget-test",
        policy=BudgetPolicy(
            max_steps=max_steps,
            max_calls=max_calls,
            max_tokens=max_tokens,
            max_dollars=max_dollars,
            max_wall_seconds=max_wall_seconds,
        ),
        event_bus=bus,
        clock=clk,
    )
    return mgr, bus, clk


# ------------------------------------------------------------ per-policy limits + budget_update


def test_step_budget_policy_triggers_kill_switch_and_emits_budget_update():
    mgr, bus, _ = _manager(max_steps=2)
    assert mgr.record_step()["steps_used"] == 1
    assert mgr.record_step()["steps_used"] == 2
    with pytest.raises(BudgetKillSwitch) as exc_info:
        mgr.record_step()
    assert exc_info.value.limit == "steps"
    assert bus.events and bus.events[-1].type == "budget_update"
    payload = bus.events[-1].payload
    assert payload["killed"] is True
    assert payload["limit_hit"] == "steps"
    assert payload["steps_used"] == 2


def test_call_budget_policy_triggers_kill_switch_and_emits_budget_update():
    mgr, bus, _ = _manager(max_calls=2)
    mgr.reserve_llm_call(model="llama-3.3-70b-versatile", provider="groq", tier="cheap")
    mgr.reserve_llm_call(model="llama-3.3-70b-versatile", provider="groq", tier="cheap")
    with pytest.raises(BudgetKillSwitch) as exc_info:
        mgr.reserve_llm_call(model="llama-3.3-70b-versatile", provider="groq", tier="cheap")
    assert exc_info.value.limit == "calls"
    assert bus.events[-1].type == "budget_update"
    assert bus.events[-1].payload["calls_remaining"] == 0
    assert bus.events[-1].payload["killed"] is True


def test_token_budget_policy_triggers_kill_switch_and_emits_budget_update():
    mgr, bus, _ = _manager(max_tokens=100)
    mgr.reserve_llm_call(model="gpt-4o-mini", provider="openai", tier="cheap", reserved_tokens=60)
    mgr.record_llm_usage(
        model="gpt-4o-mini",
        provider="openai",
        tier="cheap",
        prompt_tokens=40,
        completion_tokens=40,
        reserved_tokens=60,
        emit=False,
    )
    with pytest.raises(BudgetKillSwitch) as exc_info:
        mgr.reserve_llm_call(model="gpt-4o-mini", provider="openai", tier="cheap", reserved_tokens=30)
    assert exc_info.value.limit == "tokens"
    assert bus.events[-1].type == "budget_update"
    assert bus.events[-1].payload["limit_hit"] == "tokens"


def test_dollar_budget_policy_tracks_real_time_model_cost_and_stops_cleanly():
    # gpt-4o costs $2.50 / 1M input + $10.00 / 1M output -> 10k output tokens = $0.10
    assert estimate_cost_usd("gpt-4o", prompt_tokens=0, completion_tokens=10_000) == pytest.approx(0.10)
    assert estimate_cost_usd("meta-llama/llama-3.3-70b-instruct:free", prompt_tokens=10_000, completion_tokens=10_000) == 0.0
    assert estimate_cost_usd("any-model", reported_cost=0.042) == pytest.approx(0.042)

    mgr, bus, _ = _manager(max_dollars=0.05)
    mgr.reserve_llm_call(model="gpt-4o", provider="openai", tier="strong")
    with pytest.raises(BudgetKillSwitch) as exc_info:
        mgr.record_llm_usage(
            model="gpt-4o",
            provider="openai",
            tier="strong",
            prompt_tokens=10_000,
            completion_tokens=5_000,  # $0.025 + $0.050 = $0.075 > $0.05
        )
    assert exc_info.value.limit == "dollars"
    assert bus.events[-1].type == "budget_update"
    assert bus.events[-1].payload["estimated_cost_usd"] == pytest.approx(0.075)
    assert bus.events[-1].payload["killed"] is True


def test_wall_time_budget_policy_uses_clock_and_emits_budget_update():
    clk = _FakeClock(start=100.0)
    mgr, bus, _ = _manager(max_wall_seconds=30.0, clock=clk)
    clk.now = 115.0
    assert mgr.check()["elapsed_seconds"] == pytest.approx(15.0)
    clk.now = 131.5
    with pytest.raises(BudgetKillSwitch) as exc_info:
        mgr.check()
    assert exc_info.value.limit == "wall_time"
    assert bus.events[-1].type == "budget_update"
    assert bus.events[-1].payload["limit_hit"] == "wall_time"


def test_per_model_telemetry_initializes_zero_tokens_and_100pct_rpm_and_decays_after_60s():
    clk = _FakeClock(start=500.0)
    mgr, _, _ = _manager(clock=clk)
    mgr.seed_models([(ModelRoute("groq", "llama-3.3-70b-versatile", "https://api.groq.com/openai/v1"), "cheap", 10)])
    initial = mgr.snapshot()["models"]
    assert len(initial) == 1
    assert initial[0]["tokens_used"] == 0
    assert initial[0]["rpm_used"] == 0
    assert initial[0]["rpm_remaining_pct"] == 100.0

    mgr.reserve_llm_call(model="llama-3.3-70b-versatile", provider="groq", tier="cheap", rpm_limit=10)
    mgr.record_llm_usage(
        model="llama-3.3-70b-versatile",
        provider="groq",
        tier="cheap",
        rpm_limit=10,
        prompt_tokens=120,
        completion_tokens=80,
        emit=False,
    )
    active = mgr.snapshot()["models"][0]
    assert active["tokens_used"] == 200
    assert active["rpm_used"] == 1
    assert active["rpm_remaining_pct"] == 90.0
    assert active["tpm_used"] == 200

    # After 61 seconds, sliding 60s window expires RPM/TPM back to 0 while cumulative tokens remain.
    clk.now = 561.0
    cooled = mgr.snapshot()["models"][0]
    assert cooled["tokens_used"] == 200
    assert cooled["rpm_used"] == 0
    assert cooled["rpm_remaining_pct"] == 100.0
    assert cooled["tpm_used"] == 0


# ------------------------------------------------------------ clean run stop with partial results


def test_hitting_budget_in_supervisor_stops_run_cleanly_with_partial_results(tmp_path):
    run_id = "budget-partial-stop"
    layout = RunArtifactLayout(tmp_path / "runs", run_id).initialize()
    fixtures = GoldenFixtures()
    components = build_demo_registry(fixtures, layout).build()

    # Allow spec_parser & explorer phases, then trip budget right after test phase completes.
    original_tester = components["tester"]
    mgr = register_run_budget(
        run_id,
        BudgetManager(
            run_id=run_id,
            policy=BudgetPolicy(max_steps=1, max_calls=50, max_tokens=50_000, max_dollars=5.0),
            event_bus=components["event_bus"],
            layout=layout,
        ),
    )

    class _StepExhaustingTester:
        def run(self, cases, target_url):
            partial = original_tester.run(cases[:1], target_url)
            try:
                mgr.record_step(phase="test")
                mgr.record_step(phase="test")  # trips max_steps=1
            except BudgetKillSwitch:
                return partial
            return partial

    components["tester"] = _StepExhaustingTester()

    try:
        outcome = run_supervisor(
            components,
            target_url="https://demo.realworld.io",
            spec_description=fixtures.spec.description,
            output_dir=tmp_path,
            run_id=run_id,
            test_workers=1,
        )
    finally:
        release_run_budget(run_id)

    assert outcome["budget_exceeded"] is True
    assert outcome["budget_limit"] == "steps"
    state = outcome["state"]
    assert state.complete is False
    assert state.app_graph.nodes or state.app_graph.adjacency
    assert len(state.test_results) == 1  # partial test results preserved!
    assert state.metrics["budget_exceeded"] is True
    events = [json.loads(line) for line in layout.events_path.read_text(encoding="utf-8").splitlines()]
    assert any(evt["type"] == "budget_update" and evt["payload"].get("limit_hit") == "steps" for evt in events)
    assert events[-1]["type"] == "run_completed"
    assert events[-1]["payload"]["budget_exceeded"] is True


# ------------------------------------------------------------ credential isolation & Playwright fill


class _DummyProvider:
    def __init__(self) -> None:
        self.calls = 0

    async def generate(self, **kwargs):
        self.calls += 1
        return {"answer": "ok"}, 5


def test_credentials_never_appear_in_any_llm_prompt(tmp_path):
    secret = "SuperSecret!Pass#2026"
    cred_store = CredentialStore({"admin_password": secret})
    routes = {tier: ModelRoute("test", f"{tier}-model", "https://unused.invalid") for tier in TIERS}
    cfg = ModelSettings(routes=routes, mode="record", cassette_dir=tmp_path)
    provider = _DummyProvider()
    gateway = ModelGateway(cfg, provider=provider, credential_store=cred_store)
    schema = {
        "type": "object",
        "properties": {"answer": {"type": "string"}},
        "required": ["answer"],
        "additionalProperties": False,
    }

    async def run_leaks() -> None:
        with pytest.raises(CredentialLeakError, match="admin_password"):
            await gateway.generate(
                tier="cheap",
                run_id="r-leak-user",
                system="Safe system instruction",
                prompt=f"Log in using password={secret}",
                schema=schema,
            )
        with pytest.raises(CredentialLeakError, match="admin_password"):
            await gateway.generate(
                tier="cheap",
                run_id="r-leak-sys",
                system=f"System includes {secret}",
                prompt="Safe prompt",
                schema=schema,
            )
        # Symbolic placeholder passes safely without leaking the secret.
        token = placeholder_for("admin_password")
        res = await gateway.generate(
            tier="cheap",
            run_id="r-safe",
            system="Safe system",
            prompt=f"Fill password field with {token}",
            schema=schema,
        )
        assert res == {"answer": "ok"}

    asyncio.run(run_leaks())
    assert provider.calls == 1
    cassettes = list(tmp_path.glob("*.json"))
    assert len(cassettes) == 1
    assert secret not in cassettes[0].read_text(encoding="utf-8")


@contextmanager
def _login_app() -> Iterator[str]:
    received_passwords: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            return

        def do_GET(self):  # noqa: N802
            body = (
                b"<!doctype html><html><body>"
                b"<form id='login'>"
                b"<label for='pw'>Password</label>"
                b"<input id='pw' type='password' name='password' />"
                b"<button type='submit'>Sign in</button>"
                b"</form>"
                b"<div id='out'></div>"
                b"<script>"
                b"document.getElementById('login').addEventListener('submit', e => {"
                b"  e.preventDefault();"
                b"  const v = document.getElementById('pw').value;"
                b"  document.getElementById('out').textContent = 'len:' + v.length + ':' + (v === 'P@ssword991!' ? 'MATCH' : 'NO');"
                b"});"
                b"</script>"
                b"</body></html>"
            )
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/"
    finally:
        server.shutdown()
        server.server_close()
        _ = received_passwords


def test_playwright_fill_uses_isolated_password_without_exposing_to_events_or_model(tmp_path):
    secret = "P@ssword991!"
    run_id = "run-secret-fill"
    layout = RunArtifactLayout(tmp_path / "runs", run_id).initialize()
    register_run_credentials(run_id, CredentialStore({"user_password": secret}))
    case = TestCase(
        id="login-isolated",
        journey="Isolated login",
        description="Fill password via isolated store placeholder",
        expected="Signed in state matches real password length without logging plaintext.",
        steps=[
            Step(action="fill", locator="role=textbox[name='Password']", value=placeholder_for("user_password")),
            Step(action="click", locator="role=button[name='Sign in']"),
            Step(action="assert", locator="#out", value="len:12:MATCH"),
        ],
    )

    async def exercise():
        with _login_app() as base_url:
            async with BrowserSessionFactory(artifact_dir=layout.artifacts_dir) as factory:
                session, _ = await factory.new_context("chromium")
                try:
                    return await execute_case(session, case, layout, initial_url=base_url)
                finally:
                    await session.close()

    try:
        verdict, evidence, _duration = asyncio.run(exercise())
    finally:
        release_run_credentials(run_id)

    assert verdict == "PASS", evidence.actual
    assert secret not in layout.events_path.read_text(encoding="utf-8")
    assert secret not in evidence.model_dump_json()


# ------------------------------------------------------------ /v1/models initialization


def test_v1_models_lists_configured_models_initialized_at_zero_tokens_and_100pct_rpm(monkeypatch):
    monkeypatch.setenv("ARGUS_MODEL_CHEAP_PROVIDER", "groq")
    monkeypatch.setenv("ARGUS_MODEL_CHEAP_NAME", "llama-3.3-70b-versatile")
    monkeypatch.setenv("ARGUS_MODEL_STRONG_ALT_PROVIDER", "groq")
    monkeypatch.setenv("ARGUS_MODEL_STRONG_ALT_NAME", "llama-3.1-8b-instant")
    monkeypatch.setenv("ARGUS_MODEL_RPM", "30")

    specs = configured_model_specs()
    assert len(specs) == 2
    assert all(item["tokens_used"] == 0 and item["rpm_used"] == 0 and item["rpm_remaining_pct"] == 100.0 for item in specs)

    with TestClient(api.app) as client:
        resp = client.get("/v1/models")
        assert resp.status_code == 200
        body = resp.json()
        assert body["object"] == "list"
        names = {item["model"] for item in body["data"]}
        assert {"llama-3.3-70b-versatile", "llama-3.1-8b-instant"} <= names
        for item in body["data"]:
            assert item["tokens_used"] == 0
            assert item["rpm_used"] == 0
            assert item["rpm_remaining_pct"] == 100.0
