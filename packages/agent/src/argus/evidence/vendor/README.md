# Vendored browser code

`rrweb-record-2.3.1.min.js` is the unmodified browser build (`umd/record.min.js`) of
[`@rrweb/record`](https://github.com/rrweb-io/rrweb) 2.3.1, MIT License, Copyright (c)
2018 Contributors. Argus injects it into test pages to record a DOM-level replay of each
case (C-08). It is vendored so the agent runs without `node_modules`.

To update: `pnpm --filter @argus/ui add @rrweb/record@<version>`, copy
`node_modules/@rrweb/record/umd/record.min.js` here under the new version's name, and
change `_BUNDLE` in `argus/evidence/dom_replay.py`. Keep `@rrweb/replay` in
`packages/ui` on the same version.
