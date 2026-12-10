import type { RunEvent } from "../generated/contracts";
import { stageProgress, type StageState } from "../run-progress.ts";
import { EXPLORER, GATE, testerMember, type CrewMember } from "./identity.ts";

/** One place in the crew tray. Only agents that use a browser have a cursor to show. */
export interface CrewSlot {
  id: string;
  label: string;
  member: CrewMember | null;
  state: StageState;
  detail: string;
  workerId: number | null;
}

/** The run's agents in pipeline order, with one slot per test worker. */
export function crewRoster(events: RunEvent[], liveWorkers: ReadonlyMap<number, string>): CrewSlot[] {
  const started = new Set<number>(liveWorkers.keys());
  const finished = new Set<number>();
  let ended = false;
  for (const event of events) {
    const payload = (event.payload ?? {}) as Record<string, unknown>;
    if (event.type === "run_completed") ended = true;
    if (event.type !== "phase_changed" || payload.phase !== "test" || typeof payload.worker !== "number") continue;
    started.add(payload.worker);
    if (payload.status === "completed") finished.add(payload.worker);
  }
  return stageProgress(events).flatMap((stage): CrewSlot[] => {
    const slot = { id: stage.id, label: stage.label, member: null, state: stage.state, detail: stage.detail, workerId: null };
    if (stage.id === "explorer") return [{ ...slot, member: EXPLORER, label: EXPLORER.short }];
    if (stage.id === "gate") return [{ ...slot, member: GATE, label: GATE.label }];
    if (stage.id !== "tester" || !started.size) return [slot];
    return [...started].sort((a, b) => a - b).map((workerId) => {
      const member = testerMember(workerId);
      const done = ended || finished.has(workerId);
      return {
        id: member.id, label: member.short, member, workerId,
        state: done ? "done" as const : "active" as const,
        detail: done ? "Complete" : liveWorkers.get(workerId) ?? "Starting",
      };
    });
  });
}
