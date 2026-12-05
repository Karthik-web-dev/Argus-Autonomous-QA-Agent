import type { ReplayEvent } from "@/lib/replay";

/** One recorded pointer position, in recorded-page pixels, at an absolute time (ms). */
export interface CursorSample {
  t: number;
  x: number;
  y: number;
}

export interface CursorTrack {
  samples: CursorSample[];
  clicks: CursorSample[];
}

const INCREMENTAL_EVENT = 3;
const SOURCE_MOUSE_MOVE = 1;
const SOURCE_MOUSE_INTERACTION = 2;
const SOURCE_TOUCH_MOVE = 6;
const INTERACTION_CLICK = 2;
const INTERACTION_DBLCLICK = 4;

/** A gap longer than this between samples means the pointer was resting, not moving. */
const IDLE_GAP_MS = 400;

interface IncrementalData {
  source?: number;
  type?: number;
  x?: number;
  y?: number;
  positions?: { x: number; y: number; timeOffset?: number }[];
}

/** Pointer moves and clicks from rrweb events, sorted by time. */
export function cursorTrack(events: ReplayEvent[]): CursorTrack {
  const samples: CursorSample[] = [];
  const clicks: CursorSample[] = [];
  for (const event of events) {
    if (event.type !== INCREMENTAL_EVENT) continue;
    const data = event.data as IncrementalData | undefined;
    if (!data) continue;
    if ((data.source === SOURCE_MOUSE_MOVE || data.source === SOURCE_TOUCH_MOVE) && data.positions) {
      for (const position of data.positions) {
        samples.push({ t: event.timestamp + (position.timeOffset ?? 0), x: position.x, y: position.y });
      }
    } else if (data.source === SOURCE_MOUSE_INTERACTION && typeof data.x === "number" && typeof data.y === "number") {
      const point = { t: event.timestamp, x: data.x, y: data.y };
      samples.push(point);
      if (data.type === INTERACTION_CLICK || data.type === INTERACTION_DBLCLICK) clicks.push(point);
    }
  }
  samples.sort((a, b) => a.t - b.t);
  clicks.sort((a, b) => a.t - b.t);
  return { samples, clicks };
}

function catmullRom(p0: number, p1: number, p2: number, p3: number, u: number): number {
  const u2 = u * u;
  const u3 = u2 * u;
  return 0.5 * (2 * p1 + (-p0 + p2) * u + (2 * p0 - 5 * p1 + 4 * p2 - p3) * u2 + (-p0 + 3 * p1 - 3 * p2 + p3) * u3);
}

/** Smooth pointer position at time t, or null before the first recorded move. */
export function cursorAt(samples: CursorSample[], t: number): { x: number; y: number } | null {
  if (samples.length === 0 || t < samples[0].t) return null;
  const last = samples[samples.length - 1];
  if (t >= last.t) return { x: last.x, y: last.y };
  let low = 0;
  let high = samples.length - 1;
  while (high - low > 1) {
    const mid = (low + high) >> 1;
    if (samples[mid].t <= t) low = mid;
    else high = mid;
  }
  const a = samples[low];
  const b = samples[high];
  const span = b.t - a.t;
  if (span <= 0) return { x: b.x, y: b.y };
  // Resting, then a jump (e.g. a new page): hold still, then travel in the last moment.
  if (span > IDLE_GAP_MS) {
    const start = b.t - IDLE_GAP_MS / 2;
    if (t < start) return { x: a.x, y: a.y };
    const u = (t - start) / (b.t - start);
    const eased = u * u * (3 - 2 * u);
    return { x: a.x + (b.x - a.x) * eased, y: a.y + (b.y - a.y) * eased };
  }
  const before = samples[Math.max(0, low - 1)];
  const after = samples[Math.min(samples.length - 1, high + 1)];
  const u = (t - a.t) / span;
  return { x: catmullRom(before.x, a.x, b.x, after.x, u), y: catmullRom(before.y, a.y, b.y, after.y, u) };
}

/** The latest click at or before t, if it happened within windowMs. */
export function recentClick(clicks: CursorSample[], t: number, windowMs: number): CursorSample | null {
  for (let index = clicks.length - 1; index >= 0; index -= 1) {
    const click = clicks[index];
    if (click.t > t) continue;
    return t - click.t <= windowMs ? click : null;
  }
  return null;
}
