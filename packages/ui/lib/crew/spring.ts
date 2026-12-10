export interface SpringState {
  x: number;
  y: number;
  vx: number;
  vy: number;
}

const STEP = 1 / 240;
const FREQUENCY_HZ = 2.8;

/**
 * Move a critically damped spring towards a point. Stepping at 240 Hz keeps the motion the
 * same on any display; long gaps (a hidden tab) are capped so the cursor never overshoots.
 */
export function stepSpring(state: SpringState, target: { x: number; y: number }, seconds: number, frequency = FREQUENCY_HZ): void {
  const elapsed = Math.min(0.05, Math.max(0, seconds));
  const steps = Math.ceil(elapsed / STEP);
  if (!steps) return;
  const h = elapsed / steps;
  const omega = 2 * Math.PI * frequency;
  for (let index = 0; index < steps; index += 1) {
    state.vx += (omega * omega * (target.x - state.x) - 2 * omega * state.vx) * h;
    state.vy += (omega * omega * (target.y - state.y) - 2 * omega * state.vy) * h;
    state.x += state.vx * h;
    state.y += state.vy * h;
  }
}

export function isSettled(state: SpringState, target: { x: number; y: number }): boolean {
  return Math.hypot(target.x - state.x, target.y - state.y) < 0.1 && Math.hypot(state.vx, state.vy) < 1;
}
