import { create } from "zustand";

const KEY = "argus.build-animation";

/** The saved choice. Until one is made, on unless the system asks for less motion. */
function initial(): boolean {
  try {
    const saved = window.localStorage.getItem(KEY);
    if (saved) return saved === "on";
  } catch { /* storage is blocked: the choice lasts until the page closes */ }
  return !window.matchMedia("(prefers-reduced-motion: reduce)").matches;
}

/** Whether the build crew animates pages, shared by the landing page and the dashboard. */
export const useBuildAnimation = create<{ on: boolean; toggle: () => void }>((set, get) => ({
  on: initial(),
  toggle: () => {
    const on = !get().on;
    set({ on });
    try { window.localStorage.setItem(KEY, on ? "on" : "off"); } catch { /* as above */ }
  },
}));
