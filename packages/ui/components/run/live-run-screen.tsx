import { useEffect, useMemo, useRef, useState } from "react";
import { ModelUsageBar } from "@/components/model-usage-strip";
import { FindingList } from "@/components/report/finding-list";
import { AgentLog } from "@/components/run/agent-log";
import { LivePanes } from "@/components/run/live-panes";
import { LiveStatus } from "@/components/run/live-status";
import { targetsByCase } from "@/lib/crew/targets";
import { isShortcut } from "@/lib/keys";
import type { RunSummary } from "@/lib/run-model";
import { useLiveStream } from "@/lib/use-live-stream";
import type { RunSession } from "@/lib/use-run-session";

/** A run in progress: the browsers fill the first screen, with the log and findings below. */
export function LiveRunScreen({ session, run, now }: { session: RunSession; run: RunSummary; now: number }) {
  const { stream, findings } = session;
  const live = useLiveStream(run.run_id);
  const targets = useMemo(() => targetsByCase(stream.events), [stream.events]);
  const [expanded, setExpanded] = useState(false);
  const findingsRef = useRef<HTMLElement>(null);
  const liveRef = useRef(live);
  liveRef.current = live;

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (!isShortcut(event)) return;
      const { workers, follow } = liveRef.current;
      const picked = workers.find((item) => String(item.workerId + 1) === event.key);
      if (picked) follow(picked.workerId);
      else if (event.key === "Escape") setExpanded(false);
      else if (event.key.toLowerCase() === "f") setExpanded((value) => !value);
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, []);

  function showFindings() {
    setExpanded(false);
    // Once the full view has closed and the page has its height back.
    requestAnimationFrame(() => findingsRef.current?.scrollIntoView({ behavior: "smooth", block: "start" }));
  }

  const fullView = (
    <button type="button" className="btn btn-ghost btn-sm" aria-pressed={expanded} aria-keyshortcuts="f" onClick={() => setExpanded((value) => !value)}>
      {expanded ? "Exit full view" : "Full view"}
    </button>
  );

  return (
    <div className="live-run">
      <h1 className="visually-hidden">Live run</h1>
      <ModelUsageBar events={stream.events} now={now} recorded={Boolean(run.recorded)} />
      <div className="live-first" data-expanded={expanded || undefined}>
        <LivePanes stream={live} targets={targets} control={fullView} />
        <LiveStatus events={stream.events} doing={live.action?.rationale} onFindings={showFindings} />
      </div>
      <div className="live-bottom">
        <AgentLog events={stream.events} connectionError={stream.status === "connecting" ? stream.error : null} />
        <section ref={findingsRef} className="panel" data-crew-unit aria-label="Findings">
          <header className="panel-head"><h2>Findings</h2><small>{findings.length}</small></header>
          <FindingList findings={findings} runEnded={false} />
        </section>
      </div>
    </div>
  );
}
