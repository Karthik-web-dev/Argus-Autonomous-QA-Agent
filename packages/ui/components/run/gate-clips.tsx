import { useEffect, useMemo, useRef, useState } from "react";
import { Replayer } from "@rrweb/replay";
import { RecordedCrew } from "@/components/crew/recorded-crew";
import type { Size } from "@/lib/crew/geometry";
import { GATE } from "@/lib/crew/identity";
import type { TargetStep } from "@/lib/crew/targets";
import { CaseTrack } from "@/lib/crew/track";
import { clipTiming } from "@/lib/gate-clip";
import { viewportOf } from "@/lib/replay";
import type { GateClip } from "@/lib/use-live-stream";

/** How long a finished clip rests on its last moment before the next fades in. */
const REST_MS = 1000;
/** A clip is built unseen, then fades in over the one before (the fade is in the CSS). */
const READY_MS = 250;
const FADE_MS = 700;

/**
 * Plays the Evidence Gate's recorded replays, each to its end. Clips that arrive meanwhile are
 * skipped for the newest, so the view is calm and never falls far behind.
 */
export function GateClips({ newest, targets, size }: { newest: GateClip; targets: Map<string, TargetStep[]>; size: Size }) {
  const [shown, setShown] = useState([newest]);
  const [finished, setFinished] = useState<number | null>(null);
  const current = shown[shown.length - 1];

  useEffect(() => {
    if (finished === current.sequence && newest.sequence !== current.sequence) setShown([current, newest]);
  }, [finished, current, newest]);

  useEffect(() => {
    if (shown.length < 2) return;
    const timer = window.setTimeout(() => setShown((clips) => clips.slice(-1)), READY_MS + FADE_MS);
    return () => window.clearTimeout(timer);
  }, [shown]);

  return (
    <>
      {shown.map((clip) => (
        <Clip key={clip.sequence} clip={clip} steps={targets.get(clip.case_id) ?? []} size={size} onFinish={setFinished} />
      ))}
    </>
  );
}

function Clip({ clip, steps, size, onFinish }: { clip: GateClip; steps: TargetStep[]; size: Size; onFinish: (sequence: number) => void }) {
  const hostRef = useRef<HTMLDivElement>(null);
  const playerRef = useRef<Replayer | null>(null);
  const [on, setOn] = useState(false);
  const viewport = useMemo(() => viewportOf(clip.events), [clip]);
  const actor = useMemo(() => ({ id: String(clip.sequence), member: GATE, track: new CaseTrack().update(clip.events) }), [clip]);
  const scale = Math.min(size.width / viewport.width, size.height / viewport.height);

  useEffect(() => {
    const host = hostRef.current;
    const timing = clipTiming(clip.events);
    if (!host || !timing) {
      onFinish(clip.sequence);
      return;
    }
    host.innerHTML = "";
    const player = new Replayer(clip.events as never, { root: host, speed: timing.speed, mouseTail: false, showWarning: false, triggerFocus: false });
    playerRef.current = player;
    player.pause(timing.from);
    const start = window.setTimeout(() => {
      setOn(true);
      player.play(timing.from);
    }, READY_MS);
    const finish = window.setTimeout(() => onFinish(clip.sequence), READY_MS + timing.playMs + REST_MS);
    return () => {
      window.clearTimeout(start);
      window.clearTimeout(finish);
      playerRef.current = null;
      player.destroy();
    };
  }, [clip, onFinish]);

  const clock = () => {
    const player = playerRef.current;
    return player ? player.getMetaData().startTime + player.getCurrentTime() : null;
  };

  return (
    <div className="gate-clip" data-on={on || undefined}>
      <div className="recorded-page" style={{ width: viewport.width * scale, height: viewport.height * scale, ["--page-scale" as string]: scale }}>
        <div ref={hostRef} className="recorded-host" />
        <RecordedCrew watched={actor} steps={steps} clock={clock} scale={scale} viewport={viewport} />
      </div>
    </div>
  );
}
