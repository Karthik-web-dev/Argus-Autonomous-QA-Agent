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

  const evaluate = () => {
    const t = now();
    const anim = runningAnimations();
    const busy = busyCount();
    const last = state.animations[state.animations.length - 1];
    if (!last || last.running !== anim.running || last.total !== anim.total || last.busy !== busy)
      push(state.animations, { t, running: anim.running, total: anim.total, busy });
    const quiet = t - state.lastMutationAt >= QUIET_MS;
    const phase = anim.running === 0 && busy === 0 && quiet && document.readyState !== 'loading' ? 'settled' : 'running';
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

  const observer = new MutationObserver((records) => {
    const t = now();
    state.mutationCount += records.length;
    state.lastMutationAt = t;
    let liveSeen = false;
    for (const record of records) {
      push(state.mutations, { t, type: record.type, target: record.target.nodeName, attribute: record.attributeName || null });
      if (!liveSeen) liveSeen = recordLive(record.target, t);
    }
  });
  const start = () => observer.observe(document, { subtree: true, childList: true, attributes: true, characterData: true });
  start();

  document.addEventListener('focusin', (event) => push(state.focus, { t: now(), type: 'focus', element: describe(event.target) }), true);
  document.addEventListener('focusout', (event) => push(state.focus, { t: now(), type: 'blur', element: describe(event.target) }), true);
  setInterval(evaluate, SAMPLE_MS);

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
    "TEMPORAL_OBSERVER_SCRIPT",
    "SettleResult",
    "TemporalTimeline",
    "capture_animations",
    "install_temporal_observer",
    "read_timeline",
    "settle_page",
    "wait_for_settle",
]
