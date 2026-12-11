from __future__ import annotations

import asyncio
import json
import math
import re
import unicodedata
import weakref
from collections.abc import Callable
from contextlib import suppress
from typing import Any
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit
from uuid import uuid4

from argus_contracts.artifacts import RunArtifactLayout
from argus_contracts.models import Evidence, RunEvent
from playwright.async_api import CDPSession, Locator, Page
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from argus import config
from argus.browser.session import BrowserSession
from argus.cancellation import is_cancelled
from argus.evidence.recorder import EvidenceRecorder
from argus.perception.a11y import resolve_semantic_locator
from argus.perception.temporal import (
    BLANK_GRACE_SECONDS,
    collect_temporal,
    confirm_stuck,
    page_content,
    settle_page,
)
from argus.safety.guard import (
    ActionGuard,
    GuardDecision,
    get_run_guard,
    install_navigation_guard,
)
from argus.spec.data_factory import TestDataFactory
from argus.state.test_case import Step, TestCase

# Routes that should never show content to a logged-out visitor.
_PROTECTED_PATH = re.compile(
    r"/(account|accounts|dashboard|settings|profile|admin|billing|orders|my[-_][\w-]+|me)(?:/|$)",
    re.IGNORECASE,
)


_THRESHOLD_MAX_ADDS = 20
_TOTAL = re.compile(r"\b(?:sub)?total\b[^\d\n$€£]{0,24}[$€£]\s?(\d[\d,]*(?:\.\d+)?)", re.IGNORECASE)


async def _shown_total(page: Page) -> float | None:
    """The largest amount labelled as a total or subtotal on the page."""
    amounts = [float(value.replace(",", "")) for value in _TOTAL.findall(await page.locator("body").inner_text())]
    return max(amounts) if amounts else None


class TestStepInconclusive(RuntimeError):
    """The current page lacks the data needed to evaluate a step reliably."""


_INTERACTION_PROBES = frozenset({"assert_control_responds", "assert_missing_page_explained",
                                 "assert_single_submit", "assert_keyboard_operable",
                                 "assert_refresh_consistent", "assert_row_identity"})
_MULTI_REQUEST_PROBES = _INTERACTION_PROBES | {
    "assert_idor_isolation", "assert_no_open_redirect", "assert_csrf_protected", "assert_session_invalidated"}
#: Start of ``Evidence.actual`` when the browser, not the app under test, ended the case.
BROWSER_LOST = "Browser stopped responding"
# Room per case, and per step on top of its own timeout, for loading, settling and evidence.
_CASE_GRACE_SECONDS = 60.0
_STEP_GRACE_SECONDS = 15.0


def browser_lost(evidence: Evidence) -> bool:
    return evidence.actual.startswith(BROWSER_LOST)


async def execute_case(session: BrowserSession, case: TestCase, layout: RunArtifactLayout,
                       **options: Any) -> tuple[str, Evidence, int]:
    """Run one case; a crashed or frozen page makes it INCONCLUSIVE instead of hanging the run.

    Many Playwright calls (``evaluate``, for one) have no timeout and never return once the
    page's process is gone. Options are those of ``_execute_case``.
    """
    from argus.spec.parser import _bounded_step

    loop = asyncio.get_running_loop()
    started = loop.time()
    crashed = asyncio.Event()
    session.page.on("crash", lambda _page: crashed.set())
    limit = _CASE_GRACE_SECONDS + sum(
        _bounded_step(step).timeout_ms / 1000 + _STEP_GRACE_SECONDS for step in case.steps)
    work = asyncio.ensure_future(_execute_case(session, case, layout, **options))
    crash = asyncio.ensure_future(crashed.wait())
    try:
        await asyncio.wait({work, crash}, timeout=limit, return_when=asyncio.FIRST_COMPLETED)
        if work.done():
            return work.result()
    finally:
        crash.cancel()
        if not work.done():
            work.cancel()
            await asyncio.wait({work}, timeout=5)
    reason = "its page crashed" if crashed.is_set() else f"no result within {limit:.0f} s"
    return "INCONCLUSIVE", Evidence(
        steps=case.steps, expected=case.expected, actual=f"{BROWSER_LOST}: {reason}.", failure_kind="setup",
    ), int((loop.time() - started) * 1000)


async def _execute_case(session: BrowserSession, case: TestCase, layout: RunArtifactLayout,
                       *, initial_url: str | None = None,
                       synthetic_values: tuple[str, ...] = (),
                       data_factory: TestDataFactory | None = None,
                       on_action: Callable[[dict[str, Any]], None] | None = None,
                       step_delay_ms: int = 0,
                       guard: ActionGuard | None = None,
                       record_replay: bool = False,
                       replay_worker_id: int | None = None,
                       on_replay_events: Callable[[list[dict[str, Any]]], None] | None = None,
                       save_replay: bool = True,
                       ) -> tuple[str, Evidence, int]:
    started = asyncio.get_running_loop().time()
    page = session.page
    # Enforce step timeout bounds wherever the case came from, not only at parse time.
    from argus.spec.parser import _bounded_step

    case = case.model_copy(update={"steps": [_bounded_step(step) for step in case.steps]})
    factory = data_factory or TestDataFactory()
    preparation_error = None
    try:
        prepared = factory.prepare(case)
        case = prepared.test_case
    except ValueError as exc:
        prepared = None
        preparation_error = f"Test data preparation failed: {type(exc).__name__}: {exc}"
    recorder = EvidenceRecorder(
        session, layout, case.id, case.steps, expected=case.expected,
        synthetic_values=(
            *synthetic_values,
            *(prepared.synthetic_values if prepared is not None else ()),
        ),
    )
    actual = "Journey completed."
    verdict = "PASS"
    failure_kind: str | None = None
    failed_step_index: int | None = None
    try:
        if preparation_error:
            raise ValueError(preparation_error)
        assert prepared is not None
        await factory.reset(prepared)
    except Exception as exc:  # noqa: BLE001 - reset hooks are user-provided and failures become setup results.
        verdict = "INCONCLUSIVE"
        failure_kind = "setup"
        actual = (
            preparation_error
            or f"Test data reset failed: {type(exc).__name__}: {exc}"
        )
    # D-07: one guard per run. Steps are checked below; the network layer also aborts
    # any top-level navigation off the allowed domains (link clicks, page redirects).
    from argus.models import BudgetExceeded
    from argus.safety.budget import (
        CredentialStore,
        get_run_budget,
        get_run_credentials,
    )

    budget = get_run_budget(layout.run_dir.name)
    credential_store = get_run_credentials(layout.run_dir.name) or CredentialStore.from_env()
    recorder.redactor.secret_values.update(credential_store.values())
    guard = guard or get_run_guard(layout.run_dir.name, initial_url)
    await install_navigation_guard(session.context, guard)
    if record_replay:
        # C-08: only the case's own run saves a replay. The gate records some of its re-runs
        # for the live view with save_replay=False, so they never overwrite it.
        from argus.config import settings

        if settings.replay_enabled:
            await recorder.attach_replay(worker_id=replay_worker_id,
                                         max_bytes=int(settings.replay_max_mb * 1024 * 1024),
                                         on_events=on_replay_events, save=save_replay)
    if initial_url:
        recorder.current_step_index = None
        if verdict == "PASS":
            try:
                await page.goto(initial_url, wait_until="domcontentloaded", timeout=30000)
                # Let the page's own start-up API calls finish, so step 0 does not abort
                # them (an aborted fetch would otherwise look like a failed resource load).
                await recorder.settle()
            except PlaywrightError as exc:
                verdict, actual = "FAIL", f"{type(exc).__name__}: {exc}"
                failure_kind = "setup"
    if verdict == "PASS" and recorder.replay is not None and _cursor_glide_enabled():
        # Put the pointer on the page from the start, so the live mirror and replays
        # show a cursor before the first click, not only once something is clicked.
        with suppress(PlaywrightError):
            viewport = page.viewport_size or {"width": 1280, "height": 720}
            rest = (viewport["width"] * 0.5, viewport["height"] * 0.55)
            await page.mouse.move(*rest)
            _MOUSE_POSITIONS[page] = rest
    console_baseline = len(session.console)
    request_baseline = len(session.requests)
    # Per-step temporal data for the temporal oracles (loaders, feedback text, reveals).
    timeline: list[dict] = []
    # What each page opened by the case showed, and how soon (blank-error-page, perf-slow-response).
    pages: list[dict] = []
    page_grace = max(BLANK_GRACE_SECONDS, config.settings.slow_response_ms / 1000 + 2)
    if verdict == "PASS" and (content := await page_content(page, page_grace)) is not None:
        pages.append({"step_index": None, "page": content})
    # Results of a click that happen outside the page (for the dead-control rule).
    side_effects: list[str] = []
    for kind in ("download", "popup", "filechooser"):
        page.on(kind, lambda _event, kind=kind: side_effects.append(kind))
    for step_index, step in enumerate(case.steps):
        if verdict != "PASS":
            break
        if is_cancelled(layout.run_dir.name):
            verdict, actual = "INCONCLUSIVE", "Run stopped by user before this step."
            break
        if budget is not None:
            try:
                budget.record_step(phase="test")
            except BudgetExceeded as exc:
                verdict, actual = "INCONCLUSIVE", f"Stopped cleanly: {exc}"
                failure_kind, failed_step_index = "setup", step_index
                break
        decision = await _guard_step(guard, step, page.url)
        if not decision.allowed:
            verdict = "INCONCLUSIVE"
            actual = f"Blocked by safety policy ({decision.policy}): {decision.reason}"
            failure_kind, failed_step_index = "setup", step_index
            layout.append_event(RunEvent(
                id=uuid4().hex, run_id=layout.run_dir.name, agent="tester",
                correlation_id=case.id, type="action",
                payload={"phase": "failed", "step_index": step_index, "action": step.action,
                         "verdict": verdict, "duration_ms": 0,
                         "blocked_by": decision.policy, "reason": decision.reason},
            ))
            break
        action_started = asyncio.get_running_loop().time()
        side_effects = []
        documents_before = _documents(session)
        action = await _action_payload(page, step, step_index, case)
        layout.append_event(RunEvent(
            id=uuid4().hex, run_id=layout.run_dir.name, agent="tester",
            correlation_id=case.id, type="action",
            payload={"phase": "started", **action},
        ))
        if on_action is not None:
            on_action(action)
        if (recorder.replay is not None and _cursor_glide_enabled()
                and not step.action.startswith("assert") and "x" in action):
            # Move a real mouse to the target along a curved path. rrweb records these
            # moves, so the live mirror and replays show the cursor travelling instead
            # of jumping (a Playwright click alone emits no intermediate mousemove).
            # The watched case (it has a demo delay) moves slowly; other workers briefly.
            await _glide_mouse(page, action["x"], action["y"], watched=step_delay_ms > 0)
        elif step_delay_ms > 0:
            # Demo pacing: let viewers see the cursor land before the action fires.
            await asyncio.sleep(step_delay_ms / 1000)
        await recorder.begin_step(
            step_index, _step_element(page, step),
            step=step,
            sensitive=bool(
                step.value
                and (
                    step.value in recorder.redactor.secret_values
                    or CredentialStore.has_placeholder(step.value)
                )
            ),
        )
        try:
            # A wait step sleeps for its full timeout_ms, so give it a grace
            # period; otherwise it always races its own deadline and fails.
            deadline_ms = step.timeout_ms + (1000 if step.action == "wait" else 0)
            async with asyncio.timeout(deadline_ms / 1000):
                await _run_step(
                    page, step, cdp_session=session.cdp_session, session=session,
                    console_baseline=console_baseline, request_baseline=request_baseline,
                    missing_page_is_a_gap=not case.id.startswith("playbook-"),
                    credential_store=credential_store, side_effects=side_effects,
                )
        except TestStepInconclusive as exc:
            verdict, actual = "INCONCLUSIVE", str(exc)
            failure_kind, failed_step_index = "setup", step_index
        except (TimeoutError, PlaywrightTimeoutError) as exc:
            failed_step_index = step_index
            if step.action in _MULTI_REQUEST_PROBES:
                # These raise AssertionError when they see the problem. Running out of time
                # only means the probe did not finish.
                verdict, failure_kind = "INCONCLUSIVE", "timeout"
                actual = f"The check {step.action} did not finish within {step.timeout_ms} ms."
            elif step.action == "assert" or step.action.startswith("assert_"):
                verdict = "FAIL"
                failure_kind = "assertion"
                if step.action == "assert":
                    looked_for = step.value or step.locator
                    actual = (f"Assertion at step {step_index} was not satisfied within {step.timeout_ms} ms: "
                              f"expected text {looked_for!r} was not visible on the page.")
                else:
                    detail = str(exc) or f"{step.action} {step.locator}".strip()
                    actual = f"Assertion at step {step_index} was not satisfied within {step.timeout_ms} ms: {detail}"
            else:
                verdict = "INCONCLUSIVE"
                failure_kind = "timeout"
                detail = str(exc) or f"{step.action} {step.locator}".strip()
                actual = f"Step {step_index} timed out after {step.timeout_ms} ms: {detail}"
        except Exception as exc:  # noqa: BLE001 - action failures must be recorded as test results.
            verdict, actual = "FAIL", f"{type(exc).__name__}: {exc}"
            failure_kind = "assertion" if step.action == "assert" or step.action.startswith("assert_") else "interaction"
            failed_step_index = step_index
        if verdict == "PASS" and step.action in _SETTLE_AFTER:
            # Let the page finish reacting (requests, animations, status messages) before
            # the next step, instead of acting on a half-updated page.
            await settle_page(page, timeout=_settle_timeout())
        chunk = await collect_temporal(page)
        if chunk:
            timeline.append({"step_index": step_index, **chunk, "side_effects": side_effects})
        if _documents(session) != documents_before and (content := await page_content(page, page_grace)) is not None:
            pages.append({"step_index": step_index, "page": content})
        await recorder.finish_step(step_index, navigated=step.action == "goto")
        layout.append_event(RunEvent(
            id=uuid4().hex, run_id=layout.run_dir.name, agent="tester",
            correlation_id=case.id, type="action",
            payload={
                "phase": "completed" if verdict == "PASS" else "failed",
                "step_index": step_index,
                "action": step.action,
                "verdict": verdict,
                "duration_ms": int((asyncio.get_running_loop().time() - action_started) * 1000),
            },
        ))
        if verdict != "PASS":
            break
    # Restore per-case emulation even when an interaction failed partway through.
    if any(step.action == "set_offline" for step in case.steps):
        with suppress(PlaywrightError):
            await page.context.set_offline(False)
    if any(step.action == "throttle_network" for step in case.steps) and session.cdp_session is not None:
        with suppress(PlaywrightError):
            await session.cdp_session.send("Network.emulateNetworkConditions", {
                "offline": False,
                "latency": 0,
                "downloadThroughput": -1,
                "uploadThroughput": -1,
                "connectionType": "none",
            })
    # A loader still spinning at the end gets until the stuck threshold to finish.
    confirmed = await confirm_stuck(page, timeline[-1] if timeline else None)
    if confirmed:
        timeline.append({"step_index": timeline[-1]["step_index"], **confirmed})
    timeline.extend(pages)
    evidence = await recorder.finish(
        actual=actual, failure_kind=failure_kind, failed_step_index=failed_step_index,
    )
    elapsed = int((asyncio.get_running_loop().time() - started) * 1000)
    if timeline:
        evidence = evidence.model_copy(update={"animation_timeline": timeline})
    return verdict, evidence, elapsed


#: Actions after which the page may still be reacting; asserts and waits do their own waiting.
_SETTLE_AFTER = frozenset({"goto", "click", "double_click", "fill", "type_text", "press", "hover",
                           "back", "reload", "set_viewport"})


async def _guard_step(guard: ActionGuard, step: Step, current_url: str) -> GuardDecision:
    """Check a step against the guard, briefly waiting out a rate-limit denial."""
    decision = guard.check(step, current_url=current_url)
    waited = 0.0
    while not decision.allowed and decision.policy == "rate_limit" and waited < 5.0:
        pause = min(max(decision.retry_after, 0.05), 5.0 - waited)
        await asyncio.sleep(pause)
        waited += pause
        decision = guard.check(step, current_url=current_url)
    return decision


async def _action_payload(page: Page, step: Step, step_index: int, case: TestCase) -> dict[str, Any]:
    locator = step.locator or "target element"
    rationale = {
        "goto": "Open the page required for this journey.",
        "click": f"Activate {locator} to continue the {case.journey} journey.",
        "fill": f"Enter test data into {locator} for the {case.journey} journey.",
        "hover": f"Inspect the controls revealed by {locator}.",
        "wait": "Allow the page to settle before continuing.",
        "assert": f"Check the expected result: {locator}.",
    }.get(step.action, f"Run the {step.action.replace('_', ' ')} check for the {case.journey} journey.")
    payload: dict[str, Any] = {
        "action": step.action,
        "locator": step.locator,
        "step_index": step_index,
        "rationale": rationale,
    }
    element = _step_element(page, step)
    if element is not None:
        try:
            try:
                await element.first.scroll_into_view_if_needed(timeout=500)
            except PlaywrightError:
                pass
            # Overlay only: never wait for an element that may not exist yet
            # (the default 30 s wait made every failing assert stall the run).
            box = await element.first.bounding_box(timeout=750)
            viewport = await page.evaluate("() => ({width: innerWidth, height: innerHeight})")
            if box is not None:
                payload.update({
                    "x": box["x"] + box["width"] / 2,
                    "y": box["y"] + box["height"] / 2,
                    "width": box["width"],
                    "height": box["height"],
                    "viewport_width": viewport["width"],
                    "viewport_height": viewport["height"],
                })
        except PlaywrightError:
            # The action still runs and reports its locator error; the overlay is optional.
            pass
    return payload


# Text an app shows when a basket, list or form has nothing in it.
_EMPTY_STATE = re.compile(
    r"\b(is empty|are empty|empty (?:basket|cart|bag|list)|0 items?|no items|nothing (?:here|yet|added|in))\b",
    re.IGNORECASE)
# Above this many characters, type_text inserts the text at once instead of key by key.
_LONG_TEXT = 500
_WRITE_METHODS = {"POST", "PUT", "PATCH"}
# A page telling the user their unfinished input is kept ("Draft saved", "Autosaved draft").
_DRAFT_SAVED = re.compile(
    r"\bdraft\b[^.\n]{0,40}\b(saved|kept|stored)\b|\b(saved|autosaved)\b[^.\n]{0,20}\bdraft\b",
    re.IGNORECASE)
# Requests a form submission makes; page assets loading do not count.
_SUBMIT_RESOURCES = {"fetch", "xhr", "document"}
# Text that tells the user their submission went through.
_SUCCESS_TEXT = re.compile(
    r"\b(saved|created|submitted|sent|placed|success(?:ful(?:ly)?)?|thank(?:s| you)|confirmed|subscribed)\b",
    re.IGNORECASE)
# Query parameters that set how many items one list page holds.
_PAGE_SIZE_PARAMS = ("limit", "per_page", "page_size", "pagesize", "pageSize", "size", "count", "take")
# Text a list shows when a page has nothing on it ("No matches", "Page 9 does not exist").
_NOTHING_HERE = re.compile(
    r"\b(no (?:matches|results|items|tickets|products|entries|records)|nothing (?:here|found)|"
    r"does(?:n't| not) exist|out of range|not found|no such page|page \d+ of \d+ is empty)\b",
    re.IGNORECASE)
# A sort option's direction: newest/latest first is descending, oldest first ascending.
_SORT_DIRECTION = (
    (re.compile(r"\b(newest|latest|most recent|high(?:est)? to low|z\s*[-–]\s*a|descending)\b", re.IGNORECASE), "desc"),
    (re.compile(r"\b(oldest|earliest|low(?:est)? to high|a\s*[-–]\s*z|ascending)\b", re.IGNORECASE), "asc"),
)

# The page's main list: the visible container with the most visible items. Returns a CSS
# selector for it (so it can be found again once it is empty) and the items' text.
_FIND_LIST_JS = """() => {
  const shown = el => el.getClientRects().length && getComputedStyle(el).visibility !== 'hidden';
  const path = el => {
    if (el.id) return '#' + CSS.escape(el.id);
    const parts = [];
    for (let node = el; node && node !== document.body; node = node.parentElement) {
      if (node.id) { parts.unshift('#' + CSS.escape(node.id)); break; }
      const same = [...node.parentElement.children].filter(c => c.tagName === node.tagName);
      parts.unshift(node.tagName.toLowerCase() + (same.length > 1 ? `:nth-of-type(${same.indexOf(node) + 1})` : ''));
    }
    return parts.join(' > ');
  };
  let best = null;
  for (const box of document.querySelectorAll('tbody, ul, ol, [role=list], [role=rowgroup], [role=grid], .grid, [class*=list]')) {
    if (!shown(box) || box.closest('nav, header, footer, form')) continue;
    const items = [...box.children].filter(c => shown(c) && c.innerText.trim());
    if (items.length >= 2 && (!best || items.length > best.items.length)) best = {box, items};
  }
  if (!best) return null;
  return {selector: path(best.box), rows: best.items.map(i => i.innerText.replace(/\\s+/g, ' ').trim())};
}"""
_LIST_ROWS_JS = """selector => {
  const box = document.querySelector(selector);
  if (!box) return [];
  return [...box.children].filter(c => c.getClientRects().length && c.innerText.trim())
    .map(c => c.innerText.replace(/\\s+/g, ' ').trim());
}"""
# The first item's visible text, one entry per text node so neighbouring elements never run
# together ("View" + "Archive"), and without button labels, which are not the item's data.
_FIRST_ROW_TEXTS_JS = """selector => {
  const box = document.querySelector(selector);
  const row = box && [...box.children].find(c => c.getClientRects().length && c.innerText.trim());
  if (!row) return [];
  const texts = [], walker = document.createTreeWalker(row, NodeFilter.SHOW_TEXT);
  for (let node = walker.nextNode(); node; node = walker.nextNode()) {
    const parent = node.parentElement;
    if (parent.getClientRects().length && !parent.closest('button, [role=button], select')) texts.push(node.nodeValue);
  }
  return texts;
}"""
# Is the row holding ``marker`` laid out sanely: no sideways page overflow, and every
# control in the row on screen and not covered?
_LONG_ROW_JS = """marker => {
  // The element whose own text holds the marker (a cell may also hold other elements).
  const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  let hit = null;
  for (let node = walker.nextNode(); node; node = walker.nextNode()) {
    if (node.nodeValue.includes(marker) && node.parentElement.getClientRects().length) { hit = node.parentElement; break; }
  }
  if (!hit) return null;
  const row = hit.closest('tr, li, article, [role=row], [role=listitem]') || hit.parentElement;
  if (document.documentElement.scrollWidth > innerWidth + 1) return {ok: false, why: 'makes the page scroll sideways'};
  window.scrollBy(0, row.getBoundingClientRect().top - innerHeight / 3);
  for (const control of row.querySelectorAll('button, a[href], [role=button]')) {
    const r = control.getBoundingClientRect();
    const x = r.left + r.width / 2, y = r.top + r.height / 2;
    const top = x >= 0 && x <= innerWidth && y >= 0 && y <= innerHeight ? document.elementFromPoint(x, y) : null;
    if (!top || (top !== control && !control.contains(top)))
      return {ok: false, why: `pushes '${(control.innerText || control.getAttribute('aria-label') || 'a control').trim()}' out of reach`};
  }
  return {ok: true, why: ''};
}"""


# Read (arg null) or restore (arg = what was read) the values of the field's form-mates.
# Only fields that are now empty are restored, with input events so frameworks notice.
_FORM_RESTORE_JS = """(field, saved) => {
  const form = field.form || field.closest('form') || document;
  const fields = [...form.querySelectorAll('input, textarea, select')]
    .filter(el => el !== field && !['hidden', 'submit', 'button', 'checkbox', 'radio', 'file'].includes(el.type));
  if (saved === null) return fields.map(el => el.value);
  fields.forEach((el, index) => {
    if (saved[index] && !el.value) {
      el.value = saved[index];
      el.dispatchEvent(new Event('input', {bubbles: true}));
      el.dispatchEvent(new Event('change', {bubbles: true}));
    }
  });
  return null;
}"""


# Ids used more than once. For each: the tags sharing it and, when a <label for=id> exists
# and a form field is among the later ones, that label's text and the field it misses.
_DUPLICATE_IDS_JS = """() => {
  const byId = new Map();
  for (const el of document.querySelectorAll('[id]')) {
    if (!el.id) continue;
    (byId.get(el.id) || byId.set(el.id, []).get(el.id)).push(el);
  }
  const out = [];
  for (const [id, els] of byId) {
    if (els.length < 2) continue;
    const label = [...document.querySelectorAll('label')].find(l => l.htmlFor === id);
    const field = els.slice(1).find(e => ['INPUT', 'SELECT', 'TEXTAREA'].includes(e.tagName));
    out.push({id, tags: els.map(e => e.tagName.toLowerCase()),
              label: label && field ? label.textContent.trim().slice(0, 60) : '',
              field: field ? field.tagName.toLowerCase() : ''});
  }
  return out;
}"""


_SEARCH_NAME = re.compile(r"search|filter|find", re.IGNORECASE)


async def _search_list_for(page: Page, term: str, timeout_ms: int) -> bool:
    """Type ``term`` into the page's search box and submit it. False if there is none."""
    box = page.locator("input[type=search], [role=searchbox]").or_(
        page.get_by_role("textbox", name=_SEARCH_NAME)).first
    try:
        if not await box.is_visible():
            return False
        await box.fill(term, timeout=timeout_ms)
        await box.press("Enter", timeout=timeout_ms)
    except PlaywrightError:
        return False
    with suppress(PlaywrightTimeoutError):
        await page.wait_for_load_state("networkidle", timeout=min(timeout_ms, 3000))
    await page.wait_for_timeout(300)
    return True


def _row_action_name(locator: str) -> str:
    """'Archive ticket #2040' -> 'Archive ticket': the action, without the row it was found on."""
    name = _locator_name(locator)
    return re.sub(r"\s*(?:#\s*)?\d[\w-]*\s*$", "", name).strip() or name


def _first_row_action(page: Page, locator: str) -> Locator:
    """The row action on whichever row is first now. The row it was found on may be gone
    (archived by an earlier run), so a replay acts on the current first row instead."""
    name, action = _locator_name(locator), _row_action_name(locator)
    role = re.match(r"role=(\w+)", locator or "")
    if action == name or role is None:
        return _semantic_locator(page, locator)
    return page.get_by_role(role.group(1), name=re.compile("^" + re.escape(action))).first  # type: ignore[arg-type]


def _sort_key(row: str, direction_words: str) -> float | str | None:
    """What a sort option orders by, read from one row: a date or number for
    newest/oldest and price-style options, otherwise the row's leading text."""
    if re.search(r"newest|latest|recent|oldest|earliest", direction_words, re.IGNORECASE):
        found = re.search(r"\d{4}-\d{2}-\d{2}", row) or re.search(r"#\s?(\d+)", row)
        if found:
            return found.group(1) if found.re.groups else found.group(0)
        return None
    if re.search(r"low|high|price|cheap", direction_words, re.IGNORECASE):
        number = re.search(r"(\d+(?:[.,]\d+)?)", row.replace(",", ""))
        return float(number.group(1)) if number else None
    return row.casefold()


async def _sort_options(page: Page, select) -> list[str]:
    return [label.strip() for label in await select.evaluate(
        "el => [...el.options].map(o => o.label || o.textContent)")]


async def _list_snapshot(page: Page, selector: str | None) -> tuple[str | None, list[str]]:
    with suppress(PlaywrightTimeoutError):
        await page.wait_for_load_state("networkidle", timeout=2000)
    await page.wait_for_timeout(150)
    if selector:
        return selector, await page.evaluate(_LIST_ROWS_JS, selector)
    found = await page.evaluate(_FIND_LIST_JS)
    return (found["selector"], found["rows"]) if found else (None, [])


# How long the slow-network check holds back each write's response.
_SLOW_RESPONSE_MS = 3000

# Is the control on screen and the topmost thing at its centre (not clipped or covered)?
_REACHABLE_JS = """el => {
  // Scroll the page only: scrollIntoView would also scroll a clipping container sideways
  // and bring a hidden button back into view.
  const box = el.getBoundingClientRect();
  window.scrollBy(0, box.top + box.height / 2 - innerHeight / 2);
  const r = el.getBoundingClientRect();
  const x = r.left + r.width / 2, y = r.top + r.height / 2;
  if (!r.width || !r.height || x < 0 || y < 0 || x > innerWidth || y > innerHeight)
    return {ok: false, why: 'is off-screen'};
  const top = document.elementFromPoint(x, y);
  if (!top || (top !== el && !el.contains(top)))
    return {ok: false, why: top ? 'is covered by ' + (top.id ? '#' + top.id : top.tagName.toLowerCase()) : 'is clipped'};
  return {ok: true, why: ''};
}"""

# Other text fields of the target's form, by label, with their current values.
_FORM_VALUES_JS = """el => {
  const form = el.closest('form');
  if (!form) return null;
  const skip = ['password', 'hidden', 'checkbox', 'radio', 'submit', 'button', 'file', 'reset', 'image'];
  const label = f => (f.labels && f.labels[0] ? f.labels[0].innerText.trim()
    : (f.getAttribute('aria-label') || f.name || f.id));
  return [...form.querySelectorAll('input, textarea')]
    .filter(f => f !== el && !skip.includes((f.type || '').toLowerCase()) && f.getClientRects().length)
    .map(f => ({name: label(f), value: f.value}));
}"""

# Which required fields of the target's form are empty, and which fields are marked invalid.
_FORM_ERRORS_JS = """el => {
  const form = el.closest('form');
  if (!form) return null;
  const fields = [...form.querySelectorAll('input, textarea, select')].filter(f =>
    f.getClientRects().length && !['hidden', 'submit', 'button', 'reset', 'image'].includes((f.type || '').toLowerCase()));
  const label = f => (f.labels && f.labels[0] ? f.labels[0].innerText.trim()
    : (f.getAttribute('aria-label') || f.name || f.id));
  const required = f => f.required || f.getAttribute('aria-required') === 'true';
  const flagged = f => f.getAttribute('aria-invalid') === 'true';
  const missing = fields.filter(f => required(f) && !f.value);
  return {
    missing: missing.map(label),
    unflagged: missing.filter(f => !flagged(f)).map(label),
    wrong: fields.filter(f => flagged(f) && f.value && f.checkValidity()).map(label),
    flagged: fields.filter(flagged).length,
  };
}"""

# A same-origin page to leave for, so Back has somewhere to come back from.
_OTHER_PAGES_JS = """() => {
  const here = location.pathname;
  return [...new Set([...document.querySelectorAll('a[href]')].map(a => a.href))].filter(href => {
    try {
      const url = new URL(href);
      return url.origin === location.origin && url.pathname !== here
        && !/log\\s*-?out|sign\\s*-?out|delete|remove/i.test(href);
    } catch { return false; }
  });
}"""


def _locator_name(locator: str) -> str:
    """The accessible name inside ``role=x[name="..."]``, or the locator itself."""
    return locator.split('name="', 1)[-1].split('"', 1)[0] if 'name="' in locator else locator


async def _answered_writes(page: Page, session: BrowserSession, requests_before: int,
                           responses_before: int, timeout_ms: int) -> list[tuple[str, str, int]]:
    """Writes sent since the baselines that succeeded, as (method, url, status).

    "networkidle" resolves at once on a page that was already idle, so it does not wait
    for a request a click just started; wait for the writes' own responses instead."""
    await page.wait_for_timeout(150)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + min(timeout_ms, 3000) / 1000
    while True:
        writes = {str(event.get("url")): str(event.get("method", "")).upper()
                  for event in session.requests[requests_before:]
                  if str(event.get("method", "")).upper() in _WRITE_METHODS}
        answered = {str(event.get("url")) for event in session.responses[responses_before:]}
        if set(writes) <= answered or loop.time() >= deadline:
            break
        await page.wait_for_timeout(50)
    await page.wait_for_timeout(150)  # let the page render its reaction (an error note)
    return [(writes[str(event.get("url"))], str(event.get("url")), event["status"])
            for event in session.responses[responses_before:]
            if str(event.get("url")) in writes and isinstance(event.get("status"), int)
            and 200 <= event["status"] < 300]


async def _shows_error(page: Page) -> bool:
    """A visible error the user can read: an alert or error note with text, or a field
    marked invalid. Hidden, empty alert containers (common in dialogs) do not count."""
    return bool(await page.evaluate("""() => [...document.querySelectorAll(
        '[role=alert], .error, .note.error, .field-error, [aria-invalid=true]')].some(el => {
          const box = el.getBoundingClientRect();
          const shown = box.width > 0 && box.height > 0 && getComputedStyle(el).visibility !== 'hidden';
          return shown && (el.getAttribute('aria-invalid') === 'true' || el.textContent.trim().length > 0);
        })"""))


_MOUSE_POSITIONS: weakref.WeakKeyDictionary[Page, tuple[float, float]] = weakref.WeakKeyDictionary()


def _settle_timeout() -> float:
    return config.settings.settle_timeout_ms / 1000


def _cursor_glide_enabled() -> bool:
    return config.settings.cursor_glide


async def _glide_mouse(page: Page, x: float, y: float, *, watched: bool) -> None:
    """Move the real mouse to (x, y) like a person would: a gentle arc, eased, with a
    small overshoot that settles onto the target. Duration grows with distance."""
    start_x, start_y = _MOUSE_POSITIONS.get(page, (x - 160, y + 90))
    dx, dy = x - start_x, y - start_y
    distance = math.hypot(dx, dy)
    if distance < 2:
        _MOUSE_POSITIONS[page] = (x, y)
        return
    if watched:
        duration = min(900.0, 380.0 + distance * 0.45)
    else:
        duration = min(260.0, 120.0 + distance * 0.12)
    # Control point off to one side of the straight line gives the arc.
    bend = min(90.0, distance * 0.18) * (1 if (int(start_x + start_y) // 7) % 2 else -1)
    ctrl_x = start_x + dx * 0.5 - dy / distance * bend
    ctrl_y = start_y + dy * 0.5 + dx / distance * bend
    overshoot = min(10.0, distance * 0.04) if watched else 0.0
    end_x, end_y = x + dx / distance * overshoot, y + dy / distance * overshoot
    frames = max(6, int(duration / 16))
    loop = asyncio.get_running_loop()
    started = loop.time()
    try:
        for frame in range(1, frames + 1):
            t = frame / frames
            eased = 1 - (1 - t) ** 3  # fast start, slow landing
            inv = 1 - eased
            px = inv * inv * start_x + 2 * inv * eased * ctrl_x + eased * eased * end_x
            py = inv * inv * start_y + 2 * inv * eased * ctrl_y + eased * eased * end_y
            await page.mouse.move(px, py)
            delay = started + duration * t / 1000 - loop.time()
            if delay > 0:
                await asyncio.sleep(delay)
        if overshoot:
            await asyncio.sleep(0.04)
            await page.mouse.move(x, y, steps=3)
    except PlaywrightError:
        return
    _MOUSE_POSITIONS[page] = (x, y)


async def _point_at_link(page: Page, url: str) -> None:
    with suppress(PlaywrightError, asyncio.TimeoutError):
        handles = await page.locator("a[href]").evaluate_all(
            "(links, url) => links.map((link, i) => [i, link.href === url]).filter(p => p[1]).map(p => p[0])",
            url)
        if not handles:
            return
        target = page.locator("a[href]").nth(handles[0])
        await target.scroll_into_view_if_needed(timeout=1500)
        box = await target.bounding_box(timeout=1500)
        if box:
            await _glide_mouse(page, box["x"] + box["width"] / 2, box["y"] + box["height"] / 2, watched=True)
            await page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
            await asyncio.sleep(0.6)


def _step_element(page: Page, step: Step):
    if step.action in {"click", "double_click", "assert_double_submit", "assert_empty_action_rejected", "assert_input_rejected", "assert_inputs_kept", "assert_all_errors_shown", "assert_optional_submits", "assert_draft_kept", "assert_sort_order", "assert_sort_repeatable", "assert_pages_distinct", "assert_filter_resets_page", "assert_stale_row_action", "assert_offline_feedback", "assert_mobile_layout", "assert_back_mid_flow", "assert_refresh_mid_flow", "fill", "type_text", "hover", "press", "assert_invalid", "assert_password_masked", "assert_value_length", "assert_numeric_value", "assert_input_value", "assert_sort_stability", "assert_numeric_boundary", "assert_control_responds", "assert_single_submit", "assert_keyboard_operable", "assert_row_identity", "assert_threshold_message"} and step.locator:
        return _semantic_locator(page, step.locator)
    if step.action == "assert":
        return _assert_target(page, step)
    return None


_HTML_TAGS = ("a|article|aside|body|button|dialog|div|footer|form|h[1-6]|header|img|input|label|li|main|"
              "nav|ol|p|section|select|span|table|tbody|td|textarea|th|tr|ul")
# role=/css= engines, #id, .class, [attr], or a known tag optionally followed by [attr], .class, #id or :pseudo.
_SELECTOR_SHAPE = re.compile(rf"^(role=|css=|text=|xpath=|//|[#.\[]|(?:{_HTML_TAGS})(?:[\[.#:]|$))", re.IGNORECASE)


def _assert_target(page: Page, step: Step):
    """Visible-text assertion, or element visibility when the target is a selector.

    Models sometimes write ``assert img[src]`` or ``assert body``; searching for
    that literal text can never pass, so treat selector-shaped targets as elements.
    """
    if step.value:
        return page.get_by_text(step.value, exact=False)
    target = step.locator.strip()
    if target.startswith("text="):
        return page.get_by_text(target.removeprefix("text=").strip("'\""), exact=False)
    if target.startswith("role="):
        return _semantic_locator(page, target)
    if " " not in target and _SELECTOR_SHAPE.match(target):
        return page.locator(target)
    return page.get_by_text(target, exact=False)


def _documents(session: BrowserSession) -> int:
    return sum(event.get("resource_type") == "document" for event in session.requests)


async def _run_interaction_probe(page: Page, step: Step, session: BrowserSession | None,
                                 side_effects: list[str]) -> None:
    from argus.agents import interaction_probes as probes

    if step.action == "assert_missing_page_explained":
        await probes.assert_missing_page_explained(page, timeout_ms=step.timeout_ms)
    elif step.action == "assert_refresh_consistent":
        selector, first = await _list_snapshot(page, None)
        if selector is None:
            raise TestStepInconclusive("No list with items on this page.")
        reads = [first]
        for _ in range(2):
            await page.reload(wait_until="domcontentloaded", timeout=step.timeout_ms)
            reads.append((await _list_snapshot(page, selector))[1])
        probes.judge_reloads(*reads, TestStepInconclusive)
    elif step.action == "assert_row_identity":
        control = _semantic_locator(page, step.locator)
        selector, _ = await _list_snapshot(page, None)
        if selector is None:
            raise TestStepInconclusive("No list with items on this page.")
        is_select = await control.evaluate("el => el.tagName === 'SELECT'")
        sorts = (await _sort_options(page, control))[:4] if is_select else ["", ""]
        before, compared = await page.evaluate(probes.ROW_ACTIONS_JS, selector), 0
        for option in sorts:
            if is_select:
                await control.select_option(label=option, timeout=step.timeout_ms)
            else:
                await control.click(timeout=step.timeout_ms)
            await _list_snapshot(page, selector)
            after = await page.evaluate(probes.ROW_ACTIONS_JS, selector)
            if after != before:
                compared += probes.judge_row_actions(before, after)
            before = after
        if not compared:
            raise TestStepInconclusive("No row with its own link or button could be followed through a sort.")
    else:
        if session is None:
            raise TestStepInconclusive("Request telemetry is unavailable for this check.")
        target, options = _semantic_locator(page, step.locator), {"timeout_ms": step.timeout_ms}
        if step.action == "assert_control_responds":
            await probes.assert_control_responds(page, target, session.requests, side_effects,
                                                 TestStepInconclusive, **options)
        elif step.action == "assert_single_submit":
            await probes.assert_single_submit(page, target, session.requests, TestStepInconclusive, **options)
        else:
            await probes.assert_keyboard_operable(page, target, _locator_name(step.locator), session.requests,
                                                  TestStepInconclusive, **options)


async def _run_step(page: Page, step: Step, *, cdp_session: CDPSession | None = None,
                    session: BrowserSession | None = None, console_baseline: int = 0,
                    request_baseline: int = 0, missing_page_is_a_gap: bool = False,
                    credential_store: Any = None, side_effects: list[str] | None = None) -> None:
    """``missing_page_is_a_gap``: a 404 on goto ends the case INCONCLUSIVE. On for
    model-written journeys; off for playbook probes, where a 404 can be the expected answer
    (e.g. a logged-out check of /account on an app that has no such page)."""
    if step.action == "goto":
        destination = step.value or step.locator
        try:
            response = await page.goto(urljoin(page.url, destination), wait_until="domcontentloaded",
                                       timeout=step.timeout_ms)
        except PlaywrightError as exc:
            if "ERR_HTTP_RESPONSE_CODE_FAILURE" not in str(exc):
                raise
            # An error status with no body at all; the blank-error-page rule reports it.
            raise TestStepInconclusive(f"The server answered {destination} with an error and an empty page.") from exc
        if missing_page_is_a_gap and response is not None and response.status == 404:
            # A journey that opens a page the app does not have (often a route a model
            # guessed from a vague spec, e.g. /signin on a shop) cannot check its claim.
            # That is a gap in coverage, not a defect, so it must not become a bug report.
            raise TestStepInconclusive(
                f"The page {destination} does not exist (HTTP 404), so this journey's expectation "
                "could not be checked. If the spec expects this page, check the URL."
            )
    elif step.action == "wait":
        await page.wait_for_timeout(min(step.timeout_ms, 10000))
    elif step.action == "assert":
        await _assert_target(page, step).first.wait_for(state="visible", timeout=step.timeout_ms)
    elif step.action == "assert_no_broken_images":
        if await page.locator("img").count() == 0:
            raise TestStepInconclusive("This page has no images to check.")
        broken = await page.locator("img").evaluate_all(
            "images => images.filter(image => image.currentSrc && image.complete && image.naturalWidth === 0)"
            ".map(image => image.currentSrc)"
        )
        if broken:
            raise AssertionError(f"Broken images found: {', '.join(broken[:5])}")
    elif step.action == "assert_internal_links":
        links = await page.locator("a[href]").evaluate_all(
            "links => [...new Set(links.map(link => link.href).filter(href => {"
            "try { return new URL(href).origin === location.origin; } catch { return false; }"
            "}))]"
        )
        if not links:
            raise TestStepInconclusive("This page has no same-origin links to check.")
        semaphore = asyncio.Semaphore(8)

        async def check_link(url: str):
            async with semaphore:
                try:
                    response = await page.context.request.get(url, timeout=step.timeout_ms)
                    return url, response.status, None
                except PlaywrightError as exc:
                    return url, None, exc

        results = await asyncio.gather(*(check_link(url) for url in links[:50]))
        failures = [f"{url}: HTTP {status}" if error is None else
                    f"{url}: request failed ({type(error).__name__})"
                    for url, status, error in results
                    if error is not None or (status is not None and status >= 400)]
        broken = [url for url, status, error in results
                  if error is not None or (status is not None and status >= 400)]
        if broken and page in _MOUSE_POSITIONS:
            # Point at the broken link on screen, so the replay shows which one failed.
            await _point_at_link(page, broken[0])
        if failures:
            raise AssertionError(f"Internal links failed ({len(failures)}): {'; '.join(failures[:5])}")
    elif step.action == "assert_no_console_errors":
        errors = [event for event in (session.console if session else [])
                  if event.get("type") == "error"]
        if errors:
            message = str(errors[0].get("text", "browser console error"))
            raise AssertionError(f"Browser console errors found: {message[:300]}")
    elif step.action == "assert_invalid":
        locator = _semantic_locator(page, step.locator)
        invalid = await locator.evaluate(
            "element => element.getAttribute('aria-invalid') === 'true' || "
            "(typeof element.checkValidity === 'function' && !element.checkValidity())"
        )
        if not invalid:
            raise AssertionError(f"Expected {step.locator} to be invalid after the attempted input")
    elif step.action == "assert_password_masked":
        locator = _semantic_locator(page, step.locator)
        field_type = await locator.get_attribute("type")
        value = await locator.input_value()
        visible_text = await page.locator("body").inner_text()
        if field_type != "password" or (value and value in visible_text):
            raise AssertionError("Password input is not masked or its value is visible in page text")
    elif step.action == "assert_value_length":
        locator = _semantic_locator(page, step.locator)
        actual_length = len(await locator.input_value())
        try:
            expected_length = int(step.value or "")
        except ValueError as exc:
            raise ValueError("assert_value_length requires an integer value") from exc
        if actual_length != expected_length:
            raise AssertionError(f"Expected input length {expected_length}, found {actual_length}")
    elif step.action == "assert_numeric_value":
        locator = _semantic_locator(page, step.locator)
        actual = await locator.input_value()
        try:
            actual_number = float(actual)
            expected_number = float(step.value or "")
        except ValueError as exc:
            raise AssertionError(f"Expected numeric input {step.value!r}, found {actual!r}") from exc
        if actual_number != expected_number:
            raise AssertionError(f"Expected numeric input {expected_number}, found {actual_number}")
    elif step.action == "assert_numeric_boundary":
        locator = _semantic_locator(page, step.locator)
        state = await locator.evaluate("""element => ({
          type: (element.type || '').toLowerCase(), value: element.value,
          parsedFinite: Number.isFinite(element.valueAsNumber), badInput: !!element.validity?.badInput,
          rangeOverflow: !!element.validity?.rangeOverflow, rangeUnderflow: !!element.validity?.rangeUnderflow,
          valid: typeof element.checkValidity === 'function' ? element.checkValidity() : true
        })""")
        if state["type"] != "number":
            raise TestStepInconclusive("Numeric boundary input is not a native number field.")
        if state["badInput"]:
            raise AssertionError("Numeric boundary input remained in an invalid browser parse state")
        if state["value"] and not state["parsedFinite"]:
            raise AssertionError("Numeric input has no finite browser numeric value")
        if state["value"] and (state["rangeOverflow"] or state["rangeUnderflow"]) and state["valid"]:
            raise AssertionError("Browser reports an out-of-range numeric value as valid")
    elif step.action == "assert_input_value":
        locator = _semantic_locator(page, step.locator)
        actual = await locator.input_value()
        if actual != (step.value or ""):
            raise AssertionError(f"Input value was not preserved: expected {step.value!r}, found {actual!r}")
    elif step.action == "assert_no_new_console_errors":
        errors = [event for event in (session.console[console_baseline:] if session else [])
                  if event.get("type") == "error"]
        if errors:
            raise AssertionError(f"New browser error after test input: {str(errors[0].get('text', ''))[:300]}")
    elif step.action == "assert_no_unsafe_markup":
        unsafe = await page.evaluate("""() => {
          const scripts = [...document.scripts].filter(node => /alert\\s*\\(\\s*1\\s*\\)/i.test(node.textContent || ''));
          const images = [...document.images].filter(node => node.getAttribute('src') === 'x'
            && /alert\\s*\\(\\s*1\\s*\\)/i.test(node.getAttribute('onerror') || ''));
          return scripts.length + images.length;
        }""")
        if unsafe:
            raise AssertionError("Untrusted test payload produced executable script or image markup")
    elif step.action == "assert_empty_state":
        text = (await page.locator("body").inner_text()).casefold()
        markers = ("no results", "no matches", "nothing found", "no articles", "no items")
        if not any(marker in text for marker in markers):
            raise AssertionError("No recognizable empty-state message appeared after the zero-result filter")
    elif step.action == "assert_no_text_overflow":
        overflow = await page.locator("li, [role=listitem], tr, td, th, a").evaluate_all(
            "nodes => nodes.filter(node => node.getClientRects().length && "
            "(node.innerText || node.textContent || '').trim().length >= 80 && "
            "node.scrollWidth > node.clientWidth + 1).map(node => (node.innerText || node.textContent || '').trim().slice(0, 100))"
        )
        if overflow:
            raise AssertionError(f"Long list text overflows its container: {overflow[0]!r}")
        long_items = await page.locator("li, [role=listitem], tr, td, th, a").evaluate_all(
            "nodes => nodes.some(node => node.getClientRects().length && "
            "(node.innerText || node.textContent || '').trim().length >= 80)"
        )
        if not long_items:
            raise TestStepInconclusive("No long list item is present to check for overflow.")
    elif step.action == "assert_named_control":
        missing = await page.locator("a, button, input:not([type=hidden]), textarea, select, [role=button], [role=link]").evaluate_all(
            "nodes => nodes.filter(node => node.getClientRects().length && "
            "!((node.getAttribute('aria-label') || '').trim() || "
            "(node.labels && [...node.labels].map(label => label.innerText.trim()).filter(Boolean).join(' ')) || "
            "(node.getAttribute('aria-labelledby') || '').split(/\\s+/).map(id => document.getElementById(id)?.innerText.trim() || '').filter(Boolean).join(' ') || "
            "(node.innerText || node.textContent || '').trim() || "
            "(['button','submit','reset','image'].includes((node.type || '').toLowerCase()) ? (node.value || '').trim() : '') || "
            "(node.getAttribute('alt') || '').trim() || "
            "(node.getAttribute('placeholder') || '').trim() || (node.getAttribute('title') || '').trim())"
            ").map(node => node.outerHTML.slice(0, 160))"
        )
        if missing:
            raise AssertionError(f"Interactive control has no accessible name: {missing[0]}")
        if await page.locator("a, button, input:not([type=hidden]), textarea, select, [role=button], [role=link]").count() == 0:
            raise TestStepInconclusive("This page has no interactive controls to check for accessible names.")
    elif step.action == "assert_pagination_boundaries":
        first = page.get_by_role("button", name=re.compile(r"\b(first|first page)\b", re.IGNORECASE))
        if await first.count() == 0:
            first = page.get_by_role("link", name=re.compile(r"\b(first|first page)\b", re.IGNORECASE))
        last = page.get_by_role("button", name=re.compile(r"\b(last|last page)\b", re.IGNORECASE))
        if await last.count() == 0:
            last = page.get_by_role("link", name=re.compile(r"\b(last|last page)\b", re.IGNORECASE))
        if await first.count() == 0 or await last.count() == 0:
            raise TestStepInconclusive("Pagination first/last controls are not exposed with semantic names.")
        await first.first.click(timeout=step.timeout_ms)
        previous = page.get_by_role("button", name=re.compile(r"\b(previous|prev)\b", re.IGNORECASE))
        if await previous.count() == 0:
            previous = page.get_by_role("link", name=re.compile(r"\b(previous|prev)\b", re.IGNORECASE))
        if await previous.count() == 0:
            raise TestStepInconclusive("Pagination has no semantic previous-page control.")
        previous_disabled = await previous.first.evaluate(
            "element => element.disabled || element.getAttribute('aria-disabled') === 'true'"
        )
        if not previous_disabled:
            raise AssertionError("Previous-page control remains enabled on the first page")
        await last.first.click(timeout=step.timeout_ms)
        following = page.get_by_role("button", name=re.compile(r"\b(next|following)\b", re.IGNORECASE))
        if await following.count() == 0:
            following = page.get_by_role("link", name=re.compile(r"\b(next|following)\b", re.IGNORECASE))
        if await following.count() == 0:
            raise TestStepInconclusive("Pagination has no semantic next-page control.")
        next_disabled = await following.first.evaluate(
            "element => element.disabled || element.getAttribute('aria-disabled') === 'true'"
        )
        if not next_disabled:
            raise AssertionError("Next-page control remains enabled on the last page")
    elif step.action == "assert_protected_route":
        path = await page.evaluate("location.pathname")
        # An error status means the server refused or has no such page: nothing was exposed.
        status = await page.evaluate(
            "() => { const n = performance.getEntriesByType('navigation')[0];"
            " return n && n.responseStatus ? n.responseStatus : 0; }"
        )
        if status >= 400:
            return
        body = (await page.locator("body").inner_text()).casefold()
        denial_markers = ("sign in", "log in", "login", "unauthorized", "forbidden", "access denied",
                          "not found")
        protected_path = bool(_PROTECTED_PATH.search(path))
        if protected_path and not any(marker in body for marker in denial_markers):
            raise AssertionError(f"Logged-out visitor remained on protected route {path!r} without denial feedback")
    elif step.action in ("assert_idor_isolation", "assert_no_open_redirect",
                         "assert_csrf_protected", "assert_session_invalidated"):
        from argus.agents import security_probes

        if step.action == "assert_idor_isolation":
            await security_probes.assert_idor_isolation(
                page, session.requests if session is not None else [], TestStepInconclusive)
        elif step.action == "assert_no_open_redirect":
            await security_probes.assert_no_open_redirect(page, TestStepInconclusive, timeout_ms=step.timeout_ms)
        elif step.action == "assert_csrf_protected":
            if session is None:
                raise TestStepInconclusive("Request telemetry is unavailable for a CSRF check.")
            await security_probes.assert_csrf_protected(
                page, session.requests[request_baseline:], TestStepInconclusive)
        else:
            await security_probes.assert_session_invalidated(page, TestStepInconclusive)
    elif step.action in _INTERACTION_PROBES:
        await _run_interaction_probe(page, step, session, side_effects if side_effects is not None else [])
    elif step.action == "assert_keyboard_submit":
        if session is None:
            raise TestStepInconclusive("Request telemetry is unavailable for a keyboard-submit check.")
        mutation_methods = {"POST", "PUT", "PATCH", "DELETE"}
        await page.wait_for_timeout(300)
        submissions = [event for event in session.requests[request_baseline:]
                       if event.get("method", "").upper() in mutation_methods
                       or event.get("resource_type") in _SUBMIT_RESOURCES]
        if not submissions:
            raise AssertionError("Pressing Enter from the keyboard did not submit the form.")
    elif step.action == "assert_sort_stability":
        locator = _semantic_locator(page, step.locator)

        async def sort_snapshot():
            return await locator.evaluate("""control => {
              const header = control.closest('th, [role=columnheader]');
              const table = header && header.closest('table, [role=table], [role=grid]');
              if (!header || !table) return null;
              const headers = [...table.querySelectorAll('thead th, [role=columnheader]')];
              const column = headers.indexOf(header);
              const rows = [...table.querySelectorAll('tbody tr, [role=row]')]
                .filter(row => !row.querySelector('[role=columnheader]'));
              if (column < 0 || rows.length < 2) return null;
              return {
                direction: header.getAttribute('aria-sort') || '',
                rows: rows.map(row => {
                  const cells = [...row.querySelectorAll('th, td, [role=gridcell], [role=rowheader]')];
                  return { key: (cells[column]?.innerText || '').trim(),
                    identity: cells.map(cell => (cell.innerText || '').trim()).join(' | ') };
                })
              };
            }""")

        await locator.click(timeout=step.timeout_ms)
        first = await sort_snapshot()
        if first is None:
            raise TestStepInconclusive("The sort control has no table column and at least two rows to compare.")
        duplicate_keys = {row["key"] for row in first["rows"]
                          if sum(item["key"] == row["key"] for item in first["rows"]) > 1}
        if not duplicate_keys:
            raise TestStepInconclusive("The current page has no duplicate sort keys for a stability check.")
        await locator.click(timeout=step.timeout_ms)
        await locator.click(timeout=step.timeout_ms)
        third = await sort_snapshot()
        if third is None:
            raise TestStepInconclusive("The table changed shape while cycling its sort control.")
        if first["direction"] and third["direction"] and first["direction"] != third["direction"]:
            raise TestStepInconclusive("The sort control did not return to its initial direction after two toggles.")
        first_order = [row["identity"] for row in first["rows"] if row["key"] in duplicate_keys]
        third_order = [row["identity"] for row in third["rows"] if row["key"] in duplicate_keys]
        if first_order != third_order:
            raise AssertionError("Rows with equal sort keys changed relative order after repeated sorting")
    elif step.action == "assert_double_submit":
        if session is None:
            raise TestStepInconclusive("Request telemetry is unavailable for a duplicate-submit check.")
        before = len(session.requests)
        await _semantic_locator(page, step.locator).dblclick(timeout=step.timeout_ms)
        try:
            await page.wait_for_load_state("networkidle", timeout=min(step.timeout_ms, 2000))
        except PlaywrightTimeoutError:
            await page.wait_for_timeout(250)
        mutations = [event for event in session.requests[before:]
                     if event.get("method", "").upper() in {"POST", "PUT", "PATCH", "DELETE"}]
        if not mutations:
            raise TestStepInconclusive("The submit produced no observed mutation request to count.")
        counts: dict[tuple[str, str], int] = {}
        for event in mutations:
            key = (event.get("method", "").upper(), event.get("url", ""))
            counts[key] = counts.get(key, 0) + 1
        duplicate = next((key for key, count in counts.items() if count > 1), None)
        if duplicate:
            raise AssertionError(f"Double activation sent duplicate {duplicate[0]} requests to {duplicate[1]}")
    elif step.action == "assert_empty_action_rejected":
        if session is None:
            raise TestStepInconclusive("Request telemetry is unavailable for an empty-state check.")
        if not _EMPTY_STATE.search(await page.locator("body").inner_text()):
            raise TestStepInconclusive("The page shows no empty basket, list or form to act on.")
        target = _semantic_locator(page, step.locator)
        if await target.is_disabled():
            return  # Disabled while empty: the app refuses the action.
        requests_before, responses_before = len(session.requests), len(session.responses)
        await target.click(timeout=step.timeout_ms)
        # "networkidle" resolves at once on a page that was already idle, so it does not
        # wait for the request this click started. Wait for the writes' own responses.
        await page.wait_for_timeout(150)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + min(step.timeout_ms, 3000) / 1000
        while True:
            writes = {str(event.get("url")): str(event.get("method", "")).upper()
                      for event in session.requests[requests_before:]
                      if str(event.get("method", "")).upper() in {"POST", "PUT", "PATCH"}}
            answered = {str(event.get("url")) for event in session.responses[responses_before:]}
            if set(writes) <= answered or loop.time() >= deadline:
                break
            await page.wait_for_timeout(50)
        await page.wait_for_timeout(150)  # let the page render its reaction (an error note)
        accepted = [(writes[str(event.get("url"))], str(event.get("url")), event.get("status"))
                    for event in session.responses[responses_before:]
                    if str(event.get("url")) in writes and isinstance(event.get("status"), int)
                    and 200 <= event["status"] < 300]
        if not accepted:
            return  # Nothing was saved (blocked by validation, or refused by the server).
        if await page.locator("[role=alert], [aria-invalid=true], .error, .note.error").count():
            return  # Saved, but the page reported a problem to the user.
        method, url, status = accepted[0]
        name = step.locator.split('name="', 1)[-1].split('"', 1)[0] if 'name="' in step.locator else step.locator
        raise AssertionError(
            f"With an empty state, \"{name}\" was accepted: {method} {url} returned HTTP {status} "
            "and no error was shown")
    elif step.action == "assert_input_rejected":
        # The field already holds a bad value (fill steps before this one). Submit it and
        # watch what happens: refused by the browser or the server, or saved with an error
        # shown, is fine; saved (2xx) with no error shown means the app accepted it.
        if session is None:
            raise TestStepInconclusive("Request telemetry is unavailable for an input-rejection check.")
        field = _semantic_locator(page, step.locator)
        entered = await field.input_value()
        requests_before, responses_before = len(session.requests), len(session.responses)
        if step.value:
            await _semantic_locator(page, step.value).click(timeout=step.timeout_ms)
        else:
            await field.press("Enter", timeout=step.timeout_ms)
        accepted = await _answered_writes(page, session, requests_before, responses_before, step.timeout_ms)
        if not accepted:
            return  # Nothing was saved: blocked by validation or refused by the server.
        if await _shows_error(page):
            return
        method, url, status = accepted[0]
        raise AssertionError(
            f"{_locator_name(step.locator)!r} accepted {entered!r}: {method} {url} returned HTTP {status} "
            "and no error was shown")
    elif step.action == "assert_threshold_message":
        # A promised message once a total passes a threshold: add items until it does.
        goal = json.loads(step.value or "{}")
        over, message = float(goal.get("over", 0)), str(goal.get("text", ""))
        # Other products' add buttons too: a total that ignores quantity (itself a bug)
        # still passes the threshold once enough different items are in the basket.
        adders = [step.locator, *goal.get("more", [])]
        total = await _shown_total(page)
        for _ in range(_THRESHOLD_MAX_ADDS):
            if total is not None and total > over:
                break
            before = total
            await _semantic_locator(page, adders[0]).click(timeout=step.timeout_ms)
            await asyncio.sleep(0.35)
            total = await _shown_total(page)
            if total == before and len(adders) > 1:
                adders = adders[1:] + adders[:1]
        if total is None:
            raise TestStepInconclusive("The page shows no total to compare with the threshold.")
        if total <= over:
            raise TestStepInconclusive(f"The total only reached {total:.2f}, not over {over:g}.")
        with suppress(PlaywrightTimeoutError):
            await page.get_by_text(message, exact=False).first.wait_for(state="visible", timeout=2500)
            return
        raise AssertionError(f"The total is {total:.2f}, over {over:g}, but {message!r} is not shown.")
    elif step.action == "assert_text_preserved":
        # Text was just saved (fill + submit before this step). It must come back exactly,
        # right away or after a reload. The first word is a plain-ASCII marker: if it shows
        # but the full text does not, the app mangled what it saved. If even the marker is
        # missing, the app does not display this field, so there is nothing to judge.
        expected = unicodedata.normalize("NFC", step.value or "")
        marker = expected.split(" ", 1)[0]
        seen_marker = ""
        for attempt in range(2):
            if attempt:
                await page.reload(wait_until="domcontentloaded")
                with suppress(PlaywrightTimeoutError):
                    await page.wait_for_load_state("networkidle", timeout=min(step.timeout_ms, 3000))
            text = unicodedata.normalize("NFC", await page.locator("body").inner_text())
            if expected in text:
                return
            if marker and marker in text:
                start = text.index(marker)
                seen_marker = text[start:start + len(expected) + 20].split("\n", 1)[0]
        if not seen_marker and marker and await _search_list_for(page, marker, step.timeout_ms):
            # Not on the first page (another sort, or many items): find it as a user would.
            text = unicodedata.normalize("NFC", await page.locator("body").inner_text())
            if expected in text:
                return
            if marker in text:
                start = text.index(marker)
                seen_marker = text[start:start + len(expected) + 20].split("\n", 1)[0]
        if not seen_marker:
            raise TestStepInconclusive("The saved text is not shown on the page, so it cannot be compared.")
        raise AssertionError(f"Saved {expected!r} but the page shows {seen_marker!r}")
    elif step.action == "assert_draft_kept":
        # Only a page that says it saved a draft has promised anything: then a refresh must
        # bring the text back. Pages that make no such promise pass this step untouched.
        field = _semantic_locator(page, step.locator)
        promised = False
        for _ in range(15):
            if _DRAFT_SAVED.search(await page.locator("body").inner_text()):
                promised = True
                break
            await page.wait_for_timeout(100)
        if not promised:
            return
        await page.reload(wait_until="domcontentloaded", timeout=step.timeout_ms)
        with suppress(PlaywrightTimeoutError):
            await page.wait_for_load_state("networkidle", timeout=min(step.timeout_ms, 2000))
        kept = await field.input_value(timeout=step.timeout_ms)
        if kept != (step.value or ""):
            raise AssertionError(
                f"The page said the draft was saved, but after a refresh {_locator_name(step.locator)!r} "
                f"holds {kept!r} instead of {step.value!r}")
    elif step.action == "assert_inputs_kept":
        # The target holds a value the app should refuse; its form-mates hold valid values.
        # Submit: if the app refuses with an error, the valid values must still be there.
        if session is None:
            raise TestStepInconclusive("Request telemetry is unavailable for an input-preservation check.")
        field = _semantic_locator(page, step.locator)
        before = await field.evaluate(_FORM_VALUES_JS)
        if not before or not any(item["value"] for item in before):
            raise TestStepInconclusive("No other filled-in field in this form to compare.")
        requests_before, responses_before = len(session.requests), len(session.responses)
        if step.value:
            await _semantic_locator(page, step.value).click(timeout=step.timeout_ms)
        else:
            await field.press("Enter", timeout=step.timeout_ms)
        accepted = await _answered_writes(page, session, requests_before, responses_before, step.timeout_ms)
        if accepted or not await _shows_error(page):
            raise TestStepInconclusive("The form was not refused with an error, so there is no failed submission to judge.")
        after = await field.evaluate(_FORM_VALUES_JS) or []
        lost = [old["name"] for old, new in zip(before, after) if old["value"] and not new["value"]]
        if lost:
            raise AssertionError(
                f"The form was refused because of {_locator_name(step.locator)!r}, and the valid "
                f"fields {', '.join(repr(name) for name in lost)} were cleared too")
    elif step.action == "assert_all_errors_shown":
        # Submit the form with its required fields empty: every one should be marked at once,
        # and no correctly filled field should be marked.
        field = _semantic_locator(page, step.locator)
        if step.value:
            await _semantic_locator(page, step.value).click(timeout=step.timeout_ms)
        else:
            await field.press("Enter", timeout=step.timeout_ms)
        await page.wait_for_timeout(400)
        report = await field.evaluate(_FORM_ERRORS_JS)
        if not report or len(report["missing"]) < 2:
            raise TestStepInconclusive("Fewer than two required fields are empty, so there is no order to check.")
        if report["flagged"] == 0:
            raise TestStepInconclusive(
                "The form marks no field invalid itself (it may use the browser's one-at-a-time messages).")
        if report["unflagged"]:
            raise AssertionError(
                "Submitting with required fields empty marked only some of them; not marked: "
                + ", ".join(repr(name) for name in report["unflagged"]))
        if report["wrong"]:
            raise AssertionError("A correctly filled field was marked invalid: "
                                 + ", ".join(repr(name) for name in report["wrong"]))
    elif step.action == "assert_optional_submits":
        # The optional target is empty, everything else is filled in. Submitting must work.
        # A refusal counts only if filling in the optional field then makes it go through.
        if session is None:
            raise TestStepInconclusive("Request telemetry is unavailable for an optional-field check.")
        field = _semantic_locator(page, step.locator)

        async def submit() -> list[tuple[str, str, int]]:
            requests_before, responses_before = len(session.requests), len(session.responses)
            if step.value:
                await _semantic_locator(page, step.value).click(timeout=step.timeout_ms)
            else:
                await field.press("Enter", timeout=step.timeout_ms)
            return await _answered_writes(page, session, requests_before, responses_before, step.timeout_ms)

        filled = await field.evaluate(_FORM_RESTORE_JS, None)
        if await submit():
            return
        if not (await field.get_attribute("aria-invalid") == "true" or await _shows_error(page)):
            raise TestStepInconclusive("The form neither saved nor showed an error.")
        # Some apps empty the whole form on a refusal (a separate bug); put the other values
        # back so the retry differs from the first try only in the optional field.
        await page.wait_for_timeout(300)  # let the app finish handling the refusal first
        await field.evaluate(_FORM_RESTORE_JS, filled)
        await field.fill("Argus optional text", timeout=step.timeout_ms)
        if not await submit():
            raise TestStepInconclusive("The form is refused even with the optional field filled in.")
        raise AssertionError(
            f"Leaving optional {_locator_name(step.locator)!r} empty blocked the form; "
            "it went through only once that field was filled in")
    elif step.action == "assert_sort_order":
        # Pick each sort option that names a direction and check the list follows it.
        select = _semantic_locator(page, step.locator)
        checked = 0
        for option in await _sort_options(page, select):
            direction = next((word for pattern, word in _SORT_DIRECTION if pattern.search(option)), None)
            if direction is None:
                continue
            selector, _ = await _list_snapshot(page, None)
            await select.select_option(label=option, timeout=step.timeout_ms)
            selector, rows = await _list_snapshot(page, selector)
            keys = [_sort_key(row, option) for row in rows]
            if len(rows) < 2 or any(key is None for key in keys):
                continue
            keys = [float(key) if isinstance(key, str) and key.replace(".", "").isdigit() else key for key in keys]
            checked += 1
            expected = sorted(keys, reverse=direction == "desc")
            if keys != expected:
                raise AssertionError(
                    f"Sorted by {option!r}, but the list is not in that order [seen: "
                    + " / ".join(rows[index][:40] for index in range(min(3, len(rows)))) + "]")
        if not checked:
            raise TestStepInconclusive("No sort option with a direction whose order could be read from the rows.")
    elif step.action == "assert_sort_repeatable":
        # The same sort on the same data must give the same order every time (ties included).
        select = _semantic_locator(page, step.locator)
        compared = 0
        for option in await _sort_options(page, select):
            orders = []
            for attempt in range(3):
                if attempt:
                    await page.reload(wait_until="domcontentloaded", timeout=step.timeout_ms)
                await select.select_option(label=option, timeout=step.timeout_ms)
                _, rows = await _list_snapshot(page, None)
                orders.append(rows)
            if len(orders[0]) < 2:
                continue
            compared += 1
            if any(order != orders[0] for order in orders[1:]):
                changed = next(order for order in orders[1:] if order != orders[0])
                raise AssertionError(
                    f"Sorting by {option!r} twice gave different orders for the same items "
                    f"[seen: {orders[0][0][:40]!r} first, then {changed[0][:40]!r} first]")
        if not compared:
            raise TestStepInconclusive("No sort option produced a list of two or more items.")
    elif step.action == "assert_page_beyond_last":
        # Ask for a page far past the end. Showing a valid page or saying there is nothing
        # there is fine; an empty list with no word of explanation is not.
        selector, rows = await _list_snapshot(page, None)
        if selector is None or not rows:
            raise TestStepInconclusive("No list with items on this page.")
        split = urlsplit(page.url)
        query = [(key, value) for key, value in parse_qsl(split.query) if key != "page"] + [("page", "999")]
        await page.goto(urlunsplit(split._replace(query=urlencode(query))), wait_until="domcontentloaded",
                        timeout=step.timeout_ms)
        _, beyond = await _list_snapshot(page, selector)
        if beyond:
            return
        if _NOTHING_HERE.search(await page.locator("body").inner_text()):
            return
        raise AssertionError("?page=999 shows an empty list with no message saying there is nothing on that page")
    elif step.action == "assert_pages_distinct":
        # Page through once: no item may appear on two adjacent pages.
        selector, first = await _list_snapshot(page, None)
        if selector is None or len(first) < 2:
            raise TestStepInconclusive("No list with items on this page.")
        await _semantic_locator(page, step.locator).click(timeout=step.timeout_ms)
        _, second = await _list_snapshot(page, selector)
        if not second or second == first:
            raise TestStepInconclusive("The next-page control did not show a different page.")
        repeated = [row for row in second if row in first]
        if repeated:
            raise AssertionError(f"{repeated[0][:60]!r} is on both the first and the next page")
    elif step.action == "assert_large_page":
        # Re-request the list's own API with a very large page size: it must answer, not
        # crash or hang. Only lists whose requests carry a page-size parameter are tried.
        if session is None:
            raise TestStepInconclusive("Request telemetry is unavailable for a large-page check.")
        listing = None
        for event in session.requests:
            if event.get("resource_type") not in {"fetch", "xhr"} or str(event.get("method", "")).upper() != "GET":
                continue
            split = urlsplit(str(event.get("url", "")))
            params = parse_qsl(split.query, keep_blank_values=True)
            if any(key in _PAGE_SIZE_PARAMS for key, _ in params):
                listing = split._replace(query=urlencode(
                    [(key, "500" if key in _PAGE_SIZE_PARAMS else value) for key, value in params]))
                break
        if listing is None:
            raise TestStepInconclusive("No list request with a page-size parameter was seen.")
        url = urlunsplit(listing)
        started = asyncio.get_running_loop().time()
        try:
            response = await page.request.get(url, timeout=10_000)
        except PlaywrightTimeoutError as exc:
            raise AssertionError(f"Asking for 500 items ({url}) did not answer within 10 s") from exc
        elapsed = asyncio.get_running_loop().time() - started
        if response.status >= 500:
            raise AssertionError(f"Asking for 500 items returned HTTP {response.status}: GET {url}")
        if elapsed > 8:
            raise AssertionError(f"Asking for 500 items took {elapsed:.1f} s: GET {url}")
    elif step.action == "assert_filter_resets_page":
        # Go a couple of pages in, then filter for something that is on page 1: the
        # results must show it (the filter starts again from page 1).
        selector, first = await _list_snapshot(page, None)
        if selector is None or not first:
            raise TestStepInconclusive("No list with items on this page.")
        texts = await page.evaluate(_FIRST_ROW_TEXTS_JS, selector)
        words = sorted(re.findall(r"[A-Za-z]{5,}", " ".join(texts)), key=len, reverse=True)
        if not words or not step.value:
            raise TestStepInconclusive("No filter term or next-page control to use.")
        term = words[0]
        start_url = page.url
        moved = 0
        for _ in range(2):
            control = _semantic_locator(page, step.value)
            if not await control.is_enabled():
                break
            await control.click(timeout=step.timeout_ms)
            await _list_snapshot(page, selector)
            moved += 1
        if not moved:
            raise TestStepInconclusive("The list has only one page.")
        field = _semantic_locator(page, step.locator)
        await field.fill(term, timeout=step.timeout_ms)
        await field.press("Enter", timeout=step.timeout_ms)
        _, rows = await _list_snapshot(page, selector)
        if not any(term.casefold() in row.casefold() for row in rows):
            # The filter may not cover this word at all (a status, say): only blame the page
            # when the same filter does find it from page 1.
            await page.goto(start_url, wait_until="domcontentloaded", timeout=step.timeout_ms)
            await _list_snapshot(page, selector)
            await field.fill(term, timeout=step.timeout_ms)
            await field.press("Enter", timeout=step.timeout_ms)
            _, from_first = await _list_snapshot(page, selector)
            if not any(term.casefold() in row.casefold() for row in from_first):
                raise TestStepInconclusive(f"The filter does not find {term!r} from page 1 either.")
            raise AssertionError(
                f"Filtering for a word from page 1 while on page {moved + 1} shows no match: "
                f"the filter kept the old page [seen: searched {term!r}]")
    elif step.action == "assert_stale_row_action":
        # Another tab acts on the first row; this tab, still showing it, then does the same.
        # The app must say the item is gone (or refresh); saying it worked again is a bug.
        if session is None:
            raise TestStepInconclusive("Request telemetry is unavailable for a stale-row check.")
        other = await page.context.new_page()
        try:
            await other.goto(page.url, wait_until="domcontentloaded", timeout=step.timeout_ms)
            with suppress(PlaywrightTimeoutError):
                await other.wait_for_load_state("networkidle", timeout=2000)
            await _first_row_action(other, step.locator).click(timeout=step.timeout_ms)
            await other.wait_for_timeout(500)
        finally:
            await other.close()
        requests_before, responses_before = len(session.requests), len(session.responses)
        await _first_row_action(page, step.locator).click(timeout=step.timeout_ms)
        accepted = await _answered_writes(page, session, requests_before, responses_before, step.timeout_ms)
        if not accepted:
            return
        if await _shows_error(page):
            return
        method, url, status = accepted[0]
        raise AssertionError(
            f"{_row_action_name(step.locator)!r} on the first row was already done in another tab, "
            "yet doing it again here "
            f"succeeded ({method} {url} returned HTTP {status}) with no warning")
    elif step.action == "assert_unique_ids":
        # Two elements with one id break every reference to it: label for=, aria-labelledby,
        # aria-describedby and getElementById all reach only the first.
        duplicates = await page.evaluate(_DUPLICATE_IDS_JS)
        if duplicates:
            first = duplicates[0]
            detail = (f"; the label {first['label']!r} points to the {first['tags'][0]}, not the {first['field']}"
                      if first.get("label") else "")
            raise AssertionError(
                f"id {first['id']!r} is used by {len(first['tags'])} elements ({', '.join(first['tags'])}){detail}"
                + (f" [seen: {len(duplicates) - 1} more duplicated ids]" if len(duplicates) > 1 else ""))
    elif step.action == "assert_long_name_layout":
        # A long name was just saved (fill + submit before this step); its row must stay usable.
        marker = (step.value or "").split(" ", 1)[0]
        report = await page.evaluate(_LONG_ROW_JS, marker) if marker else None
        if report is None and marker and await _search_list_for(page, marker, step.timeout_ms):
            report = await page.evaluate(_LONG_ROW_JS, marker)
        if report is None:
            raise TestStepInconclusive("The saved name is not shown in a list on this page.")
        if not report["ok"]:
            raise AssertionError(f"A long item name {report['why']}")
    elif step.action == "assert_offline_feedback":
        # The form is filled in. Lose the connection, submit, and read the page: it must not
        # claim the submission went through when no write could reach the server.
        if session is None:
            raise TestStepInconclusive("Request telemetry is unavailable for an offline check.")
        field = _semantic_locator(page, step.locator)
        text_before = set((await page.locator("body").inner_text()).splitlines())
        requests_before = len(session.requests)
        await page.context.set_offline(True)
        try:
            if step.value:
                await _semantic_locator(page, step.value).click(timeout=step.timeout_ms)
            else:
                await field.press("Enter", timeout=step.timeout_ms)
            await page.wait_for_timeout(1200)
            new_lines = [line.strip() for line in (await page.locator("body").inner_text()).splitlines()
                         if line.strip() and line not in text_before]
        finally:
            await page.context.set_offline(False)
        if not any(str(event.get("method", "")).upper() in _WRITE_METHODS
                   for event in session.requests[requests_before:]):
            raise TestStepInconclusive("The form sent nothing, so there was no request to lose.")
        claimed = next((line for line in new_lines if _SUCCESS_TEXT.search(line)
                        and not re.search(r"\b(not|n't|couldn|failed|offline|unable)\b", line, re.IGNORECASE)), None)
        if claimed:
            raise AssertionError(f"While offline the submission could not reach the server, yet the page says {claimed!r}")
    elif step.action == "assert_slow_submit":
        # Hold every write's response back for a few seconds, then click submit once: the
        # form must send it once, and its submit button must work again afterwards.
        if session is None:
            raise TestStepInconclusive("Request telemetry is unavailable for a slow-network check.")
        button = _semantic_locator(page, step.value) if step.value else None
        if button is None:
            raise TestStepInconclusive("The form has no submit button to watch.")

        async def hold(route):
            if route.request.method.upper() in _WRITE_METHODS:
                await asyncio.sleep(_SLOW_RESPONSE_MS / 1000)
            with suppress(PlaywrightError):
                await route.continue_()

        requests_before, responses_before = len(session.requests), len(session.responses)
        await page.route("**/*", hold)
        try:
            await button.click(timeout=step.timeout_ms)
            # Long enough for an impatient page to resend, then for every write to be answered.
            await page.wait_for_timeout(_SLOW_RESPONSE_MS + 1500)
            loop = asyncio.get_running_loop()
            deadline = loop.time() + (_SLOW_RESPONSE_MS + 2000) / 1000
            while loop.time() < deadline:
                sent = sum(str(event.get("method", "")).upper() in _WRITE_METHODS
                           for event in session.requests[requests_before:])
                if len(session.responses) - responses_before >= sent:
                    break
                await page.wait_for_timeout(100)
            await page.wait_for_timeout(300)
        finally:
            with suppress(PlaywrightError):
                await page.unroute("**/*", hold)
        writes = [(str(event.get("method", "")).upper(), str(event.get("url", "")))
                  for event in session.requests[requests_before:]
                  if str(event.get("method", "")).upper() in _WRITE_METHODS]
        if not writes:
            raise TestStepInconclusive("The form sent nothing, so there was no slow request to watch.")
        repeated = next((write for write in set(writes) if writes.count(write) > 1), None)
        if repeated:
            raise AssertionError(
                f"On a slow network one click sent {repeated[0]} {repeated[1]} {writes.count(repeated)} times")
        if not await button.is_enabled():
            raise AssertionError(f"{_locator_name(step.value)!r} stayed disabled after the slow response arrived")
    elif step.action == "assert_mobile_layout":
        layout = await _semantic_locator(page, step.locator).evaluate("""element => {
          const rect = element.getBoundingClientRect();
          return { width: window.innerWidth, pageWidth: document.documentElement.scrollWidth,
            visible: !!element.getClientRects().length && getComputedStyle(element).visibility !== 'hidden',
            withinViewport: rect.left >= -1 && rect.right <= window.innerWidth + 1 };
        }""")
        if not layout["visible"] or not layout["withinViewport"] or layout["pageWidth"] > layout["width"] + 1:
            raise AssertionError("Form control is clipped or the page overflows horizontally at the mobile viewport")
        if step.value:
            # The form's submit button must be on screen and clickable, not clipped or covered.
            reach = await _semantic_locator(page, step.value).evaluate(_REACHABLE_JS)
            if not reach["ok"]:
                raise AssertionError(
                    f"At the mobile viewport {_locator_name(step.value)!r} {reach['why']}, so the form cannot be submitted")
    elif step.action == "assert_back_mid_flow":
        current_url = page.url
        field = _semantic_locator(page, step.locator)
        restorable = await field.evaluate("""el => {
          const off = v => (v || '').toLowerCase() === 'off';
          return (el.type || '').toLowerCase() !== 'password'
            && !off(el.getAttribute('autocomplete')) && !(el.form && off(el.form.getAttribute('autocomplete')));
        }""")
        if not restorable:
            raise TestStepInconclusive("Browsers deliberately do not restore password or autocomplete=off fields.")
        history_length = await page.evaluate("history.length")
        if history_length >= 3:
            await page.go_back(timeout=step.timeout_ms)
            if page.url in {current_url, "about:blank"}:
                raise TestStepInconclusive("Browser back did not reach a previous application page.")
            await page.go_forward(timeout=step.timeout_ms)
            if page.url != current_url:
                raise AssertionError("Browser forward did not return to the in-progress form")
        else:
            # No earlier page: leave for another page of the app mid-form, then press Back.
            # Only pages that load cleanly, so the detour itself logs no errors.
            other = None
            for href in (await page.evaluate(_OTHER_PAGES_JS))[:6]:
                with suppress(PlaywrightError):
                    if (await page.request.get(href, timeout=step.timeout_ms)).ok:
                        other = href
                        break
            if other is None:
                raise TestStepInconclusive("No other page of the app to leave for and come back from.")
            await page.goto(other, wait_until="domcontentloaded", timeout=step.timeout_ms)
            await page.go_back(wait_until="load", timeout=step.timeout_ms)
            if page.url != current_url:
                raise TestStepInconclusive("Browser back did not return to the form.")
            with suppress(PlaywrightTimeoutError):
                await page.wait_for_load_state("networkidle", timeout=min(step.timeout_ms, 2000))
        actual_value = await _semantic_locator(page, step.locator).input_value()
        if actual_value != (step.value or ""):
            raise AssertionError("Form input was not preserved after back/forward navigation")
    elif step.action == "assert_refresh_mid_flow":
        if session is None:
            raise TestStepInconclusive("Request telemetry is unavailable for a refresh-safety check.")
        with suppress(PlaywrightTimeoutError):
            await page.wait_for_load_state("networkidle", timeout=min(step.timeout_ms, 2000))
        mutation_methods = {"POST", "PUT", "PATCH", "DELETE"}
        before = [event for event in session.requests if event.get("method", "").upper() in mutation_methods]
        if not before:
            raise TestStepInconclusive("No mutation request was observed before refresh.")
        last = before[-1]
        key = (last.get("method", "").upper(), last.get("url", ""))
        count_before = sum((event.get("method", "").upper(), event.get("url", "")) == key
                           for event in before)
        await page.reload(wait_until="domcontentloaded", timeout=step.timeout_ms)
        with suppress(PlaywrightTimeoutError):
            await page.wait_for_load_state("networkidle", timeout=min(step.timeout_ms, 2000))
        count_after = sum((event.get("method", "").upper(), event.get("url", "")) == key
                          for event in session.requests)
        if count_after > count_before:
            raise AssertionError(f"Refreshing replayed mutation request {key[0]} {key[1]}")
    elif step.action == "back":
        await page.go_back(timeout=step.timeout_ms)
    elif step.action == "reload":
        await page.reload(wait_until="domcontentloaded", timeout=step.timeout_ms)
    elif step.action == "set_viewport":
        match = re.fullmatch(r"(\d{2,4})x(\d{2,4})", step.value or "")
        if not match:
            raise ValueError("set_viewport value must use WIDTHxHEIGHT, for example 375x667")
        await page.set_viewport_size({"width": int(match.group(1)), "height": int(match.group(2))})
    elif step.action == "set_offline":
        if (step.value or "").casefold() not in {"true", "false"}:
            raise ValueError("set_offline value must be true or false")
        await page.context.set_offline((step.value or "").casefold() == "true")
    elif step.action == "throttle_network":
        if (step.value or "").casefold() != "3g":
            raise ValueError("throttle_network currently supports only the 3g profile")
        if cdp_session is None:
            raise RuntimeError("3g network emulation is available only in Chromium sessions")
        await cdp_session.send("Network.enable")
        await cdp_session.send("Network.emulateNetworkConditions", {
            "offline": False,
            "latency": 400,
            "downloadThroughput": 750 * 1024 / 8,
            "uploadThroughput": 250 * 1024 / 8,
            "connectionType": "cellular3g",
        })
    else:
        if step.action == "press" and not step.locator:
            await page.keyboard.press(step.value or "Enter")
            return
        locator = _semantic_locator(page, step.locator)
        if step.action == "click":
            await locator.click(timeout=step.timeout_ms)
        elif step.action == "double_click":
            await locator.dblclick(timeout=step.timeout_ms)
        elif step.action == "fill":
            fill_value = (
                credential_store.resolve_for_fill(step.value or "")
                if credential_store is not None
                else (step.value or "")
            )
            await locator.fill(fill_value, timeout=step.timeout_ms)
        elif step.action == "type_text":
            text = (
                credential_store.resolve_for_fill(step.value or "")
                if credential_store is not None
                else (step.value or "")
            )
            if len(text) > _LONG_TEXT:
                # Thousands of single keystrokes outlast the step timeout. Insert the text
                # in one input event instead, like a paste; the browser still applies
                # maxlength, which is what long-input checks are about.
                await locator.click(timeout=step.timeout_ms)
                await page.keyboard.insert_text(text)
            else:
                await locator.press_sequentially(text, timeout=step.timeout_ms)
        elif step.action == "hover":
            await locator.hover(timeout=step.timeout_ms)
        elif step.action == "press":
            await locator.press(step.value or "Enter", timeout=step.timeout_ms)


def _semantic_locator(page: Page, expression: str):
    """Resolve catalog semantic locators, including duplicate-name ordinals."""
    return resolve_semantic_locator(page, expression)
