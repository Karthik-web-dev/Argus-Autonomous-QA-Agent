"""Bug-05: each list class has a planted bug its check catches, and the clean build of the
same app gives no finding for that check."""

from __future__ import annotations

import pytest
from test_input_validation_bugs import run_check

# (class, check, app, planted flag)
CASES = [
    ("wrong-sort-order", "list-sort-direction", "demo-helpdesk", "HD-20"),
    ("unstable-sort", "list-sort-stability", "demo-helpdesk", "HD-21"),
    ("page-after-last-blank", "list-page-after-last", "demo-helpdesk", "HD-22"),
    ("pagination-duplicates", "list-no-duplicate-pages", "demo-helpdesk", "HD-23"),
    ("large-page-breaks", "list-large-page", "demo-shop", "SH-19"),
    ("filter-keeps-stale-page", "list-filter-resets-page", "demo-helpdesk", "HD-24"),
    ("bad-filter-input", "list-malformed-filter", "demo-shop", "SH-20"),
    ("stale-row-action", "list-stale-row-action", "demo-helpdesk", "HD-25"),
    ("long-name-breaks-layout", "list-long-item-name", "demo-helpdesk", "HD-26"),
]


@pytest.mark.parametrize("bug_class, check_id, app, flag", CASES)
def test_planted_bug_is_caught(bug_class, check_id, app, flag, tmp_path):
    results = run_check(app, flag, check_id, tmp_path)
    failed = [(case_id, findings) for case_id, verdict, findings in results if verdict == "FAIL"]
    assert failed, f"{check_id} did not fail on {flag}: {[(c, v) for c, v, _ in results]}"
    assert any(findings for _, findings in failed), "the failing case must produce a finding"


@pytest.mark.parametrize("bug_class, check_id, app, flag", CASES)
def test_clean_build_gives_no_finding(bug_class, check_id, app, flag, tmp_path):
    results = run_check(app, "none", check_id, tmp_path)
    assert results, f"{check_id} generated no case on the clean {app}"
    noisy = [(case_id, verdict, [f.actual for f in findings])
             for case_id, verdict, findings in results if verdict == "FAIL" or findings]
    assert noisy == []
