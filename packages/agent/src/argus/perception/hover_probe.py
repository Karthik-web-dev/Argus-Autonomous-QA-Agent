"""Hover and keyboard accessibility probe (A-04).

Detects hover-revealed controls and verifies whether keyboard users can reach
them, flags focusable ``opacity: 0`` elements, and verifies hover menus dismiss
when the pointer leaves or Escape is pressed. Emitted ``Finding`` records carry
F-01 ``Step`` sequences replayable through the C-01 replayer.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from argus_contracts.artifacts import RunArtifactLayout
from argus_contracts.models import ElementCatalogEntry, Evidence, Finding, Step
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Page

from argus.browser.session import BrowserSessionFactory
from argus.config import settings
from argus.perception.a11y import (
    AGENT_INJECTED_SELECTOR,
    CONTROL_SELECTOR,
    capture_element_catalog,
    resolve_semantic_locator,
)
from argus.safety.guard import get_run_guard, install_navigation_guard

HidingMechanism = Literal[
    "display:none",
    "visibility:hidden",
    "opacity:0",
    "hidden-attr",
    "aria-hidden",
    "offscreen-clip",
    "dom-inserted",
    "visible",
    "unknown",
]

ORACLE_HOVER_ONLY = "hover-only-control"
ORACLE_OPACITY_FOCUSABLE = "hover-opacity-focusable"
ORACLE_STUCK_MENU = "hover-stuck-menu"

_DOM_CONTROL_STATE_SCRIPT = r"""([controlSelector, injectedSelector]) => {
  const domPath = (el) => {
    const parts = [];
    let cur = el;
    while (cur && cur.nodeType === 1 && cur !== document.body && cur !== document.documentElement) {
      const parent = cur.parentElement;
      if (!parent) break;
      parts.push(Array.prototype.indexOf.call(parent.children, cur));
      cur = parent;
    }
    return parts.reverse().join('.');
  };

  const cssSelector = (el) => {
    if (el.id) return 'css=#' + CSS.escape(el.id);
    const parts = [];
    let cur = el;
    while (cur && cur.nodeType === 1 && cur !== document.documentElement) {
      if (cur === document.body) {
        parts.push('body');
        break;
      }
      if (cur.id) {
        parts.push('#' + CSS.escape(cur.id));
        break;
      }
      const parent = cur.parentElement;
      if (!parent) break;
      const idx = Array.prototype.indexOf.call(parent.children, cur) + 1;
      parts.push(`${cur.tagName.toLowerCase()}:nth-child(${idx})`);
      cur = parent;
    }
    return 'css=' + parts.reverse().join(' > ');
  };

  const text = (el) => (el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim();
  const roleFor = (el) => {
    const explicit = el.getAttribute('role');
    if (explicit) return explicit.trim().split(/\s+/)[0];
    const tag = el.tagName.toLowerCase();
    if (tag === 'a') return el.hasAttribute('href') ? 'link' : null;
    if (tag === 'button') return 'button';
    if (tag === 'textarea') return 'textbox';
    if (tag === 'select') return el.multiple ? 'listbox' : 'combobox';
    if (tag !== 'input') return null;
    const t = (el.getAttribute('type') || 'text').toLowerCase();
    if (t === 'hidden') return null;
    if (['button', 'submit', 'reset', 'image'].includes(t)) return 'button';
    if (t === 'checkbox') return 'checkbox';
    if (t === 'radio') return 'radio';
    if (t === 'range') return 'slider';
    if (t === 'number') return 'spinbutton';
    if (t === 'search') return 'searchbox';
    return 'textbox';
  };

  const accessibleName = (el) => {
    const aria = el.getAttribute('aria-label');
    if (aria && aria.trim()) return aria.trim();
    const labelledby = el.getAttribute('aria-labelledby');
    if (labelledby) {
      const parts = labelledby.split(/\s+/).map(id => document.getElementById(id)).filter(Boolean).map(text);
      if (parts.join(' ').trim()) return parts.join(' ').trim();
    }
    const labels = el.labels ? Array.from(el.labels).map(text).filter(Boolean) : [];
    if (labels.length) return labels.join(' ');
    const tag = el.tagName.toLowerCase();
    const t = (el.getAttribute('type') || '').toLowerCase();
    if (tag === 'input' && ['button', 'submit', 'reset', 'image'].includes(t) && el.value) return el.value;
    return text(el) || el.getAttribute('placeholder') || el.getAttribute('title') || '';
  };

  const classify = (el) => {
    if (el.hasAttribute('hidden')) return { visible: false, mech: 'hidden-attr' };
    for (let node = el; node && node.nodeType === 1; node = node.parentElement) {
      if (node.getAttribute('aria-hidden') === 'true') return { visible: false, mech: 'aria-hidden' };
      const st = getComputedStyle(node);
      if (st.display === 'none') return { visible: false, mech: 'display:none' };
      if (st.visibility === 'hidden' || st.visibility === 'collapse') return { visible: false, mech: 'visibility:hidden' };
      if (Number(st.opacity) <= 0) return { visible: false, mech: 'opacity:0' };
      if (st.clipPath === 'inset(100%)' || st.clip === 'rect(0px, 0px, 0px, 0px)') {
        return { visible: false, mech: 'offscreen-clip' };
      }
    }
    const rect = el.getBoundingClientRect();
    if (!el.getClientRects().length || rect.width <= 0 || rect.height <= 0) {
      return { visible: false, mech: 'display:none' };
    }
    if (rect.right <= 0 || rect.bottom <= 0) {
      return { visible: false, mech: 'offscreen-clip' };
    }
    return { visible: true, mech: 'visible' };
  };

  return Array.from(document.querySelectorAll(controlSelector)).map((el) => {
    if (el.closest(injectedSelector)) return null;
    const role = roleFor(el);
    if (!role) return null;
    const info = classify(el);
    const rect = el.getBoundingClientRect();
    return {
      domPath: domPath(el),
      role,
      name: accessibleName(el),
      selector: cssSelector(el),
      visible: info.visible,
      hidingMechanism: info.mech,
      rect: { x: rect.left, y: rect.top, width: rect.width, height: rect.height },
    };
  }).filter(Boolean);
}"""

_ACTIVE_ELEMENT_SCRIPT = r"""(injectedSelector) => {
  const el = document.activeElement;
  if (!el || el === document.body || el === document.documentElement) return null;
  if (el.closest && el.closest(injectedSelector)) return null;

  const domPath = (node) => {
    const parts = [];
    let cur = node;
    while (cur && cur.nodeType === 1 && cur !== document.body && cur !== document.documentElement) {
      const parent = cur.parentElement;
      if (!parent) break;
      parts.push(Array.prototype.indexOf.call(parent.children, cur));
      cur = parent;
    }
    return parts.reverse().join('.');
  };

  const cssSelector = (node) => {
    if (node.id) return 'css=#' + CSS.escape(node.id);
    const parts = [];
    let cur = node;
    while (cur && cur.nodeType === 1 && cur !== document.documentElement) {
      if (cur === document.body) {
        parts.push('body');
        break;
      }
      if (cur.id) {
        parts.push('#' + CSS.escape(cur.id));
        break;
      }
      const parent = cur.parentElement;
      if (!parent) break;
      const idx = Array.prototype.indexOf.call(parent.children, cur) + 1;
      parts.push(`${cur.tagName.toLowerCase()}:nth-child(${idx})`);
      cur = parent;
    }
    return 'css=' + parts.reverse().join(' > ');
  };

  const text = (n) => (n.innerText || n.textContent || '').replace(/\s+/g, ' ').trim();
  const explicit = el.getAttribute('role');
  const tag = el.tagName.toLowerCase();
  let role = explicit ? explicit.trim().split(/\s+/)[0] : '';
  if (!role) {
    if (tag === 'a' && el.hasAttribute('href')) role = 'link';
    else if (tag === 'button') role = 'button';
    else if (tag === 'textarea') role = 'textbox';
    else if (tag === 'select') role = el.multiple ? 'listbox' : 'combobox';
    else if (tag === 'input') {
      const t = (el.getAttribute('type') || 'text').toLowerCase();
      role = ['button', 'submit', 'reset', 'image'].includes(t) ? 'button'
           : ['checkbox', 'radio', 'slider', 'spinbutton', 'searchbox'].includes(t) ? t : 'textbox';
    } else {
      role = tag;
    }
  }
  let name = el.getAttribute('aria-label') || '';
  if (!name && el.labels && el.labels.length) name = Array.from(el.labels).map(text).filter(Boolean).join(' ');
  if (!name) name = (tag === 'input' ? el.value : text(el)) || el.getAttribute('placeholder') || el.getAttribute('title') || '';

  const ownStyle = getComputedStyle(el);
  const ownOpacity = Number(ownStyle.opacity);
  const parseTransitions = (st) =>
    String(st.transitionDuration || '')
      .split(',')
      .map(part => part.trim())
      .filter(Boolean)
      .map(d => (d.endsWith('ms') ? parseFloat(d) : parseFloat(d) * 1000) || 0);
  let ancestorZeroOpacity = false;
  let visible = ownStyle.display !== 'none' && ownStyle.visibility !== 'hidden' && ownOpacity > 0;
  let maxTransitionMs = Math.max(0, ...parseTransitions(ownStyle));
  for (let node = el.parentElement; node && node.nodeType === 1; node = node.parentElement) {
    const st = getComputedStyle(node);
    if (Number(st.opacity) <= 0) ancestorZeroOpacity = true;
    if (st.display === 'none' || st.visibility === 'hidden' || Number(st.opacity) <= 0) visible = false;
    maxTransitionMs = Math.max(maxTransitionMs, ...parseTransitions(st));
  }
  const rect = el.getBoundingClientRect();
  if (rect.width <= 0 || rect.height <= 0) visible = false;

  return {
    domPath: domPath(el),
    tag,
    role,
    name: name.trim(),
    selector: cssSelector(el),
    display: ownStyle.display,
    visibility: ownStyle.visibility,
    opacity: ownOpacity,
    ancestorZeroOpacity,
    visible,
    maxTransitionMs,
  };
}"""

_TRIGGER_CANDIDATES_SCRIPT = r"""([controlSelector, injectedSelector, maxTargets]) => {
  const isVisible = (el) => {
    if (!el || !el.isConnected || !el.getClientRects().length) return false;
    for (let node = el; node && node.nodeType === 1; node = node.parentElement) {
      const st = getComputedStyle(node);
      if (st.display === 'none' || st.visibility === 'hidden' || Number(st.opacity) <= 0) return false;
    }
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0 && r.bottom > 0 && r.right > 0;
  };

  const cssSelector = (el) => {
    if (el.id) return 'css=#' + CSS.escape(el.id);
    const parts = [];
    let cur = el;
    while (cur && cur.nodeType === 1 && cur !== document.documentElement) {
      if (cur === document.body) {
        parts.push('body');
        break;
      }
      if (cur.id) {
        parts.push('#' + CSS.escape(cur.id));
        break;
      }
      const parent = cur.parentElement;
      if (!parent) break;
      const idx = Array.prototype.indexOf.call(parent.children, cur) + 1;
      parts.push(`${cur.tagName.toLowerCase()}:nth-child(${idx})`);
      cur = parent;
    }
    return 'css=' + parts.reverse().join(' > ');
  };

  const domPath = (node) => {
    const parts = [];
    let cur = node;
    while (cur && cur.nodeType === 1 && cur !== document.body && cur !== document.documentElement) {
      const parent = cur.parentElement;
      if (!parent) break;
      parts.push(Array.prototype.indexOf.call(parent.children, cur));
      cur = parent;
    }
    return parts.reverse().join('.');
  };

  const viewportArea = Math.max(1, innerWidth * innerHeight);
  const seen = new Set();
  const candidates = [];

  const pushCandidate = (el, priority) => {
    if (!el || !isVisible(el) || el.closest(injectedSelector)) return;
    if (el === document.body || el === document.documentElement) return;
    const r = el.getBoundingClientRect();
    if ((r.width * r.height) / viewportArea > 0.75 && el.tagName.toLowerCase() === 'main') return;
    const path = domPath(el);
    if (!path || seen.has(path)) return;
    seen.add(path);
    const label = (el.getAttribute('aria-label') || el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim();
    const role = el.getAttribute('role') || el.tagName.toLowerCase();
    candidates.push({
      domPath: path,
      selector: cssSelector(el),
      role,
      name: label.slice(0, 80),
      priority,
      rect: { x: r.left, y: r.top, width: r.width, height: r.height },
    });
  };

  // 1. Prioritize visible containers holding currently-hidden interactive controls.
  for (const hiddenCtrl of document.querySelectorAll(controlSelector)) {
    if (isVisible(hiddenCtrl) || hiddenCtrl.closest(injectedSelector)) continue;
    let cur = hiddenCtrl.parentElement;
    let depth = 0;
    while (cur && cur !== document.body && depth < 4) {
      if (isVisible(cur) && !['dialog'].includes(cur.tagName.toLowerCase())) {
        pushCandidate(cur, 1);
      }
      cur = cur.parentElement;
      depth += 1;
    }
  }

  // 2. Include visible interactive triggers (menus, buttons, links, tabs).
  const triggers = document.querySelectorAll(
    '[aria-haspopup], [aria-expanded], [role=menuitem], [role=button], [role=tab], button, a[href], li'
  );
  for (const el of triggers) {
    pushCandidate(el, 2);
  }

  // 3. Include compact cards/rows/containers that may attach JS mouseenter handlers
  //    or reveal DOM-inserted controls dynamically on hover.
  const containers = document.querySelectorAll(
    'article, tr, [onmouseenter], [onmouseover], [data-hover], ' +
    '[class*="card" i], [id*="card" i], [class*="menu" i], [class*="drop" i], [class*="row" i]'
  );
  for (const el of containers) {
    pushCandidate(el, 3);
  }

  candidates.sort((a, b) => a.priority - b.priority);
  return candidates.slice(0, maxTargets);
}"""

_AWAY_TARGET_SCRIPT = r"""([unionBox, injectedSelector]) => {
  const overlaps = (rect, box) => {
    return !(
      rect.right <= box.x - 4 ||
      rect.left >= box.x + box.width + 4 ||
      rect.bottom <= box.y - 4 ||
      rect.top >= box.y + box.height + 4
    );
  };

  const cssSelector = (el) => {
    if (el.id) return 'css=#' + CSS.escape(el.id);
    const parts = [];
    let cur = el;
    while (cur && cur.nodeType === 1 && cur !== document.documentElement) {
      if (cur === document.body) { parts.push('body'); break; }
      if (cur.id) { parts.push('#' + CSS.escape(cur.id)); break; }
      const parent = cur.parentElement;
      if (!parent) break;
      const idx = Array.prototype.indexOf.call(parent.children, cur) + 1;
      parts.push(`${cur.tagName.toLowerCase()}:nth-child(${idx})`);
      cur = parent;
    }
    return 'css=' + parts.reverse().join(' > ');
  };

  let awayLocator = 'css=body';
  for (const el of document.querySelectorAll('h1, h2, p, header, footer, aside, nav')) {
    if (el.closest(injectedSelector)) continue;
    const st = getComputedStyle(el);
    if (st.display === 'none' || st.visibility === 'hidden' || Number(st.opacity) <= 0) continue;
    const r = el.getBoundingClientRect();
    if (r.width < 4 || r.height < 4) continue;
    if (!overlaps(r, unionBox)) {
      awayLocator = cssSelector(el);
      break;
    }
  }

  const corners = [
    [1, 1],
    [Math.max(1, innerWidth - 2), 1],
    [1, Math.max(1, innerHeight - 2)],
    [Math.max(1, innerWidth - 2), Math.max(1, innerHeight - 2)],
  ];
  let point = corners[0];
  for (const [cx, cy] of corners) {
    if (
      cx < unionBox.x - 4 ||
      cx > unionBox.x + unionBox.width + 4 ||
      cy < unionBox.y - 4 ||
      cy > unionBox.y + unionBox.height + 4
    ) {
      point = [cx, cy];
      break;
    }
  }
  return { awayLocator, point };
}"""


@dataclass(frozen=True)
class FocusStop:
    """One keyboard Tab focus stop captured before hovering."""

    tab_index: int
    dom_path: str
    tag: str
    role: str
    name: str
    locator: str
    opacity: float
    ancestor_zero_opacity: bool
    display: str
    visibility: str
    visible: bool

    @property
    def is_opacity_zero_focusable(self) -> bool:
        return (
            (self.opacity <= 0.0 or self.ancestor_zero_opacity)
            and self.display != "none"
            and self.visibility not in {"hidden", "collapse"}
        )


@dataclass(frozen=True)
class RevealedElement:
    """One interactive control newly revealed by pointer hover."""

    element: ElementCatalogEntry
    hiding_mechanism: HidingMechanism
    keyboard_reachable: bool
    dismissed_on_unhover: bool
    dismissed_on_escape: bool


@dataclass(frozen=True)
class HoverProbeTargetResult:
    """Hover/unhover/keyboard observations for a single trigger element."""

    trigger_locator: str
    trigger_role: str
    trigger_name: str
    revealed: tuple[RevealedElement, ...] = ()


@dataclass(frozen=True)
class HoverProbeResult:
    """Structured outcome from probing a page for hover and keyboard issues."""

    url: str
    pre_hover_catalog: tuple[ElementCatalogEntry, ...]
    keyboard_stops: tuple[FocusStop, ...]
    targets_probed: int
    target_results: tuple[HoverProbeTargetResult, ...]
    findings: tuple[Finding, ...]
    evidence: Evidence | None = None


def _stable_finding_id(oracle_id: str, *parts: str) -> str:
    payload = json.dumps([oracle_id, *parts], ensure_ascii=True, separators=(",", ":"))
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]
    return f"finding-{digest}"


def _default_symptom_signature(
    role: str,
    name: str,
    *,
    fallback_label: str,
    used_signatures: set[str],
    prefix: str = "",
) -> str:
    base = f'{role} "{name}"' if name.strip() else fallback_label
    if base not in used_signatures:
        used_signatures.add(base)
        return base
    scoped = f"{prefix}{base}" if prefix else f"{fallback_label}:{base}"
    used_signatures.add(scoped)
    return scoped


def _entry_key(entry: ElementCatalogEntry) -> tuple[str, str, str]:
    return entry.role, entry.name, entry.semantic_locator


def _visible_map(catalog: list[ElementCatalogEntry]) -> dict[tuple[str, str, str], ElementCatalogEntry]:
    return {_entry_key(item): item for item in catalog if item.visible}


def _semantic_or_css_locator(entry: ElementCatalogEntry | None, css_selector: str) -> str:
    if entry is not None and entry.semantic_locator:
        return entry.semantic_locator
    return css_selector


async def _traverse_keyboard(page: Page, *, max_tabs: int) -> list[FocusStop]:
    await page.evaluate(
        "() => { if (document.activeElement && document.activeElement.blur) document.activeElement.blur(); "
        "const sel = window.getSelection && window.getSelection(); if (sel) sel.removeAllRanges(); }"
    )
    stops: list[FocusStop] = []
    seen_paths: dict[str, int] = {}
    first_path: str | None = None
    empty_streak = 0

    for tab_idx in range(1, max_tabs + 1):
        try:
            await page.keyboard.press("Tab")
        except PlaywrightError:
            break
        raw = await page.evaluate(_ACTIVE_ELEMENT_SCRIPT, AGENT_INJECTED_SELECTOR)
        if raw is None:
            empty_streak += 1
            if empty_streak >= 2:
                break
            continue
        if raw.get("maxTransitionMs", 0) > 0 and not raw.get("visible", True):
            await asyncio.sleep(min(raw["maxTransitionMs"], 150) / 1000)
            raw = await page.evaluate(_ACTIVE_ELEMENT_SCRIPT, AGENT_INJECTED_SELECTOR) or raw

        empty_streak = 0
        dom_path = str(raw["domPath"])
        if first_path is None:
            first_path = dom_path
        elif dom_path == first_path and len(stops) >= 1:
            break

        repeat_count = seen_paths.get(dom_path, 0) + 1
        seen_paths[dom_path] = repeat_count
        if repeat_count >= 3:
            break

        stops.append(
            FocusStop(
                tab_index=tab_idx,
                dom_path=dom_path,
                tag=str(raw["tag"]),
                role=str(raw["role"]),
                name=str(raw["name"]),
                locator=str(raw["selector"]),
                opacity=float(raw["opacity"]),
                ancestor_zero_opacity=bool(raw["ancestorZeroOpacity"]),
                display=str(raw["display"]),
                visibility=str(raw["visibility"]),
                visible=bool(raw["visible"]),
            )
        )
    return stops


async def _check_trigger_focus_reaches(
    page: Page,
    trigger_selector: str,
    target: ElementCatalogEntry,
    *,
    settle_ms: int,
) -> bool:
    """Return True when focusing the trigger and tabbing reveals and reaches ``target``."""
    try:
        locator = resolve_semantic_locator(page, trigger_selector).first
        await locator.focus(timeout=1500)
    except PlaywrightError:
        return False

    await asyncio.sleep(settle_ms / 1000)
    after_focus = await capture_element_catalog(page)
    if _entry_key(target) not in _visible_map(after_focus):
        return False

    target_locator = target.semantic_locator
    for _ in range(8):
        try:
            await page.keyboard.press("Tab")
        except PlaywrightError:
            return False
        raw = await page.evaluate(_ACTIVE_ELEMENT_SCRIPT, AGENT_INJECTED_SELECTOR)
        if raw is None:
            continue
        if (
            raw["visible"]
            and raw["role"] == target.role
            and raw["name"] == target.name
            and target_locator
        ):
            return True
    return False


async def _compute_away_target(
    page: Page,
    trigger_rect: dict[str, Any],
    revealed_rects: list[dict[str, Any]],
) -> tuple[str, tuple[float, float]]:
    rects = [trigger_rect, *revealed_rects]
    min_x = min(float(r["x"]) for r in rects)
    min_y = min(float(r["y"]) for r in rects)
    max_x = max(float(r["x"]) + float(r["width"]) for r in rects)
    max_y = max(float(r["y"]) + float(r["height"]) for r in rects)
    union_box = {
        "x": min_x,
        "y": min_y,
        "width": max(1.0, max_x - min_x),
        "height": max(1.0, max_y - min_y),
    }
    res = await page.evaluate(_AWAY_TARGET_SCRIPT, [union_box, AGENT_INJECTED_SELECTOR])
    point = res["point"]
    return str(res["awayLocator"]), (float(point[0]), float(point[1]))


async def _probe_settle(page: Page, settle_ms: int) -> None:
    if settle_ms > 0:
        await asyncio.sleep(settle_ms / 1000)
    try:
        await page.evaluate(
            "() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))"
        )
    except PlaywrightError:
        pass


def hover_symptom_matcher(finding: Finding, evidence: Evidence) -> bool:
    """Match a C-01 replay ``Evidence`` bundle back to an A-04 hover finding."""
    expected_steps = len(finding.steps)
    if len(evidence.step_evidence) < expected_steps:
        return False
    normalized_sig = " ".join(finding.symptom_signature.casefold().split())
    stripped_sig = (
        normalized_sig.removeprefix("hover-stuck:")
        .removeprefix("hover-only:")
        .removeprefix("opacity-focus:")
    )
    if finding.oracle_id in {ORACLE_HOVER_ONLY, ORACLE_STUCK_MENU, ORACLE_OPACITY_FOCUSABLE}:
        dom_text = " ".join((evidence.dom_snapshot_after or "").casefold().split())
        if evidence.failed_step_index is None and (
            stripped_sig in dom_text or evidence.actual == "Replay completed."
        ):
            return True
    return False


async def probe_page_hover(
    page: Page,
    *,
    url: str | None = None,
    max_targets: int = 25,
    max_tabs: int = 60,
    settle_ms: int = 120,
    evidence_ref: str = "hover-probe",
) -> HoverProbeResult:
    """Inspect an open page with keyboard traversal followed by bounded hover probes."""
    target_url = url or page.url or "/"
    affected_path = urlsplit(target_url).path or "/"

    await _probe_settle(page, settle_ms)
    pre_catalog = await capture_element_catalog(page)
    pre_dom_states = await page.evaluate(_DOM_CONTROL_STATE_SCRIPT, [CONTROL_SELECTOR, AGENT_INJECTED_SELECTOR])
    dom_state_by_key: dict[tuple[str, str, str], dict[str, Any]] = {}
    for row in pre_dom_states:
        dom_state_by_key.setdefault((row["domPath"], row["role"], row["name"]), row)

    keyboard_stops = await _traverse_keyboard(page, max_tabs=max_tabs)
    visible_focus_dom_paths = {stop.dom_path for stop in keyboard_stops if stop.visible}
    visible_focus_pairs = {(stop.role, stop.name) for stop in keyboard_stops if stop.visible}

    findings: list[Finding] = []
    used_signatures: set[str] = set()
    flagged_opacity_paths: set[str] = set()
    catalog_by_pair: dict[tuple[str, str], ElementCatalogEntry] = {
        (entry.role, entry.name): entry for entry in pre_catalog
    }

    # Finding class 2: opacity:0 yet focusable during keyboard traversal.
    for stop in keyboard_stops:
        if not stop.is_opacity_zero_focusable or stop.dom_path in flagged_opacity_paths:
            continue
        flagged_opacity_paths.add(stop.dom_path)
        entry = catalog_by_pair.get((stop.role, stop.name))
        target_locator = _semantic_or_css_locator(entry, stop.locator)
        sig = _default_symptom_signature(
            stop.role,
            stop.name,
            fallback_label=f"tab-stop-{stop.tab_index}",
            used_signatures=used_signatures,
            prefix="opacity-focus:",
        )
        steps = [
            Step(action="goto", value=target_url),
            *(Step(action="press", locator="", value="Tab") for _ in range(stop.tab_index)),
            Step(action="assert", locator=target_locator),
        ]
        findings.append(
            Finding(
                id=_stable_finding_id(ORACLE_OPACITY_FOCUSABLE, affected_path, target_locator),
                oracle_id=ORACLE_OPACITY_FOCUSABLE,
                symptom_signature=sig,
                confidence=0.92,
                steps=steps,
                evidence_ref=evidence_ref,
                expected=f"Focused control {target_locator} should be visible (opacity > 0) or non-focusable while hidden.",
                actual=(
                    f"Keyboard Tab step {stop.tab_index} focused {stop.role} {stop.name!r} "
                    f"while computed opacity was 0 (ancestor_zero_opacity={stop.ancestor_zero_opacity})."
                ),
                affected_paths=[affected_path],
            )
        )

    # Clear focus and mouse position before hover diffing.
    await page.evaluate(
        "() => { if (document.activeElement && document.activeElement.blur) document.activeElement.blur(); }"
    )
    candidates = await page.evaluate(
        _TRIGGER_CANDIDATES_SCRIPT,
        [CONTROL_SELECTOR, AGENT_INJECTED_SELECTOR, max_targets],
    )

    target_results: list[HoverProbeTargetResult] = []
    seen_hover_only_controls: set[tuple[str, str, str]] = set()
    seen_stuck_controls: set[tuple[str, str, str]] = set()

    for candidate in candidates:
        trigger_css = str(candidate["selector"])
        trigger_locator_str = trigger_css
        trigger_entry = next(
            (
                item
                for item in pre_catalog
                if item.visible and item.role == candidate["role"] and item.name == candidate["name"]
            ),
            None,
        )
        if trigger_entry is not None and trigger_entry.semantic_locator:
            trigger_locator_str = trigger_entry.semantic_locator

        try:
            trigger_loc = resolve_semantic_locator(page, trigger_locator_str)
            if await trigger_loc.count() != 1:
                trigger_loc = resolve_semantic_locator(page, trigger_css)
                trigger_locator_str = trigger_css
            if await trigger_loc.count() != 1:
                continue
        except (PlaywrightError, ValueError):
            continue

        # Ensure baseline unhovered state before taking before-catalog.
        await page.mouse.move(1, 1)
        await _probe_settle(page, settle_ms)
        before_catalog = await capture_element_catalog(page)
        before_visible = _visible_map(before_catalog)

        try:
            await trigger_loc.scroll_into_view_if_needed(timeout=1500)
            await trigger_loc.hover(timeout=2500)
        except PlaywrightError:
            continue

        await _probe_settle(page, settle_ms)
        after_catalog = await capture_element_catalog(page)
        after_visible = _visible_map(after_catalog)
        revealed_entries = [
            entry for key, entry in after_visible.items() if key not in before_visible
        ]
        if not revealed_entries:
            await page.mouse.move(1, 1)
            continue

        post_dom_states = await page.evaluate(_DOM_CONTROL_STATE_SCRIPT, [CONTROL_SELECTOR, AGENT_INJECTED_SELECTOR])
        post_dom_by_pair: dict[tuple[str, str], dict[str, Any]] = {}
        for row in post_dom_states:
            if row["visible"]:
                post_dom_by_pair.setdefault((row["role"], row["name"]), row)

        revealed_rects = [
            post_dom_by_pair[(entry.role, entry.name)]["rect"]
            for entry in revealed_entries
            if (entry.role, entry.name) in post_dom_by_pair
        ]
        away_locator, away_point = await _compute_away_target(page, candidate["rect"], revealed_rects)

        # Unhover dismissal probe while mouse was genuinely hovering this trigger.
        await page.mouse.move(away_point[0], away_point[1])
        await _probe_settle(page, settle_ms)
        unhover_visible = _visible_map(await capture_element_catalog(page))
        escaped_visible: dict[tuple[str, str, str], ElementCatalogEntry] | None = None
        if any(_entry_key(entry) in unhover_visible for entry in revealed_entries):
            try:
                await page.keyboard.press("Escape")
                await _probe_settle(page, settle_ms)
            except PlaywrightError:
                pass
            escaped_visible = _visible_map(await capture_element_catalog(page))

        revealed_records: list[RevealedElement] = []
        for entry in revealed_entries:
            key = _entry_key(entry)
            post_row = post_dom_by_pair.get((entry.role, entry.name))
            dom_path = str(post_row["domPath"]) if post_row else ""
            pre_row = dom_state_by_key.get((dom_path, entry.role, entry.name))
            if pre_row is None:
                # Try matching hidden entry from pre_dom_states by (role, name).
                pre_row = next(
                    (
                        row
                        for row in pre_dom_states
                        if not row["visible"] and row["role"] == entry.role and row["name"] == entry.name
                    ),
                    None,
                )
            hiding_mech: HidingMechanism = (
                pre_row["hidingMechanism"] if pre_row is not None else "dom-inserted"
            )

            kb_reachable = (
                (bool(dom_path) and dom_path in visible_focus_dom_paths)
                or (entry.role, entry.name) in visible_focus_pairs
            )
            if not kb_reachable:
                kb_reachable = await _check_trigger_focus_reaches(
                    page, trigger_locator_str, entry, settle_ms=settle_ms,
                )
                await page.evaluate(
                    "() => { if (document.activeElement && document.activeElement.blur) document.activeElement.blur(); }"
                )

            dismissed_on_unhover = key not in unhover_visible
            dismissed_on_escape = (
                dismissed_on_unhover
                if escaped_visible is None
                else (key not in escaped_visible)
            )
            revealed_records.append(
                RevealedElement(
                    element=entry,
                    hiding_mechanism=hiding_mech,
                    keyboard_reachable=kb_reachable,
                    dismissed_on_unhover=dismissed_on_unhover,
                    dismissed_on_escape=dismissed_on_escape,
                )
            )

            # Finding class 1: hover-revealed control unreachable by keyboard.
            already_flagged_opacity = bool(dom_path) and dom_path in flagged_opacity_paths
            if not kb_reachable and not already_flagged_opacity and key not in seen_hover_only_controls:
                seen_hover_only_controls.add(key)
                sig = _default_symptom_signature(
                    entry.role,
                    entry.name,
                    fallback_label=f"hover-control-{entry.id}",
                    used_signatures=used_signatures,
                    prefix="hover-only:",
                )
                steps = [
                    Step(action="goto", value=target_url),
                    Step(action="hover", locator=trigger_locator_str),
                    Step(action="wait", value=None, timeout_ms=max(100, settle_ms)),
                    Step(action="assert", locator=entry.semantic_locator),
                ]
                findings.append(
                    Finding(
                        id=_stable_finding_id(ORACLE_HOVER_ONLY, affected_path, entry.semantic_locator),
                        oracle_id=ORACLE_HOVER_ONLY,
                        symptom_signature=sig,
                        confidence=0.95,
                        steps=steps,
                        evidence_ref=evidence_ref,
                        expected=(
                            f"Control {entry.role} {entry.name!r} revealed by hover should also be "
                            "reachable using keyboard navigation."
                        ),
                        actual=(
                            f"Control {entry.role} {entry.name!r} (hidden via {hiding_mech}) was revealed "
                            f"only after hovering {trigger_locator_str} and was unreachable via keyboard."
                        ),
                        affected_paths=[affected_path],
                    )
                )

            # Finding class 3: hover menu doesn't dismiss on pointer leave or Escape.
            if not dismissed_on_unhover and not dismissed_on_escape and key not in seen_stuck_controls:
                seen_stuck_controls.add(key)
                sig = _default_symptom_signature(
                    entry.role,
                    entry.name,
                    fallback_label=f"stuck-menu-{entry.id}",
                    used_signatures=used_signatures,
                    prefix="hover-stuck:",
                )
                steps = [
                    Step(action="goto", value=target_url),
                    Step(action="hover", locator=trigger_locator_str),
                    Step(action="wait", value=None, timeout_ms=max(100, settle_ms)),
                    Step(action="hover", locator=away_locator),
                    Step(action="press", locator="", value="Escape"),
                    Step(action="wait", value=None, timeout_ms=max(100, settle_ms)),
                    Step(action="assert", locator=entry.semantic_locator),
                ]
                findings.append(
                    Finding(
                        id=_stable_finding_id(ORACLE_STUCK_MENU, affected_path, entry.semantic_locator),
                        oracle_id=ORACLE_STUCK_MENU,
                        symptom_signature=sig,
                        confidence=0.9,
                        steps=steps,
                        evidence_ref=evidence_ref,
                        expected=(
                            f"Hover-revealed control {entry.role} {entry.name!r} should dismiss "
                            "when the pointer moves away or Escape is pressed."
                        ),
                        actual=(
                            f"Hovering {trigger_locator_str} revealed {entry.role} {entry.name!r} "
                            f"(hiding={hiding_mech}), which stayed visible after moving away and pressing Escape."
                        ),
                        affected_paths=[affected_path],
                    )
                )

        target_results.append(
            HoverProbeTargetResult(
                trigger_locator=trigger_locator_str,
                trigger_role=str(candidate["role"]),
                trigger_name=str(candidate["name"]),
                revealed=tuple(revealed_records),
            )
        )

    evidence = Evidence(
        finding_id=findings[0].id if findings else "hover-probe-clean",
        steps=findings[0].steps if findings else [Step(action="goto", value=target_url)],
        expected=(
            "All interactive controls are keyboard accessible, visible when focused, "
            "and dismiss properly after hover."
        ),
        actual=(
            findings[0].actual
            if findings
            else f"Probed {len(target_results)} hover target(s) and {len(keyboard_stops)} Tab stop(s): 0 issues."
        ),
        dom_snapshot_after=None,
    )

    return HoverProbeResult(
        url=target_url,
        pre_hover_catalog=tuple(pre_catalog),
        keyboard_stops=tuple(keyboard_stops),
        targets_probed=len(target_results),
        target_results=tuple(target_results),
        findings=tuple(findings),
        evidence=evidence,
    )


async def run_hover_probe(
    target_url: str,
    *,
    layout: RunArtifactLayout | None = None,
    browser_factory: BrowserSessionFactory | None = None,
    artifact_dir: Path | None = None,
    run_id: str = "hover-probe",
    max_targets: int = 25,
    max_tabs: int = 60,
    settle_ms: int = 120,
) -> HoverProbeResult:
    """Open an isolated F-05 browser context guarded by D-07 and probe ``target_url``."""
    parsed = urlsplit(target_url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError(f"target_url must be HTTP(S): {target_url!r}")

    browser_artifact_dir = (
        artifact_dir
        if artifact_dir is not None
        else (layout.artifacts_dir if layout is not None else Path("artifacts") / "hover_probe")
    )
    evidence_ref = str(layout.artifacts_dir) if layout is not None else "hover-probe"
    guard = get_run_guard(layout.run_dir.name if layout is not None else run_id, target_url=target_url)
    if not guard.is_domain_allowed(target_url):
        from argus.safety.guard import ActionGuard

        guard = ActionGuard.for_target(target_url)

    async def _run_with_factory(factory: BrowserSessionFactory) -> HoverProbeResult:
        session, _ = await factory.new_context(settings.browser, artifact_id=run_id)
        try:
            await install_navigation_guard(session.context, guard)
            await session.page.goto(target_url, wait_until="domcontentloaded", timeout=30000)
            return await probe_page_hover(
                session.page,
                url=target_url,
                max_targets=max_targets,
                max_tabs=max_tabs,
                settle_ms=settle_ms,
                evidence_ref=evidence_ref,
            )
        finally:
            await session.close()

    if browser_factory is not None:
        return await _run_with_factory(browser_factory)
    async with BrowserSessionFactory(artifact_dir=browser_artifact_dir) as owned_factory:
        return await _run_with_factory(owned_factory)


async def probe_pages_hover(
    urls: list[str],
    *,
    target_url: str,
    layout: RunArtifactLayout | None = None,
    run_id: str = "hover-probe",
    max_targets: int = 12,
    max_tabs: int = 30,
    settle_ms: int = 120,
) -> list[HoverProbeResult]:
    """Probe several already-explored pages in one guarded browser context.

    A page that fails to load or probe is skipped; the rest still run."""
    guard = get_run_guard(layout.run_dir.name if layout is not None else run_id, target_url=target_url)
    if not guard.is_domain_allowed(target_url):
        from argus.safety.guard import ActionGuard

        guard = ActionGuard.for_target(target_url)
    artifact_dir = layout.artifacts_dir if layout is not None else Path("artifacts") / "hover_probe"
    evidence_ref = str(layout.artifacts_dir) if layout is not None else "hover-probe"
    results: list[HoverProbeResult] = []
    async with BrowserSessionFactory(artifact_dir=artifact_dir) as factory:
        session, _ = await factory.new_context(settings.browser, artifact_id=f"{run_id}-hover")
        try:
            await install_navigation_guard(session.context, guard)
            for url in urls:
                if not guard.is_domain_allowed(url):
                    continue
                try:
                    await session.page.goto(url, wait_until="domcontentloaded", timeout=15000)
                    results.append(await probe_page_hover(
                        session.page, url=url, max_targets=max_targets, max_tabs=max_tabs,
                        settle_ms=settle_ms, evidence_ref=evidence_ref))
                except (TimeoutError, PlaywrightError):
                    continue
        finally:
            await session.close()
    return results


def run_hover_probe_sync(target_url: str, **kwargs: Any) -> HoverProbeResult:
    """Synchronous wrapper around :func:`run_hover_probe`."""
    return asyncio.run(run_hover_probe(target_url, **kwargs))


__all__ = [
    "ORACLE_HOVER_ONLY",
    "ORACLE_OPACITY_FOCUSABLE",
    "ORACLE_STUCK_MENU",
    "FocusStop",
    "HidingMechanism",
    "HoverProbeResult",
    "HoverProbeTargetResult",
    "RevealedElement",
    "hover_symptom_matcher",
    "probe_page_hover",
    "probe_pages_hover",
    "run_hover_probe",
    "run_hover_probe_sync",
]
