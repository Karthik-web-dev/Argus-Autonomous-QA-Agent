import { forwardRef, type CSSProperties } from "react";
import type { CrewMember } from "@/lib/crew/identity";
import "./crew.css";

export const crewStyle = (member: CrewMember): CSSProperties => ({
  ["--crew" as string]: member.color,
  ["--crew-ink" as string]: member.ink,
});

function Arrow() {
  return (
    <svg className="crew-arrow" width="21" height="21" viewBox="0 0 21 21">
      <path d="M3.7 2.5 18.9 8.4c1 .4.9 1.8-.1 2.1l-6.6 1.8-1.8 6.6c-.3 1-1.7 1.1-2.1.1L2.5 3.7c-.4-.8.4-1.6 1.2-1.2Z" />
    </svg>
  );
}

/**
 * An agent's pointer with its name tag. Its origin is the tip: put it at the point being used.
 * ``data-tool="type"`` swaps the arrow for a text cursor, ``"cross"`` for a drawing one, and ``data-pressed`` shows a click.
 */
export const CrewCursor = forwardRef<HTMLSpanElement, { member: CrewMember; ghost?: boolean }>(
  function CrewCursor({ member, ghost = false }, ref) {
    return (
      <span ref={ref} className="crew-cursor" data-ghost={ghost || undefined} data-tool="arrow" style={crewStyle(member)} aria-hidden="true">
        <i className="crew-ripple" />
        <Arrow />
        <svg className="crew-ibeam" width="14" height="22" viewBox="0 0 14 22">
          <path d="M3 2c2 0 4 .6 4 2.4v13.2C7 19.4 5 20 3 20M11 2C9 2 7 2.6 7 4.4M11 20c-2 0-4-.6-4-2.4" />
        </svg>
        <svg className="crew-cross" width="19" height="19" viewBox="0 0 19 19"><path d="M9.5 2.5v14M2.5 9.5h14" /><path d="M9.5 2.5v14M2.5 9.5h14" /></svg>
        <b>{ghost ? member.short : member.label}</b>
      </span>
    );
  },
);

/** The selection frame around the element an agent is using, with its size in page pixels. */
export const TargetFrame = forwardRef<HTMLDivElement, { member: CrewMember }>(function TargetFrame({ member }, ref) {
  return (
    <div ref={ref} className="crew-frame" data-on="false" style={crewStyle(member)} aria-hidden="true">
      <i /><i /><i /><i /><span />
    </div>
  );
});

export function CrewArrow({ member }: { member: CrewMember }) {
  return <span className="crew-docked" style={crewStyle(member)} aria-hidden="true"><Arrow /></span>;
}

/** Show the frame on a box given in stage pixels; ``size`` is the box in page pixels. */
export function placeFrame(
  node: HTMLDivElement,
  box: { x: number; y: number; width: number; height: number } | null,
  size?: { width: number; height: number },
): void {
  const on = String(box !== null);
  if (node.dataset.on !== on) {
    // Appear on the target instead of gliding in from wherever the last one was.
    node.dataset.jump = on;
    node.dataset.on = on;
  }
  if (!box || !size) return;
  const transform = `translate3d(${box.x - 3}px, ${box.y - 3}px, 0)`;
  if (node.style.transform !== transform) {
    if (node.dataset.placed === "true") node.dataset.jump = "false";
    node.style.transform = transform;
    node.style.width = `${box.width + 6}px`;
    node.style.height = `${box.height + 6}px`;
  }
  node.dataset.placed = "true";
  const label = `${Math.round(size.width)} × ${Math.round(size.height)}`;
  const badge = node.lastElementChild as HTMLElement;
  if (badge.textContent !== label) badge.textContent = label;
}

/** Restart the click ripple. */
export function ripple(node: HTMLElement): void {
  const ring = node.firstElementChild as HTMLElement;
  ring.classList.remove("on");
  void ring.offsetWidth;
  ring.classList.add("on");
}
