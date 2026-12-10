"""Bug-08: dead controls and blank error pages, and the four checks that used to only click.

Unit tests on recorded data, small pages in a real browser, then the planted bugs: each must
be caught in at least 4 of 5 replays, and the clean builds must give no finding.
"""

from __future__ import annotations

import asyncio

import pytest
from argus.agents.interaction_probes import judge_reloads, judge_row_actions
from argus.agents.red_team import needs_judgment, requires_red_team_confirmation
from argus.agents.tester import execute_case
from argus.browser.session import BrowserSessionFactory
from argus.oracles import Execution, evaluate
from argus.oracles.reaction import (
    BLANK_ERROR_PAGE,
    DEAD_CONTROL,
    RULE_IDS,
    ReactionOracle,
)
from argus.reporter.playwright_export import playwright_codegen
from argus.supervisor.live_components import LiveReporter
from argus_contracts.artifacts import RunArtifactLayout
from argus_contracts.models import (
    ConsoleEvent,
    Evidence,
    GateResult,
    NetworkEvent,
    Step,
    TestCase,
    TestResult,
    VerificationResult,
)
from test_b06_integration import _sweep, demo_app
from test_input_validation_bugs import run_check

REPLAYS, NEEDED = 5, 4
SITE = "http://app.test/"
HTML = {"content-type": "text/html"}
EMPTY = {"text": "", "described": False, "drawn": False}


# ------------------------------------------------------------------ rules on recorded data


def _rules(chunks, *, network=(), console=(), action="click"):
    steps = [Step(action=action, locator="#x"), Step(action=action, locator="#x")]
    case = TestCase(id="c", journey="j", description="d", steps=steps)
    evidence = Evidence(steps=steps, animation_timeline=chunks, network=list(network), console=list(console))
    result = TestResult(test_id="c", verdict="PASS", evidence=evidence, duration_ms=1)
    return ReactionOracle().evaluate(Execution(test_case=case, result=result, target_url=SITE))


def _click(step=0, name="Export", changed=False, exempt=False, side_effects=()):
    return {"step_index": step, "side_effects": list(side_effects), "clicks": [
        {"trigger": {"tag": "button", "role": None, "name": name}, "url": SITE, "changed": changed, "exempt": exempt}]}


def _request(url=SITE + "api/export", step=0):
    return NetworkEvent(url=url, status=200, step_index=step, resource_type="fetch")


def test_a_click_with_no_effect_is_a_low_confidence_finding_for_the_red_team():
    [finding] = _rules([_click()])
    assert finding.oracle_id == DEAD_CONTROL and 'the "Export" button did nothing' in finding.actual
    assert requires_red_team_confirmation(finding) and needs_judgment(finding, "playbook-page-dead-control-e1")


@pytest.mark.parametrize("chunks, options", [
    ([_click(changed=True)], {}),
    ([_click(exempt=True)], {}),
    ([_click(side_effects=["download"])], {}),
    ([_click(name="Copy link")], {}),
    ([_click()], {"network": [_request()]}),
    ([_click()], {"console": [ConsoleEvent(level="error", message="boom", step_index=0)]}),
    ([_click(), _click(step=1, changed=True)], {}),  # it worked another time
    ([_click()], {"action": "assert_double_submit"}),
])
def test_a_click_that_did_something_or_may_have_is_not_reported(chunks, options):
    assert _rules(chunks, **options) == []


def test_an_analytics_beacon_does_not_make_a_control_work():
    beacon = _request("https://www.google-analytics.com/collect")
    assert [f.oracle_id for f in _rules([_click()], network=[beacon])] == [DEAD_CONTROL]


def test_the_same_dead_control_in_two_steps_or_tests_is_one_finding():
    first, second = _rules([_click()]), _rules([_click(step=1)])
    assert len(_rules([_click(), _click(step=1)])) == 1
    assert first[0].symptom_signature == second[0].symptom_signature


def _page(status, *, path="gone", headers=HTML):
    return NetworkEvent(url=SITE + path, status=status, step_index=0, resource_type="document", response_headers=headers)


@pytest.mark.parametrize("status, content, action, found", [
    (404, EMPTY, "goto", True),
    (500, EMPTY, "click", True),
    (404, EMPTY | {"drawn": True}, "goto", True),  # a bare logo explains nothing
    (404, EMPTY | {"text": "Not found"}, "goto", False),
    (404, EMPTY | {"described": True}, "goto", False),
    (200, EMPTY, "click", True),
    (200, EMPTY, "goto", False),  # a typed address may not be a page of the app
    (200, EMPTY | {"drawn": True}, "click", False),
    (204, EMPTY, "click", False),
])
def test_blank_page_rule(status, content, action, found):
    findings = _rules([{"step_index": 0, "page": content}], network=[_page(status)], action=action)
    assert [f.oracle_id for f in findings] == ([BLANK_ERROR_PAGE] if found else [])
    assert not any(requires_red_team_confirmation(f) or needs_judgment(f) for f in findings)


def test_blank_page_judges_where_a_redirect_ended():
    chunk = {"step_index": 0, "page": EMPTY}
    assert _rules([chunk], network=[_page(302), _page(404, path="end")], action="goto")[0].affected_paths == ["/end"]
    assert _rules([chunk], network=[_page(200, headers={"content-type": "application/pdf"})]) == []


@pytest.mark.parametrize("verdict, reported", [("CONFIRMED", 1), ("INCONCLUSIVE", 0), ("REFUTED", 0)])
def test_a_dead_control_is_reported_only_when_confirmed(verdict, reported):
    [finding] = _rules([_click()])
    gate = GateResult(finding_id=finding.id, verdict="ACCEPTED", attempts=3, successes=3, threshold=0.66)
    review = VerificationResult(finding_id=finding.id, verdict=verdict)
    evidence = Evidence(finding_id=finding.id, steps=finding.steps, actual=finding.actual,
                        trace_path="artifacts/c/trace.zip")
    reports = LiveReporter().build([finding], [gate], [review], {finding.id: evidence})
    assert len(reports) == reported


# ------------------------------------------------------------- list comparisons


def test_reloads():
    judge_reloads(["a", "b"], ["a", "b"], ["a", "b"], ValueError)
    with pytest.raises(AssertionError, match="changed the order"):
        judge_reloads(["a", "b"], ["b", "a"], ["a", "b"], ValueError)
    with pytest.raises(AssertionError, match="brought the first ones back"):
        judge_reloads(["a", "b"], ["a", "c"], ["a", "b"], ValueError)
    with pytest.raises(ValueError):  # another user added an item: no verdict
        judge_reloads(["a", "b"], ["c", "a"], ["c", "a"], ValueError)


def test_row_actions():
    rows = [["Ann", "/u/1"], ["Bob", "/u/2"]]
    assert judge_row_actions(rows, rows[::-1]) == 2
    assert judge_row_actions([["Ann", "Edit"], ["Bob", "Edit"]], []) == 0
    with pytest.raises(AssertionError, match="different item"):
        judge_row_actions(rows, [["Bob", "/u/1"], ["Ann", "/u/2"]])


# ------------------------------------------------------------- small pages, real browser


def _run(tmp_path, body, *steps, pages=None):
    """Run steps on a page with ``body``; ``pages`` maps other paths to (status, body)."""
    layout = RunArtifactLayout(tmp_path / "runs", "run-reaction").initialize()
    case = TestCase(id="case", journey="j", description="d", steps=list(steps), expected="It works")

    async def serve(route):
        path = route.request.url.removeprefix(SITE.rstrip("/")).split("?")[0]
        status, html = (200, body) if path == "/" else (pages or {}).get(path, (404, "<p>Not found</p>"))
        await route.fulfill(status=status, content_type="text/html", body=html and f"<!doctype html><body>{html}")

    async def scenario():
        async with BrowserSessionFactory(artifact_dir=layout.artifacts_dir) as factory:
            session, _ = await factory.new_context("chromium", artifact_id="case")
            await session.context.route(f"{SITE}**", serve)
            try:
                return await execute_case(session, case, layout, initial_url=SITE)
            finally:
                await session.close()

    verdict, evidence, elapsed = asyncio.run(asyncio.wait_for(scenario(), timeout=60))
    result = TestResult(test_id=case.id, verdict=verdict, evidence=evidence, duration_ms=elapsed)
    findings = evaluate(Execution(test_case=case, result=result, target_url=SITE))
    return verdict, evidence.actual, [f.oracle_id for f in findings if f.oracle_id in {*RULE_IDS, "spec-assertion"}]


GO = 'role=button[name="Go"]'
RESPONDS = Step(action="assert_control_responds", locator=GO, timeout_ms=5000)


@pytest.mark.parametrize("body", [
    "<button>Go</button>",
    "<button onclick='let x = 1'>Go</button>",
    "<input autofocus><button>Go</button>",
])
def test_dead_button_fails_the_check_and_is_reported_once(tmp_path, body):
    verdict, actual, rules = _run(tmp_path, body, RESPONDS)
    assert (verdict, rules) == ("FAIL", [DEAD_CONTROL]) and "did nothing" in actual


def test_dead_hash_link_in_a_journey_is_reported(tmp_path):
    verdict, _, rules = _run(tmp_path, "<a href='#'>Go</a>", Step(action="click", locator='role=link[name="Go"]'))
    assert (verdict, rules) == ("PASS", [DEAD_CONTROL])


@pytest.mark.parametrize("body", [
    "<button onclick=\"document.title='x'; this.after('done')\">Go</button>",
    "<button onclick=\"setTimeout(() => this.after('done'), 700)\">Go</button>",
    "<button onmousedown=\"this.after('menu')\">Go</button>",
    "<button onclick=\"fetch('/api')\">Go</button>",
    "<button onclick=\"location.hash='tab2'\">Go</button>",
    "<input id=i><button onclick='i.focus()'>Go</button>",
    "<input id=i><button onclick=\"i.value='5'\">Go</button>",
    "<div style='height:3000px'><button onclick='window.scrollTo(0, 900)'>Go</button></div>",
    "<form><input required><button>Go</button></form>",
    "<style>p{display:none} button:focus + p{display:block}</style><button>Go</button><p>Menu</p>",
    ("<button onclick=\"const a = document.createElement('a'); a.download='x.txt';"
    " a.href=window.URL.createObjectURL(new Blob(['x'])); a.click()\">Go</button>"),
])
def test_button_with_any_effect_passes(tmp_path, body):
    assert _run(tmp_path, body, RESPONDS)[::2] == ("PASS", [])


def test_aria_disabled_button_is_not_judged(tmp_path):
    assert _run(tmp_path, "<button aria-disabled=true onclick='0'>Go</button>",
                Step(action="click", locator="css=button"))[2] == []


MISSING = Step(action="assert_missing_page_explained", timeout_ms=5000)
ITEM = "<a href='/items/1'>One</a>"


@pytest.mark.parametrize("status, html, verdict, rules", [
    (404, "<p>No such item</p>", "PASS", []),
    (404, "<main></main>", "FAIL", [BLANK_ERROR_PAGE]),
    (500, "<main></main>", "FAIL", [BLANK_ERROR_PAGE]),
    (200, "<main></main>", "FAIL", [BLANK_ERROR_PAGE]),
    (200, "<main></main><script>setTimeout(() => document.body.append('No such item'), 900)</script>", "PASS", []),
])
def test_missing_page_check(tmp_path, status, html, verdict, rules):
    found = _run(tmp_path, ITEM, MISSING, pages={"/items/argus-no-such-page": (status, html)})
    assert found[::2] == (verdict, rules)


def test_link_to_an_empty_page_is_reported(tmp_path):
    click = Step(action="click", locator='role=link[name="One"]')
    assert _run(tmp_path, ITEM, click, pages={"/items/1": (200, "<main></main>")})[2] == [BLANK_ERROR_PAGE]


OPERABLE = Step(action="assert_keyboard_operable", locator=GO, timeout_ms=5000)
DO = "this.after('done')"


@pytest.mark.parametrize("body, verdict", [
    (f"<button onclick=\"{DO}\">Go</button>", "PASS"),
    (f"<div role=button tabindex=0 onclick=\"{DO}\" onkeydown=\"{DO}\">Go</div>", "PASS"),
    (f"<div role=button tabindex=0 onclick=\"{DO}\">Go</div>", "FAIL"),
    (f"<div role=button onclick=\"{DO}\">Go</div>", "FAIL"),
    ("<button>Go</button>", "INCONCLUSIVE"),
])
def test_keyboard_check(tmp_path, body, verdict):
    assert _run(tmp_path, body, OPERABLE)[0] == verdict


def _form(guard):
    return ("<form onsubmit=\"event.preventDefault(); " + guard + "fetch('/save', {method: 'POST', body: 'x'})\">"
            "<input aria-label=Name><button>Save</button></form>")


@pytest.mark.parametrize("body, verdict", [
    (_form("if (window.busy) return; window.busy = 1; "), "PASS"),
    (_form(""), "FAIL"),
    ("<form onsubmit='return false'><input aria-label=Name></form>", "INCONCLUSIVE"),
])
def test_duplicate_submit_check(tmp_path, body, verdict):
    step = Step(action="assert_single_submit", locator='role=textbox[name="Name"]', timeout_ms=6000)
    found, _, rules = _run(tmp_path, body, step)
    assert found == verdict and rules == (["spec-assertion"] if verdict == "FAIL" else [])


def _sortable(broken):
    link = "links[i]" if broken else "name"
    return ("<select aria-label=Sort onchange=draw()><option>A to Z<option>Z to A</select><ul></ul><script>"
            "const links = ['Ann', 'Bob', 'Cat'];"
            "function draw() { const names = [...links]; if (document.querySelector('select').selectedIndex) names.reverse();"
            f"document.querySelector('ul').innerHTML = names.map((name, i) => `<li>${{name}} <a href='/u/${{{link}}}'>Open</a>`).join('') }}"
            "draw()</script>")


@pytest.mark.parametrize("broken, verdict", [(False, "PASS"), (True, "FAIL")])
def test_row_identity_check(tmp_path, broken, verdict):
    step = Step(action="assert_row_identity", locator='role=combobox[name="Sort"]', timeout_ms=15000)
    assert _run(tmp_path, _sortable(broken), step)[0] == verdict


@pytest.mark.parametrize("order, verdict", [("", "PASS"), ("if (n % 2) rows.reverse();", "FAIL")])
def test_refresh_check(tmp_path, order, verdict):
    body = ("<ul></ul><script>const n = +(sessionStorage.n || 0); sessionStorage.n = n + 1;"
            f"const rows = ['Ann', 'Bob', 'Cat']; {order}"
            "document.querySelector('ul').innerHTML = rows.map(r => `<li>${r}`).join('')</script>")
    assert _run(tmp_path, body, Step(action="assert_refresh_consistent", timeout_ms=15000))[0] == verdict


@pytest.mark.parametrize("step", [RESPONDS, MISSING])
def test_exported_playwright_test_covers_the_check(step):
    code = playwright_codegen([step], test_id="c")
    assert "Unsupported step action" not in code and "test.step(" in code


# ------------------------------------------------------------------- planted bugs

PLANTED = [
    ("page-dead-control", "demo-helpdesk", "HD-29", DEAD_CONTROL, '"Export" button'),
    ("page-missing-route", "demo-shop", "SH-25", BLANK_ERROR_PAGE, "GET /products/argus-no-such-page returned HTTP 404"),
]


@pytest.mark.parametrize("check_id, app, flag, rule, text", PLANTED, ids=[c[2] for c in PLANTED])
def test_planted_bug_is_caught_in_four_of_five_replays(check_id, app, flag, rule, text, tmp_path):
    caught = 0
    for replay in range(REPLAYS):
        found = [f for _, _, findings in run_check(app, flag, check_id, tmp_path / str(replay))
                 for f in findings if f.oracle_id in RULE_IDS]
        assert all(f.oracle_id == rule and text in f.actual for f in found), [f.actual for f in found]
        caught += bool(found)
    assert caught >= NEEDED


@pytest.mark.parametrize("app", ["demo-shop", "demo-helpdesk", "sample-realworld"])
def test_clean_app_gives_no_finding(app, tmp_path):
    """Every live playbook case, so each click and page the run makes is judged."""
    new_checks = ("page-", "form-duplicate-submit", "list-keyboard", "list-refresh", "list-stable-item")
    with demo_app(app, "none") as url:
        results = _sweep(url, tmp_path, app)
    assert len(results) >= 10
    assert [(case_id, f.oracle_id, f.actual) for case_id, findings in results for f in findings
            if f.oracle_id in RULE_IDS
            or f.oracle_id == "spec-assertion" and case_id.removeprefix("playbook-").startswith(new_checks)] == []
