import { useEffect, useId, useMemo, useRef, useState, type MouseEvent } from "react";
import { argusApiUrl } from "@/lib/api";
import { savedArtifacts } from "@/lib/artifacts";
import type {
  BugReport,
  Evidence,
  RunEvent,
  TestCase,
  TestResult,
} from "@/lib/generated/contracts";
import { formatStep } from "@/lib/report-markdown";
import { visibleRunEvents } from "@/lib/run-event-summary";
import "./tests-panel.css";

export type TestStatus = TestResult["verdict"] | "PENDING";
export type VerdictFilter = "ALL" | TestStatus;

/** The API's explanation of a result: each step's outcome, and problems that did not decide it. */
export interface ExplainedResult extends TestResult {
  checks?: { status: "pass" | "fail" | "unsure" | "skipped"; text: string }[];
  also_noticed?: string[];
}

const CHECK_LABEL = { pass: "Worked", fail: "Failed", unsure: "Unclear", skipped: "Not run" } as const;

export interface RunArtifactRef {
  path: string;
  url: string;
}

export interface TestRowData {
  id: string;
  journey: string;
  description: string;
  category: NonNullable<TestCase["category"]>;
  source: TestCase["source"] | null;
  verdict: TestStatus;
  durationMs: number | null;
  evidence: Evidence | null;
  bug: BugReport | null;
  filePath: string;
  fileUrl: string | null;
  expected: string;
  actual: string;
  evidenceCount: number;
  checks: NonNullable<ExplainedResult["checks"]>;
  alsoNoticed: string[];
}

export interface TestsPanelState {
  rows: TestRowData[];
  counts: Record<VerdictFilter, number>;
  runCompleted: boolean;
}

export interface TestsPanelProps {
  runId: string;
  live?: boolean;
  testCases?: TestCase[];
  testResults?: ExplainedResult[];
  bugs?: BugReport[];
  artifacts?: RunArtifactRef[];
  events?: RunEvent[];
  currentIndex?: number;
  apiBaseUrl?: string;
}

/** Deterministic Playwright export stem matching `argus.reporter.playwright_export.safe_test_filename`. */
export function safeTestFilename(identifier: string): string {
  const cleaned = identifier.trim().replace(/[^A-Za-z0-9._-]+/g, "-").replace(/^[._-]+|[._-]+$/g, "");
  return cleaned || "test";
}

export function formatTestDuration(durationMs: number | null | undefined): string {
  if (typeof durationMs !== "number" || !Number.isFinite(durationMs) || durationMs < 0) return "—";
  if (durationMs < 1000) return `${Math.round(durationMs)}ms`;
  return `${(durationMs / 1000).toFixed(2)}s`;
}

function normalizeVerdict(value: unknown): TestStatus | null {
  if (typeof value !== "string") return null;
  const upper = value.trim().toUpperCase();
  if (upper === "PASS" || upper === "FAIL" || upper === "INCONCLUSIVE" || upper === "PENDING") {
    return upper;
  }
  return null;
}

function categoryLabel(category: TestRowData["category"]): string {
  if (category === "edge_case") return "Edge case";
  if (category === "security") return "Security";
  return "Journey";
}

function countEvidenceArtifacts(evidence: Evidence | null, bug: BugReport | null): number {
  if (!evidence && !bug) return 0;
  return (
    (evidence?.network?.length ?? 0) +
    (evidence?.console?.length ?? 0) +
    (evidence?.screenshots?.length ?? 0) +
    (evidence?.trace_path ? 1 : 0) +
    (evidence?.video_path ? 1 : 0) +
    (bug ? 1 : 0)
  );
}

function matchArtifactUrl(
  candidatePaths: string[],
  artifacts: RunArtifactRef[],
  apiBaseUrl: string,
): string | null {
  if (!artifacts.length) return null;
  const normalizedCandidates = candidatePaths.map((path) => path.replace(/^\/+/, ""));
  for (const artifact of artifacts) {
    const clean = artifact.path.replace(/^\/+/, "");
    if (normalizedCandidates.some((candidate) => clean === candidate || clean.endsWith(`/${candidate}`))) {
      return `${apiBaseUrl}${artifact.url}`;
    }
  }
  return null;
}

/** Reduce static fixtures, API summaries, and streamed `test_result` events into sorted test rows. */
export function reduceTestsPanelState({
  testCases = [],
  testResults = [],
  bugs = [],
  artifacts = [],
  events = [],
  currentIndex,
  apiBaseUrl = argusApiUrl,
}: {
  testCases?: TestCase[];
  testResults?: ExplainedResult[];
  bugs?: BugReport[];
  artifacts?: RunArtifactRef[];
  events?: RunEvent[];
  currentIndex?: number;
  apiBaseUrl?: string;
}): TestsPanelState {
  const slicedEvents = typeof currentIndex === "number" ? visibleRunEvents(events, currentIndex) : events;
  const streamingReplay = typeof currentIndex === "number";
  let runCompleted = false;

  const streamedResults = new Map<string, { verdict: TestStatus; durationMs: number | null }>();
  for (const event of slicedEvents) {
    const payload = (event.payload ?? {}) as Record<string, unknown>;
    if (event.type === "test_result" && typeof payload.test_id === "string") {
      const verdict = normalizeVerdict(payload.verdict) ?? "PENDING";
      const duration = typeof payload.duration_ms === "number" && Number.isFinite(payload.duration_ms)
        ? payload.duration_ms
        : null;
      streamedResults.set(payload.test_id, { verdict, durationMs: duration });
    } else if (event.type === "run_completed") {
      runCompleted = true;
    }
  }

  const caseById = new Map<string, TestCase>();
  const orderedIds: string[] = [];
  const pushId = (id: string) => {
    if (!orderedIds.includes(id)) orderedIds.push(id);
  };

  for (const testCase of testCases) {
    caseById.set(testCase.id, testCase);
    pushId(testCase.id);
  }
  const resultById = new Map<string, ExplainedResult>();
  for (const result of testResults) {
    resultById.set(result.test_id, result);
    if (!streamingReplay || runCompleted || streamedResults.has(result.test_id)) {
      pushId(result.test_id);
    }
  }
  for (const streamedId of streamedResults.keys()) {
    pushId(streamedId);
  }

  const bugByFinding = new Map<string, BugReport>();
  for (const bug of bugs) {
    const findingId = bug.evidence?.finding_id;
    if (findingId) bugByFinding.set(findingId, bug);
  }

  const counts: Record<VerdictFilter, number> = {
    ALL: 0,
    PASS: 0,
    FAIL: 0,
    INCONCLUSIVE: 0,
    PENDING: 0,
  };

  const rows: TestRowData[] = orderedIds.map((id) => {
    const testCase = caseById.get(id);
    const staticResult = resultById.get(id);
    const streamed = streamedResults.get(id);

    // During stepped fixture replay (`currentIndex` passed), start pending until
    // `test_result` streams in or `run_completed` reconciles fixture results.
    let verdict: TestStatus = "PENDING";
    let durationMs: number | null = null;
    if (staticResult && !streamingReplay) {
      // The saved result is explained by the API; events of older runs carry the raw verdict.
      verdict = staticResult.verdict;
      durationMs = staticResult.duration_ms;
    } else if (streamed) {
      verdict = streamed.verdict;
      durationMs = streamed.durationMs ?? staticResult?.duration_ms ?? null;
    } else if (staticResult && runCompleted) {
      verdict = staticResult.verdict;
      durationMs = staticResult.duration_ms;
    }

    const evidence = staticResult?.evidence ?? null;
    const findingId = evidence?.finding_id ?? null;
    const bug = (findingId ? bugByFinding.get(findingId) : undefined) ?? null;

    const generatedPath = `tests/generated/${safeTestFilename(id)}.spec.ts`;
    const reproPath = bug?.playwright_repro_path ?? null;
    const filePath = reproPath || generatedPath;
    const fileUrl = matchArtifactUrl(
      reproPath ? [reproPath, generatedPath] : [generatedPath],
      artifacts,
      apiBaseUrl,
    );

    const expected = evidence?.expected || bug?.expected || testCase?.expected || "—";
    const actual = evidence?.actual || bug?.actual || (verdict === "PENDING" ? "Awaiting live execution." : "Completed as expected.");

    counts.ALL += 1;
    counts[verdict] += 1;

    return {
      id,
      journey: testCase?.journey || id,
      description: testCase?.description || "",
      category: testCase?.category ?? "journey",
      source: testCase?.source ?? null,
      verdict,
      durationMs,
      evidence: evidence ?? (bug ? bug.evidence : null),
      bug,
      filePath,
      fileUrl,
      expected,
      actual,
      checks: staticResult?.checks ?? [],
      alsoNoticed: staticResult?.also_noticed ?? [],
      evidenceCount: countEvidenceArtifacts(evidence ?? (bug ? bug.evidence : null), bug),
    };
  });

  return { rows, counts, runCompleted };
}

const FILTER_OPTIONS: Array<{ key: VerdictFilter; label: string }> = [
  { key: "ALL", label: "All" },
  { key: "PASS", label: "Passed" },
  { key: "FAIL", label: "Failed" },
  { key: "INCONCLUSIVE", label: "Inconclusive" },
  { key: "PENDING", label: "Pending" },
];

export function TestsPanel({
  runId,
  live = false,
  testCases = [],
  testResults = [],
  bugs = [],
  artifacts = [],
  events = [],
  currentIndex,
  apiBaseUrl = argusApiUrl,
}: TestsPanelProps) {
  const [filter, setFilter] = useState<VerdictFilter>("ALL");
  const [selectedTestId, setSelectedTestId] = useState<string | null>(null);
  const dialogRef = useRef<HTMLDialogElement | null>(null);
  const captionId = useId();
  const dialogTitleId = useId();

  const { rows, counts } = useMemo(
    () => reduceTestsPanelState({ testCases, testResults, bugs, artifacts, events, currentIndex, apiBaseUrl }),
    [testCases, testResults, bugs, artifacts, events, currentIndex, apiBaseUrl],
  );

  const visibleRows = useMemo(
    () => (filter === "ALL" ? rows : rows.filter((row) => row.verdict === filter)),
    [filter, rows],
  );

  const selectedRow = useMemo(
    () => (selectedTestId ? rows.find((row) => row.id === selectedTestId) ?? null : null),
    [rows, selectedTestId],
  );
  // Close-ups of single controls are left out: the page screenshots show them in context.
  const pageShots = (selectedRow?.evidence?.screenshots ?? []).filter((path) => !path.endsWith("-element.png"));
  const shotFiles = savedArtifacts(pageShots, artifacts);

  useEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) return;
    if (selectedRow) {
      if (!dialog.open) dialog.showModal();
    } else if (dialog.open) {
      dialog.close();
    }
  }, [selectedRow]);

  // Progressive fallback for browsers without native `closedby="any"` support.
  useEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog || "closedBy" in HTMLDialogElement.prototype) return;
    const isOutside = (event: PointerEvent) => {
      const rect = dialog.getBoundingClientRect();
      return (
        event.clientX < rect.left ||
        event.clientX > rect.right ||
        event.clientY < rect.top ||
        event.clientY > rect.bottom
      );
    };
    let pressedOutside = false;
    const onPointerDown = (event: PointerEvent) => {
      pressedOutside = isOutside(event);
    };
    const onPointerUp = (event: PointerEvent) => {
      if (pressedOutside && isOutside(event) && dialog.open) {
        dialog.close();
      }
      pressedOutside = false;
    };
    dialog.addEventListener("pointerdown", onPointerDown);
    dialog.addEventListener("pointerup", onPointerUp);
    return () => {
      dialog.removeEventListener("pointerdown", onPointerDown);
      dialog.removeEventListener("pointerup", onPointerUp);
    };
  }, []);

  function handleRowClick(event: MouseEvent<HTMLTableRowElement>, testId: string) {
    if (event.target instanceof Element && event.target.closest("a, button")) return;
    setSelectedTestId(testId);
  }

  function closeModal() {
    const dialog = dialogRef.current;
    if (dialog?.open) dialog.close();
    setSelectedTestId(null);
  }

  return (
    <section className="argus-tests-panel" aria-label="Generated tests and verdicts">
      <header className="argus-tests-head">
        <div className="argus-tests-title">
          <p className="eyebrow">{live ? "LIVE TEST STREAM" : "GENERATED TESTS & EXPORTS"}</p>
          <h2>Tests</h2>
          <small>{runId}</small>
        </div>
        <div className="argus-tests-summary" aria-label="Test verdict summary">
          <span className="argus-tests-stat">{counts.ALL} cases</span>
          <span className="argus-tests-stat is-pass">{counts.PASS} passed</span>
          <span className="argus-tests-stat is-fail">{counts.FAIL} failed</span>
          {counts.INCONCLUSIVE > 0 && <span className="argus-tests-stat">{counts.INCONCLUSIVE} inconclusive</span>}
        </div>
      </header>

      <div className="argus-tests-filters">
        <div className="argus-tests-filter-group" role="group" aria-label="Filter tests by verdict">
          {FILTER_OPTIONS.map((option) => (
            <button
              key={option.key}
              type="button"
              className="argus-tests-filter-btn"
              aria-pressed={filter === option.key}
              onClick={() => setFilter(option.key)}
            >
              {option.label} <span>{counts[option.key]}</span>
            </button>
          ))}
        </div>
        <span className="argus-tests-live-hint" aria-live="polite">
          {counts.PENDING > 0 ? `Streaming test_result · ${counts.PENDING} pending` : `${counts.ALL} verdicts recorded`}
        </span>
      </div>

      {visibleRows.length ? (
        <div
          className="argus-tests-table-wrap"
          tabIndex={0}
          role="region"
          aria-labelledby={captionId}
        >
          <table className="argus-tests-table">
            <caption id={captionId} className="argus-tests-visually-hidden">
              Generated Playwright test cases, live verdicts, evidence links, and exported files for {runId}
            </caption>
            <thead>
              <tr>
                <th scope="col">ID</th>
                <th scope="col">Category</th>
                <th scope="col">Status</th>
                <th scope="col">Duration</th>
                <th scope="col">Evidence</th>
                <th scope="col">File</th>
              </tr>
            </thead>
            <tbody>
              {visibleRows.map((row) => (
                <tr
                  key={row.id}
                  className="argus-tests-row"
                  onClick={(event) => handleRowClick(event, row.id)}
                >
                  <th scope="row" className="argus-tests-id-cell">
                    <button
                      type="button"
                      className="argus-tests-id-btn"
                      onClick={() => setSelectedTestId(row.id)}
                      aria-label={`Open evidence for ${row.id}: ${row.journey}`}
                    >
                      <code>{row.id}</code>
                      <span>{row.journey}</span>
                    </button>
                  </th>
                  <td data-label="Category">
                    <div className="argus-tests-category">
                      <span className="argus-tests-cat-pill">{categoryLabel(row.category)}</span>
                      {row.source && <span className="argus-tests-source">{row.source}</span>}
                    </div>
                  </td>
                  <td data-label="Status">
                    <span className={`argus-tests-status ${row.verdict.toLowerCase()}`}>
                      <i aria-hidden="true" />
                      {row.verdict}
                    </span>
                  </td>
                  <td data-label="Duration" className="argus-tests-duration">
                    {formatTestDuration(row.durationMs)}
                  </td>
                  <td data-label="Evidence">
                    <button
                      type="button"
                      className="argus-tests-evidence-btn"
                      onClick={() => setSelectedTestId(row.id)}
                      aria-label={`View evidence for ${row.id}`}
                    >
                      {row.evidenceCount > 0 ? `Evidence (${row.evidenceCount})` : "Inspect"}
                    </button>
                  </td>
                  <td data-label="File">
                    {row.fileUrl ? (
                      <a
                        className="argus-tests-file-link"
                        href={row.fileUrl}
                        target="_blank"
                        rel="noreferrer"
                        onClick={(event) => event.stopPropagation()}
                      >
                        {row.filePath} ↗
                      </a>
                    ) : (
                      <a
                        className="argus-tests-file-link"
                        href={`#${encodeURIComponent(row.id)}-file`}
                        onClick={(event) => {
                          event.preventDefault();
                          event.stopPropagation();
                          setSelectedTestId(row.id);
                        }}
                      >
                        {row.filePath}
                      </a>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : (
        <p className="argus-tests-empty">
          {rows.length
            ? `No test cases match the ${filter.toLowerCase()} filter.`
            : "Test cases appear here once spec planning starts or test_result events stream."}
        </p>
      )}

      <dialog
        ref={dialogRef}
        className="argus-tests-dialog"
        aria-labelledby={dialogTitleId}
        {...({ closedby: "any" } as Record<string, string>)}
        onClose={() => {
          if (dialogRef.current) dialogRef.current.returnValue = "";
          setSelectedTestId(null);
        }}
      >
        {selectedRow && (
          <>
            <header className="argus-tests-dialog-head">
              <div className="argus-tests-dialog-title-group">
                <div className="argus-tests-dialog-kicker">
                  <span className={`argus-tests-status ${selectedRow.verdict.toLowerCase()}`}>
                    <i aria-hidden="true" />
                    {selectedRow.verdict}
                  </span>
                  <span className="argus-tests-cat-pill">{categoryLabel(selectedRow.category)}</span>
                  {selectedRow.bug && <span className="argus-tests-stat">{selectedRow.bug.id} · {selectedRow.bug.severity}</span>}
                </div>
                <h1 id={dialogTitleId}>{selectedRow.journey}</h1>
                <p className="argus-tests-dialog-sub">
                  {selectedRow.id} · Duration: {formatTestDuration(selectedRow.durationMs)}
                  {selectedRow.evidence?.reproduction?.attempts
                    ? ` · Reproduced ${selectedRow.evidence.reproduction.successes ?? 0}/${selectedRow.evidence.reproduction.attempts} fresh contexts`
                    : ""}
                </p>
              </div>
              <button
                type="button"
                className="argus-tests-close-btn"
                autoFocus
                onClick={closeModal}
              >
                Close
              </button>
            </header>

            <div className="argus-tests-dialog-body">
              {selectedRow.description && (
                <section className="argus-tests-dialog-section">
                  <h2>Test objective</h2>
                  <p style={{ margin: 0, lineHeight: 1.5, color: "#cfd5cc" }}>{selectedRow.description}</p>
                </section>
              )}

              <section className="argus-tests-dialog-section" aria-label="Expected versus actual outcome">
                <h2>Expected & actual</h2>
                <div className="argus-tests-ea-grid">
                  <article className="argus-tests-ea-card">
                    <h2>Expected</h2>
                    <p>{selectedRow.expected}</p>
                  </article>
                  <article className="argus-tests-ea-card">
                    <h2>Actual</h2>
                    <p>{selectedRow.actual}</p>
                  </article>
                </div>
              </section>

              {selectedRow.alsoNoticed.length > 0 && (
                <section className="argus-tests-dialog-section">
                  <h2>Also noticed during this test</h2>
                  <p className="argus-tests-note">Separate problems, listed under findings. They did not decide this result.</p>
                  <ul className="argus-tests-steps">{selectedRow.alsoNoticed.map((item) => <li key={item}>{item}</li>)}</ul>
                </section>
              )}

              {selectedRow.checks.length > 0 ? (
                <section className="argus-tests-dialog-section">
                  <h2>What was done and checked</h2>
                  <ol className="argus-tests-checks">
                    {selectedRow.checks.map((check, index) => (
                      <li key={index} data-status={check.status}><b>{CHECK_LABEL[check.status]}</b><span>{check.text}</span></li>
                    ))}
                  </ol>
                </section>
              ) : (selectedRow.evidence?.steps?.length || selectedRow.bug?.steps?.length) ? (
                <section className="argus-tests-dialog-section">
                  <h2>Recorded steps</h2>
                  <ol className="argus-tests-steps">
                    {(selectedRow.evidence?.steps ?? selectedRow.bug?.steps ?? []).map((step, index) => (
                      <li key={`${step.action}-${index}`}>{formatStep(step)}</li>
                    ))}
                  </ol>
                </section>
              ) : null}

              <section className="argus-tests-dialog-section">
                <h2>Exported Playwright file</h2>
                <div className="argus-tests-file-box">
                  <code>{selectedRow.filePath}</code>
                  {selectedRow.fileUrl ? (
                    <a
                      className="argus-tests-file-link"
                      href={selectedRow.fileUrl}
                      target="_blank"
                      rel="noreferrer"
                    >
                      Download spec ↗
                    </a>
                  ) : (
                    <span className="argus-tests-source">
                      {selectedRow.bug ? `argus verify ${selectedRow.bug.id} --url <target>` : `npx playwright test ${selectedRow.filePath}`}
                    </span>
                  )}
                </div>
              </section>

              {(selectedRow.evidence?.network?.length ?? 0) > 0 && (
                <section className="argus-tests-dialog-section">
                  <h2>Network trace ({selectedRow.evidence?.network?.length})</h2>
                  <ul className="argus-tests-list">
                    {selectedRow.evidence?.network?.map((item, index) => (
                      <li key={`${item.url}-${index}`}>
                        <code>{item.method ?? "GET"} {item.url}</code>
                        <code>HTTP {item.status ?? "—"}{item.timestamp ? ` · ${item.timestamp}` : ""}</code>
                      </li>
                    ))}
                  </ul>
                </section>
              )}

              {(selectedRow.evidence?.console?.length ?? 0) > 0 && (
                <section className="argus-tests-dialog-section">
                  <h2>Console log ({selectedRow.evidence?.console?.length})</h2>
                  <ul className="argus-tests-list">
                    {selectedRow.evidence?.console?.map((entry, index) => (
                      <li key={`${entry.level}-${index}`}>
                        <code>[{entry.level.toUpperCase()}] {entry.message}</code>
                        {entry.timestamp ? <code>{entry.timestamp}</code> : null}
                      </li>
                    ))}
                  </ul>
                </section>
              )}

              {((selectedRow.evidence?.screenshots?.length ?? 0) > 0 ||
                selectedRow.evidence?.trace_path ||
                selectedRow.evidence?.dom_snapshot_after) && (
                <section className="argus-tests-dialog-section">
                  <h2>Captured artifacts</h2>
                  {shotFiles.length > 0 && (
                    <ul className="argus-tests-shots">
                      {shotFiles.map((shot, index) => (
                        <li key={shot.path}>
                          <a href={`${apiBaseUrl}${shot.url}`} target="_blank" rel="noreferrer">
                            <img src={`${apiBaseUrl}${shot.url}`} alt={`Page screenshot ${index + 1}`} loading="lazy" />
                          </a>
                        </li>
                      ))}
                    </ul>
                  )}
                  <ul className="argus-tests-list">
                    {pageShots.filter((shot) => !savedArtifacts([shot], artifacts).length).map((shot) => (
                      <li key={shot}>
                        <code>Screenshot</code>
                        <code>{shot.split(/[\\/]/).pop()}</code>
                      </li>
                    ))}
                    {selectedRow.evidence?.trace_path && (
                      <li>
                        <code>Playwright trace</code>
                        <code>{selectedRow.evidence.trace_path}</code>
                      </li>
                    )}
                    {selectedRow.evidence?.video_path && (
                      <li>
                        <code>Video recording</code>
                        <code>{selectedRow.evidence.video_path}</code>
                      </li>
                    )}
                  </ul>
                  {selectedRow.evidence?.dom_snapshot_after && (
                    <details className="argus-tests-snapshot">
                      <summary>Page structure after the last step</summary>
                      <p>
                        A text outline of the headings, links, buttons and fields on the page when the test
                        ended, as a screen reader would see them. Useful for debugging a failed test.
                      </p>
                      <pre className="argus-tests-code-block">{selectedRow.evidence.dom_snapshot_after}</pre>
                    </details>
                  )}
                </section>
              )}
            </div>
          </>
        )}
      </dialog>
    </section>
  );
}
