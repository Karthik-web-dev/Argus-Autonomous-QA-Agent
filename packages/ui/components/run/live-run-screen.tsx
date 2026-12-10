import { useEffect, useMemo, useState } from "react";
import { CrewTray } from "@/components/crew/crew-tray";
import { FocusPhaseHud, type UseFocusModeResult } from "@/components/focus-mode";
import { deriveLiveModelUsage, LiveModelTelemetry, modelsFromApi, type LiveModelUsage } from "@/components/model-usage-strip";
import { FindingList } from "@/components/report/finding-list";
import { AgentLog } from "@/components/run/agent-log";
import { LiveStage } from "@/components/run/live-stage";
import { apiFetch } from "@/lib/api";
import { crewRoster } from "@/lib/crew/roster";
import { targetsByCase } from "@/lib/crew/targets";
import { CoveragePanel } from "@/lib/panels/coverage-panel";
import type { RunSummary } from "@/lib/run-model";
import { liveCaseStatus, useLiveStream } from "@/lib/use-live-stream";
import type { RunSession } from "@/lib/use-run-session";

/** A run in progress: the page being tested, what the agents are doing, and what they found. */
export function LiveRunScreen({ session, run, now, focus }: { session: RunSession; run: RunSummary; now: number; focus: UseFocusModeResult }) {
  const { stream, findings } = session;
  const live = useLiveStream(run.run_id);
  const targets = useMemo(() => targetsByCase(stream.events), [stream.events]);
  const [expanded, setExpanded] = useState(false);

  const workers = new Map(live.cases.filter((item) => !item.done && item.workerId !== null).map((item) => [item.workerId!, liveCaseStatus(item).split(":")[0]]));
  const slots = crewRoster(stream.events, workers);

  useEffect(() => {
    if (!expanded) return;
    const onKeyDown = (event: KeyboardEvent) => { if (event.key === "Escape") setExpanded(false); };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [expanded]);

  function follow(workerId: number) {
    const item = live.cases.find((candidate) => candidate.workerId === workerId && !candidate.done);
    if (item) live.follow(item.caseId);
  }

  return (
    <div className="live-run" data-phase={focus.enabled ? focus.phase : undefined} data-expanded={expanded || undefined}>
      <h1 className="visually-hidden">Live run</h1>
      <FocusPhaseHud enabled={focus.enabled} phase={focus.phase} />
      <div className="live-top">
        <section className="panel live-browser" data-crew-unit aria-label="Live browser">
          <header className="panel-head">
            <h2>Live browser</h2>
            <button type="button" className="btn btn-ghost btn-sm" aria-pressed={expanded} onClick={() => setExpanded((value) => !value)}>{expanded ? "Exit full view" : "Full view"}</button>
          </header>
          <LiveStage stream={live} targets={targets} />
        </section>
        <AgentLog events={stream.events} connectionError={stream.status === "connecting" ? stream.error : null} />
      </div>
      <CrewTray slots={slots} watchedWorker={live.watched?.workerId ?? null} canFollow={(workerId) => workers.has(workerId)} onFollow={follow} />
      <div className="live-bottom">
        <section className="panel" data-crew-unit aria-label="Findings">
          <header className="panel-head"><h2>Findings</h2><small>{findings.length}</small></header>
          <FindingList findings={findings} runEnded={false} />
        </section>
        <div data-crew-unit><CoveragePanel runId={run.run_id} live /></div>
      </div>
      <ModelUsage session={session} now={now} />
    </div>
  );
}

function ModelUsage({ session, now }: { session: RunSession; now: number }) {
  const [configured, setConfigured] = useState<LiveModelUsage[]>([]);
  useEffect(() => {
    const controller = new AbortController();
    apiFetch("/v1/models", { signal: controller.signal })
      .then(async (response) => { if (response.ok) setConfigured(modelsFromApi(await response.json())); })
      .catch(() => { /* usage events name the models too */ });
    return () => controller.abort();
  }, []);
  const models = useMemo(() => deriveLiveModelUsage(configured, session.stream.events, now), [configured, session.stream.events, now]);
  return models.length ? <div data-crew-unit><LiveModelTelemetry models={models} /></div> : null;
}
