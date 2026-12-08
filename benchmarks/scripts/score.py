"""Score an Argus run against the benchmark manifest (rules in docs/benchmark.md).

    python benchmarks/scripts/score.py --app demo-shop --reports runs/<id>/reports/bug_reports.json
    python benchmarks/scripts/score.py --app demo-shop --clean --reports <clean-build run>/bug_reports.json
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from matching import assign, candidate_from_report, metrics  # noqa: E402

BENCH = Path(__file__).resolve().parents[1]


def _load(path: Path) -> dict | list:
    return json.loads(path.read_text(encoding="utf-8"))


def score(*, manifest: dict, classes: dict, reports: list[dict], app: str, split: str = "dev",
          overrides: list[dict] = (), clean: bool = False) -> dict:
    bugs = [bug for bug in manifest["bugs"] if bug["app"] == app and bug["split"] == split]
    candidates = [candidate_from_report(report, app) for report in reports]
    # On a clean build no planted bug is switched on, so nothing can match one.
    assignment = assign([] if clean else bugs, candidates, classes["classes"], overrides=overrides)
    result = metrics([] if clean else bugs, assignment, classes["classes"])
    result.update(app=app, split=split, clean_build=clean)
    result["outcomes"] = [outcome.__dict__ for outcome in assignment.outcomes]
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description="Score an Argus run against the benchmark manifest")
    parser.add_argument("--reports", type=Path, required=True, help="bug_reports.json from the run")
    parser.add_argument("--app", required=True, help="app name as used in the manifest")
    parser.add_argument("--split", choices=("dev", "held-out"), default="dev")
    parser.add_argument("--manifest", type=Path, default=BENCH / "manifest.json")
    parser.add_argument("--classes", type=Path, default=BENCH / "classes.json")
    parser.add_argument("--overrides", type=Path, default=BENCH / "overrides.json")
    parser.add_argument("--clean", action="store_true", help="the run was on the clean build")
    args = parser.parse_args()
    overrides = _load(args.overrides)["overrides"] if args.overrides.exists() else []
    result = score(manifest=_load(args.manifest), classes=_load(args.classes),
                   reports=_load(args.reports), app=args.app, split=args.split,
                   overrides=overrides, clean=args.clean)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
