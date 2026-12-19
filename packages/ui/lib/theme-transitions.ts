import type { Theme } from "@/lib/theme";

/**
 * Theme-change animations. Each theme gets its own pairing of a reveal (how the new colour
 * covers the screen) and an effect (what flies over it): 10 reveals x 5 effects = 50 unique.
 * Only transform and opacity animate, so everything stays on the compositor.
 */

type Ctx = { x: number; y: number; W: number; H: number; R: number; to: Theme; colors: string[] };
type Maker = (layer: HTMLElement, c: Ctx) => Animation[];

const EASE = "cubic-bezier(.65,0,.35,1)";
const OUT = "cubic-bezier(.22,1,.36,1)";

function piece(parent: HTMLElement, css: string, tag = "div"): HTMLElement {
  const el = document.createElement(tag);
  el.style.cssText = "position:absolute;will-change:transform,opacity;" + css;
  parent.appendChild(el);
  return el;
}

const fill = (c: Ctx) => `background:${c.to.bg};`;

const REVEALS: { name: string; make: Maker }[] = [
  { name: "Ripple", make: (l, c) => {
    const el = piece(l, `${fill(c)}left:${c.x - c.R}px;top:${c.y - c.R}px;width:${c.R * 2}px;height:${c.R * 2}px;border-radius:50%`);
    return [el.animate([{ transform: "scale(0)" }, { transform: "scale(1)" }], { duration: 520, easing: EASE, fill: "forwards" })];
  } },
  { name: "Diamond", make: (l, c) => {
    const el = piece(l, `${fill(c)}left:${c.x - c.R}px;top:${c.y - c.R}px;width:${c.R * 2}px;height:${c.R * 2}px`);
    return [el.animate([{ transform: "rotate(-135deg) scale(0)" }, { transform: "rotate(45deg) scale(1.05)" }], { duration: 560, easing: EASE, fill: "forwards" })];
  } },
  { name: "Sweep", make: (l, c) => {
    const el = piece(l, `${fill(c)}inset:0;transform-origin:left center`);
    return [el.animate([{ transform: "scaleX(0)" }, { transform: "scaleX(1)" }], { duration: 480, easing: EASE, fill: "forwards" })];
  } },
  { name: "Curtain", make: (l, c) => {
    const el = piece(l, `${fill(c)}inset:0;transform-origin:center top`);
    return [el.animate([{ transform: "scaleY(0)" }, { transform: "scaleY(1)" }], { duration: 480, easing: EASE, fill: "forwards" })];
  } },
  { name: "Blinds", make: (l, c) => {
    const n = 10, h = Math.ceil(c.H / n);
    return Array.from({ length: n }, (_, i) => {
      const el = piece(l, `${fill(c)}left:0;width:100%;top:${i * h}px;height:${h + 1}px;transform-origin:center top`);
      return el.animate([{ transform: "scaleY(0)" }, { transform: "scaleY(1)" }], { duration: 300, delay: i * 30, easing: EASE, fill: "both" });
    });
  } },
  { name: "Equalizer", make: (l, c) => {
    const n = 14, w = Math.ceil(c.W / n), col = Math.floor(c.x / w);
    return Array.from({ length: n }, (_, i) => {
      const el = piece(l, `${fill(c)}top:0;height:100%;left:${i * w}px;width:${w + 1}px;transform-origin:center bottom`);
      return el.animate([{ transform: "scaleY(0)" }, { transform: "scaleY(1)" }], { duration: 320, delay: Math.abs(i - col) * 28, easing: OUT, fill: "both" });
    });
  } },
  { name: "Tiles", make: (l, c) => {
    const cols = 10, s = Math.ceil(c.W / cols), rows = Math.ceil(c.H / s), out: Animation[] = [];
    for (let r = 0; r < rows; r++) for (let q = 0; q < cols; q++) {
      const el = piece(l, `${fill(c)}left:${q * s}px;top:${r * s}px;width:${s + 1}px;height:${s + 1}px`);
      const d = Math.hypot(q * s + s / 2 - c.x, r * s + s / 2 - c.y) / c.R;
      out.push(el.animate([{ transform: "scale(0) rotate(90deg)" }, { transform: "scale(1) rotate(0)" }], { duration: 300, delay: d * 300, easing: OUT, fill: "both" }));
    }
    return out;
  } },
  { name: "Doors", make: (l, c) => {
    const a = piece(l, `${fill(c)}top:0;left:0;width:50.5%;height:100%`);
    const b = piece(l, `${fill(c)}top:0;right:0;width:50.5%;height:100%`);
    const o = { duration: 500, easing: "cubic-bezier(.7,0,.2,1.15)", fill: "forwards" as const };
    return [a.animate([{ transform: "translateX(-100%)" }, { transform: "translateX(0)" }], o), b.animate([{ transform: "translateX(100%)" }, { transform: "translateX(0)" }], o)];
  } },
  { name: "Slash", make: (l, c) => {
    const el = piece(l, `${fill(c)}top:0;height:100%;left:${-0.4 * c.W}px;width:${1.8 * c.W}px`);
    return [el.animate([{ transform: `translateX(${-1.9 * c.W}px) skewX(-20deg)` }, { transform: "translateX(0) skewX(-20deg)" }], { duration: 520, easing: EASE, fill: "forwards" })];
  } },
  { name: "Vortex", make: (l, c) => {
    const s = c.R * 3;
    const el = piece(l, `${fill(c)}left:${c.x - s / 2}px;top:${c.y - s / 2}px;width:${s}px;height:${s}px;border-radius:30%`);
    return [el.animate([{ transform: "rotate(0) scale(0)" }, { transform: "rotate(540deg) scale(1)" }], { duration: 650, easing: EASE, fill: "forwards" })];
  } },
];

const EFFECTS: { name: string; make: Maker }[] = [
  { name: "Sparks", make: (l, c) => Array.from({ length: 20 }, (_, i) => {
    const a = (i / 20) * Math.PI * 2, d = 200 + (i % 3) * 100;
    const el = piece(l, `left:${c.x - 4}px;top:${c.y - 4}px;width:8px;height:8px;border-radius:50%;background:${c.colors[i % 4]}`);
    return el.animate([{ transform: "translate(0,0) scale(1.5)", opacity: 1 }, { transform: `translate(${Math.cos(a) * d}px,${Math.sin(a) * d}px) scale(0)`, opacity: 0 }], { duration: 800, easing: OUT, fill: "forwards" });
  }) },
  { name: "Halo", make: (l, c) => {
    const s = Math.min(c.R * 2, 1400);
    const el = piece(l, `left:${c.x - s / 2}px;top:${c.y - s / 2}px;width:${s}px;height:${s}px;border-radius:50%;`
      + `background:conic-gradient(${c.colors.join(",")},${c.colors[0]});`
      + "-webkit-mask:radial-gradient(closest-side,transparent 90%,#000 92%,#000 97%,transparent 99%);mask:radial-gradient(closest-side,transparent 90%,#000 92%,#000 97%,transparent 99%)");
    return [el.animate([{ transform: "scale(0) rotate(0)", opacity: 1 }, { transform: "scale(1) rotate(240deg)", opacity: 0 }], { duration: 850, easing: OUT, fill: "forwards" })];
  } },
  { name: "Confetti", make: (l, c) => Array.from({ length: 36 }, (_, i) => {
    const x = (i * 97) % c.W, drift = ((i * 53) % 120) - 60;
    const el = piece(l, `left:${x}px;top:-20px;width:8px;height:14px;border-radius:2px;background:${c.colors[i % 4]}`);
    return el.animate([{ transform: "translate(0,0) rotate(0)", opacity: 1 }, { transform: `translate(${drift}px,${c.H + 40}px) rotate(${540 + (i % 5) * 90}deg)`, opacity: 0.9 }],
      { duration: 900 + (i % 6) * 60, delay: (i % 7) * 25, easing: "cubic-bezier(.3,.1,.6,1)", fill: "forwards" });
  }) },
  { name: "Rays", make: (l, c) => Array.from({ length: 16 }, (_, i) => {
    const len = c.R;
    const el = piece(l, `left:${c.x}px;top:${c.y - 1.5}px;width:${len}px;height:3px;transform-origin:0 50%;border-radius:3px;background:linear-gradient(90deg,${c.colors[i % 4]},transparent)`);
    const rot = `rotate(${(i / 16) * 360}deg)`;
    return el.animate([{ transform: `${rot} scaleX(0)`, opacity: 1 }, { transform: `${rot} scaleX(1)`, opacity: 1, offset: 0.6 }, { transform: `${rot} scaleX(1)`, opacity: 0 }], { duration: 800, easing: OUT, fill: "forwards" });
  }) },
  { name: "Bubbles", make: (l, c) => Array.from({ length: 24 }, (_, i) => {
    const size = 10 + (i % 5) * 8, x = (i * 131) % c.W;
    const el = piece(l, `left:${x}px;top:${c.H}px;width:${size}px;height:${size}px;border-radius:50%;border:2px solid ${c.colors[i % 4]};background:color-mix(in srgb,${c.colors[i % 4]} 25%,transparent)`);
    return el.animate([{ transform: "translateY(0) scale(.4)", opacity: 0 }, { opacity: 1, offset: 0.2 }, { transform: `translateY(${-c.H - 60}px) scale(1.2)`, opacity: 0 }],
      { duration: 950, delay: (i % 8) * 30, easing: "cubic-bezier(.3,0,.4,1)", fill: "forwards" });
  }) },
];

export const TRANSITION_COUNT = REVEALS.length * EFFECTS.length;

/** The animation pairing used when switching *to* the theme at this index. */
export function transitionName(index: number): string {
  return `${REVEALS[index % REVEALS.length].name} + ${EFFECTS[Math.floor(index / REVEALS.length) % EFFECTS.length].name}`;
}

let pending: (() => void) | null = null;

export function playTransition(to: Theme, index: number, origin: { x: number; y: number }, swap: () => void) {
  if (window.matchMedia("(prefers-reduced-motion: reduce)").matches) { swap(); return; }
  // A switch mid-animation finishes the previous one at once so the newest pick always wins.
  pending?.();
  document.querySelectorAll(".theme-burst").forEach((el) => el.remove());

  const W = innerWidth, H = innerHeight;
  const R = Math.ceil(Math.hypot(Math.max(origin.x, W - origin.x), Math.max(origin.y, H - origin.y)));
  const c: Ctx = { ...origin, W, H, R, to, colors: [to.accent, to.bug, to.info, to.warn] };

  const layer = document.createElement("div");
  layer.className = "theme-burst";
  const cover = piece(layer, "inset:0;will-change:opacity");
  const fx = piece(layer, "inset:0");
  document.body.appendChild(layer);

  const reveal = REVEALS[index % REVEALS.length].make(cover, c);
  const effect = EFFECTS[Math.floor(index / REVEALS.length) % EFFECTS.length].make(fx, c);

  let swapped = false;
  const doSwap = () => { if (!swapped) { swapped = true; pending = null; swap(); } };
  pending = doSwap;
  // Safety net: the theme always changes even if animation frames are throttled.
  const fallback = window.setTimeout(doSwap, 1500);

  Promise.all(reveal.map((a) => a.finished)).then(() => {
    window.clearTimeout(fallback);
    doSwap();
    return cover.animate([{ opacity: 1 }, { opacity: 0 }], { duration: 380, easing: "ease-out", fill: "forwards" }).finished;
  }).then(() => Promise.all(effect.map((a) => a.finished)))
    .catch(doSwap)
    .finally(() => layer.remove());
}
