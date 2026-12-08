"""The planted functional and network/correlation bugs in apps/sample-realworld.

Each bug shows when its flag is on and is gone when it is off, and the clean app
passes every journey. Backend bugs are checked over HTTP; frontend and B-06 oracle
targets are verified in a real headless browser.
"""

from __future__ import annotations

import importlib.util
import json
import threading
import urllib.error
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

APP = Path(__file__).resolve().parents[3] / "apps" / "sample-realworld" / "app.py"


@contextmanager
def workbench(flags: str = "") -> Iterator[str]:
    spec = importlib.util.spec_from_file_location(f"workbench_{abs(hash(flags))}", APP)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.BUGS = module.BugRegistry(flags)
    module.reset_state()
    server = ThreadingHTTPServer(("127.0.0.1", 0), module.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def call(base: str, method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(base + path, data=data, method=method,
                                     headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            raw = response.read()
            return response.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as error:
        raw = error.read()
        return error.code, json.loads(raw) if raw else {}


SLUG = "/api/stories/welcome-to-the-workbench"


# ----------------------------------------------------------------- backend bugs

@pytest.mark.parametrize("flags, expected", [("", 5), ("BUG-FN-01", 6)])
def test_fn01_favorite_adds_two(flags, expected):
    with workbench(flags) as base:
        _, data = call(base, "POST", SLUG + "/favorite")
        assert data["story"]["favoritesCount"] == expected


@pytest.mark.parametrize("flags, status", [("", 422), ("BUG-FN-02", 201)])
def test_fn02_signup_accepts_invalid_email(flags, status):
    with workbench(flags) as base:
        code, _ = call(base, "POST", "/api/users", {"username": "ada", "email": "ada@", "password": "longenough"})
        assert code == status


@pytest.mark.parametrize("flags, status", [("", 401), ("BUG-FN-03", 500)])
def test_fn03_login_500_on_apostrophe(flags, status):
    with workbench(flags) as base:
        assert call(base, "POST", "/api/auth/session", {"username": "o'brien", "password": "whatever1"})[0] == status
        # Ordinary input is unaffected either way.
        assert call(base, "POST", "/api/auth/session", {"username": "mira", "password": "workbench1"})[0] == 200


@pytest.mark.parametrize("flags, tags", [("", ["welcome", "community"]), ("BUG-FN-04", ["welcome"])])
def test_fn04_edit_drops_last_tag(flags, tags):
    with workbench(flags) as base:
        code, data = call(base, "PUT", SLUG, {"title": "Welcome", "topics": "welcome, community"})
        assert code == 200 and data["story"]["tagList"] == tags


@pytest.mark.parametrize("flags, repeated", [("", False), ("BUG-FN-05", True)])
def test_fn05_page_two_repeats_last_item(flags, repeated):
    with workbench(flags) as base:
        first = [s["slug"] for s in call(base, "GET", "/api/stories?page=1")[1]["stories"]]
        second = [s["slug"] for s in call(base, "GET", "/api/stories?page=2")[1]["stories"]]
        assert (first[-1] in second) is repeated


def test_flags_are_reported_to_the_page_only_when_on():
    with workbench("") as base:
        assert call(base, "GET", "/api/stories")[1]["bugs"] == []
    with workbench("BUG-FN-06,BUG-FN-09") as base:
        assert call(base, "GET", "/api/stories")[1]["bugs"] == ["BUG-FN-06", "BUG-FN-09"]


def test_clean_api_journeys():
    with workbench("") as base:
        assert call(base, "POST", "/api/users", {"username": "ada", "email": "ada@example.com", "password": "longenough"})[0] == 201
        assert call(base, "POST", "/api/auth/session", {"username": "ada", "password": "longenough"})[0] == 200
        code, created = call(base, "POST", "/api/stories", {"title": "Hello", "topics": "a, b"})
        assert code == 201
        slug = created["story"]["slug"]
        assert call(base, "POST", f"/api/stories/{slug}/comments", {"body": "Nice"})[1]["commentsCount"] == 1
        assert call(base, "PUT", f"/api/stories/{slug}", {"title": "Hello", "topics": "a, b, c"})[1]["story"]["tagList"] == ["a", "b", "c"]
        pages = [call(base, "GET", f"/api/stories?page={n}")[1]["stories"] for n in (1, 2)]
        slugs = [s["slug"] for page in pages for s in page]
        assert len(slugs) == len(set(slugs)) == 9
        assert call(base, "DELETE", f"/api/stories/{slug}")[0] == 204
        assert call(base, "GET", f"/api/stories/{slug}")[0] == 404


# ---------------------------------------------------------------- frontend bugs

playwright = pytest.importorskip("playwright.sync_api")


@pytest.fixture(scope="module")
def browser():
    with playwright.sync_playwright() as p:
        instance = p.chromium.launch()
        yield instance
        instance.close()


@contextmanager
def page_on(browser, flags: str):
    with workbench(flags) as base:
        context = browser.new_context()
        page = context.new_page()
        page.goto(base + "/")
        page.get_by_role("button", name="Welcome to the Workbench", exact=True).wait_for()
        try:
            yield page
        finally:
            context.close()


def open_welcome(page):
    page.get_by_role("button", name="Welcome to the Workbench", exact=True).click()
    page.get_by_role("dialog").get_by_role("heading", name="Welcome to the Workbench", exact=True).wait_for()


@pytest.mark.parametrize("flags, heading", [("", "Comments (3)"), ("BUG-FN-06", "Comments (2)")])
def test_fn06_comment_count_not_updated(browser, flags, heading):
    with page_on(browser, flags) as page:
        open_welcome(page)
        page.get_by_label("Add a comment").fill("Lovely")
        page.get_by_role("button", name="Post comment").click()
        page.locator("#comment-list .comment").nth(2).wait_for()
        assert page.locator("#comments-heading").inner_text() == heading


@pytest.mark.parametrize("flags, warned", [("", True), ("BUG-FN-07", False)])
def test_fn07_unsaved_edits_lost(browser, flags, warned):
    with page_on(browser, flags) as page:
        open_welcome(page)
        page.get_by_role("button", name="Edit story").click()
        page.get_by_label("Story title").fill("Changed title")
        page.locator("#edit-close").click()
        assert page.locator("#unsaved-warning").is_visible() is warned
        assert page.locator("#edit-dialog").evaluate("d => d.open") is warned


@pytest.mark.parametrize("flags, message", [("", "Title is required."), ("BUG-FN-08", "")])
def test_fn08_no_message_for_empty_title(browser, flags, message):
    with page_on(browser, flags) as page:
        page.get_by_role("button", name="Write a story").click()
        page.get_by_role("button", name="Publish story").click()
        page.wait_for_timeout(400)
        assert page.locator("#title-error").inner_text() == message
        assert page.locator("#story-dialog .message").is_hidden()


@pytest.mark.parametrize("flags, visible", [("", False), ("BUG-FN-09", True)])
def test_fn09_deleted_story_stays_visible(browser, flags, visible):
    with page_on(browser, flags) as page:
        open_welcome(page)
        page.get_by_role("button", name="Delete story").click()
        page.locator("#article-dialog").wait_for(state="hidden")
        page.wait_for_timeout(300)
        assert page.locator('article[data-slug="welcome-to-the-workbench"]').count() == (1 if visible else 0)


def test_clean_ui_journeys(browser):
    with page_on(browser, "") as page:
        # Pagination: 8 stories, 5 per page, no repeats, correct button states.
        assert page.get_by_role("button", name="Previous").is_disabled()
        first = page.locator("article.story").evaluate_all("els => els.map(e => e.dataset.slug)")
        page.get_by_role("button", name="Next").click()
        page.get_by_text("Page 2 of 2").wait_for()
        second = page.locator("article.story").evaluate_all("els => els.map(e => e.dataset.slug)")
        assert len(first) == 5 and len(second) == 3 and not set(first) & set(second)
        assert page.get_by_role("button", name="Next").is_disabled()
        page.get_by_role("button", name="Previous").click()
        page.get_by_text("Page 1 of 2").wait_for()
        # Sign up, with a validation error first.
        page.get_by_role("button", name="Sign up").click()
        page.get_by_label("Choose a username").fill("ada")
        page.get_by_label("Email").fill("ada@")
        page.get_by_label("Choose a password").fill("longenough")
        page.get_by_role("button", name="Create account").click()
        page.get_by_text("Enter a valid email address.").wait_for()
        page.get_by_label("Email").fill("ada@example.com")
        page.get_by_role("button", name="Create account").click()
        page.get_by_text("Signed in as ada").wait_for()
        # Edit keeps every topic.
        open_welcome(page)
        page.get_by_role("button", name="Edit story").click()
        page.get_by_label("Story topics, separated by commas").fill("welcome, community, news")
        page.get_by_role("button", name="Save changes").click()
        page.locator("#article-topics .topic").nth(2).wait_for()
        assert page.locator("#article-topics .topic").all_inner_texts() == ["welcome", "community", "news"]
        # Publish a story.
        page.locator("#article-dialog [data-close]").click()
        page.get_by_role("button", name="Write a story").click()
        page.get_by_label("Title", exact=True).fill("Fresh story")
        page.get_by_role("button", name="Publish story").click()
        page.get_by_role("button", name="Fresh story", exact=True).wait_for()


# ------------------------------------------- PR-04 network / correlation bugs


def _b06_execute(base_url: str, steps_data: list[dict], network: list[dict], snapshots: list[str],
                 expected: str) -> list:
    from argus.oracles import Execution, evaluate
    from argus_contracts.models import (
        Evidence,
        NetworkEvent,
        Step,
        StepEvidence,
        TestCase,
        TestResult,
    )

    steps = [Step(**item) for item in steps_data]
    net_events = [NetworkEvent(**item) for item in network]
    step_evidence = [StepEvidence(step_index=idx, dom_snapshot=snap) for idx, snap in enumerate(snapshots)]
    evidence = Evidence(steps=steps, expected=expected, network=net_events, step_evidence=step_evidence)
    case = TestCase(id="tc-nw-check", journey="Network check", description="Verify B-06 target",
                    steps=steps, expected=expected)
    result = TestResult(test_id=case.id, verdict="PASS", evidence=evidence, duration_ms=1)
    return evaluate(Execution(test_case=case, result=result, target_url=base_url))


@pytest.mark.parametrize("flags, expected_status", [("", 200), ("BUG-NW-01", 500)])
def test_nw01_bookmark_api_status_flag_toggle(flags, expected_status):
    with workbench(flags) as base:
        code, data = call(base, "POST", SLUG + "/bookmark")
        assert code == expected_status
        if expected_status == 200:
            assert data["bookmarked"] is True


@pytest.mark.parametrize("flags, want_bug", [("", False), ("BUG-NW-01", True)])
def test_nw01_500_behind_success_toast_triggers_correlation_oracle(browser, flags, want_bug):
    with page_on(browser, flags) as page:
        captured: list[dict] = []
        page.on("response", lambda resp: captured.append({
            "url": resp.url,
            "method": resp.request.method,
            "status": resp.status,
            "step_index": 1,
            "resource_type": "fetch",
        }) if "/api/stories/" in resp.url and "/bookmark" in resp.url else None)

        before = page.locator("body").aria_snapshot()
        page.get_by_role("button", name="Bookmark Welcome to the Workbench", exact=True).click()
        page.locator("#toast:not([hidden])").wait_for()
        toast_text = page.locator("#toast").inner_text()
        after = page.locator("body").aria_snapshot()

        assert ("successfully" in toast_text) is want_bug
        assert [ev["status"] for ev in captured] == [500 if want_bug else 200]
        findings = _b06_execute(
            page.url,
            [{"action": "goto", "value": "/"}, {"action": "click", "locator": "role=button[name=Bookmark]"}],
            captured,
            [before, after],
            "Bookmark saves and reflects server outcome",
        )
        correlation_hits = [f for f in findings if f.oracle_id == "correlation"]
        assert bool(correlation_hits) is want_bug
        if want_bug:
            assert "HTTP 500" in correlation_hits[0].actual and "success message" in correlation_hits[0].actual


@pytest.mark.parametrize("flags, want_title", [("", "Updated Title"), ("BUG-NW-02", "Welcome to the Workbench")])
def test_nw02_stale_data_after_update_flag_toggle(flags, want_title):
    with workbench(flags) as base:
        code, put_data = call(base, "PUT", SLUG, {"title": "Updated Title", "topics": "welcome, community"})
        assert code == 200 and put_data["story"]["title"] == "Updated Title"
        list_data = call(base, "GET", "/api/stories?page=1")[1]["stories"]
        first = next(item for item in list_data if item["slug"] == "welcome-to-the-workbench")
        assert first["title"] == want_title


@pytest.mark.parametrize("flags, want_bug", [("", False), ("BUG-NW-02", True)])
def test_nw02_stale_feed_triggers_invariant_oracle(browser, flags, want_bug):
    with page_on(browser, flags) as page:
        responses = []
        page.on("response", lambda resp: responses.append(resp) if "/api/stories" in resp.url else None)
        open_welcome(page)
        page.get_by_role("button", name="Edit story").click()
        page.get_by_label("Story title").fill("Updated Workbench")
        with page.expect_response(lambda r: "/api/stories?page=" in r.url):
            page.get_by_role("button", name="Save changes").click()
        page.locator("#edit-dialog").wait_for(state="hidden")
        page.locator("#article-dialog [data-close]").click()
        page.wait_for_timeout(100)

        card_title = page.locator('article[data-slug="welcome-to-the-workbench"] h2').inner_text()
        assert card_title == ("Welcome to the Workbench" if want_bug else "Updated Workbench")

        recorded = [{
            "url": resp.url,
            "method": resp.request.method,
            "status": resp.status,
            "step_index": 2 if resp.request.method == "PUT" else 0,
            "resource_type": "fetch",
            "request_body": resp.request.post_data,
            "response_body": resp.text(),
        } for resp in responses]
        findings = _b06_execute(
            page.url,
            [
                {"action": "goto", "value": "/"},
                {"action": "fill", "locator": "role=textbox[name=Story title]", "value": "Updated Workbench"},
                {"action": "click", "locator": "role=button[name=Save changes]"},
            ],
            recorded,
            ["", "", ""],
            "Story feed reflects updated title",
        )
        invariant_hits = [f for f in findings if f.oracle_id == "invariant" and "PUT /api/stories" in f.actual]
        assert bool(invariant_hits) is want_bug


@pytest.mark.parametrize("flags, want_bug", [("", False), ("BUG-NW-04", True)])
def test_nw04_double_submit_creates_duplicates(browser, flags, want_bug):
    with page_on(browser, flags) as page:
        posts: list[dict] = []
        page.on("response", lambda resp: posts.append({
            "url": resp.url,
            "method": resp.request.method,
            "status": resp.status,
            "step_index": 2,
            "resource_type": "fetch",
            "request_body": resp.request.post_data,
        }) if resp.request.method == "POST" and resp.url.endswith("/api/stories") else None)

        page.get_by_role("button", name="Write a story").click()
        page.get_by_label("Title", exact=True).fill("Double Submit Story")
        page.get_by_role("button", name="Publish story").dblclick()
        page.locator("#story-dialog").wait_for(state="hidden")
        page.wait_for_timeout(250)

        cards = page.locator("article.story h2", has_text="Double Submit Story")
        assert cards.count() == (2 if want_bug else 1)
        assert len(posts) == (2 if want_bug else 1)

        findings = _b06_execute(
            page.url,
            [
                {"action": "goto", "value": "/"},
                {"action": "fill", "locator": "role=textbox[name=Title]", "value": "Double Submit Story"},
                {"action": "double_click", "locator": "role=button[name=Publish story]"},
            ],
            posts,
            ["", "", ""],
            "Double-clicking Publish story sends at most one request",
        )
        dup_hits = [f for f in findings if f.oracle_id == "correlation" and "2 times" in f.actual]
        assert bool(dup_hits) is want_bug
