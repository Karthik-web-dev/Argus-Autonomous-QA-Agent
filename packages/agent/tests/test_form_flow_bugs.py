"""Bug-03: each form-flow class has a planted bug its check catches, and the clean build of
the same app gives no finding for that check."""

from __future__ import annotations

import pytest
from test_input_validation_bugs import run_check

# (class, check, app, planted flag)
CASES = [
    ("unsaved-changes-lost", "form-back-mid-flow", "demo-shop", "SH-16"),
    ("unsaved-changes-lost", "form-refresh-mid-flow", "demo-helpdesk", "HD-14"),
    ("valid-input-cleared", "form-preserve-valid-input", "demo-helpdesk", "HD-15"),
    ("validation-errors-incomplete", "form-validation-order", "demo-helpdesk", "HD-16"),
    ("optional-field-blocks-submit", "form-optional-fields", "demo-helpdesk", "HD-17"),
    ("keyboard-unreachable-action", "form-keyboard-submit", "demo-shop", "SH-17"),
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
