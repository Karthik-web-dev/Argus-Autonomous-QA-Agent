import { useEffect, useRef } from "react";
import { CrewCursor, placeFrame, ripple, TargetFrame } from "@/components/crew/marks";
import type { CrewMember } from "@/lib/crew/identity";
import { targetAt, TYPING_ACTIONS, type TargetStep } from "@/lib/crew/targets";
import { pointOnWatchedPage, type CaseTrack } from "@/lib/crew/track";

const CLICK_MS = 450;

export interface CrewActor {
  id: string;
  member: CrewMember;
  track: CaseTrack;
}

/**
 * Agents' pointers over a recorded or mirrored page. The watched worker is always shown, with
 * a frame around its target; other workers appear faded, and only while on the same page.
 * Everything is moved by one animation loop, outside React.
 */
export function RecordedCrew({ watched, others = [], steps, clock, scale, viewport }: {
  watched: CrewActor;
  others?: CrewActor[];
  steps: TargetStep[];
  /** The moment being shown, in epoch milliseconds. */
  clock: () => number | null;
  scale: number;
  viewport: { width: number; height: number };
}) {
  const nodes = useRef(new Map<string, HTMLSpanElement>());
  const frameRef = useRef<HTMLDivElement>(null);
  const restRef = useRef<{ x: number; y: number } | null>(null);
  const props = useRef({ watched, others, steps, clock, scale, viewport });
  props.current = { watched, others, steps, clock, scale, viewport };

  useEffect(() => {
    let request = 0;
    const draw = () => {
      request = requestAnimationFrame(draw);
      const now = props.current;
      const time = now.clock();
      const node = nodes.current.get(now.watched.id);
      const frame = frameRef.current;
      if (time === null || !node || !frame) return;

      const state = now.watched.track.at(time, CLICK_MS);
      // Between moves, and before the first, a pointer rests where it was, as on a real screen.
      restRef.current = state.point ?? restRef.current ?? { x: now.viewport.width * 0.5, y: now.viewport.height * 0.55 };
      place(node, restRef.current, now.scale, state.click?.t ?? null);

      const step = targetAt(now.steps, time);
      node.dataset.tool = step && TYPING_ACTIONS.has(step.action) ? "type" : "arrow";
      frame.dataset.failed = String(Boolean(step?.failed && step.end !== null && time >= step.end));
      placeFrame(frame, step && {
        x: step.box.x * now.scale, y: step.box.y * now.scale, width: step.box.width * now.scale, height: step.box.height * now.scale,
      }, step?.box);

      for (const other of now.others) {
        const ghost = nodes.current.get(other.id);
        if (!ghost) continue;
        const otherState = other.track.at(time, CLICK_MS);
        const point = pointOnWatchedPage(otherState, state);
        const inside = point && point.x >= 0 && point.y >= 0 && point.x <= now.viewport.width && point.y <= now.viewport.height;
        if (inside) place(ghost, point, now.scale, otherState.click?.t ?? null);
        else ghost.dataset.on = "false";
      }
    };
    request = requestAnimationFrame(draw);
    return () => cancelAnimationFrame(request);
  }, []);

  const bind = (id: string) => (node: HTMLSpanElement | null) => {
    if (node) nodes.current.set(id, node);
    else nodes.current.delete(id);
  };

  return (
    <div className="crew-layer" aria-hidden="true">
      <TargetFrame ref={frameRef} member={watched.member} />
      {others.map((other) => <CrewCursor key={other.id} ref={bind(other.id)} member={other.member} ghost />)}
      <CrewCursor key={watched.id} ref={bind(watched.id)} member={watched.member} />
    </div>
  );
}

function place(node: HTMLElement, point: { x: number; y: number }, scale: number, clickedAt: number | null): void {
  node.dataset.on = "true";
  node.style.transform = `translate3d(${point.x * scale}px, ${point.y * scale}px, 0)`;
  node.dataset.pressed = String(clickedAt !== null);
  if (clickedAt !== null && node.dataset.clickedAt !== String(clickedAt)) {
    node.dataset.clickedAt = String(clickedAt);
    ripple(node);
  }
}
