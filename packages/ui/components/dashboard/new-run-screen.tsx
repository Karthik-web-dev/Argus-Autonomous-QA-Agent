import type { FormEvent } from "react";
import type { RunMode } from "@/lib/use-run-session";

export interface RunDraft {
  url: string;
  spec: string;
  mode: RunMode;
}

const MODES: { id: RunMode; label: string; hint: string }[] = [
  { id: "real", label: "Live run", hint: "Tests the URL above in a real browser" },
  { id: "fixture", label: "Sample run", hint: "Instant, uses saved results, no model needed" },
];

export function NewRunScreen({ draft, onChange, starting, error, onSubmit }: {
  draft: RunDraft;
  onChange: (draft: RunDraft) => void;
  starting: boolean;
  error: string;
  onSubmit: () => void;
}) {
  function submit(event: FormEvent) {
    event.preventDefault();
    onSubmit();
  }

  return (
    <section className="new-run">
      <header data-crew-unit><h1>What should Argus <span className="accent lime">check?</span></h1></header>
      {error && <div className="notice error" role="alert"><p>{error}</p></div>}
      <form className="panel" data-crew-unit onSubmit={submit}>
        <label htmlFor="run-url">App URL</label>
        <input id="run-url" type="url" required autoFocus placeholder="http://localhost:3100" value={draft.url}
          onChange={(event) => onChange({ ...draft, url: event.target.value })} />

        <label htmlFor="run-spec">What should the app do?</label>
        <textarea id="run-spec" required rows={7} value={draft.spec} aria-describedby="run-spec-hint"
          placeholder="Shoppers can add items to a basket, apply the coupon SAVE10, and check out with a name and email."
          onChange={(event) => onChange({ ...draft, spec: event.target.value })} />
        <p id="run-spec-hint" className="field-hint">Name the main journeys and the rules that matter. Argus checks the app against this.</p>

        <fieldset>
          <legend>Run type</legend>
          {MODES.map((mode) => (
            <label key={mode.id} className="mode-option">
              <input type="radio" name="run-mode" value={mode.id} checked={draft.mode === mode.id} onChange={() => onChange({ ...draft, mode: mode.id })} />
              <span><strong>{mode.label}</strong><small>{mode.hint}</small></span>
            </label>
          ))}
        </fieldset>

        <button type="submit" className="btn btn-primary" disabled={starting}>{starting ? "Starting…" : "Start run"}</button>
      </form>
    </section>
  );
}
