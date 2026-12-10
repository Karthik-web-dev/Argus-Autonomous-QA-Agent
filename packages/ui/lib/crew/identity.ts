/** Who is holding a cursor: its name tag and colour, the same wherever the agent appears. */
export interface CrewMember {
  id: string;
  label: string;
  /** The role alone, where space is tight. */
  short: string;
  color: string;
  /** Text colour that stays readable on ``color``. */
  ink: string;
}

/** White or near-black, whichever contrasts more with the background (WCAG luminance). */
export function inkFor(hex: string): string {
  const channel = (offset: number) => {
    const value = parseInt(hex.slice(offset, offset + 2), 16) / 255;
    return value <= 0.03928 ? value / 12.92 : ((value + 0.055) / 1.055) ** 2.4;
  };
  const luminance = 0.2126 * channel(1) + 0.7152 * channel(3) + 0.0722 * channel(5);
  return 1.05 / (luminance + 0.05) >= (luminance + 0.05) / 0.057 ? "#ffffff" : "#141414";
}

function member(id: string, label: string, color: string): CrewMember {
  return { id, label, short: label.split(" · ")[0], color, ink: inkFor(color) };
}

export const EXPLORER = member("explorer", "Explorer · Alma", "#7c5cff");
export const GATE = member("gate", "Evidence Gate", "#a9b4c4");

/** Test workers in order. No lime or coral: those mean "passed" and "bug" in the interface. */
const TESTERS: readonly (readonly [string, string])[] = [
  ["Bruno", "#1c9be6"], ["Cleo", "#f2711c"], ["Dante", "#0e9aa7"], ["Elio", "#d14fe0"],
  ["Frida", "#f4b400"], ["Gael", "#4f6bff"], ["Hana", "#b07a4f"], ["Iker", "#2aa889"],
  ["Jade", "#9a7bd1"], ["Kira", "#5f8fb0"], ["Luca", "#c99a2e"],
];

/** Worker ids start at 0 and read "Tester 1", "Tester 2", ...; names repeat after eleven. */
export function testerMember(workerId: number | null | undefined): CrewMember {
  const index = Math.abs(workerId ?? 0);
  const [name, color] = TESTERS[index % TESTERS.length];
  return member(`tester-${index}`, `Tester ${index + 1} · ${name}`, color);
}

/**
 * The crew that puts the dashboard up, which is decoration. None shares a name with the
 * Explorer or the first five testers, so a name on a screencast is always a real agent.
 */
export const BUILDERS: readonly CrewMember[] = ([
  ["Gael", "#f4b400"], ["Hana", "#e5484d"], ["Iker", "#0e9aa7"], ["Jade", "#b83fd9"], ["Kira", "#f25c8a"],
  ["Luca", "#3d9a3f"], ["Mira", "#d97706"], ["Nero", "#9333ea"], ["Orla", "#0891b2"], ["Pax", "#dc2626"],
  ["Quinn", "#65a30d"], ["Rhea", "#c026d3"], ["Sage", "#059669"], ["Tova", "#ea580c"],
] as const).map(([name, color]) => member(`builder-${name.toLowerCase()}`, name, color));

/** The holder of a live action cue, which names its agent but not its worker. */
export function actionMember(agent: string | undefined): CrewMember {
  if (agent === "gate") return GATE;
  if (agent === "tester") return { ...testerMember(0), label: "Tester" };
  return EXPLORER;
}
