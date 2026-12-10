import type { RunEvent } from "@/lib/generated/contracts";

export type StageState = "queued" | "active" | "done";

export interface StageProgress {
  id: string;
  label: string;
  state: StageState;
  detail: string;
  /** 0..1 when progress can be measured, else null. */
  fraction: number | null;
}

/** Dashboard stages, each one or more supervisor phases (graph/build.py PHASES). */
const STAGES: { id: string; label: string; phases: string[] }[] = [
  { id: "plan", label: "Planner", phases: ["parse_spec", "generate_tests", "bind"] },
  { id: "explorer", label: "Explorer", phases: ["explore"] },
  { id: "tester", label: "Tester", phases: ["test"] },
  { id: "oracle", label: "Oracles", phases: ["oracles"] },
  { id: "gate", label: "Evidence gate", phases: ["gate"] },
  { id: "red_team", label: "Red Team", phases: ["red_team"] },
  { id: "reporter", label: "Reporter", phases: ["dedupe", "report", "export"] },
];

function payload(event: RunEvent): Record<string, unknown> {
  return (event.payload ?? {}) as Record<string, unknown>;
}

/**
 * Each stage's state from the run's own phase events: a phase is active between its
 * phase_changed start and its "completed" event (the test phase once per worker).
 */
export function stageProgress(events: RunEvent[]): StageProgress[] {
  const started = new Map<string, number>();
  const completed = new Map<string, number>();
  let tests = 0;
  let gates = 0;
  let verifications = 0;
  const reviewed = new Set<string>();
  let findings = 0;
  let accepted = 0;
  let runDone = false;
  for (const event of events) {
    const data = payload(event);
    if (event.type === "phase_changed" && typeof data.phase === "string") {
      const target = data.status === "completed" ? completed : started;
      target.set(data.phase, (target.get(data.phase) ?? 0) + 1);
    } else if (event.type === "test_result") tests += 1;
    else if (event.type === "finding_created") findings += 1;
    else if (event.type === "gate_result") {
      gates += 1;
      if (data.verdict === "ACCEPTED") accepted += 1;
    } else if (event.type === "verification_result") {
      // One verdict is emitted per raw finding; count each finding once.
      if (typeof data.finding_id === "string") reviewed.add(data.finding_id);
      verifications = reviewed.size;
    }
    else if (event.type === "run_completed") runDone = true;
  }
  return STAGES.map((stage) => {
    const starts = stage.phases.reduce((sum, phase) => sum + (started.get(phase) ?? 0), 0);
    const ends = stage.phases.reduce((sum, phase) => sum + (completed.get(phase) ?? 0), 0);
    const state: StageState = starts === 0 ? (runDone ? "done" : "queued")
      : ends >= starts || runDone ? "done" : "active";
    let detail = state === "active" ? "Working" : state === "done" ? "Complete" : "Queued";
    let fraction: number | null = null;
    if (stage.id === "tester" && starts > 0) {
      detail = `${tests} case${tests === 1 ? "" : "s"} run${state === "active" ? ` · ${starts - ends} of ${starts} workers busy` : ""}`;
    } else if (stage.id === "gate" && starts > 0 && findings > 0) {
      detail = `${gates}/${findings} findings replayed`;
      fraction = Math.min(1, gates / findings);
    } else if (stage.id === "red_team" && starts > 0 && findings > 0) {
      detail = `${verifications}/${findings} reviewed${accepted ? ` · ${accepted} passed the gate` : ""}`;
      fraction = Math.min(1, verifications / findings);
    }
    if (state === "done") fraction = 1;
    return { id: stage.id, label: stage.label, state, detail, fraction };
  });
}

/** Wall-clock run time: run_started to run_completed (or now while running). */
export function runElapsedMs(events: RunEvent[], now: number): number | null {
  const start = events.find((event) => event.type === "run_started");
  if (!start) return null;
  const end = [...events].reverse().find((event) => event.type === "run_completed");
  const startMs = Date.parse(start.ts ?? "");
  const endMs = end?.ts ? Date.parse(end.ts) : now;
  return Number.isFinite(startMs) ? Math.max(0, endMs - startMs) : null;
}

export function formatDuration(ms: number): string {
  const seconds = Math.floor(ms / 1000);
  const minutes = Math.floor(seconds / 60);
  return minutes ? `${minutes}m ${String(seconds % 60).padStart(2, "0")}s` : `${seconds}s`;
}

export interface RunStatus {
  phase: string;
  counts: { label: string; value: string }[];
}

const DOING: Record<string, string> = {
  plan: "Planning", explorer: "Exploring", tester: "Testing", oracle: "Checking results",
  gate: "Reproducing findings", red_team: "Red Team review", reporter: "Writing reports",
};

/** The phase a run is in and the counts that show it moving. */
export function runStatus(events: RunEvent[]): RunStatus {
  const controls = new Map<string, number>();
  const gated = new Map<string, boolean>();
  const findings = new Set<string>();
  let tests = 0;
  for (const event of events) {
    const data = payload(event);
    if (event.type === "page_discovered" && typeof data.url === "string") controls.set(data.url, Number(data.element_count) || 0);
    else if (event.type === "test_result") tests += 1;
    else if (event.type === "finding_created") findings.add(String(data.id));
    else if (event.type === "gate_result") gated.set(String(data.finding_id), data.verdict === "ACCEPTED");
  }
  const active = stageProgress(events).filter((stage) => stage.state === "active").at(-1);
  const ended = events.some((event) => event.type === "run_completed");
  const phase = active ? DOING[active.id] ?? "Working" : ended ? "Finished" : "Starting";
  const found = { label: "findings", value: String(findings.size) };
  if (gated.size || active?.id === "gate") {
    const confirmed = [...gated.values()].filter(Boolean).length;
    return { phase, counts: [{ label: "checked", value: `${gated.size}/${findings.size}` }, { label: "confirmed", value: String(confirmed) }, found] };
  }
  if (tests || active?.id === "tester") return { phase, counts: [{ label: "tests", value: String(tests) }, found] };
  const controlCount = [...controls.values()].reduce((sum, count) => sum + count, 0);
  return { phase, counts: [{ label: controls.size === 1 ? "page" : "pages", value: String(controls.size) }, { label: "controls", value: String(controlCount) }] };
}
