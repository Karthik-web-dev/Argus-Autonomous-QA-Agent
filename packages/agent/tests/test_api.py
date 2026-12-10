from __future__ import annotations

import json
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread
from types import SimpleNamespace

from argus import api
from argus.api import RunService
from argus.cancellation import raise_if_cancelled
from argus.run_store import RunStore
from argus_contracts.models import Spec, Step, TestCase
from fastapi.testclient import TestClient


def _sse_frames(text: str) -> list[tuple[int, dict]]:
    frames = []
    for frame in text.strip().split("\n\n"):
        fields = dict(line.split(":", 1) for line in frame.splitlines() if ":" in line)
        if "id" in fields and "data" in fields:
            frames.append(
                (int(fields["id"].strip()), json.loads(fields["data"].strip()))
            )
    return frames


def _configure_api(monkeypatch, tmp_path: Path, *, token: str = "") -> None:
    monkeypatch.setattr(
        api,
        "settings",
        SimpleNamespace(artifact_dir=tmp_path, allowed_domains=(), api_token=token),
    )
    monkeypatch.setattr(api, "run_service", RunService(tmp_path))


def test_fixture_run_sse_resume_run_index_and_artifact_urls(tmp_path, monkeypatch):
    monkeypatch.delenv("ARGUS_API_TOKEN", raising=False)
    _configure_api(monkeypatch, tmp_path)
    with TestClient(api.app) as client:
        response = client.post(
            "/runs?mode=fixture",
            json={"url": "http://localhost:3100", "spec": "Fixture run"},
        )
        assert response.status_code == 202
        run_id = response.json()["run_id"]

        streamed = _sse_frames(client.get(f"/runs/{run_id}/events").text)
        sequences = [sequence for sequence, _ in streamed]
        assert len(streamed) == 60
        assert sequences == list(range(60))
        assert streamed[-1][1]["type"] == "run_completed"

        resumed = _sse_frames(
            client.get(f"/runs/{run_id}/events", headers={"Last-Event-ID": "24"}).text
        )
        assert [sequence for sequence, _ in resumed] == list(range(25, 60))

        detail = client.get(f"/runs/{run_id}")
        assert detail.status_code == 200
        assert detail.json()["status"] == "completed"
        assert detail.json()["artifacts"]
        report = next(
            item
            for item in detail.json()["artifacts"]
            if item["path"] == "reports/bug_reports.json"
        )
        artifact = client.get(report["url"])
        assert artifact.status_code == 200
        assert json.loads(artifact.text)

        listed = client.get("/runs").json()
        assert listed["total"] == 1
        assert listed["items"][0]["run_id"] == run_id
        assert RunStore(tmp_path).get(run_id)["status"] == "completed"


def test_stopping_a_run_marks_it_cancelled_and_ends_its_event_stream(tmp_path, monkeypatch):
    monkeypatch.delenv("ARGUS_API_TOKEN", raising=False)
    _configure_api(monkeypatch, tmp_path)
    started = Event()

    def run_until_cancelled(_components, *, run_id, **_kwargs):
        started.set()
        while True:
            raise_if_cancelled(run_id)
            time.sleep(0.01)

    monkeypatch.setattr(api, "build_live_components", lambda **_kwargs: {})
    monkeypatch.setattr(api, "run_supervisor", run_until_cancelled)
    with TestClient(api.app) as client:
        run_id = client.post("/runs", json={"url": "http://localhost:3100", "spec": "Stop me"}).json()["run_id"]
        assert started.wait(timeout=10)
        assert client.post(f"/runs/{run_id}/cancel").json()["status"] == "cancelling"
        # The stream only closes once the run has a final status.
        events = [event for _, event in _sse_frames(client.get(f"/runs/{run_id}/events").text)]
        detail = client.get(f"/runs/{run_id}").json()

    assert events[-1]["payload"] == {"code": "run_cancelled", "message": "Run stopped by user"}
    assert detail["status"] == "cancelled"
    assert detail["error"] == "Stopped by user"


def test_stopping_a_run_left_by_an_earlier_api_process_cancels_it_at_once(tmp_path, monkeypatch):
    monkeypatch.delenv("ARGUS_API_TOKEN", raising=False)
    _configure_api(monkeypatch, tmp_path)
    api.run_service.store.create("orphan", "http://localhost:3100", "Interrupted run")
    api.run_service.store.update("orphan", status="running")
    with TestClient(api.app) as client:
        assert client.post("/runs/orphan/cancel").json() == {"run_id": "orphan", "status": "cancelled"}
        assert client.get("/runs/orphan").json()["status"] == "cancelled"


def test_real_run_start_and_api_token_protection(tmp_path, monkeypatch):
    _configure_api(monkeypatch, tmp_path, token="local-test-token")
    monkeypatch.setenv("ARGUS_API_TOKEN", "local-test-token")

    journey = TestCase(
        id="api-journey",
        journey="Continue",
        description="Click the Continue button.",
        expected="The target remains available.",
        steps=[Step(action="click", locator='role=button[name="Continue"]'),
               Step(action="assert", value="Target ready")],
    )

    def parse_spec_without_provider(_self, description: str) -> Spec:
        # Keep this API integration test independent of model-provider credentials.
        return Spec(description=description, journeys=[journey])

    monkeypatch.setattr(
        "argus.supervisor.live_components.LiveSpecParser.parse",
        parse_spec_without_provider,
    )
    monkeypatch.setattr(
        "argus.supervisor.live_components.LivePlaybook.generate",
        lambda _self, _spec: [],
    )

    class TargetHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = b"<!doctype html><title>API target</title><h1>Target ready</h1><button>Continue</button>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, _format, *_args):
            return

    target_server = ThreadingHTTPServer(("127.0.0.1", 0), TargetHandler)
    target_thread = Thread(target=target_server.serve_forever, daemon=True)
    target_thread.start()
    target_url = f"http://127.0.0.1:{target_server.server_port}"
    try:
        with TestClient(api.app) as client:
            assert client.get("/health").status_code == 200
            request = {"url": target_url, "spec": "Real run"}
            assert client.post("/runs", json=request).status_code == 401

            headers = {"Authorization": "Bearer local-test-token"}
            response = client.post("/runs", json=request, headers=headers)
            assert response.status_code == 202
            run_id = response.json()["run_id"]
            events = client.get(f"/runs/{run_id}/events", headers=headers)
            frames = _sse_frames(events.text)
            assert [sequence for sequence, _ in frames] == list(range(len(frames)))
            event_types = [event["type"] for _, event in frames]
            assert event_types[0] == "run_started"
            assert "phase_changed" in event_types
            assert "agent_active" in event_types
            assert "page_discovered" in event_types
            assert "action" in event_types
            assert event_types[-1] == "run_completed"
            assert "error" not in event_types
            action = next(event for _, event in frames if event["type"] == "action")
            assert action["payload"]["action"] == "click"
            assert action["payload"]["rationale"]
            resumed = client.get(
                f"/runs/{run_id}/events",
                headers={**headers, "Last-Event-ID": "0"},
            )
            assert [sequence for sequence, _ in _sse_frames(resumed.text)] == list(
                range(1, len(frames))
            )
            detail = client.get(f"/runs/{run_id}", headers=headers).json()
            assert detail["status"] == "completed"
            assert detail["summary"]["app_graph"]["nodes"]
            assert detail["summary"]["test_results"][0]["verdict"] == "PASS"
            assert detail["summary"]["test_results"][0]["evidence"]["actual"] == 'The page showed "Target ready".'
    finally:
        target_server.shutdown()
        target_server.server_close()
        target_thread.join(timeout=2)


def test_reports_endpoint_serves_reports_with_their_gate_and_red_team_results(tmp_path, monkeypatch):
    monkeypatch.delenv("ARGUS_API_TOKEN", raising=False)
    _configure_api(monkeypatch, tmp_path)
    with TestClient(api.app) as client:
        assert client.get("/runs/does-not-exist/reports").status_code == 404
        run_id = client.post("/runs?mode=fixture", json={"url": "http://localhost:3100", "spec": "Fixture run"}).json()["run_id"]
        client.get(f"/runs/{run_id}/events")  # drain the stream: the run has finished

        body = client.get(f"/runs/{run_id}/reports").json()
        assert set(body) == {"reports", "gates", "verifications"}
        assert body["reports"] and body["gates"] and body["verifications"]
        gated = {gate["finding_id"] for gate in body["gates"]}
        reviewed = {result["finding_id"] for result in body["verifications"]}
        for report in body["reports"]:  # every card can show its gate and Red Team chips
            assert report["evidence"]["finding_id"] in gated & reviewed


def test_reports_endpoint_says_when_a_run_has_not_filed_reports(tmp_path, monkeypatch):
    monkeypatch.delenv("ARGUS_API_TOKEN", raising=False)
    _configure_api(monkeypatch, tmp_path)
    api.run_service.store.create("run-unfinished", "http://localhost:3100", "spec")
    with TestClient(api.app) as client:
        assert client.get("/runs/run-unfinished/reports").status_code == 409


def test_replay_endpoint_serves_a_saved_case_replay_gzipped(tmp_path, monkeypatch):
    import gzip

    monkeypatch.delenv("ARGUS_API_TOKEN", raising=False)
    _configure_api(monkeypatch, tmp_path)
    api.run_service.store.create("run-replay", "http://localhost:3100", "spec")
    replays = api.run_service.store.runs_root / "run-replay" / "replays"
    replays.mkdir(parents=True)
    (replays / "case-1.json.gz").write_bytes(gzip.compress(json.dumps({"events": [1, 2]}).encode()))
    with TestClient(api.app) as client:
        response = client.get("/runs/run-replay/replays/case-1.json.gz")
        assert response.status_code == 200 and response.json() == {"events": [1, 2]}
        assert response.headers["content-encoding"] == "gzip"
        assert client.get("/runs/run-replay/replays/missing.json.gz").status_code == 404
        assert client.get("/runs/run-replay/replays/..%2Fstate.json").status_code in {400, 404}
        assert client.get("/runs/run-replay/replays/notes.txt").status_code == 400
        assert client.get("/runs/nope/replays/case-1.json.gz").status_code == 404
