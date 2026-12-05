import { useEffect, useState } from "react";
import { ReportCard } from "@/components/report-card";
import { argusApiUrl } from "@/lib/api";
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

type LoadState = { status: "loading" } | { status: "error"; message: string } | { status: "ready"; data: RunReports };

function apiHeaders(): Headers {
  const headers = new Headers();
  const token = import.meta.env.VITE_ARGUS_API_TOKEN;
  if (token) headers.set("Authorization", `Bearer ${token}`);
  return headers;
}

function useRunReports(runId: string, live: boolean): LoadState {
  const [state, setState] = useState<LoadState>(live ? { status: "loading" } : { status: "ready", data: fixtureReports });
  useEffect(() => {
    if (!live) {
      setState({ status: "ready", data: fixtureReports });
      return;
    }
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
  }, [runId, live]);
  return state;
}

export function ReportsPanel({ runId, live = false }: PanelProps) {
  const state = useRunReports(runId, live);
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
