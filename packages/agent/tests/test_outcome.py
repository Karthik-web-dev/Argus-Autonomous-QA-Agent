"""A test's result says what was seen, and PASS is only given for something that was checked."""

from __future__ import annotations

import pytest
from argus.reporter.outcome import RAN_TO_THE_END, explain, explain_summary
from argus.state.test_case import Step
from argus.state.test_case import TestCase as Case
from argus_contracts.models import Evidence, NetworkEvent
from argus_contracts.models import TestResult as Result

URL = "http://shop.test/"
SEARCH = 'role=searchbox[name="Search"]'
SQL = [Step(action="fill", locator=SEARCH, value="' OR 1"), Step(action="press", locator=SEARCH, value="Enter")]


def _explain(case_id, steps, *, calls=(), verdict="PASS", actual=RAN_TO_THE_END, failed=None):
    case = Case(id=case_id, journey="j", description="d", expected="It works.", steps=steps)
    network = [NetworkEvent(url=URL + path, method=method, status=status, step_index=index, resource_type="fetch")
               for method, path, status, index in calls]
    evidence = Evidence(steps=steps, expected="It works.", actual=actual, network=network, failed_step_index=failed,
                        failure_kind="assertion" if verdict == "FAIL" else None)
    return case, explain(case, Result(test_id=case_id, verdict=verdict, evidence=evidence, duration_ms=1), URL)


@pytest.mark.parametrize(("calls", "verdict", "words"), [
    ([("GET", "api/products?q=%27", 500, 1)], "FAIL", "GET /api/products?q=' returned HTTP 500"),
    ([("GET", "api/products?q=%27", 200, 1)], "PASS", "GET /api/products?q=' returned HTTP 200"),
    ([], "INCONCLUSIVE", "never sent to the server"),
])
def test_sql_input_is_judged_by_the_servers_answer(calls, verdict, words):
    _, outcome = _explain("playbook-security-sql-injection-e1", SQL, calls=calls)
    assert outcome.verdict == verdict and words in outcome.actual
    assert [check["status"] for check in outcome.checks[:2]] == ["pass", "pass"]
    assert outcome.checks[2]["status"] == {"PASS": "pass", "FAIL": "fail", "INCONCLUSIVE": "unsure"}[verdict]


def test_a_test_that_checks_nothing_does_not_pass():
    _, outcome = _explain("playbook-list-refresh-e1", [Step(action="click", locator='role=button[name="Add"]')])
    assert outcome.verdict == "INCONCLUSIVE" and "no check" in outcome.actual


@pytest.mark.parametrize(("calls", "words"), [
    ([], "nothing was sent to the server"),
    ([("POST", "api/join", 422, 1)], "the server refused it (POST /api/join returned HTTP 422)"),
    ([("POST", "api/join", 200, 1)], "the page showed an error (POST /api/join returned HTTP 200)"),
])
def test_a_rejected_value_says_how_it_was_rejected(calls, words):
    email = 'role=textbox[name="Email"]'
    steps = [Step(action="fill", locator=email, value="nope"), Step(action="assert_input_rejected", locator=email)]
    _, outcome = _explain("playbook-form-invalid-email-e1", steps, calls=calls)
    assert outcome.verdict == "PASS"
    assert 'did not accept "nope"' in outcome.actual and words in outcome.actual


def test_a_pass_is_not_trusted_when_the_server_failed():
    steps = [Step(action="click", locator='role=button[name="Order"]'), Step(action="assert_no_unsafe_markup")]
    _, outcome = _explain("playbook-security-stored-xss-e1", steps, calls=[("POST", "api/orders", 500, 0)])
    assert outcome.verdict == "INCONCLUSIVE" and "POST /api/orders returned HTTP 500" in outcome.actual


def test_a_failure_keeps_its_verdict_and_marks_the_step():
    steps = [*SQL, Step(action="assert_empty_state"), Step(action="wait")]
    _, outcome = _explain("playbook-x", steps, verdict="FAIL", actual="AssertionError: No message", failed=2)
    assert (outcome.verdict, outcome.actual) == ("FAIL", "No message")
    assert [check["status"] for check in outcome.checks] == ["pass", "pass", "fail", "skipped"]


def test_a_result_with_its_own_wording_is_left_alone():
    _, outcome = _explain("tc-1", SQL, actual="Order confirmed.")
    assert (outcome.verdict, outcome.actual) == ("PASS", "Order confirmed.")


def test_a_saved_run_is_explained_in_place():
    case, _ = _explain("playbook-security-sql-injection-e1", SQL)
    result = Result(test_id=case.id, verdict="PASS", duration_ms=1,
                    evidence=Evidence(steps=SQL, actual=RAN_TO_THE_END))
    summary = {"test_cases": [case.model_dump(mode="json")], "test_results": [result.model_dump(mode="json")]}
    explain_summary(summary, URL)
    row = summary["test_results"][0]
    assert row["verdict"] == "INCONCLUSIVE" and row["checks"] and row["also_noticed"] == []
