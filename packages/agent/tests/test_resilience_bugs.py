"""Bug-04: each resilience class has a planted bug its check catches, and the clean build of
the same app gives no finding for that check. These checks are timing-based, so the planted
cases run several times and must fail every time."""

from __future__ import annotations

import pytest
from test_input_validation_bugs import run_check

# (class, check, app, planted flag)
CASES = [
    ("offline-no-feedback", "form-offline-toggle", "demo-helpdesk", "HD-18"),
    ("slow-network-double-submit", "form-throttled-network", "demo-shop", "SH-18"),
    ("broken-mobile-layout", "form-mobile-viewport", "demo-helpdesk", "HD-19"),
]
RUNS = 3


@pytest.mark.parametrize("bug_class, check_id, app, flag", CASES)
def test_planted_bug_is_caught_every_time(bug_class, check_id, app, flag, tmp_path):
    for run in range(RUNS):
        results = run_check(app, flag, check_id, tmp_path / str(run))
        failed = [(case_id, findings) for case_id, verdict, findings in results if verdict == "FAIL"]
        assert failed, f"run {run}: {check_id} did not fail on {flag}: {[(c, v) for c, v, _ in results]}"
        assert any(findings for _, findings in failed), "the failing case must produce a finding"


@pytest.mark.parametrize("bug_class, check_id, app, flag", CASES)
def test_clean_build_gives_no_finding(bug_class, check_id, app, flag, tmp_path):
    results = run_check(app, "none", check_id, tmp_path)
    assert results, f"{check_id} generated no case on the clean {app}"
    noisy = [(case_id, verdict, [f.actual for f in findings])
             for case_id, verdict, findings in results if verdict == "FAIL" or findings]
    assert noisy == []
