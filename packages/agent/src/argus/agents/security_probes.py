"""Security assertions that need more than one page action (Bug-01).

Each probe either returns (nothing found), raises ``AssertionError`` with a readable
reason (the defect is shown), or raises the tester's ``TestStepInconclusive`` when the
page gives it nothing to test, so a missing precondition never becomes a bug report.

All probes stay on the target's own origin. The one deliberate off-site address,
``example.invalid``, can never resolve, and the run's navigation guard aborts any
navigation to it anyway.
"""

from __future__ import annotations

import asyncio
import json
import re
import urllib.error
import urllib.request
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode, urlsplit

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Page

UNTRUSTED_ORIGIN = "https://example.invalid"
REDIRECT_PROBE = f"{UNTRUSTED_ORIGIN}/argus-redirect-probe"
REDIRECT_PATHS = ("/login", "/signin", "/sign-in", "/logout", "/auth/login")
REDIRECT_PARAMS = ("next", "redirect", "redirect_uri", "return_to", "returnTo", "returnUrl", "continue", "url")

_MUTATIONS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_API_COLLECTION = re.compile(r"/api/(?:[\w-]+/)*[A-Za-z][\w-]*$")
_PRIVATE_KEYS = frozenset({"owner", "email", "user", "user_id", "userid", "customer", "requester",
                           "account", "account_id"})
_SESSION_COOKIE = re.compile(r"sess|token|auth|jwt|login", re.IGNORECASE)
_PRIVATE_PROBES = ("/account", "/profile", "/settings", "/me", "/dashboard",
                   "/api/me", "/api/session", "/api/user", "/api/account")
_PROTECTED_LINK = re.compile(
    r"/(account|accounts|dashboard|settings|profile|admin|billing|orders|my[-_][\w-]+|me)(?:/|$)",
    re.IGNORECASE,
)
_SIGN_OUT = re.compile(r"\b(?:sign|log)\s*-?\s*out\b|\blogout\b", re.IGNORECASE)
_MAX_COLLECTIONS = 5
_MAX_IDS = 3


@dataclass(frozen=True)
class Fetched:
    status: int
    body: str


def _origin(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


def _same_origin(url: str, origin: str) -> bool:
    return _origin(url) == origin


def _fetch_sync(url: str, cookie: str | None, timeout: float) -> Fetched:
    request = urllib.request.Request(url, headers={"Accept": "application/json, text/html"})
    if cookie:
        request.add_header("Cookie", cookie)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return Fetched(response.status, response.read(200_000).decode("utf-8", "replace"))
    except urllib.error.HTTPError as error:
        return Fetched(error.code, error.read(200_000).decode("utf-8", "replace"))
    except (urllib.error.URLError, OSError):
        return Fetched(0, "")


async def fetch(url: str, *, cookie: str | None = None, timeout: float = 5.0) -> Fetched:
    """GET ``url`` outside the browser, with exactly the cookies given (none by default)."""
    return await asyncio.to_thread(_fetch_sync, url, cookie, timeout)


def _is_sign_out_response(response: Any) -> bool:
    request = response.request
    return request.method != "GET" or request.is_navigation_request()


def _json(text: str) -> Any:
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return None


def _object_ids(data: Any) -> list[str]:
    """Ids of the first list of objects in a JSON body (``{"tickets": [{"id": 1}, ...]}``)."""
    queue = [data]
    while queue:
        node = queue.pop(0)
        if isinstance(node, list):
            ids = [str(item["id"]) for item in node
                   if isinstance(item, dict) and isinstance(item.get("id"), int | str) and str(item["id"]).strip()]
            if ids:
                return ids[:_MAX_IDS]
            queue.extend(node)
        elif isinstance(node, dict):
            queue.extend(node.values())
    return []


def _private_object(data: Any, object_id: str) -> str | None:
    """The owner-like key of the object with ``object_id`` in a JSON body, if there is one."""
    queue = [data]
    while queue:
        node = queue.pop(0)
        if isinstance(node, dict):
            if str(node.get("id")) == object_id:
                owner = next((key for key in node if key.casefold() in _PRIVATE_KEYS), None)
                if owner:
                    return owner
            queue.extend(node.values())
        elif isinstance(node, list):
            queue.extend(node)
    return None


# ----------------------------------------------------------------------- IDOR


async def assert_idor_isolation(page: Page, requests: Sequence[dict[str, Any]],
                                inconclusive: Callable[[str], Exception]) -> None:
    """An owned object must not be readable by a request without its owner's session.

    Uses the API collections the page itself loaded (``GET /api/tickets``), takes object ids
    from them, and asks for each object (``GET /api/tickets/<id>``) with no cookies at all.
    An answer that contains the object and an owner field (email, owner, user, ...) means
    any visitor, and so any other account, can read it.
    """
    origin = _origin(page.url)
    collections: list[str] = []
    for event in requests:
        url = str(event.get("url", ""))
        path = urlsplit(url).path.rstrip("/")
        if (str(event.get("method", "")).upper() == "GET" and _same_origin(url, origin)
                and _API_COLLECTION.search(path) and path not in collections):
            collections.append(path)
    probed = 0
    for path in collections[:_MAX_COLLECTIONS]:
        listing = await fetch(origin + path, cookie=await _cookie_header(page, origin))
        for object_id in _object_ids(_json(listing.body)):
            detail = f"{path}/{object_id}"
            answer = await fetch(origin + detail)
            if answer.status in (401, 403) or (200 <= answer.status < 300):
                probed += 1
            if 200 <= answer.status < 300:
                owner = _private_object(_json(answer.body), object_id)
                if owner:
                    raise AssertionError(
                        f"GET {detail} returned a private object (it has an '{owner}' field) to a request "
                        "with no session at all, so any account can read objects it does not own"
                    )
    if not collections:
        raise inconclusive("The page loaded no API collection, so there is no object id to probe.")
    if not probed:
        raise inconclusive("No per-object API route answered for the ids this page listed.")


async def _cookie_header(page: Page, origin: str) -> str:
    cookies = await page.context.cookies(origin)
    return "; ".join(f"{cookie['name']}={cookie['value']}" for cookie in cookies)


# --------------------------------------------------------------- open redirect


class _NoFollow(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def _first_hop_sync(url: str, timeout: float) -> tuple[int, str]:
    """Status and Location of one GET, without following redirects."""
    opener = urllib.request.build_opener(_NoFollow)
    try:
        with opener.open(url, timeout=timeout) as response:
            return response.status, response.headers.get("Location", "")
    except urllib.error.HTTPError as error:
        return error.code, error.headers.get("Location", "") if error.headers else ""
    except (urllib.error.URLError, OSError):
        return 0, ""


async def assert_no_open_redirect(page: Page, inconclusive: Callable[[str], Exception], *,
                                  timeout_ms: int = 10000) -> None:
    """Sign-in and sign-out routes must not send the browser to an address from the query string.

    Each route is first asked over HTTP without following redirects, so a route the app
    does not have is skipped quietly (no 404 in the browser console) and a server-side
    redirect off-site is caught directly. Routes that exist are then opened in the browser
    to catch redirects done by page script.
    """
    origin = _origin(page.url)
    query = urlencode({name: REDIRECT_PROBE for name in REDIRECT_PARAMS})
    attempted: list[str] = []

    def on_request(request: Any) -> None:
        with suppress(PlaywrightError):
            if request.is_navigation_request() and urlsplit(request.url).hostname == "example.invalid":
                attempted.append(request.url)

    existing = 0
    page.on("request", on_request)
    try:
        for path in REDIRECT_PATHS:
            url = f"{origin}{path}?{query}"
            status, location = await asyncio.to_thread(_first_hop_sync, url, timeout_ms / 1000)
            if status in (0, 404, 405):
                continue
            existing += 1
            if 300 <= status < 400 and urlsplit(location).hostname == "example.invalid":
                # Let the browser try too, so the evidence shows the (blocked) off-site hop.
                with suppress(PlaywrightError):
                    await page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
                raise AssertionError(
                    f"{path}?next=... answered HTTP {status} with Location {location}: it redirects to an "
                    "untrusted address taken from the query string (open redirect)"
                )
            with suppress(PlaywrightError):
                await page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
                await page.wait_for_timeout(300)  # a script-driven redirect may follow the load
            if attempted:
                raise AssertionError(
                    f"{path}?next=... sent the browser to {attempted[0]}, an untrusted address taken "
                    "from the query string (open redirect)"
                )
    finally:
        page.remove_listener("request", on_request)
    if not existing:
        raise inconclusive("The app has none of the usual sign-in or sign-out routes to probe for redirects.")


# ----------------------------------------------------------------------- CSRF


async def assert_csrf_protected(page: Page, requests: Sequence[dict[str, Any]],
                                inconclusive: Callable[[str], Exception]) -> None:
    """Replay the state-changing request the last click sent, as if from another site."""
    origin = _origin(page.url)
    mutations = [event for event in requests
                 if str(event.get("method", "")).upper() in _MUTATIONS
                 and _same_origin(str(event.get("url", "")), origin)]
    if not mutations:
        raise inconclusive("The action sent no state-changing request, so there is nothing to replay cross-site.")
    event = mutations[0]
    headers = {"Origin": UNTRUSTED_ORIGIN, "Referer": f"{UNTRUSTED_ORIGIN}/",
               "Sec-Fetch-Site": "cross-site"}
    if event.get("content_type"):
        headers["Content-Type"] = str(event["content_type"])
    method = str(event["method"]).upper()
    response = await page.request.fetch(str(event["url"]), method=method, headers=headers,
                                        data=event.get("post_data") or None, fail_on_status_code=False)
    if response.status < 400:
        path = urlsplit(str(event["url"])).path
        raise AssertionError(
            f"{method} {path} was accepted (HTTP {response.status}) when sent from another site "
            f"(Origin {UNTRUSTED_ORIGIN}) with the user's cookies: no CSRF token or origin check"
        )


# ------------------------------------------------------------- session expiry


async def assert_session_invalidated(page: Page, inconclusive: Callable[[str], Exception]) -> None:
    """After signing out, the old session cookie must stop opening signed-in content."""
    origin = _origin(page.url)
    cookies = [c for c in await page.context.cookies(origin) if _SESSION_COOKIE.search(c["name"])]
    if not cookies:
        raise inconclusive("Signing in set no session cookie, so there is no token to test.")
    token = "; ".join(f"{cookie['name']}={cookie['value']}" for cookie in cookies)

    candidates = list(_PRIVATE_PROBES)
    with suppress(PlaywrightError):
        hrefs = await page.locator("a[href]").evaluate_all("links => links.map(link => link.href)")
        for href in hrefs:
            path = urlsplit(href).path
            if _same_origin(href, origin) and _PROTECTED_LINK.search(path) and path not in candidates:
                candidates.insert(0, path)
    probe: tuple[str, Fetched] | None = None
    for path in candidates:
        signed_in = await fetch(origin + path, cookie=token)
        if signed_in.status != 200:
            continue
        anonymous = await fetch(origin + path)
        if signed_in.body != anonymous.body:
            probe = (path, signed_in)
            break
    if probe is None:
        raise inconclusive("No page or API showed different content once signed in.")

    for role in ("button", "link"):
        control = page.get_by_role(role, name=_SIGN_OUT)  # type: ignore[arg-type]
        if await control.count():
            break
    else:
        raise inconclusive("Signing in showed no sign-out control.")
    # Wait for the sign-out itself to be answered (a POST/DELETE, or the navigation of a
    # /logout link). "networkidle" alone returns at once when the page was already idle,
    # so on a slow machine the old cookie could be re-checked before the server saw it.
    with suppress(PlaywrightError):
        async with page.expect_response(_is_sign_out_response, timeout=5000):
            await control.first.click(timeout=5000)
    with suppress(PlaywrightError):
        await page.wait_for_load_state("networkidle", timeout=2000)

    path, signed_in = probe
    after = await fetch(origin + path, cookie=token)
    if after.status == 200 and after.body == signed_in.body:
        raise AssertionError(
            f"After signing out, the old session cookie still opens {path} with the signed-in content: "
            "the server never ended the session"
        )
