"""Temporal observer: turns point-in-time snapshots into trajectories.

An init script records, from the first byte of every page:

* DOM mutations (counted, with a capped sample of details),
* periodic ``document.getAnimations()`` snapshots,
* ``aria-live`` / ``aria-busy`` / ``role=status|alert|progressbar`` state,
* focus changes,

and derives one ``running`` / ``settled`` phase from them. ``wait_for_settle`` resolves
inside the page as soon as the phase turns ``settled``, so it returns within a few frames
of the page finishing (not after a fixed sleep).

The script only uses observers, listeners and a timer, and keeps its state on a single
window property. It never adds DOM nodes or styles and never starts an animation, so
what Argus measures is the page's own behaviour.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any

from playwright.async_api import BrowserContext, Page
from playwright.async_api import Error as PlaywrightError

#: How long the DOM must stay quiet before the page counts as settled.
QUIET_MS = 50
#: How often animations and busy state are sampled.
SAMPLE_MS = 50
#: Most recent entries kept per stream, so a long session cannot grow without bound.
MAX_ENTRIES = 500

TEMPORAL_OBSERVER_SCRIPT = """
(() => {
  if (window.__argusTemporal) return;
  const QUIET_MS = __QUIET__, SAMPLE_MS = __SAMPLE__, MAX = __MAX__;
  const now = () => performance.now();
  // Trim in batches so a burst of mutations costs O(1) per entry.
  const push = (list, item) => { list.push(item); if (list.length > 2 * MAX) list.splice(0, list.length - MAX); };
  // Infinite animations only mean "working" on a loader; a decorative pulse must not block settling.
  const LOADER = /spin|load|progress|skeleton|busy/i;
  const isLoader = (el) => !!el && el.nodeType === 1 && (
    el.closest('[aria-busy="true"],[role="progressbar"]') || LOADER.test(el.id || '') ||
    LOADER.test(typeof el.className === 'string' ? el.className : (el.getAttribute('class') || '')));
  const describe = (el) => {
    if (!el || el.nodeType !== 1) return null;
    const name = (el.getAttribute('aria-label') || el.textContent || '').trim().slice(0, 60);
    return { tag: el.tagName.toLowerCase(), id: el.id || null, role: el.getAttribute('role'), name };
  };
  const LIVE = '[aria-live],[aria-busy],[role="status"],[role="alert"],[role="progressbar"],[role="log"]';

  const state = {
    installedAt: now(), mutationCount: 0, lastMutationAt: now(),
    mutations: [], animations: [], live: [], focus: [], phases: [],
    phase: 'running', settledAt: null,
    // For the temporal oracles (drained per step): loaders/animations with lifetimes,
    // short feedback text shown after an action, and what each click revealed.
    tracked: [], textUpdates: [], reveals: [], pendingChecks: 0, lastActionAt: null,
    // For the dead-control rule: what each click changed, and events that leave no mutation.
    clicks: [], lastClick: null, notices: 0,
  };
  const visible = (el) => !!el && el.nodeType === 1 && el.isConnected && (
    typeof el.checkVisibility === 'function' ? el.checkVisibility({ checkVisibilityCSS: true })
      : el.getClientRects().length > 0 && getComputedStyle(el).visibility !== 'hidden');
  // Lifetimes of running animations and busy indicators, keyed by the live object.
  const trackedByKey = new WeakMap();
  const track = (key, t, make) => {
    let rec = trackedByKey.get(key);
    if (!rec || rec.ended_at !== null) {
      rec = Object.assign({ started_at: t, last_seen: t, ended_at: null }, make());
      trackedByKey.set(key, rec);
      push(state.tracked, rec);
    }
    rec.last_seen = t;
    rec.seen = true;
  };

  const runningAnimations = () => {
    let count = 0, total = 0;
    for (const animation of document.getAnimations()) {
      total += 1;
      if (animation.playState !== 'running') continue;
      const timing = animation.effect && animation.effect.getComputedTiming ? animation.effect.getComputedTiming() : {};
      if (timing.iterations === Infinity && !isLoader(animation.effect && animation.effect.target)) continue;
      count += 1;
    }
    return { running: count, total };
  };
  const busyCount = () => document.querySelectorAll('[aria-busy="true"]').length;

  const trackLifetimes = (t) => {
    for (const rec of state.tracked) rec.seen = false;
    for (const animation of document.getAnimations()) {
      if (animation.playState !== 'running') continue;
      const target = animation.effect && animation.effect.target;
      const timing = animation.effect && animation.effect.getComputedTiming ? animation.effect.getComputedTiming() : {};
      const declared = Number.isFinite(timing.activeDuration) ? timing.activeDuration : null;
      track(animation, t, () => ({ kind: 'animation', element: describe(target), loader: isLoader(target),
                                    declared_ms: declared, name: animation.animationName || animation.id || null }));
    }
    for (const el of document.querySelectorAll('[aria-busy="true"],[role="progressbar"]')) {
      if (!visible(el)) continue;
      track(el, t, () => ({ kind: el.getAttribute('role') === 'progressbar' ? 'progressbar' : 'busy',
                             element: describe(el), loader: true, declared_ms: null, name: null }));
    }
    for (const rec of state.tracked) if (!rec.seen && rec.ended_at === null) rec.ended_at = rec.last_seen;
  };

  const evaluate = () => {
    const t = now();
    trackLifetimes(t);
    const anim = runningAnimations();
    const busy = busyCount();
    const last = state.animations[state.animations.length - 1];
    if (!last || last.running !== anim.running || last.total !== anim.total || last.busy !== busy)
      push(state.animations, { t, running: anim.running, total: anim.total, busy });
    const quiet = t - state.lastMutationAt >= QUIET_MS;
    const phase = anim.running === 0 && busy === 0 && quiet && state.pendingChecks === 0
      && document.readyState !== 'loading' ? 'settled' : 'running';
    if (phase !== state.phase) {
      state.phase = phase;
      state.settledAt = phase === 'settled' ? t : null;
      push(state.phases, { t, phase });
    }
    return phase;
  };

  const recordLive = (el, t) => {
    const region = el && el.nodeType === 1 ? el.closest(LIVE) : (el && el.parentElement ? el.parentElement.closest(LIVE) : null);
    if (!region) return false;
    push(state.live, {
      t, role: region.getAttribute('role'), live: region.getAttribute('aria-live'),
      busy: region.getAttribute('aria-busy'), text: (region.textContent || '').trim().slice(0, 120),
    });
    return true;
  };

  // Short messages that report the outcome of an action ("Saved", "Could not send").
  const FEEDBACK = /\\b(saved|success(?:fully)?|added to|updated|deleted|removed|sent|submitted|copied|created|error|failed|invalid|try again|could not|couldn't|unable to|thank you)\\b/i;
  const ANNOUNCED = '[aria-live],[role="status"],[role="alert"],[role="log"],[role="dialog"],[role="alertdialog"],dialog';
  const isDescription = (el) => !!el.id && !!document.querySelector(
    `[aria-describedby~="${CSS.escape(el.id)}"],[aria-errormessage="${CSS.escape(el.id)}"]`);
  const noteFeedback = (node, t) => {
    const el = node.nodeType === 1 ? node : node.parentElement;
    if (!el || state.lastActionAt === null || t - state.lastActionAt > 3000) return;
    const text = (el.textContent || '').trim();
    if (!text || text.length > 160 || !FEEDBACK.test(text) || !visible(el)) return;
    const active = document.activeElement;
    push(state.textUpdates, {
      t, text: text.slice(0, 120), element: describe(el),
      announced: !!el.closest(ANNOUNCED) || isDescription(el) || !!el.closest('[id]') && isDescription(el.closest('[id]')),
      focused: !!active && active !== document.body && (el === active || el.contains(active)),
    });
  };

  const observer = new MutationObserver((records) => {
    const t = now();
    state.mutationCount += records.length;
    state.lastMutationAt = t;
    let liveSeen = false;
    for (const record of records) {
      push(state.mutations, { t, type: record.type, target: record.target.nodeName, attribute: record.attributeName || null });
      if (!liveSeen) liveSeen = recordLive(record.target, t);
      if (state.lastActionAt === null) continue;
      if (record.type === 'childList') for (const node of record.addedNodes) noteFeedback(node, t);
      else if (record.type === 'characterData') noteFeedback(record.target, t);
      else if (record.attributeName === 'hidden' || record.attributeName === 'class' || record.attributeName === 'style')
        noteFeedback(record.target, t);
    }
  });
  const start = () => observer.observe(document, { subtree: true, childList: true, attributes: true, characterData: true });
  start();

  document.addEventListener('focusin', (event) => push(state.focus, { t: now(), type: 'focus', element: describe(event.target) }), true);
  document.addEventListener('focusout', (event) => push(state.focus, { t: now(), type: 'blur', element: describe(event.target) }), true);
  setInterval(evaluate, SAMPLE_MS);

  // What a click revealed, checked once the page has had time to react: the trigger's
  // aria-expanded, a dialog or menu opening, and where focus went.
  const OPENED = { dialog: '[role="dialog"],[role="alertdialog"],dialog[open]', menu: '[role="menu"]' };
  const visibleSet = (selector) => new Set([...document.querySelectorAll(selector)].filter(visible));
  const controlledOf = (trigger) => {
    const ids = (trigger.getAttribute('aria-controls') || '').split(/\\s+/).filter(Boolean);
    if (ids.length) return document.getElementById(ids[0]);
    return trigger.hasAttribute('aria-expanded') ? trigger.nextElementSibling : null;
  };
  const REVEAL_CHECK_MS = 400;

  // Did a click change anything a user could notice? Some changes leave no DOM mutation:
  // scrolling, a form reset, a field's value, a CSS-only menu, native validation.
  const DEAD_CHECK_MS = 1000;
  for (const type of ['scroll', 'invalid', 'reset'])
    document.addEventListener(type, () => { state.notices += 1; }, true);
  const reaction = () => {
    const fields = [...document.querySelectorAll('input,select,textarea')].slice(0, 200)
      .map((el) => (el.type === 'checkbox' || el.type === 'radio' ? el.checked : el.value)).join('\u0001');
    let shown = 0;
    for (const el of [...document.querySelectorAll('body *')].slice(0, 2000)) if (visible(el)) shown += 1;
    return { mutations: state.mutationCount, notices: state.notices, fields, shown,
             url: location.href.replace(/#$/, ''), active: document.activeElement };
  };
  // Menus often open on press, so compare with the moment before the press, not the click.
  let pressed = null;
  document.addEventListener('pointerdown', () => { pressed = { t: now(), before: reaction() }; }, true);
  const isExempt = (event, trigger) => {
    const path = event.composedPath();
    if (path.some((node) => node instanceof ShadowRoot || (node.nodeType === 1 && node.tagName.includes('-')))) return true;
    if (event.detail > 1 || trigger.closest('[aria-disabled="true"]')) return true;  // also: second half of a double click
    if ((trigger.getAttribute('aria-current') || 'false') !== 'false') return true;
    if (trigger.getAttribute('aria-selected') === 'true' || trigger.getAttribute('aria-checked') === 'true') return true;
    if (document.querySelector('canvas,video,audio')) return true;  // these react without touching the DOM
    const href = trigger.getAttribute('href') || '';
    return trigger.hasAttribute('download') || trigger.getAttribute('target') === '_blank'
      || /^(mailto|tel|sms):/i.test(href) || (/^#./.test(href) && !!document.getElementById(href.slice(1)));
  };
  const watchClick = (event, trigger) => {
    const before = pressed && now() - pressed.t < 2000 ? pressed.before : reaction();
    pressed = null;
    const record = { t: now(), trigger: describe(trigger), url: location.href, exempt: isExempt(event, trigger), changed: false };
    push(state.clicks, record);
    state.lastClick = record;
    const check = (last) => {
      const after = reaction();
      const active = after.active;
      const focusMoved = !!active && active !== before.active && active !== document.body && !active.contains(trigger);
      record.changed = focusMoved || ['mutations', 'notices', 'fields', 'shown', 'url'].some((key) => after[key] !== before[key]);
      if (record.changed || last) state.pendingChecks -= 1;
      else setTimeout(() => check(true), DEAD_CHECK_MS - REVEAL_CHECK_MS);  // a slow reaction still counts
    };
    state.pendingChecks += 1;
    setTimeout(() => check(record.exempt), REVEAL_CHECK_MS);
  };
  const focusIds = new WeakMap();
  let nextFocusId = 1;
  const noteAction = () => { state.lastActionAt = now(); };
  document.addEventListener('keydown', noteAction, true);
  document.addEventListener('input', noteAction, true);
  document.addEventListener('click', (event) => {
    noteAction();
    const trigger = event.target && event.target.closest
      ? event.target.closest('button,[role="button"],a[href],[aria-expanded],[aria-haspopup]') : null;
    if (!trigger || trigger.closest('summary')) return;
    watchClick(event, trigger);
    const controlled = controlledOf(trigger);
    const before = {
      expanded: trigger.getAttribute('aria-expanded'), controlledVisible: controlled ? visible(controlled) : null,
      dialogs: visibleSet(OPENED.dialog), menus: visibleSet(OPENED.menu), url: location.href,
    };
    const t = now();
    state.pendingChecks += 1;
    setTimeout(() => {
      state.pendingChecks -= 1;
      if (location.href !== before.url && !location.hash) return;  // navigated away
      const opened = [...visibleSet(OPENED.dialog)].find((el) => !before.dialogs.has(el)) ? 'dialog'
        : [...visibleSet(OPENED.menu)].find((el) => !before.menus.has(el)) ? 'menu' : null;
      const container = opened ? [...visibleSet(OPENED[opened])].find((el) => !before[opened === 'dialog' ? 'dialogs' : 'menus'].has(el)) : null;
      const active = document.activeElement;
      push(state.reveals, {
        t, trigger: describe(trigger), connected: trigger.isConnected,
        haspopup: trigger.getAttribute('aria-haspopup'),
        expanded_before: before.expanded, expanded_after: trigger.isConnected ? trigger.getAttribute('aria-expanded') : null,
        controlled_visible_before: before.controlledVisible,
        controlled_visible_after: controlled ? visible(controlled) : null,
        controlled_role: controlled ? controlled.getAttribute('role') : null,
        opened, focus: describe(active),
        focus_in_opened: !!container && !!active && container.contains(active),
        focus_on_trigger: active === trigger, focus_on_body: !active || active === document.body,
      });
    }, REVEAL_CHECK_MS);
  }, true);

  const waitForSettle = (timeoutMs) => new Promise((resolve) => {
    const started = now();
    const tick = () => {
      const t = now();
      if (evaluate() === 'settled') return resolve({ settled: true, waited_ms: t - started, at: t });
      if (t - started >= timeoutMs) return resolve({ settled: false, waited_ms: t - started, at: t });
      setTimeout(tick, 16);
    };
    tick();
  });

  Object.defineProperty(window, '__argusTemporal', {
    value: Object.freeze({
      waitForSettle,
      lastClick: () => state.lastClick,
      // Changes whenever the page reacts to something.
      reactionKey: () => {
        const { active, ...rest } = reaction();
        if (active && !focusIds.has(active)) focusIds.set(active, nextFocusId++);
        return JSON.stringify([rest, active ? focusIds.get(active) : 0]);
      },
      // Rule data since the last drain; lifetimes still running stay tracked.
      drain: () => {
        const t = now();
        evaluate();
        const out = {
          now: t, installed_at: state.installedAt,
          tracked: state.tracked.map((rec) => ({
            kind: rec.kind, element: rec.element, loader: rec.loader, declared_ms: rec.declared_ms, name: rec.name,
            running_ms: (rec.ended_at === null ? t : rec.ended_at) - rec.started_at, active: rec.ended_at === null,
          })),
          text_updates: state.textUpdates.splice(0), reveals: state.reveals.splice(0),
          clicks: state.clicks.splice(0),
        };
        state.tracked = state.tracked.filter((rec) => rec.ended_at === null);
        return out;
      },
      snapshot: () => ({
        phase: evaluate(), now: now(), installed_at: state.installedAt, settled_at: state.settledAt,
        mutation_count: state.mutationCount, last_mutation_at: state.lastMutationAt,
        mutations: state.mutations.slice(-MAX), animations: state.animations.slice(-MAX), live: state.live.slice(-MAX),
        focus: state.focus.slice(-MAX), phases: state.phases.slice(-MAX),
      }),
    }),
    enumerable: false,
  });
})();
""".replace("__QUIET__", str(QUIET_MS)).replace("__SAMPLE__", str(SAMPLE_MS)).replace(
    "__MAX__", str(MAX_ENTRIES))


@dataclass(frozen=True)
class SettleResult:
    settled: bool
    waited_ms: float
    #: The page clock (``performance.now()``) when the wait returned.
    at_ms: float


@dataclass(frozen=True)
class TemporalTimeline:
    phase: str
    now_ms: float
    settled_at_ms: float | None
    mutation_count: int
    mutations: list[dict[str, Any]] = field(default_factory=list)
    animations: list[dict[str, Any]] = field(default_factory=list)
    live: list[dict[str, Any]] = field(default_factory=list)
    focus: list[dict[str, Any]] = field(default_factory=list)
    phases: list[dict[str, Any]] = field(default_factory=list)

    def went_running_to_settled(self) -> bool:
        """True when the page was seen working and then finished."""
        seen_running = False
        for entry in self.phases:
            if entry["phase"] == "running":
                seen_running = True
            elif seen_running and entry["phase"] == "settled":
                return True
        return False


async def install_temporal_observer(target: BrowserContext | Page) -> None:
    """Install the observer on every page (context) or every navigation of one page."""
    await target.add_init_script(script=TEMPORAL_OBSERVER_SCRIPT)


async def wait_for_settle(page: Page, timeout: float = 5.0) -> SettleResult:
    """Wait until the page has no running animations, no ``aria-busy`` and a quiet DOM.

    Returns ``settled=False`` after ``timeout`` seconds instead of raising. Pages opened
    without the observer installed get it on the fly (their history so far is lost)."""
    await page.evaluate(TEMPORAL_OBSERVER_SCRIPT)
    result = await page.evaluate("(ms) => window.__argusTemporal.waitForSettle(ms)", int(timeout * 1000))
    return SettleResult(settled=bool(result["settled"]), waited_ms=float(result["waited_ms"]),
                        at_ms=float(result["at"]))


async def settle_page(page: Page, timeout: float = 2.0) -> SettleResult | None:
    """``wait_for_settle`` for agents: never raises.

    A step that navigates destroys the page's script context mid-wait; then the new page
    is awaited (DOM ready) and waited on once more. Returns None if the page could not be
    observed (closed, or still navigating)."""
    for _attempt in range(2):
        try:
            return await wait_for_settle(page, timeout=timeout)
        except PlaywrightError:
            if page.is_closed():
                return None
            try:
                await page.wait_for_load_state("domcontentloaded", timeout=int(timeout * 1000))
            except PlaywrightError:
                return None
    return None


#: A loader or busy indicator running this long counts as stuck (temporal oracle rule 1).
STUCK_LOADER_MS = 5000


async def collect_temporal(page: Page) -> dict[str, Any] | None:
    """Rule data recorded since the last collect (see ``argus.oracles.temporal``); None if
    the page cannot be observed."""
    try:
        await page.evaluate(TEMPORAL_OBSERVER_SCRIPT)
        return await page.evaluate("() => window.__argusTemporal.drain()")
    except PlaywrightError:
        return None


# What a person sees on the page: its text, described pictures, and anything else drawn.
_PAGE_CONTENT_JS = """() => {
  const shown = el => el.getClientRects().length > 0 && getComputedStyle(el).visibility !== 'hidden';
  const any = (selector, test = () => true) => [...document.querySelectorAll(selector)].some(el => shown(el) && test(el));
  return {
    text: (document.body ? document.body.innerText : '').trim().slice(0, 80),
    described: any('img[alt],[role=img][aria-label]', el => !!(el.getAttribute('alt') || el.getAttribute('aria-label')))
      || any('iframe,canvas,object,embed,frame'),
    drawn: any('img,svg,video,input,button,select,textarea'),
    url: location.href,
    first_paint_ms: performance.getEntriesByName('first-contentful-paint')[0]?.startTime ?? null,
  };
}"""
#: A page that renders in the browser gets this long to show something before it counts as empty.
BLANK_GRACE_SECONDS = 2.5


async def page_content(page: Page, grace: float = BLANK_GRACE_SECONDS) -> dict[str, Any] | None:
    """What the page shows, waiting a little while it is empty; None if it cannot be read."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + grace
    while True:
        if page.url.startswith("chrome-error:"):
            # The server sent an error with no body, so Chrome shows its own page instead.
            return {"text": "", "described": False, "drawn": False}
        try:
            content = await page.evaluate(_PAGE_CONTENT_JS)
        except PlaywrightError:
            content = None
        if content and any(content[key] for key in ("text", "described", "drawn")):
            # The browser reports the first paint just after the content appears.
            deadline = min(deadline, loop.time() + 0.3)
            if content["first_paint_ms"] is not None:
                return content
        if loop.time() >= deadline:
            return content
        await asyncio.sleep(0.1)


async def confirm_stuck(page: Page, chunk: dict[str, Any] | None,
                        threshold_ms: int = STUCK_LOADER_MS) -> dict[str, Any] | None:
    """When a loader is still running at the end of a case, wait (at most until it passes
    ``threshold_ms``) and collect again, so a stuck spinner is seen as stuck."""
    if not chunk:
        return None
    active = [item["running_ms"] for item in chunk.get("tracked", [])
              if item["active"] and item["loader"] and item["running_ms"] < threshold_ms]
    if not active:
        return None
    try:
        await page.wait_for_timeout(threshold_ms - min(active) + 250)
    except PlaywrightError:
        return None
    return await collect_temporal(page)


async def read_timeline(page: Page) -> TemporalTimeline:
    """Everything the observer has recorded on the current document."""
    await page.evaluate(TEMPORAL_OBSERVER_SCRIPT)
    data = await page.evaluate("() => window.__argusTemporal.snapshot()")
    return TemporalTimeline(
        phase=data["phase"], now_ms=data["now"], settled_at_ms=data["settled_at"],
        mutation_count=data["mutation_count"], mutations=data["mutations"],
        animations=data["animations"], live=data["live"], focus=data["focus"], phases=data["phases"],
    )


async def capture_animations(page: Page) -> list[dict]:
    """A one-off snapshot of the page's animations."""
    return await page.evaluate("""() => document.getAnimations().map(a => ({
      playState: a.playState, currentTime: a.currentTime,
      target: a.effect?.target?.tagName?.toLowerCase() || null
    }))""")


__all__ = [
    "STUCK_LOADER_MS",
    "TEMPORAL_OBSERVER_SCRIPT",
    "SettleResult",
    "TemporalTimeline",
    "capture_animations",
    "collect_temporal",
    "confirm_stuck",
    "install_temporal_observer",
    "page_content",
    "read_timeline",
    "settle_page",
    "wait_for_settle",
]
