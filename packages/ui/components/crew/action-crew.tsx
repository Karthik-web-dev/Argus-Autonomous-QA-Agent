import { useEffect, useRef } from "react";
import { CrewCursor, placeFrame, ripple, TargetFrame } from "@/components/crew/marks";
import type { Projection } from "@/lib/crew/geometry";
import { actionMember } from "@/lib/crew/identity";
import { isSettled, stepSpring, type SpringState } from "@/lib/crew/spring";
import { actionBox, TYPING_ACTIONS } from "@/lib/crew/targets";
import type { LiveAction } from "@/lib/use-live-stream";

const FRAME_MS = 2200;

/**
 * The Explorer's or Evidence Gate's pointer over the screencast. These agents report only
 * where each action lands, so the pointer springs from one target to the next.
 */
export function ActionCrew({ action, projection }: { action: LiveAction; projection: Projection }) {
  const cursorRef = useRef<HTMLSpanElement>(null);
  const frameRef = useRef<HTMLDivElement>(null);
  const spring = useRef<SpringState | null>(null);
  const member = actionMember(action.agent);
  const { x, y, key, action: kind } = action;

  useEffect(() => {
    const cursor = cursorRef.current;
    if (!cursor || typeof x !== "number" || typeof y !== "number") return;
    const target = { x: projection.x + x * projection.scale, y: projection.y + y * projection.scale };
    const jump = !spring.current || window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    if (jump) spring.current = { ...target, vx: 0, vy: 0 };
    const state = spring.current!;
    let request = 0;
    let last = performance.now();
    const draw = (now: number) => {
      stepSpring(state, target, (now - last) / 1000);
      last = now;
      const settled = isSettled(state, target);
      if (settled) Object.assign(state, target, { vx: 0, vy: 0 });
      cursor.style.transform = `translate3d(${state.x}px, ${state.y}px, 0)`;
      cursor.dataset.on = "true";
      if (!settled) request = requestAnimationFrame(draw);
      else if (kind === "click" && cursor.dataset.clickedAt !== String(key)) {
        cursor.dataset.clickedAt = String(key);
        ripple(cursor);
      }
    };
    draw(last);
    return () => cancelAnimationFrame(request);
  }, [x, y, key, kind, projection.x, projection.y, projection.scale]);

  useEffect(() => {
    const frame = frameRef.current;
    if (!frame) return;
    const box = actionBox({ x: action.x, y: action.y, width: action.width, height: action.height });
    placeFrame(frame, box && {
      x: projection.x + box.x * projection.scale, y: projection.y + box.y * projection.scale,
      width: box.width * projection.scale, height: box.height * projection.scale,
    }, box ?? undefined);
    const timer = window.setTimeout(() => placeFrame(frame, null), FRAME_MS);
    return () => window.clearTimeout(timer);
  }, [action, projection.x, projection.y, projection.scale]);

  useEffect(() => {
    if (cursorRef.current) cursorRef.current.dataset.tool = TYPING_ACTIONS.has(kind ?? "") ? "type" : "arrow";
  }, [kind]);

  return (
    <div className="crew-layer" aria-hidden="true">
      <TargetFrame ref={frameRef} member={member} />
      <CrewCursor ref={cursorRef} member={member} />
    </div>
  );
}
