"""B-07 security playbook: generation rules, then each check against vulnerable and clean apps."""

from __future__ import annotations

import asyncio
import json
import re
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote

import pytest
from argus.agents.explorer import explore
from argus.agents.tester import execute_case
from argus.browser.session import BrowserSessionFactory
from argus.oracles import Execution, evaluate
from argus.spec.playbook import generate, registered_checks
from argus_contracts.artifacts import RunArtifactLayout
from argus_contracts.models import ElementCatalogEntry, Finding, Spec, TestCase, TestResult
from test_b06_integration import demo_app

SPEC = Spec(description="Security sweep")
STATUS_CODE = re.compile(r"\b[1-5]\d\d\b")


def _el(element_id, role, name, *, form=None, **state) -> ElementCatalogEntry:
    return ElementCatalogEntry(id=element_id, role=role, name=name,
                               semantic_locator=f'role={role}[name="{name}"]', visible=True, enabled=True,
                               in_viewport=True, form_group=form, state=state)


GUESTBOOK_FORM = [
    _el("name", "textbox", "Your name", form="sign", field_type="text", required=True, max_length=40),
    _el("email", "textbox", "Email", form="sign", field_type="email", required=True),
    _el("age", "spinbutton", "Age", form="sign", field_type="number", min_value="18"),
    _el("topic", "combobox", "Topic", form="sign", field_type="select"),
    _el("msg", "textbox", "Message", form="sign", field_type="textarea"),
    _el("post", "button", "Post message", form="sign"),
]


def _security_cases(catalog) -> dict[str, list[TestCase]]:
    # Longest id first, so "security-reflected-xss-url" is not filed under "security-reflected-xss".
    check_ids = sorted((c.id for c in registered_checks()), key=len, reverse=True)
    grouped: dict[str, list[TestCase]] = {}
    for case in generate(SPEC, catalog):
        if case.category == "security":
            check_id = next(cid for cid in check_ids if case.id.startswith(f"playbook-{cid}-"))
            grouped.setdefault(check_id, []).append(case)
    return grouped


# ------------------------------------------------------------------------- generation

SIGN_IN_FORM = [
    _el("user", "textbox", "Email", form="login", field_type="email"),
    _el("pw", "textbox", "Password", form="login", field_type="password"),
    _el("go", "button", "Sign in", form="login"),
]


def test_every_security_check_emits_security_playbook_cases():
    security_ids = {check.id for check in registered_checks() if check.category == "security"}
    assert {"security-logged-out-protected", "security-protected-link", "security-idor",
            "security-reflected-xss", "security-reflected-xss-url", "security-stored-xss",
            "security-sql-injection", "security-open-redirect", "security-csrf-state-change",
            "security-session-expiry"} <= security_ids
    catalog = [*GUESTBOOK_FORM, _el("acct", "link", "My account")]
    cases = [case for group in _security_cases(catalog).values() for case in group]
    assert cases and {case.category for case in cases} == {"security"} and {c.source for c in cases} == {"playbook"}


def test_each_case_declares_expected_behaviour_without_silencing_the_http_oracle():
    for check in registered_checks():
        if check.category == "security":
            assert check.expected.strip(), check.id
            # A status code in the expectation would make the HTTP oracle treat it as expected.
            assert not STATUS_CODE.search(check.expected), check.id
    by_id = {check.id: check for check in registered_checks()}
    for check_id in ("security-sql-injection", "security-stored-xss"):
        assert "rejected" in by_id[check_id].expected  # a clean 4xx refusal is acceptable


def test_logged_out_probe_is_one_case_not_one_per_element():
    catalog = [_el(f"b{i}", "button", f"Button {i}") for i in range(12)] + [_el("in", "link", "Sign in")]
    [case] = _security_cases(catalog)["security-logged-out-protected"]
    assert "Button" not in case.description and "/account" in case.description


def test_account_route_is_not_guessed_on_an_app_without_accounts():
    catalog = [_el("b", "button", "Add Cold Brew Coffee to basket"), _el("d", "link", "Today's deals")]
    assert not _security_cases(catalog).get("security-logged-out-protected")


def test_private_links_are_followed_but_ordinary_links_are_not():
    catalog = [_el("a", "link", "My account"), _el("b", "link", "Settings"), _el("c", "link", "Sign in"),
               _el("d", "link", "Today's deals"), _el("e", "link", "Help")]
    cases = _security_cases(catalog)["security-protected-link"]
    assert sorted(case.steps[0].locator for case in cases) == ['role=link[name="My account"]',
                                                              'role=link[name="Settings"]']
    assert [step.action for step in cases[0].steps] == ["click", "wait", "assert_protected_route"]


def test_stored_xss_fills_the_form_submits_reloads_and_checks_markup():
    case = next(c for c in _security_cases(GUESTBOOK_FORM)["security-stored-xss"] if 'name="Message"' in c.steps[-6].locator)
    steps = [(s.action, s.locator, s.value) for s in case.steps]
    fills = {locator: value for action, locator, value in steps if action == "fill"}
    assert fills['role=textbox[name="Message"]'] == "<img src=x onerror=alert(1)>"   # the payload target
    assert fills['role=textbox[name="Email"]'] == "argus+{{unique}}@example.test"     # fresh test data
    assert fills['role=spinbutton[name="Age"]'] == "18"                               # respects min
    assert fills['role=textbox[name="Your name"]'] == "Argus security check"
    assert not any("Topic" in locator for _, locator, _ in steps)                     # selects keep defaults
    assert [a for a, _, _ in steps[-5:]] == ["click", "wait", "reload", "wait", "assert_no_unsafe_markup"]
    assert steps[-5][1] == 'role=button[name="Post message"]'


def test_sibling_values_respect_maxlength():
    short = [_el("t", "textbox", "Title", form="f", field_type="text", max_length=5),
             _el("b", "textbox", "Body", form="f", field_type="textarea"), _el("s", "button", "Save", form="f")]
    case = next(c for c in _security_cases(short)["security-stored-xss"] if 'name="Body"' in c.steps[1].locator)
    assert case.steps[0].value == "Argus"


def test_stored_xss_needs_a_submit_button_and_only_targets_free_text():
    search_only = [_el("q", "searchbox", "Search", form="s", field_type="search"), _el("go", "button", "Search", form="s")]
    assert "security-stored-xss" not in _security_cases(search_only)
    targets = {c.steps[-6].locator for c in _security_cases(GUESTBOOK_FORM)["security-stored-xss"]}
    assert all("Email" not in t and "Age" not in t for t in targets)


def test_sql_payload_is_submitted_or_entered_when_there_is_no_submit_button():
    submitted = _security_cases(GUESTBOOK_FORM)["security-sql-injection"][0]
    assert submitted.steps[-2].action == "click" and submitted.steps[-2].locator == 'role=button[name="Post message"]'
    search_only = [_el("q", "searchbox", "Search", form="s", field_type="search"), _el("go", "button", "Search", form="s")]
    entered = _security_cases(search_only)["security-sql-injection"][0]
    assert [s.action for s in entered.steps] == ["fill", "press", "wait"] and entered.steps[1].value == "Enter"
    assert entered.steps[0].value == "' OR '1'='1' --"


def test_idor_and_open_redirect_are_one_probe_per_page():
    catalog = [_el(f"b{i}", "button", f"Button {i}") for i in range(5)]
    grouped = _security_cases(catalog)
    assert [[s.action for s in c.steps] for c in grouped["security-idor"]] == [["assert_idor_isolation"]]
    [redirect] = grouped["security-open-redirect"]
    assert redirect.steps[-1].action == "assert_no_open_redirect"


def test_csrf_targets_only_state_changing_buttons_and_replays_the_request():
    catalog = [_el("f", "button", "Favorite Welcome"), _el("b", "button", "Bookmark story"),
               _el("d", "button", "Delete story"), _el("h", "button", "Help"), _el("l", "link", "Add a story")]
    cases = _security_cases(catalog)["security-csrf-state-change"]
    assert sorted(c.steps[0].locator for c in cases) == ['role=button[name="Bookmark story"]',
                                                         'role=button[name="Favorite Welcome"]']
    assert [s.action for s in cases[0].steps] == ["click", "wait", "assert_csrf_protected"]
    assert "security-csrf-state-change" not in _security_cases([_el("x", "button", "Address book")])


def test_session_expiry_signs_in_then_checks_the_old_session():
    [case] = _security_cases(SIGN_IN_FORM)["security-session-expiry"]
    steps = [(s.action, s.locator) for s in case.steps]
    assert ("fill", 'role=textbox[name="Password"]') in steps
    assert steps[-3] == ("press", 'role=textbox[name="Password"]')   # Enter submits the form natively
    assert case.steps[-3].value == "Enter"
    assert [a for a, _ in steps[-2:]] == ["wait", "assert_session_invalidated"]
    assert "security-session-expiry" not in _security_cases(GUESTBOOK_FORM)


def test_reflected_xss_in_the_query_string_is_one_url_encoded_probe():
    [case] = _security_cases([_el("x", "button", "Anything")])["security-reflected-xss-url"]
    goto = case.steps[0]
    assert goto.action == "goto" and goto.value.startswith("?q=%3Cimg")
    assert "<" not in goto.value and "&search=" in goto.value
    assert case.steps[-1].action == "assert_no_unsafe_markup"


# ------------------------------------------------------- a switchable vulnerable fixture app

GUESTBOOK = """<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Guestbook</title></head><body>
<h1>Guestbook</h1><p id="echo"></p>
<form id="sign" aria-label="Sign the guestbook">
  <label for="name">Your name</label><input id="name" required maxlength="80">
  <label for="email">Email</label><input id="email" type="email" required>
  <label for="msg">Message</label><textarea id="msg"></textarea>
  <button>Post message</button>
</form>
<ul id="list"></ul>
<script>
const MODE = __MODE__;
const put = (el, html) => { if (MODE.unsafe) el.innerHTML = html; else el.textContent = html; };
const q = new URLSearchParams(location.search).get('q');
if (q) { const echo = document.getElementById('echo'); if (MODE.reflect) echo.innerHTML = 'You searched for ' + q; else echo.textContent = 'You searched for ' + q; }
async function load() {
  const data = await fetch('/api/messages').then(r => r.json());
  const list = document.getElementById('list'); list.replaceChildren();
  for (const m of data.messages) { const li = document.createElement('li'); put(li, m.name + ': ' + m.text); list.append(li); }
}
document.getElementById('sign').onsubmit = async (e) => {
  e.preventDefault();
  await fetch('/api/messages', {method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({name: e.target.name.value, email: e.target.email.value, text: e.target.msg.value})});
  load();
};
load();
</script></body></html>"""


@contextmanager
def guestbook(*, stored=False, sql=False, reflect=False) -> Iterator[str]:
    messages: list[dict] = []
    mode = json.dumps({"unsafe": stored, "reflect": reflect})

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _send(self, status, body, content_type="application/json"):
            payload = body.encode()
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self):  # noqa: N802
            if self.path.startswith("/api/messages"):
                self._send(200, json.dumps({"messages": messages}))
            elif self.path == "/" or self.path.startswith("/?"):
                self._send(200, GUESTBOOK.replace("__MODE__", mode), "text/html; charset=utf-8")
            else:
                self._send(404, json.dumps({"error": "not found"}))

        def do_POST(self):  # noqa: N802
            data = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))) or b"{}")
            text = f"{data.get('name', '')} {data.get('text', '')}"
            if sql and "'" in text:  # naive string-built SQL: a quote breaks the query
                self._send(500, json.dumps({"error": "syntax error at or near \"OR\""}))
                return
            messages.append({"id": len(messages) + 1, "name": data.get("name", ""), "text": data.get("text", "")})
            self._send(201, json.dumps({"message": messages[-1]}))

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def run_security_cases(url: str, tmp_path: Path, tag: str, only: str | None = None) -> dict[str, tuple[str, list[Finding]]]:
    """Explore the page, generate the security cases, run each, return verdict + findings per case."""
    layout = RunArtifactLayout(tmp_path / "runs", f"run-sec-{tag}").initialize()

    async def scenario():
        async with BrowserSessionFactory(artifact_dir=layout.artifacts_dir) as factory:
            session, _ = await factory.new_context("chromium", artifact_id="catalog")
            await session.page.goto(url)
            _, catalog = await explore(session.page)
            await session.close()
            cases = [case for case in generate(SPEC, catalog) if case.category == "security"
                     and (only is None or only in case.id)]
            semaphore = asyncio.Semaphore(4)

            async def one(case: TestCase):
                async with semaphore:
                    context, _ = await factory.new_context(
                        "chromium", artifact_id="case-" + re.sub(r"[^A-Za-z0-9._-]", "_", case.id)[:80])
                    try:
                        verdict, evidence, duration = await execute_case(context, case, layout, initial_url=url)
                    finally:
                        await context.close()
                result = TestResult(test_id=case.id, verdict=verdict, evidence=evidence, duration_ms=duration)
                return case.id, (verdict, evaluate(Execution(test_case=case, result=result, target_url=url)))

            return dict(await asyncio.gather(*(one(case) for case in cases)))

    # A normal sweep takes under 20 s; fail loudly instead of hanging a CI job.
    return asyncio.run(asyncio.wait_for(scenario(), timeout=240))


def _for(results, check_id):
    return {case_id: outcome for case_id, outcome in results.items() if f"playbook-{check_id}-element" in case_id}


# --------------------------------------------- acceptance: finds the planted authorization bug


@pytest.mark.parametrize("check_id", ["security-protected-link", "security-logged-out-protected"])
def test_planted_hd07_account_page_open_while_logged_out_is_found(check_id, tmp_path):
    with demo_app("demo-helpdesk", "HD-07") as url:
        results = _for(run_security_cases(url, tmp_path, check_id, only=check_id), check_id)
    assert results, "the check should generate at least one case for the helpdesk"
    verdict, findings = next(iter(results.values()))
    assert verdict == "FAIL"
    assert any(f.oracle_id == "spec-assertion" and "protected route" in f.actual for f in findings)


def test_clean_shop_without_an_account_route_is_not_a_false_positive(tmp_path):
    """Regression: the /account probe used to fail on apps where that route is a 404."""
    with demo_app("demo-shop", "none") as url:
        results = _for(run_security_cases(url, tmp_path, "shop-probe", only="logged-out"), "security-logged-out-protected")
    # The shop has a "My orders" link, so the probe runs; on the clean build it must pass.
    assert all(verdict == "PASS" and findings == [] for verdict, findings in results.values())


# ------------------------------------------------- each injection check against its vulnerability


def test_stored_xss_is_found_when_saved_markup_is_rendered(tmp_path):
    with guestbook(stored=True) as url:
        results = _for(run_security_cases(url, tmp_path, "stored", only="stored-xss"), "security-stored-xss")
    assert results and all(verdict == "FAIL" for verdict, _ in results.values())
    assert any("executable script or image markup" in f.actual for _, fs in results.values() for f in fs)


def test_sql_shaped_input_causing_a_server_error_is_found(tmp_path):
    with guestbook(sql=True) as url:
        results = _for(run_security_cases(url, tmp_path, "sql", only="sql-injection"), "security-sql-injection")
    findings = [f for _, fs in results.values() for f in fs]
    assert results and any(f.oracle_id == "http-status" and "/api/messages returned HTTP 500" in f.actual
                           for f in findings)


def test_reflected_xss_in_the_query_string_is_found(tmp_path):
    with guestbook(reflect=True) as url:
        results = _for(run_security_cases(url, tmp_path, "reflect", only="xss-url"), "security-reflected-xss-url")
    [(verdict, findings)] = results.values()
    assert verdict == "FAIL" and any("markup" in f.actual for f in findings)


# ------------------------------------------- Bug-01: every planted security bug is found by its check

PLANTED = [
    ("demo-helpdesk", "HD-09", "security-idor", "private object"),
    ("demo-helpdesk", "HD-10", "security-stored-xss", "executable script or image markup"),
    ("demo-helpdesk", "HD-11", "security-session-expiry", "old session cookie"),
    ("demo-shop", "SH-10", "security-reflected-xss-url", "executable script or image markup"),
    ("demo-shop", "SH-11", "security-sql-injection", "/api/products returned HTTP 500"),
    ("demo-shop", "SH-12", "security-protected-link", "protected route"),
    ("sample-realworld", "BUG-SEC-01", "security-open-redirect", "open redirect"),
    ("sample-realworld", "BUG-SEC-02", "security-csrf-state-change", "sent from another site"),
]


@pytest.mark.parametrize(("app", "flag", "check_id", "evidence"), PLANTED, ids=[row[1] for row in PLANTED])
def test_planted_security_bug_is_found_and_absent_when_clean(app, flag, check_id, evidence, tmp_path):
    with demo_app(app, flag) as url:
        planted = _for(run_security_cases(url, tmp_path / "on", flag, only=check_id), check_id)
    findings = [f for _, fs in planted.values() for f in fs]
    assert planted and any(evidence in f.actual for f in findings), {k: [f.actual for f in v[1]] for k, v in planted.items()}
    with demo_app(app, "none") as url:
        clean = _for(run_security_cases(url, tmp_path / "off", f"{flag}-clean", only=check_id), check_id)
    assert clean and all(verdict == "PASS" and not fs for verdict, fs in clean.values()), clean


@contextmanager
def slow_sign_out_helpdesk(flags: str, delay_s: float = 1.5) -> Iterator[str]:
    """The helpdesk with a sign-out that answers late, like a slow CI runner."""
    import importlib.util
    import time

    path = Path(__file__).parents[3] / "apps" / "demo-helpdesk" / "app.py"
    loader = importlib.util.spec_from_file_location(f"slow_helpdesk_{flags.replace('-', '_')}", path)
    module = importlib.util.module_from_spec(loader)
    loader.loader.exec_module(module)
    module.BUGS = module.BugRegistry(flags)
    module.reset_state()
    original = module.Handler.do_POST

    def do_post(handler):
        if handler.path.startswith("/api/session/logout"):
            time.sleep(delay_s)
        original(handler)

    module.Handler.do_POST = do_post
    server = ThreadingHTTPServer(("127.0.0.1", 0), module.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


@pytest.mark.parametrize(("flags", "verdict"), [("none", "PASS"), ("HD-11", "FAIL")])
def test_session_expiry_waits_for_a_slow_sign_out(flags, verdict, tmp_path):
    """Regression (CI): the old cookie was re-checked before the sign-out request reached the server."""
    with slow_sign_out_helpdesk(flags) as url:
        results = _for(run_security_cases(url, tmp_path, f"slow-{flags}", only="session-expiry"),
                       "security-session-expiry")
    assert [v for v, _ in results.values()] == [verdict], {k: [f.actual for f in v[1]] for k, v in results.items()}


# ------------------------------------------------------------- acceptance: zero findings on clean


@pytest.mark.parametrize("app", ["guestbook", "demo-shop", "demo-helpdesk", "sample-realworld"])
def test_zero_findings_from_security_cases_on_clean_apps(app, tmp_path):
    context = guestbook() if app == "guestbook" else demo_app(app, "none")
    with context as url:
        results = run_security_cases(url, tmp_path, f"clean-{app}")
    assert len(results) >= 3
    failing = {case_id: verdict for case_id, (verdict, _) in results.items() if verdict == "FAIL"}
    noisy = {case_id: [f.actual for f in findings] for case_id, (_, findings) in results.items() if findings}
    assert failing == {} and noisy == {}, (failing, noisy)


def test_query_payload_is_url_encoded_like_the_generated_case():
    assert quote("<img src=x onerror=alert(1)>").startswith("%3Cimg")
