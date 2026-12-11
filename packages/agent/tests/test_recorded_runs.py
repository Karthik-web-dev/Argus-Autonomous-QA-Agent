"""Full runs from recorded model answers: matching, timing, missing answers, files, API."""

from __future__ import annotations

import asyncio
import json
import re
import socket
import time
from dataclasses import replace

import pytest
from argus.agents.explorer_prompts import explorer_action_schema
from argus.agents.red_team import review_batch
from argus.models import ModelGateway, ModelSettings, OpenAICompatibleProvider
from argus.recorded import runs, tape
from argus.recorded.runs import (
    RecordedRunError,
    check,
    load_apps,
    load_tape,
    record,
    save_tape,
)
from argus.recorded.tape import MissingAnswer, RecordedFailure, Tape
from argus.spec.parser import parse_spec
from argus_contracts.models import Evidence, NetworkEvent
from scripted_model import ENVIRONMENT, ScriptedProvider

HEADER = {
    "app": "demo-shop", "title": "Demo shop", "target_url": "http://localhost:3101", "spec": "A shop",
    "recorded_at": "2026-01-01T00:00:00+00:00", "commit": "", "seconds": 200.0, "bugs_on": [], "bugs_reported": [],
    "models": {"cheap": {"provider": "a", "model": "small"}, "strong_alt": {"provider": "b", "model": "large"}},
    "explorer_tier": "cheap", "max_tokens": 100_000, "settings": {}, "fingerprint": {},
}


@pytest.fixture
def provider(monkeypatch):
    for name, value in ENVIRONMENT.items():
        monkeypatch.setenv(name, value)
    scripted = ScriptedProvider()
    monkeypatch.setattr(OpenAICompatibleProvider, "generate", lambda _self, **call: scripted.generate(**call))
    return scripted


def _recorder():
    made = Tape(header=dict(HEADER), mode="record")
    return made, ModelGateway(ModelSettings.from_env(), tape=made)


def _player(recorded, mode="play", speed=0.0):
    made = Tape(header=recorded.header, calls=json.loads(json.dumps(recorded.calls)), mode=mode, speed=speed)
    return made, ModelGateway(made.model_settings() if mode == "play" else ModelSettings.from_env(), tape=made)


def _finding(name, *, run="a" * 32, port=3101):
    evidence = Evidence(finding_id=f"finding-{name}", actual=f"{name} broke", screenshots=[f"runs/{run}/1.png"],
                        network=[NetworkEvent(url=f"http://localhost:{port}/api?t={run}", status=500)])
    return evidence, f"{name} works"


def _review(gateway, *names, **options):
    items = [(str(index), *_finding(name, **options)) for index, name in enumerate(names)]
    return asyncio.run(review_batch(items, gateway=gateway, run_id="r"))


# ------------------------------------------------------------------------------ matching


def test_reviews_are_found_whatever_they_are_batched_with(provider):
    recorded, gateway = _recorder()
    _review(gateway, "cart", "search", "coupon")
    played, gateway = _player(recorded)
    asked = len(provider.purposes)
    assert set(_review(gateway, "coupon", "cart", run="b" * 32, port=4000)) == {"0", "1"}
    assert _review(gateway, "search")["0"].verdict == "violation"
    assert played.missing == [] and played.unused() == [] and len(provider.purposes) == asked


def test_a_new_finding_is_missing_and_never_reaches_the_provider(provider):
    recorded, gateway = _recorder()
    _review(gateway, "cart", "search")
    played, gateway = _player(recorded)
    asked = len(provider.purposes)
    assert set(_review(gateway, "cart", "new bug")) == {"0"}
    with pytest.raises(MissingAnswer):
        _review(gateway, "another")
    assert played.missing == ["red team: review of 'new bug broke'", "red team: review of 'another broke'"]
    assert len(provider.purposes) == asked


def test_only_missing_answers_are_asked_for_and_added(provider):
    recorded, gateway = _recorder()
    _review(gateway, "cart", "search")
    extended, gateway = _player(recorded, "extend")
    _review(gateway, "cart", "search")
    assert len(extended.calls) == 1
    _review(gateway, "cart", "new bug")
    assert [len(call["answers"]) for call in extended.calls] == [2, 1]
    played, gateway = _player(extended)
    assert len(_review(gateway, "cart", "search", "new bug")) == 3 and played.missing == []


def test_a_changed_page_falls_back_to_the_same_step_if_the_control_is_still_there(provider):
    def ask(gateway, text, ids):
        prompt = (f"Exploration budget: step 1 of 100\nAlready done on this page\nObserved untrusted\n"
                  f"Current URL: http://localhost:3101/\n{text}\n- [e1] button \"Go\"")
        return asyncio.run(gateway.generate(tier="cheap", run_id="r", system="s", prompt=prompt,
                                            schema=explorer_action_schema(ids, [])))

    recorded, gateway = _recorder()
    answer = ask(gateway, "3 items", ["e1"])
    played, gateway = _player(recorded)
    assert ask(gateway, "4 items", ["e1", "e2"]) == answer and played.near_matches == 1
    with pytest.raises(MissingAnswer):
        ask(gateway, "4 items", ["e2"])


def test_a_missing_spec_still_lets_the_run_continue(provider):
    recorded, gateway = _recorder()
    assert asyncio.run(parse_spec("A shop", gateway=gateway)).journeys
    played, gateway = _player(recorded)
    assert asyncio.run(parse_spec("A shop", gateway=gateway)).journeys
    assert asyncio.run(parse_spec("Something else", gateway=gateway)).journeys == []
    assert len(played.missing) == 1


def test_a_failed_call_fails_again_and_can_be_asked_again(provider, monkeypatch):
    recorded, gateway = _recorder()

    async def fail(**_):
        raise RuntimeError("HTTP 401 for key gsk_abcdefghijkl")

    with monkeypatch.context() as patch:
        patch.setattr(provider, "generate", fail)
        with pytest.raises(RuntimeError):
            _review(gateway, "cart")
    assert "gsk_" not in json.dumps(recorded.to_json()) and recorded.failures() == 1
    _, gateway = _player(recorded)
    with pytest.raises(RecordedFailure):
        _review(gateway, "cart")
    extended, gateway = _player(recorded, "extend")
    _review(gateway, "cart")
    assert extended.failures() == 0 and len(extended.to_json()["calls"]) == 1


def test_waits_are_replayed_and_capped(provider, monkeypatch):
    recorded, gateway = _recorder()
    _review(gateway, "cart")
    recorded.calls[0]["seconds"] = 0.4
    started = time.monotonic()
    _review(_player(recorded, speed=1.0)[1], "cart")
    assert 0.35 < time.monotonic() - started < 2
    recorded.calls[0]["seconds"] = 60
    monkeypatch.setattr(tape, "MAX_WAIT_SECONDS", 0.1)
    started = time.monotonic()
    _review(_player(recorded, speed=1.0)[1], "cart")
    assert time.monotonic() - started < 2


def test_playing_needs_no_keys_and_keeps_the_red_team_configured(monkeypatch):
    for name in ENVIRONMENT:
        monkeypatch.delenv(name, raising=False)
    from argus.agents.red_team import RedTeamReviewer

    played = Tape(header=dict(HEADER), mode="play")
    gateway = ModelGateway(played.model_settings(), tape=played)
    assert RedTeamReviewer(gateway, run_id="r").configured
    assert not any(route.api_key for route in gateway.settings.routes.values())


# --------------------------------------------------------------------------------- files


def test_saving_refuses_a_key_or_credential(tmp_path, monkeypatch, provider):
    monkeypatch.setenv("ARGUS_REPLAY_DIR", str(tmp_path))
    monkeypatch.setenv("ARGUS_CREDENTIAL_SHOP", "hunter2-hunter2")
    for secret in ("gsk_abcdefghijklmnop", ENVIRONMENT["ARGUS_MODEL_CHEAP_API_KEY"], "hunter2-hunter2"):
        with pytest.raises(RecordedRunError, match="not saved"):
            save_tape("demo-shop", Tape(header={**HEADER, "spec": f"use {secret}"}, mode="record"))
    assert list(tmp_path.iterdir()) == []
    save_tape("demo-shop", Tape(header=HEADER, mode="record"))
    assert load_tape("demo-shop").header["spec"] == "A shop"


def test_committed_recordings_are_readable_and_hold_no_secret():
    folder = runs.PROJECT_ROOT / "fixtures" / "replays"
    apps = load_apps()
    for path in folder.glob("*.json"):
        text = path.read_text(encoding="utf-8")
        runs.assert_no_secrets(text)
        if path.name != "apps.json":
            assert path.stem in apps and json.loads(text)["format"] == tape.FORMAT
    assert all((runs.PROJECT_ROOT / app.script).is_file() for app in apps.values() if app.script)


# ----------------------------------------------------------------------------------- API


def test_api_lists_recordings_and_says_how_to_start_the_app(tmp_path, monkeypatch, provider):
    from argus.api import app as api
    from fastapi.testclient import TestClient

    monkeypatch.setenv("ARGUS_REPLAY_DIR", str(tmp_path))
    monkeypatch.setattr(runs, "app_bugs", lambda _app: None)
    client = TestClient(api)
    assert client.get("/replays").json() == {"items": []}
    assert client.post("/replays/demo-shop/runs").status_code == 404
    save_tape("demo-shop", Tape(header=HEADER, mode="record"))
    [item] = client.get("/replays").json()["items"]
    assert "isn't running on port 3101" in item["problem"] and item["command"] == "argus replay serve demo-shop"
    refused = client.post("/replays/demo-shop/runs")
    assert refused.status_code == 409 and "argus replay serve demo-shop" in refused.json()["detail"]
    monkeypatch.setattr(runs, "app_bugs", lambda _app: ["SH-01"])
    assert "different planted bugs" in client.get("/replays").json()["items"][0]["problem"]


# --------------------------------------------------------------------- one run, end to end


def test_record_then_play_a_whole_run_without_a_provider(tmp_path, monkeypatch, provider):
    """A few checks on the shop: the same bugs are reported and nothing is asked."""
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    shop = replace(load_apps()["demo-shop"], url=f"http://localhost:{port}")
    monkeypatch.setattr(runs, "get_app", lambda _name: shop)
    few_checks = replace(runs.settings, playbook_max_cases=12)
    monkeypatch.setattr(runs, "settings", few_checks)
    monkeypatch.setattr("argus.config.settings", few_checks)
    monkeypatch.setenv("ARGUS_REPLAY_DIR", str(tmp_path / "replays"))
    path, made = record("demo-shop", tmp_path / "recorded")
    assert {"spec parser", "explorer"} <= {call["purpose"] for call in made.calls}
    assert made.header["bugs_reported"] and path.stat().st_size < 1_000_000

    for name in ENVIRONMENT:
        monkeypatch.delenv(name)

    async def refuse(**_):
        raise AssertionError("a recorded run called the provider")

    monkeypatch.setattr(provider, "generate", refuse)
    result = check("demo-shop", output=tmp_path / "played")
    assert (result.missing, result.lost_bugs) == ([], [])
    [run_dir] = (tmp_path / "played" / "runs").iterdir()
    assert runs.recorded_marker(run_dir)["name"] == "demo-shop"
    assert "Recorded model responses" in (run_dir / "reports" / "bug_report.html").read_text(encoding="utf-8")
    assert re.search(r'"llm_call"', (run_dir / "events.ndjson").read_text(encoding="utf-8"))
