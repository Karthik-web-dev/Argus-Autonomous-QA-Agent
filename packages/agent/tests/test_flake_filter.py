from __future__ import annotations

import importlib.util
import json
import threading
from dataclasses import replace
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest
from argus.config import settings
from argus.reporter.flake_filter import (
    AttemptOutcome,
    FlakeCheckResult,
    check_case_stability,
    filter_exported_tests,
    measure_flake_rate,
)
from argus.supervisor.live_components import LiveExporter
from argus_contracts.models import Evidence, Spec, SpecClaim, Step, TestCase, TestResult

REPO_ROOT = Path(__file__).resolve().parents[3]


def _case(case_id: str, *, with_placeholder: bool = False) -> TestCase:
    steps = [Step(action="goto", value="/")]
    if with_placeholder:
        steps.append(Step(action="fill", locator='role=textbox[name="Email"]', value="{{email}}"))
    steps.append(Step(action="assert", value="Ready"))
    return TestCase(
        id=case_id,
        journey=f"Journey {case_id}",
        description=f"Verify {case_id}",
        claim_ids=["claim-stable"],
        steps=steps,
        expected="Ready is visible",
    )


def test_injected_flaky_test_is_quarantined_with_readable_reason_and_fresh_data(tmp_path: Path):
    spec = Spec(
        description="Sample app",
        claims=[SpecClaim(id="claim-stable", statement="Stable journeys pass 5/5.", journey_ids=["tc-stable"])],
    )
    stable = _case("tc-stable", with_placeholder=True)
    flaky = _case("tc-flaky")
    seen_emails: list[str] = []

    def runner(case: TestCase, attempt: int) -> AttemptOutcome | TestResult:
        if case.id == "tc-stable":
            seen_emails.append(case.steps[1].value or "")
            return AttemptOutcome(attempt=attempt, passed=True, verdict="PASS")
        # Flaky test fails on attempt 3 of 5
        if attempt == 3:
            return TestResult(
                test_id=case.id,
                verdict="FAIL",
                duration_ms=120,
                evidence=Evidence(
                    steps=case.steps,
                    expected=case.expected,
                    actual="Expected text 'Ready' was not visible within 5000 ms.",
                ),
            )
        return AttemptOutcome(attempt=attempt, passed=True, verdict="PASS")

    summary = filter_exported_tests(
        [stable, flaky],
        tmp_path,
        target_url="http://localhost:3101",
        spec=spec,
        attempts=5,
        runner=runner,
    )

    assert len(seen_emails) == 5
    assert len(set(seen_emails)) == 5
    assert all(email.startswith("argus+") and email.endswith("@example.test") for email in seen_emails)

    assert [path.name for path in summary.exported_paths] == ["tc-stable.spec.ts"]
    assert (tmp_path / "tests" / "generated" / "tc-stable.spec.ts").is_file()
    assert not (tmp_path / "tests" / "generated" / "tc-flaky.spec.ts").exists()

    assert [path.name for path in summary.quarantined_paths] == ["tc-flaky.spec.ts"]
    quarantined_spec = (tmp_path / "tests" / "quarantine" / "tc-flaky.spec.ts").read_text(encoding="utf-8")
    reason_text = (tmp_path / "tests" / "quarantine" / "tc-flaky.reason.txt").read_text(encoding="utf-8")
    assert "QUARANTINED BY ARGUS FLAKE FILTER" in quarantined_spec
    assert "4/5 passed" in reason_text
    assert "run 3: FAIL" in reason_text
    assert "Expected text 'Ready' was not visible" in reason_text


def test_flake_rate_over_twenty_runs_is_reported_in_metrics_json(tmp_path: Path):
    stable = _case("tc-clean")
    flaky = _case("tc-intermittent")

    def runner(case: TestCase, attempt: int) -> bool:
        return not (case.id == "tc-intermittent" and attempt in {4, 9, 14, 19})

    metrics_file = tmp_path / "metrics.json"
    metrics_file.write_text(json.dumps({"existing_metric": 42}) + "\n", encoding="utf-8")

    summary = filter_exported_tests(
        [stable, flaky],
        tmp_path,
        target_url="http://localhost:3101",
        attempts=5,
        measure_runs=20,
        runner=runner,
        metrics_path=metrics_file,
    )

    assert summary.metrics_path == metrics_file
    assert summary.flake_report is not None
    assert summary.flake_report.runs_per_test == 20
    assert summary.flake_report.total_runs == 40
    assert summary.flake_report.total_failures == 4
    assert summary.flake_report.flake_rate == 0.1
    assert summary.flake_report.flaky_test_rate == 0.5

    loaded = json.loads(metrics_file.read_text(encoding="utf-8"))
    assert loaded["existing_metric"] == 42
    assert loaded["runs_per_test"] == 20
    assert loaded["total_runs"] == 40
    assert loaded["total_failures"] == 4
    assert loaded["flake_rate"] == 0.1
    assert loaded["flaky_test_rate"] == 0.5
    assert loaded["stable_tests"] == 1
    assert loaded["flaky_tests"] == 1
    assert loaded["quarantined_tests"] == ["tc-intermittent"]
    assert loaded["per_test"]["tc-intermittent"]["failures"] == 4
    assert loaded["per_test"]["tc-intermittent"]["flake_rate"] == 0.2


def test_flake_filter_validation_errors():
    case = _case("tc-val")
    with pytest.raises(ValueError, match="attempts"):
        check_case_stability(case, attempts=0, runner=lambda _c, _a: True)
    with pytest.raises(ValueError, match="target_url"):
        check_case_stability(case, attempts=5)
    with pytest.raises(ValueError, match="runs"):
        measure_flake_rate([case], runs=0, runner=lambda _c, _a: True)


def test_flake_filter_runs_real_browser_against_clean_demo_shop(tmp_path: Path):
    demo_shop_path = REPO_ROOT / "apps" / "demo-shop" / "app.py"
    spec_loader = importlib.util.spec_from_file_location("demo_shop_b09", demo_shop_path)
    assert spec_loader is not None and spec_loader.loader is not None
    demo_shop = importlib.util.module_from_spec(spec_loader)
    spec_loader.loader.exec_module(demo_shop)

    demo_shop.BUGS = demo_shop.BugRegistry("none")
    demo_shop.reset_state()

    server = ThreadingHTTPServer(("127.0.0.1", 0), demo_shop.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_port}"

    try:
        case = TestCase(
            id="tc-pantry-basket",
            journey="Add Oat Milk",
            description="Add Oat Milk twice on clean Pantry",
            steps=[
                Step(action="click", locator='role=button[name="Add Oat Milk to basket"]'),
                Step(action="click", locator='role=button[name="Add Oat Milk to basket"]'),
                Step(action="assert", value="Total: $9.00"),
            ],
            expected="Total: $9.00",
        )
        summary = filter_exported_tests(
            [case],
            tmp_path,
            target_url=base_url,
            attempts=5,
        )
        assert summary.checks[0].stable is True
        assert summary.checks[0].passes == 5
        assert [path.name for path in summary.exported_paths] == ["tc-pantry-basket.spec.ts"]
        assert summary.quarantined_paths == ()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def _fake_check(cases, **kwargs):
    assert kwargs["attempts"] == 3
    results = []
    for case in cases:
        flaky = case.id == "tc-flaky"
        results.append(FlakeCheckResult(
            test_id=case.id,
            attempts=3,
            passes=2 if flaky else 3,
            failures=1 if flaky else 0,
            stable=not flaky,
            quarantine_reason=f"Test '{case.id}' failed stability check (2/3 passed)." if flaky else "",
        ))
    return results


def test_live_exporter_flake_filter_is_opt_in_and_quarantines_unstable_journeys(tmp_path, monkeypatch):
    calls = []

    async def fake_check(cases, **kwargs):
        calls.append(kwargs["attempts"])
        return _fake_check(cases, **kwargs)

    monkeypatch.setattr("argus.reporter.flake_filter.check_cases_stability_async", fake_check)
    cases = [_case("tc-stable"), _case("tc-flaky")]

    # Off by default: every journey is exported and nothing is re-run.
    monkeypatch.setattr("argus.config.settings", replace(settings, flake_filter_enabled=False))
    off = LiveExporter("http://127.0.0.1:3100").export(cases, tmp_path / "off" / "tests")
    assert sorted(path.name for path in off) == ["tc-flaky.spec.ts", "tc-stable.spec.ts"]
    assert calls == []

    # On: ARGUS_FLAKE_ATTEMPTS runs each; the unstable journey is quarantined, not exported.
    monkeypatch.setattr("argus.config.settings", replace(settings, flake_filter_enabled=True, flake_attempts=3))
    root = tmp_path / "on"
    on = LiveExporter("http://127.0.0.1:3100").export(cases, root / "tests")
    assert calls == [3]
    assert [path.name for path in on] == ["tc-stable.spec.ts"]
    quarantine = root / "tests" / "quarantine"
    assert (quarantine / "tc-flaky.spec.ts").is_file()
    assert (quarantine / "tc-flaky.reason.txt").read_text(encoding="utf-8").startswith("Test 'tc-flaky'")
    metrics = json.loads((root / "metrics.json").read_text(encoding="utf-8"))
    assert metrics["runs_per_test"] == 3
    assert metrics["quarantined_tests"] == ["tc-flaky"]
    assert metrics["flaky_tests"] == 1 and metrics["stable_tests"] == 1
    # The generated config must never run quarantined tests.
    assert "testIgnore: '**/quarantine/**'" in (root / "playwright.config.ts").read_text(encoding="utf-8")


def test_a_crashing_attempt_marks_the_test_unstable_instead_of_aborting():
    def crashing_runner(_case, attempt):
        if attempt == 2:
            raise RuntimeError("browser crashed")
        return True

    result = check_case_stability(_case("tc-crash"), attempts=3, runner=crashing_runner)
    assert result.stable is False
    assert result.passes == 2 and result.failures == 1
    assert "browser crashed" in result.quarantine_reason
