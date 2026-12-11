"""LangGraph orchestration for the contract-defined QA roles.

Phases run in order; the test phase fans out to parallel workers with LangGraph ``Send``
(D-06), and their results merge through append-only reducers.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import nullcontext
from itertools import pairwise
from pathlib import Path
from typing import Annotated, Any, TypedDict
from uuid import uuid4

from argus_contracts.artifacts import RunArtifactLayout
from argus_contracts.models import (
    AppGraph,
    BugReport,
    ElementCatalogEntry,
    Evidence,
    Finding,
    GateResult,
    QAState,
    RunEvent,
    Spec,
    TestCase,
    TestResult,
    VerificationResult,
)

from argus.spec.grounding import split_grounded


def _attach_other_screencasts(reports: list[BugReport], findings: list[Finding],
                              evidence: dict[str, Evidence]) -> list[BugReport]:
    """Merge reports of the same bug and attach one screencast from each other test that hit it."""
    from argus.reporter.deduplicator import deduplicate_findings
    from argus.reporter.document import merge_reports

    by_member: dict[str, list[Finding]] = {}
    for group in deduplicate_findings(findings, evidence):
        for item in group:
            by_member.setdefault(item.id, group)
    out = []
    for report in reports:
        group = by_member.get(report.evidence.finding_id or "", [])
        seen = {report.replay_ref.path} if report.replay_ref else set()
        extra = []
        for item in group:
            ref = item.replay_ref
            if ref is not None and ref.path not in seen:
                seen.add(ref.path)
                extra.append(ref)
        out.append(report.model_copy(update={"also_seen": extra}) if extra else report)
    return merge_reports(out)


PHASES = (
    ("parse_spec", "spec_parser"),
    ("explore", "explorer"),
    ("generate_tests", "playbook"),
    ("bind", "binder"),
    ("test", "tester"),
    ("oracles", "oracle"),
    ("gate", "gate"),
    ("red_team", "red_team"),
    ("dedupe", "deduplicator"),
    ("report", "reporter"),
    ("export", "exporter"),
)

# Every persisted state field has exactly one phase owner. This mirrors the
# single-writer contract in issues.md §2.6 and prevents later graph expansion
# from silently allowing two phases to overwrite one another.
STATE_WRITERS = {
    "spec": "parse_spec",
    "app_graph": "explore",
    "discovered_elements": "explore",
    "generated_test_cases": "generate_tests",
    "test_cases": "bind",
    "binding_results": "bind",
    "test_results": "test",
    "test_worker_timings": "test",
    "findings": "oracles",
    "evidence_by_finding": "oracles",
    "gates": "gate",
    "gated_evidence_by_finding": "gate",
    "accepted_finding_ids": "gate",
    "rejected_finding_ids": "gate",
    "verifications": "red_team",
    "verified_finding_ids": "red_team",
    "deduplicated_findings": "dedupe",
    "bugs_found": "report",
    "exports": "export",
}


def _merge_unique(key: str):
    """Append-only reducer: parallel workers each add their own items, never overwrite.

    Items whose ``key`` is already present are dropped, so a worker re-run on resume
    cannot duplicate results.
    """
    def merge(left: list[dict[str, Any]] | None, right: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
        merged = list(left or [])
        seen = {item[key] for item in merged}
        for item in right or []:
            if item[key] not in seen:
                seen.add(item[key])
                merged.append(item)
        return merged

    merge.__name__ = f"merge_unique_by_{key}"
    return merge


def _case_cost(case: dict[str, Any]) -> int:
    """Rough execution cost of a case, for balancing shards: one navigation plus its steps."""
    return 1 + len(case.get("steps") or [])


def plan_shards(cases: list[dict[str, Any]], workers: int) -> list[list[dict[str, Any]]]:
    """Split cases across at most ``workers`` shards, longest first onto the lightest shard.

    Deterministic for a given case list, so a resumed run re-creates the same shards.
    """
    count = max(1, min(workers, len(cases)))
    shards: list[list[dict[str, Any]]] = [[] for _ in range(count)]
    loads = [0] * count
    for case in sorted(cases, key=_case_cost, reverse=True):  # stable: ties keep plan order
        lightest = loads.index(min(loads))
        shards[lightest].append(case)
        loads[lightest] += _case_cost(case)
    return shards


class SupervisorState(TypedDict, total=False):
    """JSON-serializable graph state; each phase owns its result fields."""

    run_id: str
    target_url: str
    spec_description: str
    output_dir: str
    explicit_journeys: list[dict[str, Any]]
    spec: dict[str, Any]
    app_graph: dict[str, Any]
    discovered_elements: list[dict[str, Any]]
    generated_test_cases: list[dict[str, Any]]
    test_cases: list[dict[str, Any]]
    binding_results: list[dict[str, Any]]
    # Written by every parallel test worker, merged by test id.
    test_results: Annotated[list[dict[str, Any]], _merge_unique("test_id")]
    test_worker_timings: Annotated[list[dict[str, Any]], _merge_unique("worker_id")]
    findings: list[dict[str, Any]]
    deduplicated_findings: list[dict[str, Any]]
    evidence_by_finding: dict[str, dict[str, Any]]
    gated_evidence_by_finding: dict[str, dict[str, Any]]
    gates: list[dict[str, Any]]
    accepted_finding_ids: list[str]
    rejected_finding_ids: list[str]
    verifications: list[dict[str, Any]]
    verified_finding_ids: list[str]
    bugs_found: list[dict[str, Any]]
    exports: list[str]
    # Inputs of one parallel test worker (its Send payload); never written to the state.
    worker_id: int
    worker_count: int
    shard: list[dict[str, Any]]


def build_supervisor_graph(components: Mapping[str, Any], layout: RunArtifactLayout, *, checkpointer=None,
                           test_workers: int | None = None):
    """Build the single-writer graph around role Protocol instances.

    The registry is resolved before graph construction. A graph therefore has a
    stable component set for its lifetime, while each state field is written by
    exactly one phase as specified by the QAState ownership table. The test phase
    runs as ``test_workers`` parallel workers (default ``ARGUS_TEST_CONCURRENCY``);
    1 runs every case in one worker, in order.
    """
    from langgraph.graph import END, START, StateGraph
    from langgraph.types import Send

    if test_workers is None:
        from argus.config import settings

        test_workers = settings.test_concurrency
    if test_workers < 1:
        raise ValueError("test_workers must be at least 1")

    required = {role for _, role in PHASES if role != "deduplicator"} | {"event_bus"}
    missing = required - components.keys()
    if missing:
        raise ValueError(f"Missing graph component(s): {', '.join(sorted(missing))}")

    def emit(state: SupervisorState, event_type: str, *, agent: str, payload: dict[str, Any]) -> None:
        event = RunEvent(
            id=uuid4().hex,
            run_id=state["run_id"],
            agent=agent,
            correlation_id=state["run_id"],
            type=event_type,
            payload=payload,
        )
        components["event_bus"].emit(event)

    def phase_node(phase: str, role: str, operation):
        def invoke(state: SupervisorState) -> dict[str, Any]:
            from argus.cancellation import raise_if_cancelled
            from argus.safety.budget import get_run_budget

            raise_if_cancelled(layout.run_dir.name)
            budget = get_run_budget(state["run_id"])
            if budget is not None:
                budget.check(phase=phase)
            worker = {"worker": state["worker_id"], "workers": state["worker_count"]} if "worker_id" in state else {}
            emit(state, "phase_changed", agent="supervisor", payload={"phase": phase, **worker})
            emit(state, "agent_active", agent=role, payload={"agent": role, "phase": phase, **worker})
            updates = operation(state)
            unexpected = {
                key for key in updates
                if key not in STATE_WRITERS or STATE_WRITERS[key] != phase
            }
            if unexpected:
                raise RuntimeError(
                    f"Phase {phase!r} attempted to write state outside its ownership: "
                    f"{', '.join(sorted(unexpected))}"
                )
            emit(state, "phase_changed", agent="supervisor",
                 payload={"phase": phase, "status": "completed", **worker})
            return updates

        return invoke

    def parse(state: SupervisorState) -> dict[str, Any]:
        spec = components["spec_parser"].parse(state["spec_description"])
        if state.get("explicit_journeys"):
            spec = spec.model_copy(update={
                "journeys": [TestCase.model_validate(item) for item in state["explicit_journeys"]],
            })
        return {"spec": spec.model_dump(mode="json")}

    def explore(state: SupervisorState) -> dict[str, Any]:
        explorer = components["explorer"]
        set_spec = getattr(explorer, "set_spec", None)
        if callable(set_spec) and state.get("spec"):
            set_spec(Spec.model_validate(state["spec"]))
        graph, elements = explorer.explore(state["target_url"])
        emit(state, "page_discovered", agent="explorer", payload={
            "url": state["target_url"], "page_count": len(graph.nodes), "element_count": len(elements),
        })
        explore_report = _state_coverage_report(
            app_graph=graph,
            discovered_elements=elements,
            spec=state.get("spec"),
            target_url=state["target_url"],
            description=state.get("spec_description") or "",
            explicit_journeys=bool(state.get("explicit_journeys")),
            events=_read_layout_events(layout),
            action_events=getattr(explorer, "action_events", ()),
        )
        emit(state, "coverage_update", agent="explorer", payload=explore_report.to_event_payload(phase="explore"))
        return {
            "app_graph": graph.model_dump(mode="json"),
            "discovered_elements": [item.model_dump(mode="json") for item in elements],
        }

    def generate(state: SupervisorState) -> dict[str, Any]:
        spec = Spec.model_validate(state["spec"])
        generator = components["playbook"]
        set_elements = getattr(generator, "set_elements", None)
        if callable(set_elements):
            set_elements([ElementCatalogEntry.model_validate(item) for item in state["discovered_elements"]])
        journeys = list(spec.journeys)
        if not state.get("explicit_journeys"):
            # Journeys the user wrote are kept as-is; model-planned ones must match the app.
            journeys, dropped = split_grounded(journeys, state.get("app_graph") or {},
                                               str(state["target_url"]), state.get("spec_description") or "")
            for case, reason in dropped:
                emit(state, "action", agent="supervisor",
                     payload={"kind": "journey_skipped", "test_id": case.id, "journey": case.journey, "reason": reason})
        cases = journeys + list(generator.generate(spec))
        return {"generated_test_cases": [item.model_dump(mode="json") for item in cases]}

    def bind(state: SupervisorState) -> dict[str, Any]:
        cases = [TestCase.model_validate(item) for item in state["generated_test_cases"]]
        elements = [ElementCatalogEntry.model_validate(item) for item in state["discovered_elements"]]
        bound = components["binder"].bind(cases, elements)
        # Open the dialog or menu a control lives in before the step that uses it.
        from argus.agents.reveal import add_reveal_steps

        bound = add_reveal_steps(bound, elements, str(state.get("target_url") or "") or None)
        updates = {"test_cases": [item.model_dump(mode="json") for item in bound]}
        binding_results = getattr(components["binder"], "last_results", None)
        if binding_results is not None:
            updates["binding_results"] = [item.model_dump(mode="json") for item in binding_results]
        return updates

    def dispatch_tests(state: SupervisorState):  # -> list[Send]; LangGraph resolves hints at module scope
        """Fan the bound cases out to parallel workers, one Send per shard."""
        shared = {key: state[key] for key in ("run_id", "target_url") if key in state}
        shared["binding_results"] = state.get("binding_results", [])
        shards = plan_shards(state.get("test_cases", []), test_workers)
        return [Send("test", {**shared, "worker_id": index, "worker_count": len(shards), "shard": shard})
                for index, shard in enumerate(shards)]

    def test(state: SupervisorState) -> dict[str, Any]:
        """One parallel worker: run its shard of cases and append the results."""
        cases = [TestCase.model_validate(item) for item in state.get("shard", [])]
        tester = components["tester"]
        set_binding_results = getattr(tester, "set_binding_results", None)
        if callable(set_binding_results):
            set_binding_results(state.get("binding_results", []))
        started = time.time()
        run_shard = getattr(tester, "run_shard", None)
        if callable(run_shard):
            results = run_shard(cases, state["target_url"], worker_id=state.get("worker_id", 0))
        else:
            results = tester.run(cases, state["target_url"])
        return {
            "test_results": [item.model_dump(mode="json") for item in results],
            "test_worker_timings": [{
                "worker_id": state.get("worker_id", 0), "cases": len(cases),
                "started": started, "finished": time.time(),
            }],
        }

    def oracles(state: SupervisorState) -> dict[str, Any]:
        cases_in_order = [TestCase.model_validate(row) for row in state["test_cases"]]
        by_case = {item.id: item for item in cases_in_order}
        # Workers finish in any order; evaluate (and emit) in plan order so parallel and
        # sequential runs produce the same sequence of findings.
        position = {case.id: index for index, case in enumerate(cases_in_order)}
        results = sorted((TestResult.model_validate(item) for item in state.get("test_results", [])),
                         key=lambda item: position.get(item.test_id, len(position)))
        coverage_report = _state_coverage_report(
            app_graph=state.get("app_graph"),
            discovered_elements=state.get("discovered_elements", ()),
            spec=state.get("spec"),
            test_cases=cases_in_order,
            test_results=results,
            target_url=state["target_url"],
            description=state.get("spec_description") or "",
            explicit_journeys=bool(state.get("explicit_journeys")),
            events=_read_layout_events(layout),
        )
        emit(state, "coverage_update", agent="tester", payload=coverage_report.to_event_payload(
            phase="test",
            extra={"executed": len(results), "planned": len(cases_in_order)},
        ))
        set_context = getattr(components["oracle"], "set_context", None)
        if callable(set_context):
            set_context(list(by_case.values()))
        findings: list[Finding] = []
        evidence: dict[str, Evidence] = {}
        # The live tester streams findings as cases finish; don't announce them twice.
        already_emitted = set(getattr(components["tester"], "emitted_finding_ids", ()))
        for result in results:
            for finding in components["oracle"].evaluate(result):
                case = by_case.get(result.test_id)
                if case is not None:
                    finding = finding.model_copy(update={"steps": case.steps})
                findings.append(finding)
                evidence[finding.id] = result.evidence.model_copy(update={"finding_id": finding.id})
                if finding.id not in already_emitted:
                    emit(state, "finding_created", agent="oracle", payload=finding.model_dump(mode="json"))
        return {
            "findings": [item.model_dump(mode="json") for item in findings],
            "evidence_by_finding": {key: value.model_dump(mode="json") for key, value in evidence.items()},
        }

    def gate(state: SupervisorState) -> dict[str, Any]:
        findings = [Finding.model_validate(item) for item in state["findings"]]
        evidence = {key: Evidence.model_validate(item) for key, item in state["evidence_by_finding"].items()}
        evaluate_many = getattr(components["gate"], "evaluate_many", None)
        if callable(evaluate_many):
            results = evaluate_many(findings)
        else:
            results = [components["gate"].evaluate(item, evidence[item.id]) for item in findings]
        reproductions = getattr(components["gate"], "reproduction", {})
        for finding_id, reproduction in reproductions.items():
            if finding_id in evidence:
                evidence[finding_id] = evidence[finding_id].model_copy(update={"reproduction": reproduction})
        if not getattr(components["gate"], "published_live", False):
            for result in results:
                emit(state, "gate_result", agent="gate", payload=result.model_dump(mode="json"))
        return {
            "gates": [item.model_dump(mode="json") for item in results],
            "gated_evidence_by_finding": {key: value.model_dump(mode="json") for key, value in evidence.items()},
            "accepted_finding_ids": [item.finding_id for item in results if item.verdict == "ACCEPTED"],
            "rejected_finding_ids": [item.finding_id for item in results if item.verdict != "ACCEPTED"],
        }

    def red_team(state: SupervisorState) -> dict[str, Any]:
        spec = Spec.model_validate(state["spec"])
        findings = [Finding.model_validate(item) for item in state["findings"]]
        evidence = {key: Evidence.model_validate(item) for key, item in state["gated_evidence_by_finding"].items()}
        # Each finding's review (one model call plus browser replays) is independent, so
        # they run in parallel; the shared rate limiter and run budget are thread-safe.
        # Verdicts are emitted as each one lands, so the dashboard shows progress.
        verify_many = getattr(components["red_team"], "verify_many", None)
        if callable(verify_many):
            # Batched model review (no browser): one pass, verdicts emitted together.
            results = verify_many(findings, spec, evidence)
            for result in results:
                emit(state, "verification_result", agent="red_team", payload=result.model_dump(mode="json"))
            return {
                "verifications": [item.model_dump(mode="json") for item in results],
                "verified_finding_ids": [item.finding_id for item in results if item.verdict == "CONFIRMED"],
            }
        from argus.config import settings

        workers = max(1, min(settings.test_concurrency, len(findings)))
        by_id: dict[str, Any] = {}
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="red-team") as pool:
            futures = {pool.submit(components["red_team"].verify, item, spec, evidence[item.id]): item
                       for item in findings}
            for future in as_completed(futures):
                result = future.result()
                by_id[futures[future].id] = result
                emit(state, "verification_result", agent="red_team", payload=result.model_dump(mode="json"))
        results = [by_id[item.id] for item in findings]
        return {
            "verifications": [item.model_dump(mode="json") for item in results],
            "verified_finding_ids": [item.finding_id for item in results if item.verdict == "CONFIRMED"],
        }

    def dedupe(state: SupervisorState) -> dict[str, Any]:
        from argus.reporter.deduplicator import deduplicate_findings

        findings = [Finding.model_validate(item) for item in state["findings"]]
        accepted = set(state.get("accepted_finding_ids", []))
        # Represent each group with a gate-accepted member when one exists, so the
        # reporter does not silently drop a real bug because group[0] was flaky.
        evidence = {key: Evidence.model_validate(item)
                    for key, item in state.get("gated_evidence_by_finding", {}).items()}
        unique = [next((item for item in group if item.id in accepted), group[0])
                  for group in deduplicate_findings(findings, evidence)]
        return {"deduplicated_findings": [item.model_dump(mode="json") for item in unique]}

    def report(state: SupervisorState) -> dict[str, Any]:
        findings = [Finding.model_validate(item) for item in state["deduplicated_findings"]]
        gates = [GateResult.model_validate(item) for item in state["gates"]]
        verifications = [VerificationResult.model_validate(item) for item in state["verifications"]]
        evidence = {key: Evidence.model_validate(item) for key, item in state["gated_evidence_by_finding"].items()}
        reports = components["reporter"].build(findings, gates, verifications, evidence)
        reports = _attach_other_screencasts(
            reports, [Finding.model_validate(item) for item in state.get("findings", [])], evidence)
        for item in reports:
            emit(state, "bug_reported", agent="reporter", payload=item.model_dump(mode="json"))
        return {"bugs_found": [item.model_dump(mode="json") for item in reports]}

    def export(state: SupervisorState) -> dict[str, Any]:
        passed = {item["test_id"] for item in state.get("test_results", []) if item.get("verdict") == "PASS"}
        all_cases = [TestCase.model_validate(item) for item in state["test_cases"]]
        cases = [case for case in all_cases if case.id in passed] if state.get("test_results") else all_cases
        set_context = getattr(components["exporter"], "set_context", None)
        if callable(set_context):
            set_context(
                spec=Spec.model_validate(state["spec"]) if state.get("spec") else None,
                bugs=[BugReport.model_validate(item) for item in state.get("bugs_found", [])],
                findings=[Finding.model_validate(item) for item in state.get("findings", [])],
                test_cases=all_cases,
            )
        paths = components["exporter"].export(cases, layout.tests_dir)
        return {"exports": [str(path) for path in paths]}

    operations = {
        "parse_spec": parse,
        "explore": explore,
        "generate_tests": generate,
        "bind": bind,
        "test": test,
        "oracles": oracles,
        "gate": gate,
        "red_team": red_team,
        "dedupe": dedupe,
        "report": report,
        "export": export,
    }
    builder = StateGraph(SupervisorState)
    for phase, role in PHASES:
        builder.add_node(phase, phase_node(phase, role, operations[phase]))
    builder.add_edge(START, PHASES[0][0])
    for (phase, _), (next_phase, _) in pairwise(PHASES):
        if next_phase == "test":
            builder.add_conditional_edges(phase, dispatch_tests, ["test"])
        else:
            builder.add_edge(phase, next_phase)
    builder.add_edge(PHASES[-1][0], END)
    return builder.compile(checkpointer=checkpointer)


def _in_plan_order(result: dict[str, Any]) -> list[TestResult]:
    """Test results in the order cases were planned, however the parallel workers finished."""
    position = {item["id"]: index for index, item in enumerate(result.get("test_cases", []))}
    return sorted((TestResult.model_validate(item) for item in result.get("test_results", [])),
                  key=lambda item: position.get(item.test_id, len(position)))


def _read_layout_events(layout: RunArtifactLayout) -> list[RunEvent]:
    if not layout.events_path.is_file():
        return []
    events: list[RunEvent] = []
    for line in layout.events_path.read_text(encoding="utf-8").splitlines():
        raw = line.strip()
        if raw:
            events.append(RunEvent.model_validate_json(raw))
    return events


def _grounded_spec(spec: Any, app_graph: Any, target_url: str | None, description: str,
                   explicit_journeys: bool) -> Any:
    """The spec with only journeys that exist in the explored app, for coverage.

    A vague description ("test the site") can lead the parser to plan journeys for pages
    the app does not have; they are never tested, so they must not count against coverage."""
    if spec is None or explicit_journeys or not target_url:
        return spec
    parsed = spec if isinstance(spec, Spec) else Spec.model_validate(spec)
    graph = app_graph.model_dump(mode="json") if isinstance(app_graph, AppGraph) else (app_graph or {})
    kept, dropped = split_grounded(list(parsed.journeys), graph, target_url, description)
    if not dropped:
        return parsed
    kept_ids = {journey.id for journey in kept}
    return parsed.model_copy(update={
        "journeys": kept,
        "claims": [claim for claim in parsed.claims
                   if not claim.journey_ids or set(claim.journey_ids) & kept_ids],
    })


def _salvage_reports(result: Mapping[str, Any], components: Mapping[str, Any]) -> list[BugReport]:
    """Reports for gate-accepted findings when the budget stopped the run before the report phase.

    The gate has already replayed these findings, and building a report needs no model
    call, so stopping the run must not throw them away. Findings the Red Team never
    reviewed are marked SKIPPED (the reporter then labels them "verified_by: none");
    findings that require Red Team confirmation are still withheld by the reporter.
    """
    gates = [GateResult.model_validate(item) for item in result.get("gates", [])]
    accepted = set(result.get("accepted_finding_ids", []))
    if not gates or not accepted:
        return []
    try:
        from argus.reporter.deduplicator import deduplicate_findings

        evidence = {key: Evidence.model_validate(item)
                    for key, item in result.get("gated_evidence_by_finding", {}).items()}
        findings = [Finding.model_validate(item) for item in result.get("findings", [])
                    if item.get("id") in accepted]
        unique = [group[0] for group in deduplicate_findings(findings, evidence)]
        reviewed = {item["finding_id"]: VerificationResult.model_validate(item)
                    for item in result.get("verifications", [])}
        verifications = [reviewed.get(item.id) or VerificationResult(
            finding_id=item.id, verdict="SKIPPED",
            reason="The run stopped at its budget before the Red Team review; reported on the gate's replays.",
        ) for item in unique]
        reports = components["reporter"].build(unique, gates, verifications, evidence)
        return _attach_other_screencasts(list(reports), findings, evidence)
    except Exception:
        logging.getLogger(__name__).exception("Could not build reports after the budget stopped the run")
        return []


def _state_coverage_report(
    *,
    app_graph: Any = None,
    discovered_elements: Sequence[Any] = (),
    spec: Any = None,
    test_cases: Sequence[Any] = (),
    test_results: Sequence[Any] = (),
    target_url: str | None = None,
    events: Sequence[RunEvent] = (),
    action_events: Sequence[Mapping[str, Any]] = (),
    description: str = "",
    explicit_journeys: bool = False,
):
    from argus.coverage import compute_coverage

    spec = _grounded_spec(spec, app_graph, target_url, description, explicit_journeys)

    return compute_coverage(
        app_graph=app_graph,
        discovered_elements=discovered_elements,
        spec=spec,
        test_cases=test_cases,
        test_results=test_results,
        events=events,
        action_events=action_events,
        target_url=target_url,
    )


def _default_test_workers() -> int:
    from argus.config import settings

    return settings.test_concurrency


def _test_phase_metrics(timings: list[dict[str, Any]]) -> dict[str, Any]:
    """Wall-clock time of the test phase: first worker start to last worker finish."""
    if not timings:
        return {}
    started = min(item["started"] for item in timings)
    finished = max(item["finished"] for item in timings)
    return {
        "test_workers": len(timings),
        "test_phase_seconds": round(finished - started, 3),
        "test_worker_seconds": {str(item["worker_id"]): round(item["finished"] - item["started"], 3)
                                for item in sorted(timings, key=lambda item: item["worker_id"])},
    }


def run_supervisor(
    components: Mapping[str, Any],
    *,
    target_url: str,
    spec_description: str,
    output_dir: str | Path,
    run_id: str,
    resume: bool = False,
    journeys: list[TestCase] | None = None,
    test_workers: int | None = None,
) -> dict[str, Any]:
    """Invoke or resume one graph run using its per-run SQLite checkpoint DB.

    ``test_workers`` sets how many parallel workers run the test phase (default
    ``ARGUS_TEST_CONCURRENCY``). With LangSmith tracing enabled (``LANGSMITH_TRACING=true``
    and an API key), each run is traced with its run id and worker count as metadata.
    """
    from langgraph.checkpoint.sqlite import SqliteSaver
    from langsmith import tracing_context

    from argus.models import BudgetExceeded
    from argus.recorded.tape import get_run_tape
    from argus.safety.budget import (
        BudgetKillSwitch,
        BudgetManager,
        BudgetPolicy,
        CredentialStore,
        configured_model_specs,
        get_run_budget,
        get_run_credentials,
        register_run_budget,
        register_run_credentials,
        release_run_budget,
        release_run_credentials,
    )

    root = Path(output_dir)
    layout = RunArtifactLayout(root / "runs", run_id).initialize()
    metadata_path = layout.run_dir / "run.json"
    # Wall-clock run time for the dashboard (a resumed run counts from the resume).
    run_started_at = time.monotonic()

    tape = get_run_tape(run_id)
    recorded_models = tape.model_settings() if tape is not None and tape.playing else None
    owns_budget = get_run_budget(run_id) is None
    budget_manager = get_run_budget(run_id) or register_run_budget(
        run_id,
        BudgetManager(
            run_id=run_id,
            policy=tape.budget_policy() if recorded_models is not None else BudgetPolicy.from_env(),
            event_bus=components["event_bus"],
            layout=layout,
        ),
    )
    if recorded_models is None:
        budget_manager.seed_models()
    owns_credentials = get_run_credentials(run_id) is None
    if owns_credentials:
        register_run_credentials(run_id, CredentialStore.from_env())

    if resume:
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        target_url = metadata["target_url"]
        spec_description = metadata["spec_description"]
        if layout.state_path.is_file():
            saved_state = json.loads(layout.state_path.read_text(encoding="utf-8"))
            if saved_state.get("complete") is True:
                raise ValueError(f"Run {run_id} is already complete")
        _repair_event_tail(layout.events_path)
        initial_state = None
    else:
        if layout.events_path.exists():
            raise FileExistsError(f"Run already exists: {run_id}; use resume=True to continue it")
        metadata_path.write_text(json.dumps({
            "run_id": run_id,
            "target_url": target_url,
            "spec_description": spec_description,
        }, indent=2) + "\n", encoding="utf-8")
        initial_state = {
            "run_id": run_id,
            "target_url": target_url,
            "spec_description": spec_description,
            "output_dir": str(root),
            "explicit_journeys": [case.model_dump(mode="json") for case in (journeys or [])],
        }
        initial_models = configured_model_specs(recorded_models)
        components["event_bus"].emit(RunEvent(
            id=uuid4().hex, run_id=run_id, agent="supervisor", correlation_id=run_id,
            type="run_started", payload={
                "target_url": target_url,
                "spec": spec_description,
                "models": initial_models,
            },
        ))
        budget_manager.emit_update(phase="initialized")

    checkpointer_path = layout.run_dir / "checkpoints.sqlite3"
    budget_hit: BudgetKillSwitch | None = None
    try:
        with SqliteSaver.from_conn_string(str(checkpointer_path)) as checkpointer:
            graph = build_supervisor_graph(components, layout, checkpointer=checkpointer, test_workers=test_workers)
            workers = test_workers if test_workers is not None else _default_test_workers()
            config = {
                "configurable": {"thread_id": run_id},
                "run_name": f"argus-run-{run_id}",
                "tags": ["argus", f"workers:{workers}"],
                "metadata": {"argus_run_id": run_id, "target_url": target_url, "test_workers": workers},
            }
            try:
                # Playing a recording sends nothing out, so it is not traced either.
                with tracing_context(enabled=False) if recorded_models is not None else nullcontext():
                    result = graph.invoke(initial_state, config)
            except (BudgetKillSwitch, BudgetExceeded) as exc:
                snapshot = graph.get_state(config)
                result = dict(snapshot.values) if snapshot and snapshot.values else dict(initial_state or {})
                budget_hit = (
                    exc
                    if isinstance(exc, BudgetKillSwitch)
                    else BudgetKillSwitch(limit="calls", reason=str(exc), snapshot=budget_manager.snapshot())
                )
            except Exception as exc:
                components["event_bus"].emit(RunEvent(
                    id=uuid4().hex, run_id=run_id, agent="supervisor", correlation_id=run_id,
                    type="error", payload={"message": f"{type(exc).__name__}: {exc}"},
                ))
                raise

        salvaged = 0
        if budget_hit is not None and not result.get("bugs_found"):
            reports = _salvage_reports(result, components)
            salvaged = len(reports)
            result["bugs_found"] = [item.model_dump(mode="json") for item in reports]
            for item in reports:
                components["event_bus"].emit(RunEvent(
                    id=uuid4().hex, run_id=run_id, agent="reporter", correlation_id=item.id,
                    type="bug_reported", payload=item.model_dump(mode="json"),
                ))

        budget_snap = budget_manager.snapshot(phase="summary")
        parsed_spec = Spec.model_validate(result["spec"]) if result.get("spec") else Spec(description=spec_description)
        findings = [Finding.model_validate(item) for item in result.get("findings", [])]
        accepted_ids = set(result.get("accepted_finding_ids", []))
        rejected_ids = set(result.get("rejected_finding_ids", []))
        verified_ids = set(result.get("verified_finding_ids", []))
        ordered_results = _in_plan_order(result)
        discovered_elements = [ElementCatalogEntry.model_validate(item) for item in result.get("discovered_elements", [])]
        planned_cases = [TestCase.model_validate(item) for item in result.get("test_cases", [])]
        parsed_app_graph = AppGraph.model_validate(result.get("app_graph", {}))
        final_coverage = _state_coverage_report(
            app_graph=parsed_app_graph,
            discovered_elements=discovered_elements,
            spec=parsed_spec,
            test_cases=planned_cases,
            test_results=ordered_results,
            target_url=target_url,
            events=_read_layout_events(layout),
            description=str(result.get("spec_description") or ""),
            explicit_journeys=bool(result.get("explicit_journeys")),
        )
        from argus.reporter.outcome import explained

        verdicts = [item.verdict for item in explained(ordered_results, planned_cases, target_url)]
        run_metrics: dict[str, Any] = {
            "journeys": len(result.get("test_results", [])),
            "passed": verdicts.count("PASS"),
            "failed": verdicts.count("FAIL"),
            "raw_findings": len(findings),
            **_test_phase_metrics(result.get("test_worker_timings", [])),
            "run_seconds": round(time.monotonic() - run_started_at, 1),
            "exported_tests": len(result.get("exports", [])),
            "tokens_used": budget_snap["tokens_used"],
            "llm_calls": budget_snap["calls_used"],
            "steps_used": budget_snap["steps_used"],
            "estimated_cost_usd": budget_snap["estimated_cost_usd"],
        }
        if budget_hit is not None:
            run_metrics["salvaged_reports"] = salvaged
            run_metrics["budget_exceeded"] = True
            run_metrics["budget_limit"] = budget_hit.limit
            run_metrics["budget_reason"] = budget_hit.reason

        state = QAState(
            target_url=target_url,
            spec=parsed_spec,
            app_graph=parsed_app_graph,
            discovered_elements=discovered_elements,
            test_cases=planned_cases,
            test_results=ordered_results,
            findings=findings,
            accepted_findings=[item for item in findings if item.id in accepted_ids],
            verified_findings=[item for item in findings if item.id in verified_ids],
            rejected_findings=[item for item in findings if item.id in rejected_ids],
            bugs_found=[BugReport.model_validate(item) for item in result.get("bugs_found", [])],
            coverage=final_coverage.as_state_dict(),
            metrics=run_metrics,
            iteration=1,
            complete=budget_hit is None,
        )
        layout.write_state(state.model_dump(mode="json"))
        # The dashboard's report cards show each bug's gate and Red Team outcome next to it.
        for name, key in (("gate_results.json", "gates"), ("verification_results.json", "verifications")):
            (layout.reports_dir / name).write_text(
                json.dumps(result.get(key, []), indent=2) + "\n", encoding="utf-8")
        from argus.reporter.exporters import write_exports

        written = write_exports(
            list(state.bugs_found), layout.reports_dir, target_url=target_url, run_id=run_id,
            results=[TestResult.model_validate(row) for row in result.get("test_results", [])],
            cases=[TestCase.model_validate(row) for row in result.get("test_cases", [])])
        try:
            from argus.reporter.document import render_pdf_file

            render_pdf_file(written["html"], layout.reports_dir / "bug_report.pdf")
        except Exception:
            logging.getLogger(__name__).exception("Could not render the bug report PDF")
        components["event_bus"].emit(RunEvent(
            id=uuid4().hex, run_id=run_id, agent="supervisor", correlation_id=run_id,
            type="run_completed", payload={
                "status": "budget_exceeded" if budget_hit is not None else "completed",
                "budget_exceeded": budget_hit is not None,
                **({"limit_hit": budget_hit.limit, "salvaged_reports": salvaged} if budget_hit is not None else {}),
                "finding_count": len(findings),
                "duration_seconds": round(time.monotonic() - run_started_at, 1),
            },
        ))
        return {
            "run_id": run_id,
            "artifact_dir": str(layout.run_dir),
            "state": state,
            "exports": result.get("exports", []),
            "reports": state.bugs_found,
            "budget_exceeded": budget_hit is not None,
            **({"budget_limit": budget_hit.limit} if budget_hit is not None else {}),
        }
    finally:
        if owns_budget:
            release_run_budget(run_id)
        if owns_credentials:
            release_run_credentials(run_id)


def _repair_event_tail(events_path: Path) -> None:
    """Discard only an unterminated last record left by a hard process stop."""
    if not events_path.is_file():
        return
    content = events_path.read_bytes()
    if content and not content.endswith(b"\n"):
        last_record_end = content.rfind(b"\n") + 1
        events_path.write_bytes(content[:last_record_end])

