"""PR-08 mutation check (benchmarks/scripts/mutation_check.py).

Scoring and report parsing are pure and tested with fake runs; the app launcher is
tested against the real sample app. Nothing here needs Node.js or a browser.
"""

from __future__ import annotations

import json
import sys
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "benchmarks" / "scripts"))

import mutation_check as mc  # noqa: E402

MANIFEST = mc.load_manifest()

GEN_FAV = "generated/favorite.spec.ts :: favorite adds one [chromium]"
GEN_EDIT = "generated/edit.spec.ts :: edit keeps topics [chromium]"
REPRO_PAGE = "repro/BUG-FN-05.spec.ts :: page 2 has no repeats [chromium]"
RED_ON_CLEAN = "generated/flaky.spec.ts :: always red [chromium]"


def bug(bug_id: str) -> dict:
    return next(item for item in MANIFEST["bugs"] if item["id"] == bug_id)


# ------------------------------------------------------------------ manifest


def test_default_selection_is_the_nine_pr02_functional_bugs():
    chosen = mc.select_bugs(MANIFEST, app="sample-realworld")
    assert [item["id"] for item in chosen] == [f"BUG-FN-0{n}" for n in range(1, 10)]


def test_all_and_explicit_selection():
    everything = mc.select_bugs(MANIFEST, app="sample-realworld", bugs="all")
    assert len(everything) == sum(1 for b in MANIFEST["bugs"] if b["app"] == "sample-realworld")
    assert [b["id"] for b in mc.select_bugs(MANIFEST, app="sample-realworld", bugs="BUG-FN-04, BUG-NW-01")] \
        == ["BUG-FN-04", "BUG-NW-01"]
    with pytest.raises(mc.MutationCheckError, match="SH-01"):
        mc.select_bugs(MANIFEST, app="sample-realworld", bugs="SH-01")


def test_other_apps_fall_back_to_their_whole_dev_set():
    assert len(mc.select_bugs(MANIFEST, app="demo-shop")) == 26


def test_bug_flags_come_from_the_manifest():
    assert mc.bug_flags(bug("BUG-FN-01")) == "BUG-FN-01"
    with pytest.raises(mc.MutationCheckError):
        mc.bug_flags({"id": "X", "flag": "toggle in settings"})


# ------------------------------------------------------------ report parsing

REPORT = {
    "suites": [
        {"title": "generated/favorite.spec.ts", "file": "generated/favorite.spec.ts", "specs": [
            {"title": "favorite adds one", "file": "generated/favorite.spec.ts", "ok": True,
             "tests": [{"projectName": "chromium", "status": "expected", "results": [{"status": "passed"}]}]},
        ]},
        {"title": "repro/BUG-FN-05.spec.ts", "file": "repro/BUG-FN-05.spec.ts", "specs": [], "suites": [
            {"title": "feed", "file": "repro/BUG-FN-05.spec.ts", "specs": [
                {"title": "page 2 has no repeats", "file": "repro/BUG-FN-05.spec.ts", "ok": False,
                 "tests": [{"projectName": "chromium", "status": "unexpected",
                            "results": [{"status": "failed"}]}]},
                {"title": "later", "file": "repro/BUG-FN-05.spec.ts", "ok": True,
                 "tests": [{"projectName": "chromium", "status": "skipped", "results": []}]},
            ]},
        ]},
    ],
}


def test_parse_playwright_json_report():
    assert mc.parse_playwright_report(REPORT) == {
        GEN_FAV: mc.PASSED,
        "repro/BUG-FN-05.spec.ts :: feed > page 2 has no repeats [chromium]": mc.FAILED,
        "repro/BUG-FN-05.spec.ts :: feed > later [chromium]": mc.SKIPPED,
    }


def test_windows_file_suite_titles_stay_out_of_the_test_name():
    report = {"suites": [{"title": "generated\\fav.spec.ts", "file": "generated/fav.spec.ts", "specs": [
        {"title": "adds one", "file": "generated/fav.spec.ts",
         "tests": [{"projectName": "chromium", "status": "expected"}]}]}]}
    assert mc.parse_playwright_report(report) == {"generated/fav.spec.ts :: adds one [chromium]": mc.PASSED}


def test_flaky_counts_as_passed_and_missing_status_uses_last_result():
    assert mc._test_status({"status": "flaky"}) == mc.PASSED
    assert mc._test_status({"results": [{"status": "failed"}, {"status": "passed"}]}) == mc.PASSED
    assert mc._test_status({"results": [{"status": "timedOut"}]}) == mc.FAILED


# ---------------------------------------------------------------- summarize


def run(variant, tests, flags=None, error=""):
    return mc.VariantRun(variant, flags or variant, tests, error=error)


ALL_GREEN = {GEN_FAV: mc.PASSED, GEN_EDIT: mc.PASSED, REPRO_PAGE: mc.PASSED}


def test_summary_counts_bugs_caught_by_at_least_one_test():
    bugs = [bug("BUG-FN-01"), bug("BUG-FN-04"), bug("BUG-FN-05"), bug("BUG-FN-06")]
    variants = {
        "BUG-FN-01": run("BUG-FN-01", {**ALL_GREEN, GEN_FAV: mc.FAILED}),
        "BUG-FN-04": run("BUG-FN-04", {**ALL_GREEN, GEN_EDIT: mc.FAILED, GEN_FAV: mc.FAILED}),
        "BUG-FN-05": run("BUG-FN-05", {**ALL_GREEN, REPRO_PAGE: mc.FAILED}),
        "BUG-FN-06": run("BUG-FN-06", dict(ALL_GREEN)),
    }
    summary = mc.summarize(run(mc.CLEAN, ALL_GREEN, "none"), variants, bugs)
    assert summary["headline"] == "Tests catch 3 of 4 dev bugs"
    assert summary["catch_rate"] == 0.75
    assert summary["clean"]["fully_green"] is True
    assert summary["caught_by_kind"] == {"generated": 2, "repro": 1}
    outcome = {item["bug_id"]: item for item in summary["bugs"]}
    assert outcome["BUG-FN-04"]["caught_by"] == sorted([GEN_EDIT, GEN_FAV])
    assert outcome["BUG-FN-06"]["caught"] is False
    tests = {item["test"]: item["catches"] for item in summary["tests"]}
    assert tests[GEN_FAV] == ["BUG-FN-01", "BUG-FN-04"]
    assert mc.exit_code(summary) == 0


def test_a_test_red_on_clean_never_counts_as_a_catch():
    clean = run(mc.CLEAN, {**ALL_GREEN, RED_ON_CLEAN: mc.FAILED}, "none")
    variants = {"BUG-FN-01": run("BUG-FN-01", {**ALL_GREEN, RED_ON_CLEAN: mc.FAILED})}
    summary = mc.summarize(clean, variants, [bug("BUG-FN-01")])
    assert summary["headline"] == "Tests catch 0 of 1 dev bugs"
    assert summary["clean"]["fully_green"] is False
    assert summary["clean"]["failed"] == [RED_ON_CLEAN]
    assert mc.exit_code(summary) == 1
    assert "NOT green" in mc.render_markdown(summary)


def test_a_variant_that_could_not_run_is_an_error_not_a_miss():
    variants = {"BUG-FN-01": run("BUG-FN-01", {}, error="app did not start")}
    summary = mc.summarize(run(mc.CLEAN, ALL_GREEN, "none"), variants, [bug("BUG-FN-01")])
    assert summary["errors"] == ["BUG-FN-01"]
    assert summary["caught"] == 0
    assert mc.exit_code(summary) == 2


def test_empty_clean_run_is_not_green():
    summary = mc.summarize(run(mc.CLEAN, {}, "none"), {}, [bug("BUG-FN-01")])
    assert summary["clean"]["fully_green"] is False


def test_mutation_check_drives_one_clean_and_one_run_per_bug(tmp_path):
    calls: list[tuple[str, str]] = []

    def fake_runner(variant: str, flags: str) -> mc.VariantRun:
        calls.append((variant, flags))
        tests = dict(ALL_GREEN)
        if variant == "BUG-FN-01":
            tests[GEN_FAV] = mc.FAILED
        return mc.VariantRun(variant, flags, tests)

    bugs = mc.select_bugs(MANIFEST, app="sample-realworld")
    summary = mc.mutation_check(bugs, fake_runner)
    assert calls[0] == (mc.CLEAN, "none")
    assert calls[1:] == [(b["id"], b["id"]) for b in bugs]
    assert summary["headline"] == "Tests catch 1 of 9 dev bugs"
    assert set(summary["runs"]) == {mc.CLEAN, *(b["id"] for b in bugs)}

    json_path, md_path = mc.write_results(summary, tmp_path, suite="suite", app="sample-realworld")
    assert json.loads(json_path.read_text(encoding="utf-8"))["caught"] == 1
    markdown = md_path.read_text(encoding="utf-8")
    assert "**Tests catch 1 of 9 dev bugs** (11%)." in markdown
    assert "| BUG-FN-01 | BE |" in markdown and "| yes |" in markdown


def test_a_failing_clean_run_stops_the_check():
    def broken(variant: str, flags: str) -> mc.VariantRun:
        return mc.VariantRun(variant, flags, {}, error="no JSON report")

    with pytest.raises(mc.MutationCheckError, match="clean run failed"):
        mc.mutation_check([bug("BUG-FN-01")], broken)


# --------------------------------------------------------------- execution


def test_find_suite_accepts_a_project_or_a_run_directory(tmp_path):
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "playwright.config.ts").write_text("", encoding="utf-8")
    assert mc.find_suite(tmp_path) == tmp_path / "tests"
    assert mc.find_suite(tmp_path / "tests") == tmp_path / "tests"
    with pytest.raises(mc.MutationCheckError):
        mc.find_suite(tmp_path / "missing")


def test_missing_dependencies_without_install_is_an_error(tmp_path):
    with pytest.raises(mc.MutationCheckError, match="npm install"):
        mc.ensure_dependencies(tmp_path, install=False, timeout_s=10)


@pytest.mark.parametrize("flags, favorites", [("none", 5), ("BUG-FN-01", 6)])
def test_serve_app_starts_the_sample_app_with_the_given_flags(flags, favorites):
    with mc.serve_app("sample-realworld", flags) as base_url:
        request = urllib.request.Request(base_url + "/api/stories/welcome-to-the-workbench/favorite",
                                         data=b"{}", method="POST",
                                         headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=5) as response:
            assert json.loads(response.read())["story"]["favoritesCount"] == favorites


def test_cli_reports_a_missing_suite(tmp_path, capsys):
    assert mc.main(["--suite", str(tmp_path / "nope"), "--output", str(tmp_path / "out")]) == 2
    assert "playwright.config.ts" in capsys.readouterr().err
