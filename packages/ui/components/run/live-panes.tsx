import { memo, useEffect, useMemo, useRef, useState, type ReactNode, type RefObject } from "react";
import { Replayer } from "@rrweb/replay";
import "@rrweb/replay/dist/style.css";
import { ActionCrew } from "@/components/crew/action-crew";
import { CrewArrow, crewStyle } from "@/components/crew/marks";
import { RecordedCrew, type CrewActor } from "@/components/crew/recorded-crew";
import { projectPage, type Size } from "@/lib/crew/geometry";
import { actionMember, GATE, testerMember, type CrewMember } from "@/lib/crew/identity";
import type { TargetStep } from "@/lib/crew/targets";
import type { LiveCase } from "@/lib/live-cases";
import { viewportOf } from "@/lib/replay";
import { GateClips } from "@/components/run/gate-clips";
import { liveCaseStatus, type GateClip, type LiveStream } from "@/lib/use-live-stream";
import "./live-panes.css";

/** How far behind the browser the mirror plays, so batched events arrive in time. */
const LIVE_DELAY_MS = 1000;
/** Small panes redraw this often: this computer is running the tests too. */
const SMALL_REFRESH_MS = 1000;
const NO_STEPS: TargetStep[] = [];
const liveClock = () => Date.now() - LIVE_DELAY_MS;
const asActor = (item: LiveCase): CrewActor => ({ id: item.caseId, member: testerMember(item.workerId), track: item.track });

function useSize(ref: RefObject<HTMLElement>): Size {
  const [size, setSize] = useState<Size>({ width: 0, height: 0 });
  useEffect(() => {
    const node = ref.current;
    if (!node) return;
    const observer = new ResizeObserver(([entry]) => setSize({ width: entry.contentRect.width, height: entry.contentRect.height }));
    observer.observe(node);
    return () => observer.disconnect();
  }, [ref]);
  return size;
}

/**
 * The browsers in use. The Explorer and the Evidence Gate have one, across the full width. While
 * tests run there is one per tester: one large, and the rest small beside it until picked.
 */
export function LivePanes({ stream, targets, control }: {
  stream: LiveStream;
  targets: Map<string, TargetStep[]>;
  /** A button for the large pane's header. */
  control: ReactNode;
}) {
  const { workers, mainWorker } = stream;
  if (!workers.length && stream.clip) return <div className="live-panes" data-count={1}><GatePane clip={stream.clip} targets={targets} control={control} /></div>;
  if (!workers.length) return <div className="live-panes" data-count={1}><BrowserPane stream={stream} control={control} /></div>;
  return (
    <div className="live-panes" data-count={workers.length} style={{ ["--small-panes" as string]: Math.max(1, workers.length - 1) }}>
      {workers.map((item) => (
        <TesterPane key={item.workerId} item={item} main={item.workerId === mainWorker} others={workers}
          steps={targets.get(item.caseId) ?? NO_STEPS} onPick={stream.follow} control={control} />
      ))}
    </div>
  );
}

function PaneHead({ member, title, status, children }: { member: CrewMember | null; title: string; status: string; children?: ReactNode }) {
  return (
    <header className="pane-head">
      {member && <CrewArrow member={member} />}
      <h2>{title}</h2>
      <small data-crew-skip>{status}</small>
      {children}
    </header>
  );
}

/** The Evidence Gate's replays, one at a time. The checks themselves run at full speed. */
function GatePane({ clip, targets, control }: { clip: GateClip; targets: Map<string, TargetStep[]>; control: ReactNode }) {
  const stageRef = useRef<HTMLDivElement>(null);
  const size = useSize(stageRef);
  return (
    <section className="panel live-pane" data-main data-crew-unit aria-label={GATE.label}>
      <PaneHead member={GATE} title={GATE.label} status="A sample of its replays, slowed down">{control}</PaneHead>
      <div ref={stageRef} className="live-screen" data-crew-skip role="img" aria-label="Recorded replay of a finding">
        {size.width > 0 && <GateClips newest={clip} targets={targets} size={size} />}
      </div>
    </section>
  );
}

/** The screencast, with the acting agent's cursor over it. */
function BrowserPane({ stream, control }: { stream: LiveStream; control: ReactNode }) {
  const stageRef = useRef<HTMLDivElement>(null);
  const size = useSize(stageRef);
  const { action, frameSize } = stream;
  const member = action && action.agent !== "tester" ? actionMember(action.agent) : null;
  const projection = projectPage(size, frameSize, {
    width: action?.viewport_width ?? frameSize.width, height: action?.viewport_height ?? frameSize.height,
  });
  return (
    <section className="panel live-pane" data-main data-crew-unit aria-label="Live browser">
      <PaneHead member={member} title={member?.label ?? "Live browser"} status={stream.connection}>
        {stream.gaveUp && <button type="button" className="btn btn-ghost btn-sm" onClick={stream.retry}>Retry</button>}
        {control}
      </PaneHead>
      <div ref={stageRef} className="live-screen" data-crew-skip role="img" aria-label="Live page from the agent's browser">
        <canvas ref={stream.canvasRef} />
        {action && projection && <ActionCrew action={action} projection={projection} />}
      </div>
    </section>
  );
}

function TesterPane({ item, main, others, steps, onPick, control }: {
  item: LiveCase;
  main: boolean;
  others: LiveCase[];
  steps: TargetStep[];
  onPick: (workerId: number) => void;
  control: ReactNode;
}) {
  const stageRef = useRef<HTMLDivElement>(null);
  const size = useSize(stageRef);
  const shown = useSampled(item, main ? 0 : SMALL_REFRESH_MS);
  const member = testerMember(item.workerId);
  return (
    <section className="panel live-pane" data-main={main || undefined} data-crew-unit aria-label={member.label} style={crewStyle(member)}>
      <PaneHead member={member} title={main ? member.label : member.short} status={liveCaseStatus(shown)}>
        {main ? control : <kbd aria-hidden="true">{item.workerId + 1}</kbd>}
      </PaneHead>
      <div ref={stageRef} className="live-screen" data-crew-skip role="img" aria-label={`Live page used by ${member.label}`}>
        {size.width > 0 && (main ? (
          <Mirror key={shown.caseId} item={shown} size={size} refreshMs={0} version={shown.events.length}>
            {(scale, viewport) => <MainCrew item={shown} others={others} steps={steps} scale={scale} viewport={viewport} />}
          </Mirror>
        ) : <SmallMirror key={shown.caseId} item={shown} width={size.width} height={size.height} />)}
      </div>
      {!main && <button type="button" className="pane-pick" aria-label={`Watch ${member.label}`} onClick={() => onPick(item.workerId)} />}
    </section>
  );
}

/** The latest value, changing at most once per interval; 0 follows every change. */
function useSampled<T>(value: T, everyMs: number): T {
  const latest = useRef(value);
  latest.current = value;
  const [sample, setSample] = useState(value);
  useEffect(() => {
    if (!everyMs) return;
    setSample(latest.current);
    const timer = window.setInterval(() => setSample(latest.current), everyMs);
    return () => window.clearInterval(timer);
  }, [everyMs]);
  return everyMs ? sample : value;
}

function MainCrew({ item, others, steps, scale, viewport }: { item: LiveCase; others: LiveCase[]; steps: TargetStep[]; scale: number; viewport: Size }) {
  const actor = useMemo(() => asActor(item), [item]);
  return (
    <RecordedCrew watched={actor} others={others.filter((other) => other !== item && !other.done).map(asActor)}
      steps={steps} clock={liveClock} scale={scale} viewport={viewport} />
  );
}

/** Redraws itself on a timer, so the stream's many updates leave it alone. */
const SmallMirror = memo(function SmallMirror({ item, width, height }: { item: LiveCase; width: number; height: number }) {
  return <Mirror item={item} size={{ width, height }} refreshMs={SMALL_REFRESH_MS} />;
});

/**
 * One case's page rebuilt from its recording (rrweb live mode, LIVE_DELAY_MS behind). The case's
 * event list grows in place: new events are added when ``version`` changes or every ``refreshMs``.
 */
function Mirror({ item, size, refreshMs, version, children }: {
  item: LiveCase;
  size: Size;
  refreshMs: number;
  version?: number;
  children?: (scale: number, viewport: Size) => ReactNode;
}) {
  const hostRef = useRef<HTMLDivElement>(null);
  const flushRef = useRef<() => void>(() => undefined);
  const [viewport, setViewport] = useState(() => viewportOf(item.events));
  const scale = Math.min(size.width / viewport.width, size.height / viewport.height);

  useEffect(() => {
    const host = hostRef.current;
    if (!host) return;
    host.innerHTML = "";
    // A pane swapped in catches up on past events. rrweb would put those in a virtual DOM that live
    // mode never copies to the page, so content would go missing.
    const player = new Replayer([], { root: host, liveMode: true, useVirtualDom: false, mouseTail: false, showWarning: false, triggerFocus: false });
    player.startLive(liveClock());
    let added = 0;
    const flush = () => {
      if (added === item.events.length) return;
      for (; added < item.events.length; added += 1) player.addEvent(item.events[added] as never);
      const next = viewportOf(item.events);
      setViewport((current) => current.width === next.width && current.height === next.height ? current : next);
    };
    flushRef.current = flush;
    flush();
    const timer = refreshMs ? window.setInterval(flush, refreshMs) : undefined;
    return () => {
      window.clearInterval(timer);
      flushRef.current = () => undefined;
      player.destroy();
    };
  }, [item, refreshMs]);

  useEffect(() => { flushRef.current(); }, [version]);

  return (
    <div className="recorded-page" style={{ width: viewport.width * scale, height: viewport.height * scale, ["--page-scale" as string]: scale }}>
      <div ref={hostRef} className="recorded-host" />
      {children?.(scale, viewport)}
    </div>
  );
}
