"""Bug-07: passive checks on security headers, session cookies and mixed content.

Unit tests on recorded responses, then the planted bugs in a real browser: each must be
caught in at least 4 of 5 replays, and the clean builds must give no finding.
"""

from __future__ import annotations

import runpy
import threading
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime

import pytest
from argus.evidence.recorder import parse_set_cookie
from argus.oracles import _DEFAULT_ORACLES, Execution, evaluate
from argus.oracles.console import ConsoleOracle
from argus.oracles.headers import (
    COOKIE_FLAGS,
    MISSING_HEADERS,
    MIXED_CONTENT,
    RULE_IDS,
    HeadersOracle,
    framing_protected,
)
from argus.reporter.deduplicator import deduplicate_findings
from argus.reporter.plain_language import human_title, infer_severity
from argus.reporter.playwright_export import playwright_codegen
from argus_contracts.models import (
    ConsoleEvent,
    CookieFlags,
    Evidence,
    NetworkEvent,
    Step,
    TestCase,
    TestResult,
)
from test_b06_integration import REPO_ROOT, demo_app, run_case

HTML = {"content-type": "text/html; charset=utf-8"}
SAFE = HTML | {"content-security-policy": "default-src 'self'; frame-ancestors 'none'"}
REPLAYS, NEEDED = 5, 4


def _execution(*network, console=(), target="https://app.test/", case_id="case"):
    steps = [Step(action="click", locator="text=Go")]
    case = TestCase(id=case_id, journey="j", description="d", steps=steps, expected="It works")
    evidence = Evidence(steps=steps, expected="It works", network=list(network),
                        console=[ConsoleEvent(level="warning", message=text) for text in console])
    return Execution(test_case=case, target_url=target,
                     result=TestResult(test_id=case_id, verdict="PASS", duration_ms=1, evidence=evidence))


def _page(headers, url="https://app.test/", status=200):
    return NetworkEvent(url=url, status=status, resource_type="document", response_headers=headers)


def _cookie(name, url="https://app.test/", **flags):
    return NetworkEvent(url=url, status=200, set_cookies=[CookieFlags(name=name, **flags)])


def _load(url, page="https://app.test"):
    return NetworkEvent(url=url, status=200, resource_type="image", page_origin=page)


def _found(*network, **options):
    return HeadersOracle().evaluate(_execution(*network, **options))


def test_oracle_is_registered_by_default():
    assert any(isinstance(oracle, HeadersOracle) for oracle in _DEFAULT_ORACLES)
    assert [f.oracle_id for f in evaluate(_execution(_page(HTML)))] == [MISSING_HEADERS]


# ------------------------------------------------------------------ missing headers


@pytest.mark.parametrize("headers, problem", [
    (HTML, "no Content-Security-Policy and no X-Content-Type-Options"),
    (HTML | {"x-frame-options": "DENY"}, "no Content-Security-Policy and no X-Content-Type-Options"),
    (HTML | {"x-content-type-options": "nosniff"}, "framing"),
    (HTML | {"content-security-policy": "default-src 'self'"}, "framing"),
])
def test_unprotected_page_is_reported(headers, problem):
    [finding] = _found(_page(headers))
    assert finding.oracle_id == MISSING_HEADERS and problem in finding.actual


@pytest.mark.parametrize("event", [
    _page(SAFE),
    _page(HTML | {"x-content-type-options": "nosniff", "x-frame-options": "SAMEORIGIN"}),
    _page({"content-type": "application/pdf"}),
    _page(HTML, status=302),
    _page(HTML, status=404),
    _page(None),  # older evidence, frames and API calls: headers were not captured
    _page(HTML, url="https://login.other.test/"),
    _page(HTML, url="https://evil-app.test/"),
])
def test_protected_or_out_of_scope_response_is_not_reported(event):
    assert _found(event) == []


@pytest.mark.parametrize("headers, protected", [
    ({}, False),
    ({"x-frame-options": "ALLOWALL"}, False),
    ({"x-frame-options": "deny"}, True),
    ({"content-security-policy": "frame-ancestors *"}, False),
    ({"content-security-policy": "frame-ancestors https:", "x-frame-options": "DENY"}, False),
    ({"content-security-policy": "frame-ancestors 'self' https://*.partner.test"}, True),
    ({"content-security-policy": "default-src 'self', frame-ancestors 'none'"}, True),
])
def test_framing_protection(headers, protected):
    assert framing_protected(headers) is protected


# -------------------------------------------------------------------- cookie flags


@pytest.mark.parametrize("name", ["sid", "connect.sid", "PHPSESSID", "JSESSIONID", "relay_session", "auth", "access_token"])
def test_unprotected_session_cookie_is_reported(name):
    [finding] = _found(_cookie(name))
    assert finding.oracle_id == COOKIE_FLAGS
    assert finding.actual == f"The session cookie '{name}' is set without HttpOnly, Secure, SameSite."


def test_each_missing_flag_is_named_and_secure_is_only_needed_on_https():
    assert "without Secure." in _found(_cookie("sid", http_only=True, same_site="Lax"))[0].actual
    assert "without HttpOnly." in _found(_cookie("sid", secure=True, same_site="Lax"))[0].actual
    assert "without SameSite." in _found(_cookie("sid", secure=True, http_only=True))[0].actual
    assert _found(_cookie("sid", http_only=True, secure=True, same_site="None")) == []
    assert _found(_cookie("sid", url="http://app.test/", http_only=True, same_site="Lax")) == []


@pytest.mark.parametrize("name", ["theme", "csrf_token", "XSRF-TOKEN", "_ga_session", "author", "inside", "cart"])
def test_other_cookies_are_not_session_cookies(name):
    assert _found(_cookie(name)) == []


def test_set_cookie_is_parsed_without_its_value():
    cookie = parse_set_cookie("sid=s3cr3t=; Path=/; httponly; SECURE; samesite=Strict")
    assert cookie == CookieFlags(name="sid", http_only=True, secure=True, same_site="Strict")
    assert "s3cr3t" not in cookie.model_dump_json()


def test_clearing_a_cookie_is_not_setting_one():
    past = format_datetime(datetime.now(UTC) - timedelta(days=1), usegmt=True)
    future = format_datetime(datetime.now(UTC) + timedelta(days=1), usegmt=True)
    for header in ("sid=; Path=/", "sid=x; Max-Age=0", f"sid=x; Expires={past}",
                   "sid=x; Expires=Thu, 01-Jan-1970 00:00:00 GMT"):
        assert parse_set_cookie(header) is None, header
    for header in (f"sid=x; Expires={future}", "sid=x; Expires=soon", f"sid=x; Max-Age=60; Expires={past}"):
        assert parse_set_cookie(header) is not None, header


# ------------------------------------------------------------------- mixed content

UPGRADED = ("Mixed Content: The page at 'https://app.test/shop' was loaded over HTTPS, but requested an insecure "
            "element 'http://img.test/a.png'. This request was automatically upgraded to HTTPS")


def test_http_resource_on_an_https_page_is_reported():
    [finding] = _found(_load("http://img.test/a.png?v=1"))
    assert finding.oracle_id == MIXED_CONTENT
    assert finding.actual == "The https page loads insecure content: http://img.test/a.png."


def test_image_the_browser_upgraded_is_reported_from_its_console_message():
    [finding] = _found(_load("https://img.test/a.png"), console=[UPGRADED])
    assert finding.oracle_id == MIXED_CONTENT and "http://img.test/a.png" in finding.actual


@pytest.mark.parametrize("event", [
    _load("https://img.test/a.png"),
    _load("http://img.test/a.png", page="http://app.test"),
    _load("http://img.test/a.png", page=None),  # a navigation, not a load by the page
    _load("http://img.test/a.png", page="https://ads.other.test"),
    _load("data:image/png;base64,AA"),
    _load("http://127.0.0.1:9000/helper"),
])
def test_secure_or_unrelated_load_is_not_mixed_content(event):
    assert _found(event) == []


def test_console_oracle_leaves_mixed_content_to_this_one():
    blocked = NetworkEvent(url="http://js.test/a.js", failed=True, failure="mixed-content", page_origin="https://app.test")
    execution = _execution(blocked)
    execution.result.evidence.console.append(ConsoleEvent(level="error", message=UPGRADED))
    assert ConsoleOracle().evaluate(execution) == []
    assert [f.oracle_id for f in HeadersOracle().evaluate(execution)] == [MIXED_CONTENT]


# --------------------------------------------------- one finding per origin per rule


def test_one_finding_per_origin_per_rule():
    findings = _found(
        _page(HTML), _page(HTML, url="https://app.test/a"), _page(HTML, url="https://api.app.test/"),
        _cookie("sid"), _cookie("sid"), _cookie("auth"), _load("http://x.test/1.png"), _load("http://x.test/2.png"))
    assert [f.oracle_id for f in findings] == [MISSING_HEADERS] * 2 + [COOKIE_FLAGS, MIXED_CONTENT]


def test_the_same_problem_in_different_cases_is_one_bug():
    first = _found(_page(HTML), case_id="one")
    second = _found(_page(HTML | {"x-frame-options": "DENY"}, url="https://app.test/a/b"), case_id="two")
    assert first[0].symptom_signature == second[0].symptom_signature
    assert len(deduplicate_findings([*first, *second])) == 1


def test_header_finding_is_not_merged_into_the_failure_of_the_test_that_saw_it():
    """Any test can see the missing headers; one that also hits a 500 must still give two bugs."""
    execution = _execution(_page(HTML), NetworkEvent(url="https://app.test/api/x", method="POST", status=500, step_index=0))
    execution.result.evidence.actual = "POST /api/x returned HTTP 500"
    findings = evaluate(execution)
    evidence = {finding.id: execution.result.evidence for finding in findings}
    groups = [{f.oracle_id for f in group} for group in deduplicate_findings(findings, evidence)]
    assert {MISSING_HEADERS} in groups and len(groups) == 2


@pytest.mark.parametrize("rule", RULE_IDS)
def test_reports_have_a_title_a_severity_and_a_repro_assertion(rule):
    assert human_title(rule, "x") != "x" and infer_severity(rule, "x") == "P2"
    source = playwright_codegen([], mode="repro", bug_id="B", oracle_id=rule)
    assert "  const argusSecurity" in source and "'Bug symptom absent: " in source
    assert "argusSecurity" not in playwright_codegen([], mode="repro", bug_id="B", oracle_id="http-status")


# --------------------------------------------------------- planted bugs, real browser

OPEN = [Step(action="wait", value="100")]
PLANTED = [
    ("demo-helpdesk", "HD-28", False, MISSING_HEADERS, "The page / was sent with no Content-Security-Policy"),
    ("demo-shop", "SH-23", False, COOKIE_FLAGS, "'pantry_sid' is set without HttpOnly, SameSite."),
    ("demo-shop", "SH-24", True, MIXED_CONTENT, "/static/img/cold-brew.svg"),
]


def _security(findings):
    return [finding for finding in findings if finding.oracle_id in RULE_IDS]


@pytest.mark.parametrize("app, flag, https, rule, text", PLANTED, ids=[bug[1] for bug in PLANTED])
def test_planted_bug_is_caught_in_four_of_five_replays(app, flag, https, rule, text, tmp_path):
    with demo_app(app, flag, https=https) as url:
        [original] = _security(run_case(url, OPEN, tmp_path, "original"))
        assert original.oracle_id == rule and text in original.actual
        caught = sum(
            any(f.symptom_signature == original.symptom_signature
                for f in run_case(url, OPEN, tmp_path, f"replay{index}"))
            for index in range(REPLAYS))
    print(f"{flag}: {caught}/{REPLAYS} replays")
    assert caught >= NEEDED
    # The cookie's name and flags are saved; its value is not.
    for saved in (tmp_path / "runs").rglob("network.json"):
        content = saved.read_text(encoding="utf-8")
        assert "pantry_sid=" not in content
        assert app != "demo-shop" or '"name": "pantry_sid"' in content


def test_https_shop_cookie_also_needs_secure(tmp_path):
    with demo_app("demo-shop", "SH-23", https=True) as url:
        [finding] = _security(run_case(url, OPEN, tmp_path, "https-cookie"))
    assert "'pantry_sid' is set without HttpOnly, Secure, SameSite." in finding.actual


SIGN_IN = [Step(action="fill", locator='role=textbox[name="Email"]', value="ada@example.test", timeout_ms=5000),
           Step(action="fill", locator="css=input[type=password]", value="correct-horse", timeout_ms=5000),
           Step(action="click", locator='role=button[name="Sign in"]', timeout_ms=5000),
           Step(action="click", locator='role=button[name="Sign out"]', timeout_ms=5000),
           Step(action="goto", value="/kb")]
VISIT = [Step(action="goto", value="/help"), Step(action="goto", value="/")]


@pytest.mark.parametrize("app, https, steps", [
    ("demo-helpdesk", False, SIGN_IN), ("demo-shop", False, VISIT), ("demo-shop", True, VISIT),
    ("sample-realworld", False, VISIT),
], ids=["helpdesk", "shop", "shop-https", "realworld"])
def test_clean_app_gives_no_finding(app, https, steps, tmp_path):
    with demo_app(app, "none", https=https) as url:
        assert run_case(url, steps, tmp_path, "clean") == []


@contextmanager
def _rig():
    server = runpy.run_path(str(REPO_ROOT / "apps" / "temporal-rig" / "serve.py"))["make_server"](0, "127.0.0.1")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_temporal_rig_sends_the_headers(tmp_path):
    with _rig() as url:
        assert _security(run_case(url, OPEN, tmp_path, "rig")) == []
