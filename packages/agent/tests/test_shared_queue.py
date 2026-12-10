"""Parallel testers share their cases, so slowing one down for viewers costs no run time."""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from uuid import uuid4

import pytest
from argus import api
from argus.agents import tester
from argus.api import RunService
from argus.api.screencast import ScreencastHub
from argus.state.test_case import Step
from argus.state.test_case import TestCase as Case
from argus.supervisor.case_queue import SharedQueue
from argus.supervisor.live_components import LiveTester
from argus_contracts.artifacts import RunArtifactLayout
from fastapi.testclient import TestClient

PAGE = "data:text/html,<title>T</title><button>Go</button>"


def _cases(prefix: str, count: int) -> list[Case]:
    return [Case(id=f"{prefix}{index}", journey="j", description="d", expected="ok",
                 steps=[Step(action="wait", timeout_ms=1)]) for index in range(count)]


def test_workers_run_their_own_cases_first_then_help_the_one_with_most_left():
    queue = SharedQueue()
    queue.join(0, _cases("a", 1))
    queue.join(1, _cases("b", 3))
    queue.join(2, _cases("c", 2))
    assert [queue.take(0).case.id for _ in range(3)] == ["a0", "b2", "b1"]
    assert queue.take(1).case.id == "b0"
    assert [queue.take(1).case.id for _ in range(2)] == ["c1", "c0"]
    assert queue.take(0) is None


def test_only_the_followed_worker_is_paced_and_never_the_last_cases():
    followed = {"worker": None}
    queue = SharedQueue(lambda: followed["worker"])
    for worker in range(3):
        queue.join(worker, _cases(str(worker), 2))
    assert [queue.should_pace(worker) for worker in range(3)] == [True, False, False]
    followed["worker"] = 2
    assert [queue.should_pace(worker) for worker in range(3)] == [False, False, True]
    followed["worker"] = 9  # no such worker: back to the first
    assert queue.should_pace(0)
    for _ in range(5):
        queue.take(0)
    assert not queue.should_pace(0)


def test_a_single_worker_is_always_paced():
    queue = SharedQueue()
    queue.join(0, _cases("a", 1))
    queue.take(0)
    assert queue.should_pace(0)


@pytest.fixture
def slow_worker(monkeypatch):
    """Cases take 50 ms, or 600 ms when paced. Records which thread ran each."""
    ran: dict[str, int] = {}

    async def execute(session, case, layout, *, step_delay_ms=0, replay_worker_id=None, **kwargs):
        import asyncio

        from argus_contracts.models import Evidence

        ran[case.id] = replay_worker_id
        await asyncio.sleep(0.6 if step_delay_ms else 0.05)
        if case.id == "boom":
            raise ValueError("boom")
        return "PASS", Evidence(steps=case.steps, expected="ok", actual="ok"), 1

    monkeypatch.setattr(tester, "execute_case", execute)
    return ran


def _run_shards(live: LiveTester, shards: list[list[Case]]):
    ready = threading.Barrier(len(shards))

    def run(worker: int):
        ready.wait()
        return live.run_shard(shards[worker], PAGE, worker_id=worker)

    with ThreadPoolExecutor(len(shards)) as pool:
        return [pool.submit(run, worker) for worker in range(len(shards))]


def test_each_shard_returns_its_own_results_whoever_ran_them(tmp_path, slow_worker):
    layout = RunArtifactLayout(tmp_path, "shared").initialize()
    shards = [_cases("a", 12), _cases("b", 2)]
    live = LiveTester(layout, on_screencast_frame=lambda frame: None)
    futures = _run_shards(live, shards)
    for shard, future in zip(shards, futures, strict=True):
        assert [result.test_id for result in future.result()] == [case.id for case in shard]
    assert 1 in {slow_worker[case.id] for case in shards[0]}, "the idle worker helped"


def test_a_failed_case_fails_its_owner_instead_of_hanging_it(tmp_path, slow_worker):
    layout = RunArtifactLayout(tmp_path, "failed").initialize()
    boom = _cases("x", 1)[0].model_copy(update={"id": "boom"})
    started = time.monotonic()
    # Worker 1 runs out first and takes the last of worker 0's cases.
    futures = _run_shards(LiveTester(layout), [[*_cases("a", 8), boom], []])
    with pytest.raises(ValueError, match="boom"):
        futures[0].result()
    assert time.monotonic() - started < 30


def test_a_viewer_can_choose_the_worker_to_follow(tmp_path, monkeypatch):
    monkeypatch.setenv("ARGUS_API_TOKEN", "")
    monkeypatch.setattr(api, "settings", SimpleNamespace(artifact_dir=tmp_path, allowed_domains=(), api_token=""))
    monkeypatch.setattr(api, "run_service", RunService(tmp_path))
    run_id = uuid4().hex
    api.run_service.store.create(run_id, "http://localhost", "follow test")
    hub = ScreencastHub(run_id)
    api.run_service.screencasts[run_id] = hub
    with TestClient(api.app) as client, client.websocket_connect(f"/runs/{run_id}/screencast") as websocket:
        websocket.send_json({"type": "auth", "token": ""})
        assert websocket.receive_json()["kind"] == "ready"
        websocket.send_text("not json")
        websocket.send_json({"type": "follow", "worker_id": "2"})
        websocket.send_json({"type": "follow", "worker_id": 2})
        deadline = time.monotonic() + 5
        while hub.followed_worker != 2 and time.monotonic() < deadline:
            time.sleep(0.02)
    assert hub.followed_worker == 2
