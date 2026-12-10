# Benchmark protocol

The benchmark measures how many planted bugs Argus finds and how much noise it reports. The ground truth is fixed **before** anything is measured, and it is never given to the agent: no manifest content goes into prompts, specs or runtime inputs.

## Files

| File | What it holds |
|---|---|
| `benchmarks/manifest.schema.json` | JSON Schema for a manifest (draft 2020-12). |
| `benchmarks/manifest.json` | The **dev** split: 81 planted bugs, with source locations. |
| Private held-out manifest (not in this repo) | The **held-out** split, same schema, **no `source` field** (the schema rejects one). Kept by the benchmark lead. |
| `benchmarks/classes.json` | The bug classes Argus claims: for each, its detector, planted bugs, claim status and the signals that identify it. |
| `benchmarks/overrides.json` | Human decisions that beat the matching rule. |
| `benchmarks/scripts/matching.py` | The matching rule and every metric, as pure functions. |
| `benchmarks/scripts/score.py` | Command-line scorer: a run's `bug_reports.json` in, metrics out. |
| `benchmarks/scripts/classes_report.py` | Prints the class claim table and the proven / built-unproven / planned counts. |
| `benchmarks/scripts/mutation_check.py` | PR-08: runs exported tests on clean and on each planted bug and reports "Tests catch N of M". |

## Manifest entries

Each bug has: `id`, `app`, `class`, `split` (`dev` / `held-out`), `layer` (`FE` / `BE`), `severity` (P0–P3), `title`, `routes`, optional `journey`, `trigger_steps`, `expected`, `actual`, `oracle` (the detectors meant to catch it), `flag` (how to switch it on), and, for dev bugs only, `source` (`file`, optional `line`).

`routes` lists page routes and API paths where the bug shows (`/account`, `POST /api/tickets`). A segment written `:param` or `{param}` matches any one segment.

### Classes are an open list

`class` must be an id from `benchmarks/classes.json`. The schema checks only the id's shape, not a fixed list, so **adding a class means adding one entry to `classes.json`** — no schema, scorer or test change. Each class has a `family` (security, input-validation, form-flow, resilience, lists, data-integrity, network, a11y, temporal, visual, performance) and a list of `signals`.

Variants of one symptom are one class. "Accepts -3", "accepts 0" and "accepts 2.5" are all *bad number accepted*. A class is claimed (**proven**) only when at least one of its planted bugs is **found** (below).

### Bug-class catalog and claim rules

`classes.json` is the one source of truth for which bug classes Argus claims, and for the evidence behind each claim. Every class has:

| Field | Meaning |
|---|---|
| `id` | Class id that manifest bugs name in `class`. |
| `family` | One of the families listed above. |
| `title`, `description` | The symptom, in a few words and in a sentence. |
| `detector` | The main playbook check id or oracle rule id that catches this class. It is one of the class's `signals`, and `null` only for a `planned` class. |
| `planted_bugs` | Every manifest bug of this class. It must equal the manifest, and `classes_report.py --check` enforces that. |
| `status` | `proven`, `built-unproven` or `planned` (below). |
| `proven_by` | For a `proven` class only: the planted bug(s) that were found. |
| `signals` | Everything that counts as this symptom in the matching rule. |

**Status:**

- **`proven`**: at least one planted bug of the class was **found**, meaning it was matched and reproduced in at least 4 of 5 replays. `proven_by` names that bug.
- **`built-unproven`**: the detector exists, but no planted bug has been found with it yet. Either no bug is planted, or the planted bug is not yet caught at 4 of 5.
- **`planned`**: no detector yet. `detector` is `null`.

A class moves to `proven` only on a scored run's evidence. When `classes_report.py` shows "found in latest run: can be marked proven", set `status` and `proven_by` by hand. When a proven class is "not found in latest run", look into the regression before the claim is repeated.

**Merging variants.** Two symptoms are one class when a user would describe them as the same failure, even if different inputs or detectors trigger them. Merge them, and list every detector that catches a variant in `signals`. For example, zero, negative, negative-zero and decimal-in-integer are all **bad number accepted** (`bad-number-accepted`, with `form-numeric-boundary`, `form-zero-number`, `form-negative-number`, `form-negative-zero` and `form-decimal-integer` as signals).

Keep classes apart when the user-visible failure differs. For example, `reflected-xss` (input echoed straight back) and `stored-xss` (saved input shown to others later) stay separate, as do `focus-dialog` and `focus-lost`, which have different triggers and fixes. Never split one class just to raise the class count.

**Printing the claims:**

```
python benchmarks/scripts/score.py --app demo-shop --reports <run>/reports/bug_reports.json > benchmarks/runs/score-demo-shop.json
python benchmarks/scripts/classes_report.py                    # newest scored run under benchmarks/runs/
python benchmarks/scripts/classes_report.py --scored a.json --scored b.json --format markdown
python benchmarks/scripts/classes_report.py --check            # exit 1 if the catalog breaks a rule above
```

The report prints the proven, built-unproven and planned counts, a row per class with its latest-run evidence (`found/bugs`), and the counts per family.

## The 81 dev bugs

| ID | App | Class | Layer |
|---|---|---|---|
| HD-01 | demo-helpdesk | reflected-xss | FE |
| HD-02 | demo-helpdesk | silent-truncation | FE |
| HD-03 | demo-helpdesk | pagination-boundary | FE |
| HD-04 | demo-helpdesk | server-error-no-feedback | BE |
| HD-05 | demo-helpdesk | password-exposed | FE |
| HD-06 | demo-helpdesk | missing-accessible-name | FE |
| HD-07 | demo-helpdesk | auth-bypass | BE |
| HD-08 | demo-helpdesk | uncaught-error | BE |
| HD-09 | demo-helpdesk | idor | BE |
| HD-10 | demo-helpdesk | stored-xss | FE |
| HD-11 | demo-helpdesk | session-not-expired | BE |
| HD-12 | demo-helpdesk | whitespace-only-accepted | BE |
| HD-13 | demo-helpdesk | rtl-text-broken | BE |
| HD-14 | demo-helpdesk | unsaved-changes-lost | FE |
| HD-15 | demo-helpdesk | valid-input-cleared | FE |
| HD-16 | demo-helpdesk | validation-errors-incomplete | FE |
| HD-17 | demo-helpdesk | optional-field-blocks-submit | BE |
| HD-18 | demo-helpdesk | offline-no-feedback | FE |
| HD-19 | demo-helpdesk | broken-mobile-layout | FE |
| HD-20 | demo-helpdesk | wrong-sort-order | BE |
| HD-21 | demo-helpdesk | unstable-sort | BE |
| HD-22 | demo-helpdesk | page-after-last-blank | FE |
| HD-23 | demo-helpdesk | pagination-duplicates | BE |
| HD-24 | demo-helpdesk | filter-keeps-stale-page | FE |
| HD-25 | demo-helpdesk | stale-row-action | BE |
| HD-26 | demo-helpdesk | long-name-breaks-layout | FE |
| HD-27 | demo-helpdesk | list-detail-mismatch | BE |
| HD-28 | demo-helpdesk | security-missing-headers | BE |
| HD-29 | demo-helpdesk | dead-control | FE |
| HD-30 | demo-helpdesk | perf-redundant-requests | FE |
| SH-01 | demo-shop | broken-image | BE |
| SH-02 | demo-shop | wrong-total | BE |
| SH-03 | demo-shop | failure-behind-success | BE |
| SH-04 | demo-shop | missing-empty-state | FE |
| SH-05 | demo-shop | uncaught-error | FE |
| SH-06 | demo-shop | double-submit | FE |
| SH-07 | demo-shop | broken-link | BE |
| SH-08 | demo-shop | missing-required-validation | FE |
| SH-09 | demo-shop | empty-action-accepted | BE |
| SH-10 | demo-shop | reflected-xss | FE |
| SH-11 | demo-shop | server-error-on-input | BE |
| SH-12 | demo-shop | auth-bypass | BE |
| SH-13 | demo-shop | bad-number-accepted | BE |
| SH-14 | demo-shop | invalid-email-accepted | BE |
| SH-15 | demo-shop | unicode-corrupted | BE |
| SH-16 | demo-shop | unsaved-changes-lost | FE |
| SH-17 | demo-shop | keyboard-unreachable-action | FE |
| SH-18 | demo-shop | slow-network-double-submit | FE |
| SH-19 | demo-shop | large-page-breaks | BE |
| SH-20 | demo-shop | bad-filter-input | BE |
| SH-21 | demo-shop | duplicate-dom-ids | FE |
| SH-22 | demo-shop | spec-claim-unmet | FE |
| SH-23 | demo-shop | security-cookie-flags | BE |
| SH-24 | demo-shop | security-mixed-content | BE |
| SH-25 | demo-shop | blank-error-page | BE |
| SH-26 | demo-shop | perf-slow-response | BE |
| BUG-FN-01 | sample-realworld | double-count | BE |
| BUG-FN-02 | sample-realworld | invalid-email-accepted | BE |
| BUG-FN-03 | sample-realworld | server-error-on-input | BE |
| BUG-FN-04 | sample-realworld | edit-loses-data | BE |
| BUG-FN-05 | sample-realworld | pagination-duplicates | BE |
| BUG-FN-06 | sample-realworld | stale-count | FE |
| BUG-FN-07 | sample-realworld | unsaved-changes-lost | FE |
| BUG-FN-08 | sample-realworld | missing-validation-message | FE |
| BUG-FN-09 | sample-realworld | stale-list-after-delete | FE |
| BUG-NW-01 | sample-realworld | failure-behind-success | BE |
| BUG-NW-02 | sample-realworld | stale-data-after-update | BE |
| BUG-NW-03 | sample-realworld | duplicate-write | BE |
| BUG-NW-04 | sample-realworld | double-submit | FE |
| BUG-A11Y-01 | sample-realworld | hover-only-control | FE |
| BUG-TM-01 | sample-realworld | stuck-loader | FE |
| BUG-TM-02 | sample-realworld | silent-update | FE |
| BUG-VS-01 | sample-realworld | stale-canvas-chart | FE |
| BUG-SEC-01 | sample-realworld | open-redirect | BE |
| BUG-SEC-02 | sample-realworld | csrf-state-change | BE |
| TR-01 | temporal-rig | stuck-loader | FE |
| TR-02 | temporal-rig | silent-update | FE |
| TR-03 | temporal-rig | stale-expanded | FE |
| TR-04 | temporal-rig | focus-dialog | FE |
| TR-05 | temporal-rig | focus-menu | FE |
| TR-06 | temporal-rig | focus-lost | FE |

All 81 are **dev**: every one was seen while Argus was being built. Held-out bugs must be planted by someone who is not tuning the agent, and kept out of this repo until the final measurement.

SH-24 shows only when the shop is served over https. Start it with `HTTPS=1` (it uses the self-signed `apps/demo-shop/localhost-dev.pem`), let Argus accept that certificate with `ARGUS_IGNORE_HTTPS_ERRORS=1`, and pass `--url https://127.0.0.1:3101/` to `run_benchmark.py`. `mutation_check.py` serves apps over http, so it cannot catch SH-24.

## Matching rule

`matches(bug, candidate, signals_by_class)` in `matching.py`. A reported bug matches a manifest bug when **all** hold:

1. **Same app.**
2. **Same place:** one of the report's routes matches one of the bug's `routes`, **or** both name the same `journey`. A report's routes are its `goto` targets, its `affected_paths`, and the URLs of requests that returned 4xx/5xx. Routes are compared as lower-case paths with no origin, method, query, fragment or trailing slash.
3. **Same symptom class:** the report shows at least one signal of the bug's class. A report's signals are its `oracle_id`, the assertion action of its failing step (all assertion actions if no step failed), `http-5xx` if a request returned 5xx, and `console-error` if the console logged an error.

If several bugs match, the first one not yet matched wins.

### Found

A matched bug is **found** when the matching report also reproduced in at least **4 of 5** replays (`evidence.reproduction`: `attempts >= 5` and `successes >= 4`). Matched but not reproduced counts toward *detection rate*, not *recall*.

### Labels for every report

| Label | Meaning |
|---|---|
| `match` | First report matching a bug. |
| `duplicate` | A later report of an already-matched bug. Counts as correct for precision; it shows up in *duplicate rate*. |
| `bonus` | Real bug, not in the manifest, **confirmed by a human** (via an override). Counts as correct. |
| `false_positive` | No match and not confirmed. |
| `needs_review` | No match, but it is in the same place as a manifest bug. Counts as a false positive until a human writes an override. |

### Overrides and second opinion

`benchmarks/overrides.json` lists `{report_id, decision, bug_id?, reviewer, note}`, with `decision` one of `match` (needs `bug_id`), `no_match`, `bonus`, `false_positive`. An override always beats the rule.

An optional LLM second opinion (`assign(..., second_opinion=fn)`) is asked only about `needs_review` reports and only about bugs in the same place. Its matches are labelled `source: second_opinion` so they can be audited. Scores reported publicly use the rule plus human overrides; the second opinion only helps reviewers find overrides to write.

## Metrics

Computed per split (dev and held-out are never mixed) by `metrics()` in `matching.py`.

| Metric | Formula |
|---|---|
| Recall | found bugs ÷ bugs in the split |
| Detection rate | matched bugs (any replay rate) ÷ bugs in the split |
| Precision | (match + duplicate + bonus reports) ÷ all reports |
| F1 | 2 · precision · recall ÷ (precision + recall) |
| False-positive rate | (false_positive + needs_review reports) ÷ all reports |
| Duplicate rate | duplicate reports ÷ (match + duplicate reports) |
| Per class / per family recall | found ÷ bugs, grouped by `class` / `family` |
| Classes proven | classes with at least one found bug |
| Clean-build false positives | reports on the clean build (see below), minus human-confirmed bonuses |

Run cost and time (time to first found bug, cost per found bug) are read from the run summary when present and reported alongside, not folded into the scores above.

## Clean-build false-positive procedure

1. Start each app with **no** bug flags (`BUGS=` unset; rig pages with `?clean`).
2. Run Argus with the same settings as the measured run.
3. Score with `--clean`: no manifest bug can match, so every report is a false positive unless a human marks it `bonus` (a real bug in the base app; fix it or record it).
4. Report the count per app next to the planted-build scores. A clean build should give **zero** reports.

## Held-out procedure

The held-out split measures whether Argus generalizes: different instances of the dev bug classes, in different places, that no detector was tuned against.

- **Where it lives:** a private `argus-heldout` repository, never this one. It holds `heldout.patch` (the planted bugs, behind the same `BUGS` flag mechanism), `manifest.json` (same schema, `split: held-out`, no `source`) and its own verification tests.
- **Who may read it:** the benchmark owner (Dev C). Anyone changing detectors, oracles, playbook checks or prompts must not read it, and no detector change may be made "to catch" a held-out bug. A held-out bug that Argus misses stays missed until the next held-out set.
- **Never copy** held-out bug details into this repo, issues, PRs, commit messages, prompts or specs.

### Running it

1. Start from a clean checkout of `main`.
2. Check that the patch still applies: `python benchmarks/scripts/heldout.py check <argus-heldout>`. If it does not, the owner rebases the patch onto the current apps.
3. Run the harness in held-out mode:
   `python benchmarks/scripts/run_benchmark.py --config benchmarks/configs/conduit.json --heldout <argus-heldout>`
   It applies the patch, hosts the patched app with the flags listed in the private manifest, runs and replays as usual, scores against the private manifest, and reverts the patch even if a run fails. Results are written with the flags shown as `(private)`.
4. Report held-out recall next to dev recall. Publish counts and per-family numbers only, not bug details.

`heldout.py apply` / `revert` do the same steps by hand. Neither prints the patch.

## Benchmark harness

`benchmarks/scripts/run_benchmark.py` turns one configuration into measured, repeatable numbers.

**Configurations** live in `benchmarks/configs/` (`conduit`, `helpdesk`, `shop`): the app folder, the bug flags, the spec Argus is given, the number of runs and the replays per finding. Specs describe intended behaviour only, never the planted bugs.

**What one benchmark does:**

1. Hosts `apps/<app>/app.py` in-process with exactly the configured flags (`--clean`: none), so the bugs that are on are known, not assumed. `--url` (with optional `--reset-url`) targets an app you started yourself instead.
2. For each of N runs: resets the app, runs `argus run` with seed `--seed + i` (exported as `ARGUS_SEED` and `PYTHONHASHSEED`), then replays every reported finding **5 times** in fresh contexts and saves the counts as `reproduction.json` in the run directory. The evidence gate's 3 replays decide what gets reported; these 5 decide what counts as **found**.
3. Scores each run, appends a `scoreboard_update` event to its `events.ndjson` (the dashboard scoreboard reads it), and aggregates.
4. Writes `benchmarks/runs/<name>-<mode>-<timestamp>/results.json` (every run, every metric, every report's label) and `results.md` (the slide table). `benchmarks/runs/` is git-ignored; to publish a table, commit it with `git add -f benchmarks/runs/<dir>/results.md`.

```
python benchmarks/scripts/run_benchmark.py --config benchmarks/configs/conduit.json
python benchmarks/scripts/run_benchmark.py --config benchmarks/configs/conduit.json --clean
python benchmarks/scripts/run_benchmark.py --config benchmarks/configs/conduit.json --heldout <argus-heldout>
```

Options: `--runs N` (default from the config), `--seed`, `--replays N` (0 skips the 5x replay; nothing then counts as found), `--output`.

**Seeds and determinism.** Model calls run at temperature 0 and the seed is recorded per run, but model output and page timing are not fully deterministic. That is why every metric is reported as mean and range over runs, never from a single run.

### Reported per run and as mean and range

Recall (overall and per family), detection rate, precision, F1, bonus findings, false positives and rate, duplicate rate, reproduction rate (replay successes ÷ replay attempts over all reports), route and journey coverage (A-07, from the run's state), flake rate (B-09, from `metrics.json` when the flake filter ran), time per run and cost per run (F-03 counters; falls back to summing `llm_call` events). Also, per bug, in how many runs it was found.

## Running the scorer

The harness calls the scorer; it also runs on its own:

```
python benchmarks/scripts/score.py --app sample-realworld --run artifacts/runs/<id>
python benchmarks/scripts/score.py --app sample-realworld --run <dir1> --run <dir2> --markdown
python benchmarks/scripts/score.py --app demo-shop --clean --reports <clean run>/reports/bug_reports.json
```

`--split held-out --manifest <private manifest>` scores the held-out split. `--emit` appends `scoreboard_update` events to the runs.

## Mutation check for exported tests

`benchmarks/scripts/mutation_check.py` shows whether the Playwright tests Argus exports actually catch bugs. It runs the exported suite once on the clean app, then once for each planted bug with only that bug's flag on. A bug is **caught** when at least one test that passed on clean fails with the bug on. A test that already fails on clean never counts as a catch.

```
cd artifacts/runs/<run_id>/tests && npm install && npx playwright install chromium
python benchmarks/scripts/mutation_check.py --suite artifacts/runs/<run_id>/tests
python benchmarks/scripts/mutation_check.py --suite <exported project> --bugs all
```

- By default the check covers the nine `BUG-FN-*` bugs of `sample-realworld` (PR-02, `buggy-v1`). `--bugs all` includes every dev bug of `--app`, and `--bugs BUG-FN-01,BUG-NW-01` picks bugs by ID.
- Each run starts `apps/<app>/app.py` on a free port with `BUGS=<flag>` (`BUGS=none` for clean). Tests run with one worker and no retries, so in-memory state and flakes don't skew the count.
- The results are written to `benchmarks/runs/mutation-check/mutation_check.{json,md}`; `--output` changes the folder. The headline is **"Tests catch N of M dev bugs"**. Catches are split between journey tests (`tests/generated`) and bug repro tests (`tests/repro`), because a repro test is written to fail on its own bug.
- Exit code: `0` means clean is fully green, `1` means clean is not fully green, and `2` means the check could not run (no `npx`, no suite, the app did not start, or no report). A bug whose run errored is reported as `ERROR`, not as missed.

## Sign-off

The rules above are frozen once all four teammates sign off. Changing them later means re-scoring every earlier run.

- [ ] Dev A
- [ ] Dev B
- [ ] Dev C (lead)
- [ ] Dev D

## Coverage metrics

`argus.coverage.compute_coverage` computes four orthogonal ratios in `[0.0, 1.0]` stored in `QAState.coverage` under `"route"`, `"form"`, `"spec_journey"`, and `"element_interaction"`. When any metric denominator is `0`, `covered = 0`, `total = 0`, and `ratio = 0.0`.

| Metric (`QAState.coverage` key) | Numerator | Denominator |
|---|---|---|
| `route` | Distinct normalized visited routes matching the denominator set. Sources: captured `AppGraphNode` URLs (`captured=True`), `page_discovered` event URLs, and executed `goto` step targets in non-`INCONCLUSIVE` `TestResult`s. | Manually listed routes for the target benchmark when supplied, otherwise the union of discovered routes from `AppGraph.nodes`, `AppGraph.adjacency`, `Spec` route candidates, and visited routes. |
| `form` | Distinct forms in the denominator set with at least one executed interactive step or Explorer action (`click`, `fill`, `hover`, `press`, `type_text`, `double_click`) targeting a control inside that form. | Manually listed form patterns when supplied, otherwise distinct discovered forms (`route::form_group` when captured with a node route, or `form_group` alone when page-less). |
| `spec_journey` | Distinct spec journey IDs in the denominator set whose `TestResult.verdict` is `"PASS"` or `"FAIL"` (`!= "INCONCLUSIVE"`). | Manually listed journey IDs when supplied, otherwise distinct IDs in `Spec.journeys` (falling back to `TestCase` items with `source="spec"`). |
| `element_interaction` | Distinct controls in the denominator set targeted by an executed interactive action (`click`, `fill`, `hover`, `press`, `type_text`, `double_click`) from Explorer `action` events or executed steps of non-`INCONCLUSIVE` `TestResult`s. | Manually listed element IDs or locators when supplied, otherwise unique `ElementCatalogEntry.id` values across captured `AppGraph.nodes` and `discovered_elements`. |

### Matching and execution rules

- **Route normalization and parameters:** URLs are canonicalized to their same-origin path (preserving `#/...` SPA hash routes and ignoring Explorer `#state-...` suffixes and trailing slashes). Benchmark path segments written as `:param` or `{param}` (for example `/article/:slug` and `/profile/:username`) match one non-empty path segment (`[^/]+`). Multiple concrete URLs matching the same parameterized benchmark route (for example `/article/welcome` and `/article/hello-argus`) count once toward `route.covered` so `covered <= total`.
- **Form matching and scoping:** Forms discovered on a captured page keep both `route` and `form_group`, preventing unnamed forms (`form-1` from `capture_element_catalog`) on different pages from colliding. Pattern syntax `<route_pattern>::<group_or_*>` matches a form whose normalized route matches `<route_pattern>` and whose `form_group` matches `<group_or_*>` (`*` matches any form on that route); a plain string `<group>` matches `form_group == <group>` directly. Interactions resolve on the active step/event route first before falling back globally.
- **Step execution cutoffs:** For `verdict == "PASS"` or `failed_step_index is None`, all steps are treated as executed. For `verdict == "FAIL"` with `failed_step_index == idx`, `steps[:idx + 1]` executed when `failure_kind == "assertion"` and `steps[:idx]` executed otherwise. `verdict == "INCONCLUSIVE"` results never count as covered routes, forms, journeys, or element interactions.
- **Semantic locator normalization:** Role locators compare identically regardless of quoting style (for example `role=button[name=Favorite]` matches `role=button[name="Favorite"]`).

## Benchmark denominators

When running against a known benchmark target, manually listed denominators come from the reference definition below (matching `argus.coverage.BENCHMARK_DENOMINATORS`):

### `conduit`

Canonical multi-route Conduit reference (aligned with `fixtures/app_graph.json` and `fixtures/spec.json`):

- **Routes (8):** `/`, `/login`, `/register`, `/feed`, `/article/:slug`, `/editor`, `/settings`, `/profile/:username`
- **Forms (5):** `/login::*`, `/register::*`, `/editor::*`, `/article/:slug::*`, `/settings::*`
- **Spec journeys & elements:** Determined per-run from `Spec.journeys` and the deduplicated interactive control catalog captured across explored pages (or overridden per suite in `CoverageDenominators`).

### `sample-realworld`

Starter Workbench single-page target (`apps/sample-realworld`):

- **Routes (1):** `/`
- **Forms (5):** `/::login-form`, `/::register-form`, `/::story-form`, `/::edit-form`, `/::comment-form`
- **Spec journeys & elements:** Determined per-run from `Spec.journeys` and the captured catalog.

```json
{
  "coverage_denominators": {
    "conduit": {
      "routes": [
        "/",
        "/login",
        "/register",
        "/feed",
        "/article/:slug",
        "/editor",
        "/settings",
        "/profile/:username"
      ],
      "forms": [
        "/login::*",
        "/register::*",
        "/editor::*",
        "/article/:slug::*",
        "/settings::*"
      ]
    },
    "sample-realworld": {
      "routes": [
        "/"
      ],
      "forms": [
        "/::login-form",
        "/::register-form",
        "/::story-form",
        "/::edit-form",
        "/::comment-form"
      ]
    }
  }
}
```

## `coverage_update` event payload

Coverage updates emit a validated F-01 `RunEvent` with `type = "coverage_update"`:

```json
{
  "covered": 14,
  "total": 29,
  "ratio": 0.482759,
  "phase": "test",
  "metrics": {
    "route": { "covered": 6, "total": 8, "ratio": 0.75, "source": "manual" },
    "form": { "covered": 2, "total": 5, "ratio": 0.4, "source": "manual" },
    "spec_journey": { "covered": 4, "total": 5, "ratio": 0.8, "source": "discovered" },
    "element_interaction": { "covered": 2, "total": 11, "ratio": 0.181818, "source": "discovered" }
  }
}
```

Top-level `"covered"` and `"total"` aggregate across all four metrics (`sum(m.covered)` and `sum(m.total)`), keeping compatibility with UI progress readers while `payload["metrics"]` exposes each measured dimension independently.
