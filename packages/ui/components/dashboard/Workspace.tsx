import { useEffect, useMemo, useState } from "react";
import { BuildCrew } from "@/components/crew/build-crew";
import { CrewDock } from "@/components/crew/crew-dock";
import { HomeScreen } from "@/components/dashboard/home-screen";
import { NewRunScreen, type RunDraft } from "@/components/dashboard/new-run-screen";
import { RunRail } from "@/components/dashboard/run-rail";
import { FocusModeToggle, isEditableTarget, useFocusMode } from "@/components/focus-mode";
import { ReportScreen } from "@/components/report/report-screen";
import { LiveRunScreen } from "@/components/run/live-run-screen";
import { Modal } from "@/components/ui/modal";
import { StatusPill } from "@/components/ui/status";
import { hostName, isFinished, runOutcome, runSeconds, specText, type RunSummary } from "@/lib/run-model";
import { formatDuration, runElapsedMs } from "@/lib/run-progress";
import { RunStreamContext } from "@/lib/use-run-events";
import { useRunSession } from "@/lib/use-run-session";

/** Ticks once a second while a run is going, so its clock moves between events. */
function useNow(active: boolean): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (!active) return;
    setNow(Date.now());
    const timer = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [active]);
  return now;
}

export function Workspace() {
  const session = useRunSession();
  const { screen, setScreen, run, status, stream, busy } = session;
  const [draft, setDraft] = useState<RunDraft>({ url: "", spec: "", mode: "real" });
  const [deleting, setDeleting] = useState<RunSummary | null>(null);
  const onRun = run !== null && (screen === "live" || screen === "report");
  const finished = isFinished(status);
  const now = useNow(onRun && !finished);
  const focus = useFocusMode({ events: stream.events, runStatus: status, shortcutDisabled: screen !== "live" });
  const focused = focus.enabled && screen === "live";

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.defaultPrevented || event.repeat || event.ctrlKey || event.metaKey || event.altKey) return;
      if (event.key.toLowerCase() !== "n" || isEditableTarget(event.target) || document.querySelector("dialog[open]")) return;
      event.preventDefault();
      setScreen("new");
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [setScreen]);

  /** Open the form filled in with the open run's target and requirements. */
  function rerun() {
    if (run) setDraft((current) => ({ ...current, url: run.target_url, spec: specText(run.spec) }));
    setScreen("new");
  }

  const recorded = runSeconds(session.detail);
  const elapsed = recorded !== null ? recorded * 1000 : runElapsedMs(stream.events, now);
  const outcome = runOutcome(status);
  const shared = useMemo(() => run && { runId: run.run_id, stream }, [run, stream]);
  const downloadHint = session.reportsReady ? undefined : finished ? "This run ended before its reports were filed" : "Available when the run finishes";

  return (
    <div className="dash" data-focus={focused || undefined}>
      <header className="dash-top">
        <a className="dash-brand" href="/" aria-label="Argus home"><img src="/logo/argus-wordmark.svg" alt="Argus" width={88} height={17} /></a>
        {onRun && (
          <div className="dash-context">
            <StatusPill tone={outcome.tone} label={outcome.label} live={!finished} />
            <strong title={run.target_url}>{hostName(run.target_url)}</strong>
            {elapsed !== null && <span className="dash-clock">{formatDuration(elapsed)}</span>}
          </div>
        )}
        <CrewDock />
        <div className="dash-actions">
          {screen === "live" && <FocusModeToggle enabled={focus.enabled} phase={focus.phase} onToggle={focus.toggle} />}
          {onRun && !finished && (
            <button type="button" className="btn btn-danger btn-sm" onClick={() => void session.stop()} disabled={busy.stopping} title="Stops within a few seconds">
              {busy.stopping ? "Stopping…" : "Stop run"}
            </button>
          )}
          {screen === "live" && <button type="button" className="btn btn-ghost btn-sm" onClick={() => setScreen("report")}>View report</button>}
          {screen === "report" && onRun && !finished && <button type="button" className="btn btn-ghost btn-sm" onClick={() => setScreen("live")}>Live view</button>}
          {screen === "report" && onRun && (
            <>
              <button type="button" className="btn btn-ghost btn-sm" onClick={rerun}>Run again</button>
              <button type="button" className="btn btn-ghost btn-sm" onClick={() => void session.download("zip")} disabled={busy.downloading !== null || !session.reportsReady}
                title={downloadHint ?? "Reports in every format plus runnable Playwright tests"}>{busy.downloading === "zip" ? "Preparing…" : "Download all"}</button>
              <button type="button" className="btn btn-primary btn-sm" onClick={() => void session.download("pdf")} disabled={busy.downloading !== null || !session.reportsReady}
                title={downloadHint}>{busy.downloading === "pdf" ? "Preparing…" : "PDF report"}</button>
            </>
          )}
        </div>
      </header>

      {!focused && <RunRail session={session} onNew={() => setScreen("new")} onDelete={setDeleting} />}

      <main className="dash-main">
        {session.error && screen !== "new" && (
          <div className="notice error" role="alert"><p>{session.error}</p><button type="button" className="btn btn-ghost btn-sm" onClick={session.clearError}>Dismiss</button></div>
        )}
        <RunStreamContext.Provider value={shared}>
          <BuildCrew key={`${screen}-${onRun ? run.run_id : ""}`}>
            {screen === "home" && <HomeScreen session={session} onNew={() => setScreen("new")} onDelete={setDeleting} />}
            {screen === "new" && <NewRunScreen draft={draft} onChange={setDraft} starting={busy.starting} error={session.error}
              onSubmit={() => void session.start(draft.url, draft.spec, draft.mode)} />}
            {screen === "live" && run && <LiveRunScreen key={run.run_id} session={session} run={run} now={now} focus={focus} />}
            {screen === "report" && run && <ReportScreen key={run.run_id} session={session} run={run} elapsed={elapsed} />}
          </BuildCrew>
        </RunStreamContext.Provider>
      </main>

      {deleting && (
        <Modal title="Delete this run?" onClose={() => setDeleting(null)}>
          <p>The run on <strong>{hostName(deleting.target_url)}</strong> from {new Date(deleting.created_at).toLocaleString()} and all its files will be deleted. This can't be undone.</p>
          <div className="modal-actions">
            <button type="button" className="btn btn-ghost" onClick={() => setDeleting(null)}>Keep it</button>
            <button type="button" className="btn btn-danger" disabled={busy.deleting} onClick={() => void session.remove(deleting).then(() => setDeleting(null))}>
              {busy.deleting ? "Deleting…" : "Delete run"}
            </button>
          </div>
        </Modal>
      )}
    </div>
  );
}
