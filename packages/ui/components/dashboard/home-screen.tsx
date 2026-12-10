import { StatusPill } from "@/components/ui/status";
import { hostName, isFinished, runOutcome, specText, type RunSummary } from "@/lib/run-model";
import type { RunSession } from "@/lib/use-run-session";

/** Every run, newest first, with the first thing to do when there are none. */
export function HomeScreen({ session, onNew, onDelete }: { session: RunSession; onNew: () => void; onDelete: (run: RunSummary) => void }) {
  const { runs, historyError, historyLoaded } = session;

  if (!runs.length) {
    return (
      <section key={String(historyLoaded)} className="home-empty" data-crew-unit>
        <h1>{historyError ? "Argus isn't running" : historyLoaded ? <>Find the bugs <span className="accent lime">before</span> your users do.</> : "Loading your runs…"}</h1>
        {historyError
          ? <p role="alert">{historyError} Start it and this page reconnects by itself.</p>
          : historyLoaded && <p>Give Argus a URL and say what the app should do. It explores the app, tests it in a real browser and reports only bugs it can reproduce.</p>}
        {historyLoaded && !historyError && <button type="button" className="btn btn-primary" onClick={onNew}>Start your first run</button>}
      </section>
    );
  }

  return (
    <section className="home">
      <header className="screen-head" data-crew-unit>
        <div><h1>Runs</h1><p>{runs.length === 1 ? "1 run" : `${runs.length} runs`}, newest first</p></div>
        <button type="button" className="btn btn-primary" onClick={onNew}>New run</button>
      </header>
      {historyError && <div className="notice error" role="alert"><p>{historyError} This page reconnects by itself.</p></div>}
      <div className="panel run-table-wrap" data-crew-unit>
        <table className="run-table">
          <thead><tr><th scope="col">Target</th><th scope="col">What was checked</th><th scope="col">Status</th><th scope="col">Started</th><th><span className="visually-hidden">Actions</span></th></tr></thead>
          <tbody>
            {runs.map((run) => {
              const outcome = runOutcome(run.status);
              return (
                <tr key={run.run_id}>
                  <th scope="row"><button type="button" onClick={() => void session.open(run)}>{hostName(run.target_url)}</button></th>
                  <td className="run-spec" title={specText(run.spec)}>{specText(run.spec)}</td>
                  <td><StatusPill tone={outcome.tone} label={outcome.label} live={!isFinished(run.status)} /></td>
                  <td className="run-when">{new Date(run.created_at).toLocaleString([], { dateStyle: "medium", timeStyle: "short" })}</td>
                  <td><button type="button" className="run-delete" aria-label={`Delete the run on ${hostName(run.target_url)}`} onClick={() => onDelete(run)}>Delete</button></td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
    </section>
  );
}
