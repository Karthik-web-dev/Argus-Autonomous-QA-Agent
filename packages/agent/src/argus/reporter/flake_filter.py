"""Stability gate for exported Playwright tests and flake-rate reporting."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import re
import subprocess
import tempfile
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from argus_contracts.artifacts import RunArtifactLayout
from argus_contracts.models import Spec, TestCase, TestResult

from argus.cancellation import RunCancelled
from argus.reporter.playwright_export import (
    _write_lf,
    export_test,
    playwright_codegen,
    safe_test_filename,
)
from argus.spec.data_factory import TestDataFactory

logger = logging.getLogger(__name__)

DEFAULT_STABILITY_ATTEMPTS = 5
DEFAULT_FLAKE_RATE_RUNS = 20


@dataclass(frozen=True)
class AttemptOutcome:
    """Result of a single candidate test execution with fresh data."""

    attempt: int
    passed: bool
    verdict: Literal["PASS", "FAIL", "INCONCLUSIVE"] = "PASS"
    reason: str = ""
    duration_ms: int = 0


CaseRunner = Callable[
    [TestCase, int],
    AttemptOutcome | TestResult | bool | Awaitable[AttemptOutcome | TestResult | bool],
]


@dataclass(frozen=True)
class FlakeCheckResult:
    """Stability verdict for one candidate test over ``attempts`` runs."""

    test_id: str
    attempts: int
    passes: int
    failures: int
    stable: bool
    quarantine_reason: str = ""
    outcomes: tuple[AttemptOutcome, ...] = field(default_factory=tuple)

    @property
    def flake_rate(self) -> float:
        return round(self.failures / self.attempts, 4) if self.attempts else 0.0


@dataclass(frozen=True)
class FlakeRateReport:
    """Aggregated flake-rate measurements across candidate tests."""

    runs_per_test: int
    total_runs: int
    total_failures: int
    flake_rate: float
    flaky_test_rate: float
    stable_tests: int
    flaky_tests: int
    failing_tests: int
    per_test: tuple[FlakeCheckResult, ...] = field(default_factory=tuple)

    def to_metrics_dict(self, *, quarantined_ids: Sequence[str] = ()) -> dict[str, Any]:
        return {
            "runs_per_test": self.runs_per_test,
            "total_runs": self.total_runs,
            "total_failures": self.total_failures,
            "flake_rate": self.flake_rate,
            "flaky_test_rate": self.flaky_test_rate,
            "stable_tests": self.stable_tests,
            "flaky_tests": self.flaky_tests,
            "failing_tests": self.failing_tests,
            "quarantined_tests": list(quarantined_ids),
            "per_test": {
                item.test_id: {
                    "runs": item.attempts,
                    "passes": item.passes,
                    "failures": item.failures,
                    "flake_rate": item.flake_rate,
                    "stable": item.stable,
                    "reason": item.quarantine_reason,
                }
                for item in self.per_test
            },
        }


@dataclass(frozen=True)
class FlakeFilterSummary:
    """Outputs produced by filtering candidate tests before export."""

    exported_paths: tuple[Path, ...]
    quarantined_paths: tuple[Path, ...]
    reason_paths: tuple[Path, ...]
    checks: tuple[FlakeCheckResult, ...]
    flake_report: FlakeRateReport | None = None
    metrics_path: Path | None = None


def _coerce_outcome(raw: AttemptOutcome | TestResult | bool, attempt: int) -> AttemptOutcome:
    if isinstance(raw, AttemptOutcome):
        return raw
    if isinstance(raw, TestResult):
        passed = raw.verdict == "PASS"
        reason = "" if passed else (raw.evidence.actual or f"Test finished with verdict {raw.verdict}.")
        return AttemptOutcome(
            attempt=attempt,
            passed=passed,
            verdict=raw.verdict,
            reason=reason,
            duration_ms=raw.duration_ms,
        )
    if isinstance(raw, bool):
        return AttemptOutcome(
            attempt=attempt,
            passed=raw,
            verdict="PASS" if raw else "FAIL",
            reason="" if raw else f"Attempt {attempt} returned False.",
        )
    raise TypeError(f"Unsupported runner outcome: {raw!r}")


def _short(text: str, limit: int = 160) -> str:
    collapsed = re.sub(r"\s+", " ", text).strip()
    return collapsed if len(collapsed) <= limit else collapsed[: limit - 1] + "…"


def _format_quarantine_reason(
    test_id: str,
    attempts: int,
    outcomes: Sequence[AttemptOutcome],
) -> str:
    failed = [item for item in outcomes if not item.passed]
    passes = attempts - len(failed)
    details = "; ".join(
        f"run {item.attempt}: {item.verdict}" + (f" ({_short(item.reason)})" if item.reason else "")
        for item in failed
    )
    return (
        f"Test '{test_id}' failed stability check against clean build "
        f"({passes}/{attempts} passed). Failures: {details}."
    )


def _quarantine_header(reason: str) -> str:
    safe = reason.replace("*/", "* /")
    return (
        "/**\n"
        " * QUARANTINED BY ARGUS FLAKE FILTER\n"
        f" * Reason: {safe}\n"
        " */\n"
    )


async def _run_attempt(
    browser_factory: Any,
    layout: RunArtifactLayout,
    case: TestCase,
    attempt: int,
    *,
    target_url: str,
    browser_type: str,
    data_factory: TestDataFactory,
) -> AttemptOutcome:
    from argus.agents.tester import execute_case

    session, _ = await browser_factory.new_context(
        browser_type,  # type: ignore[arg-type]
        artifact_id=f"{safe_test_filename(case.id)[:60]}-attempt-{attempt:03d}",
    )
    try:
        verdict, evidence, duration = await execute_case(
            session,
            case,
            layout,
            initial_url=target_url,
            data_factory=data_factory,
        )
    finally:
        await session.close()
    passed = verdict == "PASS"
    reason = "" if passed else (evidence.actual or f"Execution finished with verdict {verdict}.")
    return AttemptOutcome(
        attempt=attempt,
        passed=passed,
        verdict=verdict,  # type: ignore[arg-type]
        reason=reason,
        duration_ms=duration,
    )


async def _default_browser_runner(
    case: TestCase,
    attempt: int,
    *,
    target_url: str,
    browser_type: str = "chromium",
    data_factory: TestDataFactory | None = None,
    browser_factory: Any = None,
    layout: RunArtifactLayout | None = None,
) -> AttemptOutcome:
    """Execute one candidate case in a fresh browser context with fresh data.

    Pass ``browser_factory`` and ``layout`` to reuse one browser across attempts;
    otherwise a throwaway browser is launched for this attempt.
    """
    from argus.browser.session import BrowserSessionFactory

    factory = data_factory or TestDataFactory()
    if browser_factory is not None and layout is not None:
        return await _run_attempt(browser_factory, layout, case, attempt, target_url=target_url,
                                  browser_type=browser_type, data_factory=factory)
    with tempfile.TemporaryDirectory(prefix="argus-flake-") as temp_dir:
        temp_layout = RunArtifactLayout(Path(temp_dir) / "runs", f"flake-{attempt:03d}").initialize()
        async with BrowserSessionFactory(artifact_dir=temp_layout.artifacts_dir) as owned_factory:
            return await _run_attempt(owned_factory, temp_layout, case, attempt, target_url=target_url,
                                      browser_type=browser_type, data_factory=factory)


def run_playwright_spec(
    spec_path: Path,
    *,
    base_url: str,
    cwd: Path | None = None,
    npx_command: str = "npx",
) -> AttemptOutcome:
    """Run a standalone exported ``.spec.ts`` once via ``npx playwright test``."""
    work_dir = cwd or spec_path.parent
    result = subprocess.run(
        [npx_command, "playwright", "test", str(spec_path)],
        cwd=work_dir,
        env={"BASE_URL": base_url, **dict(__import__("os").environ)},
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode == 0:
        return AttemptOutcome(attempt=1, passed=True, verdict="PASS")
    detail = (result.stderr or result.stdout or f"exit code {result.returncode}").strip().splitlines()
    summary = detail[-1] if detail else f"exit code {result.returncode}"
    return AttemptOutcome(attempt=1, passed=False, verdict="FAIL", reason=summary[:300])


async def check_case_stability_async(
    case: TestCase,
    *,
    attempts: int = DEFAULT_STABILITY_ATTEMPTS,
    runner: CaseRunner | None = None,
    target_url: str | None = None,
    browser_type: str = "chromium",
    data_factory: TestDataFactory | None = None,
    browser_factory: Any = None,
    layout: RunArtifactLayout | None = None,
    cancel_check: Callable[[], None] | None = None,
) -> FlakeCheckResult:
    """Run a candidate ``TestCase`` ``attempts`` times with fresh data and evaluate stability."""
    if attempts < 1:
        raise ValueError("attempts must be at least 1")
    if runner is None and not target_url:
        raise ValueError("target_url is required when runner is omitted")

    factory = data_factory or TestDataFactory()
    outcomes: list[AttemptOutcome] = []
    for attempt in range(1, attempts + 1):
        if cancel_check is not None:
            cancel_check()  # raises RunCancelled so a stopped run ends promptly
        try:
            if runner is not None:
                prepared_case = factory.prepare(case).test_case
                raw = runner(prepared_case, attempt)
                if inspect.isawaitable(raw):
                    raw = await raw
                outcome = _coerce_outcome(raw, attempt)
            else:
                assert target_url is not None
                outcome = await _default_browser_runner(
                    case,
                    attempt,
                    target_url=target_url,
                    browser_type=browser_type,
                    data_factory=factory,
                    browser_factory=browser_factory,
                    layout=layout,
                )
        except RunCancelled:
            raise
        except Exception as exc:  # noqa: BLE001 - a crashed attempt marks the test unstable, not the export failed
            outcome = AttemptOutcome(attempt=attempt, passed=False, verdict="FAIL",
                                     reason=f"{type(exc).__name__}: {exc}")
        outcomes.append(outcome)

    passes = sum(item.passed for item in outcomes)
    failures = attempts - passes
    stable = failures == 0
    reason = "" if stable else _format_quarantine_reason(case.id, attempts, outcomes)
    return FlakeCheckResult(
        test_id=case.id,
        attempts=attempts,
        passes=passes,
        failures=failures,
        stable=stable,
        quarantine_reason=reason,
        outcomes=tuple(outcomes),
    )


async def check_cases_stability_async(
    cases: Sequence[TestCase],
    *,
    attempts: int = DEFAULT_STABILITY_ATTEMPTS,
    target_url: str,
    concurrency: int = 4,
    browser_type: str = "chromium",
    data_factory: TestDataFactory | None = None,
    run_id: str = "flake",
    cancel_check: Callable[[], None] | None = None,
) -> list[FlakeCheckResult]:
    """Check many candidates at once: one shared browser, ``concurrency`` cases in parallel.

    Results are returned in the order of ``cases``. ``run_id`` names the throwaway
    layout so a cancel flag raised for that run is honoured by ``cancel_check``.
    """
    from argus.browser.session import BrowserSessionFactory

    semaphore = asyncio.Semaphore(max(1, concurrency))
    with tempfile.TemporaryDirectory(prefix="argus-flake-") as temp_dir:
        layout = RunArtifactLayout(Path(temp_dir) / "runs", run_id).initialize()
        async with BrowserSessionFactory(artifact_dir=layout.artifacts_dir) as browser_factory:

            async def check(case: TestCase) -> FlakeCheckResult:
                async with semaphore:
                    return await check_case_stability_async(
                        case,
                        attempts=attempts,
                        target_url=target_url,
                        browser_type=browser_type,
                        data_factory=data_factory,
                        browser_factory=browser_factory,
                        layout=layout,
                        cancel_check=cancel_check,
                    )

            return list(await asyncio.gather(*(check(case) for case in cases)))


def summarize_checks(results: Sequence[FlakeCheckResult], *, runs: int) -> FlakeRateReport:
    """Aggregate per-test stability checks into one flake-rate report."""
    total_runs = sum(item.attempts for item in results)
    total_failures = sum(item.failures for item in results)
    return FlakeRateReport(
        runs_per_test=runs,
        total_runs=total_runs,
        total_failures=total_failures,
        flake_rate=round(total_failures / total_runs, 4) if total_runs else 0.0,
        flaky_test_rate=(
            round(sum(0 < item.passes < item.attempts for item in results) / len(results), 4)
            if results else 0.0
        ),
        stable_tests=sum(item.passes == item.attempts for item in results),
        flaky_tests=sum(0 < item.passes < item.attempts for item in results),
        failing_tests=sum(item.passes == 0 for item in results),
        per_test=tuple(results),
    )


def check_case_stability(
    case: TestCase,
    *,
    attempts: int = DEFAULT_STABILITY_ATTEMPTS,
    runner: CaseRunner | None = None,
    target_url: str | None = None,
    browser_type: str = "chromium",
    data_factory: TestDataFactory | None = None,
) -> FlakeCheckResult:
    """Synchronous wrapper around :func:`check_case_stability_async`."""
    return asyncio.run(
        check_case_stability_async(
            case,
            attempts=attempts,
            runner=runner,
            target_url=target_url,
            browser_type=browser_type,
            data_factory=data_factory,
        )
    )


def quarantine_test(
    case: TestCase,
    quarantine_dir: Path,
    reason: str,
    *,
    base_url: str | None = None,
    spec: Spec | None = None,
) -> tuple[Path, Path]:
    """Write a quarantined ``.spec.ts`` and a readable ``.reason.txt`` file."""
    stem = safe_test_filename(case.id)
    code = playwright_codegen(
        case.steps,
        mode="pass",
        title=case.description or case.journey,
        test_id=case.id,
        journey=case.journey,
        base_url=base_url,
        spec=spec,
        claim_ids=case.claim_ids,
        expected=case.expected,
    )
    spec_path = _write_lf(quarantine_dir / f"{stem}.spec.ts", _quarantine_header(reason) + code)
    reason_path = _write_lf(quarantine_dir / f"{stem}.reason.txt", reason.rstrip() + "\n")
    return spec_path, reason_path


async def measure_flake_rate_async(
    test_cases: Sequence[TestCase],
    *,
    runs: int = DEFAULT_FLAKE_RATE_RUNS,
    runner: CaseRunner | None = None,
    target_url: str | None = None,
    browser_type: str = "chromium",
    data_factory: TestDataFactory | None = None,
) -> FlakeRateReport:
    """Measure flake rate across ``runs`` executions per candidate test."""
    if runs < 1:
        raise ValueError("runs must be at least 1")

    results: list[FlakeCheckResult] = []
    for case in test_cases:
        results.append(
            await check_case_stability_async(
                case,
                attempts=runs,
                runner=runner,
                target_url=target_url,
                browser_type=browser_type,
                data_factory=data_factory,
            )
        )

    return summarize_checks(results, runs=runs)


def measure_flake_rate(
    test_cases: Sequence[TestCase],
    *,
    runs: int = DEFAULT_FLAKE_RATE_RUNS,
    runner: CaseRunner | None = None,
    target_url: str | None = None,
    browser_type: str = "chromium",
    data_factory: TestDataFactory | None = None,
) -> FlakeRateReport:
    """Synchronous wrapper around :func:`measure_flake_rate_async`."""
    return asyncio.run(
        measure_flake_rate_async(
            test_cases,
            runs=runs,
            runner=runner,
            target_url=target_url,
            browser_type=browser_type,
            data_factory=data_factory,
        )
    )


def write_flake_metrics(
    metrics_path: Path,
    report: FlakeRateReport,
    *,
    quarantined_ids: Sequence[str] = (),
) -> Path:
    """Write or update ``metrics.json`` with the measured flake-rate payload."""
    existing: dict[str, Any] = {}
    if metrics_path.is_file():
        loaded = json.loads(metrics_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            existing = loaded
    payload = report.to_metrics_dict(quarantined_ids=quarantined_ids)
    existing.update(payload)
    return _write_lf(metrics_path, json.dumps(existing, indent=2, ensure_ascii=False) + "\n")


async def filter_exported_tests_async(
    test_cases: Sequence[TestCase],
    output_dir: Path,
    *,
    target_url: str | None = None,
    spec: Spec | None = None,
    attempts: int = DEFAULT_STABILITY_ATTEMPTS,
    measure_runs: int | None = None,
    runner: CaseRunner | None = None,
    metrics_path: Path | None = None,
    browser_type: str = "chromium",
    data_factory: TestDataFactory | None = None,
) -> FlakeFilterSummary:
    """Run each candidate ``attempts`` times, exporting stable tests and quarantining flakes."""
    generated_dir = output_dir / "tests" / "generated"
    quarantine_dir = output_dir / "tests" / "quarantine"
    generated_dir.mkdir(parents=True, exist_ok=True)
    quarantine_dir.mkdir(parents=True, exist_ok=True)

    exported: list[Path] = []
    quarantined: list[Path] = []
    reasons: list[Path] = []
    checks: list[FlakeCheckResult] = []

    for case in test_cases:
        check = await check_case_stability_async(
            case,
            attempts=attempts,
            runner=runner,
            target_url=target_url,
            browser_type=browser_type,
            data_factory=data_factory,
        )
        checks.append(check)
        if check.stable:
            stem = safe_test_filename(case.id)
            exported.append(
                export_test(
                    case,
                    generated_dir / f"{stem}.spec.ts",
                    base_url=target_url,
                    mode="pass",
                    spec=spec,
                )
            )
        else:
            spec_path, reason_path = quarantine_test(
                case,
                quarantine_dir,
                check.quarantine_reason,
                base_url=target_url,
                spec=spec,
            )
            quarantined.append(spec_path)
            reasons.append(reason_path)

    flake_report: FlakeRateReport | None = None
    written_metrics: Path | None = None
    if measure_runs is not None or metrics_path is not None:
        runs = measure_runs if measure_runs is not None else DEFAULT_FLAKE_RATE_RUNS
        flake_report = await measure_flake_rate_async(
            test_cases,
            runs=runs,
            runner=runner,
            target_url=target_url,
            browser_type=browser_type,
            data_factory=data_factory,
        )
        target_metrics = metrics_path or (output_dir / "metrics.json")
        written_metrics = write_flake_metrics(
            target_metrics,
            flake_report,
            quarantined_ids=[item.test_id for item in checks if not item.stable],
        )

    return FlakeFilterSummary(
        exported_paths=tuple(exported),
        quarantined_paths=tuple(quarantined),
        reason_paths=tuple(reasons),
        checks=tuple(checks),
        flake_report=flake_report,
        metrics_path=written_metrics,
    )


def filter_exported_tests(
    test_cases: Sequence[TestCase],
    output_dir: Path,
    *,
    target_url: str | None = None,
    spec: Spec | None = None,
    attempts: int = DEFAULT_STABILITY_ATTEMPTS,
    measure_runs: int | None = None,
    runner: CaseRunner | None = None,
    metrics_path: Path | None = None,
    browser_type: str = "chromium",
    data_factory: TestDataFactory | None = None,
) -> FlakeFilterSummary:
    """Synchronous wrapper around :func:`filter_exported_tests_async`."""
    return asyncio.run(
        filter_exported_tests_async(
            test_cases,
            output_dir,
            target_url=target_url,
            spec=spec,
            attempts=attempts,
            measure_runs=measure_runs,
            runner=runner,
            metrics_path=metrics_path,
            browser_type=browser_type,
            data_factory=data_factory,
        )
    )
