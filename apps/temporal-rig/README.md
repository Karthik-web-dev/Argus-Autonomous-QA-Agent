# Temporal bug rig

Reserved for small deterministic pages that demonstrate animation lifecycle, live-region, focus, and mutation edge cases. Add one isolated fixture per bug ID and document expected temporal signals.

## settle_rig.html

Used by `packages/agent/tests/test_temporal.py`. "Save" marks the panel `aria-busy`, runs a
400 ms bar animation and updates a `role=status` message, then finishes and records
`window.__finishedAt`. A decorative infinite pulse runs the whole time and must not keep the
page "running". Expected signals: phase running → settled, `aria-busy` true then false,
status text "Saving…" then "Saved", focus on the note field then the button.
