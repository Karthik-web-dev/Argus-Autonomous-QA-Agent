import { useEffect, useRef } from "react";
import { Replayer } from "@rrweb/replay";
import "@rrweb/replay/dist/style.css";
import { stageStyle, useFitScale } from "@/components/replay-player";
import { hasFullSnapshot, stepMarker, viewportOf, workerHue, type ReplayEvent } from "@/lib/replay";
import { ReplayCursor } from "@/components/replay-cursor";
import "./replay.css";

/** How far behind the browser the live mirror plays, so batched events arrive in time. */
export const LIVE_DELAY_MS = 1000;

export interface LiveCase {
  caseId: string;
  workerId: number | null;
  events: ReplayEvent[];
  done: boolean;
  /** The paced case (demo step delay); background workers run at full speed. */
  foreground: boolean;
}

export function liveCaseStatus(liveCase: LiveCase): string {
  for (let index = liveCase.events.length - 1; index >= 0; index -= 1) {
    const marker = stepMarker(liveCase.events[index]);
    if (marker) {
      return `Step ${marker.step_index + 1}: ${marker.action}${marker.target ? ` ${marker.target}` : ""}`;
    }
  }
  return liveCase.done ? "Finished" : "Loading the page";
}

const liveClock = () => Date.now() - LIVE_DELAY_MS;

/** Plays one case's events near-live (rrweb live mode, LIVE_DELAY_MS behind). */
export function LiveReplayStage({ liveCase }: { liveCase: LiveCase }) {
  const hostRef = useRef<HTMLDivElement>(null);
  const replayerRef = useRef<Replayer | null>(null);
  const addedRef = useRef(0);
  const viewport = viewportOf(liveCase.events);
  const { stageRef, scale } = useFitScale(viewport);
  const ready = hasFullSnapshot(liveCase.events);

  useEffect(() => {
    const host = hostRef.current;
    if (!host || !ready) return;
    host.innerHTML = "";
    const replayer = new Replayer([], {
      root: host,
      liveMode: true,
      mouseTail: false,
      showWarning: false,
      triggerFocus: false,
    });
    replayer.startLive(Date.now() - LIVE_DELAY_MS);
    replayerRef.current = replayer;
    addedRef.current = 0;
    return () => {
      replayer.destroy();
      replayerRef.current = null;
    };
  }, [liveCase.caseId, ready]);

  useEffect(() => {
    const replayer = replayerRef.current;
    if (!replayer) return;
    const events = liveCase.events;
    for (let index = addedRef.current; index < events.length; index += 1) {
      replayer.addEvent(events[index] as never);
    }
    addedRef.current = events.length;
  });

  return (
    <div ref={stageRef} className="replay-stage live" style={stageStyle(viewport, scale, liveCase.workerId)}>
      <div ref={hostRef} className="replay-host" />
      {/* Live mode plays LIVE_DELAY_MS behind the browser (startLive above). */}
      <ReplayCursor events={liveCase.events} clock={liveClock} scale={scale} workerId={liveCase.workerId} />
    </div>
  );
}

/** Compact tiles for the cases not in focus; clicking one brings it into focus. */
export function LiveCaseTiles({ cases, focusedId, onFocus }: {
  cases: LiveCase[];
  focusedId: string | null;
  onFocus: (caseId: string) => void;
}) {
  if (cases.length < 2) return null;
  return (
    <ul className="live-case-tiles" aria-label="Running test cases">
      {cases.map((liveCase) => (
        <li key={liveCase.caseId}>
          <button
            type="button"
            aria-pressed={liveCase.caseId === focusedId}
            onClick={() => onFocus(liveCase.caseId)}
            style={{ ["--worker-hue" as string]: `${workerHue(liveCase.workerId)}deg` }}
          >
            <i aria-hidden="true" />
            <strong>Worker {(liveCase.workerId ?? 0) + 1}</strong>
            <span>{liveCase.caseId}</span>
            <small>{liveCaseStatus(liveCase)}</small>
          </button>
        </li>
      ))}
    </ul>
  );
}
