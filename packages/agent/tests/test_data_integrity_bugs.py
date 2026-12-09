"""Bug-06 planted data-integrity bugs: each is caught in at least 4 of 5 runs, and the
clean build of the same app gives no finding for that check."""

from __future__ import annotations

import pytest
from argus_contracts.models import Step
from test_b06_integration import demo_app, run_case
from test_input_validation_bugs import run_check

RUNS, NEEDED = 5, 4


def _cross_view(findings):
    return [f for f in findings if f.oracle_id == "invariant" and "in GET /api/tickets" in f.actual
            and "status is" in f.actual]


def _duplicate_ids(findings):
    return [f for f in findings if f.oracle_id == "spec-assertion" and "is used by" in f.actual]


# (check, app, flag, picks the finding, text the finding must contain)
CHECKS = [
    ("data-list-detail-agree", "demo-helpdesk", "HD-27", _cross_view, "in GET /api/tickets but 'Closed' in GET /api/tickets/"),
    ("page-duplicate-ids", "demo-shop", "SH-21", _duplicate_ids, "the label 'Product' points to the p, not the select"),
]


@pytest.mark.parametrize("check_id, app, flag, pick, text", CHECKS, ids=[c[2] for c in CHECKS])
def test_planted_bug_is_caught_in_four_of_five_runs(check_id, app, flag, pick, text, tmp_path):
    caught = 0
    for run in range(RUNS):
        results = run_check(app, flag, check_id, tmp_path / f"run{run}")
        found = [f for _case, _verdict, findings in results for f in pick(findings)]
        caught += any(text in f.actual for f in found)
        if caught >= NEEDED:
            break
    assert caught >= NEEDED


@pytest.mark.parametrize("check_id, app, flag, pick, text", CHECKS, ids=[c[2] for c in CHECKS])
def test_clean_build_gives_no_finding(check_id, app, flag, pick, text, tmp_path):
    results = run_check(app, "none", check_id, tmp_path)
    assert results, f"{check_id} produced no case on {app}"
    assert [f for _case, _verdict, findings in results for f in pick(findings)] == []


# SH-22 is a spec bug: "orders over $50 show a free-shipping banner". This journey is what
# the spec parser plans from that sentence (5 x $11.75 = $58.75).
FREE_SHIPPING = [*[Step(action="click", locator='role=button[name="Add Wildflower Honey to basket"]',
                        timeout_ms=5000) for _ in range(5)],
                 Step(action="assert", value="Free shipping unlocked!", timeout_ms=3000)]


def _banner_findings(findings):
    return [f for f in findings if f.oracle_id == "spec-assertion"]


def test_sh22_missing_free_shipping_banner_is_caught_in_four_of_five_runs(tmp_path):
    caught = 0
    with demo_app("demo-shop", "SH-22") as url:
        for run in range(RUNS):
            caught += bool(_banner_findings(run_case(url, FREE_SHIPPING, tmp_path, f"sh22-{run}",
                                                     expected="Free shipping unlocked!")))
            if caught >= NEEDED:
                break
    assert caught >= NEEDED


def test_clean_shop_shows_the_free_shipping_banner(tmp_path):
    with demo_app("demo-shop", "none") as url:
        assert _banner_findings(run_case(url, FREE_SHIPPING, tmp_path, "sh22-clean",
                                         expected="Free shipping unlocked!")) == []
