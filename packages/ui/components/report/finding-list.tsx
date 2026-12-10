import { findingLabel, type RunFinding } from "@/lib/run-model";

/** Findings with their severity and verdict; selectable when ``onSelect`` is given. */
export function FindingList({ findings, runEnded, empty = "Findings appear here as tests finish.", selectedId, onSelect }: {
  findings: RunFinding[];
  runEnded: boolean;
  empty?: string;
  selectedId?: string;
  onSelect?: (id: string) => void;
}) {
  if (!findings.length) return <p className="panel-empty">{empty}</p>;
  return (
    <ul className="finding-list">
      {findings.map((finding) => {
        const body = (
          <>
            <span className={`severity ${finding.severity.toLowerCase()}`}>{finding.severity}</span>
            <span><strong>{finding.title}</strong><small data-status={finding.status}>{findingLabel(finding.status, runEnded)}</small></span>
          </>
        );
        return (
          <li key={finding.id}>
            {onSelect
              ? <button type="button" aria-pressed={finding.id === selectedId} onClick={() => onSelect(finding.id)}>{body}</button>
              : <div>{body}</div>}
          </li>
        );
      })}
    </ul>
  );
}
