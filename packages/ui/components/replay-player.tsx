import { useEffect, useMemo, useRef, useState } from "react";
import { Replayer } from "@rrweb/replay";
import "@rrweb/replay/dist/style.css";
import {
  fetchReplay,
  formatClock,
  viewportOf,
  type ReplayDocument,
} from "@/lib/replay";
import { RecordedCrew } from "@/components/crew/recorded-crew";
import { testerMember } from "@/lib/crew/identity";
import type { TargetStep } from "@/lib/crew/targets";
import { CaseTrack } from "@/lib/crew/track";
import "@/components/run/live-panes.css";
import "./replay.css";

const SPEEDS = [1, 1.5, 2] as const;

export interface ReplayPlayerProps {
  runId: string;
  /** Run-relative replay path (ReplayRef.path / ReplayInfo.path). */
  path: string;
  /** Where to open, in ms from the start of the recording. */
  startAtMs?: number;
  /** Already-loaded document (tests, fixtures); skips the fetch. */
  document?: ReplayDocument;
  /** Each case's steps and their targets, framed as they happen. */
  targets?: Map<string, TargetStep[]>;
}

/** Post-run replay of one test case, opened at a finding's moment. */
export function ReplayPlayer({ runId, path, startAtMs = 0, document: preloaded, targets }: ReplayPlayerProps) {
  const [doc, setDoc] = useState<ReplayDocument | null>(preloaded ?? null);
  const [error, setError] = useState<string | null>(null);
  const hostRef = useRef<HTMLDivElement>(null);
  const replayerRef = useRef<Replayer | null>(null);
  const [playing, setPlaying] = useState(false);
  const [time, setTime] = useState(startAtMs);
  const [total, setTotal] = useState(0);
  const [speed, setSpeed] = useState<(typeof SPEEDS)[number]>(1);
  const [skipIdle, setSkipIdle] = useState(true);
  const viewport = viewportOf(doc?.events ?? []);
  const stageRef = useRef<HTMLDivElement>(null);
  const [scale, setScale] = useState(1);
  const actor = useMemo(() => doc && { id: doc.case_id, member: testerMember(doc.worker_id), track: new CaseTrack().update(doc.events) }, [doc]);

  useEffect(() => {
    const stage = stageRef.current;
    if (!stage) return;
    const observer = new ResizeObserver(() => setScale(Math.min(1, stage.clientWidth / viewport.width) || 1));
    observer.observe(stage);
    return () => observer.disconnect();
  }, [doc, viewport.width]);

  useEffect(() => {
    if (preloaded) return;
    const controller = new AbortController();
    setDoc(null);
    setError(null);
    fetchReplay(runId, path, controller.signal).then(setDoc).catch((reason: unknown) => {
      if (!controller.signal.aborted) setError(reason instanceof Error ? reason.message : "Could not load the replay.");
    });
    return () => controller.abort();
  }, [runId, path, preloaded]);

  useEffect(() => {
    const host = hostRef.current;
    if (!doc || doc.fallback || !host || doc.events.length < 2) return;
    host.innerHTML = "";
    const replayer = new Replayer(doc.events as never, {
      root: host,
      skipInactive: skipIdle,
      speed,
      mouseTail: false,
      showWarning: false,
      triggerFocus: false,
    });
    replayerRef.current = replayer;
    const duration = replayer.getMetaData().totalTime;
    setTotal(duration);
    const opening = Math.min(startAtMs, duration);
    replayer.pause(opening);
    setTime(opening);
    setPlaying(false);
    replayer.on("finish", () => setPlaying(false));
    const timer = window.setInterval(() => setTime(replayer.getCurrentTime()), 200);
    return () => {
      window.clearInterval(timer);
      replayer.destroy();
      replayerRef.current = null;
    };
    // Speed and skip-idle are applied with setConfig below; rebuilding would lose the position.
  }, [doc, startAtMs]);

  useEffect(() => { replayerRef.current?.setConfig({ speed, skipInactive: skipIdle }); }, [speed, skipIdle]);

  function toggle() {
    const replayer = replayerRef.current;
    if (!replayer) return;
    if (playing) {
      replayer.pause();
      setPlaying(false);
    } else {
      replayer.play(time >= total ? 0 : time);
      setPlaying(true);
    }
  }

  function seek(ms: number) {
    const replayer = replayerRef.current;
    if (!replayer) return;
    setTime(ms);
    if (playing) replayer.play(ms);
    else replayer.pause(ms);
  }

  const replayClock = () => {
    const replayer = replayerRef.current;
    return replayer ? replayer.getMetaData().startTime + replayer.getCurrentTime() : null;
  };

  if (error) return <p className="replay-note">{error}</p>;
  if (!doc) return <p className="replay-note">Loading replay…</p>;
  if (doc.fallback) {
    return <p className="replay-note">{doc.fallback} The DOM replay is unavailable for this case.</p>;
  }

  const markers = Object.entries(doc.step_offsets_ms)
    .map(([step, offset]) => ({ step: Number(step), offset }))
    .sort((a, b) => a.offset - b.offset);

  return (
    <section className="replay-player" aria-label="Case replay">
      <div ref={stageRef} className="replay-stage">
        <div className="recorded-page" style={{ width: viewport.width * scale, height: viewport.height * scale, ["--page-scale" as string]: scale }}>
          <div ref={hostRef} className="recorded-host" />
          {actor && <RecordedCrew watched={actor} steps={targets?.get(doc.case_id) ?? []} clock={replayClock} scale={scale} viewport={viewport} />}
        </div>
      </div>
      <div className="replay-controls">
        <button type="button" onClick={toggle} aria-label={playing ? "Pause replay" : "Play replay"}>
          {playing ? "❚❚" : "▶"}
        </button>
        <div className="replay-timeline">
          <input
            type="range"
            min={0}
            max={Math.max(total, 1)}
            step={50}
            value={Math.min(time, total)}
            onChange={(event) => seek(Number(event.target.value))}
            aria-label="Replay position"
            aria-valuetext={`${formatClock(time)} of ${formatClock(total)}`}
          />
          <div className="replay-markers" aria-hidden="true">
            {markers.map((marker) => (
              <button
                key={marker.step}
                type="button"
                tabIndex={-1}
                className="replay-marker"
                style={{ left: `${total ? (marker.offset / total) * 100 : 0}%` }}
                title={`Step ${marker.step + 1}`}
                onClick={() => seek(marker.offset)}
              />
            ))}
          </div>
        </div>
        <span className="replay-clock">{formatClock(time)} / {formatClock(total)}</span>
        <div className="replay-speeds" role="group" aria-label="Playback speed">
          {SPEEDS.map((value) => (
            <button key={value} type="button" aria-pressed={speed === value} onClick={() => setSpeed(value)}>
              {value}×
            </button>
          ))}
        </div>
        <label className="replay-skip">
          <input type="checkbox" checked={skipIdle} onChange={(event) => setSkipIdle(event.target.checked)} /> Skip idle
        </label>
      </div>
      {markers.length > 0 && (
        <ol className="replay-steps" aria-label="Jump to step">
          {markers.map((marker) => (
            <li key={marker.step}>
              <button type="button" onClick={() => seek(marker.offset)}>Step {marker.step + 1} · {formatClock(marker.offset)}</button>
            </li>
          ))}
        </ol>
      )}
      {doc.truncated && <p className="replay-note">This recording reached its size limit and stops early.</p>}
    </section>
  );
}
