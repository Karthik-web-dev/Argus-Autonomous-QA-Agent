import { useLayoutEffect, useRef, type ReactNode } from "react";
import { CrewCursor } from "@/components/crew/marks";
import { ABANDON_BELOW, canStart, intersect, nextUnit, visibleFraction, type BuildUnit, type Rect } from "@/lib/crew/build-queue";
import { BUILDERS } from "@/lib/crew/identity";
import { useBuildAnimation } from "@/lib/crew/preference";
import { stepSpring, type SpringState } from "@/lib/crew/spring";
import "./build-crew.css";

const DRAG_MS = [300, 480] as const;
const LAUNCH_SPREAD_MS = 320;
const REST_MS = 90;
const RETURN_HZ = 2.6;
const TRAVEL_TIMEOUT_MS = 700;
const TYPE_MS_PER_CHAR = 123;
const TYPE_MIN_MS = 50;
const TYPE_MAX_MS = 220;
const FADE_MS = 170;

/** Text in these is left alone: it is code, a form value, a drawing or a page being tested. */
const NO_TEXT = "pre,code,textarea,select,svg,iframe,canvas,video,[aria-hidden='true'],[data-crew-skip]";

interface Unit extends BuildUnit {
  el: HTMLElement;
  parent: Unit | null;
  /** Scrolling ancestors inside the page, which can hide it as well as the page's own edge. */
  scrollers: HTMLElement[];
  /** Has been in view, ready to build. */
  seen: boolean;
}

/** How one job is done. Drawn again for each, so no two look the same. */
interface DrawStyle {
  fromRight: boolean;
  fromBottom: boolean;
  dragMs: number;
  across: number;
  down: number;
  pauseMs: number;
  speed: number;
}

/** Positions are in window pixels: cursors fly between the page and the dock above it. */
interface Builder extends SpringState {
  cursor: HTMLElement;
  seat: HTMLElement | null;
  phase: "docked" | "idle" | "travel" | "select" | "build" | "type" | "return";
  style: DrawStyle;
  /** How far the flight path curves to one side. */
  bend: number;
  /** Takes no job before this time. */
  freeAt: number;
  unit: Unit | null;
  since: number;
  typeMs: number;
  marks: HTMLElement[];
}

const between = (low: number, high: number) => low + Math.random() * (high - low);
const ease = (t: number) => (t < 0.5 ? 4 * t ** 3 : 1 - (2 - 2 * t) ** 3 / 2);

function drawStyle(): DrawStyle {
  return {
    fromRight: Math.random() < 0.35, fromBottom: Math.random() < 0.3, dragMs: between(...DRAG_MS),
    across: between(0.75, 1.3), down: between(0.75, 1.3), pauseMs: between(20, 110), speed: between(3.8, 6),
  };
}

/** Spring towards a point along a curve that straightens as it gets near. True on arrival. */
function flyTo(builder: Builder, target: { x: number; y: number }, seconds: number, speed: number): boolean {
  const dx = target.x - builder.x;
  const dy = target.y - builder.y;
  stepSpring(builder, { x: target.x - dy * builder.bend, y: target.y + dx * builder.bend }, seconds, speed);
  return Math.hypot(target.x - builder.x, target.y - builder.y) < 3;
}

/**
 * Cosmetic: a crew of named cursors leaves the dock (``CrewDock``) to put the page up as it
 * opens, then flies back. They drag out every ``data-crew-unit`` box, then type its text.
 * It only sets ``data-build`` on elements, never moves or wraps them, so React can keep
 * updating the page meanwhile. Give it a new ``key`` to build again. Switched off
 * (``useBuildAnimation``), the crew stays docked and the page is simply there.
 */
export function BuildCrew({ children }: { children: ReactNode }) {
  const areaRef = useRef<HTMLDivElement>(null);
  const layerRef = useRef<HTMLDivElement>(null);
  const cursorsRef = useRef<HTMLDivElement>(null);
  const on = useBuildAnimation((state) => state.on);

  // Before paint, so nothing flashes before it is built.
  useLayoutEffect(() => {
    const area = areaRef.current;
    const layer = layerRef.current;
    const cursors = cursorsRef.current;
    if (!area || !layer || !cursors || !on) return;
    return startCrew(area, layer, cursors);
  }, [on]);

  return (
    <div ref={areaRef} className="build-area">
      {children}
      <div ref={layerRef} className="build-layer" aria-hidden="true" />
      <div ref={cursorsRef} className="build-cursors" aria-hidden="true">
        {BUILDERS.map((member) => <CrewCursor key={member.id} member={member} />)}
      </div>
    </div>
  );
}

function startCrew(area: HTMLElement, layer: HTMLElement, cursors: HTMLElement): () => void {
  const page = area.parentElement ?? area;
  const boxes = new Map<Element, Unit>();
  let units: Unit[] = [];
  let request = 0;
  let last = 0;
  let scrolled = false;

  // A phone has no room for all of them.
  const crew = window.innerWidth < 760 ? BUILDERS.slice(0, 5) : BUILDERS;
  const builders = crew.map((member, index): Builder => ({
    cursor: cursors.children[index] as HTMLElement, seat: document.querySelector<HTMLElement>(`[data-seat="${member.id}"]`),
    phase: "docked", unit: null, style: drawStyle(), bend: between(-0.35, 0.35), freeAt: 0, since: 0, typeMs: 0, marks: [], x: 0, y: 0, vx: 0, vy: 0,
  }));

  /** A builder's place in the dock, or just above the window when the dock doesn't fit. */
  function seatOf(builder: Builder): { x: number; y: number } {
    const seat = builder.seat?.firstElementChild?.getBoundingClientRect();
    if (seat?.width) return { x: seat.left + 2, y: seat.top + 2 };
    return { x: window.innerWidth * (0.4 + (0.5 * builders.indexOf(builder)) / builders.length), y: -48 };
  }

  function show(builder: Builder): void {
    const { cursor, seat, phase } = builder;
    cursor.style.transform = `translate3d(${builder.x}px, ${builder.y}px, 0)`;
    cursor.dataset.on = String(phase !== "docked");
    cursor.dataset.tool = phase === "type" ? "type" : phase === "select" || phase === "build" ? (builder.unit?.kind === "text" ? "type" : "cross") : "arrow";
    if (seat) seat.dataset.away = String(phase !== "docked");
  }

  const pageView = (): Rect => intersect(page.getBoundingClientRect(), { left: 0, top: 0, right: window.innerWidth, bottom: window.innerHeight });
  const viewOf = (unit: Unit, view: Rect) => unit.scrollers.reduce((seen, node) => intersect(seen, node.getBoundingClientRect()), view);

  function addUnit(el: HTMLElement, kind: Unit["kind"]): Unit {
    let parent: Unit | null = null;
    const scrollers: HTMLElement[] = [];
    for (let node = el.parentElement; node && node !== area; node = node.parentElement) {
      parent ??= boxes.get(node) ?? null;
      if (/auto|scroll/.test(getComputedStyle(node).overflowY)) scrollers.push(node);
    }
    const unit: Unit = { el, kind, parent, scrollers, claimed: false, revealed: false, seen: false };
    units.push(unit);
    return unit;
  }

  function addBoxes(): void {
    // Document order, so an outer box is known before the ones in it.
    const found = [...area.querySelectorAll<HTMLElement>("[data-crew-unit]")].filter((el) => !boxes.has(el));
    for (const el of found) boxes.set(el, addUnit(el, "box"));
    for (const el of found) el.dataset.build = "waiting";
  }

  /** Queue the text a box holds now. Text that arrives once it is up is shown at once. */
  function addText(box: Unit): void {
    const walker = document.createTreeWalker(box.el, NodeFilter.SHOW_TEXT);
    const found = new Set<HTMLElement>();
    while (walker.nextNode()) {
      const el = walker.currentNode.parentElement;
      if (!el || !walker.currentNode.nodeValue?.trim() || found.has(el)) continue;
      if (el === box.el || el.closest(NO_TEXT) || el.closest("[data-crew-unit]") !== box.el) continue;
      const size = el.getBoundingClientRect();
      if (size.width < 2 || size.height < 2 || !el.checkVisibility()) continue;
      found.add(el);
    }
    // Hiding an element hides what is in it, so text inside queued text comes with it.
    const outer = [...found].filter((el) => ![...found].some((other) => other !== el && other.contains(el)));
    // Measure them all before hiding any: alternating would lay the page out again each time.
    for (const el of outer) addUnit(el, "text");
    for (const el of outer) el.dataset.build = "waiting";
  }

  function reveal(unit: Unit): void {
    if (unit.revealed) return;
    if (unit.parent) reveal(unit.parent);
    unit.revealed = true;
    if (unit.kind === "box" && unit.el.isConnected) addText(unit);
    delete unit.el.dataset.build;
  }

  function release(builder: Builder, fade: boolean): void {
    for (const mark of builder.marks) {
      if (fade) {
        mark.style.opacity = "0";
        window.setTimeout(() => mark.remove(), FADE_MS);
      } else mark.remove();
    }
    if (builder.unit) {
      builder.unit.claimed = false;
      if (!builder.unit.revealed) {
        builder.unit.el.dataset.build = "waiting";
        builder.unit.el.style.removeProperty("--build-left");
      }
    }
    Object.assign(builder, { marks: [], unit: null, phase: "idle", bend: between(-0.35, 0.35), vx: 0, vy: 0 });
  }

  function addMark(builder: Builder, className: string): HTMLElement {
    const mark = document.createElement("div");
    mark.className = className;
    if (className === "build-frame") mark.innerHTML = "<i></i><i></i><i></i><i></i>";
    layer.append(mark);
    builder.marks.push(mark);
    return mark;
  }

  function enter(builder: Builder, phase: Builder["phase"], now: number): void {
    builder.phase = phase;
    builder.since = now;
  }

  function jump(builder: Builder, x: number, y: number): void {
    Object.assign(builder, { x, y, vx: 0, vy: 0 });
  }

  function drive(builder: Builder, unit: Unit, box: Rect, view: Rect, offset: DOMRect, now: number, seconds: number): void {
    const width = box.right - box.left;
    const height = box.bottom - box.top;
    const elapsed = now - builder.since;
    const { style } = builder;
    // A box taller than the page is dragged only as far as can be seen.
    const top = Math.max(box.top, view.top);
    const bottom = Math.max(top, Math.min(box.bottom, view.bottom));
    const line = box.top + Math.min(14, height / 2);

    if (builder.phase === "travel") {
      const target = unit.kind === "text" ? { x: box.left, y: line }
        : { x: style.fromRight ? box.right - 2 : box.left + 2, y: style.fromBottom ? bottom - 2 : top + 2 };
      const arrived = flyTo(builder, target, seconds, style.speed);
      if (!arrived && elapsed <= TRAVEL_TIMEOUT_MS) return;
      jump(builder, target.x, target.y);
      enter(builder, "select", now);
    } else if (builder.phase === "select") {
      if (elapsed < style.pauseMs) return;
      if (unit.kind === "box") {
        addMark(builder, "build-frame");
        addMark(builder, "build-size");
        enter(builder, "build", now);
      } else {
        builder.typeMs = between(0.8, 1.5) * Math.max(TYPE_MIN_MS, Math.min(TYPE_MAX_MS, (unit.el.textContent ?? "").trim().length * TYPE_MS_PER_CHAR));
        unit.el.dataset.build = "typing";
        enter(builder, "type", now);
      }
    } else if (builder.phase === "build") {
      const progress = Math.min(1, elapsed / style.dragMs);
      // Across and down at slightly different paces, as a hand would.
      const wide = width * ease(progress ** style.across);
      const high = (bottom - top) * ease(progress ** style.down);
      const left = style.fromRight ? box.right - wide : box.left;
      const upper = style.fromBottom ? bottom - high : top;
      const [frame, size] = builder.marks;
      frame.style.cssText = `left:${left - offset.left}px;top:${upper - offset.top}px;width:${wide}px;height:${high}px`;
      size.style.cssText = `left:${left - offset.left + wide / 2}px;top:${upper - offset.top + high - 24}px`;
      size.textContent = `${Math.round(wide)} × ${Math.round(height * ease(progress ** style.down))}`;
      jump(builder, style.fromRight ? left + 2 : left + wide - 2, style.fromBottom ? upper + 2 : upper + high - 2);
      if (progress < 1) return;
      reveal(unit);
      release(builder, true);
      builder.freeAt = now + between(0, REST_MS);
    } else if (builder.phase === "type") {
      const progress = Math.min(1, elapsed / builder.typeMs);
      unit.el.style.setProperty("--build-left", `${(1 - progress) * 100}%`);
      jump(builder, box.left + width * progress, line);
      if (progress < 1) return;
      unit.el.style.removeProperty("--build-left");
      reveal(unit);
      release(builder, false);
      builder.freeAt = now + between(0, REST_MS);
    }
  }

  function tick(now: number): void {
    request = 0;
    const seconds = last ? (now - last) / 1000 : 0;
    // Everyone was docked: leave one by one, not all at once.
    if (!last) for (const builder of builders) builder.freeAt = now + between(0, LAUNCH_SPREAD_MS);
    last = now;
    const view = pageView();
    const offset = area.getBoundingClientRect();

    units = units.filter((unit) => {
      if (unit.el.isConnected) return !unit.revealed;
      boxes.delete(unit.el);
      return false;
    });
    const rects = new Map<Unit, { box: Rect; view: Rect; fraction: number }>();
    const measure = (unit: Unit) => {
      let seen = rects.get(unit);
      if (!seen) {
        const box = unit.el.getBoundingClientRect();
        const visible = viewOf(unit, view);
        rects.set(unit, seen = { box, view: visible, fraction: visibleFraction(box, visible) });
      }
      return seen;
    };

    for (const builder of builders) {
      if (builder.unit && (!builder.unit.el.isConnected || builder.unit.revealed || measure(builder.unit).fraction < ABANDON_BELOW)) release(builder, false);
    }
    // Whatever the reader has scrolled past, up or down, is done: show it and leave the crew
    // to what is in view. Being pushed out of view by new content does not count.
    for (const unit of [...units]) {
      const { box, view: visible, fraction } = measure(unit);
      if (box.bottom <= box.top || fraction > 0) continue;
      if (box.bottom <= visible.top || (unit.seen && scrolled)) reveal(unit);
      else unit.seen = false;
    }
    scrolled = false;

    const ready = units.filter((unit) => {
      const { box, view: visible, fraction } = measure(unit);
      if (unit.revealed || !canStart(box, visible, fraction)) return false;
      unit.seen = true;
      return true;
    });
    ready.sort((a, b) => (a.el.compareDocumentPosition(b.el) & Node.DOCUMENT_POSITION_FOLLOWING ? -1 : 1));
    // A box going up may hold text to type, so nobody heads home until it is done.
    const moreToCome = ready.some((unit) => unit.kind === "box");
    for (const builder of builders) {
      if (builder.unit || now < builder.freeAt) continue;
      const unit = nextUnit(ready);
      if (!unit) {
        if (builder.phase === "idle" && !moreToCome) builder.phase = "return";
        continue;
      }
      if (builder.phase === "docked") {
        const seat = seatOf(builder);
        jump(builder, seat.x, seat.y);
      }
      unit.claimed = true;
      builder.unit = unit;
      builder.style = drawStyle();
      enter(builder, "travel", now);
    }

    for (const builder of builders) {
      if (builder.unit) {
        const { box, view: visible } = measure(builder.unit);
        drive(builder, builder.unit, box, visible, offset, now, seconds);
      } else if (builder.phase === "return" && flyTo(builder, seatOf(builder), seconds, RETURN_HZ)) builder.phase = "docked";
      show(builder);
    }

    // With everyone docked and no work in view, rest until the page changes or scrolls.
    if (ready.length || builders.some((builder) => builder.phase !== "docked")) request = requestAnimationFrame(tick);
    else last = 0;
  }

  function wake(): void {
    if (!request && units.length) request = requestAnimationFrame(tick);
  }

  function onScroll(): void {
    scrolled = true;
    wake();
  }

  /** Never keep someone waiting for a control they have already reached. */
  function onFocus(event: FocusEvent): void {
    const target = event.target as Node;
    for (const unit of [...units]) if (unit.el.contains(target)) reveal(unit);
    for (const unit of [...units]) if (unit.kind === "text" && (unit.el.contains(target) || target.contains(unit.el))) reveal(unit);
  }

  addBoxes();
  wake();
  const added = new MutationObserver((changes) => {
    if (changes.every((change) => layer.contains(change.target))) return;
    addBoxes();
    wake();
  });
  added.observe(area, { childList: true, subtree: true });
  const resized = new ResizeObserver(wake);
  resized.observe(area);
  resized.observe(page);
  // On the window: the dashboard scrolls inside the page, the landing page scrolls whole.
  window.addEventListener("scroll", onScroll, { passive: true, capture: true });
  area.addEventListener("focusin", onFocus);

  return () => {
    cancelAnimationFrame(request);
    added.disconnect();
    resized.disconnect();
    window.removeEventListener("scroll", onScroll, { capture: true });
    area.removeEventListener("focusin", onFocus);
    for (const builder of builders) {
      release(builder, false);
      builder.phase = "docked";
      show(builder);
    }
    layer.querySelectorAll(".build-frame,.build-size").forEach((mark) => mark.remove());
    for (const unit of units) delete unit.el.dataset.build;
  };
}
