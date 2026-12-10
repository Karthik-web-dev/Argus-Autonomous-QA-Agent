import { useMemo } from "react";
import type { RunEvent } from "@/lib/generated/contracts";
import { runStatus } from "@/lib/run-progress";

/** What happens in the phases whose agents don't explain single actions. */
const PHASE_DETAIL: Record<string, string> = {
  "Reproducing findings": "Repeating each finding in fresh browsers",
  "Red Team review": "A second model questions the findings",
  "Writing reports": "Grouping duplicates and filing the bugs",
};

/** One line under the browsers: the phase, what is happening now, and the counts that matter. */
export function LiveStatus({ events, doing, onFindings }: { events: RunEvent[]; doing: string | undefined; onFindings: () => void }) {
  const status = useMemo(() => runStatus(events), [events]);
  return (
    <section className="panel live-status" data-crew-unit aria-label="Run status">
      <strong>{status.phase}</strong>
      <p data-crew-skip>{PHASE_DETAIL[status.phase] ?? doing ?? "The agent explains each action here."}</p>
      <ul data-crew-skip>
        {status.counts.map((count) => (
          <li key={count.label}>
            {count.label === "findings"
              ? <button type="button" onClick={onFindings} title="Go to the findings"><b>{count.value}</b> {count.label}</button>
              : <span><b>{count.value}</b> {count.label}</span>}
          </li>
        ))}
      </ul>
    </section>
  );
}
