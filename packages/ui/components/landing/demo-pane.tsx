import { useEffect, useLayoutEffect, useRef, useState } from "react";

type Target = "quantity" | "coupon" | "total" | "pay";
type Tone = "plain" | "pass" | "bug";

interface DemoStep {
  target: Target | null;
  tag: string;
  text: string;
  tone: Tone;
}

const HEALTHY: DemoStep[] = [
  { target: "quantity", tag: "TEST", text: "Set the quantity to 2", tone: "plain" },
  { target: "total", tag: "PASS", text: "Total is $17.00, the sum of its lines", tone: "pass" },
  { target: "coupon", tag: "PASS", text: "SAVE10 takes 10% off", tone: "pass" },
  { target: "pay", tag: "PASS", text: "Order placed, confirmation shown", tone: "pass" },
];

const BROKEN: DemoStep[] = [
  { target: "quantity", tag: "TEST", text: "Set the quantity to 2", tone: "plain" },
  { target: "total", tag: "FOUND", text: "Total says $8.50, the lines add up to $17.00", tone: "bug" },
  { target: "quantity", tag: "GATE", text: "Replaying in a fresh browser: same result", tone: "plain" },
  { target: "total", tag: "GATE", text: "Reproduced 2/2", tone: "pass" },
  { target: null, tag: "REPORT", text: "P1 filed with steps, screenshots and a Playwright test", tone: "bug" },
];

const STEP_MS = 1700;

/** A simulated checkout being tested. A frame marks what is checked; there is no pointer here. */
export function DemoPane() {
  const [broken, setBroken] = useState(false);
  const [index, setIndex] = useState(0);
  const [paused, setPaused] = useState(() => window.matchMedia("(prefers-reduced-motion: reduce)").matches);
  const [visible, setVisible] = useState(false);
  const sectionRef = useRef<HTMLElement>(null);
  const stageRef = useRef<HTMLDivElement>(null);
  const [frame, setFrame] = useState<{ left: number; top: number; width: number; height: number } | null>(null);

  const steps = broken ? BROKEN : HEALTHY;
  const step = steps[index];
  const reached = (target: Target) => steps.slice(0, index + 1).some((item) => item.target === target);

  useEffect(() => {
    const section = sectionRef.current;
    if (!section) return;
    const observer = new IntersectionObserver(([entry]) => setVisible(entry.isIntersecting), { threshold: 0.25 });
    observer.observe(section);
    return () => observer.disconnect();
  }, []);

  useEffect(() => {
    if (paused || !visible) return;
    const last = index === steps.length - 1;
    const timer = window.setTimeout(() => setIndex(last ? 0 : index + 1), last ? STEP_MS * 2 : STEP_MS);
    return () => window.clearTimeout(timer);
  }, [paused, visible, index, steps.length]);

  useLayoutEffect(() => {
    const stage = stageRef.current;
    if (!stage) return;
    const measure = () => {
      const target = step.target && stage.querySelector<HTMLElement>(`[data-target="${step.target}"]`);
      if (!target) return setFrame(null);
      const outer = stage.getBoundingClientRect();
      const inner = target.getBoundingClientRect();
      setFrame({ left: inner.left - outer.left - 4, top: inner.top - outer.top - 4, width: inner.width + 8, height: inner.height + 8 });
    };
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(stage);
    return () => observer.disconnect();
  }, [step.target]);

  function toggleBug() {
    setBroken((value) => !value);
    setIndex(0);
    setPaused(false);
  }

  const two = reached("quantity");
  const couponApplied = !broken && reached("coupon");
  const total = broken ? "$8.50" : couponApplied ? "$15.30" : two ? "$17.00" : "$8.50";

  return (
    <section ref={sectionRef} className="land-section" id="demo" data-reveal>
      <header className="land-head" data-crew-unit>
        <h2>Break the shop. <span className="accent">Watch it get caught.</span></h2>
        <div className="land-actions">
          <button type="button" className={`btn btn-sm ${broken ? "btn-ghost" : "btn-danger"}`} onClick={toggleBug}>{broken ? "Fix the bug" : "Inject a bug"}</button>
          <button type="button" className="btn btn-ghost btn-sm" onClick={() => setPaused((value) => !value)}>{paused ? "Play" : "Pause"}</button>
        </div>
      </header>
      <div className="demo" data-crew-unit>
        <div className="demo-app" aria-hidden="true">
          <div className="demo-bar"><i /><i /><i /><span>shop.example/basket</span></div>
          <div ref={stageRef} className="demo-stage">
            {frame && <div className="demo-frame" data-tone={step.tone} style={frame} />}
            <p className="demo-title">Your basket</p>
            <div className="demo-row"><span>Cold Brew Coffee<small>$8.50 each</small></span><b data-target="quantity">{two ? "2" : "1"}</b></div>
            <div className="demo-row"><span>Coupon</span><em data-target="coupon">{couponApplied ? "SAVE10 applied" : "Enter a code"}</em></div>
            <div className="demo-row demo-total" data-target="total"><span>Total</span><b>{total}</b></div>
            <div className="demo-pay" data-target="pay">{!broken && reached("pay") ? "Order placed" : "Place order"}</div>
          </div>
        </div>
        <div className="demo-log">
          <p>Simulated example</p>
          <ol aria-label="Test log" data-crew-skip>
            {steps.slice(0, index + 1).map((item, position) => <li key={`${broken}-${position}`} data-tone={item.tone}><b>{item.tag}</b><span>{item.text}</span></li>)}
          </ol>
          <a href="/replay">See a real recorded test</a>
        </div>
      </div>
    </section>
  );
}
