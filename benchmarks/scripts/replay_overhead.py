"""C-08 benchmark: DOM replay recorder overhead and contamination check.

Runs the real graph (crawler, playbook, tester, oracles; no model calls) against a local
app ``--rounds`` times with the rrweb recorder off and on, alternating, on the same server
with its state reset before every run. Records the test-phase time of each run and whether
the findings (by symptom signature) are identical, to
``benchmarks/runs/c08-<app>-<timestamp>.json``.

    python benchmarks/scripts/replay_overhead.py --app demo-shop --flags DEMO

Exit code 0 when every run found the same signatures and the median overhead is within
``--max-overhead`` percent; 1 otherwise.
"""

from __future__ import annotations

import argparse
import gzip
import importlib.util
import json
import statistics
import sys
import tempfile
import threading
from datetime import UTC, datetime
from http.server import ThreadingHTTPServer
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


class _Server(ThreadingHTTPServer):
    request_queue_size = 128


def _replay_stats(run_dir: Path) -> dict:
    files = sorted((run_dir / "replays").glob("*.json.gz")) if (run_dir / "replays").exists() else []
    sizes = [path.stat().st_size for path in files]
    truncated = fallback = 0
    for path in files:
        document = json.loads(gzip.decompress(path.read_bytes()))
        truncated += bool(document["truncated"])
        fallback += bool(document["fallback"])
    return {"files": len(files), "max_kb": round(max(sizes, default=0) / 1024, 1),
            "total_kb": round(sum(sizes) / 1024, 1), "truncated": truncated, "fallback": fallback}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--app", default="demo-shop")
    parser.add_argument("--flags", default="DEMO", help="The app's BUGS flags")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument("--max-overhead", type=float, default=10.0, help="Allowed median overhead, percent")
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
            for replay in (False, True):
                app.reset_state()
                run_id = f"c08-{round_index}-{'on' if replay else 'off'}"
                run = run_pipeline(url, Path(scratch), run_id, workers=args.workers, replay=replay)
                baseline = baseline or run
                missing = sorted(baseline.described[s] for s in baseline.signatures - run.signatures)
                extra = sorted(run.described[s] for s in run.signatures - baseline.signatures)
                stats = _replay_stats(Path(scratch) / "runs" / run_id)
                runs.append({"round": round_index, "replay": replay, "findings": len(run.signatures),
                             "test_phase_seconds": run.test_phase_seconds, "replays": stats,
                             "parity_missing": missing, "parity_extra": extra})
                print(f"round {round_index} replay {'on ' if replay else 'off'}: {len(run.signatures)} findings, "
                      f"test phase {run.test_phase_seconds:.1f}s, replays {stats}"
                      + ("" if not (missing or extra) else f"  DIFF -{len(missing)} +{len(extra)}"), flush=True)
    server.shutdown()

    off = statistics.median(run["test_phase_seconds"] for run in runs if not run["replay"])
    on = statistics.median(run["test_phase_seconds"] for run in runs if run["replay"])
    overhead = (on - off) / off * 100
    identical = all(not run["parity_missing"] and not run["parity_extra"] for run in runs)
    report = {
        "benchmark": "c08-replay-overhead", "app": args.app, "flags": args.flags,
        "workers": args.workers, "rounds": args.rounds,
        "measured_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "median_off_seconds": round(off, 3), "median_on_seconds": round(on, 3),
        "overhead_percent": round(overhead, 1), "max_overhead_percent": args.max_overhead,
        "findings_identical": identical, "runs": runs,
    }
    out_dir = REPO_ROOT / "benchmarks" / "runs"
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / f"c08-{args.app}-{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}.json"
    out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(f"\noverhead {overhead:+.1f}% (limit {args.max_overhead}%), findings {'identical' if identical else 'DIFFERENT'}")
    print(f"wrote {out.relative_to(REPO_ROOT)}")
    return 0 if identical and overhead <= args.max_overhead else 1


if __name__ == "__main__":
    sys.exit(main())
