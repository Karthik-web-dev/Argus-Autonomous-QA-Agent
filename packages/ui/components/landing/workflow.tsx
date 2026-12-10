import { useState, type ReactNode } from "react";
import { PillTabs } from "@/components/ui/pill-tabs";

type StageId = "explore" | "test" | "prove" | "report";

const TABS: { id: StageId; label: string }[] = [
  { id: "explore", label: "Explore" }, { id: "test", label: "Test" }, { id: "prove", label: "Prove" }, { id: "report", label: "Report" },
];

const STAGES: Record<StageId, { title: string; text: string; art: ReactNode }> = {
  explore: {
    title: "It learns the app by using it.",
    text: "The Explorer opens your app in Chromium and clicks, types and hovers its way through, guided by what you said the app should do. It maps every page and control it finds.",
    art: (
      <svg viewBox="0 0 320 170" fill="none">
        <path className="flow" d="M60 85 155 42M60 85l95 43M155 42l105 43" /><path d="m155 128 105-43" />
        <circle cx="60" cy="85" r="11" /><circle cx="155" cy="42" r="10" /><circle cx="155" cy="128" r="10" /><circle className="on" cx="260" cy="85" r="13" />
      </svg>
    ),
  },
  test: {
    title: "It tests in parallel browsers.",
    text: "Testers run your journeys plus edge cases people forget: empty fields, double clicks, huge inputs, slow networks, injection attempts. Each works in its own clean browser, and you can watch any of them.",
    art: (
      <svg viewBox="0 0 320 170" fill="none">
        {[[38, 28], [172, 28], [38, 94], [172, 94]].map(([x, y], index) => (
          <g key={index}><rect x={x} y={y} width="110" height="50" rx="7" /><path d={`M${x} ${y + 13}h110`} /><path className={index === 2 ? "bad" : "on"} d={index === 2 ? `m${x + 48} ${y + 25} 14 14m0-14-14 14` : `m${x + 46} ${y + 32} 6 6 13-14`} /></g>
        ))}
      </svg>
    ),
  },
  prove: {
    title: "It tries to prove itself wrong.",
    text: "The Evidence Gate replays every finding in fresh browsers and drops what it can't reproduce. A separate model, the Red Team, then challenges the findings that need judgement.",
    art: (
      <svg viewBox="0 0 320 170" fill="none">
        <path className="flow" d="M30 55h92M30 85h92M30 115h92" /><rect x="122" y="32" width="64" height="106" rx="10" /><path className="on" d="m142 86 9 9 18-20" /><path className="on flow" d="M186 85h92" /><circle className="on" cx="286" cy="85" r="8" />
      </svg>
    ),
  },
  report: {
    title: "It hands you something to act on.",
    text: "Each bug comes with steps, expected and actual results, screenshots, network and console logs, a replay, and a Playwright test that fails until it is fixed.",
    art: (
      <svg viewBox="0 0 320 170" fill="none">
        <rect x="76" y="20" width="168" height="130" rx="10" /><path d="M98 48h70M98 72h124M98 88h124M98 104h84" /><rect className="bad" x="196" y="38" width="28" height="18" rx="5" /><path className="on" d="m98 130 6 6 11-12M126 130h60" />
      </svg>
    ),
  },
};

export function Workflow() {
  const [stage, setStage] = useState<StageId>("explore");
  const current = STAGES[stage];
  return (
    <section className="land-section" id="how" data-reveal>
      <header className="land-head" data-crew-unit><h2>From a URL to a <span className="accent">proven bug.</span></h2></header>
      <div data-crew-unit><PillTabs tabs={TABS} active={stage} onChange={setStage} label="How Argus works" idBase="how" /></div>
      <div className="workflow panel" data-crew-unit id="how-panel" role="tabpanel" aria-labelledby={`how-${stage}`}>
        <div key={stage} className="workflow-text"><h3>{current.title}</h3><p>{current.text}</p></div>
        <div className="workflow-art" aria-hidden="true">{current.art}</div>
      </div>
    </section>
  );
}
