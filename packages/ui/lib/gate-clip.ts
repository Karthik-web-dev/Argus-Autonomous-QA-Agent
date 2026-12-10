import type { ReplayEvent } from "./replay";

/** A clip plays for about this long, however briefly the replay ran. */
const PLAY_MS = 5000;
/** Never slower than this, or a short replay looks stuck. */
const MIN_SPEED = 0.3;
/** Start just before the first step, after the page has loaded. */
const LEAD_IN_MS = 300;
const FULL_SNAPSHOT = 2;
const CUSTOM = 5;

/** Where to start a recorded replay, how fast to play it and how long that takes; null if it has no page. */
export function clipTiming(events: ReplayEvent[]): { from: number; speed: number; playMs: number } | null {
  const snapshot = events.find((event) => event.type === FULL_SNAPSHOT);
  if (!snapshot) return null;
  const start = events[0].timestamp;
  const firstStep = events.find((event) => event.type === CUSTOM)?.timestamp ?? snapshot.timestamp;
  const from = Math.max(snapshot.timestamp, firstStep - LEAD_IN_MS) - start;
  const length = Math.max(1, events[events.length - 1].timestamp - start - from);
  const speed = Math.min(1, Math.max(MIN_SPEED, length / PLAY_MS));
  return { from, speed, playMs: length / speed };
}
