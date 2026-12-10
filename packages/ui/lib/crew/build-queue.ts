/** A part of the page for the build crew to put up: a panel, or one piece of text. */
export interface BuildUnit {
  kind: "box" | "text";
  /** The box this sits in. It has to be up first. */
  parent: BuildUnit | null;
  claimed: boolean;
  revealed: boolean;
}

export interface Rect {
  left: number;
  top: number;
  right: number;
  bottom: number;
}

const MIN_VISIBLE = 0.1;
const MIN_VISIBLE_TALL = 0.35;
/** Work on a unit stops once less than this much of it can be seen. */
export const ABANDON_BELOW = 0.05;

export function intersect(a: Rect, b: Rect): Rect {
  return { left: Math.max(a.left, b.left), top: Math.max(a.top, b.top), right: Math.min(a.right, b.right), bottom: Math.min(a.bottom, b.bottom) };
}

/** How much of a rect can be seen, as a share of the most that could fit in the view. */
export function visibleFraction(rect: Rect, view: Rect): number {
  const seen = intersect(rect, view);
  const width = Math.min(rect.right - rect.left, view.right - view.left);
  const height = Math.min(rect.bottom - rect.top, view.bottom - view.top);
  if (width <= 0 || height <= 0) return 0;
  return (Math.max(0, seen.right - seen.left) * Math.max(0, seen.bottom - seen.top)) / (width * height);
}

/** Something tall waits until more of it has come up, unless its top has already gone by. */
export function canStart(rect: Rect, view: Rect, fraction: number): boolean {
  const tall = rect.top >= view.top && rect.bottom - rect.top > (view.bottom - view.top) / 2;
  return fraction >= (tall ? MIN_VISIBLE_TALL : MIN_VISIBLE);
}

/** The next job: any free box in view, otherwise the first free text in reading order. */
export function nextUnit<T extends BuildUnit>(visible: readonly T[], random: () => number = Math.random): T | null {
  const free = visible.filter((unit) => !unit.revealed && !unit.claimed && (!unit.parent || unit.parent.revealed));
  const boxes = free.filter((unit) => unit.kind === "box");
  if (boxes.length) return boxes[Math.floor(random() * boxes.length)];
  return free[0] ?? null;
}
