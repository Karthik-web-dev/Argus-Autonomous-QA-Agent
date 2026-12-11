import type { ArtifactRef } from "./artifacts";
import type { BugReport, RunEvent, TestCase, TestResult } from "./generated/contracts";

export type RunTone = "lime" | "amber" | "coral" | "neutral";

export interface RunSummary {
  run_id: string;
  target_url: string;
  spec: string;
  status: string;
  error?: string | null;
  created_at: string;
  /** Set when the model answers came from a recording; `missing` lists those it lacked. */
  recorded?: { name: string; recorded_at: string; missing: string[] } | null;
}

export interface RunDetail extends RunSummary {
  artifacts?: ArtifactRef[];
  summary?: {
    metrics?: Record<string, unknown>;
    test_cases?: TestCase[];
    test_results?: TestResult[];
    bugs_found?: BugReport[];
    coverage?: Record<string, number>;
  } | null;
}

export type FindingStatus = "verified" | "pending" | "rejected";

/** A finding as listed: streamed during the run, or the bug report filed from it. */
export interface RunFinding {
  id: string;
  severity: "P0" | "P1" | "P2" | "P3";
  title: string;
  status: FindingStatus;
  expected: string;
  actual: string;
  steps: string[];
  /** True once the Reporter has filed it as a bug report. */
  filed: boolean;
}

/** How a run ended, or that it has not. */
export function runOutcome(status: string | undefined): { label: string; tone: RunTone } {
  if (status === "completed") return { label: "Complete", tone: "lime" };
  if (status === "failed") return { label: "Failed", tone: "coral" };
  if (status === "cancelled") return { label: "Stopped", tone: "neutral" };
  return { label: status === "queued" ? "Queued" : "Running", tone: "amber" };
}

export function isFinished(status: string | undefined): boolean {
  return status === "completed" || status === "failed" || status === "cancelled";
}

export function hostName(url: string): string {
  try { return new URL(url).host; } catch { return url || "Unknown target"; }
}

/** The text to put back in the form; runs started from the CLI store the parsed spec as JSON. */
export function specText(spec: string): string {
  try {
    const parsed: unknown = JSON.parse(spec);
    if (parsed && typeof parsed === "object" && "description" in parsed && typeof parsed.description === "string") return parsed.description;
  } catch { /* plain text, the usual case */ }
  return spec;
}

/** Average of the run's coverage ratios as a percentage, or null before it reports any. */
export function coveragePercent(detail: RunDetail | null): number | null {
  const values = Object.values(detail?.summary?.coverage ?? {});
  if (!values.length) return null;
  return Math.round(values.reduce((sum, value) => sum + (value <= 1 ? value * 100 : value), 0) / values.length);
}

export function runSeconds(detail: RunDetail | null): number | null {
  const seconds = detail?.summary?.metrics?.run_seconds;
  return typeof seconds === "number" ? seconds : null;
}

type StepLike = { action: string; locator?: string | null; value?: string | null };

function describeStep(step: StepLike): string {
  return `${step.action.replaceAll("_", " ")}${step.locator ? ` ${step.locator}` : ""}${step.value ? `: ${step.value}` : ""}`;
}

function fromReport(bug: BugReport): RunFinding {
  return {
    id: bug.id, severity: bug.severity, title: bug.title, status: "verified", filed: true,
    expected: bug.expected, actual: bug.actual, steps: (bug.steps ?? []).map(describeStep),
  };
}

/** Severity of a finding that has no report yet, judged by the check that raised it. */
function provisionalSeverity(oracle: string, actual: string): RunFinding["severity"] {
  if (oracle === "http-status") return /HTTP 5\d\d/.test(actual) ? "P1" : "P2";
  return oracle === "spec-assertion" ? "P2" : "P3";
}

/** Findings streamed so far, newest first, with the Evidence Gate's verdict once it has one. */
export function streamedFindings(events: RunEvent[]): RunFinding[] {
  const findings = new Map<string, RunFinding>();
  for (const event of events) {
    const payload = (event.payload ?? {}) as Record<string, unknown>;
    if (event.type === "finding_created" && typeof payload.id === "string") {
      const actual = typeof payload.actual === "string" && payload.actual ? payload.actual : "See the evidence";
      findings.set(payload.id, {
        id: payload.id, title: actual.length > 110 ? `${actual.slice(0, 109)}…` : actual, status: "pending", filed: false,
        severity: provisionalSeverity(String(payload.oracle_id ?? ""), actual),
        expected: typeof payload.expected === "string" ? payload.expected : "", actual,
        steps: Array.isArray(payload.steps) ? (payload.steps as StepLike[]).map(describeStep) : [],
      });
    } else if (event.type === "gate_result" && typeof payload.finding_id === "string") {
      const finding = findings.get(payload.finding_id);
      if (finding) finding.status = payload.verdict === "ACCEPTED" ? "verified" : "rejected";
    }
  }
  return [...findings.values()].reverse();
}

/** Filed reports win; until there are any, show what has streamed so a run is never blank. */
export function runFindings(detail: RunDetail | null, events: RunEvent[]): RunFinding[] {
  const bugs = detail?.summary?.bugs_found ?? [];
  if (!bugs.length) return streamedFindings(events);
  return bugs.map(fromReport).sort((a, b) => a.severity.localeCompare(b.severity));
}

export function findingLabel(status: FindingStatus, runEnded: boolean): string {
  if (status === "verified") return "Verified";
  if (status === "rejected") return "Not reproduced";
  return runEnded ? "Not verified" : "Verifying";
}

export type LogTone = "plain" | "pass" | "bug" | "agent";

export interface LogLine {
  id: string;
  time: string;
  tag: string;
  text: string;
  tone: LogTone;
}

const PHASE_TEXT: Record<string, string> = {
  parse_spec: "Reading the requirements", explore: "Exploring the app", generate_tests: "Planning tests",
  bind: "Matching steps to the page", test: "Running tests", oracles: "Checking results",
  gate: "Reproducing findings in fresh browsers", red_team: "Red Team review", report: "Writing bug reports", export: "Exporting Playwright tests",
};

/** The run told as one readable line per notable event; each test step stays out of it. */
export function logLine(event: RunEvent): LogLine | null {
  const payload = (event.payload ?? {}) as Record<string, unknown>;
  const text = (key: string) => typeof payload[key] === "string" ? payload[key] as string : "";
  const line = (tag: string, message: string, tone: LogTone = "plain"): LogLine => ({
    id: event.id, tag, text: message, tone, time: event.ts ? new Date(event.ts).toLocaleTimeString([], { hour12: false }) : "",
  });
  switch (event.type) {
    case "run_started": return line("START", `Run started on ${text("target_url") || "the app"}`);
    case "phase_changed":
      if (payload.status === "completed" || (typeof payload.worker === "number" && payload.worker > 0)) return null;
      return PHASE_TEXT[text("phase")] ? line("PHASE", PHASE_TEXT[text("phase")]) : null;
    case "action":
      if (event.agent === "explorer") return line("EXPLORE", text("rationale") || `${text("action")} ${text("locator")}`, "agent");
      return payload.kind === "journey_skipped" ? line("SKIP", `${text("journey")}: ${text("reason")}`) : null;
    case "page_discovered": return line("MAP", `Found ${text("url")}${typeof payload.element_count === "number" ? `, ${payload.element_count} controls` : ""}`, "agent");
    case "test_result": {
      const verdict = text("verdict");
      return line(verdict === "PASS" ? "PASS" : verdict === "FAIL" ? "FAIL" : "UNSURE", text("test_id").replace(/^playbook-/, "").replace(/-element-[0-9a-f]+$/, "").replaceAll(/[-_]/g, " "),
        verdict === "PASS" ? "pass" : verdict === "FAIL" ? "bug" : "plain");
    }
    case "finding_created": return line("FOUND", text("actual") || text("oracle_id") || "Possible bug", "bug");
    case "gate_result": {
      const ratio = typeof payload.attempts === "number" ? ` ${String(payload.successes)}/${payload.attempts}` : "";
      return payload.verdict === "ACCEPTED" ? line("GATE", `Reproduced${ratio} in fresh browsers`, "pass") : line("GATE", `Not reproduced${ratio}`);
    }
    case "verification_result":
      return payload.verdict === "SKIPPED" ? null : line("REVIEW", `Red Team: ${text("verdict").toLowerCase()}`, payload.verdict === "CONFIRMED" ? "pass" : "plain");
    case "bug_reported": return line("REPORT", `${text("severity")} ${text("title")}`.trim() || "Bug report filed", "bug");
    case "error": return line("ERROR", text("message") || "Something went wrong", "bug");
    case "run_completed": return line("DONE", "Run complete", "pass");
    default: return null;
  }
}
