"""Print the bug-class claim table (Bug-00) from benchmarks/classes.json and the latest scored run.

    python benchmarks/scripts/classes_report.py
    python benchmarks/scripts/classes_report.py --scored score-demo-shop.json --scored score-helpdesk.json
    python benchmarks/scripts/classes_report.py --format markdown
    python benchmarks/scripts/classes_report.py --check        # exit 1 if the catalog is inconsistent

A scored run is the JSON that score.py prints (save it with `> file.json`). Without
--scored, the newest such file under benchmarks/runs/ is used, if there is one. The
catalog's `status` is the claim; the scored run is shown next to it so a class whose
claim and latest evidence disagree stands out.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Iterable, Sequence
from pathlib import Path

BENCH = Path(__file__).resolve().parents[1]
STATUSES = ("proven", "built-unproven", "planned")


def _load(path: Path) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


# ------------------------------------------------------------------ validate


def validate(catalog: dict, manifest: dict) -> list[str]:
    """Every rule the catalog must keep. Returns problems; empty means consistent."""
    problems: list[str] = []
    families = set(catalog.get("families", []))
    planted: dict[str, list[str]] = {}
    for bug in manifest.get("bugs", []):
        planted.setdefault(bug["class"], []).append(bug["id"])
    seen: set[str] = set()
    for entry in catalog["classes"]:
        cid = entry.get("id", "?")
        if cid in seen:
            problems.append(f"{cid}: duplicate class id")
        seen.add(cid)
        for key in ("family", "title", "description", "status", "signals", "planted_bugs"):
            if key not in entry:
                problems.append(f"{cid}: missing {key}")
        status = entry.get("status")
        if status not in STATUSES:
            problems.append(f"{cid}: status {status!r} is not one of {', '.join(STATUSES)}")
        if families and entry.get("family") not in families:
            problems.append(f"{cid}: family {entry.get('family')!r} is not in families")
        detector = entry.get("detector")
        if status == "planned":
            if detector:
                problems.append(f"{cid}: planned classes have no detector yet, but detector is {detector!r}")
        elif not detector:
            problems.append(f"{cid}: {status} needs a detector")
        elif detector not in entry.get("signals", []):
            problems.append(f"{cid}: detector {detector!r} is not one of its signals")
        if sorted(entry.get("planted_bugs", [])) != sorted(planted.get(cid, [])):
            problems.append(f"{cid}: planted_bugs {entry.get('planted_bugs')} != manifest {planted.get(cid, [])}")
        proven_by = entry.get("proven_by", [])
        if status == "proven":
            if not proven_by:
                problems.append(f"{cid}: proven needs proven_by (the planted bug(s) found at 4/5 replays)")
            elif not set(proven_by) <= set(entry.get("planted_bugs", [])):
                problems.append(f"{cid}: proven_by {proven_by} are not all planted bugs of this class")
        elif proven_by:
            problems.append(f"{cid}: proven_by is set but status is {status}")
    unknown = sorted(set(planted) - seen)
    if unknown:
        problems.append(f"manifest classes missing from the catalog: {', '.join(unknown)}")
    return problems


# --------------------------------------------------------------- scored runs


def is_scored_run(data: object) -> bool:
    return isinstance(data, dict) and "per_class" in data and "classes_proven" in data


def latest_scored_runs(root: Path) -> list[Path]:
    """The newest score.py output under ``root`` (one file), or nothing."""
    if not root.is_dir():
        return []
    candidates = []
    for path in root.rglob("*.json"):
        try:
            if is_scored_run(_load(path)):
                candidates.append(path)
        except (OSError, ValueError):
            continue
    return [max(candidates, key=lambda p: p.stat().st_mtime)] if candidates else []


def merge_scored(runs: Iterable[dict]) -> dict[str, dict[str, int]]:
    """Per-class ``{"bugs", "found"}`` summed over the given scored runs (one per app, say)."""
    merged: dict[str, dict[str, int]] = {}
    for run in runs:
        for cid, row in run.get("per_class", {}).items():
            agg = merged.setdefault(cid, {"bugs": 0, "found": 0})
            agg["bugs"] += int(row.get("bugs", 0))
            agg["found"] += int(row.get("found", 0))
    return merged


# -------------------------------------------------------------------- report


def build_rows(catalog: dict, scored: dict[str, dict[str, int]] | None) -> list[dict]:
    rows = []
    for entry in catalog["classes"]:
        evidence = (scored or {}).get(entry["id"])
        note = ""
        if scored is not None:
            if entry["status"] == "proven" and evidence is not None and not evidence["found"]:
                note = "not found in latest run"
            elif entry["status"] != "proven" and evidence and evidence["found"]:
                note = "found in latest run: can be marked proven"
        rows.append({
            "class": entry["id"],
            "family": entry["family"],
            "status": entry["status"],
            "detector": entry.get("detector") or "-",
            "planted": ", ".join(entry.get("planted_bugs", [])) or "-",
            "proven_by": ", ".join(entry.get("proven_by", [])) or "-",
            "latest": f"{evidence['found']}/{evidence['bugs']}" if evidence else "-",
            "note": note,
        })
    order = {status: i for i, status in enumerate(STATUSES)}
    families = {name: i for i, name in enumerate(catalog.get("families", []))}
    rows.sort(key=lambda r: (order.get(r["status"], 99), families.get(r["family"], 99), r["class"]))
    return rows


def counts(catalog: dict) -> dict[str, int]:
    return {status: sum(entry["status"] == status for entry in catalog["classes"]) for status in STATUSES}


def family_counts(catalog: dict) -> dict[str, dict[str, int]]:
    out: dict[str, dict[str, int]] = {}
    for name in catalog.get("families", []):
        out[name] = {status: 0 for status in STATUSES}
    for entry in catalog["classes"]:
        out.setdefault(entry["family"], {status: 0 for status in STATUSES})[entry["status"]] += 1
    return out


COLUMNS = (("class", "Class"), ("family", "Family"), ("status", "Status"), ("detector", "Detector"),
           ("planted", "Planted bugs"), ("proven_by", "Proven by"), ("latest", "Latest run"), ("note", "Note"))


def render_text(catalog: dict, rows: Sequence[dict], sources: Sequence[str]) -> str:
    c = counts(catalog)
    lines = [(f"Bug classes: {len(catalog['classes'])} - proven {c['proven']}, "
              f"built-unproven {c['built-unproven']}, planned {c['planned']}"),
             "Latest scored run: " + (", ".join(sources) if sources else "none (pass --scored)"), ""]
    widths = {key: max(len(title), *(len(r[key]) for r in rows)) if rows else len(title)
              for key, title in COLUMNS}
    lines.append("  ".join(title.ljust(widths[key]) for key, title in COLUMNS).rstrip())
    lines.append("  ".join("-" * widths[key] for key, _ in COLUMNS))
    lines += ["  ".join(r[key].ljust(widths[key]) for key, _ in COLUMNS).rstrip() for r in rows]
    lines += ["", "By family (proven / built-unproven / planned):"]
    for name, row in family_counts(catalog).items():
        lines.append(f"  {name:18} {row['proven']:>3} {row['built-unproven']:>3} {row['planned']:>3}")
    return "\n".join(lines) + "\n"


def render_markdown(catalog: dict, rows: Sequence[dict], sources: Sequence[str]) -> str:
    c = counts(catalog)
    lines = ["# Bug-class claims", "",
             (f"**{c['proven']} proven**, {c['built-unproven']} built-unproven, {c['planned']} planned "
              f"({len(catalog['classes'])} classes)."), "",
             "Latest scored run: " + (", ".join(f"`{s}`" for s in sources) if sources else "none"), "",
             "| " + " | ".join(title for _, title in COLUMNS) + " |",
             "|" + "---|" * len(COLUMNS)]
    lines += ["| " + " | ".join(r[key] for key, _ in COLUMNS) + " |" for r in rows]
    return "\n".join(lines) + "\n"


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Print the bug-class claim table")
    parser.add_argument("--classes", type=Path, default=BENCH / "classes.json")
    parser.add_argument("--manifest", type=Path, default=BENCH / "manifest.json")
    parser.add_argument("--scored", type=Path, action="append", default=[],
                        help="score.py output JSON; repeat for several apps. Default: newest under --runs")
    parser.add_argument("--runs", type=Path, default=BENCH / "runs", help="where to look for scored runs")
    parser.add_argument("--format", choices=("text", "markdown", "json"), default="text")
    parser.add_argument("--check", action="store_true", help="exit 1 if the catalog breaks a claim rule")
    args = parser.parse_args(list(argv) if argv is not None else None)

    catalog = _load(args.classes)
    problems = validate(catalog, _load(args.manifest))
    paths = args.scored or latest_scored_runs(args.runs)
    runs = []
    for path in paths:
        data = _load(path)
        if not is_scored_run(data):
            print(f"ERROR: {path} is not score.py output (no per_class)", file=sys.stderr)
            return 2
        runs.append(data)
    scored = merge_scored(runs) if runs else None
    rows = build_rows(catalog, scored)
    sources = [str(path) for path in paths]

    if args.format == "json":
        print(json.dumps({"counts": counts(catalog), "families": family_counts(catalog),
                          "scored_runs": sources, "classes": rows, "problems": problems}, indent=2))
    elif args.format == "markdown":
        print(render_markdown(catalog, rows, sources), end="")
    else:
        print(render_text(catalog, rows, sources), end="")
    if problems:
        print("\nCatalog problems:\n" + "\n".join(f"  - {p}" for p in problems), file=sys.stderr)
        if args.check:
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
