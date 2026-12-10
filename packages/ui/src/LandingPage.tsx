import { BuildCrew } from "@/components/crew/build-crew";
import { CrewDock } from "@/components/crew/crew-dock";
import { Capabilities } from "@/components/landing/capabilities";
import { DemoPane } from "@/components/landing/demo-pane";
import { Hero } from "@/components/landing/hero-section";
import { useScrollReveal } from "@/components/landing/motion";
import { Workflow } from "@/components/landing/workflow";
import { useBuildAnimation } from "@/lib/crew/preference";
import "./styles/landing.css";

/** The public page. The build crew puts it up or, switched off, its sections fade in. */
export default function LandingPage() {
  const building = useBuildAnimation((state) => state.on);
  useScrollReveal(!building);
  return (
    <div className="landing" id="top" data-building={building || undefined}>
      <header className="land-nav">
        <nav aria-label="Main">
          <a href="#top" aria-label="Argus, back to top"><img src="/logo/argus-wordmark.svg" alt="" width={84} height={16} /></a>
          <div className="land-links"><a href="#demo">Demo</a><a href="#how">How it works</a><a href="#proof">Why trust it</a><a href="/replay">Sample replay</a></div>
          <CrewDock />
          <a className="btn btn-light btn-sm" href="/dashboard">Open dashboard</a>
        </nav>
      </header>
      <BuildCrew>
        <main>
          <Hero />
          <DemoPane />
          <Workflow />
          <Capabilities />
          <section className="land-cta" data-reveal data-crew-unit>
            <h2>Give your app a <span className="accent lime">QA engineer.</span></h2>
            <p>Paste a URL, say what it should do, and read a report you can act on.</p>
            <a className="btn btn-primary" href="/dashboard">Run a scan</a>
          </section>
        </main>
      </BuildCrew>
      <footer className="land-footer">
        <span>© 2026 Argus</span>
        <nav aria-label="Footer"><a href="#demo">Demo</a><a href="#how">How it works</a><a href="/replay">Sample replay</a><a href="/dashboard">Dashboard</a></nav>
      </footer>
    </div>
  );
}
