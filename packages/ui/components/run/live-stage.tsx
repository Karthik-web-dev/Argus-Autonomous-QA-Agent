import { useEffect, useMemo, useRef, useState } from "react";
import { Replayer } from "@rrweb/replay";
import "@rrweb/replay/dist/style.css";
import { ActionCrew } from "@/components/crew/action-crew";
import { RecordedCrew, type CrewActor } from "@/components/crew/recorded-crew";
import { projectPage, type Size } from "@/lib/crew/geometry";
import { testerMember } from "@/lib/crew/identity";
import type { TargetStep } from "@/lib/crew/targets";
import { hasFullSnapshot, viewportOf } from "@/lib/replay";
import { liveCaseStatus, type LiveCase, type LiveStream } from "@/lib/use-live-stream";
import "./live-stage.css";

/** How far behind the browser the mirror plays, so batched events arrive in time. */
const LIVE_DELAY_MS = 1000;
const liveClock = () => Date.now() - LIVE_DELAY_MS;
const asActor = (item: LiveCase): CrewActor => ({ id: item.caseId, member: testerMember(item.workerId), track: item.track });

/** The page an agent is using, live, with the agents' cursors over it. */
export function LiveStage({ stream, targets }: { stream: LiveStream; targets: Map<string, TargetStep[]> }) {
  const stageRef = useRef<HTMLDivElement>(null);
  const [size, setSize] = useState<Size>({ width: 0, height: 0 });
  useEffect(() => {
    const stage = stageRef.current;
    if (!stage) return;
    const observer = new ResizeObserver(([entry]) => setSize({ width: entry.contentRect.width, height: entry.contentRect.height }));
    observer.observe(stage);
    return () => observer.disconnect();
  }, []);

  const { action, watched, frameSize } = stream;
  const mirrored = watched !== null && hasFullSnapshot(watched.events);
  // Action cues describe the paced worker; for any other, say which step it is on.
  const caption = mirrored && !watched.foreground ? `${testerMember(watched.workerId).short}, ${liveCaseStatus(watched).toLowerCase()}`
    : action?.rationale ?? "The agent explains each action here.";
  const projection = projectPage(size, frameSize, {
    width: action?.viewport_width ?? frameSize.width, height: action?.viewport_height ?? frameSize.height,
  });

  return (
    <div className="live-stage">
      <div ref={stageRef} className="live-screen" data-crew-skip role="img"
        aria-label={mirrored ? `Live page used by ${testerMember(watched.workerId).label}` : "Live page from the agent's browser"}>
        <canvas ref={stream.canvasRef} hidden={mirrored} />
        {mirrored && size.width > 0 && (
          <Mirror key={watched.caseId} item={watched} others={stream.cases.filter((item) => item !== watched && !item.done)}
            steps={targets.get(watched.caseId) ?? []} size={size} />
        )}
        {!mirrored && action && projection && <ActionCrew action={action} projection={projection} />}
      </div>
      <footer className="live-caption">
        <span className="live-state">{mirrored && !stream.gaveUp ? "Live, about 1 s behind" : stream.connection}</span>
        {stream.gaveUp && <button type="button" className="btn btn-ghost btn-sm" onClick={stream.retry}>Retry</button>}
        <p aria-live="polite">{caption}</p>
      </footer>
    </div>
  );
}

/** One case's page rebuilt from its recording (rrweb live mode, LIVE_DELAY_MS behind). */
function Mirror({ item, others, steps, size }: { item: LiveCase; others: LiveCase[]; steps: TargetStep[]; size: Size }) {
  const hostRef = useRef<HTMLDivElement>(null);
  const replayer = useRef<Replayer | null>(null);
  const added = useRef(0);
  const viewport = viewportOf(item.events);
  const scale = Math.min(size.width / viewport.width, size.height / viewport.height);
  const actor = useMemo(() => asActor(item), [item]);

  useEffect(() => {
    const host = hostRef.current;
    if (!host) return;
    host.innerHTML = "";
    const player = new Replayer([], { root: host, liveMode: true, mouseTail: false, showWarning: false, triggerFocus: false });
    player.startLive(liveClock());
    replayer.current = player;
    added.current = 0;
    return () => {
      player.destroy();
      replayer.current = null;
    };
  }, []);

  // After every render: the case's event list grows in place.
  useEffect(() => {
    if (!replayer.current) return;
    for (; added.current < item.events.length; added.current += 1) replayer.current.addEvent(item.events[added.current] as never);
  });

  return (
    <div className="recorded-page" style={{ width: viewport.width * scale, height: viewport.height * scale, ["--page-scale" as string]: scale }}>
      <div ref={hostRef} className="recorded-host" />
      <RecordedCrew watched={actor} others={others.map(asActor)} steps={steps} clock={liveClock} scale={scale} viewport={viewport} />
    </div>
  );
}
