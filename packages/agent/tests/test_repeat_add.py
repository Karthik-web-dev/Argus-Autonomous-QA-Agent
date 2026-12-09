"""data-repeat-add: adding the same item twice lets the total-vs-lines rule see quantity bugs."""

from __future__ import annotations

import asyncio
from pathlib import Path

from argus.agents.explorer import explore
from argus.agents.tester import execute_case
from argus.browser.session import BrowserSessionFactory
from argus.oracles import Execution, evaluate
from argus.spec.playbook import generate
from argus_contracts.artifacts import RunArtifactLayout
from argus_contracts.models import ElementCatalogEntry, Spec, TestResult
from test_b06_integration import demo_app

SPEC = Spec(description="test the website")


def _button(element_id: str, name: str) -> ElementCatalogEntry:
    return ElementCatalogEntry(id=element_id, role="button", name=name,
                               semantic_locator=f'role=button[name="{name}"]', visible=True, enabled=True,
                               in_viewport=True, state={})


def _repeat_cases(catalog):
    return [case for case in generate(SPEC, catalog) if case.id.startswith("playbook-data-repeat-add-")]


def test_one_case_for_add_buttons_and_none_for_other_adds():
    catalog = [_button("a", "Add Oat Milk to basket"), _button("b", "Add Sourdough Loaf to basket"),
               _button("c", "Add comment"), _button("d", "Save basket for later")]
    [case] = _repeat_cases(catalog)
    clicks = [step for step in case.steps if step.action == "click"]
    assert len(clicks) == 2 and clicks[0].locator == clicks[1].locator
    assert not _repeat_cases([_button("c", "Add comment"), _button("x", "Address book")])


def _run(url: str, tmp_path: Path):
    layout = RunArtifactLayout(tmp_path / "runs", "run-repeat-add").initialize()

    async def scenario():
        async with BrowserSessionFactory(artifact_dir=layout.artifacts_dir) as factory:
            session, _ = await factory.new_context("chromium", artifact_id="catalog")
            await session.page.goto(url)
            _, catalog = await explore(session.page)
            await session.close()
            [case] = _repeat_cases(catalog)
            context, _ = await factory.new_context("chromium", artifact_id="case-repeat-add")
            try:
                verdict, evidence, duration = await execute_case(context, case, layout, initial_url=url)
            finally:
                await context.close()
            result = TestResult(test_id=case.id, verdict=verdict, evidence=evidence, duration_ms=duration)
            return evaluate(Execution(test_case=case, result=result, target_url=url))

    return asyncio.run(asyncio.wait_for(scenario(), timeout=120))


def test_sh02_total_ignoring_quantity_is_found(tmp_path):
    with demo_app("demo-shop", "SH-02") as url:
        findings = _run(url, tmp_path)
    assert any("line items" in finding.actual for finding in findings)


def test_clean_shop_gives_no_total_finding(tmp_path):
    with demo_app("demo-shop", "none") as url:
        findings = _run(url, tmp_path)
    assert not any("line items" in finding.actual for finding in findings)
