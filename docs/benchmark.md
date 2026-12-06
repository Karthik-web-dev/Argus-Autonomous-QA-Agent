# Benchmark protocol

The benchmark tracks seeded bugs independently from agent findings. `benchmarks/manifest.json` is the source of truth for bug IDs, expected signals, affected journeys, and severity. Keep expected labels out of the agent prompt and runtime inputs.

Record each run as JSON under `benchmarks/runs/`, then score precision, recall, F1, reproducibility, and generated-test pass rate with `benchmarks/scripts/score.py`. A bug counts as found only when a reported finding maps to its manifest ID and passes the configured evidence gate. Do not report benchmark figures until runs have been reviewed against ground truth.

The starter manifest contains 25 reserved entries; replace each placeholder with a verified planted defect before using it to claim coverage.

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
- **Forms (2):** `/::login-form`, `/::story-form`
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
        "/::story-form"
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
