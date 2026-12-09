"""PR-07 benchmark harness and scorer (benchmarks/scripts/run_benchmark.py, score.py)."""

from __future__ import annotations

import json
import sys
import urllib.request
from contextlib import contextmanager
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "benchmarks" / "scripts"))

import run_benchmark  # noqa: E402
import score as scoring  # noqa: E402

CLASSES = json.loads((ROOT / "benchmarks" / "classes.json").read_text(encoding="utf-8"))
APP = "fixture-app"
MANIFEST = {"schema_version": "2.0", "benchmark": "fixture", "bugs": [
    {"id": "A", "app": APP, "class": "reflected-xss", "split": "dev", "routes": ["/search"]},
    {"id": "B", "app": APP, "class": "auth-bypass", "split": "dev", "routes": ["/account"]},
    {"id": "C", "app": APP, "class": "broken-image", "split": "dev", "routes": ["/"]},
]}


def report(rid: str, path: str, action: str, attempts: int = 3, successes: int = 3) -> dict:
    return {"id": f"report-{rid}", "category": "functional", "affected_paths": [],
            "steps": [], "expected": "", "actual": "",
            "evidence": {"finding_id": rid, "failed_step_index": 1,
                         "steps": [{"action": "goto", "value": path}, {"action": action}],
                         "network": [], "console": [],
                         "reproduction": {"attempts": attempts, "successes": successes}}}


def fixture_run(tmp_path: Path, name: str = "run-1", *, recall_case: str = "default",
                seconds: float = 120.0, cost: float = 0.25) -> Path:
    run_dir = tmp_path / name
    (run_dir / "reports").mkdir(parents=True)
    reports = [
        report("f1", "/search", "assert_no_unsafe_markup"),    # A: match
        report("f2", "/search", "assert_no_unsafe_markup"),    # A: duplicate
        report("f3", "/account", "assert_protected_route"),    # B: match, replays 3/5 -> not found
        report("f4", "/elsewhere", "assert_named_control"),    # false positive
        report("f5", "/about", "assert_named_control"),        # bonus (override)
    ]
    if recall_case == "all":
        reports.append(report("f6", "/", "assert_no_broken_images"))  # C: match, found
    (run_dir / "reports" / "bug_reports.json").write_text(json.dumps(reports), encoding="utf-8")
    (run_dir / "state.json").write_text(json.dumps({
        "coverage": {"route": 0.75, "spec_journey": 0.5, "form": 1.0, "element_interaction": 0.4},
        "metrics": {"run_seconds": seconds, "estimated_cost_usd": cost, "tokens_used": 1000},
    }), encoding="utf-8")
    (run_dir / "metrics.json").write_text(json.dumps({"flake_rate": 0.05}), encoding="utf-8")
    replays = {"f1": {"attempts": 5, "successes": 5}, "f2": {"attempts": 5, "successes": 5},
               "f3": {"attempts": 5, "successes": 3}, "f4": {"attempts": 5, "successes": 0},
               "f5": {"attempts": 5, "successes": 2}}
    if recall_case == "all":
        replays["f6"] = {"attempts": 5, "successes": 4}
    (run_dir / scoring.REPRODUCTION_FILE).write_text(json.dumps(replays), encoding="utf-8")
    (run_dir / "events.ndjson").write_text("", encoding="utf-8")
    return run_dir


OVERRIDES = [{"report_id": "report-f5", "decision": "bonus", "reviewer": "test", "note": "real"}]


def score_fixture(run_dir: Path, **kwargs) -> dict:
    return scoring.score_run(run_dir, manifest=MANIFEST, classes=CLASSES, app=APP,
                             overrides=OVERRIDES, **kwargs)


# ------------------------------------------------------- hand-calculated metrics

def test_fixture_metrics_match_hand_calculation(tmp_path):
    result = score_fixture(fixture_run(tmp_path))
    # 3 bugs. A found (f1, 5/5). B matched by f3 but only 3/5 replays: not found. C missed.
    assert result["found"] == 1 and result["matched"] == 2
    assert result["recall"] == pytest.approx(1 / 3)
    assert result["detection_rate"] == pytest.approx(2 / 3)
    # 5 reports: f1 match, f2 duplicate, f3 match, f4 false positive, f5 bonus.
    assert result["precision"] == pytest.approx(4 / 5)            # (2 match + 1 dup + 1 bonus) / 5
    assert result["false_positives"] == 1 and result["false_positive_rate"] == pytest.approx(1 / 5)
    assert result["bonus"] == 1
    assert result["duplicate_rate"] == pytest.approx(1 / 3)       # 1 dup / (2 match + 1 dup)
    assert result["f1"] == pytest.approx(2 * 0.8 * (1 / 3) / (0.8 + 1 / 3))
    # Replays: (5 + 5 + 3 + 0 + 2) / 25.
    assert result["reproduction_rate"] == pytest.approx(15 / 25)
    assert result["per_family"] == {"security": {"bugs": 2, "found": 1}, "lists": {"bugs": 1, "found": 0}}
    assert result["missed"] == ["B", "C"]
    assert (result["route_coverage"], result["journey_coverage"]) == (0.75, 0.5)
    assert (result["run_seconds"], result["cost_usd"], result["flake_rate"]) == (120.0, 0.25, 0.05)


def test_gate_counts_are_used_when_there_was_no_5x_replay(tmp_path):
    run_dir = fixture_run(tmp_path)
    (run_dir / scoring.REPRODUCTION_FILE).unlink()
    result = score_fixture(run_dir)
    assert result["found"] == 0  # the gate's 3 attempts never satisfy "4 of 5"
    assert result["matched"] == 2


def test_clean_build_counts_every_report_as_a_false_positive(tmp_path):
    result = score_fixture(fixture_run(tmp_path), clean=True)
    assert result["bugs"] == 0 and result["found"] == 0
    assert result["false_positives"] == 4 and result["bonus"] == 1   # the override still holds


def test_cost_and_time_fall_back_to_events(tmp_path):
    run_dir = fixture_run(tmp_path)
    (run_dir / "state.json").write_text(json.dumps({"coverage": {}}), encoding="utf-8")
    events = [
        {"type": "llm_call", "payload": {"estimated_cost_usd": 0.1, "tokens_used": 10}},
        {"type": "llm_call", "payload": {"estimated_cost_usd": 0.05, "tokens_used": 5}},
        {"type": "run_completed", "payload": {"duration_seconds": 90.0}},
    ]
    (run_dir / "events.ndjson").write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
    stats = scoring.run_stats(run_dir)
    assert stats["cost_usd"] == pytest.approx(0.15) and stats["tokens"] == 15
    assert stats["run_seconds"] == 90.0


# ------------------------------------------------------------- repeated runs

def test_repeated_runs_report_mean_and_range(tmp_path):
    first = score_fixture(fixture_run(tmp_path, "run-1", seconds=100, cost=0.2))
    second = score_fixture(fixture_run(tmp_path, "run-2", recall_case="all", seconds=140, cost=0.4))
    summary = scoring.aggregate([first, second])
    assert summary["runs"] == 2
    assert summary["recall"] == {"mean": pytest.approx(0.5), "min": pytest.approx(1 / 3),
                                 "max": pytest.approx(2 / 3), "n": 2}
    assert summary["run_seconds"]["mean"] == 120 and summary["run_seconds"]["min"] == 100
    assert summary["cost_usd"]["max"] == pytest.approx(0.4)
    assert summary["found_in_runs"] == {"A": 2, "B": 0, "C": 1}
    assert summary["per_family_recall"]["lists"] == {"mean": 0.5, "min": 0.0, "max": 1.0}

    table = scoring.markdown_table(summary, title="fixture (dev)")
    assert "| Recall (found) | 50% | 33% – 67% |" in table
    assert "| Time per run | 120 s | 100 s – 140 s |" in table
    assert "| lists | 50% | 0% – 100% |" in table


def test_scoreboard_event_has_the_fields_the_dashboard_reads(tmp_path):
    run_dir = fixture_run(tmp_path)
    result = score_fixture(run_dir)
    scoring.emit_scoreboard(run_dir, result)
    event = json.loads((run_dir / "events.ndjson").read_text(encoding="utf-8").splitlines()[-1])
    assert event["type"] == "scoreboard_update" and event["run_id"] == "run-1"
    assert event["payload"]["true_positive"] == 1
    assert event["payload"]["false_positive"] == 1
    assert event["payload"]["recall"] == pytest.approx(1 / 3)


def test_score_cli_markdown(tmp_path, capsys):
    run_dir = fixture_run(tmp_path)
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps(MANIFEST), encoding="utf-8")
    scoring.main(["--app", APP, "--run", str(run_dir), "--manifest", str(manifest),
                  "--overrides", str(tmp_path / "none.json"), "--markdown"])
    assert "| Bugs found | 1 | — |" in capsys.readouterr().out


# ------------------------------------------------------------------ harness

def test_hosted_app_runs_with_exactly_the_configured_flags():
    with run_benchmark.hosted_app("sample-realworld", "BUG-FN-06") as (url, reset):
        with urllib.request.urlopen(url + "api/stories", timeout=5) as response:
            assert json.loads(response.read())["bugs"] == ["BUG-FN-06"]
        reset()
    with run_benchmark.hosted_app("sample-realworld", "") as (url, _):
        with urllib.request.urlopen(url + "api/stories", timeout=5) as response:
            assert json.loads(response.read())["bugs"] == []


def _fake_runs(tmp_path):
    calls = []

    def run_once(url, spec, output, seed):
        calls.append(("run", url, seed))
        run_dir = fixture_run(output, f"run-{seed}")
        (run_dir / scoring.REPRODUCTION_FILE).unlink()
        return run_dir

    def replay_once(run_dir, url, n, reset):
        calls.append(("replay", run_dir.name, n))
        counts = {f"f{i}": {"attempts": n, "successes": n} for i in range(1, 6)}
        (run_dir / scoring.REPRODUCTION_FILE).write_text(json.dumps(counts), encoding="utf-8")
        return counts

    return calls, run_once, replay_once


def test_benchmark_runs_replays_scores_and_writes_results(tmp_path, monkeypatch):
    monkeypatch.setattr(run_benchmark.scoring, "load_inputs", lambda *a: (MANIFEST, CLASSES, OVERRIDES))
    calls, run_once, replay_once = _fake_runs(tmp_path)
    config = {"name": "conduit", "app": APP, "spec": "s", "flags": "", "path": "/"}
    record = run_benchmark.benchmark(
        config, runs=2, seed=7, clean=False, heldout=None, url="http://app.test/", reset_url=None,
        replays=5, output=tmp_path / "out", run_once=run_once, replay_once=replay_once)
    assert [c[0] for c in calls] == ["run", "replay", "run", "replay"]
    assert [c[2] for c in calls if c[0] == "run"] == [7, 8]              # seeded per run
    assert record["summary"]["runs"] == 2
    assert record["summary"]["found"]["mean"] == 2                       # 5/5 replays: A and B found
    out = Path(record["out_dir"])
    assert (out / "results.json").is_file() and "| Recall (found) |" in (out / "results.md").read_text(encoding="utf-8")
    events = (out / "run-7" / "events.ndjson").read_text(encoding="utf-8")
    assert "scoreboard_update" in events


def test_heldout_mode_applies_patch_and_scores_the_private_manifest(tmp_path, monkeypatch):
    private = tmp_path / "argus-heldout"
    private.mkdir()
    (private / "manifest.json").write_text(json.dumps({"bugs": [
        {"id": "X-1", "flag": "BUGS=X-1"}, {"id": "X-2", "flag": "BUGS=X-2"}]}), encoding="utf-8")
    seen = {}

    @contextmanager
    def fake_applied(path):
        seen["applied"] = path
        yield path / "manifest.json"
        seen["reverted"] = True

    def fake_inputs(manifest_path, *_):
        seen["manifest"] = manifest_path
        return MANIFEST, CLASSES, OVERRIDES

    @contextmanager
    def fake_host(app, flags, path):
        seen["flags"] = flags
        yield "http://hosted.test/", lambda: None

    monkeypatch.setattr(run_benchmark, "applied", fake_applied)
    monkeypatch.setattr(run_benchmark.scoring, "load_inputs", fake_inputs)
    monkeypatch.setattr(run_benchmark, "hosted_app", fake_host)
    _, run_once, replay_once = _fake_runs(tmp_path)
    record = run_benchmark.benchmark(
        {"name": "conduit", "app": APP, "spec": "s", "flags": "PUBLIC-1", "path": "/"},
        runs=1, seed=1, clean=False, heldout=private, url=None, reset_url=None, replays=5,
        output=tmp_path / "out", run_once=run_once, replay_once=replay_once)
    assert seen == {"applied": private, "manifest": private / "manifest.json",
                    "flags": "X-1,X-2", "reverted": True}
    assert record["mode"] == "held-out" and record["flags"] == "(private)"
    assert record["runs"][0]["split"] == "held-out"


def test_configs_are_valid():
    for path in (ROOT / "benchmarks" / "configs").glob("*.json"):
        config = run_benchmark.load_config(path)
        assert (ROOT / "apps" / config["app"] / "app.py").is_file()
        assert config["replays"] == 5
