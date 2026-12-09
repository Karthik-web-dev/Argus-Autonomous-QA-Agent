"""Bug-00: the bug-class catalog (benchmarks/classes.json) and its claim report."""

from __future__ import annotations

import copy
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
BENCH = ROOT / "benchmarks"
sys.path.insert(0, str(BENCH / "scripts"))

import classes_report as cr  # noqa: E402

CATALOG = json.loads((BENCH / "classes.json").read_text(encoding="utf-8"))
MANIFEST = json.loads((BENCH / "manifest.json").read_text(encoding="utf-8"))
BY_ID = {entry["id"]: entry for entry in CATALOG["classes"]}

# The bugs proven today (Bug-00 seed list).
PROVEN_SEED = ([f"HD-0{i}" for i in range(1, 9)] + [f"SH-0{i}" for i in range(1, 10)]
               + ["BUG-FN-01", "BUG-NW-03"] + [f"TR-0{i}" for i in range(1, 7)])


# ------------------------------------------------------------------- catalog


def test_checked_in_catalog_keeps_every_claim_rule():
    assert cr.validate(CATALOG, MANIFEST) == []


def test_catalog_is_seeded_with_the_classes_of_the_proven_bugs():
    bug_class = {bug["id"]: bug["class"] for bug in MANIFEST["bugs"]}
    seeded = {bug_class[bug_id] for bug_id in PROVEN_SEED}
    proven = {cid for cid, entry in BY_ID.items() if entry["status"] == "proven"}
    assert proven == seeded
    proven_by = {bug for entry in BY_ID.values() for bug in entry.get("proven_by", [])}
    assert proven_by == set(PROVEN_SEED)


def test_every_family_and_status_is_known_and_used_as_documented():
    assert CATALOG["families"] == ["security", "input-validation", "form-flow", "resilience", "lists",
                                   "data-integrity", "network", "a11y", "temporal", "visual", "performance"]
    assert {entry["family"] for entry in CATALOG["classes"]} == set(CATALOG["families"])
    assert {entry["status"] for entry in CATALOG["classes"]} == set(cr.STATUSES)


def test_number_variants_are_merged_into_one_class():
    signals = set(BY_ID["bad-number-accepted"]["signals"])
    assert {"form-zero-number", "form-negative-number", "form-negative-zero", "form-decimal-integer"} <= signals
    owners = [cid for cid, entry in BY_ID.items() if "form-negative-zero" in entry["signals"]]
    assert owners == ["bad-number-accepted"]


def test_matching_still_reads_the_catalog():
    from matching import class_signals

    assert class_signals(CATALOG["classes"])["reflected-xss"] >= {"security-reflected-xss"}


# ---------------------------------------------------------------- validation


def broken(cid: str, **changes) -> dict:
    catalog = copy.deepcopy(CATALOG)
    entry = next(e for e in catalog["classes"] if e["id"] == cid)
    for key, value in changes.items():
        if value is None and key != "detector":
            entry.pop(key, None)
        else:
            entry[key] = value
    return catalog


@pytest.mark.parametrize("cid, changes, message", [
    ("reflected-xss", {"status": "claimed"}, "status 'claimed'"),
    ("reflected-xss", {"proven_by": None}, "proven needs proven_by"),
    ("reflected-xss", {"proven_by": ["SH-01"]}, "not all planted bugs"),
    ("reflected-xss", {"planted_bugs": []}, "!= manifest"),
    ("reflected-xss", {"detector": "nope"}, "not one of its signals"),
    ("idor", {"detector": None}, "built-unproven needs a detector"),
    ("idor", {"proven_by": ["HD-01"]}, "proven_by is set"),
    ("slow-page-load", {"detector": "x"}, "planned classes have no detector"),
    ("slow-page-load", {"family": "speed"}, "family 'speed'"),
])
def test_validate_reports_each_broken_rule(cid, changes, message):
    problems = cr.validate(broken(cid, **changes), MANIFEST)
    assert any(message in problem for problem in problems), problems


def test_validate_catches_a_manifest_class_missing_from_the_catalog():
    catalog = copy.deepcopy(CATALOG)
    catalog["classes"] = [e for e in catalog["classes"] if e["id"] != "stuck-loader"]
    assert any("stuck-loader" in p for p in cr.validate(catalog, MANIFEST))


# -------------------------------------------------------------------- report


SCORED = {"classes_proven": ["reflected-xss", "hover-only-control"],
          "per_class": {"reflected-xss": {"bugs": 1, "found": 0},
                        "hover-only-control": {"bugs": 1, "found": 1},
                        "double-submit": {"bugs": 2, "found": 1}}}


def test_counts_and_rows_flag_claims_the_latest_run_disagrees_with():
    rows = {row["class"]: row for row in cr.build_rows(CATALOG, cr.merge_scored([SCORED]))}
    assert rows["reflected-xss"]["note"] == "not found in latest run"
    assert rows["hover-only-control"]["note"] == "found in latest run: can be marked proven"
    assert rows["double-submit"]["latest"] == "1/2" and rows["double-submit"]["note"] == ""
    assert rows["idor"]["latest"] == "-"
    total = cr.counts(CATALOG)
    assert sum(total.values()) == len(CATALOG["classes"])
    bug_class = {bug["id"]: bug["class"] for bug in MANIFEST["bugs"]}
    assert total["proven"] == len({bug_class[bug_id] for bug_id in PROVEN_SEED})


def test_scored_runs_for_several_apps_are_summed():
    other = {"classes_proven": [], "per_class": {"double-submit": {"bugs": 1, "found": 0}}}
    assert cr.merge_scored([SCORED, other])["double-submit"] == {"bugs": 3, "found": 1}


def test_rows_are_ordered_by_status_then_family():
    rows = cr.build_rows(CATALOG, None)
    statuses = [row["status"] for row in rows]
    assert statuses == sorted(statuses, key=cr.STATUSES.index)
    assert all(row["note"] == "" for row in rows)


def test_latest_scored_run_is_found_under_runs(tmp_path):
    (tmp_path / "old").mkdir()
    (tmp_path / "old" / "score.json").write_text(json.dumps(SCORED), encoding="utf-8")
    (tmp_path / "notes.json").write_text("{}", encoding="utf-8")
    (tmp_path / "broken.json").write_text("{", encoding="utf-8")
    assert cr.latest_scored_runs(tmp_path) == [tmp_path / "old" / "score.json"]
    assert cr.latest_scored_runs(tmp_path / "missing") == []


def test_cli_prints_the_three_counts(tmp_path, capsys):
    assert cr.main(["--runs", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    c = cr.counts(CATALOG)
    assert (f"proven {c['proven']}, built-unproven {c['built-unproven']}, planned {c['planned']}") in out
    assert "none (pass --scored)" in out


def test_cli_markdown_and_json_with_a_scored_run(tmp_path, capsys):
    scored = tmp_path / "score.json"
    scored.write_text(json.dumps(SCORED), encoding="utf-8")
    assert cr.main(["--scored", str(scored), "--format", "markdown"]) == 0
    assert "| reflected-xss | security | proven |" in capsys.readouterr().out
    assert cr.main(["--scored", str(scored), "--format", "json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["counts"] == cr.counts(CATALOG) and data["problems"] == []


def test_cli_check_fails_on_a_broken_catalog_and_rejects_non_scored_input(tmp_path, capsys):
    bad = tmp_path / "classes.json"
    bad.write_text(json.dumps(broken("idor", detector=None)), encoding="utf-8")
    assert cr.main(["--classes", str(bad), "--runs", str(tmp_path / "none"), "--check"]) == 1
    assert "idor" in capsys.readouterr().err
    notes = tmp_path / "notes.json"
    notes.write_text("{}", encoding="utf-8")
    assert cr.main(["--scored", str(notes)]) == 2
