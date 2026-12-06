/** The four cursor colours, in the order of the names below. */
const COLORS = ["#e4559b", "#7b5cff", "#1d9bf0", "#10a37f"] as const;
/** Alma is the Explorer; test workers take the rest in order (W1 = Bruno, ...). */
const NAMES = ["Alma", "Bruno", "Cleo", "Dante", "Elio", "Frida", "Gael", "Hana",
               "Iker", "Jade", "Kira", "Luca", "Mira", "Nero", "Orla", "Pax"] as const;

export const EXPLORER_CURSOR = { color: COLORS[0], label: `${NAMES[0]} [Explorer]` } as const;

/** Worker ids start at 0; their tags read W1, W2, ... After 15 workers the names repeat. */
export function workerCursor(workerId: number | null | undefined): { color: string; label: string } {
  const index = Math.abs(workerId ?? 0);
  const slot = 1 + (index % (NAMES.length - 1));
  return { color: COLORS[slot % COLORS.length], label: `${NAMES[slot]} [W${index + 1}]` };
}

/**
 * An agent's pointer: a coloured arrow with a name tag beside it. The arrow's tip is at
 * (10, 10) of its 32px box, so callers offset the box by -10px, -10px to put the tip on
 * the point being acted on.
 */
export function AgentCursor({ color, label }: { color: string; label?: string }) {
  return (
    <>
      <svg className="agent-cursor" viewBox="0 0 32 32" width="32" height="32" aria-hidden="true">
        <path d="M10 10 L22.5 14.6 L16.6 16.6 L14.6 22.5 Z" fill={color} stroke={color} strokeWidth="1.2"
              strokeLinejoin="round" />
      </svg>
      {label && <span className="agent-cursor-label" style={{ background: color }}>{label}</span>}
    </>
  );
}
