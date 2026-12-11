import { AccountRow } from "@/components/dashboard/account-row";
import { StatusDot } from "@/components/ui/status";
import { hostName, isFinished, runOutcome, type RunSummary } from "@/lib/run-model";
import type { RunSession } from "@/lib/use-run-session";

/** The runs list. Collapsed, it is a narrow strip that still shows and opens every run. */
export function RunRail({ session, onNew, onReplay, onDelete, collapsed, onToggle }: {
  session: RunSession;
  onNew: () => void;
  onReplay: () => void;
  onDelete: (run: RunSummary) => void;
  collapsed: boolean;
  onToggle: () => void;
}) {
  const { runs, run: open, screen } = session;
  return (
    <nav className="dash-rail" aria-label="Runs">
      <button type="button" className="rail-toggle" aria-expanded={!collapsed} aria-label="Runs list" title={collapsed ? "Expand the runs list" : "Collapse the runs list"} onClick={onToggle}>
        <span>Collapse</span>
        <svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true"><path d="M8 4 4 8l4 4M12 4 8 8l4 4" /></svg>
      </button>
      <button type="button" className="btn btn-light rail-new" onClick={onNew} aria-label="New run" title={collapsed ? "New run (N)" : undefined} aria-keyshortcuts="n"><span>New run</span> <kbd aria-hidden="true">{collapsed ? "+" : "N"}</kbd></button>
      <button type="button" className="rail-home" aria-current={screen === "home" ? "page" : undefined} title={collapsed ? "All runs" : undefined} onClick={() => session.setScreen("home")}><b>All runs</b> <span>{runs.length}</span></button>
      <ul>
        {runs.map((run) => {
          const outcome = runOutcome(run.status);
          const when = new Date(run.created_at).toLocaleString([], { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
          const current = run.run_id === open?.run_id && (screen === "live" || screen === "report");
          return (
            <li key={run.run_id}>
              <button type="button" className="rail-run" title={collapsed ? `${hostName(run.target_url)} · ${outcome.label} · ${when}` : undefined} aria-current={current ? "page" : undefined} onClick={() => void session.open(run)}>
                <StatusDot tone={outcome.tone} live={!isFinished(run.status)} />
                <span><strong>{hostName(run.target_url)}</strong><small>{outcome.label}{run.recorded ? " · recorded" : ""} · {when}</small></span>
              </button>
              <button type="button" className="rail-delete" aria-label={`Delete the run on ${hostName(run.target_url)}`} onClick={() => onDelete(run)}>×</button>
            </li>
          );
        })}
      </ul>
      <button type="button" className="rail-link" aria-haspopup="dialog" onClick={onReplay}>Recorded runs</button>
      <AccountRow />
    </nav>
  );
}
