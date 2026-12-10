"""Correlation oracles (B-06): catch divergences between the network and the UI.

A 500 alone is not always a bug the user can see, and a success toast alone is not
a bug. The bug is when the two disagree. This oracle reads the captured requests
next to the per-step accessibility snapshots and reports:

* ``ui-success-on-error``: a request failed but the page says it worked,
* ``ui-error-on-success``: the server succeeded but the page shows an error,
* ``silent-failure``: a request failed and nothing at all changed on screen,
* ``duplicate-requests``: one user action sent the same mutation more than once,
* ``out-of-order``: an older response arrived last and the page shows it.

It only speaks when the facts are established: UI claims need a before-and-after
snapshot, and "server succeeded" needs a 201/204 or a body that does not itself
report failure (so a 200 ``{"valid": false}`` with an error message is correct).
"""

from __future__ import annotations

from collections import defaultdict

from argus_contracts.models import Evidence, Finding

from .common import Execution, is_ignored_resource, make_finding, normalize_endpoint
from .http import _NEGATIVE_EXPECTATION, _status_is_expected
from .signals import (
    MUTATING_METHODS,
    USER_ACTIONS,
    body_reports_failure,
    final_ui_text,
    is_api_event,
    new_ui_lines,
    parse_json,
    request_failed,
    strings,
    ui_feedback,
    url_path,
)

_SUCCESS_STATUSES = frozenset({200, 201, 202, 204})


def _label(method: str, url: str) -> str:
    return f"{method.upper()} {url_path(url)}"


class CorrelationOracle:
    """Network-versus-UI divergence findings. See the module docstring."""

    oracle_id = "correlation"

    def evaluate(self, execution: Execution) -> list[Finding]:
        evidence = execution.result.evidence
        if not evidence.network:
            return []
        expected = evidence.expected or execution.test_case.expected
        return [
            *self._status_versus_ui(execution, evidence, expected),
            *self._duplicate_requests(execution, evidence),
            *self._out_of_order(execution, evidence),
        ]

    # ------------------------------------------------------------ status vs UI

    @staticmethod
    def _user_mutations(evidence: Evidence):
        for event in evidence.network:
            step = event.step_index
            if (step is None or step >= len(evidence.steps)
                    or evidence.steps[step].action not in USER_ACTIONS
                    or event.method.upper() not in MUTATING_METHODS
                    or not is_api_event(event) or is_ignored_resource(event.url)):
                continue
            yield event

    def _status_versus_ui(self, execution: Execution, evidence: Evidence, expected: str) -> list[Finding]:
        findings: list[Finding] = []
        seen: set[tuple[int | None, str, str]] = set()
        for event in self._user_mutations(evidence):
            endpoint = normalize_endpoint(event.url)
            key = (event.step_index, event.method.upper(), endpoint)
            if key in seen:
                continue
            seen.add(key)
            lines = new_ui_lines(evidence, event.step_index or 0)
            if lines is None:
                continue  # without a before/after snapshot nothing can be proved
            success_line, error_line = ui_feedback(lines)
            label = _label(event.method, event.url)
            common = {"step_index": event.step_index, "affected_path": url_path(event.url)}

            if request_failed(event):
                if event.status is not None and _status_is_expected(expected, event.status):
                    continue  # a negative test that expects the failure
                outcome = f"returned HTTP {event.status}" if event.status is not None else "got no response"
                if success_line and not error_line and event.status is not None:
                    findings.append(make_finding(
                        execution, oracle_id=self.oracle_id,
                        normalized_signal=f"ui-success-on-error {event.method.upper()} {endpoint} {event.status}",
                        expected="The page must reflect the server's response: a failed request should "
                                 "show an error, never a success message.",
                        actual=f'The page showed a success message ("{success_line[:80]}") '
                               f"while {label} {outcome}.",
                        confidence=0.9, **common,
                    ))
                elif not lines:
                    findings.append(make_finding(
                        execution, oracle_id=self.oracle_id,
                        normalized_signal=f"silent-failure {event.method.upper()} {endpoint}",
                        expected="When a request fails the user must be told; the page must not stay unchanged.",
                        actual=f"{label} {outcome} but the page gave no feedback: nothing changed on screen.",
                        confidence=0.85, **common,
                    ))
            elif event.status in _SUCCESS_STATUSES and error_line and not success_line:
                if _expects_failure(expected):
                    continue
                payload = parse_json(event.response_body)
                confirmed_ok = event.status in (201, 204) or (payload is not None and not body_reports_failure(payload))
                if confirmed_ok:
                    findings.append(make_finding(
                        execution, oracle_id=self.oracle_id,
                        normalized_signal=f"ui-error-on-success {event.method.upper()} {endpoint} {event.status}",
                        expected="The page must reflect the server's response: a successful request "
                                 "should not show an error.",
                        actual=f'The page showed an error ("{error_line[:80]}") although {label} '
                               f"returned HTTP {event.status}.",
                        confidence=0.8, **common,
                    ))
        return findings

    # --------------------------------------------------------------- duplicates

    def _duplicate_requests(self, execution: Execution, evidence: Evidence) -> list[Finding]:
        counts: dict[tuple[int | None, str, str, str], int] = defaultdict(int)
        first_url: dict[tuple[int | None, str, str, str], str] = {}
        for event in self._user_mutations(evidence):
            key = (event.step_index, event.method.upper(), normalize_endpoint(event.url), event.request_body or "")
            counts[key] += 1
            first_url.setdefault(key, event.url)
        findings: list[Finding] = []
        for key, count in counts.items():
            step, method, endpoint, _body = key
            if count < 2 or step is None:
                continue
            if evidence.steps[step].action in {"assert_double_submit", "assert_single_submit"}:
                continue  # that check already reports its own failure through the spec oracle
            path = url_path(first_url[key])
            findings.append(make_finding(
                execution, oracle_id=self.oracle_id,
                normalized_signal=f"duplicate-requests {method} {endpoint}",
                step_index=step,
                expected="One user action must send a mutation once; a double click must not duplicate it.",
                actual=f"One {evidence.steps[step].action.replace('_', ' ')} sent {method} {path} {count} times.",
                affected_path=path,
                confidence=0.9,
            ))
        return findings

    # ------------------------------------------------------------ out of order

    def _out_of_order(self, execution: Execution, evidence: Evidence) -> list[Finding]:
        groups: dict[str, list[tuple[int, object, object]]] = defaultdict(list)
        for index, event in enumerate(evidence.network):
            if (event.method.upper() != "GET" or not is_api_event(event) or event.response_seq is None
                    or event.status is None or event.status >= 400):
                continue
            payload = parse_json(event.response_body)
            if payload is not None:
                groups[url_path(event.url)].append((index, event, payload))

        screen = final_ui_text(evidence).casefold()
        findings: list[Finding] = []
        for path, rows in groups.items():
            if len(rows) < 2:
                continue
            last_index, last_event, last_payload = max(rows, key=lambda row: row[0])
            for index, event, payload in rows:
                # Stale only if an OLDER request's response arrived AFTER the newest request's.
                if index >= last_index or event.response_seq <= last_event.response_seq:
                    continue
                stale_only = strings(payload) - strings(last_payload)
                fresh_only = strings(last_payload) - strings(payload)
                shows_stale = any(marker.casefold() in screen for marker in stale_only)
                shows_fresh = any(marker.casefold() in screen for marker in fresh_only)
                if stale_only and fresh_only and shows_stale and not shows_fresh:
                    findings.append(make_finding(
                        execution, oracle_id=self.oracle_id,
                        normalized_signal=f"out-of-order GET {path}",
                        step_index=last_event.step_index,
                        expected="The page must show the response to the latest request, "
                                 "even when responses arrive out of order.",
                        actual=f"Responses to GET {path} arrived out of order and the page shows "
                               "the older response instead of the latest one.",
                        affected_path=path, confidence=0.75,
                    ))
                    break
        return findings


def _expects_failure(expected: str) -> bool:
    return bool(_NEGATIVE_EXPECTATION.search(expected or ""))
