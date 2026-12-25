import { useCallback, useEffect, useMemo, useState } from "react";
import { apiFetch, argusApiUrl } from "@/lib/api";
import { isFinished, runFindings, type RunDetail, type RunFinding, type RunSummary } from "@/lib/run-model";
import { useRunEvents, type RunEventStream } from "@/lib/use-run-events";

export type Screen = "home" | "new" | "live" | "report";
export type RunMode = "real" | "fixture";
export type BrowserEngine = "chromium" | "obscura";
export type DownloadKind = "pdf" | "zip";

/** A readable message; fetch reports an unreachable API only as "Failed to fetch". */
function errorMessage(error: unknown, fallback: string): string {
  if (error instanceof TypeError) return `Can't reach the Argus API at ${argusApiUrl}.`;
  return error instanceof Error ? error.message : fallback;
}

export interface RunSession {
  screen: Screen;
  setScreen: (screen: Screen) => void;
  runs: RunSummary[];
  historyLoaded: boolean;
  historyError: string;
  /** The open run, its details once loaded, and its event stream. */
  run: RunSummary | null;
  detail: RunDetail | null;
  stream: RunEventStream;
  status: string;
  findings: RunFinding[];
  reportsReady: boolean;
  error: string;
  clearError: () => void;
  busy: { starting: boolean; stopping: boolean; deleting: boolean; downloading: DownloadKind | null };
  start: (url: string, spec: string, mode: RunMode, browser?: BrowserEngine) => Promise<void>;
  /** Start a run from recorded model answers; resolves to what went wrong, or null. */
  play: (name: string) => Promise<string | null>;
  open: (run: RunSummary) => Promise<void>;
  stop: () => Promise<void>;
  remove: (run: RunSummary) => Promise<boolean>;
  download: (kind: DownloadKind) => Promise<void>;
}

/** The dashboard's state: run history, the open run, and everything that can be done to it. */
export function useRunSession(): RunSession {
  const [screen, setScreen] = useState<Screen>("home");
  const [runs, setRuns] = useState<RunSummary[]>([]);
  const [historyLoaded, setHistoryLoaded] = useState(false);
  const [historyError, setHistoryError] = useState("");
  const [run, setRun] = useState<RunSummary | null>(null);
  const [detail, setDetail] = useState<RunDetail | null>(null);
  const [error, setError] = useState("");
  const [starting, setStarting] = useState(false);
  const [stoppingId, setStoppingId] = useState<string | null>(null);
  const [deleting, setDeleting] = useState(false);
  const [downloading, setDownloading] = useState<DownloadKind | null>(null);
  // Links such as /dashboard?run=<id> open that run once.
  const [linkedId, setLinkedId] = useState(() => new URLSearchParams(window.location.search).get("run"));
  const runId = run?.run_id ?? null;
  const stream = useRunEvents(runId);

  const refresh = useCallback(async () => {
    try {
      const response = await apiFetch("/runs?limit=50");
      if (!response.ok) throw new Error(`Run history is unavailable (${response.status}).`);
      setRuns(((await response.json()) as { items: RunSummary[] }).items);
      setHistoryError("");
      setHistoryLoaded(true);
    } catch (reason) {
      setHistoryError(errorMessage(reason, "Run history is unavailable."));
    }
  }, []);

  useEffect(() => { void refresh(); }, [refresh]);

  // Reconnect by itself when the API starts after the page did.
  useEffect(() => {
    if (!historyError) return;
    const timer = window.setInterval(() => { void refresh(); }, 5000);
    return () => window.clearInterval(timer);
  }, [historyError, refresh]);

  // Poll the open run until it has a final status.
  useEffect(() => {
    if (!runId) return;
    let disposed = false;
    const load = async () => {
      try {
        const response = await apiFetch(`/runs/${encodeURIComponent(runId)}`);
        if (!response.ok) return;
        const next = (await response.json()) as RunDetail;
        if (disposed) return;
        if (isFinished(next.status)) window.clearInterval(timer);
        setDetail(next);
      } catch { /* the event stream reports a lost connection */ }
    };
    const timer = window.setInterval(() => { void load(); }, 2500);
    void load();
    return () => { disposed = true; window.clearInterval(timer); };
  }, [runId, stream.status]);

  useEffect(() => {
    if (!isFinished(detail?.status)) return;
    setStoppingId(null);
    // Leave someone filling in the next run's form where they are.
    setScreen((current) => current === "live" ? "report" : current);
    void refresh();
  }, [detail?.status, refresh]);

  const select = (next: RunSummary | null) => {
    setRun(next);
    setDetail(null);
    setError("");
  };

  async function start(url: string, spec: string, mode: RunMode, browser: BrowserEngine = "chromium") {
    setError("");
    setStarting(true);
    try {
      const response = await apiFetch(`/runs?mode=${mode}`, { method: "POST", body: JSON.stringify({ url, spec, browser }) });
      const data = (await response.json()) as { run_id?: string; detail?: unknown };
      if (!response.ok || !data.run_id) throw new Error(typeof data.detail === "string" ? data.detail : `The run could not start (${response.status}).`);
      const created: RunSummary = { run_id: data.run_id, target_url: url, spec, status: "queued", created_at: new Date().toISOString() };
      setRuns((current) => [created, ...current]);
      select(created);
      setScreen("live");
    } catch (reason) {
      setError(errorMessage(reason, "The run could not start."));
    } finally {
      setStarting(false);
    }
  }

  async function play(name: string): Promise<string | null> {
    setStarting(true);
    try {
      const response = await apiFetch(`/replays/${encodeURIComponent(name)}/runs`, { method: "POST" });
      const data = (await response.json()) as { run_id?: string; target_url?: string; spec?: string; detail?: unknown };
      if (!response.ok || !data.run_id) return typeof data.detail === "string" ? data.detail : `The run could not start (${response.status}).`;
      const now = new Date().toISOString();
      const created: RunSummary = { run_id: data.run_id, target_url: data.target_url ?? "", spec: data.spec ?? "", status: "queued", created_at: now, recorded: { name, recorded_at: now, missing: [] } };
      setRuns((current) => [created, ...current]);
      select(created);
      setScreen("live");
      return null;
    } catch (reason) {
      return errorMessage(reason, "The run could not start.");
    } finally {
      setStarting(false);
    }
  }

  async function open(next: RunSummary) {
    select(next);
    setScreen(isFinished(next.status) ? "report" : "live");
  }

  async function stop() {
    if (!runId) return;
    setStoppingId(runId);
    setError("");
    try {
      const response = await apiFetch(`/runs/${encodeURIComponent(runId)}/cancel`, { method: "POST" });
      if (!response.ok) throw new Error(`The run could not be stopped (${response.status}).`);
    } catch (reason) {
      setStoppingId(null);
      setError(errorMessage(reason, "The run could not be stopped."));
    }
  }

  async function remove(target: RunSummary): Promise<boolean> {
    setDeleting(true);
    setError("");
    try {
      const response = await apiFetch(`/runs/${encodeURIComponent(target.run_id)}`, { method: "DELETE" });
      if (!response.ok && response.status !== 404) throw new Error(`The run could not be deleted (${response.status}).`);
      setRuns((current) => current.filter((item) => item.run_id !== target.run_id));
      if (target.run_id === runId) {
        select(null);
        setScreen("home");
      }
      return true;
    } catch (reason) {
      setError(errorMessage(reason, "The run could not be deleted."));
      return false;
    } finally {
      setDeleting(false);
    }
  }

  async function download(kind: DownloadKind) {
    if (!runId) return;
    setDownloading(kind);
    setError("");
    try {
      const response = await apiFetch(`/runs/${encodeURIComponent(runId)}/${kind === "pdf" ? "report.pdf" : "bundle.zip"}`);
      if (!response.ok) throw new Error(response.status === 409 ? "The bug report is not ready yet." : `The download failed (${response.status}).`);
      const link = document.createElement("a");
      link.href = URL.createObjectURL(await response.blob());
      link.download = kind === "pdf" ? `argus-bug-report-${runId.slice(0, 8)}.pdf` : `argus-run-${runId.slice(0, 8)}.zip`;
      link.click();
      window.setTimeout(() => URL.revokeObjectURL(link.href), 1000);
    } catch (reason) {
      setError(errorMessage(reason, "The download failed."));
    } finally {
      setDownloading(null);
    }
  }

  useEffect(() => {
    const linked = runs.find((item) => item.run_id === linkedId);
    if (!linked) return;
    setLinkedId(null);
    window.history.replaceState(null, "", "/dashboard");
    void open(linked);
  }, [linkedId, runs]);

  const findings = useMemo(() => runFindings(detail, stream.events), [detail, stream.events]);

  return {
    screen, setScreen, runs, historyLoaded, historyError, run, detail, stream, findings, error,
    status: detail?.status ?? run?.status ?? "queued",
    reportsReady: Boolean(detail?.artifacts?.some((artifact) => artifact.path === "reports/bug_reports.json")),
    clearError: () => setError(""),
    busy: { starting, deleting, downloading, stopping: stoppingId !== null && stoppingId === runId },
    start, play, open, stop, remove, download,
  };
}
