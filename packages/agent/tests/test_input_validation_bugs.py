"""Bug-02: each input-validation class has a planted bug its check catches, and the clean
build of the same app gives no finding for that check."""

from __future__ import annotations

import asyncio
import re
from pathlib import Path

import pytest
from argus.agents.explorer import explore
from argus.agents.tester import execute_case
from argus.browser.session import BrowserSessionFactory
from argus.oracles import Execution, evaluate
from argus.spec.playbook import generate
from argus_contracts.artifacts import RunArtifactLayout
from argus_contracts.models import Finding, Spec, TestCase, TestResult
from test_b06_integration import demo_app

SPEC = Spec(description="test the website")


def run_check(app: str, flags: str, check_id: str, tmp_path: Path) -> list[tuple[str, str, list[Finding]]]:
    """Explore the app, run every case of one playbook check, return (case, verdict, findings)."""
    layout = RunArtifactLayout(tmp_path / "runs", f"run-{check_id}").initialize()

    async def scenario():
        async with BrowserSessionFactory(artifact_dir=layout.artifacts_dir) as factory:
            session, _ = await factory.new_context("chromium", artifact_id="catalog")
            await session.page.goto(url)
            _, catalog = await explore(session.page)
            await session.close()
            cases = [case for case in generate(SPEC, catalog)
                     if re.fullmatch(rf"playbook-{re.escape(check_id)}-element-.+", case.id)]

            async def one(case: TestCase):
                context, _ = await factory.new_context(
                    "chromium", artifact_id="case-" + re.sub(r"[^A-Za-z0-9._-]", "_", case.id)[:80])
                try:
                    verdict, evidence, duration = await execute_case(context, case, layout, initial_url=url)
                finally:
                    await context.close()
                result = TestResult(test_id=case.id, verdict=verdict, evidence=evidence, duration_ms=duration)
                return case.id, verdict, evaluate(Execution(test_case=case, result=result, target_url=url))

            return [await one(case) for case in cases]

    with demo_app(app, flags) as url:
        return asyncio.run(asyncio.wait_for(scenario(), timeout=180))


# (class, check, app, planted flag, the field the bug sits in)
CASES = [
    ("bad-number-accepted", "form-negative-number", "demo-shop", "SH-13", "Quantity"),
    ("bad-number-accepted", "form-decimal-integer", "demo-shop", "SH-13", "Quantity"),
    ("invalid-email-accepted", "form-invalid-email", "demo-shop", "SH-14", "Email for weekly deals"),
    ("whitespace-only-accepted", "form-whitespace-only", "demo-helpdesk", "HD-12", "Subject"),
    ("unicode-corrupted", "form-unicode", "demo-shop", "SH-15", "Full name"),
    ("rtl-text-broken", "form-rtl-text", "demo-helpdesk", "HD-13", "Subject"),
]


@pytest.mark.parametrize("bug_class, check_id, app, flag, field", CASES)
def test_planted_bug_is_caught(bug_class, check_id, app, flag, field, tmp_path):
    results = run_check(app, flag, check_id, tmp_path)
    failed = [(case_id, findings) for case_id, verdict, findings in results if verdict == "FAIL"]
    assert failed, f"{check_id} did not fail on {flag}: {[(c, v) for c, v, _ in results]}"
    assert any(findings for _, findings in failed), "the failing case must produce a finding"


@pytest.mark.parametrize("bug_class, check_id, app, flag, field", CASES)
def test_clean_build_gives_no_finding(bug_class, check_id, app, flag, field, tmp_path):
    results = run_check(app, "none", check_id, tmp_path)
    assert results, f"{check_id} generated no case on the clean {app}"
    noisy = [(case_id, verdict, [f.actual for f in findings])
             for case_id, verdict, findings in results if verdict == "FAIL" or findings]
    assert noisy == []


def test_sql_payload_breaks_shop_search_only_when_planted(tmp_path):
    """Injection payload breaks the form: SH-11 (from Bug-01) is the planted bug for this class."""
    planted = run_check("demo-shop", "SH-11", "form-sql-payload", tmp_path / "bug")
    assert any(f.oracle_id == "http-status" and "500" in f.actual
               for _, _, findings in planted for f in findings)
    clean = run_check("demo-shop", "none", "form-sql-payload", tmp_path / "clean")
    assert not any(f.oracle_id == "http-status" for _, _, findings in clean for f in findings)
