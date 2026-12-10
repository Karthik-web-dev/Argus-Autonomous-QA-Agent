import { useState } from "react";

const COMMAND = "argus run http://localhost:3100 --spec spec.md";

/** Counted from the repository; see docs/landing-spec.md for where each comes from. */
const FACTS = [
  { value: "63", label: "kinds of check, from broken links to SQL injection" },
  { value: "79", label: "planted bugs in the benchmark it is scored on" },
  { value: "2 of 3", label: "fresh-browser replays must agree before a bug is reported" },
];

export function Hero() {
  const [copied, setCopied] = useState(false);
  async function copy() {
    try {
      await navigator.clipboard.writeText(COMMAND);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1800);
    } catch { /* the command stays selectable */ }
  }

  return (
    <section className="land-hero">
      <h1 data-crew-unit>
        <span className="line"><span>Test your web app the way</span></span>
        <span className="line"><span>a <span className="accent lime">careful human</span> would.</span></span>
      </h1>
      <p className="line" data-crew-unit><span>Argus explores your app, tests it in real browsers, and reports only the bugs it can reproduce. Every passing journey becomes a Playwright test you keep.</span></p>
      <div className="line" data-crew-unit><div className="land-actions">
        <a className="btn btn-primary" href="/dashboard">Run a scan</a>
        <button type="button" className="land-command" onClick={() => void copy()} aria-label={`Copy the command: ${COMMAND}`}>
          <span aria-hidden="true">$</span><code>{COMMAND}</code><b aria-live="polite">{copied ? "Copied" : "Copy"}</b>
        </button>
      </div></div>
      <dl className="land-facts" data-crew-unit>
        {FACTS.map((fact) => <div key={fact.label}><dt>{fact.label}</dt><dd>{fact.value}</dd></div>)}
      </dl>
    </section>
  );
}
