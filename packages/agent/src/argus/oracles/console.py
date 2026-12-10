"""Console and failed-resource oracle with a narrow development-noise allowlist."""

from __future__ import annotations

import re

from argus_contracts.models import Finding

from .common import (
    Execution,
    is_ignored_resource,
    make_finding,
    normalize_endpoint,
    normalize_message,
)

_FRAMEWORK_ERROR = re.compile(
    r"\b(uncaught|uncaught exception|error boundary|react.*error|vue.*error|angular.*error|hydration failed)\b",
    re.IGNORECASE,
)
_NOISE = re.compile(
    r"(download the react devtools|resizeobserver loop limit exceeded|"
    r"third.party cookie will be blocked|was preloaded using link preload but not used|"
    r"net::err_aborted|net::err_internet_disconnected|"  # offline is set by the check itself
    r"^mixed content:)",  # reported once per origin by HeadersOracle
    re.IGNORECASE,
)


_DOCUMENT_4XX = re.compile(r"^Failed to load resource: the server responded with a status of 4\d\d\b", re.IGNORECASE)


# How each engine reports a request the browser itself cancelled (navigating away mid-load,
# an AbortController): not a failed load. Injected faults use ERR_FAILED and still count.
_CANCELLED = re.compile(r"ERR_ABORTED|NS_BINDING_ABORTED|cancelled", re.IGNORECASE)
_MIXED_CONTENT = "mixed-content"  # Chromium blocked an http:// load on an https page (HeadersOracle)


def _was_cancelled(failure: str | None) -> bool:
    return bool(failure) and bool(_CANCELLED.search(failure))


# Steps where a 4xx is a correct answer: a guessed URL, or bad input the app should refuse.
_EXPECTS_4XX = frozenset({"goto", "assert_input_rejected", "assert_empty_action_rejected",
                          "assert_inputs_kept", "assert_all_errors_shown",
                          "assert_offline_feedback", "assert_slow_submit",
                          "assert_stale_row_action", "assert_page_beyond_last",
                          "assert_missing_page_explained"})


def _is_typed_url_miss(evidence, step_index: int | None, message: str) -> bool:
    """A 4xx logged while a ``goto`` step opens a URL is that page's own status, not an app error.

    Tests open guessed URLs on purpose (e.g. probing /account while logged out). Whether
    that page should exist is judged by the step's own assertion; dead links are the
    broken-links check's job. Chrome logs the document 4xx as a console error, so skip it.
    The same holds for a request refused during a step that submits bad input on purpose.
    """
    return (step_index is not None and step_index < len(evidence.steps)
            and evidence.steps[step_index].action in _EXPECTS_4XX and bool(_DOCUMENT_4XX.search(message)))


# What each engine's fetch() rejects with when there is no network.
_FETCH_FAILED = re.compile(r"Failed to fetch|NetworkError when attempting to fetch|^(?:TypeError: )?Load failed$")


def _is_offline_by_design(evidence, step_index: int | None) -> bool:
    """A check that takes the browser offline expects its own requests to fail."""
    return (step_index is not None and step_index < len(evidence.steps)
            and evidence.steps[step_index].action == "assert_offline_feedback")


class ConsoleOracle:
    """Report uncaught/framework errors and failed non-telemetry resources."""

    oracle_id = "console-error"

    def evaluate(self, execution: Execution) -> list[Finding]:
        evidence = execution.result.evidence
        findings: list[Finding] = []
        seen: set[str] = set()
        for event in evidence.console:
            message = event.message.strip()
            if _NOISE.search(message):
                continue
            if _is_typed_url_miss(evidence, event.step_index, message):
                continue
            if _is_offline_by_design(evidence, event.step_index) and _FETCH_FAILED.search(message):
                continue
            if event.level != "error" and not (
                event.level == "warning" and _FRAMEWORK_ERROR.search(message)
            ):
                continue
            normalized = normalize_message(message)
            dedupe_key = f"{normalized}:{event.step_index}"
            if not normalized or dedupe_key in seen:
                continue
            seen.add(dedupe_key)
            findings.append(make_finding(
                execution,
                oracle_id=self.oracle_id,
                normalized_signal=normalized,
                step_index=event.step_index,
                expected=evidence.expected,
                actual=message,
            ))

        for event in evidence.network:
            if not event.failed or event.status is not None or is_ignored_resource(event.url):
                continue
            if _was_cancelled(event.failure) or event.failure == _MIXED_CONTENT:
                continue
            if _is_offline_by_design(evidence, event.step_index):
                continue
            endpoint = normalize_endpoint(event.url)
            normalized = f"failed resource load {event.method.upper()} {endpoint}"
            dedupe_key = f"{normalized}:{event.step_index}"
            if dedupe_key in seen:
                continue
            seen.add(dedupe_key)
            findings.append(make_finding(
                execution,
                oracle_id=self.oracle_id,
                normalized_signal=normalized,
                step_index=event.step_index,
                expected=evidence.expected,
                actual=f"Failed resource load: {event.method.upper()} {endpoint}.",
                affected_path=endpoint,
            ))
        return findings
