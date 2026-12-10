"""B-06 end to end: real browser, real recorder, the demo apps' planted network bugs (PR-04).

Each planted bug is paired with a clean control running the very same steps, and a
sweep of generated playbook cases proves the clean builds yield no findings from
the new oracles.
"""

from __future__ import annotations

import asyncio
import importlib.util
import re
import threading
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from http.server import ThreadingHTTPServer
from pathlib import Path

from argus.agents.explorer import explore
from argus.agents.tester import execute_case
from argus.browser.session import BrowserSessionFactory
from argus.oracles import Execution, evaluate
from argus.oracles.headers import RULE_IDS as HEADER_RULE_IDS
from argus.perception.faults import delay_responses, stale_responses
from argus.supervisor.live_components import LivePlaybook
from argus_contracts.artifacts import RunArtifactLayout
from argus_contracts.models import Finding, Spec, Step, TestCase, TestResult

REPO_ROOT = Path(__file__).resolve().parents[3]
ThreadingHTTPServer.request_queue_size = 128  # the tester opens several contexts at once
NEW_ORACLES = {"correlation", "invariant", *HEADER_RULE_IDS}


@contextmanager
def demo_app(name: str, flags: str, *, https: bool = False) -> Iterator[str]:
    """Run a demo app with exactly the given bug flags ("none" = the clean build)."""
    loader = importlib.util.spec_from_file_location(f"b06_{name.replace('-', '_')}_{flags}", REPO_ROOT / "apps" / name / "app.py")
    assert loader is not None and loader.loader is not None
    module = importlib.util.module_from_spec(loader)
    loader.loader.exec_module(module)
    module.BUGS = module.BugRegistry(flags)
    module.reset_state()
    server = ThreadingHTTPServer(("127.0.0.1", 0), module.Handler)
    if https:
        module.enable_tls(server)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"{'https' if https else 'http'}://127.0.0.1:{server.server_port}/"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def run_case(url: str, steps: list[Step], tmp_path: Path, name: str, *,
             install: Callable[..., Awaitable] | None = None, expected: str = "The journey works") -> list[Finding]:
    """Execute one journey with the real tester and return the default oracles' findings."""
    case = TestCase(id=name, journey=name, description=name, steps=steps, expected=expected)
    layout = RunArtifactLayout(tmp_path / "runs", f"run-{name}").initialize()

    async def scenario():
        async with BrowserSessionFactory(artifact_dir=layout.artifacts_dir,
                                         ignore_https_errors=url.startswith("https:")) as factory:
            session, _ = await factory.new_context("chromium", artifact_id=name)
            try:
                if install is not None:
                    await install(session.context)
                return await execute_case(session, case, layout, initial_url=url)
            finally:
                await session.close()

    verdict, evidence, duration = asyncio.run(asyncio.wait_for(scenario(), timeout=120))
    result = TestResult(test_id=case.id, verdict=verdict, evidence=evidence, duration_ms=duration)
    return evaluate(Execution(test_case=case, result=result, target_url=url))


def new_findings(findings: list[Finding]) -> list[Finding]:
    return [finding for finding in findings if finding.oracle_id in NEW_ORACLES]


def _click(name: str) -> Step:
    return Step(action="click", locator=f'role=button[name="{name}"]', timeout_ms=5000)


def _fill(field: str, value: str) -> Step:
    return Step(action="fill", locator=f'role=textbox[name="{field}"]', value=value, timeout_ms=5000)


CHECKOUT = [_click("Add Oat Milk to basket"), _fill("Full name", "Ada Lovelace"),
            _fill("Email", "ada@example.test"), _click("Submit order")]
NEW_TICKET = [_fill("Subject", "Printer on fire"), _fill("Your email", "ada@example.test"),
              _click("Submit ticket")]
# HD-04 crashes on an apostrophe in the subject.
APOSTROPHE_TICKET = [_fill("Subject", "Printer's on fire"), _fill("Your email", "ada@example.test"),
                     _click("Submit ticket")]


# ------------------------------------------------- PR-04 planted bug: SH-03 (500 behind a success toast)


def test_sh03_order_fails_with_500_while_the_page_says_it_was_placed(tmp_path):
    with demo_app("demo-shop", "SH-03") as url:
        findings = new_findings(run_case(url, CHECKOUT, tmp_path, "sh03"))
    [finding] = findings
    assert finding.oracle_id == "correlation" and "success message" in finding.actual
    assert "POST /api/orders returned HTTP 500" in finding.actual


def test_clean_shop_checkout_has_no_divergence(tmp_path):
    with demo_app("demo-shop", "none") as url:
        assert new_findings(run_case(url, CHECKOUT, tmp_path, "shop-clean-checkout")) == []


# ------------------------------------------------------- PR-04 planted bug: SH-06 (double submit duplicates)


DOUBLE_CLICK_SAVE = [Step(action="double_click", locator='role=button[name="Save basket for later"]', timeout_ms=5000)]


def test_sh06_double_click_sends_the_save_request_twice(tmp_path):
    with demo_app("demo-shop", "SH-06") as url:
        [finding] = new_findings(run_case(url, DOUBLE_CLICK_SAVE, tmp_path, "sh06"))
    assert finding.oracle_id == "correlation" and "sent POST /api/saved-baskets 2 times" in finding.actual


def test_clean_shop_ignores_the_second_click(tmp_path):
    with demo_app("demo-shop", "none") as url:
        assert new_findings(run_case(url, DOUBLE_CLICK_SAVE, tmp_path, "shop-clean-double")) == []


# ------------------------------- a planted bug the invariants catch: SH-02 (total ignores quantity)


ADD_TWICE = [_click("Add Oat Milk to basket"), _click("Add Oat Milk to basket")]


def test_sh02_basket_total_that_ignores_quantity_breaks_the_line_item_sum(tmp_path):
    with demo_app("demo-shop", "SH-02") as url:
        findings = new_findings(run_case(url, ADD_TWICE, tmp_path, "sh02"))
    assert findings and {finding.oracle_id for finding in findings} == {"invariant"}
    assert any("reports a total of 4.5 but its line items add up to 9.0" in f.actual for f in findings)


def test_clean_shop_basket_total_equals_its_lines(tmp_path):
    with demo_app("demo-shop", "none") as url:
        assert new_findings(run_case(url, ADD_TWICE, tmp_path, "shop-clean-total")) == []


# ------------------------------------------------ PR-04 planted bug: HD-04 (500 and no feedback at all)


def test_hd04_ticket_creation_fails_silently(tmp_path):
    with demo_app("demo-helpdesk", "HD-04") as url:
        [finding] = new_findings(run_case(url, APOSTROPHE_TICKET, tmp_path, "hd04"))
    assert finding.oracle_id == "correlation" and "gave no feedback" in finding.actual
    assert "POST /api/tickets returned HTTP 500" in finding.actual


def test_clean_helpdesk_ticket_flow_is_consistent_end_to_end(tmp_path):
    """201, a confirmation, and a refreshed list whose total went up by one."""
    with demo_app("demo-helpdesk", "none") as url:
        assert new_findings(run_case(url, NEW_TICKET, tmp_path, "hd-clean-ticket")) == []


# ------------------------------------- "stale data after update" and "out of order", via fault injection


def test_stale_list_after_create_is_caught_by_the_round_trip_invariant(tmp_path):
    async def stale_list(context):
        await stale_responses(context, "**/api/tickets*", method="GET", cache_first=1)

    with demo_app("demo-helpdesk", "none") as url:
        findings = new_findings(run_case(url, NEW_TICKET, tmp_path, "hd-stale", install=stale_list))
    [finding] = findings
    assert finding.oracle_id == "invariant"
    assert "still reports a total of 12 (it was 12 before): the list is stale" in finding.actual


# Double-clicking Next fires two page requests inside ONE step (page 2, then page 3), so they can
# overlap even though the recorder lets each step settle before the next begins.
DOUBLE_CLICK_NEXT = [Step(action="double_click", locator='role=button[name="Next"]', timeout_ms=5000)]
PAGE_TWO = re.compile(r"/api/tickets\?q=&page=2")
PAGE_THREE = re.compile(r"/api/tickets\?q=&page=3")


def test_older_page_response_arriving_last_is_caught_as_out_of_order(tmp_path):
    async def slow_page_two(context):
        await delay_responses(context, PAGE_TWO, delay_ms=1000, method="GET")

    with demo_app("demo-helpdesk", "none") as url:
        findings = new_findings(run_case(url, DOUBLE_CLICK_NEXT, tmp_path, "hd-ooo", install=slow_page_two))
    [finding] = findings
    assert finding.oracle_id == "correlation" and "arrived out of order" in finding.actual


def test_the_same_double_click_with_responses_in_order_is_fine(tmp_path):
    async def slow_page_three(context):  # the later request is the slow one: arrival order is guaranteed
        await delay_responses(context, PAGE_THREE, delay_ms=400, method="GET")

    with demo_app("demo-helpdesk", "none") as url:
        assert new_findings(run_case(url, DOUBLE_CLICK_NEXT, tmp_path, "hd-in-order", install=slow_page_three)) == []


# ------------------------------------------------------------------ acceptance: zero findings on clean


def _sweep(url: str, tmp_path: Path, tag: str) -> list[tuple[str, list[Finding]]]:
    """Run the generated playbook cases (as a live run would) and collect each case's findings."""
    layout = RunArtifactLayout(tmp_path / "runs", f"run-sweep-{tag}").initialize()

    async def scenario():
        async with BrowserSessionFactory(artifact_dir=layout.artifacts_dir) as factory:
            session, _ = await factory.new_context("chromium", artifact_id="catalog")
            await session.page.goto(url)
            _, catalog = await explore(session.page)
            await session.close()
            playbook = LivePlaybook()
            playbook.set_elements(catalog)
            cases = playbook.generate(Spec(description="Clean build sweep"))
            semaphore = asyncio.Semaphore(4)

            async def one(case: TestCase) -> tuple[str, list[Finding]]:
                async with semaphore:
                    context, _ = await factory.new_context(
                        "chromium", artifact_id="case-" + re.sub(r"[^A-Za-z0-9._-]", "_", case.id)[:80])
                    try:
                        verdict, evidence, duration = await execute_case(context, case, layout, initial_url=url)
                    finally:
                        await context.close()
                result = TestResult(test_id=case.id, verdict=verdict, evidence=evidence, duration_ms=duration)
                return case.id, evaluate(Execution(test_case=case, result=result, target_url=url))

            return list(await asyncio.gather(*(one(case) for case in cases)))

    return asyncio.run(asyncio.wait_for(scenario(), timeout=240))


def _assert_clean(app: str, tmp_path: Path) -> int:
    with demo_app(app, "none") as url:
        results = _sweep(url, tmp_path, app)
    offenders = [(case_id, f.oracle_id, f.actual) for case_id, found in results for f in new_findings(found)]
    assert len(results) >= 10, "the sweep should exercise a meaningful number of playbook cases"
    assert offenders == [], f"clean build produced divergence findings: {offenders}"
    return len(results)


def test_zero_correlation_or_invariant_findings_on_the_clean_shop(tmp_path):
    _assert_clean("demo-shop", tmp_path)


def test_zero_correlation_or_invariant_findings_on_the_clean_helpdesk(tmp_path):
    _assert_clean("demo-helpdesk", tmp_path)
