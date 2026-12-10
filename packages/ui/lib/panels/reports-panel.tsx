import { useEffect, useState } from "react";
import { ReportCard } from "@/components/report-card";
import { apiHeaders, argusApiUrl } from "@/lib/api";
import type { BugReport, GateResult, VerificationResult } from "@/lib/generated/contracts";
import bugReportsJson from "../../../../fixtures/bug_reports.json";
import gateResultsJson from "../../../../fixtures/gate_results.json";
import verificationResultsJson from "../../../../fixtures/verification_results.json";
import { registerPanel, type PanelProps } from "./registry";

interface RunReports {
  reports: BugReport[];
  gates: GateResult[];
  verifications: VerificationResult[];
}

const fixtureReports: RunReports = {
  reports: bugReportsJson as unknown as BugReport[],
  gates: gateResultsJson as unknown as GateResult[],
  verifications: verificationResultsJson as unknown as VerificationResult[],
};

export type ReportsState = { status: "loading" } | { status: "error"; message: string } | { status: "ready"; data: RunReports };

/** A run's filed reports, fetched once ``filed``. */
export function useRunReports(runId: string, filed: boolean): ReportsState {
  const [state, setState] = useState<ReportsState>({ status: "loading" });
  useEffect(() => {
    if (!filed) return;
    const controller = new AbortController();
    setState({ status: "loading" });
    fetch(`${argusApiUrl}/runs/${encodeURIComponent(runId)}/reports`, { headers: apiHeaders(), signal: controller.signal })
      .then(async (response) => {
        if (response.status === 409) throw new Error("Reports appear here once the run finishes.");
        if (!response.ok) throw new Error(`Could not load reports (HTTP ${response.status}).`);
        setState({ status: "ready", data: (await response.json()) as RunReports });
      })
      .catch((error: unknown) => {
        if (controller.signal.aborted) return;
        setState({ status: "error", message: error instanceof Error ? error.message : "Could not load reports." });
      });
    return () => controller.abort();
  }, [runId, filed]);
  return state;
}

export function ReportsPanel({ runId, live = false }: PanelProps) {
  const fetched = useRunReports(runId, live);
  const state: ReportsState = live ? fetched : { status: "ready", data: fixtureReports };
  const data = state.status === "ready" ? state.data : null;
  const gateByFinding = new Map((data?.gates ?? []).map((gate) => [gate.finding_id, gate]));
  const verificationByFinding = new Map((data?.verifications ?? []).map((result) => [result.finding_id, result]));
  return (
    <section className="reports-panel" aria-label="Bug reports">
      <header>
        <div><p className="eyebrow">EVIDENCE-BACKED</p><h2>Bug reports</h2><small>{runId}</small></div>
        <span>{data ? `${data.reports.length} reports` : ""}</span>
      </header>
      {state.status === "loading" && <p className="muted">Loading reports…</p>}
      {state.status === "error" && <p className="muted">{state.message}</p>}
      {data && data.reports.length === 0 && <p className="muted">No bugs passed the evidence gate in this run.</p>}
      {data?.reports.map((report) => {
        const findingId = report.evidence.finding_id ?? "";
        return (
          <ReportCard
            key={report.id}
            report={report}
            gate={gateByFinding.get(findingId)}
            verification={verificationByFinding.get(findingId)}
            runId={live ? runId : undefined}
          />
        );
      })}
    </section>
  );
}

registerPanel({ id: "reports", title: "Bug reports", component: ReportsPanel });
