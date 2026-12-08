"""PR-07 benchmark harness: run a configuration N times, replay findings, score, write results.

    python benchmarks/scripts/run_benchmark.py --config benchmarks/configs/conduit.json
    python benchmarks/scripts/run_benchmark.py --config benchmarks/configs/conduit.json --runs 3 --clean
    python benchmarks/scripts/run_benchmark.py --config benchmarks/configs/conduit.json --heldout ..\\argus-heldout

The app is hosted in-process with exactly the configured bug flags (``--clean`` = no
flags), and its state is reset before every run, so a run's bugs are guaranteed rather
than trusted. ``--url`` targets an app you started yourself instead.

Each run gets a seed (``--seed`` + run index) exported as ARGUS_SEED and PYTHONHASHSEED.
Model calls already use temperature 0, but output is not fully deterministic; that is
why results are reported as mean and range over runs.

Writes ``benchmarks/runs/<name>-<mode>-<timestamp>/`` with ``results.json`` and
``results.md`` and appends a scoreboard_update event to every run.
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
import os
import subprocess
import sys
import threading
import time
import urllib.request
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

import score as scoring  # noqa: E402
from heldout import applied  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
BENCH = ROOT / "benchmarks"
DEFAULT_REPLAYS = 5


class _Server(ThreadingHTTPServer):
    request_queue_size = 128  # parallel workers open several connections at once


# --------------------------------------------------------------------- config

def load_config(path: Path) -> dict[str, Any]:
    config = json.loads(Path(path).read_text(encoding="utf-8"))
    for key in ("name", "app", "spec"):
        if not config.get(key):
            raise SystemExit(f"{path}: missing {key!r}")
    config.setdefault("flags", "")
    config.setdefault("runs", 1)
    config.setdefault("replays", DEFAULT_REPLAYS)
    config.setdefault("path", "/")
    return config


# ------------------------------------------------------------------- hosting

@contextmanager
def hosted_app(app: str, flags: str, path: str = "/") -> Iterator[tuple[str, Callable[[], None]]]:
    """Serve apps/<app>/app.py in this process with exactly ``flags``; yield (url, reset)."""
    source = ROOT / "apps" / app / "app.py"
    spec = importlib.util.spec_from_file_location(f"bench_{app.replace('-', '_')}", source)
    if spec is None or spec.loader is None:
        raise SystemExit(f"no app at {source}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.BUGS = module.BugRegistry(flags)
    module.Handler.log_message = lambda *args, **kwargs: None
    module.reset_state()
    server = _Server(("127.0.0.1", 0), module.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}{path}", module.reset_state
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@contextmanager
def external_app(url: str, reset_url: str | None) -> Iterator[tuple[str, Callable[[], None]]]:
    def reset() -> None:
        if reset_url:
            urllib.request.urlopen(urllib.request.Request(reset_url, method="POST"), timeout=10).read()

    yield url, reset


# ------------------------------------------------------------------- one run

def run_argus(url: str, spec: str, output: Path, seed: int) -> Path:
    """One `argus run`; returns its run directory."""
    runs_dir = output / "runs"
    before = set(runs_dir.iterdir()) if runs_dir.is_dir() else set()
    env = {**os.environ, "ARGUS_SEED": str(seed), "PYTHONHASHSEED": str(seed)}
    subprocess.run([sys.executable, "-m", "argus.cli", "run", "--url", url, "--spec", spec,
                    "--output", str(output)], check=True, env=env, cwd=ROOT)
    created = [p for p in runs_dir.iterdir() if p.is_dir() and p not in before]
    if len(created) != 1:
        raise SystemExit(f"expected one new run under {runs_dir}, found {len(created)}")
    return created[0]


def replay_accepted(run_dir: Path, url: str, n: int, reset: Callable[[], None]) -> dict[str, dict[str, int]]:
    """Replay every reported finding ``n`` times in fresh contexts (the "replay 5x" rule)."""
    from argus.browser.session import BrowserSessionFactory
    from argus.replay.replayer import replay
    from argus_contracts.artifacts import RunArtifactLayout
    from argus_contracts.models import Finding

    state = json.loads((run_dir / "state.json").read_text(encoding="utf-8"))
    reports = json.loads((run_dir / "reports" / "bug_reports.json").read_text(encoding="utf-8"))
    reported = {r["evidence"].get("finding_id") or r["id"].removeprefix("report-") for r in reports}
    findings = [Finding.model_validate(f) for f in state.get("accepted_findings", []) if f["id"] in reported]
    layout = RunArtifactLayout(run_dir.parent, run_dir.name)

    async def scenario() -> dict[str, dict[str, int]]:
        counts: dict[str, dict[str, int]] = {}
        async with BrowserSessionFactory(artifact_dir=layout.artifacts_dir) as factory:
            for finding in findings:
                result = await replay(finding, n, target_url=url, browser_factory=factory, layout=layout,
                                      reset_hook=lambda *_: reset())
                counts[finding.id] = {"attempts": len(result.attempts), "successes": result.successes}
        return counts

    counts = asyncio.run(scenario())
    (run_dir / scoring.REPRODUCTION_FILE).write_text(json.dumps(counts, indent=2) + "\n", encoding="utf-8")
    return counts


# --------------------------------------------------------------------- main

def heldout_flags(manifest_path: Path) -> str:
    """Every held-out bug's flag, read from the private manifest (never from public config)."""
    bugs = json.loads(Path(manifest_path).read_text(encoding="utf-8"))["bugs"]
    return ",".join(bug["flag"].split("=", 1)[-1] for bug in bugs if bug["flag"].startswith("BUGS="))


def benchmark(config: dict[str, Any], *, runs: int, seed: int, clean: bool, heldout: Path | None,
              url: str | None, reset_url: str | None, replays: int, output: Path,
              run_once: Callable[..., Path] = run_argus,
              replay_once: Callable[..., dict] = replay_accepted) -> dict[str, Any]:
    split = "held-out" if heldout else "dev"
    manifest_path = (heldout / "manifest.json") if heldout else BENCH / "manifest.json"
    flags = "" if clean else (heldout_flags(manifest_path) if heldout else config["flags"])
    mode = "clean" if clean else split
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    out_dir = output / f"{config['name']}-{mode}-{stamp}"
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest, classes, overrides = scoring.load_inputs(manifest_path, BENCH / "classes.json",
                                                       BENCH / "overrides.json")
    results = []
    with ExitStack() as stack:
        if heldout:
            stack.enter_context(applied(heldout))  # before the app module is loaded
        target, reset = stack.enter_context(
            external_app(url, reset_url) if url else hosted_app(config["app"], flags, config["path"]))
        for index in range(runs):
            reset()
            started = time.monotonic()
            run_dir = run_once(target, config["spec"], out_dir, seed + index)
            wall = time.monotonic() - started
            if replays:
                replay_once(run_dir, target, replays, reset)
            result = scoring.score_run(run_dir, manifest=manifest, classes=classes, app=config["app"],
                                       split=split, overrides=overrides, clean=clean)
            if result.get("run_seconds") is None:
                result["run_seconds"] = wall
            result["seed"] = seed + index
            scoring.emit_scoreboard(run_dir, result)
            results.append(result)
    summary = scoring.aggregate(results)
    record = {"config": config, "mode": mode, "flags": flags if not heldout else "(private)",
              "seed": seed, "replays": replays, "summary": summary, "runs": results}
    (out_dir / "results.json").write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    table = scoring.markdown_table(summary, title=f"{config['name']} ({mode})")
    (out_dir / "results.md").write_text(table, encoding="utf-8")
    record["out_dir"] = str(out_dir)
    record["table"] = table
    return record


def main() -> None:
    parser = argparse.ArgumentParser(description="Run, replay and score an Argus benchmark configuration")
    parser.add_argument("--config", type=Path, required=True, help="benchmarks/configs/<name>.json")
    parser.add_argument("--runs", type=int, default=None, help="number of runs (default: the config's)")
    parser.add_argument("--seed", type=int, default=1000)
    parser.add_argument("--clean", action="store_true", help="run the clean build; every report is a false positive")
    parser.add_argument("--heldout", type=Path, default=None,
                        help="private argus-heldout directory: apply its patch, run its flags, score its manifest")
    parser.add_argument("--url", default=None, help="target an app you started yourself instead of hosting it")
    parser.add_argument("--reset-url", default=None, help="POST endpoint that resets the external app")
    parser.add_argument("--replays", type=int, default=None, help="replays per finding (default 5; 0 = skip)")
    parser.add_argument("--output", type=Path, default=BENCH / "runs")
    args = parser.parse_args()
    if args.heldout and args.url:
        parser.error("--heldout hosts the patched app itself; drop --url")
    config = load_config(args.config)
    record = benchmark(config, runs=args.runs or config["runs"], seed=args.seed, clean=args.clean,
                       heldout=args.heldout, url=args.url, reset_url=args.reset_url,
                       replays=config["replays"] if args.replays is None else args.replays,
                       output=args.output)
    print(record["table"])
    print(f"Results: {record['out_dir']}")


if __name__ == "__main__":
    main()
