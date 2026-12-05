"""D-06 benchmark: test-phase speedup and finding parity, sequential vs parallel.

Runs the real graph (crawler, playbook, tester, oracles; no model calls) against one of
the local apps, ``--rounds`` times with 1 worker and with ``--workers`` workers, on the
same server with its state reset before every run. Writes the measurements to
``benchmarks/runs/d06-<app>-<timestamp>.json``.

    python benchmarks/scripts/parallel_speedup.py --app sample-realworld --flags BUG-FN-01,BUG-NW-03

Exit code 0 when every run found the same symptom signatures and the median speedup
reached ``--target``; 1 otherwise.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import statistics
import sys
import tempfile
import threading
import time
from datetime import UTC, datetime
from http.server import ThreadingHTTPServer
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


class _Server(ThreadingHTTPServer):
    request_queue_size = 128  # several workers' browsers connect at once


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--app", default="sample-realworld", help="Folder under apps/ (Conduit = sample-realworld)")
    parser.add_argument("--flags", default="BUG-FN-01,BUG-NW-03", help="The app's BUGS flags")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument("--target", type=float, default=2.5, help="Required median test-phase speedup")
    args = parser.parse_args()

    from argus.graph.parity import run_pipeline

    loader = importlib.util.spec_from_file_location("bench_app", REPO_ROOT / "apps" / args.app / "app.py")
    if loader is None or loader.loader is None:
        raise SystemExit(f"No app at apps/{args.app}/app.py")
    app = importlib.util.module_from_spec(loader)
    loader.loader.exec_module(app)
    app.BUGS = app.BugRegistry(args.flags)
    app.Handler.log_message = lambda *a, **k: None
    server = _Server(("127.0.0.1", 0), app.Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_port}/"

    runs = []
    baseline = None
    with tempfile.TemporaryDirectory() as scratch:
        for round_index in range(args.rounds):
            for workers in (1, args.workers):
                app.reset_state()
                started = time.time()
                run = run_pipeline(url, Path(scratch), f"bench-{round_index}-{workers}", workers=workers)
                baseline = baseline or run
                missing = sorted(baseline.described[s] for s in baseline.signatures - run.signatures)
                extra = sorted(run.described[s] for s in run.signatures - baseline.signatures)
                runs.append({
                    "round": round_index, "workers": workers, "cases": run.test_results,
                    "findings": len(run.signatures), "test_phase_seconds": run.test_phase_seconds,
                    "worker_seconds": run.worker_seconds, "total_seconds": round(time.time() - started, 3),
                    "parity_missing": missing, "parity_extra": extra,
                })
                print(f"round {round_index} workers {workers}: {run.test_results} cases, "
                      f"{len(run.signatures)} findings, test phase {run.test_phase_seconds:.1f}s"
                      + ("" if not (missing or extra) else f"  PARITY DIFF -{len(missing)} +{len(extra)}"),
                      flush=True)
    server.shutdown()

    sequential = [run["test_phase_seconds"] for run in runs if run["workers"] == 1]
    parallel = [run["test_phase_seconds"] for run in runs if run["workers"] == args.workers]
    speedup = statistics.median(sequential) / statistics.median(parallel)
    parity = all(not run["parity_missing"] and not run["parity_extra"] for run in runs)
    report = {
        "benchmark": "d06-parallel-test-phase",
        "app": args.app, "flags": args.flags, "workers": args.workers, "rounds": args.rounds,
        "measured_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "median_sequential_seconds": round(statistics.median(sequential), 3),
        "median_parallel_seconds": round(statistics.median(parallel), 3),
        "speedup": round(speedup, 2), "target_speedup": args.target,
        "parity_identical": parity,
        "runs": runs,
    }
    out_dir = REPO_ROOT / "benchmarks" / "runs"
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / f"d06-{args.app}-{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}.json"
    out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(f"\nspeedup {speedup:.2f}x (target {args.target}x), parity {'identical' if parity else 'DIFFERENT'}")
    print(f"wrote {out.relative_to(REPO_ROOT)}")
    return 0 if parity and speedup >= args.target else 1


if __name__ == "__main__":
    sys.exit(main())
