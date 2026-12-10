import { AccountRow } from "@/components/dashboard/account-row";
import { StatusDot } from "@/components/ui/status";
import { hostName, isFinished, runOutcome, type RunSummary } from "@/lib/run-model";
import type { RunSession } from "@/lib/use-run-session";

export function RunRail({ session, onNew, onDelete }: { session: RunSession; onNew: () => void; onDelete: (run: RunSummary) => void }) {
  const { runs, run: open, screen } = session;
  return (
    <nav className="dash-rail" aria-label="Runs">
      <button type="button" className="btn btn-light rail-new" onClick={onNew} aria-keyshortcuts="n">New run <kbd aria-hidden="true">N</kbd></button>
      <button type="button" className="rail-home" aria-current={screen === "home" ? "page" : undefined} onClick={() => session.setScreen("home")}>All runs <span>{runs.length}</span></button>
      <ul>
        {runs.map((run) => {
          const outcome = runOutcome(run.status);
          const current = run.run_id === open?.run_id && (screen === "live" || screen === "report");
          return (
            <li key={run.run_id}>
              <button type="button" className="rail-run" aria-current={current ? "page" : undefined} onClick={() => void session.open(run)}>
                <StatusDot tone={outcome.tone} live={!isFinished(run.status)} />
                <span><strong>{hostName(run.target_url)}</strong><small>{outcome.label} · {new Date(run.created_at).toLocaleString([], { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" })}</small></span>
              </button>
              <button type="button" className="rail-delete" aria-label={`Delete the run on ${hostName(run.target_url)}`} onClick={() => onDelete(run)}>×</button>
            </li>
          );
        })}
      </ul>
      <a className="rail-link" href="/replay">Sample replay</a>
      <AccountRow />
    </nav>
  );
}
