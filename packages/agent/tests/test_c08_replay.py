"""C-08: DOM replay recording (rrweb) of a test case."""

from __future__ import annotations

import asyncio
import gzip
import json
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from itertools import pairwise
from pathlib import Path

from argus.agents.tester import execute_case
from argus.browser.session import BrowserSessionFactory
from argus.evidence.dom_replay import STEP_TAG, DomReplayRecorder
from argus.evidence.recorder import EvidenceRedactor
from argus.oracles.common import replay_ref_for
from argus_contracts.artifacts import RunArtifactLayout
from argus_contracts.models import ReplayInfo, Step, TestCase, TestResult

PASSWORD = "Sup3r-Secret-Pa55!"
TOKEN = "sk_live_" + "9" * 24
PAGE = f"""<!doctype html><html><head><title>Sign in</title></head><body>
<h1>Sign in</h1>
<form onsubmit="event.preventDefault(); document.getElementById('status').textContent = 'Welcome back';">
  <label>Email <input name="email" type="email"></label>
  <label>Password <input name="password" type="password" value="{PASSWORD}-prefilled"></label>
  <label>API key <input name="api_key" type="text"></label>
  <button type="submit">Sign in</button>
</form>
<p id="status" role="status"></p>
</body></html>""".encode()


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.startswith("/no-such-page"):
            self.send_response(404)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"<h1>Page not found</h1>")
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.end_headers()
        self.wfile.write(PAGE)

    def log_message(self, *args):
        return


@contextmanager
def _site() -> Iterator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


SIGN_IN = TestCase(id="sign-in", journey="Sign in", description="Sign in", expected="Welcome back", steps=[
    Step(action="fill", locator='role=textbox[name="Email"]', value="ada@example.test", timeout_ms=5000),
    Step(action="fill", locator="label=Password", value=PASSWORD, timeout_ms=5000),
    Step(action="fill", locator='role=textbox[name="API key"]', value=TOKEN, timeout_ms=5000),
    Step(action="click", locator='role=button[name="Sign in"]', timeout_ms=5000),
])


def _run(url: str, tmp_path: Path, *, record: bool, run_id: str = "run-c08"):
    layout = RunArtifactLayout(tmp_path / "runs", run_id).initialize()

    async def scenario():
        async with BrowserSessionFactory(artifact_dir=layout.artifacts_dir) as factory:
            session, _ = await factory.new_context("chromium", artifact_id=SIGN_IN.id)
            return await execute_case(session, SIGN_IN, layout, initial_url=url, record_replay=record,
                                      replay_worker_id=2)

    verdict, evidence, _ = asyncio.run(asyncio.wait_for(scenario(), timeout=120))
    return layout, verdict, evidence


def _load(layout: RunArtifactLayout, info: ReplayInfo) -> tuple[dict, str]:
    raw = gzip.decompress((layout.run_dir / info.path).read_bytes()).decode("utf-8")
    return json.loads(raw), raw


def test_a_case_is_recorded_in_order_with_step_markers_and_no_secrets(tmp_path):
    with _site() as url:
        layout, verdict, evidence = _run(url, tmp_path, record=True)

    assert verdict == "PASS"
    info = evidence.replay
    assert info is not None and info.fallback is None and not info.truncated
    document, raw = _load(layout, info)
    events = document["events"]
    assert [event["type"] for event in events[:2]] == [4, 2]  # meta, then the full snapshot
    assert all(a["timestamp"] <= b["timestamp"] for a, b in pairwise(events))
    markers = [event for event in events if event["type"] == 5 and event["data"]["tag"] == STEP_TAG]
    assert [marker["data"]["payload"]["step_index"] for marker in markers] == [0, 1, 2, 3]
    assert list(info.step_offsets_ms) == ["0", "1", "2", "3"]
    assert document["worker_id"] == 2 and document["case_id"] == "sign-in"
    assert "Welcome back" in raw  # the page's reaction is in the recording
    # Passwords are masked in the page by rrweb, typed secrets are redacted by Argus.
    assert PASSWORD not in raw
    assert TOKEN not in raw


def test_the_cursor_travels_to_each_target_in_the_recording(tmp_path):
    with _site() as url:
        layout, verdict, evidence = _run(url, tmp_path, record=True)

    assert verdict == "PASS"
    document, _ = _load(layout, evidence.replay)
    positions = [position for event in document["events"]
                 if event["type"] == 3 and event["data"].get("source") == 1
                 for position in event["data"]["positions"]]
    # Four pointer steps, each a multi-point glide rather than a single jump.
    assert len(positions) >= 4 * 4
    assert len({(round(p["x"]), round(p["y"])) for p in positions}) >= 12


def test_replay_is_opt_in_so_gate_and_red_team_runs_never_overwrite_it(tmp_path):
    with _site() as url:
        layout, _, evidence = _run(url, tmp_path, record=False)
    assert evidence.replay is None
    assert not (layout.run_dir / "replays").exists()


def test_replay_can_be_switched_off(tmp_path, monkeypatch):
    from dataclasses import replace

    from argus import config

    monkeypatch.setattr(config, "settings", replace(config.settings, replay_enabled=False))
    with _site() as url:
        _, _, evidence = _run(url, tmp_path, record=True)
    assert evidence.replay is None


def _recorder(tmp_path: Path, max_bytes: int = 10_000) -> DomReplayRecorder:
    return DomReplayRecorder(run_dir=tmp_path / "run-x", case_id="case/1", redactor=EvidenceRedactor(),
                             max_bytes=max_bytes)


def test_hitting_the_size_cap_truncates_cleanly(tmp_path):
    recorder = _recorder(tmp_path, max_bytes=2_000)
    recorder._receive(None, json.dumps([{"type": 4, "timestamp": 1000, "data": {}},
                                        {"type": 2, "timestamp": 1001, "data": {"node": "x" * 100}}]))
    for index in range(50):
        recorder._receive(None, json.dumps([{"type": 3, "timestamp": 1002 + index, "data": {"text": "y" * 200}}]))
    info = recorder.save()
    assert info.truncated
    document = json.loads(gzip.decompress(recorder.path.read_bytes()))  # still valid JSON
    assert document["truncated"] is True
    assert len(json.dumps(document["events"])) <= 2_000 + 200
    assert recorder.path.name == "case_1.json.gz"


def test_a_page_the_recorder_could_not_capture_is_flagged_for_fallback(tmp_path):
    recorder = _recorder(tmp_path)
    recorder._receive(None, json.dumps([{"type": -1, "message": "blocked by CSP"}]))
    recorder.mark_step(0, action="click")
    info = recorder.save()
    assert info.fallback and "blocked by CSP" in info.fallback
    assert replay_ref_for(info, 0) is None  # findings do not link to an unusable replay


def test_finding_links_start_a_little_before_their_step():
    info = ReplayInfo(path="replays/c.json.gz", step_offsets_ms={"0": 500, "1": 4500, "2": 9000})
    assert replay_ref_for(info, 1).offset_ms == 2500
    assert replay_ref_for(info, 0).offset_ms == 0
    assert replay_ref_for(info, None).offset_ms == 7000  # whole-case finding: the last step
    assert replay_ref_for(None, 1) is None


# ------------------------------------------- planted bugs link to the moment they happened


def _planted(app: str, flag: str, steps: list[Step], tmp_path: Path, name: str):
    import importlib.util

    from argus.oracles import Execution, evaluate
    from argus_contracts.models import TestResult

    loader = importlib.util.spec_from_file_location(f"c08_{name}", Path(__file__).resolve().parents[3] / "apps" / app / "app.py")
    module = importlib.util.module_from_spec(loader)
    loader.loader.exec_module(module)
    module.BUGS = module.BugRegistry(flag)
    module.reset_state()
    module.Handler.log_message = lambda *args, **kwargs: None
    server = ThreadingHTTPServer(("127.0.0.1", 0), module.Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_port}/"
    case = TestCase(id=name, journey=name, description=name, steps=steps, expected="The journey works")
    layout = RunArtifactLayout(tmp_path / "runs", f"run-{name}").initialize()

    async def scenario():
        async with BrowserSessionFactory(artifact_dir=layout.artifacts_dir) as factory:
            session, _ = await factory.new_context("chromium", artifact_id=name)
            return await execute_case(session, case, layout, initial_url=url, record_replay=True)

    try:
        verdict, evidence, duration = asyncio.run(asyncio.wait_for(scenario(), timeout=120))
    finally:
        server.shutdown()
        server.server_close()
    result = TestResult(test_id=name, verdict=verdict, evidence=evidence, duration_ms=duration)
    findings = evaluate(Execution(test_case=case, result=result, target_url=url))
    return layout, evidence, [f for f in findings if f.oracle_id == "correlation"]


def _click(name: str) -> Step:
    return Step(action="click", locator=f'role=button[name="{name}"]', timeout_ms=5000)


def _fill(field: str, value: str) -> Step:
    return Step(action="fill", locator=f'role=textbox[name="{field}"]', value=value, timeout_ms=5000)


def _assert_opens_at_the_bug(layout, evidence, finding, text: str) -> None:
    ref = finding.replay_ref
    assert ref is not None and ref.path == evidence.replay.path
    submit_step = str(len(evidence.steps) - 1)  # the submit click is the case's last step
    assert ref.offset_ms == max(0, evidence.replay.step_offsets_ms[submit_step] - 2000)
    document, raw = _load(layout, evidence.replay)
    assert text in raw  # what the viewer sees at that moment is in the recording
    assert ref.offset_ms <= document["step_offsets_ms"][submit_step]


def test_sh03_card_opens_the_replay_at_the_false_success_toast(tmp_path):
    steps = [_click("Add Oat Milk to basket"), _fill("Full name", "Ada Lovelace"),
             _fill("Email", "ada@example.test"), _click("Submit order")]
    layout, evidence, [finding] = _planted("demo-shop", "SH-03", steps, tmp_path, "sh03")
    _assert_opens_at_the_bug(layout, evidence, finding, "Order placed!")


def test_hd04_card_opens_the_replay_at_the_silent_failure(tmp_path):
    steps = [_fill("Subject", "Printer's on fire"), _fill("Your email", "ada@example.test"), _click("Submit ticket")]
    layout, evidence, [finding] = _planted("demo-helpdesk", "HD-04", steps, tmp_path, "hd04")
    _assert_opens_at_the_bug(layout, evidence, finding, "Printer's on fire")


# ------------------------------------------------------------------- no contamination


class _BusyServer(ThreadingHTTPServer):
    request_queue_size = 128  # four workers' browsers connect at once


def test_the_recorder_does_not_change_what_argus_finds(tmp_path):
    """Recorder off vs on, same app and planted bugs: identical findings by symptom signature.

    benchmarks/scripts/replay_overhead.py repeats this over several rounds and measures
    the recorder's cost.
    """
    import importlib.util

    from argus.graph.parity import run_pipeline

    loader = importlib.util.spec_from_file_location("c08_shop", Path(__file__).resolve().parents[3] / "apps" / "demo-shop" / "app.py")
    shop = importlib.util.module_from_spec(loader)
    loader.loader.exec_module(shop)
    shop.BUGS = shop.BugRegistry("DEMO")
    shop.Handler.log_message = lambda *args, **kwargs: None
    server = _BusyServer(("127.0.0.1", 0), shop.Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_port}/"
    try:
        shop.reset_state()
        off = run_pipeline(url, tmp_path, "recorder-off", workers=4, replay=False)
        shop.reset_state()
        on = run_pipeline(url, tmp_path, "recorder-on", workers=4, replay=True)
    finally:
        server.shutdown()
        server.server_close()

    assert off.signatures, "the planted bugs should produce findings"
    missing = [off.described[sig] for sig in off.signatures - on.signatures]
    extra = [on.described[sig] for sig in on.signatures - off.signatures]
    assert (missing, extra) == ([], []), "recording the replay changed the findings"
    replays = list((tmp_path / "runs" / "recorder-on" / "replays").glob("*.json.gz"))
    assert len(replays) == on.test_results  # every case was recorded
    assert max(path.stat().st_size for path in replays) < 5 * 1024 * 1024


def test_a_journey_to_a_page_the_app_does_not_have_is_not_a_bug(tmp_path):
    from argus.oracles import Execution, evaluate

    case = TestCase(id="J-signin", journey="Sign in", description="d", expected="A sign-in form", steps=[
        Step(action="goto", value="/no-such-page", timeout_ms=5000),
        Step(action="assert", locator="input[name='email']", timeout_ms=2000),
    ])
    with _site() as url:
        layout = RunArtifactLayout(tmp_path / "runs", "run-404").initialize()

        async def scenario():
            async with BrowserSessionFactory(artifact_dir=layout.artifacts_dir) as factory:
                session, _ = await factory.new_context("chromium", artifact_id=case.id)
                return await execute_case(session, case, layout, initial_url=url)

        verdict, evidence, duration = asyncio.run(asyncio.wait_for(scenario(), timeout=120))
    assert verdict == "INCONCLUSIVE"
    assert "does not exist (HTTP 404)" in evidence.actual
    result = TestResult(test_id=case.id, verdict=verdict, evidence=evidence, duration_ms=duration)
    assert evaluate(Execution(test_case=case, result=result, target_url=url)) == []
