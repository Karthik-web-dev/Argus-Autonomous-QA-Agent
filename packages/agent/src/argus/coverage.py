"""Run coverage computation and ``coverage_update`` event emission (A-07).

Computes four measured ratios from run outputs and optional benchmark
denominators defined in ``docs/benchmark.md``:
- ``route`` coverage (routes visited / listed or discovered routes)
- ``form`` coverage (forms interacted with / listed or discovered forms)
- ``spec_journey`` coverage (executed non-inconclusive spec journeys / total)
- ``element_interaction`` coverage (interacted controls / listed or catalogued controls)
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urljoin, urlsplit
from uuid import uuid4

from argus_contracts.artifacts import RunArtifactLayout
from argus_contracts.models import (
    AppGraph,
    ElementCatalogEntry,
    RunEvent,
    Spec,
    Step,
    TestCase,
    TestResult,
)
from pydantic import BaseModel, ConfigDict, Field

from argus.interfaces import EventBus

INTERACTION_ACTIONS: frozenset[str] = frozenset(
    {"click", "fill", "hover", "press", "type_text", "double_click"}
)

_EXPLORER_STATE_SUFFIX_RE = re.compile(r"#state-[0-9a-fA-F]+$")
_PARAM_SEGMENT_RE = re.compile(r"^(:[A-Za-z_][A-Za-z0-9_]*|\{[A-Za-z_][A-Za-z0-9_]*\})$")
_ROLE_LOCATOR_RE = re.compile(
    r"^role=(?P<role>[^\s\[]+)(?:\[name=(?P<name>.+?)\])?(?:\s*>>\s*nth=(?P<nth>\d+))?$"
)


class CoverageDenominators(BaseModel):
    """Optional manually listed denominators overriding discovered baselines."""

    model_config = ConfigDict(extra="forbid")

    routes: tuple[str, ...] | None = None
    forms: tuple[str, ...] | None = None
    spec_journeys: tuple[str, ...] | None = None
    elements: tuple[str, ...] | None = None


BENCHMARK_DENOMINATORS: dict[str, CoverageDenominators] = {
    "conduit": CoverageDenominators(
        routes=(
            "/",
            "/login",
            "/register",
            "/feed",
            "/article/:slug",
            "/editor",
            "/settings",
            "/profile/:username",
        ),
        forms=(
            "/login::*",
            "/register::*",
            "/editor::*",
            "/article/:slug::*",
            "/settings::*",
        ),
    ),
    "sample-realworld": CoverageDenominators(
        routes=("/",),
        forms=("/::login-form", "/::register-form", "/::story-form", "/::edit-form", "/::comment-form"),
    ),
}


class MetricCoverage(BaseModel):
    """Measured coverage fraction for a single coverage dimension."""

    model_config = ConfigDict(extra="forbid")

    name: Literal["route", "form", "spec_journey", "element_interaction"]
    covered: int = Field(ge=0)
    total: int = Field(ge=0)
    ratio: float = Field(ge=0.0, le=1.0)
    covered_items: tuple[str, ...] = ()
    denominator_items: tuple[str, ...] = ()
    denominator_source: Literal["manual", "discovered"] = "discovered"

    def to_event_dict(self, *, include_items: bool = False) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "covered": self.covered,
            "total": self.total,
            "ratio": self.ratio,
            "source": self.denominator_source,
        }
        if include_items:
            payload["covered_items"] = list(self.covered_items)
            payload["denominator_items"] = list(self.denominator_items)
        return payload


class CoverageReport(BaseModel):
    """Aggregated four-metric coverage report for an Argus run."""

    model_config = ConfigDict(extra="forbid")

    route: MetricCoverage
    form: MetricCoverage
    spec_journey: MetricCoverage
    element_interaction: MetricCoverage

    def metrics(self) -> tuple[MetricCoverage, ...]:
        return (self.route, self.form, self.spec_journey, self.element_interaction)

    def overall_counts(self) -> tuple[int, int, float]:
        covered = sum(item.covered for item in self.metrics())
        total = sum(item.total for item in self.metrics())
        ratio = covered / total if total > 0 else 0.0
        return covered, total, ratio

    def as_state_dict(self) -> dict[str, float]:
        """Return ratio mapping compatible with ``QAState.coverage``."""
        return {item.name: item.ratio for item in self.metrics()}

    def to_event_payload(
        self,
        *,
        phase: str = "summary",
        include_items: bool = False,
        extra: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        covered, total, ratio = self.overall_counts()
        payload: dict[str, Any] = {
            "covered": covered,
            "total": total,
            "ratio": ratio,
            "phase": phase,
            "metrics": {
                item.name: item.to_event_dict(include_items=include_items)
                for item in self.metrics()
            },
        }
        if extra:
            payload.update(extra)
        return payload


def load_benchmark_denominators(
    target_name: str,
    *,
    benchmark_doc: str | Path | None = None,
) -> CoverageDenominators:
    """Load denominators for a named benchmark target (defaults to built-ins)."""
    key = target_name.strip().lower()
    if benchmark_doc is not None:
        doc_path = Path(benchmark_doc)
        text = doc_path.read_text(encoding="utf-8")
        parsed = _parse_benchmark_json(text)
        if key in parsed:
            return CoverageDenominators.model_validate(parsed[key])
    if key in BENCHMARK_DENOMINATORS:
        return BENCHMARK_DENOMINATORS[key]
    available = ", ".join(sorted(BENCHMARK_DENOMINATORS))
    raise KeyError(f"Unknown benchmark target {target_name!r}; expected one of: {available}")


def _parse_benchmark_json(markdown: str) -> dict[str, Any]:
    for match in re.finditer(r"```json\s*(\{.*?\})\s*```", markdown, flags=re.DOTALL):
        try:
            data = json.loads(match.group(1))
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict) and isinstance(data.get("coverage_denominators"), dict):
            return {k.lower(): v for k, v in data["coverage_denominators"].items()}
    return {}


def _origin_key(url: str) -> tuple[str, str, int | None] | None:
    parts = urlsplit(url)
    if parts.scheme.lower() not in {"http", "https"} or not parts.netloc:
        return None
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    port = parts.port
    if port == (443 if scheme == "https" else 80):
        port = None
    return scheme, host, port


def normalize_route(url_or_path: str | None, *, base_url: str | None = None) -> str | None:
    """Normalize a URL or path to its canonical same-origin route path."""
    raw = str(url_or_path or "").strip()
    if not raw or raw.startswith(("javascript:", "mailto:", "tel:", "data:")):
        return None
    raw = _EXPLORER_STATE_SUFFIX_RE.sub("", raw)
    if raw.startswith("#/"):
        path = urlsplit(raw[1:]).path
        return "/" if path in {"", "/"} else "/" + path.strip("/")
    parsed = urlsplit(raw)
    if parsed.scheme or parsed.netloc:
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
            return None
        if base_url is not None:
            base_origin = _origin_key(base_url)
            target_origin = _origin_key(raw)
            if base_origin is not None and target_origin != base_origin:
                return None
    elif base_url is not None and not raw.startswith("?"):
        joined = urljoin(base_url, raw)
        parsed = urlsplit(joined)
        fragment = _EXPLORER_STATE_SUFFIX_RE.sub("", parsed.fragment)
        if parsed.path in {"", "/"} and fragment.startswith("/"):
            path = urlsplit(fragment).path
            return "/" if path in {"", "/"} else "/" + path.strip("/")
        path = parsed.path or "/"
        return "/" if path == "/" else "/" + path.strip("/")

    fragment = _EXPLORER_STATE_SUFFIX_RE.sub("", parsed.fragment)
    if parsed.path in {"", "/"} and fragment.startswith("/"):
        path = urlsplit(fragment).path
    else:
        path = parsed.path or "/"
    if not path.startswith("/"):
        path = "/" + path
    return "/" if path == "/" else "/" + path.strip("/")


@lru_cache(maxsize=256)
def _compile_route_pattern(pattern: str) -> re.Pattern[str]:
    norm = normalize_route(pattern) or "/"
    if norm == "/":
        return re.compile(r"^/$")
    segments = [seg for seg in norm.split("/") if seg]
    regex_parts: list[str] = []
    for seg in segments:
        if _PARAM_SEGMENT_RE.match(seg):
            regex_parts.append(r"[^/]+")
        else:
            regex_parts.append(re.escape(seg))
    return re.compile("^/" + "/".join(regex_parts) + "$")


def route_matches(visited_route: str, listed_pattern: str) -> bool:
    """Return True when ``visited_route`` matches exact or parameterized ``listed_pattern``."""
    norm_visited = normalize_route(visited_route)
    norm_pattern = normalize_route(listed_pattern)
    if norm_visited is None or norm_pattern is None:
        return False
    if norm_visited == norm_pattern:
        return True
    return bool(_compile_route_pattern(norm_pattern).match(norm_visited))


def _canonical_role_locator(locator: str) -> tuple[str, str, int | None] | None:
    match = _ROLE_LOCATOR_RE.match(locator.strip())
    if not match:
        return None
    role = match.group("role").casefold()
    raw_name = match.group("name")
    name = ""
    if raw_name is not None:
        stripped = raw_name.strip()
        if stripped.startswith('"') and stripped.endswith('"'):
            try:
                name = str(json.loads(stripped))
            except json.JSONDecodeError:
                name = stripped[1:-1]
        elif stripped.startswith("'") and stripped.endswith("'"):
            name = stripped[1:-1]
        else:
            name = stripped
    nth = int(match.group("nth")) if match.group("nth") is not None else None
    return role, name, nth


def _locators_match(action_locator: str, element_locator: str) -> bool:
    left = action_locator.strip()
    right = element_locator.strip()
    if not left or not right:
        return False
    if left == right:
        return True
    parsed_left = _canonical_role_locator(left)
    parsed_right = _canonical_role_locator(right)
    if parsed_left is None or parsed_right is None:
        return False
    l_role, l_name, l_nth = parsed_left
    r_role, r_name, r_nth = parsed_right
    if l_role != r_role or l_name != r_name:
        return False
    if l_nth is None and r_nth is None:
        return True
    if l_nth is not None and r_nth is not None:
        return l_nth == r_nth
    # Allow matching an explicit nth=0 locator when action omits nth (and vice versa).
    return (l_nth if l_nth is not None else r_nth) == 0


@dataclass(frozen=True)
class _IndexedElement:
    element: ElementCatalogEntry
    route: str | None
    form_key: str | None


@dataclass(frozen=True)
class _IndexedForm:
    key: str
    route: str | None
    form_group: str


@dataclass(frozen=True)
class _RecordedInteraction:
    route: str | None
    locator: str
    element_id: str | None = None


def _form_key(route: str | None, form_group: str) -> str:
    return f"{route}::{form_group}" if route is not None else form_group


def _form_matches(form: _IndexedForm, listed_pattern: str) -> bool:
    pat = listed_pattern.strip()
    if not pat:
        return False
    if "::" in pat:
        route_pat, group_pat = pat.split("::", 1)
        if form.route is None or not route_matches(form.route, route_pat):
            return False
        return group_pat == "*" or form.form_group == group_pat
    if form.key == pat or form.form_group == pat:
        return True
    return bool(
        form.route is not None
        and re.fullmatch(r"form-\d+", form.form_group)
        and route_matches(form.route, f"/{pat.lstrip('/')}")
    )


def _infer_base_url(
    target_url: str | None,
    graph: AppGraph,
    parsed_events: Sequence[RunEvent],
) -> str | None:
    if target_url:
        return target_url
    for node in graph.nodes:
        if _origin_key(node.url) is not None:
            return node.url
    for url in graph.adjacency:
        if _origin_key(url) is not None:
            return url
    for event in parsed_events:
        if event.type == "run_started" and event.payload.get("target_url"):
            url = str(event.payload["target_url"])
            if _origin_key(url) is not None:
                return url
        if event.type in {"page_discovered", "action"} and event.payload.get("url"):
            url = str(event.payload["url"])
            if _origin_key(url) is not None:
                return url
    return None


def _parse_events(
    events: Sequence[RunEvent | Mapping[str, Any]],
    action_events: Sequence[Mapping[str, Any]],
) -> tuple[list[RunEvent], list[Mapping[str, Any]]]:
    parsed_events: list[RunEvent] = []
    extra_actions: list[Mapping[str, Any]] = []
    for item in events:
        if isinstance(item, RunEvent):
            parsed_events.append(item)
        elif isinstance(item, Mapping):
            parsed_events.append(RunEvent.model_validate(item))
    for act in action_events:
        if isinstance(act, Mapping):
            extra_actions.append(act)
    return parsed_events, extra_actions


def _executed_steps_for_result(
    result: TestResult,
    cases_by_id: Mapping[str, TestCase],
) -> list[Step]:
    if result.verdict == "INCONCLUSIVE":
        return []
    case = cases_by_id.get(result.test_id)
    steps = list(result.evidence.steps) if result.evidence.steps else (list(case.steps) if case else [])
    if result.verdict == "PASS" or result.evidence.failed_step_index is None:
        return steps
    idx = result.evidence.failed_step_index
    if result.evidence.failure_kind == "assertion":
        return steps[: idx + 1]
    return steps[:idx]


def _ordered_unique(items: Iterable[str]) -> tuple[str, ...]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return tuple(out)


def _extract_spec_routes(spec: Spec | None, *, base_url: str | None) -> list[str]:
    if spec is None:
        return []
    routes: list[str] = []
    for journey in spec.journeys:
        for step in journey.steps:
            if step.action == "goto":
                norm = normalize_route(step.value or step.locator, base_url=base_url)
                if norm is not None:
                    routes.append(norm)
    return routes


def compute_coverage(
    *,
    app_graph: AppGraph | Mapping[str, Any] | None = None,
    discovered_elements: Sequence[ElementCatalogEntry | Mapping[str, Any]] = (),
    spec: Spec | Mapping[str, Any] | None = None,
    test_cases: Sequence[TestCase | Mapping[str, Any]] = (),
    test_results: Sequence[TestResult | Mapping[str, Any]] = (),
    events: Sequence[RunEvent | Mapping[str, Any]] = (),
    action_events: Sequence[Mapping[str, Any]] = (),
    denominators: CoverageDenominators | None = None,
    target_url: str | None = None,
) -> CoverageReport:
    """Compute route, form, spec-journey, and element-interaction coverage ratios."""
    graph = app_graph if isinstance(app_graph, AppGraph) else (
        AppGraph.model_validate(app_graph) if app_graph is not None else AppGraph()
    )
    parsed_spec = spec if isinstance(spec, Spec) else (
        Spec.model_validate(spec) if spec is not None else None
    )
    cases = [
        item if isinstance(item, TestCase) else TestCase.model_validate(item)
        for item in test_cases
    ]
    results = [
        item if isinstance(item, TestResult) else TestResult.model_validate(item)
        for item in test_results
    ]
    raw_elements = [
        item if isinstance(item, ElementCatalogEntry) else ElementCatalogEntry.model_validate(item)
        for item in discovered_elements
    ]
    parsed_events, extra_actions = _parse_events(events, action_events)
    base_url = _infer_base_url(target_url, graph, parsed_events)
    denoms = denominators or CoverageDenominators()

    # 1. Index captured elements and forms while preserving page context.
    indexed_elements: list[_IndexedElement] = []
    catalog_by_id: dict[str, ElementCatalogEntry] = {}
    elements_by_route: dict[str, list[_IndexedElement]] = {}
    discovered_forms_map: dict[str, _IndexedForm] = {}

    for node in graph.nodes:
        if not node.captured:
            continue
        node_route = normalize_route(node.url, base_url=base_url)
        for element in node.elements:
            catalog_by_id.setdefault(element.id, element)
            form_key = _form_key(node_route, element.form_group) if element.form_group else None
            indexed = _IndexedElement(element=element, route=node_route, form_key=form_key)
            indexed_elements.append(indexed)
            if node_route is not None:
                elements_by_route.setdefault(node_route, []).append(indexed)
            if element.form_group and form_key is not None and form_key not in discovered_forms_map:
                discovered_forms_map[form_key] = _IndexedForm(
                    key=form_key, route=node_route, form_group=element.form_group
                )

    for element in raw_elements:
        if element.id not in catalog_by_id:
            catalog_by_id[element.id] = element
            form_key = element.form_group if element.form_group else None
            indexed = _IndexedElement(element=element, route=None, form_key=form_key)
            indexed_elements.append(indexed)
            if element.form_group and form_key is not None and form_key not in discovered_forms_map:
                discovered_forms_map[form_key] = _IndexedForm(
                    key=form_key, route=None, form_group=element.form_group
                )
        elif element.form_group and not any(
            item.form_group == element.form_group for item in discovered_forms_map.values()
        ):
            form_key = element.form_group
            discovered_forms_map[form_key] = _IndexedForm(
                key=form_key, route=None, form_group=element.form_group
            )

    # 2. Collect visited routes, discovered routes, and executed interactions.
    visited_routes_raw: list[str] = []
    discovered_routes_raw: list[str] = []

    for node in graph.nodes:
        norm = normalize_route(node.url, base_url=base_url)
        if norm is not None:
            discovered_routes_raw.append(norm)
            if node.captured:
                visited_routes_raw.append(norm)

    for source_url, targets in graph.adjacency.items():
        source_norm = normalize_route(source_url, base_url=base_url)
        if source_norm is not None:
            discovered_routes_raw.append(source_norm)
        for target in targets:
            target_norm = normalize_route(target, base_url=base_url)
            if target_norm is not None:
                discovered_routes_raw.append(target_norm)

    discovered_routes_raw.extend(_extract_spec_routes(parsed_spec, base_url=base_url))

    interactions: list[_RecordedInteraction] = []
    for event in parsed_events:
        if event.type == "page_discovered":
            norm = normalize_route(str(event.payload.get("url") or ""), base_url=base_url)
            if norm is not None:
                visited_routes_raw.append(norm)
                discovered_routes_raw.append(norm)
        elif event.type == "action":
            act_name = str(event.payload.get("action") or "").strip()
            act_route = normalize_route(
                str(event.payload.get("url") or "") or None, base_url=base_url
            )
            if act_route is not None:
                visited_routes_raw.append(act_route)
                discovered_routes_raw.append(act_route)
            if act_name in INTERACTION_ACTIONS:
                locator = str(event.payload.get("locator") or "").strip()
                element_id = event.payload.get("element_id")
                interactions.append(
                    _RecordedInteraction(
                        route=act_route,
                        locator=locator,
                        element_id=str(element_id) if element_id else None,
                    )
                )

    for act in extra_actions:
        act_name = str(act.get("action") or "").strip()
        act_route = normalize_route(str(act.get("url") or "") or None, base_url=base_url)
        if act_route is not None:
            visited_routes_raw.append(act_route)
            discovered_routes_raw.append(act_route)
        if act_name in INTERACTION_ACTIONS:
            locator = str(act.get("locator") or "").strip()
            element_id = act.get("element_id")
            interactions.append(
                _RecordedInteraction(
                    route=act_route,
                    locator=locator,
                    element_id=str(element_id) if element_id else None,
                )
            )

    cases_by_id = {case.id: case for case in cases}
    if parsed_spec is not None:
        for journey in parsed_spec.journeys:
            cases_by_id.setdefault(journey.id, journey)

    default_route = normalize_route(base_url, base_url=base_url)
    for result in results:
        steps = _executed_steps_for_result(result, cases_by_id)
        if not steps:
            continue
        current_route = default_route
        # Security checks open guessed URLs (/account, say). A 404 is not a page of the app.
        missing = {normalize_route(item.url, base_url=base_url) for item in result.evidence.network
                   if item.status == 404 and item.resource_type in (None, "document")}
        for step in steps:
            if step.action == "goto":
                target = normalize_route(step.value or step.locator, base_url=base_url)
                if target is not None:
                    current_route = target
                    if target not in missing:
                        visited_routes_raw.append(target)
                        discovered_routes_raw.append(target)
            elif step.action in INTERACTION_ACTIONS and step.locator.strip():
                interactions.append(
                    _RecordedInteraction(route=current_route, locator=step.locator.strip())
                )

    visited_routes = _ordered_unique(visited_routes_raw)
    discovered_routes = _ordered_unique([*discovered_routes_raw, *visited_routes])

    # 3. Resolve interactions to forms and catalog controls.
    interacted_form_keys: set[str] = set()
    interacted_element_ids: set[str] = set()
    interacted_locators: list[str] = []

    for interaction in interactions:
        if interaction.locator:
            interacted_locators.append(interaction.locator)
        candidates: list[_IndexedElement] = []
        if interaction.route is not None and interaction.route in elements_by_route:
            candidates.extend(elements_by_route[interaction.route])
        candidates.extend(indexed_elements)

        matched_element = False
        matched_form = False
        for idx_el in candidates:
            id_matches = bool(interaction.element_id and idx_el.element.id == interaction.element_id)
            loc_matches = bool(
                interaction.locator and _locators_match(interaction.locator, idx_el.element.semantic_locator)
            )
            direct_id_loc = bool(interaction.locator and interaction.locator == idx_el.element.id)
            if not (id_matches or loc_matches or direct_id_loc):
                continue
            interacted_element_ids.add(idx_el.element.id)
            matched_element = True
            if idx_el.form_key is not None:
                interacted_form_keys.add(idx_el.form_key)
                matched_form = True
            # Prefer page-scoped match on first hit when route is known.
            if interaction.route is not None and idx_el.route == interaction.route:
                break
            if matched_element and matched_form:
                break

    # 4. Route coverage metric.
    if denoms.routes is not None:
        listed_routes = _ordered_unique(
            norm for item in denoms.routes if (norm := normalize_route(item)) is not None
        )
        covered_routes = tuple(
            listed
            for listed in listed_routes
            if any(route_matches(visited, listed) for visited in visited_routes)
        )
        route_metric = MetricCoverage(
            name="route",
            covered=len(covered_routes),
            total=len(listed_routes),
            ratio=len(covered_routes) / len(listed_routes) if listed_routes else 0.0,
            covered_items=covered_routes,
            denominator_items=listed_routes,
            denominator_source="manual",
        )
    else:
        covered_routes = tuple(r for r in discovered_routes if r in visited_routes)
        route_metric = MetricCoverage(
            name="route",
            covered=len(covered_routes),
            total=len(discovered_routes),
            ratio=len(covered_routes) / len(discovered_routes) if discovered_routes else 0.0,
            covered_items=covered_routes,
            denominator_items=discovered_routes,
            denominator_source="discovered",
        )

    # 5. Form coverage metric.
    if denoms.forms is not None:
        listed_forms = _ordered_unique(f.strip() for f in denoms.forms if f.strip())
        interacted_forms = [
            form for key, form in discovered_forms_map.items() if key in interacted_form_keys
        ]
        covered_forms = tuple(
            pat
            for pat in listed_forms
            if any(_form_matches(form, pat) for form in interacted_forms)
        )
        form_metric = MetricCoverage(
            name="form",
            covered=len(covered_forms),
            total=len(listed_forms),
            ratio=len(covered_forms) / len(listed_forms) if listed_forms else 0.0,
            covered_items=covered_forms,
            denominator_items=listed_forms,
            denominator_source="manual",
        )
    else:
        discovered_form_keys = tuple(discovered_forms_map.keys())
        covered_forms = tuple(key for key in discovered_form_keys if key in interacted_form_keys)
        form_metric = MetricCoverage(
            name="form",
            covered=len(covered_forms),
            total=len(discovered_form_keys),
            ratio=len(covered_forms) / len(discovered_form_keys) if discovered_form_keys else 0.0,
            covered_items=covered_forms,
            denominator_items=discovered_form_keys,
            denominator_source="discovered",
        )

    # 6. Spec-journey coverage metric.
    executed_journey_ids = {
        result.test_id for result in results if result.verdict != "INCONCLUSIVE"
    }
    if denoms.spec_journeys is not None:
        journey_denom = _ordered_unique(j.strip() for j in denoms.spec_journeys if j.strip())
        journey_source: Literal["manual", "discovered"] = "manual"
    else:
        if parsed_spec is not None and parsed_spec.journeys:
            journey_denom = _ordered_unique(j.id for j in parsed_spec.journeys)
        else:
            journey_denom = _ordered_unique(
                case.id for case in cases if case.source == "spec"
            )
        journey_source = "discovered"
    covered_journeys = tuple(j_id for j_id in journey_denom if j_id in executed_journey_ids)
    spec_journey_metric = MetricCoverage(
        name="spec_journey",
        covered=len(covered_journeys),
        total=len(journey_denom),
        ratio=len(covered_journeys) / len(journey_denom) if journey_denom else 0.0,
        covered_items=covered_journeys,
        denominator_items=journey_denom,
        denominator_source=journey_source,
    )

    # 7. Element-interaction coverage metric.
    if denoms.elements is not None:
        listed_elements = _ordered_unique(e.strip() for e in denoms.elements if e.strip())
        covered_element_items = tuple(
            target
            for target in listed_elements
            if target in interacted_element_ids
            or (
                target in catalog_by_id
                and catalog_by_id[target].id in interacted_element_ids
            )
            or any(_locators_match(loc, target) for loc in interacted_locators)
            or any(
                el_id in interacted_element_ids
                and _locators_match(catalog_by_id[el_id].semantic_locator, target)
                for el_id in catalog_by_id
            )
        )
        element_metric = MetricCoverage(
            name="element_interaction",
            covered=len(covered_element_items),
            total=len(listed_elements),
            ratio=len(covered_element_items) / len(listed_elements) if listed_elements else 0.0,
            covered_items=covered_element_items,
            denominator_items=listed_elements,
            denominator_source="manual",
        )
    else:
        discovered_element_ids = tuple(catalog_by_id.keys())
        covered_element_items = tuple(
            el_id for el_id in discovered_element_ids if el_id in interacted_element_ids
        )
        element_metric = MetricCoverage(
            name="element_interaction",
            covered=len(covered_element_items),
            total=len(discovered_element_ids),
            ratio=(
                len(covered_element_items) / len(discovered_element_ids)
                if discovered_element_ids
                else 0.0
            ),
            covered_items=covered_element_items,
            denominator_items=discovered_element_ids,
            denominator_source="discovered",
        )

    return CoverageReport(
        route=route_metric,
        form=form_metric,
        spec_journey=spec_journey_metric,
        element_interaction=element_metric,
    )


def build_coverage_event(
    report: CoverageReport,
    *,
    run_id: str,
    agent: str = "supervisor",
    phase: str = "summary",
    correlation_id: str | None = None,
    include_items: bool = False,
    extra: Mapping[str, Any] | None = None,
) -> RunEvent:
    """Create a schema-validated ``coverage_update`` ``RunEvent``."""
    return RunEvent(
        id=uuid4().hex,
        run_id=run_id,
        agent=agent,
        correlation_id=correlation_id or run_id,
        type="coverage_update",
        payload=report.to_event_payload(
            phase=phase,
            include_items=include_items,
            extra=extra,
        ),
    )


def emit_coverage_update(
    report: CoverageReport,
    *,
    run_id: str,
    event_bus: EventBus | None = None,
    layout: RunArtifactLayout | None = None,
    agent: str = "supervisor",
    phase: str = "summary",
    correlation_id: str | None = None,
    include_items: bool = False,
    extra: Mapping[str, Any] | None = None,
) -> RunEvent:
    """Validate and emit a ``coverage_update`` event through EventBus and/or layout."""
    event = build_coverage_event(
        report,
        run_id=run_id,
        agent=agent,
        phase=phase,
        correlation_id=correlation_id,
        include_items=include_items,
        extra=extra,
    )
    if event_bus is not None:
        event_bus.emit(event)
    elif layout is not None:
        layout.append_event(event)
    return event


def _read_ndjson_events(events_path: Path) -> list[RunEvent]:
    if not events_path.is_file():
        return []
    events: list[RunEvent] = []
    for line in events_path.read_text(encoding="utf-8").splitlines():
        raw = line.strip()
        if not raw:
            continue
        events.append(RunEvent.model_validate_json(raw))
    return events


def compute_coverage_for_run(
    run_dir: str | Path,
    *,
    denominators: CoverageDenominators | None = None,
) -> CoverageReport:
    """Compute coverage from persisted artifacts in ``runs/<run_id>/``."""
    root = Path(run_dir)
    state_data: dict[str, Any] = {}
    state_path = root / "state.json"
    if state_path.is_file():
        state_data = json.loads(state_path.read_text(encoding="utf-8"))

    app_graph_data: Any = state_data.get("app_graph")
    if app_graph_data is None and (root / "app_graph.json").is_file():
        app_graph_data = json.loads((root / "app_graph.json").read_text(encoding="utf-8"))

    meta_target: str | None = state_data.get("target_url")
    if meta_target is None and (root / "run.json").is_file():
        meta = json.loads((root / "run.json").read_text(encoding="utf-8"))
        meta_target = meta.get("target_url")

    events = _read_ndjson_events(root / "events.ndjson")

    return compute_coverage(
        app_graph=app_graph_data,
        discovered_elements=state_data.get("discovered_elements", ()),
        spec=state_data.get("spec"),
        test_cases=state_data.get("test_cases", ()),
        test_results=state_data.get("test_results", ()),
        events=events,
        denominators=denominators,
        target_url=str(meta_target) if meta_target else None,
    )


__all__ = [
    "BENCHMARK_DENOMINATORS",
    "INTERACTION_ACTIONS",
    "CoverageDenominators",
    "CoverageReport",
    "MetricCoverage",
    "build_coverage_event",
    "compute_coverage",
    "compute_coverage_for_run",
    "emit_coverage_update",
    "load_benchmark_denominators",
    "normalize_route",
    "route_matches",
]
