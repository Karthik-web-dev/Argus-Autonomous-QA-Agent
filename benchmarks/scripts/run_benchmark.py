from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from heldout import applied  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description="Run Argus against the configured benchmark target")
    parser.add_argument("--url", default=os.getenv("ARGUS_BENCHMARK_URL"), required=os.getenv("ARGUS_BENCHMARK_URL") is None)
    parser.add_argument("--spec", default="Exercise the sample application's documented main journeys.")
    parser.add_argument("--output", type=Path, default=Path("benchmarks/runs/latest"))
    parser.add_argument("--heldout", type=Path, default=None,
                        help="private argus-heldout directory: apply its patch for this run, then revert it. "
                             "The app under test must be (re)started after the patch is applied; see docs/benchmark.md.")
    args = parser.parse_args()
    command = [sys.executable, "-m", "argus.cli", "run", "--url", args.url,
               "--spec", args.spec, "--output", str(args.output)]
    if args.heldout is None:
        subprocess.run(command, check=True)
    else:
        with applied(args.heldout):
            input("Held-out patch applied. Restart the app under test with its held-out flags, then press Enter... ")
            subprocess.run(command, check=True)
    print(json.dumps({"output": str(args.output), "runs": str(args.output / "runs")}, indent=2))


if __name__ == "__main__":
    main()
