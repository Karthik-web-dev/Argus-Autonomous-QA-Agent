import { Capabilities } from "@/components/landing/capabilities";
import { DemoPane } from "@/components/landing/demo-pane";
import { Hero } from "@/components/landing/hero-section";
import { useScrollReveal } from "@/components/landing/motion";
import { Workflow } from "@/components/landing/workflow";
import "./styles/landing.css";

/** The public page. Agents' cursors belong to real runs, so none appear here. */
export default function LandingPage() {
  useScrollReveal();
  return (
    <div className="landing" id="top">
      <header className="land-nav">
        <nav aria-label="Main">
          <a href="#top" aria-label="Argus, back to top"><img src="/logo/argus-wordmark.svg" alt="" width={84} height={16} /></a>
          <div className="land-links"><a href="#demo">Demo</a><a href="#how">How it works</a><a href="#proof">Why trust it</a><a href="/replay">Sample replay</a></div>
          <a className="btn btn-light btn-sm" href="/dashboard">Open dashboard</a>
        </nav>
      </header>
      <main>
        <Hero />
        <DemoPane />
        <Workflow />
        <Capabilities />
        <section className="land-cta" data-reveal>
          <h2>Give your app a <span className="accent lime">QA engineer.</span></h2>
          <p>Paste a URL, say what it should do, and read a report you can act on.</p>
          <a className="btn btn-primary" href="/dashboard">Run a scan</a>
        </section>
      </main>
      <footer className="land-footer">
        <span>© 2026 Argus</span>
        <nav aria-label="Footer"><a href="#demo">Demo</a><a href="#how">How it works</a><a href="/replay">Sample replay</a><a href="/dashboard">Dashboard</a></nav>
      </footer>
    </div>
  );
}
