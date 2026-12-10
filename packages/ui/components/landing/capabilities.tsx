import { trackSpotlight } from "@/components/landing/motion";

const REASONS = [
  { title: "No claim without a replay", text: "A bug is reported only after it happens again in a clean browser. The verdict comes from code, not from a model's opinion." },
  { title: "A second model checks the first", text: "The Red Team uses a different model from the Explorer and never sees its reasoning, so it can't simply agree." },
  { title: "Safe by default", text: "Argus stays on the domains you allow and won't press delete, pay or send unless you turn that on." },
  { title: "Tests you keep", text: "Passing journeys and bug reproductions are exported as ordinary Playwright tests that run without Argus." },
];

export function Capabilities() {
  return (
    <section className="land-section" id="proof" data-reveal>
      <header className="land-head" data-crew-unit><h2>Findings that <span className="accent">earn</span> your trust.</h2></header>
      <div className="reasons" data-crew-unit>
        {REASONS.map((reason) => <article key={reason.title} className="spot" data-crew-unit onPointerMove={trackSpotlight}><h3>{reason.title}</h3><p>{reason.text}</p></article>)}
      </div>
    </section>
  );
}
