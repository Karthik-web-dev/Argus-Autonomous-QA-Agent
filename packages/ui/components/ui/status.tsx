import type { RunTone } from "@/lib/run-model";

export function StatusDot({ tone, live = false }: { tone: RunTone; live?: boolean }) {
  return <i className={`status-dot ${tone} ${live ? "live" : ""}`} aria-hidden="true" />;
}

export function StatusPill({ tone, label, live = false }: { tone: RunTone; label: string; live?: boolean }) {
  return <span className={`status-pill ${tone}`} role="status"><StatusDot tone={tone} live={live} />{label}</span>;
}
