# UI design

Everything visual starts from `packages/ui/src/styles/tokens.css` (colours, fonts, radii) and `ui.css` (buttons, panels, tabs, dialog). Use those variables instead of new colour values.

## Rules

- **Lime means active or passed. Coral means a bug.** Agents never use either colour.
- **A cursor always shows something real.** It moves only where an agent's recorded or reported pointer went. Agents that don't use a browser (Planner, Oracles, Red Team, Reporter) have a place in the tray but no cursor.
- **No cursors on the landing page**, including its simulated demo.
- The italic serif is for one short phrase in a page heading. Monospace is for logs, times and numbers.
- Panels are solid. If a moving background is added later, change `--surface` to a translucent value.
- Nothing may depend on an animation having run: content is visible without it, and reduced motion is respected.
- Fonts are stored in `public/fonts` so the app works offline.

## Agents' cursors (`lib/crew`, `components/crew`)

| Where | Data | Drawn by |
| --- | --- | --- |
| Explorer and Evidence Gate, live | Action cues on the screencast websocket: agent, point and target box | `ActionCrew`, a spring between points |
| Test workers, live and in replays | rrweb recordings of every worker, plus `action` events for the target boxes | `RecordedCrew`, one animation loop |

A worker that isn't being watched is drawn faded, and only while it is on the same URL as the watched one, corrected for scrolling. `crewRoster` builds the tray from `phase_changed` events.

`pnpm --filter @argus/ui test` covers the positions, timing and roster.

## Facts on the landing page

| Claim | Source |
| --- | --- |
| 61 kinds of check | Modules in `packages/agent/src/argus/spec/checks`, without `__init__` and `common` |
| 74 planted bugs | `bugs` in `benchmarks/manifest.json` |
| 2 of 3 replays must agree | `LiveGate.evaluate_many` in `supervisor/live_components.py` |

Recount them when those change. `/replay` shows a test recorded on `apps/demo-shop` (`public/fixtures/recorded-case.json`).
