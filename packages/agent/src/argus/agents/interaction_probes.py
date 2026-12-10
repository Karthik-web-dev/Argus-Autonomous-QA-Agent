"""Checks that act on a control or reload a page and watch what happens.

Like ``security_probes``: each returns (nothing found), raises ``AssertionError`` with a
readable reason, or raises the tester's ``TestStepInconclusive`` when there is nothing to judge.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import suppress
from typing import Any
from urllib.parse import urljoin, urlsplit

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Locator, Page
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from argus.oracles.reaction import control_label, is_blank, is_silent, shows_effect
from argus.perception.temporal import (
    TEMPORAL_OBSERVER_SCRIPT,
    page_content,
    settle_page,
)

Inconclusive = Callable[[str], Exception]
_WRITES = {"POST", "PUT", "PATCH", "DELETE"}
#: How long writes are held back, so the second Enter lands while the first is unanswered.
_HOLD_SECONDS = 0.8
#: How long a key press or click gets to show an effect.
_REACTION_SECONDS = 1.0
MISSING_NAME = "argus-no-such-page"


def _new_requests(requests: list[dict[str, Any]], start: int) -> list[dict[str, Any]]:
    return [event for event in requests[start:] if shows_effect(str(event.get("url", "")))]


async def assert_control_responds(page: Page, control: Locator, requests: list[dict[str, Any]],
                                  side_effects: list[str], inconclusive: Inconclusive, *, timeout_ms: int) -> None:
    """Click once; something must happen. The dead-control rule reads the same observer record."""
    start, url = len(requests), page.url
    await control.click(timeout=timeout_ms)
    await settle_page(page, timeout=3)
    if page.url.split("#")[0] != url.split("#")[0] or _new_requests(requests, start) or side_effects:
        return
    click = await page.evaluate("() => window.__argusTemporal ? window.__argusTemporal.lastClick() : null")
    if click is None:
        raise inconclusive("The click could not be observed, so its effect is unknown.")
    if click.get("changed"):
        return
    if not is_silent(click):
        raise inconclusive(f"Clicking {control_label(click['trigger'])} may work without a visible change.")
    for _ in range(20):  # the browser can announce a download or a new window late
        await page.wait_for_timeout(100)
        if side_effects:
            return
    raise AssertionError(f"Clicking {control_label(click['trigger'])} did nothing: no request was sent, and the "
                         "page, its address and the keyboard focus did not change")


_PARENT_PATHS_JS = """() => {
  const parents = [];
  for (const link of document.querySelectorAll('a[href]')) {
    const url = new URL(link.href, location.href);
    const parts = url.pathname.split('/').filter(Boolean);
    if (url.origin !== location.origin || parts.length < 2 || link.hasAttribute('download')) continue;
    const parent = '/' + parts.slice(0, -1).join('/') + '/';
    if (!parents.includes(parent)) parents.push(parent);
  }
  return parents.slice(0, 3);
}"""


async def assert_missing_page_explained(page: Page, *, timeout_ms: int) -> None:
    """Open addresses that cannot exist, next to the app's own pages; each must say so."""
    base = page.url
    for parent in [*await page.evaluate(_PARENT_PATHS_JS), "/"]:
        path, status = parent + MISSING_NAME, None
        try:
            response = await page.goto(urljoin(base, path), wait_until="domcontentloaded", timeout=timeout_ms)
            status = response.status if response is not None else None
        except PlaywrightTimeoutError:
            raise
        except PlaywrightError as exc:
            if "ERR_HTTP_RESPONSE_CODE_FAILURE" not in str(exc):
                raise
        await settle_page(page, timeout=2)
        content = await page_content(page)
        if content is not None and is_blank(content, status or 404):
            answer = f"HTTP {status}" if status else "an error"
            raise AssertionError(f"GET {path} returned {answer} and the page was empty")


async def assert_single_submit(page: Page, field: Locator, requests: list[dict[str, Any]],
                               inconclusive: Inconclusive, *, timeout_ms: int) -> None:
    """Press Enter twice quickly in a filled-in form: it must be sent once."""

    async def hold(route: Any) -> None:
        if route.request.method.upper() in _WRITES:
            await asyncio.sleep(_HOLD_SECONDS)
        with suppress(PlaywrightError):
            await route.continue_()

    await field.focus(timeout=timeout_ms)
    start = len(requests)
    await page.route("**/*", hold)
    try:
        await page.keyboard.press("Enter")
        await page.keyboard.press("Enter")
        await page.wait_for_timeout(int(_HOLD_SECONDS * 1000) + 700)
    finally:
        with suppress(PlaywrightError):
            await page.unroute("**/*", hold)
    sent = [(str(event.get("method", "")).upper(), str(event.get("url", "")), str(event.get("post_data") or ""))
            for event in _new_requests(requests, start) if str(event.get("method", "")).upper() in _WRITES]
    if not sent:
        raise inconclusive("Pressing Enter sent nothing, so there was no submission to repeat.")
    for write in sent:
        if sent.count(write) > 1:
            raise AssertionError(f"Pressing Enter twice quickly sent {write[0]} {urlsplit(write[1]).path} "
                                 f"{sent.count(write)} times")


_FOCUS_JS = """el => {
  el.focus();
  // Widgets such as menus and tab lists keep one Tab stop and move with the arrow keys.
  const composite = el.closest('[role=menu],[role=menubar],[role=tablist],[role=listbox],[role=radiogroup],'
    + '[role=tree],[role=grid],[role=treegrid],[role=toolbar]');
  return document.activeElement === el && (el.tabIndex >= 0 || !!composite);
}"""


async def _reacts(page: Page, requests: list[dict[str, Any]], act: Callable[[], Awaitable[None]]) -> bool:
    start = len(requests)
    read = "() => window.__argusTemporal.reactionKey()"
    before = await page.evaluate(read)
    await act()
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _REACTION_SECONDS
    while loop.time() < deadline:
        if _new_requests(requests, start):
            return True
        try:
            if await page.evaluate(read) != before:
                return True
        except PlaywrightError:
            return True  # the page is navigating away
        await asyncio.sleep(0.05)
    return False


async def assert_keyboard_operable(page: Page, control: Locator, name: str, requests: list[dict[str, Any]],
                                   inconclusive: Inconclusive, *, timeout_ms: int) -> None:
    """The control takes keyboard focus, and Enter does something if a click does."""
    await page.evaluate(TEMPORAL_OBSERVER_SCRIPT)
    if not await control.evaluate(_FOCUS_JS, timeout=timeout_ms):
        raise AssertionError(f"{name!r} cannot be reached with the keyboard (it takes no Tab focus)")
    await settle_page(page, timeout=1)
    if await _reacts(page, requests, lambda: page.keyboard.press("Enter")):
        return
    if await _reacts(page, requests, lambda: control.click(timeout=timeout_ms)):
        raise AssertionError(f"{name!r} works with a mouse click, but pressing Enter on it does nothing")
    raise inconclusive(f"Neither Enter nor a click on {name!r} had a visible effect to compare.")


def judge_reloads(first: list[str], second: list[str], third: list[str], inconclusive: Inconclusive) -> None:
    """Compare three reads of one list. Other users may edit it meanwhile; that is not a defect."""
    if first == second == third:
        return
    for before, after in ((first, second), (second, third)):
        if before != after and sorted(before) == sorted(after):
            moved = next(index for index, row in enumerate(before) if row != after[index])
            raise AssertionError("Reloading the page changed the order of the same items "
                                 f"[seen: {before[moved][:40]!r}, then {after[moved][:40]!r}]")
    if first == third:
        raise AssertionError("Reloading the page showed different items, and reloading again brought "
                             "the first ones back")
    raise inconclusive("The list's items changed between reloads, so something else may have edited them.")


#: Each row as [its own text, its links and buttons].
ROW_ACTIONS_JS = """selector => {
  const box = document.querySelector(selector);
  if (!box) return [];
  return [...box.children].filter(row => row.getClientRects().length).map(row => {
    const texts = [], walker = document.createTreeWalker(row, NodeFilter.SHOW_TEXT);
    for (let node = walker.nextNode(); node; node = walker.nextNode())
      if (!node.parentElement.closest('a, button, [role=button], select')) texts.push(node.nodeValue.trim());
    const actions = [...row.querySelectorAll('a[href], button, [role=button]')].map(el =>
      [el.getAttribute('href') || '', el.getAttribute('aria-label') || el.textContent.trim(),
       el.value || '', el.dataset.id || ''].join(' ').trim());
    return [texts.filter(Boolean).join(' '), actions.join(' | ')];
  });
}"""


def judge_row_actions(before: list[list[str]], after: list[list[str]]) -> int:
    """How many rows could be compared; raises when a row's links or buttons now belong to another."""
    old = {text: actions for text, actions in before if text}
    if len(old) != len(before) or len(old) < 2 or len(set(old.values())) != len(old):
        return 0  # the rows, or their actions, cannot be told apart
    compared = 0
    for text, actions in after:
        if text not in old:
            continue
        compared += 1
        if old[text] != actions:
            raise AssertionError("After sorting, a row's links or buttons belong to a different item "
                                 f"[seen: {text[:40]!r} had {old[text][:60]!r}, now {actions[:60]!r}]")
    return compared
