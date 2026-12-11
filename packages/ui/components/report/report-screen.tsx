import { useMemo, useState } from "react";
import { FindingList } from "@/components/report/finding-list";
import { ModelUsagePanel } from "@/components/model-usage-strip";
import { ReportCard } from "@/components/report-card";
import { PillTabs } from "@/components/ui/pill-tabs";
import { targetsByCase } from "@/lib/crew/targets";
import { CoveragePanel } from "@/lib/panels/coverage-panel";
import { useRunReports } from "@/lib/panels/reports-panel";
import { TestsPanelContainer } from "@/lib/panels/tests-panel";
import { coveragePercent, hostName, isFinished, specText, type RunFinding, type RunSummary } from "@/lib/run-model";
import { formatDuration } from "@/lib/run-progress";
import type { RunSession } from "@/lib/use-run-session";

const DETAILS = [{ id: "tests", label: "Tests" }, { id: "coverage", label: "Coverage" }] as const;

/** A run's results: the bugs and their evidence first, then the tests and coverage behind them. */
export function ReportScreen({ session, run, elapsed }: { session: RunSession; run: RunSummary; elapsed: number | null }) {
  const { detail, findings, status, stream } = session;
  const finished = isFinished(status);
  const reports = useRunReports(run.run_id, session.reportsReady);
  const targets = useMemo(() => targetsByCase(stream.events), [stream.events]);
  const [selectedId, setSelectedId] = useState<string>();
  const [tab, setTab] = useState<(typeof DETAILS)[number]["id"]>("tests");
  // Looked up each time: a filed report replaces the streamed finding, with a new id.
  const selected = findings.find((finding) => finding.id === selectedId) ?? findings[0];
  const data = reports.status === "ready" ? reports.data : null;
  const report = data?.reports.find((item) => item.id === selected?.id);
  const results = detail?.summary?.test_results ?? [];
  const coverage = coveragePercent(detail);
  const recorded = (detail ?? run).recorded;
  const empty = status === "completed" ? "No bugs found in this run." : finished ? "Nothing was found before the run ended." : undefined;

  return (
    <div className="report">
      <header className="screen-head" data-crew-unit>
        <div><h1>{hostName(run.target_url)}</h1><p className="report-spec">{specText(run.spec)}</p></div>
      </header>
      {status === "failed" && <div className="notice error" role="alert"><p><strong>This run failed.</strong> {detail?.error ?? stream.error ?? "The API gave no reason."}</p></div>}
      {status === "cancelled" && <div className="notice"><p><strong>This run was stopped.</strong> The results below cover only what finished before that.</p></div>}

      {recorded && (
        <div className="notice"><p><strong>Recorded model responses</strong> from {new Date(recorded.recorded_at).toLocaleDateString([], { dateStyle: "medium" })}. The browser tests ran live.
          {recorded.missing.length > 0 && ` ${recorded.missing.length} model ${recorded.missing.length === 1 ? "answer was" : "answers were"} not in the recording.`}</p></div>
      )}

      <dl className="metrics" data-crew-unit>
        <div><dt>{detail?.summary?.bugs_found?.length ? "Bugs reported" : "Findings"}</dt><dd data-tone={findings.length ? "coral" : undefined}>{findings.length}</dd></div>
        <div><dt>Tests passed</dt><dd>{results.length ? `${results.filter((item) => item.verdict === "PASS").length}/${results.length}` : "–"}</dd></div>
        <div><dt>Coverage</dt><dd>{coverage === null ? "–" : `${coverage}%`}</dd></div>
        <div><dt>Run time</dt><dd>{elapsed === null ? "–" : formatDuration(elapsed)}</dd></div>
      </dl>

      <div className="report-grid">
        <section className="panel report-findings" data-crew-unit aria-label="Findings">
          <header className="panel-head"><h2>{detail?.summary?.bugs_found?.length ? "Bugs" : "Findings"}</h2><small>{findings.length}</small></header>
          <FindingList findings={findings} runEnded={finished} empty={empty} selectedId={selected?.id} onSelect={setSelectedId} />
        </section>
        <div className="report-evidence-column" data-crew-unit>
          {report && data ? (
            <ReportCard key={report.id} report={report} runId={run.run_id} artifacts={detail?.artifacts ?? []} targets={targets}
              gate={data.gates.find((item) => item.finding_id === report.evidence.finding_id)}
              verification={data.verifications.find((item) => item.finding_id === report.evidence.finding_id)} />
          ) : selected && reports.status === "error" ? <p className="panel panel-empty" role="alert">{reports.message}</p>
            : selected?.filed ? <p className="panel panel-empty">Loading the evidence…</p>
              : selected ? <UnfiledFinding finding={selected} runEnded={finished} />
                : <p className="panel panel-empty">{finished ? "There is no evidence to show." : "Evidence appears here once the run finds something."}</p>}
        </div>
      </div>

      <section className="report-details" aria-label="Run details">
        <div data-crew-unit><PillTabs tabs={DETAILS} active={tab} onChange={setTab} label="Run details" idBase="details" /></div>
        <div id="details-panel" data-crew-unit role="tabpanel" aria-labelledby={`details-${tab}`}>
          {tab === "tests" ? <TestsPanelContainer runId={run.run_id} live /> : <CoveragePanel runId={run.run_id} live />}
        </div>
      </section>
      <ModelUsagePanel events={stream.events} recorded={Boolean(recorded)} />
    </div>
  );
}

/** A finding the Reporter has not filed: what was expected and what happened, without files. */
function UnfiledFinding({ finding, runEnded }: { finding: RunFinding; runEnded: boolean }) {
  return (
    <article className="panel unfiled">
      <h2>{finding.title}</h2>
      <p>{finding.status === "rejected" ? "The Evidence Gate could not reproduce this, so it was not reported."
        : runEnded ? "The run ended before this was verified." : "Waiting for the Evidence Gate to reproduce this in a fresh browser."}</p>
      <dl><dt>Expected</dt><dd>{finding.expected || "–"}</dd><dt>Actual</dt><dd>{finding.actual}</dd></dl>
      {finding.steps.length > 0 && <><h3>Steps</h3><ol>{finding.steps.map((step, index) => <li key={index}>{step}</li>)}</ol></>}
    </article>
  );
}
