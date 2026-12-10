import { useId, useRef, useState, type KeyboardEvent } from "react";
import type { BugReport, GateResult, VerificationResult } from "@/lib/generated/contracts";
import { formatStep, reportToMarkdown } from "@/lib/report-markdown";
import { ReplayPlayer } from "@/components/replay-player";
import { argusApiUrl } from "@/lib/api";
import { savedArtifacts, type ArtifactRef } from "@/lib/artifacts";
import type { TargetStep } from "@/lib/crew/targets";
import "./report-card.css";

type Tone = "green" | "orange" | "grey" | "neutral";
type CardState = "verified" | "pending" | "rejected";
type TabId = "replay" | "screenshots" | "network" | "console" | "trace";

export interface ReportCardProps {
  report: BugReport;
  /** Evidence gate result for this report's finding, if the gate has run. */
  gate?: GateResult | null;
  /** Red Team verdict for this report's finding, if a review has run. */
  verification?: VerificationResult | null;
  /** The run's saved files, so evidence can link to them; without it paths are shown as text. */
  artifacts?: ArtifactRef[];
  /** Each case's steps and their targets, framed in the replay. */
  targets?: Map<string, TargetStep[]>;
  /** The run this report belongs to; enables the "Watch it happen" replay tab (C-08). */
  runId?: string;
}

const gateChip: Record<GateResult["verdict"], { label: string; tone: Tone }> = {
  ACCEPTED: { label: "Gate: accepted", tone: "green" },
  FLAKY: { label: "Gate: flaky", tone: "orange" },
  REJECTED: { label: "Gate: rejected", tone: "grey" },
};

const redTeamChip: Record<VerificationResult["verdict"], { label: string; tone: Tone }> = {
  CONFIRMED: { label: "Red Team: confirmed", tone: "green" },
  INCONCLUSIVE: { label: "Red Team: inconclusive", tone: "orange" },
  REFUTED: { label: "Red Team: refuted", tone: "grey" },
  SKIPPED: { label: "Red Team: not needed", tone: "neutral" },
};

/** grey = rejected, green = verified, orange = pending (same rules as the findings feed). */
export function reportState(gate?: GateResult | null, verification?: VerificationResult | null): CardState {
  if (gate?.verdict === "REJECTED" || verification?.verdict === "REFUTED") return "rejected";
  if (verification?.verdict === "CONFIRMED") return "verified";
  // Deterministic evidence (a 500, a console error) that the gate reproduced is verified as is.
  if (verification?.verdict === "SKIPPED" && gate?.verdict === "ACCEPTED") return "verified";
  return "pending";
}

/** The badge follows the replay data: 5/5 is green, partial is orange, none is grey. */
export function reproBadge(successes: number, attempts: number): { label: string; tone: Tone } {
  if (attempts <= 0) return { label: "Not yet replayed in fresh contexts", tone: "neutral" };
  const label = `Reproduced ${successes}/${attempts} in fresh contexts`;
  if (successes >= attempts) return { label, tone: "green" };
  if (successes <= 0) return { label, tone: "grey" };
  return { label, tone: "orange" };
}

export function ReportCard({ report, gate, verification, artifacts = [], targets, runId }: ReportCardProps) {
  const evidence = report.evidence;
  const state = reportState(gate, verification);
  const badge = reproBadge(evidence.reproduction?.successes ?? 0, evidence.reproduction?.attempts ?? 0);
  const gateView = gate ? gateChip[gate.verdict] : { label: "Awaiting gate", tone: "neutral" as Tone };
  const redTeamView = verification ? redTeamChip[verification.verdict] : { label: "Red Team: pending", tone: "neutral" as Tone };
  const steps = report.steps ?? [];
  const reproLink = report.playwright_repro_path ? savedArtifacts([report.playwright_repro_path], artifacts)[0] : undefined;

  const [copyState, setCopyState] = useState<"idle" | "copied" | "failed">("idle");
  async function copyMarkdown() {
    try {
      await navigator.clipboard.writeText(reportToMarkdown(report));
      setCopyState("copied");
    } catch {
      setCopyState("failed");
    }
    window.setTimeout(() => setCopyState("idle"), 2000);
  }

  return (
    <article className={`report-card ${state}`} aria-label={`Bug report ${report.id}: ${report.title}`}>
      <header className="report-card-head">
        <div className="report-card-title">
          <span className={`report-severity ${report.severity.toLowerCase()}`}>{report.severity}</span>
          <div>
            <h3>{report.title}</h3>
            <small>{report.id} · {report.category.replaceAll("_", " ")}</small>
          </div>
        </div>
        <button type="button" className="report-copy" onClick={() => void copyMarkdown()}>
          {copyState === "copied" ? "Copied ✓" : copyState === "failed" ? "Copy failed" : "Copy as Markdown"}
        </button>
      </header>

      <div className="report-chips" aria-label="Verification status">
        <span className={`report-chip ${badge.tone}`}>{badge.label}</span>
        <span className={`report-chip ${gateView.tone}`}>{gateView.label}</span>
        <span className={`report-chip ${redTeamView.tone}`}>{redTeamView.label}</span>
      </div>
      {verification?.reason ? <p className="report-reason">{verification.reason}</p> : null}

      <EvidenceTabs report={report} runId={runId} artifacts={artifacts} targets={targets} />

      <section aria-label="Steps to reproduce">
        <h4>Steps to reproduce</h4>
        {steps.length ? (
          <ol className="report-steps">{steps.map((step, index) => <li key={index}>{formatStep(step)}</li>)}</ol>
        ) : <p className="report-empty">No reproduction steps captured.</p>}
      </section>

      <div className="report-expected-actual">
        <section aria-label="Expected behaviour"><h4>Expected</h4><p>{report.expected}</p></section>
        <section aria-label="Actual behaviour"><h4>Actual</h4><p>{report.actual}</p></section>
      </div>

      {report.playwright_repro_path ? (
        <p className="report-repro">
          <span>Repro test</span>
          {reproLink ? <a href={`${argusApiUrl}${reproLink.url}`} target="_blank" rel="noreferrer">{report.playwright_repro_path}</a> : <code>{report.playwright_repro_path}</code>}
          <small>Run <code>argus verify {report.id} --url &lt;target&gt;</code> to re-run it.</small>
        </p>
      ) : null}
    </article>
  );
}

/** "replays/playbook-security-sql-injection-element-e079644dce.json.gz" -> "Security sql injection". */
function replayLabel(path: string): string {
  const name = (path.split("/").pop() ?? path).replace(/\.json(\.gz)?$/, "")
    .replace(/^playbook-/, "").replace(/-element-[0-9a-f]+$/, "").replace(/-/g, " ");
  return name.charAt(0).toUpperCase() + name.slice(1);
}

function EvidenceTabs({ report, runId, artifacts, targets }: { report: BugReport; runId?: string; artifacts: ArtifactRef[]; targets?: Map<string, TargetStep[]> }) {
  const evidence = report.evidence;
  const screenshots = (evidence.screenshots ?? []).filter((path) => !path.endsWith("-element.png"));
  const images = savedArtifacts(screenshots, artifacts);
  const network = evidence.network ?? [];
  const consoleEvents = evidence.console ?? [];
  const traceFiles = [evidence.trace_path, evidence.video_path].filter((path): path is string => Boolean(path));
  const replayRef = runId ? report.replay_ref ?? null : null;
  const replays = replayRef ? [replayRef, ...(report.also_seen ?? [])] : [];
  const [replayIndex, setReplayIndex] = useState(0);
  const shownReplay = replays[replayIndex] ?? replayRef;
  const tabs: Array<{ id: TabId; label: string; count: number }> = [
    ...(replayRef ? [{ id: "replay" as const, label: "Watch it happen", count: 1 }] : []),
    { id: "screenshots", label: "Screenshots", count: screenshots.length },
    { id: "network", label: "Network", count: network.length },
    { id: "console", label: "Console", count: consoleEvents.length },
    { id: "trace", label: "Trace", count: traceFiles.length },
  ];
  const [active, setActive] = useState<TabId>(tabs.find((tab) => tab.count > 0)?.id ?? "screenshots");
  const uid = useId();
  const refs = useRef<Record<string, HTMLButtonElement | null>>({});

  function onKeyDown(event: KeyboardEvent<HTMLButtonElement>, index: number) {
    const move = event.key === "ArrowRight" ? 1 : event.key === "ArrowLeft" ? -1 : 0;
    if (event.key === "Home" || event.key === "End" || move) {
      event.preventDefault();
      const next = event.key === "Home" ? 0 : event.key === "End" ? tabs.length - 1 : (index + move + tabs.length) % tabs.length;
      setActive(tabs[next].id);
      refs.current[tabs[next].id]?.focus();
    }
  }

  return (
    <section className="report-evidence" aria-label="Evidence">
      <div role="tablist" aria-label="Evidence" className="report-tabs">
        {tabs.map((tab, index) => (
          <button
            key={tab.id}
            ref={(node) => { refs.current[tab.id] = node; }}
            type="button"
            role="tab"
            id={`${uid}-tab-${tab.id}`}
            aria-selected={active === tab.id}
            aria-controls={`${uid}-panel-${tab.id}`}
            tabIndex={active === tab.id ? 0 : -1}
            onClick={() => setActive(tab.id)}
            onKeyDown={(event) => onKeyDown(event, index)}
          >
            {tab.label} {tab.id === "replay" ? <span aria-hidden="true">▶</span> : <span>{tab.count}</span>}
          </button>
        ))}
      </div>
      <div role="tabpanel" id={`${uid}-panel-${active}`} aria-labelledby={`${uid}-tab-${active}`} className="report-tab-panel" tabIndex={0}>
        {active === "replay" && shownReplay && runId && (
          <>
            {replays.length > 1 ? (
              <div className="report-replay-picker" role="group" aria-label="Tests that hit this bug">
                {replays.map((ref, index) => (
                  <button key={ref.path} type="button" aria-pressed={index === replayIndex}
                    onClick={() => setReplayIndex(index)}>
                    {replayLabel(ref.path)}
                  </button>
                ))}
              </div>
            ) : null}
            <ReplayPlayer key={shownReplay.path} runId={runId} path={shownReplay.path} startAtMs={shownReplay.offset_ms} targets={targets} />
          </>
        )}
        {active === "screenshots" && (images.length
          ? <ul className="report-shots">{images.map((image, index) => (
              <li key={image.path}><a href={`${argusApiUrl}${image.url}`} target="_blank" rel="noreferrer"><img src={`${argusApiUrl}${image.url}`} alt={`The page at step ${index + 1}`} loading="lazy" /></a></li>
            ))}</ul>
          : screenshots.length
          ? <ul className="report-files">{screenshots.map((path) => <li key={path}><code>{path}</code></li>)}</ul>
          : <p className="report-empty">No screenshots captured.</p>)}
        {active === "network" && (network.length
          ? <ul className="report-network">{network.map((event, index) => (
              <li key={index} className={event.failed || (event.status ?? 0) >= 400 ? "bad" : ""}>
                <code>{event.method ?? "GET"}</code>
                <span>{event.url}</span>
                <b>{event.status || "no response"}</b>
              </li>
            ))}</ul>
          : <p className="report-empty">No network requests recorded.</p>)}
        {active === "console" && (consoleEvents.length
          ? <ul className="report-console">{consoleEvents.map((event, index) => (
              <li key={index} className={event.level}><b>{event.level}</b><span>{event.message}</span></li>
            ))}</ul>
          : <p className="report-empty">No console output recorded.</p>)}
        {active === "trace" && (traceFiles.length
          ? <>
              <ul className="report-files">{traceFiles.map((path) => {
                const file = savedArtifacts([path], artifacts)[0];
                return <li key={path}>{file ? <a href={`${argusApiUrl}${file.url}`}>Download {path.split(/[\\/]/).pop()}</a> : <code>{path}</code>}</li>;
              })}</ul>
              {evidence.trace_path ? <p className="report-hint">Open it with <code>npx playwright show-trace trace.zip</code></p> : null}
            </>
          : <p className="report-empty">No trace recorded.</p>)}
      </div>
    </section>
  );
}
