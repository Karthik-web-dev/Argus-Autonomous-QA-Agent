import { useEffect, useMemo, useState } from "react";
import { AgentActivity } from "@/components/agent-activity";
import { FindingsFeed } from "@/components/findings-feed";
import { ReplayPlayer } from "@/components/replay-player";
import { Scoreboard } from "@/components/scoreboard";
import { StatusPill } from "@/components/ui/status";
import { targetsByCase } from "@/lib/crew/targets";
import type { RunEvent } from "@/lib/generated/contracts";
import "@/lib/panels";
import { getPanels } from "@/lib/panels/registry";
import type { ReplayDocument } from "@/lib/replay";
import { runStore, useRunStore } from "@/lib/run-store";
import fixtureText from "../../../fixtures/run_events.ndjson?raw";
import "./styles/dashboard.css";
import "./styles/replay.css";
import "./styles/d04.css";

interface RecordedCase {
  title: string;
  finding: string;
  document: ReplayDocument;
  actions: RunEvent[];
}

const fixtureEvents = fixtureText.split(/\r?\n/).filter(Boolean).map((line) => JSON.parse(line) as RunEvent);

/** A tour without an API: one real recorded test, and a sample run's events played back. */
export default function ReplayPage() {
  const { runId, events, status, speed, playing, currentIndex } = useRunStore();
  const panels = useMemo(() => getPanels(), []);

  useEffect(() => {
    runStore.setEvents(fixtureEvents);
    runStore.start();
  }, []);

  useEffect(() => {
    if (!playing) return;
    const timer = window.setTimeout(() => runStore.advance(), 650 / speed);
    return () => window.clearTimeout(timer);
  }, [playing, currentIndex, speed]);

  return (
    <div className="replay-shell">
      <header className="dash-top">
        <a className="dash-brand" href="/" aria-label="Argus home"><img src="/logo/argus-wordmark.svg" alt="Argus" width={88} height={17} /></a>
        <div className="dash-context"><strong>Sample replay</strong></div>
        <div className="dash-actions"><a className="btn btn-light btn-sm" href="/dashboard">Open dashboard</a></div>
      </header>
      <main className="replay-content">
        <header className="screen-head">
          <div><h1>Watch Argus <span className="accent lime">work</span></h1><p>Everything here is saved data. No browser or API is running.</p></div>
        </header>

        <RecordedTest />

        <section className="replay-events" aria-labelledby="replay-events-title">
          <header className="replay-events-head">
            <div><h2 id="replay-events-title">A sample run, event by event</h2><p>{currentIndex} of {events.length} events on {targetUrl(events[0])}</p></div>
            <div className="replay-transport" role="group" aria-label="Event playback">
              <StatusPill tone={status === "complete" ? "lime" : status === "running" ? "amber" : "neutral"} label={status === "complete" ? "Complete" : playing ? "Playing" : "Paused"} live={playing} />
              {playing
                ? <button type="button" className="btn btn-ghost btn-sm" onClick={() => runStore.pause()}>Pause</button>
                : <button type="button" className="btn btn-light btn-sm" onClick={() => status === "running" ? runStore.resume() : runStore.start()}>{status === "complete" ? "Play again" : "Play"}</button>}
              <label>Speed<select value={speed} onChange={(event) => runStore.setSpeed(Number(event.target.value))}><option value={0.5}>0.5×</option><option value={1}>1×</option><option value={2}>2×</option><option value={4}>4×</option></select></label>
            </div>
          </header>
          <Scoreboard />
          <div className="d04-panels"><FindingsFeed /><AgentActivity /></div>
          <div className="replay-panels">
            {panels.map((panel) => <div key={panel.id} id={panel.id}><panel.component runId={runId} /></div>)}
          </div>
        </section>
      </main>
    </div>
  );
}

/** A test recorded from a real run on the demo shop, with the tester's own cursor and targets. */
function RecordedTest() {
  const [recorded, setRecorded] = useState<RecordedCase | null>(null);
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    const controller = new AbortController();
    fetch("/fixtures/recorded-case.json", { signal: controller.signal })
      .then(async (response) => setRecorded((await response.json()) as RecordedCase))
      .catch(() => { if (!controller.signal.aborted) setFailed(true); });
    return () => controller.abort();
  }, []);
  const targets = useMemo(() => targetsByCase(recorded?.actions ?? []), [recorded]);

  return (
    <section className="panel replay-recorded" aria-labelledby="recorded-title">
      <header className="panel-head"><h2 id="recorded-title">{recorded ? `Recorded test: ${recorded.title}` : "Recorded test"}</h2>{recorded && <small>Found: {recorded.finding}</small>}</header>
      {recorded ? <ReplayPlayer runId={recorded.document.run_id} path="" document={recorded.document} targets={targets} />
        : <p className="panel-empty" role={failed ? "alert" : undefined}>{failed ? "The recording could not be loaded." : "Loading the recording…"}</p>}
    </section>
  );
}

function targetUrl(firstEvent: RunEvent | undefined): string {
  const url = firstEvent?.payload?.target_url;
  return typeof url === "string" ? url : "a sample app";
}
