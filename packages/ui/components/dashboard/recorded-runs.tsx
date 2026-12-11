import { useCallback, useEffect, useState } from "react";
import { Modal } from "@/components/ui/modal";
import { apiFetch } from "@/lib/api";
import { formatDuration } from "@/lib/run-progress";

interface RecordedApp {
  name: string;
  title: string;
  recorded_at: string;
  seconds: number;
  bug_count: number;
  /** Why it can't start now, and the command that fixes it; both empty when it can. */
  problem: string;
  command: string;
  changed: string[];
}

/** The apps with recorded model answers. Choosing one starts a full run that needs no internet. */
export function RecordedRuns({ starting, onPlay, onClose }: { starting: boolean; onPlay: (name: string) => Promise<string | null>; onClose: () => void }) {
  const [apps, setApps] = useState<RecordedApp[] | null>(null);
  const [error, setError] = useState("");

  const load = useCallback(async () => {
    try {
      const response = await apiFetch("/replays");
      if (!response.ok) throw new Error();
      setApps(((await response.json()) as { items: RecordedApp[] }).items);
      setError("");
    } catch {
      setError("The recorded runs could not be loaded. Is the Argus API running?");
    }
  }, []);

  // Keep checking, so a row becomes ready once its app has been started.
  useEffect(() => {
    void load();
    const timer = window.setInterval(() => { void load(); }, 4000);
    return () => window.clearInterval(timer);
  }, [load]);

  return (
    <Modal title="Recorded runs" onClose={onClose}>
      <p>A full run on one of our apps. The browser tests are live; the model's answers come from a file, so it needs no internet or API keys.</p>
      {error && <p className="recorded-problem" role="alert">{error}</p>}
      {!apps && !error && <p className="recorded-empty">Loading…</p>}
      {apps?.length === 0 && <p className="recorded-empty">Nothing is recorded yet. Make the first one with <code>argus replay record demo-shop</code></p>}
      <ul className="recorded-list">
        {apps?.map((app) => (
          <li key={app.name}>
            <div>
              <strong>{app.title}</strong>
              <small>{app.bug_count === 1 ? "1 bug" : `${app.bug_count} bugs`} · about {formatDuration(app.seconds * 1000)} · recorded {new Date(app.recorded_at).toLocaleDateString([], { dateStyle: "medium" })}</small>
              {app.problem && <small className="recorded-problem">{app.problem} Start it with <code>{app.command}</code></small>}
              {!app.problem && app.changed.length > 0 && <small>Changed since recording: {app.changed.join(", ")}. Some answers may be missing.</small>}
            </div>
            <button type="button" className="btn btn-primary btn-sm" aria-label={`Play the ${app.title} run`} disabled={starting || Boolean(app.problem)}
              onClick={() => void onPlay(app.name).then((message) => message === null ? onClose() : setError(message))}>Play</button>
          </li>
        ))}
      </ul>
      <p className="recorded-sample"><a href="/replay">See one sample test instead</a></p>
    </Modal>
  );
}
