"""D-06: the test phase fans out to parallel workers without races."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import ThreadingHTTPServer
from itertools import pairwise
from pathlib import Path

import pytest
from argus.graph.build import _merge_unique, plan_shards, run_supervisor
from argus.models import BudgetExceeded, RunBudget, SharedRateLimiter
from argus.spec.data_factory import TestDataFactory
from argus_contracts.artifacts import RunArtifactLayout
from argus_contracts.models import RunEvent, Step
from argus_contracts.models import TestCase as ContractCase

REPO_ROOT = Path(__file__).resolve().parents[3]


def _case(case_id: str, steps: int) -> dict:
    return {"id": case_id, "steps": [{"action": "click"}] * steps}


# ------------------------------------------------------------------------------- sharding


def test_shards_cover_every_case_once_and_balance_the_load():
    cases = [_case(f"c{i}", steps) for i, steps in enumerate([9, 1, 1, 5, 2, 2, 7, 3, 1, 4])]
    shards = plan_shards(cases, 4)
    assert len(shards) == 4
    assert sorted(case["id"] for shard in shards for case in shard) == sorted(case["id"] for case in cases)
    loads = [sum(1 + len(case["steps"]) for case in shard) for shard in shards]
    assert max(loads) - min(loads) <= 10  # never worse than one heaviest case apart
    assert plan_shards(cases, 4) == shards  # deterministic, so a resumed run re-creates them


def test_shard_count_never_exceeds_the_cases_and_an_empty_plan_still_runs_one_worker():
    assert len(plan_shards([_case("a", 1), _case("b", 1)], 4)) == 2
    assert plan_shards([], 4) == [[]]
    assert plan_shards([_case("a", 1)], 1) == [[_case("a", 1)]]


def test_worker_results_merge_append_only_and_ignore_a_repeated_worker():
    merge = _merge_unique("test_id")
    merged = merge([{"test_id": "a", "v": 1}], [{"test_id": "b"}, {"test_id": "a", "v": 2}])
    assert merged == [{"test_id": "a", "v": 1}, {"test_id": "b"}]  # existing results are never overwritten
    assert merge(None, None) == []


# ------------------------------------------------------- shared state across worker threads


def _in_threads(count: int, target) -> list[BaseException]:
    errors: list[BaseException] = []

    def run() -> None:
        try:
            target()
        except BaseException as exc:  # noqa: BLE001 - surfaced by the assertion below
            errors.append(exc)

    threads = [threading.Thread(target=run) for _ in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    return errors


def test_rate_limiter_is_shared_by_workers_on_different_event_loops():
    limiter = SharedRateLimiter(requests_per_minute=6000)  # at most one call per 10 ms

    async def three_calls() -> None:
        for _ in range(3):
            await limiter.acquire()

    assert _in_threads(4, lambda: asyncio.run(three_calls())) == []
    stamps = sorted(limiter._timestamps)
    assert len(stamps) == 12
    assert min(b - a for a, b in pairwise(stamps)) >= 0.009


def test_run_budget_counts_calls_from_every_worker():
    budget = RunBudget(max_calls=100, max_tokens=10**9)

    async def reserve_many() -> None:
        for _ in range(25):
            await budget.reserve("run", 1)

    assert _in_threads(4, lambda: asyncio.run(reserve_many())) == []
    assert asyncio.run(budget.snapshot("run"))["calls"] == 100
    with pytest.raises(BudgetExceeded):
        asyncio.run(budget.reserve("run", 1))


def test_concurrent_event_appends_never_interleave(tmp_path):
    layout = RunArtifactLayout(tmp_path, "run-events").initialize()

    def write_many() -> None:
        for index in range(200):
            layout.append_event(RunEvent(id=f"{threading.get_ident()}-{index}", run_id="run-events",
                                         correlation_id="run-events", agent="tester", type="action",
                                         payload={"text": "x" * 500}))

    assert _in_threads(8, write_many) == []
    lines = layout.events_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1600
    assert all(json.loads(line)["run_id"] == "run-events" for line in lines)


def test_parallel_executions_never_share_synthetic_test_data():
    """No test-data collisions: every execution, on any worker, gets its own values."""
    case = ContractCase(id="signup", journey="Sign up", description="Sign up", steps=[
        Step(action="fill", locator="role=textbox[name='Email']", value="{{email}}"),
        Step(action="fill", locator="role=textbox[name='Username']", value="{{username}}"),
    ])
    factory = TestDataFactory()
    values: list[tuple[str, str]] = []
    lock = threading.Lock()

    def prepare_many() -> None:
        for _ in range(50):
            prepared = factory.prepare(case)
            with lock:
                values.append(tuple(step.value for step in prepared.test_case.steps))

    assert _in_threads(4, prepare_many) == []
    assert len(set(values)) == 200
    assert len({email for email, _ in values}) == 200


# ------------------------------------------------------------- the graph fans out with Send


def _fixture_run(tmp_path: Path, run_id: str, workers: int) -> tuple[dict, list[dict]]:
    from argus.stubs import GoldenFixtures, build_demo_registry

    layout = RunArtifactLayout(tmp_path / "runs", run_id)
    fixtures = GoldenFixtures()
    components = build_demo_registry(fixtures, layout).build()
    result = run_supervisor(components, target_url="http://localhost:3100",
                            spec_description=fixtures.spec.description, output_dir=tmp_path,
                            run_id=run_id, test_workers=workers)
    events = [json.loads(line) for line in layout.events_path.read_text(encoding="utf-8").splitlines()]
    return result, events


def test_fixture_graph_gives_the_same_results_with_one_or_four_workers(tmp_path):
    sequential, _ = _fixture_run(tmp_path, "fixture-seq", 1)
    parallel, events = _fixture_run(tmp_path, "fixture-par", 4)

    def summary(result: dict) -> tuple:
        state = result["state"]
        return ([item.test_id for item in state.test_results],
                sorted(item.symptom_signature for item in state.findings),
                [item.id for item in state.bugs_found])

    assert summary(parallel) == summary(sequential)
    workers = {event["payload"].get("worker") for event in events
               if event["type"] == "agent_active" and event["payload"]["phase"] == "test"}
    assert len(workers) == min(4, len(parallel["state"].test_cases)) > 1
    assert parallel["state"].metrics["test_workers"] == len(workers)
    assert parallel["state"].metrics["test_phase_seconds"] >= 0


def test_zero_workers_is_rejected(tmp_path):
    with pytest.raises(ValueError, match="test_workers"):
        _fixture_run(tmp_path, "fixture-zero", 0)


# ------------------------------------------------- parity on a real app with planted bugs


class _BusyServer(ThreadingHTTPServer):
    # The listen backlog is fixed when the server is created; the default (5) refuses
    # connections when four workers' browsers load pages at once.
    request_queue_size = 128


@contextmanager
def _app(name: str, flags: str) -> Iterator[tuple[str, object]]:
    loader = importlib.util.spec_from_file_location(f"d06_{name.replace('-', '_')}", REPO_ROOT / "apps" / name / "app.py")
    assert loader is not None and loader.loader is not None
    module = importlib.util.module_from_spec(loader)
    loader.loader.exec_module(module)
    module.BUGS = module.BugRegistry(flags)
    module.Handler.log_message = lambda *args, **kwargs: None
    server = _BusyServer(("127.0.0.1", 0), module.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/", module
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_parallel_run_finds_exactly_what_the_sequential_run_finds(tmp_path):
    """Parity by symptom_signature on the demo shop with every planted bug enabled.

    One round here keeps CI fast; benchmarks/scripts/parallel_speedup.py runs three
    rounds on Conduit and records the measured speedup.
    """
    from argus.graph.parity import run_pipeline

    with _app("demo-shop", "DEMO") as (url, module):
        module.reset_state()
        sequential = run_pipeline(url, tmp_path, "parity-seq", workers=1)
        module.reset_state()
        parallel = run_pipeline(url, tmp_path, "parity-par", workers=4)

    assert sequential.signatures, "the planted bugs should produce findings"
    assert parallel.test_results == sequential.test_results
    missing = [sequential.described[sig] for sig in sequential.signatures - parallel.signatures]
    extra = [parallel.described[sig] for sig in parallel.signatures - sequential.signatures]
    assert (missing, extra) == ([], []), "parallel run diverged from the sequential run"
