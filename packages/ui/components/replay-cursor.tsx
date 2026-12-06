import { useEffect, useRef } from "react";
import { AgentCursor, workerCursor } from "@/components/agent-cursor";
import { cursorAt, cursorTrack, recentClick, type CursorTrack } from "@/lib/cursor";
import { viewportOf, type ReplayEvent } from "@/lib/replay";

const CLICK_MS = 450;

export interface ReplayCursorProps {
  /** The case's rrweb events (may grow while live). */
  events: ReplayEvent[];
  /** Absolute time (ms, recording clock) currently shown by the player. */
  clock: () => number | null;
  /** Stage scale: recorded-page px to screen px. */
  scale: number;
  /** The test worker that ran the case; picks the cursor colour. */
  workerId?: number | null;
}

/**
 * Argus' own pointer over a replay or the live mirror. rrweb's built-in cursor jumps
 * between sampled positions; this one is redrawn every animation frame from a smooth
 * curve through the recorded positions, with a press animation on clicks.
 */
export function ReplayCursor({ events, clock, scale, workerId }: ReplayCursorProps) {
  const cursorRef = useRef<HTMLSpanElement>(null);
  const trackRef = useRef<{ length: number; track: CursorTrack }>({ length: -1, track: { samples: [], clicks: [] } });
  const propsRef = useRef({ events, clock, scale });
  const lastPointRef = useRef<{ x: number; y: number } | null>(null);
  propsRef.current = { events, clock, scale };

  useEffect(() => {
    let frame = 0;
    const draw = () => {
      frame = requestAnimationFrame(draw);
      const cursor = cursorRef.current;
      if (!cursor) return;
      const { events: current, clock: now, scale: currentScale } = propsRef.current;
      if (trackRef.current.length !== current.length) {
        trackRef.current = { length: current.length, track: cursorTrack(current) };
      }
      const { samples, clicks } = trackRef.current.track;
      const t = now();
      if (t === null) {
        cursor.style.opacity = "0";
        return;
      }
      // Always show a pointer, like a screen recording: before the first recorded move
      // it rests where it last was (or mid-page), never vanishing between moves.
      let point = cursorAt(samples, t);
      if (point) lastPointRef.current = point;
      else {
        if (!lastPointRef.current) {
          const viewport = viewportOf(current);
          lastPointRef.current = { x: viewport.width * 0.5, y: viewport.height * 0.55 };
        }
        point = lastPointRef.current;
      }
      cursor.style.opacity = "1";
      cursor.style.transform = `translate3d(${point.x * currentScale}px, ${point.y * currentScale}px, 0)`;
      const click = recentClick(clicks, t, CLICK_MS);
      const pressed = click !== null;
      if (cursor.dataset.pressed !== String(pressed)) cursor.dataset.pressed = String(pressed);
      if (click && cursor.dataset.clickAt !== String(click.t)) {
        cursor.dataset.clickAt = String(click.t);
        // Restart the ripple animation for each new click.
        const ripple = cursor.querySelector<HTMLElement>(".replay-cursor-ripple");
        if (ripple) {
          ripple.classList.remove("on");
          void ripple.offsetWidth;
          ripple.classList.add("on");
        }
      }
    };
    frame = requestAnimationFrame(draw);
    return () => cancelAnimationFrame(frame);
  }, []);

  return (
    <span ref={cursorRef} className="replay-cursor" aria-hidden="true" data-pressed="false">
      <i className="replay-cursor-ripple" />
      <AgentCursor {...workerCursor(workerId)} />
    </span>
  );
}
