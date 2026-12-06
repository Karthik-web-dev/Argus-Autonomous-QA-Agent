# Temporal bug rig

Reserved for small deterministic pages that demonstrate animation lifecycle, live-region, focus, and mutation edge cases. Add one isolated fixture per bug ID and document expected temporal signals.

## settle_rig.html

Used by `packages/agent/tests/test_temporal.py`. "Save" marks the panel `aria-busy`, runs a
400 ms bar animation and updates a `role=status` message, then finishes and records
`window.__finishedAt`. A decorative infinite pulse runs the whole time and must not keep the
page "running". Expected signals: phase running → settled, `aria-busy` true then false,
status text "Saving…" then "Saved", focus on the note field then the button.

## oracle_rig.html

Used by `packages/agent/tests/test_temporal_oracles.py` and described in
`docs/temporal-rules.md`. It has six widgets, each with a planted bug and a correct version:

| Bug | Widget | Rule |
|---|---|---|
| TR-01 | "Load report" spinner never stops | `temporal-stuck-loader` |
| TR-02 | "Draft saved" shown outside a live region | `temporal-silent-update` |
| TR-03 | "Show details" keeps `aria-expanded="false"` while open | `temporal-stale-expanded` |
| TR-04 | "Open settings" dialog leaves focus on the button | `temporal-focus-dialog` |
| TR-05 | "Actions" menu leaves focus on the menu button | `temporal-focus-menu` |
| TR-06 | FAQ button is re-rendered on click, losing focus | `temporal-focus-disclosure` |

`?bugs=TR-01,TR-04` turns on only those bugs, `?clean` turns all of them off, and with no
query every bug is on.
