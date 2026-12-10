"""What a test really showed, in plain words, judged against its own expectation.

The tester's raw PASS only means that no step failed. That hides two things: a test whose
answer is in the server's responses (SQL input that crashes the server), and a test that never
checks what it claims. Both are worked out here from the saved evidence, so the results of
earlier runs are explained the same way.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import unquote, urlsplit

from argus_contracts.models import NetworkEvent, Step, TestCase, TestResult

from argus.reporter.plain_language import describe_step, describe_target

#: The tester's placeholder when every step ran.
RAN_TO_THE_END = "Journey completed."

#: Checks without an assert step, judged by what the server answered.
_NO_SERVER_ERROR = "playbook-security-sql-injection-"
_NUMBERS_AGREE = ("playbook-data-repeat-add-", "playbook-data-list-detail-agree-")

_EXCEPTION = re.compile(r"^\w*(Error|Exception): ")
_PAGE_REQUESTS = {"fetch", "xhr", "document"}
_WRITES = {"POST", "PUT", "PATCH"}
#: Asserts whose sentence is clearer with what the server answered.
_ANSWER_MATTERS = {"assert_keyboard_submit", "assert_protected_route"}

#: What a passed assert step established. Keep each to what the tester's code verifies.
_HELD = {
    "assert_no_broken_images": "Every image that had finished loading displayed correctly.",
    "assert_internal_links": "Every link checked on this page opened without an error (up to 50 are checked).",
    "assert_no_console_errors": "The browser reported no errors.",
    "assert_no_new_console_errors": "The browser reported no new errors after the input.",
    "assert_no_unsafe_markup": "The typed code was not turned into a live script or image on the page.",
    "assert_invalid": "{field} was marked invalid.",
    "assert_password_masked": "{field} hides what is typed, and the password is not shown on the page.",
    "assert_value_length": "{field} kept all {value} characters.",
    "assert_numeric_value": "{field} held the number {value}.",
    "assert_numeric_boundary": "The browser handled the very large number in {field} without an invalid state.",
    "assert_input_value": "{field} kept the value that was typed.",
    "assert_empty_state": "The page said that nothing was found.",
    "assert_no_text_overflow": "Long text stayed inside its container.",
    "assert_named_control": "Every visible link, button and field has a name that screen readers can announce.",
    "assert_pagination_boundaries": '"Previous" was disabled on the first page and "Next" on the last.',
    "assert_protected_route": "A logged-out visitor was not shown a private page.",
    "assert_idor_isolation": "No private record could be read without signing in.",
    "assert_no_open_redirect": "The sign-in and sign-out pages did not redirect to an outside site.",
    "assert_csrf_protected": "The same request was refused when sent as if from another site.",
    "assert_session_invalidated": "The old session no longer worked after signing out.",
    "assert_keyboard_submit": "Pressing Enter sent the form.",
    "assert_sort_stability": "Rows with equal values kept their order when sorted again.",
    "assert_double_submit": "A double-click sent the request only once.",
    "assert_empty_action_rejected": "With nothing to act on, {field} did not go through: {refusal}.",
    "assert_input_rejected": "{field} did not accept {typed}: {refusal}.",
    "assert_text_preserved": "The saved text came back exactly as typed.",
    "assert_draft_kept": "No promise to keep a draft was broken.",
    "assert_inputs_kept": "The form was refused, and the other fields kept their values.",
    "assert_all_errors_shown": "Every empty required field was marked, and no correct field was.",
    "assert_optional_submits": "The form was accepted with {field} left empty.",
    "assert_sort_order": "The list followed each sort option whose order could be read.",
    "assert_sort_repeatable": "Sorting the same way again gave the same order.",
    "assert_page_beyond_last": "A page past the end showed items or said that there was nothing there.",
    "assert_pages_distinct": "No item appeared on both the first and the next page.",
    "assert_large_page": "The server answered a request for 500 items in time, without a server error.",
    "assert_filter_resets_page": "Filtering from a later page still found the matching item.",
    "assert_stale_row_action": "Repeating an action already done in another tab was refused or showed an error.",
    "assert_unique_ids": "No two elements on the page share an id.",
    "assert_long_name_layout": "The long name did not break the layout or push its controls out of reach.",
    "assert_offline_feedback": "While offline, the page did not claim that the form was sent.",
    "assert_slow_submit": "On a slow network one click sent the form once, and the button worked again.",
    "assert_mobile_layout": "On a phone-sized screen {field} fits and the page does not scroll sideways.",
    "assert_back_mid_flow": "The typed text was still there after leaving the page and coming back.",
    "assert_refresh_mid_flow": "Refreshing the page did not send the request again.",
}

Verdict = Literal["PASS", "FAIL", "INCONCLUSIVE"]


@dataclass(frozen=True)
class Outcome:
    verdict: Verdict
    #: What happened, specifically.
    actual: str
    #: Each step and whether it worked: ``{"status": "pass" | "fail" | "unsure" | "skipped", "text": ...}``.
    checks: list[dict[str, str]]
    #: Other problems seen on the way. They are reported as findings and don't decide this test.
    also_noticed: list[str]


def _is_assert(step: Step) -> bool:
    return step.action == "assert" or step.action.startswith("assert_")


def _refusal(writes: Sequence[NetworkEvent]) -> str:
    """How the app turned a submission down, for checks that accept any kind of refusal."""
    if not writes:
        return "nothing was sent to the server"
    if (writes[-1].status or 0) >= 400:
        return f"the server refused it ({_call(writes[-1])})"
    return f"the page showed an error ({_call(writes[-1])})"


def _held(step: Step, index: int, steps: Sequence[Step], answers: Sequence[NetworkEvent]) -> str:
    if step.action == "assert":
        return f'The page showed "{step.value}".' if step.value else f"{_capital(describe_target(step.locator))} was visible."
    field = describe_target(step.locator) if step.locator else "the field"
    sentence = _HELD.get(step.action, "{check}: no problem found.")
    typed = next((item.value or "" for item in reversed(steps[:index])
                  if item.action in {"fill", "type_text"} and item.locator == step.locator), "")
    writes = [event for event in answers if event.step_index == index and event.method.upper() in _WRITES]
    return _capital(sentence.format(
        field=field, value=step.value, check=describe_step(step), refusal=_refusal(writes),
        typed=f'"{typed}"' if typed.strip() else "blank text"))


def _capital(text: str) -> str:
    return text[:1].upper() + text[1:]


def _call(event: NetworkEvent) -> str:
    parts = urlsplit(event.url)
    path = unquote(parts.path + (f"?{parts.query}" if parts.query else "")) or "/"
    return f"{event.method.upper()} {path if len(path) <= 90 else path[:89] + '…'} returned HTTP {event.status}"


def explain(case: TestCase, result: TestResult, target_url: str = "") -> Outcome:
    """Judge one result against the test's own expectation and say what was seen."""
    from argus.oracles import Execution, evaluate

    evidence = result.evidence
    steps = evidence.steps or case.steps
    verdict: Verdict = result.verdict
    actual = _EXCEPTION.sub("", evidence.actual)
    answers = [event for event in evidence.network
               if event.step_index is not None and event.status is not None and event.resource_type in _PAGE_REQUESTS]
    crash = next((event for event in answers if event.status >= 500), None)
    # A missing file is logged on every page that uses it, and the HTTP checks report it once.
    findings = [item for item in evaluate(Execution(test_case=case, result=result, target_url=target_url))
                if item.oracle_id != "spec-assertion"
                and not (item.oracle_id == "console-error" and item.actual.startswith("Failed to load resource"))]
    own_check: dict[str, str] | None = None
    decided_by: set[str] = set()

    if verdict == "PASS" and evidence.actual == RAN_TO_THE_END:
        asserts = [step for step in steps if _is_assert(step)]
        if case.id.startswith(_NO_SERVER_ERROR):
            text = "Check that the server does not fail on this input"
            if crash is not None:
                verdict, actual = "FAIL", f"The server failed when this input was sent: {_call(crash)}."
                decided_by = {item.id for item in findings if item.oracle_id == "http-status"}
            elif answers:
                actual = f"The server handled the input without an error: {_call(answers[-1])}."
            else:
                verdict, actual = "INCONCLUSIVE", "The input was never sent to the server, so its handling could not be checked."
            own_check = {"status": _STATUS[verdict], "text": text}
        elif case.id.startswith(_NUMBERS_AGREE):
            wrong = [item for item in findings if item.oracle_id == "invariant"]
            if wrong:
                verdict, actual = "FAIL", wrong[0].actual
                decided_by = {wrong[0].id}
            elif crash is not None or not answers:
                verdict = "INCONCLUSIVE"
                actual = (f"The server failed, so the numbers could not be compared: {_call(crash)}." if crash is not None
                          else "The server sent no data to compare.")
            else:
                actual = f"No numbers in the server's answers contradicted each other. Last answer: {_call(answers[-1])}."
            own_check = {"status": _STATUS[verdict], "text": "Check that totals, counts and items agree"}
        elif not asserts:
            verdict = "INCONCLUSIVE"
            actual = "The steps worked, but this test has no check for its expected result, so it proves nothing about it."
        elif crash is not None:
            verdict = "INCONCLUSIVE"
            actual = f"The server failed during this test, so the result can't be trusted: {_call(crash)}."
            decided_by = {item.id for item in findings if item.oracle_id == "http-status"}
        else:
            actual = " ".join(dict.fromkeys(
                _held(step, index, steps, answers) for index, step in enumerate(steps) if _is_assert(step)))
            if answers and asserts[-1].action in _ANSWER_MATTERS:
                actual += f" The server's answer: {_call(answers[-1])}."

    failed = evidence.failed_step_index
    checks = []
    for index, step in enumerate(steps):
        status = "pass" if failed is None or index < failed else _STATUS[result.verdict] if index == failed else "skipped"
        if failed is None and result.verdict != "PASS":
            status = "skipped"  # it ended before the first step
        checks.append({"status": status, "text": describe_step(step, target_url)})
    if own_check is not None:
        checks.append(own_check)
    also = dict.fromkeys(item.actual for item in findings if item.id not in decided_by)
    return Outcome(verdict, actual, checks, list(also))


_STATUS = {"PASS": "pass", "FAIL": "fail", "INCONCLUSIVE": "unsure"}


def explained(results: Sequence[TestResult], cases: Sequence[TestCase], target_url: str = "") -> list[TestResult]:
    """The results with their explained verdict and wording, for reports and counts."""
    by_id = {case.id: case for case in cases}
    updated = []
    for result in results:
        case = by_id.get(result.test_id)
        if case is not None:
            outcome = explain(case, result, target_url)
            result = result.model_copy(update={
                "verdict": outcome.verdict,
                "evidence": result.evidence.model_copy(update={"actual": outcome.actual}),
            })
        updated.append(result)
    return updated


def explain_summary(summary: dict[str, Any], target_url: str = "") -> None:
    """Explain every result of a saved run state, in place, for the run's API response."""
    cases = {item["id"]: TestCase.model_validate(item) for item in summary.get("test_cases") or []}
    for item in summary.get("test_results") or []:
        case = cases.get(item.get("test_id"))
        if case is None:
            continue
        outcome = explain(case, TestResult.model_validate(item), target_url)
        item["verdict"] = outcome.verdict
        item["evidence"]["actual"] = outcome.actual
        item["checks"] = outcome.checks
        item["also_noticed"] = outcome.also_noticed
