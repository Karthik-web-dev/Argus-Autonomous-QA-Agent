import assert from "node:assert/strict";
import { test } from "node:test";
import type { RunEvent } from "../generated/contracts";
import { projectPage } from "./geometry.ts";
import { canStart, nextUnit, visibleFraction, type BuildUnit } from "./build-queue.ts";
import { actionMember, BUILDERS, EXPLORER, GATE, inkFor, testerMember } from "./identity.ts";
import { crewRoster } from "./roster.ts";
import { isSettled, stepSpring } from "./spring.ts";
import { targetAt, targetsByCase } from "./targets.ts";
import { CaseTrack, pointOnWatchedPage } from "./track.ts";

const event = (id: string, type: RunEvent["type"], payload: Record<string, unknown>, seconds = 0, agent = "tester"): RunEvent => ({
  id, type, agent, payload, run_id: "run", correlation_id: "case", ts: new Date(seconds * 1000).toISOString(),
});

test("crew members have distinct colours and none is the lime or coral of the interface", () => {
  const colors = [EXPLORER, GATE, ...Array.from({ length: 11 }, (_, index) => testerMember(index))].map((item) => item.color);
  assert.equal(new Set(colors).size, colors.length);
  assert.ok(!colors.includes("#b6ff3b") && !colors.includes("#ff4d6d"));
  assert.equal(testerMember(3).label, "Tester 4 · Elio");
  assert.equal(testerMember(3).short, "Tester 4");
  assert.equal(actionMember("gate"), GATE);
  assert.equal(actionMember(undefined), EXPLORER);
});

test("name tags use dark text on light colours", () => {
  assert.equal(inkFor("#f4b400"), "#141414");
  assert.equal(inkFor("#4f46e5"), "#ffffff");
});

test("the spring reaches its target without overshooting, at any frame rate", () => {
  for (const fps of [30, 60, 144]) {
    const state = { x: 0, y: 0, vx: 0, vy: 0 };
    let furthest = 0;
    for (let frame = 0; frame < fps * 2; frame += 1) {
      stepSpring(state, { x: 100, y: 40 }, 1 / fps);
      furthest = Math.max(furthest, state.x);
    }
    assert.ok(isSettled(state, { x: 100, y: 40 }), `${fps} fps settles`);
    assert.ok(furthest < 100.5, `${fps} fps does not overshoot`);
  }
});

test("page points map through both letterboxes", () => {
  assert.deepEqual(projectPage({ width: 640, height: 360 }, { width: 1280, height: 720 }, { width: 1280, height: 720 }), { scale: 0.5, x: 0, y: 0 });
  const tall = projectPage({ width: 640, height: 560 }, { width: 1280, height: 720 }, { width: 640, height: 720 });
  assert.deepEqual(tall, { scale: 0.5, x: 160, y: 100 });
  assert.equal(projectPage({ width: 0, height: 0 }, { width: 1, height: 1 }, { width: 1, height: 1 }), null);
});

test("a step is framed while it runs and briefly after, and marks failures", () => {
  const steps = targetsByCase([
    event("a", "action", { phase: "started", step_index: 0, action: "fill", x: 100, y: 50, width: 40, height: 20 }, 1),
    event("b", "action", { phase: "completed", step_index: 0 }, 2),
    event("c", "action", { phase: "started", step_index: 1, action: "goto" }, 3),
    event("d", "action", { phase: "started", step_index: 2, action: "click", x: 10, y: 10, width: 4, height: 4 }, 5),
    event("e", "action", { phase: "failed", step_index: 2 }, 6),
  ]).get("case")!;
  assert.deepEqual(steps[0].box, { x: 80, y: 40, width: 40, height: 20 });
  assert.equal(targetAt(steps, 500), null);
  assert.equal(targetAt(steps, 1500)?.key, "a");
  assert.equal(targetAt(steps, 2500)?.key, "a");
  assert.equal(targetAt(steps, 4000), null);
  assert.equal(targetAt(steps, 5500)?.failed, true);
});

const recording = (href: string, scrollY: number, x: number, y: number) => new CaseTrack().update([
  { type: 4, timestamp: 0, data: { href, width: 1280, height: 720 } },
  { type: 2, timestamp: 1, data: { node: { id: 1 }, initialOffset: { left: 0, top: 0 } } },
  { type: 3, timestamp: 10, data: { source: 3, id: 1, x: 0, y: scrollY } },
  { type: 3, timestamp: 12, data: { source: 3, id: 9, x: 0, y: 999 } },
  { type: 3, timestamp: 30, data: { source: 1, positions: [{ x, y, timeOffset: -10 }] } },
  { type: 3, timestamp: 31, data: { source: 2, type: 2, x, y } },
]);

test("another worker's pointer shows only on the same page, adjusted for scrolling", () => {
  const watched = recording("http://app/", 100, 5, 5).at(40, 450);
  assert.deepEqual(pointOnWatchedPage(recording("http://app/", 300, 50, 60).at(40, 450), watched), { x: 50, y: 260 });
  assert.equal(pointOnWatchedPage(recording("http://app/cart", 100, 50, 60).at(40, 450), watched), null);
  assert.equal(watched.click?.x, 5);
});

test("the tray has one slot per worker and follows its phase events", () => {
  const events = [
    event("1", "phase_changed", { phase: "explore" }, 0, "supervisor"),
    event("2", "phase_changed", { phase: "explore", status: "completed" }, 1, "supervisor"),
    event("3", "phase_changed", { phase: "test", worker: 0, workers: 2 }, 2, "supervisor"),
    event("4", "phase_changed", { phase: "test", worker: 1, workers: 2 }, 2, "supervisor"),
    event("5", "phase_changed", { phase: "test", worker: 0, status: "completed" }, 3, "supervisor"),
  ];
  const slots = crewRoster(events, new Map([[1, "Step 2: click"]]));
  const byId = new Map(slots.map((slot) => [slot.id, slot]));
  assert.equal(byId.get("explorer")?.state, "done");
  assert.equal(byId.get("tester-0")?.state, "done");
  assert.equal(byId.get("tester-1")?.detail, "Step 2: click");
  assert.equal(byId.get("red_team")?.member, null);
  assert.ok(!byId.has("tester"));
});

test("the build crew shares no name with the agents on the screencasts", () => {
  const agents = [EXPLORER, ...Array.from({ length: 5 }, (_, index) => testerMember(index))].map((item) => item.label.split(" · ")[1]);
  assert.equal(BUILDERS.length, 14);
  assert.deepEqual(BUILDERS.filter((item) => agents.includes(item.label)), []);
});

test("builders put boxes up first, then type text in order, and never share a job", () => {
  const unit = (kind: BuildUnit["kind"], parent: BuildUnit | null = null): BuildUnit => ({ kind, parent, claimed: false, revealed: false });
  const box = unit("box");
  const first = unit("text", box);
  const second = unit("text", box);
  const all = [box, first, second];
  assert.equal(nextUnit(all), box);
  box.claimed = true;
  assert.equal(nextUnit(all), null);
  box.revealed = true;
  assert.equal(nextUnit(all), first);
  first.claimed = true;
  assert.equal(nextUnit(all), second);
});

test("a panel many screens tall can still be started", () => {
  const view = { left: 0, top: 0, right: 1000, bottom: 800 };
  const tall = { left: 0, top: 400, right: 1000, bottom: 9000 };
  assert.equal(visibleFraction(tall, view), 0.5);
  assert.ok(canStart(tall, view, 0.5));
  assert.ok(!canStart(tall, view, 0.2));
  assert.ok(canStart({ ...tall, top: -2000, bottom: 160 }, view, 0.2), "its end is in view");
  assert.equal(visibleFraction({ ...tall, top: 900 }, view), 0);
});
