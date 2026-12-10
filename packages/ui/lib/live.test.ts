import assert from "node:assert/strict";
import { test } from "node:test";
import type { RunEvent } from "./generated/contracts";
import { caseByWorker, receiveReplay, type LiveCase } from "./live-cases.ts";
import { clipTiming } from "./gate-clip.ts";
import { runStatus } from "./run-progress.ts";

const snapshot = { type: 2, timestamp: 1, data: {} };
const event = (type: RunEvent["type"], payload: Record<string, unknown>): RunEvent => ({
  id: `${type}-${JSON.stringify(payload)}`, type, agent: "x", payload, run_id: "run", correlation_id: "c", ts: new Date(0).toISOString(),
});

test("each tester shows its newest page and keeps the last one until the next is ready", () => {
  const cases = new Map<string, LiveCase>();
  const shown = () => caseByWorker(cases.values()).map((item) => `${item.workerId}:${item.caseId}`);
  receiveReplay(cases, { case_id: "b1", worker_id: 1, events: [snapshot] });
  receiveReplay(cases, { case_id: "a1", worker_id: 0, events: [snapshot] });
  assert.deepEqual(shown(), ["0:a1", "1:b1"]);
  receiveReplay(cases, { case_id: "a1", worker_id: 0, events: [], end: true });
  receiveReplay(cases, { case_id: "a2", worker_id: 0, events: [] });
  assert.deepEqual(shown(), ["0:a1", "1:b1"]);
  receiveReplay(cases, { case_id: "a2", worker_id: 0, events: [snapshot] });
  assert.deepEqual(shown(), ["0:a2", "1:b1"]);
  assert.equal(cases.size, 2);
  receiveReplay(cases, { case_id: "gone", worker_id: 1, events: [], end: true });
  assert.equal(cases.size, 2);
});

test("the status line counts what matters in each phase", () => {
  const events = [event("phase_changed", { phase: "explore" }), event("page_discovered", { url: "/", element_count: 4 }),
    event("page_discovered", { url: "/", element_count: 6 }), event("page_discovered", { url: "/cart", element_count: 3 })];
  assert.deepEqual(runStatus(events), { phase: "Exploring", counts: [{ label: "pages", value: "2" }, { label: "controls", value: "9" }] });
  events.push(event("phase_changed", { phase: "explore", status: "completed" }), event("phase_changed", { phase: "test", worker: 0 }),
    event("test_result", { test_id: "t", verdict: "FAIL" }), event("finding_created", { id: "f" }));
  assert.deepEqual(runStatus(events), { phase: "Testing", counts: [{ label: "tests", value: "1" }, { label: "findings", value: "1" }] });
  events.push(event("phase_changed", { phase: "test", status: "completed" }), event("phase_changed", { phase: "gate" }),
    event("gate_result", { finding_id: "f", verdict: "ACCEPTED" }));
  assert.equal(runStatus(events).phase, "Reproducing findings");
  assert.deepEqual(runStatus(events).counts.map((count) => count.value), ["1/1", "1", "1"]);
});

test("a gate replay skips its loading page and plays slowly, but not too slowly", () => {
  const at = (type: number, timestamp: number) => ({ type, timestamp, data: {} });
  const step = { type: 5, timestamp: 1800, data: {} };
  assert.deepEqual(clipTiming([at(4, 1000), at(2, 1010), step, at(3, 4000)]), { from: 500, speed: 0.5, playMs: 5000 });
  assert.equal(clipTiming([at(4, 0), at(2, 10), at(3, 400)])?.speed, 0.3);
  assert.equal(clipTiming([at(4, 0), at(2, 0), at(3, 20000)])?.speed, 1);
  assert.equal(clipTiming([at(4, 0)]), null);
});
