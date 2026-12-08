"""Score Argus runs against the benchmark manifest (rules and formulas in docs/benchmark.md).

One run directory:
    python benchmarks/scripts/score.py --app demo-shop --run artifacts/runs/<id>
Several runs of the same configuration (mean and range):
    python benchmarks/scripts/score.py --app demo-shop --run <dir1> --run <dir2> --markdown
A bare bug_reports.json still works:
    python benchmarks/scripts/score.py --app demo-shop --reports <run>/reports/bug_reports.json
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import uuid
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from matching import Candidate, assign, candidate_from_report, metrics  # noqa: E402

BENCH = Path(__file__).resolve().parents[1]
REPRODUCTION_FILE = "reproduction.json"  # written by run_benchmark.py's 5x replay


def _load(path: Path) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _load_optional(path: Path) -> Any:
    return _load(path) if Path(path).is_file() else None


# --------------------------------------------------------------------- one run

def score(*, manifest: dict, classes: dict, reports: list[dict], app: str, split: str = "dev",
          overrides: Sequence[Mapping[str, Any]] = (), clean: bool = False,
          reproduction: Mapping[str, Mapping[str, int]] | None = None) -> dict:
    """Match reports to bugs and compute the detection metrics.

    ``reproduction`` maps a report or finding id to ``{attempts, successes}`` from a
    dedicated 5x replay; it replaces the gate's own counts for "found".
    On a clean build no planted bug is on, so every report is a false positive
    unless a human marked it a bonus.
    """
    bugs = [bug for bug in manifest["bugs"] if bug["app"] == app and bug["split"] == split]
    candidates = [_with_reproduction(candidate_from_report(report, app), report, reproduction)
                  for report in reports]
    scored_bugs = [] if clean else bugs
    assignment = assign(scored_bugs, candidates, classes["classes"], overrides=overrides)
    result = metrics(scored_bugs, assignment, classes["classes"])
    attempts = sum(c.replay_attempts for c in candidates)
    successes = sum(c.replay_successes for c in candidates)
    result.update(
        app=app, split=split, clean_build=clean,
        replay_attempts=attempts, replay_successes=successes,
        reproduction_rate=successes / attempts if attempts else None,
        per_bug={bug["id"]: bug["id"] not in result["missed"] for bug in scored_bugs},
        outcomes=[outcome.__dict__ for outcome in assignment.outcomes],
    )
    return result


def _with_reproduction(candidate: Candidate, report: Mapping[str, Any],
                       reproduction: Mapping[str, Mapping[str, int]] | None) -> Candidate:
    if not reproduction:
        return candidate
    finding_id = (report.get("evidence") or {}).get("finding_id")
    counts = reproduction.get(candidate.id) or (reproduction.get(finding_id) if finding_id else None)
    if not counts:
        return candidate
    return Candidate(candidate.id, candidate.app, candidate.routes, candidate.signals, candidate.journey,
                     int(counts.get("attempts", 0)), int(counts.get("successes", 0)))


def run_stats(run_dir: Path) -> dict[str, Any]:
    """Coverage, time, cost and flake rate a finished run recorded about itself."""
    run_dir = Path(run_dir)
    state = _load_optional(run_dir / "state.json") or {}
    run_metrics = state.get("metrics") or {}
    coverage = state.get("coverage") or {}
    duration = run_metrics.get("run_seconds")
    cost = run_metrics.get("estimated_cost_usd")
    tokens = run_metrics.get("tokens_used")
    events_path = run_dir / "events.ndjson"
    if events_path.is_file() and (duration is None or cost is None):
        llm_cost = 0.0
        llm_tokens = 0
        for line in events_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            event = json.loads(line)
            payload = event.get("payload") or {}
            if event.get("type") == "run_completed" and duration is None:
                duration = payload.get("duration_seconds")
            elif event.get("type") == "llm_call":
                llm_cost += float(payload.get("estimated_cost_usd") or 0.0)
                llm_tokens += int(payload.get("tokens_used") or 0)
        if cost is None:
            cost, tokens = llm_cost, tokens if tokens is not None else llm_tokens
    flake = _load_optional(run_dir / "metrics.json") or {}
    return {
        "route_coverage": coverage.get("route"),
        "journey_coverage": coverage.get("spec_journey"),
        "form_coverage": coverage.get("form"),
        "element_coverage": coverage.get("element_interaction"),
        "run_seconds": duration,
        "cost_usd": cost,
        "tokens": tokens,
        "flake_rate": flake.get("flake_rate"),
    }


def score_run(run_dir: Path, *, manifest: dict, classes: dict, app: str, split: str = "dev",
              overrides: Sequence[Mapping[str, Any]] = (), clean: bool = False) -> dict:
    run_dir = Path(run_dir)
    reports = _load_optional(run_dir / "reports" / "bug_reports.json") or []
    reproduction = _load_optional(run_dir / REPRODUCTION_FILE)
    result = score(manifest=manifest, classes=classes, reports=reports, app=app, split=split,
                   overrides=overrides, clean=clean, reproduction=reproduction)
    result.update(run_stats(run_dir))
    result["run_dir"] = str(run_dir)
    result["run_id"] = run_dir.name
    return result


# ----------------------------------------------------------------- many runs

SUMMARY_METRICS = (
    "recall", "detection_rate", "precision", "f1", "found", "bonus", "false_positives",
    "false_positive_rate", "duplicate_rate", "reproduction_rate", "route_coverage",
    "journey_coverage", "flake_rate", "run_seconds", "cost_usd",
)


def aggregate(results: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Mean, min and max of every summary metric across repeated runs (missing values skipped)."""
    summary: dict[str, Any] = {"runs": len(results)}
    for key in SUMMARY_METRICS:
        values = [float(r[key]) for r in results if r.get(key) is not None]
        summary[key] = ({"mean": statistics.fmean(values), "min": min(values), "max": max(values), "n": len(values)}
                        if values else None)
    families: dict[str, list[float]] = {}
    for result in results:
        for family, row in (result.get("per_family") or {}).items():
            families.setdefault(family, []).append(row["found"] / row["bugs"] if row["bugs"] else 0.0)
    summary["per_family_recall"] = {family: {"mean": statistics.fmean(v), "min": min(v), "max": max(v)}
                                    for family, v in sorted(families.items())}
    if results:
        summary["bugs"] = results[0].get("bugs")
        found_counts: dict[str, int] = {}
        for result in results:
            missed = set(result.get("missed") or [])
            for bug_id in (result.get("per_bug") or {}):
                found_counts[bug_id] = found_counts.get(bug_id, 0) + (bug_id not in missed)
        summary["found_in_runs"] = found_counts
    return summary


# ------------------------------------------------------------------- output

_PERCENT = {"recall", "detection_rate", "precision", "f1", "false_positive_rate", "duplicate_rate",
            "reproduction_rate", "route_coverage", "journey_coverage", "flake_rate"}
_LABELS = {
    "recall": "Recall (found)", "detection_rate": "Detection rate (matched)", "precision": "Precision",
    "f1": "F1", "found": "Bugs found", "bonus": "Bonus findings", "false_positives": "False positives",
    "false_positive_rate": "False-positive rate", "duplicate_rate": "Duplicate rate",
    "reproduction_rate": "Reproduction rate (replays)", "route_coverage": "Route coverage",
    "journey_coverage": "Journey coverage", "flake_rate": "Flake rate", "run_seconds": "Time per run",
    "cost_usd": "Cost per run",
}


def _fmt(key: str, value: float) -> str:
    if key in _PERCENT:
        return f"{value * 100:.0f}%"
    if key == "run_seconds":
        return f"{value:.0f} s"
    if key == "cost_usd":
        return f"${value:.3f}"
    return f"{value:.1f}" if value != int(value) else str(int(value))


def markdown_table(summary: Mapping[str, Any], *, title: str) -> str:
    """Slide-ready table: mean and range per metric, then recall per family."""
    lines = [f"### {title}", "", f"{summary['runs']} run(s)"
             + (f", {summary['bugs']} planted bugs" if summary.get("bugs") is not None else ""), "",
             "| Metric | Mean | Range |", "|---|---|---|"]
    for key in SUMMARY_METRICS:
        stats = summary.get(key)
        if not stats:
            lines.append(f"| {_LABELS[key]} | — | — |")
            continue
        spread = ("—" if stats["min"] == stats["max"]
                  else f"{_fmt(key, stats['min'])} – {_fmt(key, stats['max'])}")
        lines.append(f"| {_LABELS[key]} | {_fmt(key, stats['mean'])} | {spread} |")
    if summary.get("per_family_recall"):
        lines += ["", "| Family | Recall (mean) | Range |", "|---|---|---|"]
        for family, stats in summary["per_family_recall"].items():
            spread = "—" if stats["min"] == stats["max"] else f"{stats['min'] * 100:.0f}% – {stats['max'] * 100:.0f}%"
            lines.append(f"| {family} | {stats['mean'] * 100:.0f}% | {spread} |")
    return "\n".join(lines) + "\n"


def scoreboard_event(result: Mapping[str, Any]) -> dict[str, Any]:
    """A scoreboard_update RunEvent for the dashboard (keys read by run-event-summary.ts)."""
    return {
        "id": uuid.uuid4().hex,
        "run_id": result["run_id"],
        "ts": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "agent": "scorer",
        "correlation_id": result["run_id"],
        "type": "scoreboard_update",
        "payload": {
            "true_positive": result["found"],
            "false_positive": result["false_positives"],
            "bonus": result["bonus"],
            "recall": result["recall"],
            "precision": result["precision"],
            "split": result["split"],
            "clean_build": result["clean_build"],
        },
    }


def emit_scoreboard(run_dir: Path, result: Mapping[str, Any]) -> None:
    with (Path(run_dir) / "events.ndjson").open("a", encoding="utf-8", newline="\n") as stream:
        stream.write(json.dumps(scoreboard_event(result)) + "\n")


# ---------------------------------------------------------------------- CLI

def load_inputs(manifest: Path, classes: Path, overrides: Path) -> tuple[dict, dict, list]:
    return (_load(manifest), _load(classes),
            _load(overrides)["overrides"] if Path(overrides).is_file() else [])


def main(argv: Iterable[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Score Argus runs against the benchmark manifest")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--run", type=Path, action="append", help="run directory (repeat for several runs)")
    source.add_argument("--reports", type=Path, help="a bug_reports.json on its own")
    parser.add_argument("--app", required=True, help="app name as used in the manifest")
    parser.add_argument("--split", choices=("dev", "held-out"), default="dev")
    parser.add_argument("--manifest", type=Path, default=BENCH / "manifest.json")
    parser.add_argument("--classes", type=Path, default=BENCH / "classes.json")
    parser.add_argument("--overrides", type=Path, default=BENCH / "overrides.json")
    parser.add_argument("--clean", action="store_true", help="the runs were on the clean build")
    parser.add_argument("--markdown", action="store_true", help="print the results table instead of JSON")
    parser.add_argument("--emit", action="store_true", help="append a scoreboard_update event to each run")
    args = parser.parse_args(list(argv) if argv is not None else None)
    manifest, classes, overrides = load_inputs(args.manifest, args.classes, args.overrides)
    common = dict(manifest=manifest, classes=classes, app=args.app, split=args.split,
                  overrides=overrides, clean=args.clean)
    if args.reports:
        print(json.dumps(score(reports=_load(args.reports), **common), indent=2))
        return
    results = [score_run(run_dir, **common) for run_dir in args.run]
    if args.emit:
        for result in results:
            emit_scoreboard(Path(result["run_dir"]), result)
    summary = aggregate(results)
    if args.markdown:
        mode = "clean build" if args.clean else args.split
        print(markdown_table(summary, title=f"{args.app} ({mode})"))
    else:
        print(json.dumps({"summary": summary, "runs": results}, indent=2))


if __name__ == "__main__":
    main()
