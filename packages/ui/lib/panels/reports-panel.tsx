import { ReportCard } from "@/components/report-card";
import type { BugReport, GateResult, VerificationResult } from "@/lib/generated/contracts";
import bugReportsJson from "../../../../fixtures/bug_reports.json";
import gateResultsJson from "../../../../fixtures/gate_results.json";
import verificationResultsJson from "../../../../fixtures/verification_results.json";
import { registerPanel, type PanelProps } from "./registry";

// Fixture reports; a live run would read the same shapes from the API instead.
const reports = bugReportsJson as unknown as BugReport[];
const gateByFinding = new Map((gateResultsJson as unknown as GateResult[]).map((gate) => [gate.finding_id, gate]));
const verificationByFinding = new Map(
  (verificationResultsJson as unknown as VerificationResult[]).map((result) => [result.finding_id, result]),
);

export function ReportsPanel({ runId }: PanelProps) {
  return (
    <section className="reports-panel" aria-label="Bug reports">
      <header>
        <div><p className="eyebrow">EVIDENCE-BACKED</p><h2>Bug reports</h2><small>{runId}</small></div>
        <span>{reports.length} reports</span>
      </header>
      {reports.map((report) => {
        const findingId = report.evidence.finding_id ?? "";
        return (
          <ReportCard
            key={report.id}
            report={report}
            gate={gateByFinding.get(findingId)}
            verification={verificationByFinding.get(findingId)}
          />
        );
      })}
    </section>
  );
}

registerPanel({ id: "reports", title: "Bug reports", component: ReportsPanel });
