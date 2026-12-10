"""The benchmark matching rule and metrics (benchmarks/scripts/matching.py)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
BENCH = ROOT / "benchmarks"
sys.path.insert(0, str(BENCH / "scripts"))

from matching import (  # noqa: E402
    Candidate,
    assign,
    candidate_from_report,
    class_signals,
    matches,
    metrics,
    normalize_route,
    route_matches,
)

CLASSES = json.loads((BENCH / "classes.json").read_text(encoding="utf-8"))["classes"]
SIGNALS = class_signals(CLASSES)

XSS = {"id": "HD-01", "app": "demo-helpdesk", "class": "reflected-xss", "routes": ["/"], "split": "dev"}
AUTH = {"id": "HD-07", "app": "demo-helpdesk", "class": "auth-bypass", "routes": ["/account"], "split": "dev"}
FAV = {"id": "FN-01", "app": "sample-realworld", "class": "double-count",
       "routes": ["POST /api/stories/:id/favorite"], "split": "dev"}


def cand(cid="r1", app="demo-helpdesk", routes=("/",), signals=("assert_no_unsafe_markup",),
         attempts=5, successes=5, journey=None) -> Candidate:
    return Candidate(cid, app, frozenset(normalize_route(r) for r in routes), frozenset(signals),
                     journey, attempts, successes)


# ------------------------------------------------------------------- routes

@pytest.mark.parametrize("raw, want", [
    ("http://localhost:3100/account/?x=1#top", "/account"),
    ("POST /api/tickets", "/api/tickets"),
    ("", "/"),
    ("/Account/", "/account"),
])
def test_normalize_route(raw, want):
    assert normalize_route(raw) == want


def test_route_params_match_one_segment():
    assert route_matches("/api/stories/:id/favorite", "POST /api/stories/abc/favorite")
    assert route_matches("/article/{slug}", "/article/hello")
    assert not route_matches("/article/:slug", "/article")
    assert not route_matches("/article/:slug", "/article/a/b")


# ------------------------------------------------------------------- rule

def test_match_needs_app_place_and_symptom():
    assert matches(XSS, cand(), SIGNALS)
    assert not matches(XSS, cand(app="demo-shop"), SIGNALS)                    # other app
    assert not matches(AUTH, cand(signals=("assert_protected_route",)), SIGNALS)  # wrong place
    assert not matches(XSS, cand(signals=("assert_named_control",)), SIGNALS)     # wrong symptom


def test_journey_counts_as_the_same_place():
    bug = {**AUTH, "journey": "account"}
    assert matches(bug, cand(routes=("/elsewhere",), signals=("assert_protected_route",),
                             journey="account"), SIGNALS)


def test_parameterized_api_route_matches():
    assert matches(FAV, cand(app="sample-realworld", routes=("POST /api/stories/s1/favorite",),
                             signals=("round-trip",)), SIGNALS)


def test_every_manifest_bug_names_a_known_class():
    manifest = json.loads((BENCH / "manifest.json").read_text(encoding="utf-8"))
    assert len(manifest["bugs"]) == 79
    assert {bug["class"] for bug in manifest["bugs"]} <= set(SIGNALS)
    assert all(bug["split"] == "dev" for bug in manifest["bugs"])


def test_manifest_validates_against_schema():
    jsonschema = pytest.importorskip("jsonschema")
    schema = json.loads((BENCH / "manifest.schema.json").read_text(encoding="utf-8"))
    manifest = json.loads((BENCH / "manifest.json").read_text(encoding="utf-8"))
    jsonschema.validate(manifest, schema)
    held_out = {**manifest["bugs"][0], "split": "held-out"}  # still has source.file
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({**manifest, "bugs": [held_out]}, schema)


# ------------------------------------------------------------------- outcomes

def test_found_needs_four_of_five_replays():
    good = assign([XSS], [cand(successes=4)], CLASSES).outcomes[0]
    flaky = assign([XSS], [cand(successes=3)], CLASSES).outcomes[0]
    short = assign([XSS], [cand(attempts=3, successes=3)], CLASSES).outcomes[0]
    assert (good.kind, good.found) == ("match", True)
    assert (flaky.kind, flaky.found) == ("match", False)
    assert short.found is False


def test_second_report_of_a_bug_is_a_duplicate():
    kinds = [o.kind for o in assign([XSS], [cand("a"), cand("b")], CLASSES).outcomes]
    assert kinds == ["match", "duplicate"]


def test_unmatched_reports_are_false_positives_or_need_review():
    outcomes = assign([XSS], [cand("near", signals=("assert_named_control",)),
                              cand("far", routes=("/nowhere",), signals=("x",))], CLASSES).outcomes
    assert [o.kind for o in outcomes] == ["needs_review", "false_positive"]


def test_second_opinion_only_resolves_same_place_misses():
    seen = []

    def opinion(bug, candidate):
        seen.append(bug["id"])
        return True

    outcome = assign([XSS], [cand(signals=("odd-signal",))], CLASSES, second_opinion=opinion).outcomes[0]
    assert (outcome.kind, outcome.bug_id, outcome.source) == ("match", "HD-01", "second_opinion")
    assign([XSS], [cand(routes=("/nowhere",), signals=("odd",))], CLASSES, second_opinion=opinion)
    assert seen == ["HD-01"]


def test_overrides_beat_the_rule():
    overrides = [
        {"report_id": "a", "decision": "no_match"},
        {"report_id": "b", "decision": "bonus"},
        {"report_id": "c", "decision": "match", "bug_id": "HD-07"},
    ]
    outcomes = assign([XSS, AUTH], [cand("a"), cand("b"), cand("c", signals=("nothing",))],
                      CLASSES, overrides=overrides).outcomes
    assert [(o.kind, o.bug_id) for o in outcomes] == [
        ("false_positive", None), ("bonus", None), ("match", "HD-07")]
    with pytest.raises(ValueError):
        assign([XSS], [cand("z")], CLASSES, overrides=[{"report_id": "z", "decision": "match", "bug_id": "NOPE"}])


# ------------------------------------------------------------------- metrics

def test_metrics_formulas():
    bugs = [XSS, AUTH]
    candidates = [
        cand("hit"),                                                  # found
        cand("dup"),                                                  # duplicate
        cand("fp", routes=("/x",), signals=("x",)),                   # false positive
        cand("bonus", routes=("/y",), signals=("y",)),                # bonus via override
    ]
    result = metrics(bugs, assign(bugs, candidates, CLASSES,
                                  overrides=[{"report_id": "bonus", "decision": "bonus"}]), CLASSES)
    assert result["found"] == 1 and result["recall"] == 0.5
    assert result["precision"] == 3 / 4            # (match + duplicate + bonus) / reports
    assert result["false_positives"] == 1 and result["false_positive_rate"] == 0.25
    assert result["duplicate_rate"] == 0.5
    assert result["f1"] == pytest.approx(2 * 0.75 * 0.5 / 1.25)
    assert result["missed"] == ["HD-07"]
    assert result["classes_proven"] == ["reflected-xss"]
    assert result["per_family"]["security"] == {"bugs": 2, "found": 1}


# ------------------------------------------------------------------- reports

def test_candidate_from_a_bug_report():
    report = {
        "id": "report-1", "category": "functional", "oracle_id": "temporal-stuck-loader",
        "affected_paths": ["POST /api/tickets"],
        "evidence": {
            "steps": [{"action": "goto", "value": "http://localhost:3100/account"},
                      {"action": "click", "locator": "x"},
                      {"action": "assert_protected_route"}],
            "failed_step_index": 2,
            "network": [{"url": "http://localhost:3100/api/kb/popular", "status": 500}],
            "console": [{"level": "error", "message": "TypeError"}],
            "reproduction": {"attempts": 5, "successes": 4},
        },
    }
    candidate = candidate_from_report(report, "demo-helpdesk")
    assert candidate.routes == {"/account", "/api/tickets", "/api/kb/popular"}
    assert {"temporal-stuck-loader", "assert_protected_route", "http-5xx", "console-error"} <= candidate.signals
    assert (candidate.replay_attempts, candidate.replay_successes) == (5, 4)
