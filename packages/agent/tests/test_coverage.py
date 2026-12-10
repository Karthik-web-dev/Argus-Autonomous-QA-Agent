from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from typing import Any, Self
from urllib.parse import urlsplit

from argus.agents.explorer import GuidedExplorer
from argus.browser.session import BrowserSessionFactory
from argus.cli import app
from argus.coverage import (
    BENCHMARK_DENOMINATORS,
    CoverageDenominators,
    compute_coverage,
    compute_coverage_for_run,
    emit_coverage_update,
    load_benchmark_denominators,
    normalize_route,
    route_matches,
)
from argus.graph.build import run_supervisor
from argus.models import TIERS, ModelGateway, ModelRoute, ModelSettings
from argus.stubs import GoldenFixtures, build_demo_registry
from argus_contracts.artifacts import RunArtifactLayout
from argus_contracts.models import (
    AppGraph,
    AppGraphNode,
    ElementCatalogEntry,
    Evidence,
    RunEvent,
    Spec,
    Step,
    TestCase,
    TestResult,
)
from playwright.async_api import Route
from typer.testing import CliRunner

_REPO_ROOT = Path(__file__).resolve().parents[3]
_CATALOG_LINE_RE = re.compile(r"\[([^\]]+)\]\s+(\S+)\s+\"([^\"]*)\"")


class _FakeProvider:
    def __init__(self, handler: Any) -> None:
        self._handler = handler
        self.calls = 0

    async def generate(self, **request: Any) -> tuple[dict[str, Any], int]:
        self.calls += 1
        return self._handler(request, self.calls), 12


def _gateway(tmp_path: Path, provider: _FakeProvider) -> ModelGateway:
    routes = {tier: ModelRoute("test", f"{tier}-model", "https://unused.invalid") for tier in TIERS}
    return ModelGateway(
        ModelSettings(
            routes=routes,
            mode="record",
            cassette_dir=tmp_path,
            max_calls_per_run=50,
            max_tokens_per_call=2048,
            max_tokens_per_run=50_000,
        ),
        provider=provider,
    )


class _RoutedSessionFactory:
    def __init__(self, artifact_dir: Path, routes: dict[str, str]) -> None:
        self._factory = BrowserSessionFactory(artifact_dir=artifact_dir)
        self._routes = routes

    async def __aenter__(self) -> Self:
        await self._factory.start()
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        await self._factory.close()

    async def new_context(self, browser_type: str = "chromium", **_kwargs: Any):
        session, cdp = await self._factory.new_context(browser_type)

        async def handle_route(route: Route) -> None:
            url = route.request.url
            if url in self._routes:
                await route.fulfill(
                    status=200,
                    content_type="text/html; charset=utf-8",
                    body=self._routes[url],
                )
                return
            await route.fallback()

        await session.page.route("**/*", handle_route)
        return session, cdp


def _conduit_spec() -> Spec:
    return Spec(
        description=(
            "Conduit blogging application with user sign-up (/register), login (/login), "
            "article editor (/editor), article detail view (/article/hello-argus), "
            "and user profile (/profile/alice)."
        ),
        journeys=[
            TestCase(id="j-signup", journey="Sign up", description="Register account", steps=[Step(action="goto", value="/register")]),
            TestCase(id="j-login", journey="Log in", description="Sign in", steps=[Step(action="goto", value="/login")]),
            TestCase(id="j-editor", journey="Create article", description="Publish article", steps=[Step(action="goto", value="/editor")]),
            TestCase(id="j-article", journey="Read article", description="Inspect article", steps=[Step(action="goto", value="/article/hello-argus")]),
            TestCase(id="j-profile", journey="View profile", description="Open profile", steps=[Step(action="goto", value="/profile/alice")]),
        ],
    )


def _conduit_routes() -> dict[str, str]:
    nav = (
        "<nav>"
        "<a href='http://conduit.test/'>Home</a>"
        "<a href='http://conduit.test/register'>Sign up</a>"
        "<a href='http://conduit.test/login'>Sign in</a>"
        "<a href='http://conduit.test/editor'>New Article</a>"
        "<a href='http://conduit.test/profile/alice'>Profile</a>"
        "</nav>"
    )
    return {
        "http://conduit.test/": f"<!doctype html><html><title>Conduit</title><body>{nav}<h1>Global Feed</h1></body></html>",
        "http://conduit.test/register": (
            f"<!doctype html><html><title>Sign up</title><body>{nav}<h1>Sign up</h1>"
            "<form onsubmit='event.preventDefault();'>"
            "<label for='u'>Username</label><input id='u' aria-label='Username' type='text' />"
            "<button type='submit'>Create account</button>"
            "</form></body></html>"
        ),
        "http://conduit.test/login": (
            f"<!doctype html><html><title>Sign in</title><body>{nav}<h1>Sign in</h1>"
            "<form onsubmit='event.preventDefault();'>"
            "<label for='le'>Email</label><input id='le' aria-label='Email' type='email' />"
            "<label for='lp'>Password</label><input id='lp' aria-label='Password' type='password' />"
            "<button type='submit'>Log in</button>"
            "</form></body></html>"
        ),
        "http://conduit.test/editor": (
            f"<!doctype html><html><title>Editor</title><body>{nav}<h1>New Article</h1>"
            "<form onsubmit=\"event.preventDefault(); window.location.href='http://conduit.test/article/hello-argus';\">"
            "<label for='t'>Article Title</label><input id='t' aria-label='Article Title' type='text' />"
            "<button type='submit'>Publish Article</button>"
            "</form></body></html>"
        ),
        "http://conduit.test/article/hello-argus": (
            f"<!doctype html><html><title>Hello Argus</title><body>{nav}<h1>Hello Argus</h1></body></html>"
        ),
        "http://conduit.test/profile/alice": (
            f"<!doctype html><html><title>Profile</title><body>{nav}<h1>alice</h1></body></html>"
        ),
    }


def _find_el_id(prompt: str, *, role: str, name: str) -> str | None:
    for el_id, el_role, el_name in _CATALOG_LINE_RE.findall(prompt):
        if el_role == role and name.lower() in el_name.lower():
            return el_id
    return None


def _conduit_policy_handler(request: dict[str, Any], _call_num: int) -> dict[str, Any]:
    prompt = request["prompt"]
    match = re.search(r"^Current URL:\s*(.+)$", prompt, flags=re.MULTILINE)
    path = urlsplit(match.group(1).strip()).path if match else "/"

    def decision(action: str, rationale: str, *, element_id: str = "", value: str = "") -> dict[str, Any]:
        return {"action": action, "element_id": element_id, "target_url": "", "value": value, "rationale": rationale}

    if path == "/":
        return decision("click", "Open Sign up page.", element_id=_find_el_id(prompt, role="link", name="Sign up") or "")
    if path == "/register":
        u_id = _find_el_id(prompt, role="textbox", name="Username") or ""
        if u_id and "fill:" not in prompt:
            return decision("fill", "Fill username in registration form.", element_id=u_id, value="alice")
        return decision("click", "Navigate to Sign in page.", element_id=_find_el_id(prompt, role="link", name="Sign in") or "")
    if path == "/login":
        return decision("click", "Open article editor.", element_id=_find_el_id(prompt, role="link", name="New Article") or "")
    if path == "/editor":
        t_id = _find_el_id(prompt, role="textbox", name="Article Title") or ""
        if t_id and f"fill:{t_id}" not in prompt:
            return decision("fill", "Fill article title.", element_id=t_id, value="Hello Argus")
        return decision("click", "Publish article.", element_id=_find_el_id(prompt, role="button", name="Publish Article") or "")
    if path.startswith("/article/"):
        return decision("click", "Open profile page.", element_id=_find_el_id(prompt, role="link", name="Profile") or "")
    return decision("done", "Visited target Conduit routes.")


def test_conduit_run_matches_hand_count_and_emits_valid_coverage_events(tmp_path: Path) -> None:
    async def scenario() -> None:
        routes = _conduit_routes()
        spec = _conduit_spec()
        layout = RunArtifactLayout(tmp_path / "runs", "conduit-cov").initialize()
        explorer = GuidedExplorer(
            gateway=_gateway(tmp_path / "cassettes", _FakeProvider(_conduit_policy_handler)),
            spec=spec,
            run_id="conduit-cov",
            layout=layout,
            session_factory=lambda artifact_dir: _RoutedSessionFactory(artifact_dir, routes),
        )
        graph = await explorer.explore("http://conduit.test/")

        # Hand count after exploration:
        # Visited routes: /, /register, /login, /editor, /article/hello-argus, /profile/alice (6 of 8).
        conduit_denoms = load_benchmark_denominators("conduit")
        explore_report = compute_coverage(
            app_graph=graph,
            discovered_elements=[el for node in graph.nodes if node.captured for el in node.elements],
            spec=spec,
            action_events=explorer.action_events,
            denominators=conduit_denoms,
            target_url="http://conduit.test/",
        )
        assert explore_report.route.covered == 6
        assert explore_report.route.total == 8
        assert explore_report.route.ratio == 6 / 8
        assert explore_report.route.covered_items == (
            "/",
            "/login",
            "/register",
            "/article/:slug",
            "/editor",
            "/profile/:username",
        )
        # Explorer filled Username (/register) and Title + Publish (/editor); /login form untouched.
        assert explore_report.form.covered == 2
        assert explore_report.form.total == 5
        assert explore_report.form.ratio == 2 / 5
        assert explore_report.spec_journey.covered == 0
        assert explore_report.spec_journey.total == 5

        # Discovered baseline (no manual denominator): 3 forms (/register, /login, /editor) -> 2/3.
        discovered_report = compute_coverage(
            app_graph=graph,
            discovered_elements=[el for node in graph.nodes if node.captured for el in node.elements],
            spec=spec,
            action_events=explorer.action_events,
            target_url="http://conduit.test/",
        )
        assert discovered_report.form.covered == 2
        assert discovered_report.form.total == 3
        assert discovered_report.form.ratio == 2 / 3

        # Hand-count interactive catalog elements touched by Explorer actions:
        # Nav link clicks/actions + form field fills & submit across visited pages.
        all_captured_elements: dict[str, ElementCatalogEntry] = {}
        for node in graph.nodes:
            if node.captured:
                for el in node.elements:
                    all_captured_elements.setdefault(el.id, el)
        expected_interacted_explore: set[str] = set()
        for act in explorer.action_events:
            if act["action"] not in {"click", "fill", "hover", "press", "type_text", "double_click"}:
                continue
            act_path = urlsplit(act["url"]).path or "/"
            matched = next(
                (
                    el
                    for node in graph.nodes
                    if node.captured and (urlsplit(node.url).path or "/") == act_path
                    for el in node.elements
                    if el.semantic_locator == act["locator"]
                ),
                None,
            )
            if matched is not None:
                expected_interacted_explore.add(matched.id)
        assert set(explore_report.element_interaction.covered_items) == expected_interacted_explore
        assert explore_report.element_interaction.total == len(all_captured_elements)
        assert explore_report.element_interaction.ratio == len(expected_interacted_explore) / len(all_captured_elements)

        # Standalone GuidedExplorer persisted a validated coverage_update event.
        events = [
            RunEvent.model_validate_json(line)
            for line in layout.events_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        explore_cov_events = [e for e in events if e.type == "coverage_update"]
        assert len(explore_cov_events) == 1
        assert explore_cov_events[0].agent == "explorer"
        assert explore_cov_events[0].payload["phase"] == "explore"
        assert explore_cov_events[0].payload["metrics"]["form"] == {
            "covered": 2,
            "total": 3,
            "ratio": 2 / 3,
            "source": "discovered",
        }

        # Add executed Tester results on Conduit:
        # j-signup (PASS), j-login (PASS, interacts with login form Email+Password+Log in),
        # j-editor (PASS), j-article (FAIL assertion after opening /article/hello-argus),
        # j-profile (INCONCLUSIVE -> excluded from spec_journey covered count).
        login_steps = [
            Step(action="goto", value="/login"),
            Step(action="fill", locator='role=textbox[name="Email"]', value="alice@example.test"),
            Step(action="fill", locator='role=textbox[name="Password"]', value="pass-123"),
            Step(action="click", locator='role=button[name="Log in"]'),
        ]
        article_steps = [
            Step(action="goto", value="/article/hello-argus"),
            Step(action="assert", locator='role=button[name="Edit Article"]'),
        ]
        test_results = [
            TestResult(
                test_id="j-signup",
                verdict="PASS",
                duration_ms=100,
                evidence=Evidence(steps=spec.journeys[0].steps),
            ),
            TestResult(
                test_id="j-login",
                verdict="PASS",
                duration_ms=120,
                evidence=Evidence(steps=login_steps),
            ),
            TestResult(
                test_id="j-editor",
                verdict="PASS",
                duration_ms=110,
                evidence=Evidence(steps=spec.journeys[2].steps),
            ),
            TestResult(
                test_id="j-article",
                verdict="FAIL",
                duration_ms=90,
                evidence=Evidence(
                    steps=article_steps,
                    failure_kind="assertion",
                    failed_step_index=1,
                    actual="Missing Edit Article button",
                ),
            ),
            TestResult(
                test_id="j-profile",
                verdict="INCONCLUSIVE",
                duration_ms=0,
                evidence=Evidence(steps=spec.journeys[4].steps),
            ),
        ]

        full_report = compute_coverage(
            app_graph=graph,
            discovered_elements=list(all_captured_elements.values()),
            spec=spec,
            test_cases=spec.journeys,
            test_results=test_results,
            events=events,
            denominators=conduit_denoms,
            target_url="http://conduit.test/",
        )
        # Parameterized /article/welcome visited alongside /article/hello-argus would still count /article/:slug once.
        assert full_report.route.covered == 6 and full_report.route.total == 8
        assert full_report.form.covered == 3 and full_report.form.total == 5
        assert full_report.spec_journey.covered == 4 and full_report.spec_journey.total == 5
        assert full_report.spec_journey.ratio == 4 / 5
        log_in_btn = next(el for el in all_captured_elements.values() if el.name == "Log in")
        assert log_in_btn.id in full_report.element_interaction.covered_items
        assert full_report.element_interaction.covered > explore_report.element_interaction.covered

        emitted = emit_coverage_update(
            full_report,
            run_id="conduit-cov",
            layout=layout,
            agent="tester",
            phase="test",
        )
        assert RunEvent.model_validate(emitted.model_dump()) == emitted
        assert emitted.payload["covered"] == sum(m.covered for m in full_report.metrics())
        assert emitted.payload["total"] == sum(m.total for m in full_report.metrics())

    asyncio.run(scenario())


def test_golden_fixtures_supervisor_graph_and_edge_cases(tmp_path: Path) -> None:
    fixtures = GoldenFixtures()
    hand_report = compute_coverage(
        app_graph=fixtures.app_graph,
        discovered_elements=fixtures.elements,
        spec=fixtures.spec,
        test_cases=fixtures.test_cases,
        test_results=fixtures.test_results,
    )
    # Fixtures: 8 routes listed in adjacency; only /feed reached via executed test_results (INCONCLUSIVE ignored).
    assert hand_report.route.covered == 1 and hand_report.route.total == 8
    assert hand_report.form.covered == 0 and hand_report.form.total == 2
    assert hand_report.spec_journey.covered == 2 and hand_report.spec_journey.total == 2
    assert hand_report.element_interaction.covered == 1 and hand_report.element_interaction.total == 8
    assert hand_report.as_state_dict() == {
        "route": 1 / 8,
        "form": 0.0,
        "spec_journey": 1.0,
        "element_interaction": 1 / 8,
    }

    # Supervisor graph emits page_discovered("/") during explore + executes goto /feed in test -> 2/8 routes.
    run_id = "cov-graph"
    layout = RunArtifactLayout(tmp_path / "runs", run_id).initialize()
    components = build_demo_registry(fixtures, layout).build()
    res = run_supervisor(
        components,
        target_url="https://demo.realworld.io",
        spec_description=fixtures.spec.description,
        output_dir=tmp_path,
        run_id=run_id,
    )
    assert res["state"].coverage == {
        "route": 2 / 8,
        "form": 0.0,
        "spec_journey": 1.0,
        "element_interaction": 1 / 8,
    }
    cov_events = [
        RunEvent.model_validate_json(line)
        for line in layout.events_path.read_text(encoding="utf-8").splitlines()
        if line.strip() and json.loads(line)["type"] == "coverage_update"
    ]
    assert [e.payload["phase"] for e in cov_events] == ["explore", "test"]
    for evt in cov_events:
        assert set(evt.payload["metrics"]) == {"route", "form", "spec_journey", "element_interaction"}

    # Zero-denominator guard.
    empty = compute_coverage()
    for metric in empty.metrics():
        assert metric.covered == 0
        assert metric.total == 0
        assert metric.ratio == 0.0

    # Interaction failure cutoff stops before failed_step_index; parameterized routes do not exceed denominator.
    nodes = [
        AppGraphNode(
            id="n1",
            url="http://app.test/article/one",
            signature="sig1",
            captured=True,
            elements=[
                ElementCatalogEntry(
                    id="el-like",
                    role="button",
                    name="Like",
                    semantic_locator='role=button[name="Like"]',
                    visible=True,
                    enabled=True,
                    in_viewport=True,
                ),
                ElementCatalogEntry(
                    id="el-share",
                    role="button",
                    name="Share",
                    semantic_locator='role=button[name="Share"]',
                    visible=True,
                    enabled=True,
                    in_viewport=True,
                ),
            ],
        ),
        AppGraphNode(
            id="n2",
            url="http://app.test/article/two",
            signature="sig2",
            captured=True,
            elements=[],
        ),
    ]
    failed_interaction = TestResult(
        test_id="tc-fail",
        verdict="FAIL",
        duration_ms=50,
        evidence=Evidence(
            steps=[
                Step(action="goto", value="/article/one"),
                Step(action="click", locator="role=button[name=Like]"),
                Step(action="click", locator="role=button[name=Share]"),
            ],
            failure_kind="interaction",
            failed_step_index=2,
        ),
    )
    partial = compute_coverage(
        app_graph=AppGraph(nodes=nodes),
        test_cases=[TestCase(id="tc-fail", journey="Fail share", description="d", source="spec")],
        test_results=[failed_interaction],
        denominators=CoverageDenominators(routes=("/article/:slug",)),
        target_url="http://app.test",
    )
    assert partial.route.covered == 1 and partial.route.total == 1
    assert partial.element_interaction.covered_items == ("el-like",)


def test_benchmark_docs_sync_sample_realworld_and_cli(tmp_path: Path) -> None:
    bench_doc = _REPO_ROOT / "docs" / "benchmark.md"
    doc_text = bench_doc.read_text(encoding="utf-8")
    for required in ("route", "form", "spec_journey", "element_interaction", "coverage_update"):
        assert required in doc_text

    assert load_benchmark_denominators("conduit", benchmark_doc=bench_doc) == BENCHMARK_DENOMINATORS["conduit"]
    assert load_benchmark_denominators("sample-realworld", benchmark_doc=bench_doc) == BENCHMARK_DENOMINATORS["sample-realworld"]

    assert normalize_route("http://conduit.test/article/hello-argus/#state-abcd1234", base_url="http://conduit.test/") == "/article/hello-argus"
    assert route_matches("/profile/alice", "/profile/:username")
    assert not route_matches("/profile/alice/settings", "/profile/:username")

    # Workbench single-page multi-form run.
    workbench_graph = AppGraph(
        nodes=[
            AppGraphNode(
                id="wb-home",
                url="http://127.0.0.1:3100/",
                signature="wb-sig",
                captured=True,
                elements=[
                    ElementCatalogEntry(
                        id="el-user",
                        role="textbox",
                        name="Display name",
                        semantic_locator='role=textbox[name="Display name"]',
                        form_group="login-form",
                        visible=True,
                        enabled=True,
                        in_viewport=True,
                    ),
                    ElementCatalogEntry(
                        id="el-title",
                        role="textbox",
                        name="Title",
                        semantic_locator='role=textbox[name="Title"]',
                        form_group="story-form",
                        visible=True,
                        enabled=True,
                        in_viewport=True,
                    ),
                ],
            )
        ]
    )
    wb_report = compute_coverage(
        app_graph=workbench_graph,
        action_events=[{"action": "fill", "url": "http://127.0.0.1:3100/", "locator": 'role=textbox[name="Display name"]'}],
        denominators=BENCHMARK_DENOMINATORS["sample-realworld"],
        target_url="http://127.0.0.1:3100/",
    )
    assert wb_report.route.covered == 1 and wb_report.route.total == 1
    assert wb_report.form.covered == 1 and wb_report.form.total == 5
    assert wb_report.form.ratio == 0.2

    # CLI command on a fixture supervisor run directory.
    run_dir = tmp_path / "runs" / "cli-cov-run"
    fixtures = GoldenFixtures()
    layout = RunArtifactLayout(tmp_path / "runs", "cli-cov-run").initialize()
    run_supervisor(
        build_demo_registry(fixtures, layout).build(),
        target_url="https://demo.realworld.io",
        spec_description=fixtures.spec.description,
        output_dir=tmp_path,
        run_id="cli-cov-run",
    )
    report_out = tmp_path / "cov_out.json"
    cli_res = CliRunner().invoke(
        app,
        ["coverage", str(run_dir), "--benchmark", "conduit", "--emit", "--output", str(report_out)],
    )
    assert cli_res.exit_code == 0, cli_res.output
    assert report_out.is_file()
    saved_report = json.loads(report_out.read_text(encoding="utf-8"))
    assert saved_report["route"]["covered"] == 2 and saved_report["route"]["total"] == 8
    assert saved_report["spec_journey"]["covered"] == 2 and saved_report["spec_journey"]["total"] == 2
    last_event = RunEvent.model_validate_json(
        layout.events_path.read_text(encoding="utf-8").splitlines()[-1]
    )
    assert last_event.type == "coverage_update"
    assert last_event.payload["phase"] == "summary"
    assert compute_coverage_for_run(run_dir, denominators=BENCHMARK_DENOMINATORS["conduit"]).route.ratio == 2 / 8


def test_a_guessed_url_that_does_not_exist_is_not_a_route() -> None:
    def opened(path: str, status: int) -> tuple[TestCase, TestResult]:
        steps = [Step(action="goto", value=path)]
        case = TestCase(id=f"open{path}", journey="Open", description="Open a page", steps=steps)
        network = [{"url": f"http://shop.test{path}", "status": status, "resource_type": "document"}]
        return case, TestResult(test_id=case.id, verdict="PASS", duration_ms=1,
                                evidence=Evidence(steps=steps, expected="", actual="", network=network))

    cases, results = zip(opened("/account", 404), opened("/deals", 200), strict=True)
    report = compute_coverage(target_url="http://shop.test/", test_cases=cases, test_results=results)
    assert "/deals" in report.route.covered_items
    assert "/account" not in report.route.denominator_items
