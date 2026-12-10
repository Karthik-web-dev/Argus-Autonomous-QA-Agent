# UI design

Everything visual starts from `packages/ui/src/styles/tokens.css` (colours, fonts, radii) and `ui.css` (buttons, panels, tabs, dialog). Use those variables instead of new colour values.

## Rules

- **Lime means active or passed. Coral means a bug.** Agents never use either colour.
- **A cursor always shows something real.** It moves only where an agent's recorded or reported pointer went. Agents that don't use a browser (Planner, Oracles, Red Team, Reporter) have no cursor; the status line and agent log show their work.
- **No cursors on the landing page**, including its simulated demo.
- The italic serif is for one short phrase in a page heading. Monospace is for logs, times and numbers.
- Panels are solid. If a moving background is added later, change `--surface` to a translucent value.
- Nothing may depend on an animation having run: content is visible without it, and reduced motion is respected.
- Fonts are stored in `public/fonts` so the app works offline.

## Agents' cursors (`lib/crew`, `components/crew`)

| Where | Data | Drawn by |
| --- | --- | --- |
| Explorer, live | Action cues on the screencast websocket: agent, point and target box | `ActionCrew`, a spring between points |
| Evidence Gate, live | rrweb recordings of a sample of its replays, played slowly | `GateClips` with `RecordedCrew` |
| Test workers, live and in replays | rrweb recordings of every worker, plus `action` events for the target boxes | `RecordedCrew`, one animation loop |

A worker that isn't being watched is drawn faded, and only while it is on the same URL as the watched one, corrected for scrolling.

`pnpm --filter @argus/ui test` covers the positions, timing and live panes.

## Live run screen (`components/run`)

- The Explorer and the Evidence Gate use one full-width pane. During tests there is one pane per worker: one large, the rest small and refreshed once a second.
- Clicking a small pane, or pressing its number, makes it the large one. The choice is sent to the API (`{"type": "follow", "worker_id": 2}`), which slows that worker's tests down from its next one on.
- Workers share their remaining tests (`supervisor/case_queue.py`), so the slowed worker doesn't hold up the others. The last few tests are never slowed.
- The Evidence Gate runs several one- or two-second replays at once, which flickers when shown live. It records one about every five seconds, and the UI plays that slowly and fades to the next. The checks are never slowed.
- The runs list collapses to a strip. The choice is remembered, separately for the live screen, where it starts collapsed.
- Coverage and the final model usage are on the report.

## Facts on the landing page

| Claim | Source |
| --- | --- |
| 63 kinds of check | Modules in `packages/agent/src/argus/spec/checks`, without `__init__` and `common` |
| 79 planted bugs | `bugs` in `benchmarks/manifest.json` |
| 2 of 3 replays must agree | `LiveGate.evaluate_many` in `supervisor/live_components.py` |

Recount them when those change. `/replay` shows a test recorded on `apps/demo-shop` (`public/fixtures/recorded-case.json`).
