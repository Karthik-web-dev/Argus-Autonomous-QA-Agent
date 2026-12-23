"""Adapters that connect the merged A/B/C implementations to role Protocols."""

from __future__ import annotations

import asyncio
import logging
import re
import threading
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import ClassVar
from uuid import uuid4

from argus_contracts.artifacts import RunArtifactLayout
from argus_contracts.models import (
    AppGraph,
    ElementCatalogEntry,
    Evidence,
    Finding,
    GateResult,
    ReproductionResult,
    RunEvent,
    Spec,
    TestCase,
    TestResult,
    VerificationResult,
)

from argus.browser.screencast import CdpScreencastCapture
from argus.cancellation import run_stoppable
from argus.models import ModelGateway
from argus.supervisor.case_queue import SharedQueue

logger = logging.getLogger(__name__)


class LiveEventBus:
    def __init__(self, layout: RunArtifactLayout) -> None:
        self.layout = layout

    def emit(self, event: RunEvent) -> None:
        self.layout.append_event(event)


class LiveSpecParser:
    def __init__(
        self,
        run_id: str,
        gateway: ModelGateway,
        *,
        target_url: str | None = None,
        layout: RunArtifactLayout | None = None,
        on_screencast_frame: Callable[[dict], None] | None = None,
    ) -> None:
        self.run_id = run_id
        self.gateway = gateway
        self.target_url = target_url
        self.layout = layout
        self.on_screencast_frame = on_screencast_frame

    def parse(self, description: str) -> Spec:
        from argus.spec.parser import parse_spec

        async def parse_with_preview() -> Spec:
            spec_task = asyncio.create_task(
                parse_spec(description, gateway=self.gateway, run_id=self.run_id)
            )
            if not (self.target_url and self.layout and self.on_screencast_frame):
                return await spec_task

            from playwright.async_api import Error as PlaywrightError

            from argus.browser.session import BrowserSessionFactory, get_run_browser

            factory = BrowserSessionFactory(artifact_dir=self.layout.artifacts_dir)
            session = None
            capture = None
            try:
                try:
                    await factory.start()
                    session, cdp_session = await factory.new_context(get_run_browser(self.run_id))
                    if cdp_session is not None:
                        capture = CdpScreencastCapture(
                            cdp_session, self.on_screencast_frame, page=session.page,
                        )
                        await capture.start()
                    try:
                        await session.page.goto(
                            self.target_url,
                            wait_until="domcontentloaded",
                            timeout=15_000,
                        )
                    except PlaywrightError as exc:
                        logger.warning("Browser preview navigation failed: %s", exc)
                except Exception:
                    # A preview must not prevent a run from testing a target if
                    # its browser cannot launch. The live run will report its
                    # own browser/setup failure at the testing phase.
                    logger.exception("Unable to start browser preview for run %s", self.run_id)

                # Keep the preview context alive while the model call is in
                # flight so the UI receives frames instead of waiting through
                # the spec parser's potentially slow response.
                return await spec_task
            finally:
                try:
                    if capture is not None:
                        await capture.stop()
                finally:
                    try:
                        if session is not None:
                            await session.close()
                    finally:
                        await factory.close()

        return run_stoppable(self.run_id, parse_with_preview())


class LiveExplorer:
    def __init__(
        self,
        layout: RunArtifactLayout,
        *,
        gateway: ModelGateway | None = None,
        run_id: str | None = None,
        spec: Spec | None = None,
        on_screencast_frame: Callable[[dict], None] | None = None,
        on_action: Callable[[dict], None] | None = None,
    ) -> None:
        self.layout = layout
        self.gateway = gateway
        self.run_id = run_id
        self.spec = spec
        self.on_screencast_frame = on_screencast_frame
        self.on_action = on_action

    def set_spec(self, spec: Spec) -> None:
        self.spec = spec

    def explore(self, target_url: str) -> tuple[AppGraph, list[ElementCatalogEntry]]:
        from argus.agents.explorer import explore_app

        graph_path = self.layout.run_dir / "app_graph.json"
        graph = run_stoppable(
            self.run_id or self.layout.run_dir.name,
            explore_app(
                target_url,
                graph_path,
                gateway=self.gateway,
                spec=self.spec,
                run_id=self.run_id or self.layout.run_dir.name,
                layout=self.layout,
                on_screencast_frame=self.on_screencast_frame,
                on_action=self.on_action,
                emit_coverage=False,
            ),
        )
        # The graph has a capture of each control per state it was seen in. Take each
        # from a state where it is visible, recording the clicks (a "Sign in" button
        # opening a dialog) that reach that state, so tests can open it first.
        from argus.agents.reveal import catalog_with_reveals

        return graph, self._with_hover_reveals(graph, catalog_with_reveals(graph), target_url)

    #: Pages the hover probe visits per run, so it adds seconds rather than minutes.
    HOVER_PROBE_MAX_PAGES: ClassVar[int] = 8

    def _with_hover_reveals(self, graph: AppGraph, elements: list[ElementCatalogEntry],
                            target_url: str) -> list[ElementCatalogEntry]:
        """Hover each page's controls to find menus that open only on hover (A-04)."""
        from argus.agents.reveal import catalog_with_hover_reveals
        from argus.perception.hover_probe import probe_pages_hover

        urls = list(dict.fromkeys(node.url for node in graph.nodes if node.captured and node.url))
        if not urls:
            return elements
        try:
            results = run_stoppable(self.run_id or self.layout.run_dir.name, probe_pages_hover(
                urls[: self.HOVER_PROBE_MAX_PAGES], target_url=target_url, layout=self.layout,
                run_id=self.run_id or self.layout.run_dir.name))
        except Exception:
            logger.warning("Hover probe failed; continuing without hover-revealed controls",
                           exc_info=True)
            return elements
        return catalog_with_hover_reveals(elements, results)


class LivePlaybook:
    def __init__(self) -> None:
        self.elements: Sequence[ElementCatalogEntry] = ()

    def set_elements(self, elements: Sequence[ElementCatalogEntry]) -> None:
        self.elements = elements

    # Slow, redundant variants (typing 1k-10k characters; form-max-length covers the
    # behaviour) are skipped in live runs; they stay available to offline benchmarks.
    SKIPPED_IN_LIVE: ClassVar[frozenset[str]] = frozenset({
        "form-max-length-1024", "form-max-length-10000",
    })
    # Each required field has its own rule and each button its own handler, so checking two
    # says nothing about the third. These get more targets than the usual per-check limit.
    EVERY_FIELD: ClassVar[frozenset[str]] = frozenset({"form-empty-required", "page-dead-control"})
    EVERY_FIELD_MAX: ClassVar[int] = 8
    # Page-level checks first: one run each, and they find the most real bugs.
    PRIORITY: ClassVar[tuple[str, ...]] = (
        "spec-threshold-message", "list-broken-images", "list-broken-links", "list-console-errors", "list-accessible-names",
        "security-logged-out-protected", "security-protected-link", "list-pagination-boundary",
        "list-zero-result-filter", "form-empty-required", "form-xss-payload", "security-reflected-xss",
        "security-stored-xss", "security-sql-injection", "security-reflected-xss-url", "form-double-submit", "data-repeat-add",
        "form-password-masking", "form-max-length", "page-dead-control", "page-missing-route",
    )

    def generate(self, spec: Spec) -> list[TestCase]:
        from argus.config import settings
        from argus.spec.playbook import generate

        per_check: dict[str, list[TestCase]] = {}
        for case in generate(spec, self.elements):
            check_id = case.id.removeprefix("playbook-").rsplit("-element-", 1)[0]
            if check_id in self.SKIPPED_IN_LIVE:
                continue
            bucket = per_check.setdefault(check_id, [])
            limit = settings.playbook_max_targets_per_check
            if check_id in self.EVERY_FIELD:
                limit = max(limit, self.EVERY_FIELD_MAX)
            if len(bucket) < limit:
                bucket.append(case)
        rank = {check_id: index for index, check_id in enumerate(self.PRIORITY)}
        ordered = sorted(per_check, key=lambda check_id: (rank.get(check_id, len(rank)), check_id))
        # Breadth first: every check's first case before any check's second, so the case
        # cap trims extra targets instead of dropping whole checks (and the bug classes
        # only they detect).
        rounds = max((len(bucket) for bucket in per_check.values()), default=0)
        cases = [per_check[check_id][index] for index in range(rounds)
                 for check_id in ordered if index < len(per_check[check_id])]
        return cases[:settings.playbook_max_cases]


class LiveBinder:
    def __init__(self, run_id: str, gateway: ModelGateway) -> None:
        self.run_id = run_id
        self.gateway = gateway
        self.last_results = []

    def bind(self, test_cases: Sequence[TestCase], elements: Sequence[ElementCatalogEntry]) -> list[TestCase]:
        from argus.spec.binder import bind_cases

        self.last_results = run_stoppable(self.run_id, bind_cases(
            test_cases, elements, gateway=self.gateway, run_id=self.run_id,
        ))
        return [item.test_case for item in self.last_results]


class LiveTester:
    def __init__(
        self,
        layout: RunArtifactLayout,
        *,
        on_screencast_frame: Callable[[dict], None] | None = None,
        on_action: Callable[[dict], None] | None = None,
        finding_cases: dict[str, TestCase] | None = None,
        on_replay: Callable[[dict], None] | None = None,
        followed_worker: Callable[[], int | None] | None = None,
    ) -> None:
        self.layout = layout
        self.on_screencast_frame = on_screencast_frame
        self.on_action = on_action
        # C-08: every case's DOM replay events, streamed live ({"case_id", "worker_id", "events"}),
        # then {"case_id", "end": True} when the case finishes.
        self.on_replay = on_replay
        self.binding_results: dict[str, dict] = {}
        # finding id -> the test case that produced it, so the gate can replay it.
        self.finding_cases: dict[str, TestCase] = finding_cases if finding_cases is not None else {}
        # Shared by the parallel test workers (D-06), each running in its own thread:
        self.emitted_finding_ids: set[str] = set()
        self._lock = threading.Lock()
        self._queue = SharedQueue(followed_worker)
        # The case that owns the live view. Only one does, across all workers.
        self._viewer: str | None = None

    def set_binding_results(self, results: list[dict]) -> None:
        self.binding_results = {item["test_case"]["id"]: item for item in results}

    def _claim_viewer(self, case_id: str, worker_id: int | None) -> bool:
        if self.on_screencast_frame is None or (worker_id is not None and not self._queue.should_pace(worker_id)):
            return False
        with self._lock:
            # A worker the viewer has just switched to takes over from the previous one.
            if worker_id is None and self._viewer is not None:
                return False
            self._viewer = case_id
            return True

    def _release_viewer(self, case_id: str) -> None:
        with self._lock:
            if self._viewer == case_id:
                self._viewer = None

    def _while_viewed(self, case_id: str, publish: Callable[[dict], None] | None) -> Callable[[dict], None] | None:
        """Pass on a case's frames or cues only while it still owns the live view."""
        if publish is None:
            return None

        def forward(message: dict) -> None:
            if self._viewer == case_id:
                publish(message)

        return forward

    def run(self, test_cases: Sequence[TestCase], target_url: str) -> list[TestResult]:
        """Run cases in this thread, up to ``ARGUS_TEST_CONCURRENCY`` at a time."""
        from argus.config import settings

        return self._run(test_cases, target_url, concurrency=settings.test_concurrency, worker_id=None)

    def run_shard(self, test_cases: Sequence[TestCase], target_url: str, *, worker_id: int) -> list[TestResult]:
        """One parallel graph worker's share, one case after another, in one browser.

        Returns the results of exactly these cases, though another worker may have run some.
        """
        return self._run(test_cases, target_url, concurrency=1, worker_id=worker_id)

    def _run(self, test_cases: Sequence[TestCase], target_url: str, *, concurrency: int,
             worker_id: int | None) -> list[TestResult]:
        from argus.agents.tester import BROWSER_LOST, execute_case
        from argus.browser.session import (
            BrowserSessionFactory,
            BrowserUnresponsive,
            get_run_browser,
        )
        from argus.config import settings
        from argus.oracles import Execution, evaluate
        from argus.reporter.outcome import explain

        worker = {} if worker_id is None else {"worker": worker_id}

        def emit(event_type: str, correlation_id: str, payload: dict) -> None:
            self.layout.append_event(RunEvent(
                id=uuid4().hex, run_id=self.layout.run_dir.name, agent="tester",
                correlation_id=correlation_id, type=event_type, payload=payload,
            ))

        async def run_case(case: TestCase, factory, semaphore: asyncio.Semaphore) -> TestResult:
            binding = self.binding_results.get(case.id)
            if binding and binding["verdict"] == "INCONCLUSIVE":
                evidence = Evidence(
                    steps=case.steps,
                    expected=case.expected,
                    actual=binding.get("reason") or "Semantic binding was inconclusive.",
                )
                return TestResult(test_id=case.id, verdict="INCONCLUSIVE", evidence=evidence, duration_ms=0)
            async with semaphore:
                from argus.cancellation import is_cancelled

                if is_cancelled(self.layout.run_dir.name):
                    return TestResult(test_id=case.id, verdict="INCONCLUSIVE", duration_ms=0, evidence=Evidence(
                        steps=case.steps, expected=case.expected, actual="Run stopped by user."))
                # Only one case at a time owns the live view (screencast + cursor),
                # paced so a viewer can follow it; the rest run headless in parallel.
                foreground = self._claim_viewer(case.id, worker_id)
                try:
                    session, cdp_session = await factory.new_context(
                        get_run_browser(self.layout.run_dir.name),
                        record={"trace": True},
                        artifact_id="case-" + re.sub(r"[^A-Za-z0-9._-]", "_", case.id)[:100],
                    )
                except BaseException as exc:
                    if foreground:
                        self._release_viewer(case.id)
                    if not isinstance(exc, BrowserUnresponsive):
                        raise
                    return TestResult(test_id=case.id, verdict="INCONCLUSIVE", duration_ms=0, evidence=Evidence(
                        steps=case.steps, expected=case.expected, actual=f"{BROWSER_LOST}: {exc}.",
                        failure_kind="setup"))
                screencast = (
                    CdpScreencastCapture(cdp_session, self._while_viewed(case.id, self.on_screencast_frame),
                                         page=session.page)
                    if foreground and cdp_session is not None else None
                )
                try:
                    if screencast is not None:
                        await screencast.start()
                    verdict, evidence, duration = await execute_case(
                        session,
                        case,
                        self.layout,
                        initial_url=target_url,
                        on_action=self._while_viewed(case.id, self.on_action) if foreground else None,
                        step_delay_ms=settings.demo_step_delay_ms if foreground else 0,
                        record_replay=True,
                        replay_worker_id=worker_id,
                        on_replay_events=(
                            None if self.on_replay is None else
                            lambda events, case_id=case.id: self.on_replay(
                                {"case_id": case_id, "worker_id": worker_id, "events": events,
                                 "foreground": foreground})
                        ),
                    )
                finally:
                    if screencast is not None:
                        await screencast.stop()
                    await session.close()
                    if foreground:
                        self._release_viewer(case.id)
                    if self.on_replay is not None:
                        self.on_replay({"case_id": case.id, "worker_id": worker_id, "end": True,
                                        "foreground": foreground})
            return TestResult(test_id=case.id, verdict=verdict, evidence=evidence, duration_ms=duration)

        async def execute() -> list[TestResult]:
            semaphore = asyncio.Semaphore(concurrency)
            async with BrowserSessionFactory(artifact_dir=self.layout.artifacts_dir) as factory:

                async def run_and_report(case: TestCase) -> TestResult:
                    result = await run_case(case, factory, semaphore)
                    emit("test_result", case.id, {"test_id": case.id,
                                                  "verdict": explain(case, result, target_url).verdict,
                                                  "duration_ms": result.duration_ms, **worker})
                    # Stream findings as soon as a case finishes instead of after the
                    # whole test phase; IDs are deterministic, so the oracle phase
                    # later skips re-emitting them.
                    for finding in evaluate(Execution(test_case=case, result=result, target_url=target_url)):
                        finding = finding.model_copy(update={"steps": case.steps})
                        with self._lock:
                            self.finding_cases.setdefault(finding.id, case)
                            first = finding.id not in self.emitted_finding_ids
                            self.emitted_finding_ids.add(finding.id)
                        if first:
                            emit("finding_created", case.id, finding.model_dump(mode="json"))
                    return result

                if worker_id is None:
                    return list(await asyncio.gather(*(run_and_report(case) for case in test_cases)))

                while (job := self._queue.take(worker_id)) is not None:
                    try:
                        job.result.set_result(await run_and_report(job.case))
                    except BaseException as exc:
                        # The shard that owns this case must fail too, not wait for it.
                        job.result.set_exception(
                            exc if isinstance(exc, Exception) else RuntimeError("The worker running this case stopped."))
                        raise
                self._queue.leave(worker_id)
            return [await asyncio.wrap_future(job.result) for job in jobs]

        jobs = [] if worker_id is None else self._queue.join(worker_id, test_cases)
        try:
            return run_stoppable(self.layout.run_dir.name, execute())
        finally:
            if worker_id is not None:
                self._queue.leave(worker_id)


class LiveOracle:
    def __init__(self, target_url: str) -> None:
        self.target_url = target_url
        self.test_cases: dict[str, TestCase] = {}

    def set_context(self, test_cases: Sequence[TestCase]) -> None:
        self.test_cases = {case.id: case for case in test_cases}

    def evaluate(self, result: TestResult) -> list[Finding]:
        from argus.oracles import Execution, evaluate

        case = self.test_cases.get(result.test_id)
        if case is None:
            return []
        return evaluate(Execution(test_case=case, result=result, target_url=self.target_url))


class LiveGate:
    def __init__(self, target_url: str, layout: RunArtifactLayout,
                 finding_cases: dict[str, TestCase] | None = None, *,
                 on_clip: Callable[[dict], None] | None = None) -> None:
        self.target_url = target_url
        self.layout = layout
        self.on_clip = on_clip
        self.reproduction = {}
        self.finding_cases = finding_cases

    def evaluate(self, finding: Finding, evidence: Evidence) -> GateResult:
        from argus.agents.evidence_gate import gate_findings
        from argus.browser.session import BrowserSessionFactory

        async def gate() -> list:
            async with BrowserSessionFactory(artifact_dir=self.layout.artifacts_dir) as factory:
                return await gate_findings(
                    [finding], target_url=self.target_url, browser_factory=factory, layout=self.layout,
                )

        decisions = run_stoppable(self.layout.run_dir.name, gate())
        if not decisions:
            return GateResult(
                finding_id=finding.id, verdict="FLAKY", attempts=0, successes=0, threshold=2 / 3,
            )
        decision = decisions[0]
        self.reproduction[finding.id] = decision.reproduction
        return decision.result

    REPLAY_ATTEMPTS = 3
    #: Replays last a second or two in browsers that open and close, which flickers when
    #: shown live. Instead one is recorded this often, and the viewer plays it slowly.
    CLIP_INTERVAL_SECONDS = 5.0

    def evaluate_many(self, findings: Sequence[Finding]) -> list[GateResult]:
        """Replay each distinct symptom by re-running the test case that found it.

        A replay counts as a reproduction when the same oracles, run on the fresh
        result, raise a finding with the identical symptom signature. Duplicate
        symptoms share one set of replays; every finding still gets a result.
        """
        from argus.agents.tester import browser_lost, execute_case
        from argus.browser.session import (
            BrowserSessionFactory,
            BrowserUnresponsive,
            get_run_browser,
        )
        from argus.cancellation import is_cancelled
        from argus.config import settings
        from argus.oracles import Execution, evaluate

        groups: dict[str, list[Finding]] = {}
        for finding in findings:
            # The oracle phase lists a finding once per result that raised it.
            group = groups.setdefault(finding.symptom_signature, [])
            if all(item.id != finding.id for item in group):
                group.append(finding)
        case_for = self.finding_cases or {}
        attempts = self.REPLAY_ATTEMPTS
        threshold = 2 / 3

        next_clip = 0.0

        async def gate_all() -> list[tuple[list[Finding], int, int]]:
            semaphore = asyncio.Semaphore(settings.test_concurrency)
            async with BrowserSessionFactory(artifact_dir=self.layout.artifacts_dir) as factory:
                async def replay_group(group: list[Finding]) -> tuple[list[Finding], int, int]:
                    nonlocal next_clip
                    representative = group[0]
                    case = next((case_for[item.id] for item in group if item.id in case_for), None)
                    if case is None:
                        return group, 0, 0
                    successes = completed = 0
                    async with semaphore:
                        for attempt in range(attempts):
                            if is_cancelled(self.layout.run_dir.name):
                                break
                            # Stop once the verdict cannot change: 2 reproductions
                            # accept, 2 misses reject (or leave it flaky).
                            if successes >= 2 or completed - successes >= 2:
                                break
                            try:
                                session, _ = await factory.new_context(
                                    get_run_browser(self.layout.run_dir.name),
                                    artifact_id=f"gate-{representative.id[:32]}-{attempt + 1}",
                                )
                            except BrowserUnresponsive:
                                continue
                            clip: list[dict] = []
                            recording: dict = {}
                            now = asyncio.get_running_loop().time()
                            if self.on_clip is not None and now >= next_clip:
                                next_clip = now + self.CLIP_INTERVAL_SECONDS
                                recording = {"record_replay": True, "save_replay": False,
                                             "on_replay_events": clip.extend}
                            try:
                                verdict, evidence, duration = await execute_case(
                                    session, case, self.layout, initial_url=self.target_url,
                                    **recording,
                                )
                            finally:
                                await session.close()
                            if clip and self.on_clip is not None:
                                self.on_clip({"case_id": case.id, "finding_id": representative.id,
                                              "attempt": attempt + 1, "events": clip})
                            if browser_lost(evidence):
                                continue  # says nothing about the bug, so it is not a miss
                            completed += 1
                            result = TestResult(test_id=case.id, verdict=verdict, evidence=evidence,
                                                duration_ms=duration)
                            replayed = evaluate(Execution(test_case=case, result=result,
                                                          target_url=self.target_url))
                            if any(item.symptom_signature == representative.symptom_signature
                                   for item in replayed):
                                successes += 1
                    publish(group, completed, successes)
                    return group, completed, successes

                return await asyncio.gather(*(replay_group(group) for group in groups.values()))

        def decide(completed: int, successes: int) -> str:
            if successes >= 2:
                return "ACCEPTED"
            if completed - successes >= 2:
                return "REJECTED" if successes == 0 else "FLAKY"
            return "FLAKY"  # Not enough observations to decide either way.

        def gate_results(group: list[Finding], completed: int, successes: int) -> list[GateResult]:
            return [GateResult(finding_id=finding.id, verdict=decide(completed, successes),
                               attempts=completed, successes=successes, threshold=threshold)
                    for finding in group]

        def publish(group: list[Finding], completed: int, successes: int) -> None:
            # Stream verdicts as each symptom finishes so the UI never sits on "Verifying…".
            for result in gate_results(group, completed, successes):
                self.layout.append_event(RunEvent(
                    id=uuid4().hex, run_id=self.layout.run_dir.name, agent="gate",
                    correlation_id=result.finding_id, type="gate_result",
                    payload=result.model_dump(mode="json"),
                ))
            self.published_live = True

        results: list[GateResult] = []
        for group, completed, successes in run_stoppable(self.layout.run_dir.name, gate_all()):
            reproduction = ReproductionResult(attempts=completed, successes=successes,
                                              contexts=["fresh"] * completed)
            for finding in group:
                self.reproduction[finding.id] = reproduction
            results.extend(gate_results(group, completed, successes))
        return results


class LiveRedTeam:
    """Adversarial reviewer (C-07): spec re-check by a second model plus variation replays."""

    def __init__(
        self,
        run_id: str,
        gateway: ModelGateway,
        target_url: str,
        layout: RunArtifactLayout,
        finding_cases: dict[str, TestCase] | None = None,
    ) -> None:
        self.run_id = run_id
        self.gateway = gateway
        self.target_url = target_url
        self.layout = layout
        self.finding_cases = finding_cases if finding_cases is not None else {}

    def verify(self, finding: Finding, spec: Spec, evidence: Evidence) -> VerificationResult:
        return self.verify_many([finding], spec, {finding.id: evidence})[0]

    def verify_many(self, findings: Sequence[Finding], spec: Spec,
                    evidence: dict[str, Evidence]) -> list[VerificationResult]:
        """Review every finding in one pass: model calls are batched, no browser is used."""
        from argus.agents.red_team import (
            GATE_ACCEPT_MIN_SUCCESSES,
            RedTeamReviewer,
            ReviewItem,
            claim_for_finding,
        )

        results: dict[int, VerificationResult] = {}
        items: list[tuple[int, ReviewItem]] = []
        for index, finding in enumerate(findings):
            reproduction = evidence[finding.id].reproduction
            if reproduction.attempts and reproduction.successes < GATE_ACCEPT_MIN_SUCCESSES:
                # The gate did not accept it, so it will never be reported: spend no tokens.
                results[index] = VerificationResult(
                    finding_id=finding.id, verdict="INCONCLUSIVE",
                    reason="Not reviewed: the evidence gate did not accept this finding.",
                )
                continue
            case = self.finding_cases.get(finding.id)
            claim = claim_for_finding(finding, spec, case.claim_ids if case else ())
            items.append((index, ReviewItem(finding, evidence[finding.id], claim,
                                            case.id if case else None)))
        if items:
            reviewer = RedTeamReviewer(self.gateway, run_id=self.run_id)
            reviewed = run_stoppable(self.run_id, reviewer.review_many([item for _, item in items]))
            for (index, _), result in zip(items, reviewed, strict=True):
                results[index] = result
        return [results[index] for index in range(len(findings))]


class LiveReporter:
    def build(self, findings, gates, verifications, evidence_by_finding):
        from argus.agents.red_team import requires_red_team_confirmation
        from argus.agents.reporter import build_report

        gate_by_id = {item.finding_id: item for item in gates}
        verification_by_id = {item.finding_id: item for item in verifications}

        async def build_all():
            reports = []
            for finding in findings:
                gate = gate_by_id.get(finding.id)
                verification = verification_by_id.get(finding.id)
                evidence = evidence_by_finding.get(finding.id)
                if not gate or not verification or evidence is None:
                    continue
                if gate.verdict != "ACCEPTED" or verification.verdict == "REFUTED":
                    continue
                if requires_red_team_confirmation(finding) and verification.verdict != "CONFIRMED":
                    continue  # low-confidence temporal findings need the Red Team's confirmation
                # The report's numbered steps must be the ones actually executed
                # (test-data placeholders filled in), i.e. the evidence's steps.
                finding = finding.model_copy(update={"steps": list(evidence.steps)})
                try:
                    document = await build_report(
                        finding, evidence, gate=gate, verification=verification,
                    )
                except Exception:
                    logger.exception("Skipping report for %s", finding.id)
                    continue
                reports.append(document.report)
            return reports

        return asyncio.run(build_all())


class LiveExporter:
    def __init__(self, target_url: str = "", run_id: str = "") -> None:
        self.target_url = target_url
        self.run_id = run_id
        self.spec: Spec | None = None
        self.bugs: list = []
        self.findings: list[Finding] = []
        self.all_test_cases: list[TestCase] = []

    def set_spec(self, spec: Spec) -> None:
        self.spec = spec

    def set_context(
        self,
        *,
        spec: Spec | None = None,
        bugs: Sequence = (),
        findings: Sequence[Finding] = (),
        test_cases: Sequence[TestCase] = (),
    ) -> None:
        self.spec = spec
        self.bugs = list(bugs)
        self.findings = list(findings)
        self.all_test_cases = list(test_cases)

    def _filter_flaky(self, test_cases: Sequence[TestCase], destination: Path) -> list[TestCase]:
        """B-09 (opt-in): re-run each journey with fresh data; quarantine unstable ones.

        Returns the stable journeys. Flaky ones are written to ``tests/quarantine/``
        with a readable reason, and the measured flake rate goes to ``metrics.json``.
        """
        from argus.cancellation import raise_if_cancelled
        from argus.config import settings
        from argus.reporter.flake_filter import (
            check_cases_stability_async,
            quarantine_test,
            summarize_checks,
            write_flake_metrics,
        )

        project_root = destination.parent if destination.name == "tests" else destination
        run_id = self.run_id or "flake"
        checks = run_stoppable(run_id, check_cases_stability_async(
            test_cases,
            attempts=settings.flake_attempts,
            target_url=self.target_url,
            concurrency=settings.test_concurrency,
            run_id=run_id,
            cancel_check=lambda: raise_if_cancelled(run_id) if self.run_id else None,
        ))
        stable: list[TestCase] = []
        quarantined: list[str] = []
        for case, check in zip(test_cases, checks, strict=True):
            if check.stable:
                stable.append(case)
                continue
            quarantine_test(case, project_root / "tests" / "quarantine", check.quarantine_reason,
                            base_url=self.target_url, spec=self.spec)
            quarantined.append(case.id)
        write_flake_metrics(
            project_root / "metrics.json",
            summarize_checks(checks, runs=settings.flake_attempts),
            quarantined_ids=quarantined,
        )
        logger.info("Flake filter: %d stable, %d quarantined (%d attempts each)",
                    len(stable), len(quarantined), settings.flake_attempts)
        return stable

    def export(self, test_cases: Sequence[TestCase], destination: Path) -> list[Path]:
        # The supervisor passes only passing journeys into tests/generated/, while
        # verified BugReports export repro specs into tests/repro/.
        from argus.config import settings
        from argus.reporter.playwright_export import PlaywrightExporter

        if settings.flake_filter_enabled and test_cases and self.target_url:
            test_cases = self._filter_flaky(test_cases, destination)
        exporter = PlaywrightExporter(target_url=self.target_url, spec=self.spec)
        exporter.set_context(
            spec=self.spec,
            bugs=self.bugs,
            findings=self.findings,
            test_cases=self.all_test_cases or test_cases,
        )
        return exporter.export(test_cases, destination)


def build_live_components(
    *,
    run_id: str,
    target_url: str,
    layout: RunArtifactLayout,
    on_screencast_frame: Callable[[dict], None] | None = None,
    on_action: Callable[[dict], None] | None = None,
    on_replay: Callable[[dict], None] | None = None,
    followed_worker: Callable[[], int | None] | None = None,
    on_clip: Callable[[dict], None] | None = None,
) -> dict:
    """Return runtime roles for the actual browser pipeline."""

    def actions_from(agent: str) -> Callable[[dict], None] | None:
        """Name the acting agent on each live cue, so viewers can label its cursor."""
        if on_action is None:
            return None
        return lambda action: on_action({**action, "agent": agent})

    from argus.components import ROLE_PROTOCOLS
    from argus.recorded.tape import get_run_tape
    from argus.stubs import GoldenFixtures, build_demo_registry

    tape = get_run_tape(run_id)
    gateway = ModelGateway(tape.model_settings() if tape is not None and tape.playing else None, tape=tape)
    # Shared between tester (writer) and gate (reader) so findings replay their own case.
    finding_cases: dict[str, TestCase] = {}
    fixtures = GoldenFixtures()
    registry = build_demo_registry(fixtures, layout)
    factories = {
        "spec_parser": lambda: LiveSpecParser(
            run_id,
            gateway,
            target_url=target_url,
            layout=layout,
            on_screencast_frame=on_screencast_frame,
        ),
        "explorer": lambda: LiveExplorer(
            layout,
            gateway=gateway,
            run_id=run_id,
            on_screencast_frame=on_screencast_frame,
            on_action=actions_from("explorer"),
        ),
        "playbook": LivePlaybook,
        "binder": lambda: LiveBinder(run_id, gateway),
        "tester": lambda: LiveTester(
            layout,
            on_screencast_frame=on_screencast_frame,
            on_action=actions_from("tester"),
            finding_cases=finding_cases,
            on_replay=on_replay,
            followed_worker=followed_worker,
        ),
        "oracle": lambda: LiveOracle(target_url),
        "gate": lambda: LiveGate(
            target_url, layout, finding_cases, on_clip=on_clip,
        ),
        "red_team": lambda: LiveRedTeam(run_id, gateway, target_url, layout, finding_cases),
        "reporter": LiveReporter,
        "exporter": lambda: LiveExporter(target_url, run_id=run_id),
        "event_bus": lambda: LiveEventBus(layout),
    }
    for role, factory in factories.items():
        registry.register_real(role, factory)
    return registry.build(real_roles=ROLE_PROTOCOLS.keys())
