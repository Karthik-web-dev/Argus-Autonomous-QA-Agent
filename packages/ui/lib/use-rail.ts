import { useState } from "react";

const KEY = { live: "argus.rail-live", other: "argus.rail" } as const;

function saved(key: string, fallback: boolean): boolean {
  try { return (window.localStorage.getItem(key) ?? (fallback ? "collapsed" : "open")) === "collapsed"; } catch { return fallback; }
}

/**
 * Whether the runs list is collapsed. The live screen has its own choice and starts collapsed,
 * to give the browsers the room.
 */
export function useRail(live: boolean): { collapsed: boolean; toggle: () => void } {
  const [collapsed, setCollapsed] = useState(() => ({ live: saved(KEY.live, true), other: saved(KEY.other, false) }));
  const which = live ? "live" : "other";
  return {
    collapsed: collapsed[which],
    toggle: () => {
      const next = !collapsed[which];
      setCollapsed({ ...collapsed, [which]: next });
      try { window.localStorage.setItem(KEY[which], next ? "collapsed" : "open"); } catch { /* lasts until the page closes */ }
    },
  };
}
