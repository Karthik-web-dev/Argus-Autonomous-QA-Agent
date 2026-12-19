import { create } from "zustand";
import { playTransition } from "@/lib/theme-transitions";

/** One palette. Accent keeps the "active / passed" role of lime and bug keeps coral's. */
export type Theme = {
  id: string;
  name: string;
  bg: string;
  surface: string;
  accent: string;
  bug: string;
  warn: string;
  info: string;
  text?: string;
  light?: boolean;
};

export const THEMES: Theme[] = [
  { id: "argus", name: "Argus Lime", bg: "#06070a", surface: "#0d0f13", accent: "#b6ff3b", bug: "#ff4d6d", warn: "#f5b94a", info: "#22d3ee" },
  { id: "cobalt", name: "Cobalt Blue", bg: "#040a1c", surface: "#0a1530", accent: "#3d8bff", bug: "#ff5470", warn: "#ffc247", info: "#5ef1ff" },
  { id: "ultraviolet", name: "Ultraviolet", bg: "#0b0518", surface: "#150c2a", accent: "#b26bff", bug: "#ff4f9a", warn: "#ffcf5c", info: "#6be4ff" },
  { id: "synthwave", name: "Synthwave", bg: "#12041f", surface: "#1e0933", accent: "#ff2bd6", bug: "#ff5a36", warn: "#ffe66d", info: "#00f0ff" },
  { id: "matrix", name: "Matrix", bg: "#010a04", surface: "#06150a", accent: "#00ff66", bug: "#ff3b3b", warn: "#d4ff3b", info: "#2bffd2" },
  { id: "inferno", name: "Inferno", bg: "#120504", surface: "#200b08", accent: "#ff6a1a", bug: "#ff2e63", warn: "#ffd23f", info: "#ffa3a3" },
  { id: "toxic", name: "Toxic", bg: "#070a02", surface: "#111705", accent: "#d4ff00", bug: "#ff00a8", warn: "#ff9f1c", info: "#00ffe1" },
  { id: "ocean", name: "Deep Ocean", bg: "#021014", surface: "#061d24", accent: "#00e0c6", bug: "#ff6b6b", warn: "#ffd166", info: "#4cc9f0" },
  { id: "sakura", name: "Sakura Night", bg: "#13070d", surface: "#210d17", accent: "#ff8fc7", bug: "#ff3d5a", warn: "#ffd59e", info: "#a0e7ff" },
  { id: "gold", name: "Midnight Gold", bg: "#0a0805", surface: "#16120a", accent: "#ffc83d", bug: "#ff4d4d", warn: "#ff8a3d", info: "#7fd8ff" },
  { id: "crimson", name: "Crimson", bg: "#100406", surface: "#1d080c", accent: "#ff1f4b", bug: "#ffb703", warn: "#fb8500", info: "#8ecae6" },
  { id: "aurora", name: "Aurora", bg: "#030d12", surface: "#08191f", accent: "#5effa8", bug: "#ff5ca8", warn: "#f9f871", info: "#a67bff" },
  { id: "cyberpunk", name: "Cyberpunk", bg: "#0d0d02", surface: "#1a1a05", accent: "#fcee0a", bug: "#ff003c", warn: "#ff7b00", info: "#00f0ff" },
  { id: "arctic", name: "Arctic", bg: "#06101a", surface: "#0c1b2a", accent: "#7df9ff", bug: "#ff6f91", warn: "#ffe29a", info: "#c3b5ff" },
  { id: "lava", name: "Lava Lamp", bg: "#14040f", surface: "#22091a", accent: "#ff4fd8", bug: "#ff7a00", warn: "#ffe14d", info: "#7a5cff" },
  { id: "emerald", name: "Emerald", bg: "#02100b", surface: "#071c14", accent: "#10f5a0", bug: "#ff4d79", warn: "#f7c948", info: "#64b5ff" },
  { id: "galaxy", name: "Galaxy", bg: "#05040f", surface: "#0e0b22", accent: "#7b61ff", bug: "#ff3e9d", warn: "#ffbe3d", info: "#3dfcff" },
  { id: "tangerine", name: "Tangerine", bg: "#0f0803", surface: "#1c1007", accent: "#ff9f1a", bug: "#ff2d55", warn: "#ffe066", info: "#42e2b8" },
  { id: "volt", name: "Electric Volt", bg: "#02060f", surface: "#081022", accent: "#00b3ff", bug: "#ff1f8e", warn: "#c6ff00", info: "#9d4dff" },
  { id: "rose", name: "Rose Quartz", bg: "#0f0709", surface: "#1c0e12", accent: "#ff7eb3", bug: "#ff3b30", warn: "#ffcc80", info: "#80d8ff" },
  { id: "mint", name: "Mint Chip", bg: "#04100d", surface: "#0a1d18", accent: "#7dffcf", bug: "#ff5d73", warn: "#ffd56b", info: "#8fb8ff" },
  { id: "mono", name: "Graphite", bg: "#0a0a0a", surface: "#141414", accent: "#ffffff", bug: "#ff4545", warn: "#ffb545", info: "#9ad1ff", text: "#ededed" },
  { id: "paper", name: "Paper Light", bg: "#f6f4ee", surface: "#ffffff", accent: "#1a56ff", bug: "#e0244a", warn: "#c77700", info: "#0089a8", text: "#14161a", light: true },
  { id: "sky", name: "Sky Light", bg: "#eef5ff", surface: "#ffffff", accent: "#0066ff", bug: "#e5004f", warn: "#d97706", info: "#7c3aed", text: "#0b1a33", light: true },
  { id: "peach", name: "Peach Light", bg: "#fff3ec", surface: "#ffffff", accent: "#ff5a1f", bug: "#d6004c", warn: "#b45309", info: "#0e7490", text: "#2a120a", light: true },
  { id: "lilac", name: "Lilac Light", bg: "#f5f0ff", surface: "#ffffff", accent: "#7c3aed", bug: "#e11d48", warn: "#c2410c", info: "#0284c7", text: "#1c1033", light: true },
  { id: "white", name: "Pure White", bg: "#ffffff", surface: "#f7f7f8", accent: "#111827", bug: "#e11d48", warn: "#d97706", info: "#2563eb", text: "#0a0a0a", light: true },
  { id: "snow", name: "Snow Blue", bg: "#fbfdff", surface: "#ffffff", accent: "#2563eb", bug: "#dc2626", warn: "#ca8a04", info: "#0891b2", text: "#0f172a", light: true },
  { id: "cream", name: "Cream", bg: "#fdf8ef", surface: "#fffdf8", accent: "#b45309", bug: "#be123c", warn: "#a16207", info: "#0f766e", text: "#271c0e", light: true },
  { id: "mintlight", name: "Mint Light", bg: "#effcf6", surface: "#ffffff", accent: "#059669", bug: "#e11d48", warn: "#b45309", info: "#0284c7", text: "#06281c", light: true },
  { id: "lemon", name: "Lemon Light", bg: "#fffde8", surface: "#ffffff", accent: "#ca8a04", bug: "#dc2626", warn: "#ea580c", info: "#4f46e5", text: "#2a2405", light: true },
  { id: "corallight", name: "Coral Light", bg: "#fff1f0", surface: "#ffffff", accent: "#f43f5e", bug: "#b91c1c", warn: "#c2410c", info: "#0369a1", text: "#2b0a0e", light: true },
  { id: "sage", name: "Sage Light", bg: "#f1f5ee", surface: "#fbfdf9", accent: "#4d7c0f", bug: "#c2410c", warn: "#a16207", info: "#0e7490", text: "#1a2412", light: true },
  { id: "sand", name: "Desert Sand", bg: "#f7efe3", surface: "#fffaf2", accent: "#c2410c", bug: "#9f1239", warn: "#a16207", info: "#1d4ed8", text: "#2a1d10", light: true },
  { id: "blush", name: "Blush", bg: "#fdf2f8", surface: "#ffffff", accent: "#db2777", bug: "#b91c1c", warn: "#c2410c", info: "#7c3aed", text: "#2d0a1f", light: true },
  { id: "icewhite", name: "Ice White", bg: "#f0fbff", surface: "#ffffff", accent: "#0891b2", bug: "#e11d48", warn: "#d97706", info: "#6d28d9", text: "#062330", light: true },
  { id: "aqualight", name: "Aqua Light", bg: "#ecfeff", surface: "#ffffff", accent: "#0d9488", bug: "#db2777", warn: "#ca8a04", info: "#2563eb", text: "#042f2e", light: true },
  { id: "teal", name: "Teal Abyss", bg: "#021212", surface: "#062222", accent: "#14f1d9", bug: "#ff4d8d", warn: "#ffd04d", info: "#7aa2ff" },
  { id: "amber", name: "Amber Night", bg: "#0d0802", surface: "#1a1105", accent: "#ffb000", bug: "#ff3864", warn: "#ff7a00", info: "#5ce1e6" },
  { id: "royal", name: "Royal Purple", bg: "#0a0414", surface: "#170a2b", accent: "#9b5cff", bug: "#ff4f79", warn: "#ffc857", info: "#5cc8ff" },
  { id: "neonpink", name: "Neon Pink", bg: "#100410", surface: "#200a20", accent: "#ff3cac", bug: "#ffea00", warn: "#ff8c00", info: "#2bd2ff" },
  { id: "forest", name: "Forest", bg: "#040b05", surface: "#0b170c", accent: "#4ade80", bug: "#f87171", warn: "#facc15", info: "#38bdf8" },
  { id: "navy", name: "Navy Command", bg: "#030817", surface: "#09142c", accent: "#5b9dff", bug: "#ff5c7a", warn: "#ffc65c", info: "#4df0d0" },
  { id: "ruby", name: "Ruby", bg: "#0f0205", surface: "#1e060c", accent: "#ff1e56", bug: "#ffd000", warn: "#ff8a00", info: "#9ae6ff" },
  { id: "bronze", name: "Bronze", bg: "#0c0804", surface: "#19110a", accent: "#e3a35e", bug: "#ff5a5a", warn: "#ffd27a", info: "#7ec4cf" },
  { id: "plum", name: "Plum", bg: "#0e0410", surface: "#1d0a20", accent: "#e46cff", bug: "#ff5470", warn: "#ffd166", info: "#7df9ff" },
  { id: "indigo", name: "Indigo Storm", bg: "#05051a", surface: "#0d0d30", accent: "#6366f1", bug: "#f43f5e", warn: "#fbbf24", info: "#22d3ee" },
  { id: "turquoise", name: "Turquoise", bg: "#011013", surface: "#041f24", accent: "#1de9b6", bug: "#ff6e6e", warn: "#ffe57f", info: "#b388ff" },
  { id: "acid", name: "Acid Rave", bg: "#080010", surface: "#140022", accent: "#39ff14", bug: "#ff00e6", warn: "#fff200", info: "#00e5ff" },
  { id: "sunset", name: "Sunset", bg: "#120609", surface: "#220c12", accent: "#ff7849", bug: "#ff2d75", warn: "#ffd23f", info: "#a78bfa" },
];

const KEY = "argus.theme";

function hexLuma(hex: string): number {
  const n = parseInt(hex.slice(1), 16);
  return (0.299 * (n >> 16) + 0.587 * ((n >> 8) & 255) + 0.114 * (n & 255)) / 255;
}

/** Writes a palette onto the root as the design tokens every stylesheet already reads. */
export function applyTheme(theme: Theme) {
  const root = document.documentElement;
  const ink = theme.light ? "0 0 0" : "255 255 255";
  const text = theme.text ?? "#f4f4f6";
  const vars: Record<string, string> = {
    "--bg": theme.bg,
    "--surface": theme.surface,
    "--surface-2": `color-mix(in srgb, ${theme.surface}, ${theme.accent} ${theme.light ? 4 : 7}%)`,
    "--surface-3": `color-mix(in srgb, ${theme.surface}, ${theme.accent} ${theme.light ? 9 : 13}%)`,
    "--line": `rgb(${ink}/.1)`,
    "--line-strong": `rgb(${ink}/.2)`,
    "--text": text,
    "--text-2": `color-mix(in srgb, ${text} 78%, ${theme.bg})`,
    "--muted": `color-mix(in srgb, ${text} 55%, ${theme.bg})`,
    "--lime": theme.accent,
    "--coral": theme.bug,
    "--amber": theme.warn,
    "--cyan": theme.info,
    "--on-accent": hexLuma(theme.accent) > 0.55 ? "#0a0c08" : "#ffffff",
  };
  for (const [name, value] of Object.entries(vars)) root.style.setProperty(name, value);
  root.style.colorScheme = theme.light ? "light" : "dark";
  root.dataset.theme = theme.id;
  root.dataset.tone = theme.light ? "light" : "dark";
}

function initial(): Theme {
  try {
    const saved = window.localStorage.getItem(KEY);
    const found = THEMES.find((t) => t.id === saved);
    if (found) return found;
  } catch { /* storage blocked */ }
  return THEMES[0];
}

export const useTheme = create<{ theme: Theme; setTheme: (id: string, origin?: { x: number; y: number }) => void }>((set, get) => ({
  theme: initial(),
  setTheme: (id, origin) => {
    const to = THEMES.find((t) => t.id === id);
    const from = get().theme;
    if (!to || to.id === from.id) return;
    const swap = () => { applyTheme(to); set({ theme: to }); };
    playTransition(to, THEMES.indexOf(to), origin ?? { x: innerWidth / 2, y: innerHeight / 2 }, swap);
    try { window.localStorage.setItem(KEY, to.id); } catch { /* as above */ }
  },
}));

applyTheme(useTheme.getState().theme);
