import type { RunEvent } from "../generated/contracts";

export interface Box {
  x: number;
  y: number;
  width: number;
  height: number;
}

/** One step of a test case: the element it acts on and when, in epoch milliseconds. */
export interface TargetStep {
  key: string;
  action: string;
  box: Box;
  start: number;
  end: number | null;
  failed: boolean;
}

/** How long a frame stays after its step ends, so quick steps can still be seen. */
const LINGER_MS = 650;

export const TYPING_ACTIONS: ReadonlySet<string> = new Set(["fill", "type_text"]);

const number = (value: unknown): number | null => typeof value === "number" && Number.isFinite(value) ? value : null;

/** The target's box from an action payload, whose x and y are the element's centre. */
export function actionBox(payload: Record<string, unknown>): Box | null {
  const [x, y, width, height] = [payload.x, payload.y, payload.width, payload.height].map(number);
  if (x === null || y === null || !width || !height) return null;
  return { x: x - width / 2, y: y - height / 2, width, height };
}

/** Every case's steps with a visible target, by case id, from the run's action events. */
export function targetsByCase(events: RunEvent[]): Map<string, TargetStep[]> {
  const cases = new Map<string, TargetStep[]>();
  const open = new Map<string, TargetStep>();
  for (const event of events) {
    if (event.type !== "action" || event.agent !== "tester") continue;
    const payload = (event.payload ?? {}) as Record<string, unknown>;
    const time = Date.parse(event.ts ?? "");
    const step = `${event.correlation_id}:${String(payload.step_index)}`;
    if (!Number.isFinite(time)) continue;
    if (payload.phase === "started") {
      const box = actionBox(payload);
      if (!box) continue;
      const target: TargetStep = { key: event.id, action: String(payload.action ?? ""), box, start: time, end: null, failed: false };
      open.set(step, target);
      cases.set(event.correlation_id, [...(cases.get(event.correlation_id) ?? []), target]);
    } else {
      const target = open.get(step);
      if (!target) continue;
      target.end = time;
      target.failed = payload.phase === "failed";
      open.delete(step);
    }
  }
  return cases;
}

/** The step to frame at a moment: the latest started, unless it ended a while ago. */
export function targetAt(steps: TargetStep[], time: number): TargetStep | null {
  for (let index = steps.length - 1; index >= 0; index -= 1) {
    const step = steps[index];
    if (step.start > time) continue;
    return step.end === null || time <= step.end + LINGER_MS ? step : null;
  }
  return null;
}
