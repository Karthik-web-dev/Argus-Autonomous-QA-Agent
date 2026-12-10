import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import type { RunEvent } from "@/lib/generated/contracts";
import { visibleRunEvents } from "@/lib/run-event-summary";
import "./focus-mode.css";

export type FocusPhase = "agent_running" | "findings_streaming" | "run_complete";

export interface FocusPhaseMeta {
  phase: FocusPhase;
  step: 1 | 2 | 3;
  label: string;
  layoutLabel: string;
  summary: string;
  sidebarCollapsed: boolean;
  renderPercent: number;
  dashboardPercent: number;
}

export const FOCUS_PHASES: Record<FocusPhase, FocusPhaseMeta> = {
  agent_running: {
    phase: "agent_running",
    step: 1,
    label: "Agent running",
    layoutLabel: "50% render · 50% chat",
    summary: "Sidebar collapsed — live render and agent stream split 50/50",
    sidebarCollapsed: true,
    renderPercent: 50,
    dashboardPercent: 50,
  },
  findings_streaming: {
    phase: "findings_streaming",
    step: 2,
    label: "Findings streaming",
    layoutLabel: "30% render · 70% dashboard",
    summary: "Render compacted to 30% — dashboard expands to 70% as findings stream",
    sidebarCollapsed: true,
    renderPercent: 30,
    dashboardPercent: 70,
  },
  run_complete: {
    phase: "run_complete",
    step: 3,
    label: "Run complete",
    layoutLabel: "Full dashboard",
    summary: "Run complete — full dashboard view active",
    sidebarCollapsed: false,
    renderPercent: 0,
    dashboardPercent: 100,
  },
};

const FOCUS_PHASE_ORDER: FocusPhase[] = ["agent_running", "findings_streaming", "run_complete"];

const FINDING_STREAM_EVENTS = new Set<RunEvent["type"]>([
  "finding_created",
  "gate_result",
  "verification_result",
  "bug_reported",
]);

const TERMINAL_RUN_STATUSES = new Set(["complete", "completed", "failed", "cancelled"]);

export interface DeriveFocusPhaseOptions {
  currentIndex?: number;
  runStatus?: string | null;
}

/**
 * Derive D-09 Focus Mode phase strictly from run events (and terminal run status).
 * Order of precedence:
 * 1) run_completed (or completed/failed/cancelled status) -> run_complete (full dashboard)
 * 2) finding_created / gate_result / verification_result / bug_reported -> findings_streaming (30/70)
 * 3) active run / replay events -> agent_running (sidebar collapsed, 50/50)
 */
export function deriveFocusPhase(
  events: RunEvent[] = [],
  options: DeriveFocusPhaseOptions = {},
): FocusPhase {
  const { currentIndex, runStatus } = options;
  const visible = typeof currentIndex === "number" ? visibleRunEvents(events, currentIndex) : events;
  const normalizedStatus = runStatus?.trim().toLowerCase() ?? "";

  if (visible.some((event) => event.type === "run_completed") || TERMINAL_RUN_STATUSES.has(normalizedStatus)) {
    return "run_complete";
  }

  if (visible.some((event) => FINDING_STREAM_EVENTS.has(event.type))) {
    return "findings_streaming";
  }

  return "agent_running";
}

export interface FocusChatEntry {
  id: string;
  role: string;
  text: string;
  time: string;
  tone: "default" | "finding" | "complete";
}

function payloadString(event: RunEvent, key: string): string | null {
  const value = event.payload?.[key];
  return typeof value === "string" && value.trim() ? value.trim() : null;
}

/** Summarize streamed RunEvents into compact agent narration items for Phase 1 chat+render 50/50 mode. */
export function summarizeFocusChatMessages(events: RunEvent[], limit = 14): FocusChatEntry[] {
  const items: FocusChatEntry[] = [];
  for (const event of events) {
    const time = event.ts ? new Date(event.ts).toLocaleTimeString() : "--:--";
    let text: string | null = null;
    let tone: FocusChatEntry["tone"] = "default";

    if (event.type === "run_started") {
      text = `Started run against ${payloadString(event, "target_url") ?? "target app"}`;
    } else if (event.type === "phase_changed") {
      const phase = payloadString(event, "phase") ?? "phase";
      const status = payloadString(event, "status");
      text = status ? `${phase.replaceAll("_", " ")} (${status})` : `Entered ${phase.replaceAll("_", " ")}`;
    } else if (event.type === "agent_active") {
      const agentName = payloadString(event, "agent") ?? event.agent;
      text = `${agentName.replaceAll("_", " ")} active`;
    } else if (event.type === "action") {
      const action = payloadString(event, "action") ?? "action";
      const target = payloadString(event, "rationale") ?? payloadString(event, "locator") ?? "";
      text = target ? `${action}: ${target}` : action;
    } else if (event.type === "page_discovered") {
      const url = payloadString(event, "url") ?? "/";
      text = `Discovered ${url}`;
    } else if (event.type === "test_result") {
      const testId = payloadString(event, "test_id") ?? "test";
      const verdict = payloadString(event, "verdict") ?? "RUN";
      text = `${testId} -> ${verdict}`;
    } else if (event.type === "finding_created") {
      tone = "finding";
      text = payloadString(event, "actual") ?? payloadString(event, "oracle_id") ?? "Potential bug detected";
    } else if (event.type === "gate_result") {
      tone = "finding";
      text = `Evidence Gate: ${payloadString(event, "verdict") ?? "evaluated"}`;
    } else if (event.type === "bug_reported") {
      tone = "finding";
      text = `Filed ${payloadString(event, "bug_id") ?? "bug report"}`;
    } else if (event.type === "run_completed") {
      tone = "complete";
      text = "Run finished — full dashboard ready";
    } else if (event.type === "error") {
      tone = "finding";
      text = payloadString(event, "message") ?? "Observed runtime error event";
    }

    if (text) {
      items.push({ id: event.id, role: event.agent, text, time, tone });
    }
  }
  return items.slice(-limit).reverse();
}

export function isEditableTarget(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false;
  if (target.isContentEditable) return true;
  const tag = target.tagName;
  return tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT";
}

export interface UseFocusModeOptions {
  events?: RunEvent[];
  currentIndex?: number;
  runStatus?: string | null;
  defaultEnabled?: boolean;
  enabled?: boolean;
  onToggle?: (next: boolean) => void;
  onPhaseChange?: (next: FocusPhase, previous: FocusPhase) => void;
  shortcutDisabled?: boolean;
}

export interface UseFocusModeResult {
  enabled: boolean;
  setEnabled: (next: boolean) => void;
  toggle: () => void;
  phase: FocusPhase;
  meta: FocusPhaseMeta;
  visibleEvents: RunEvent[];
  sidebarCollapsed: boolean;
}

export function useFocusMode({
  events = [],
  currentIndex,
  runStatus = null,
  defaultEnabled = false,
  enabled: controlledEnabled,
  onToggle,
  onPhaseChange,
  shortcutDisabled = false,
}: UseFocusModeOptions = {}): UseFocusModeResult {
  const [uncontrolledEnabled, setUncontrolledEnabled] = useState(defaultEnabled);
  const enabled = controlledEnabled ?? uncontrolledEnabled;

  const setEnabled = useCallback(
    (next: boolean) => {
      if (controlledEnabled === undefined) {
        setUncontrolledEnabled(next);
      }
      onToggle?.(next);
    },
    [controlledEnabled, onToggle],
  );

  const toggle = useCallback(() => {
    setEnabled(!enabled);
  }, [enabled, setEnabled]);

  const visibleEvents = useMemo(
    () => (typeof currentIndex === "number" ? visibleRunEvents(events, currentIndex) : events),
    [events, currentIndex],
  );

  const phase = useMemo(
    () => deriveFocusPhase(visibleEvents, { runStatus }),
    [visibleEvents, runStatus],
  );
  const meta = FOCUS_PHASES[phase];

  const prevPhaseRef = useRef<FocusPhase>(phase);
  useEffect(() => {
    if (prevPhaseRef.current !== phase) {
      onPhaseChange?.(phase, prevPhaseRef.current);
      prevPhaseRef.current = phase;
    }
  }, [phase, onPhaseChange]);

  useEffect(() => {
    if (shortcutDisabled) return;
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.defaultPrevented || event.repeat) return;
      if (event.ctrlKey || event.metaKey || event.altKey) return;
      if (event.key.toLowerCase() !== "f") return;
      if (isEditableTarget(event.target)) return;
      event.preventDefault();
      toggle();
    };
    window.addEventListener("keydown", handleKeyDown);
    return () => window.removeEventListener("keydown", handleKeyDown);
  }, [shortcutDisabled, toggle]);

  return {
    enabled,
    setEnabled,
    toggle,
    phase,
    meta,
    visibleEvents,
    sidebarCollapsed: enabled && meta.sidebarCollapsed,
  };
}

export interface FocusModeToggleProps {
  enabled: boolean;
  phase: FocusPhase;
  onToggle: () => void;
  className?: string;
}

export function FocusModeToggle({
  enabled,
  phase,
  onToggle,
  className = "",
}: FocusModeToggleProps) {
  const meta = FOCUS_PHASES[phase];
  return (
    <button
      type="button"
      className={`focus-toggle-btn ${className}`.trim()}
      aria-pressed={enabled}
      aria-keyshortcuts="f"
      data-focus-phase={phase}
      onClick={onToggle}
    >
      <span className="focus-toggle-dot" aria-hidden="true" />
      <span>Focus mode</span>
      {enabled && <span className="focus-toggle-meta">{meta.layoutLabel}</span>}
      <kbd className="focus-toggle-kbd" aria-hidden="true">F</kbd>
    </button>
  );
}

export interface FocusPhaseHudProps {
  enabled: boolean;
  phase: FocusPhase;
}

export function FocusPhaseHud({ enabled, phase }: FocusPhaseHudProps) {
  const meta = FOCUS_PHASES[phase];
  const activeStep = meta.step;

  return (
    <>
      <p className="focus-visually-hidden" aria-live="polite">
        {enabled
          ? `Focus mode active: Phase ${meta.step} of 3, ${meta.label}. ${meta.summary}.`
          : "Focus mode inactive."}
      </p>
      {enabled && (
        <div className="focus-hud" data-focus-phase={phase}>
          <div className="focus-hud-label">
            <span className="focus-hud-pill">Focus · Phase {meta.step}/3</span>
            <span>{meta.summary}</span>
          </div>
          <ol className="focus-phase-steps" aria-label="Focus mode phases">
            {FOCUS_PHASE_ORDER.map((itemPhase) => {
              const item = FOCUS_PHASES[itemPhase];
              const state =
                item.step === activeStep ? "active" : item.step < activeStep ? "done" : "upcoming";
              return (
                <li key={item.phase} className="focus-phase-step" data-state={state} data-phase={item.phase}>
                  <span>0{item.step}</span>
                  <span>{item.label}</span>
                  <span>({item.layoutLabel})</span>
                </li>
              );
            })}
          </ol>
        </div>
      )}
    </>
  );
}

export function FocusChatFeed({
  events,
  phase,
}: {
  events: RunEvent[];
  phase: FocusPhase;
}) {
  const messages = useMemo(() => summarizeFocusChatMessages(events), [events]);

  return (
    <section className="focus-chat-panel" aria-label="Agent stream">
      <header className="focus-chat-header">
        <div>
          <p className="eyebrow">AGENT STREAM</p>
          <h2>Live narration</h2>
        </div>
        <span>{FOCUS_PHASES[phase].layoutLabel}</span>
      </header>
      {messages.length ? (
        <ol className="focus-chat-list" aria-live="polite">
          {messages.map((item) => (
            <li key={item.id} className={`focus-chat-item is-${item.tone}`}>
              <div className="focus-chat-item-meta">
                <span className="focus-chat-item-role">{item.role}</span>
                <time>{item.time}</time>
              </div>
              <p>{item.text}</p>
            </li>
          ))}
        </ol>
      ) : (
        <p className="d04-empty">Waiting for agent events to stream…</p>
      )}
    </section>
  );
}

export interface FocusModeProps {
  enabled?: boolean;
  phase?: FocusPhase;
  renderSlot?: ReactNode;
  dashboardSlot?: ReactNode;
  children?: ReactNode;
  className?: string;
}

/**
 * D-09 Focus Mode container.
 * - Supports explicit orchestrated `renderSlot` + `dashboardSlot` (50/50 -> 30/70 -> full dashboard)
 *   when `enabled` is true, OR acts cleanly as a pass-through container when Focus Mode is off
 *   or called in standalone `{ children }` wrapper form.
 */
export function FocusMode({
  enabled = false,
  phase = "agent_running",
  renderSlot,
  dashboardSlot,
  children,
  className = "",
}: FocusModeProps) {
  if (renderSlot !== undefined || dashboardSlot !== undefined) {
    return (
      <div
        className={`focus-stage ${className}`.trim()}
        data-focus-mode={enabled ? "on" : "off"}
        data-focus-phase={phase}
      >
        {renderSlot !== undefined && <div className="focus-stage-render">{renderSlot}</div>}
        {dashboardSlot !== undefined && <div className="focus-stage-dashboard">{dashboardSlot}</div>}
        {children}
      </div>
    );
  }

  return (
    <section
      aria-label="Browser focus mode"
      data-focus-mode={enabled ? "on" : "off"}
      data-focus-phase={phase}
      className={className}
      style={{ position: "relative", overflow: "hidden", borderRadius: 12 }}
    >
      {children}
    </section>
  );
}
