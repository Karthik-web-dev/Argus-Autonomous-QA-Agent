import { CaseTrack } from "./crew/track.ts";
import type { ReplayEvent } from "./replay";

const FULL_SNAPSHOT = 2;
const hasPage = (item: LiveCase) => item.events.some((event) => event.type === FULL_SNAPSHOT);

/** A test case being mirrored: its rrweb recording so far. */
export interface LiveCase {
  caseId: string;
  workerId: number;
  events: ReplayEvent[];
  track: CaseTrack;
  done: boolean;
  /** Slowed down so people can follow it; the other workers run at full speed. */
  foreground: boolean;
}

export interface ReplayMessage {
  case_id: string;
  worker_id?: number | null;
  events: ReplayEvent[];
  end?: boolean;
  catch_up?: boolean;
  foreground?: boolean;
}

/**
 * Add a message to the cases on show. A worker's finished case stays until its next one has a
 * page to show, so its pane never goes blank between tests.
 */
export function receiveReplay(cases: Map<string, LiveCase>, message: ReplayMessage): void {
  let item = cases.get(message.case_id);
  if (!item || message.catch_up) {
    if (message.end) return;
    item = { caseId: message.case_id, workerId: message.worker_id ?? 0, events: [], track: new CaseTrack(), done: false, foreground: false };
  }
  item.foreground ||= Boolean(message.foreground);
  item.done ||= Boolean(message.end);
  for (const event of message.events) item.events.push(event);
  item.track.update(item.events);
  cases.set(message.case_id, item);
  if (!hasPage(item)) {
    if (item.done) cases.delete(item.caseId);
    return;
  }
  for (const [caseId, other] of cases) {
    if (other !== item && other.workerId === item.workerId && other.done) cases.delete(caseId);
  }
}

/** The newest case with a page to show, per worker, in worker order. */
export function caseByWorker(cases: Iterable<LiveCase>): LiveCase[] {
  const newest = new Map<number, LiveCase>();
  for (const item of cases) if (hasPage(item)) newest.set(item.workerId, item);
  return [...newest.values()].sort((a, b) => a.workerId - b.workerId);
}
