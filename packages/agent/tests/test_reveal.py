"""Controls inside dialogs: the explorer records the click that opens them, tests replay it."""

from __future__ import annotations

import asyncio
import importlib.util
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import ThreadingHTTPServer
from pathlib import Path

from argus_contracts.artifacts import RunArtifactLayout
from argus_contracts.models import (
    AppGraph,
    AppGraphEdge,
    AppGraphNode,
    ElementCatalogEntry,
    Step,
    TestCase,
)

from argus.agents.explorer_crawler import crawl_app
from argus.agents.reveal import catalog_with_reveals, with_reveal_steps
from argus.agents.tester import execute_case
from argus.browser.session import BrowserSessionFactory

REPO_ROOT = Path(__file__).resolve().parents[3]
SIGN_IN = 'role=button[name="Sign in"]'


def _element(element_id: str, name: str, visible: bool, role: str = "textbox") -> ElementCatalogEntry:
    return ElementCatalogEntry(id=element_id, role=role, name=name, visible=visible, enabled=True,
                               in_viewport=visible, semantic_locator=f'role={role}[name="{name}"]')


def _graph() -> AppGraph:
    page = [_element("signin", "Sign in", True, "button"), _element("user", "Display name", False)]
    dialog = [_element("signin", "Sign in", True, "button"), _element("user", "Display name", True)]
    return AppGraph(adjacency={}, nodes=[
        AppGraphNode(id="dialog", url="http://app.test/", signature="d", elements=dialog),
        AppGraphNode(id="page", url="http://app.test/", signature="p", elements=page),
    ], edges=[AppGraphEdge(source="page", target="dialog", action="button", locator=SIGN_IN)])


def test_dialog_fields_are_visible_with_the_click_that_opens_them():
    catalog = {element.name: element for element in catalog_with_reveals(_graph())}
    assert catalog["Display name"].visible is True
    assert catalog["Display name"].state["reveal"] == [SIGN_IN]
    assert "reveal" not in catalog["Sign in"].state  # on the plain page, no click needed


def test_reveal_click_is_inserted_once_and_again_after_navigation():
    catalog = catalog_with_reveals(_graph())
    fill = Step(action="fill", locator='role=textbox[name="Display name"]', value="ada")
    case = TestCase(id="c", journey="j", description="d", steps=[fill, fill, Step(action="reload"), fill])
    actions = [(step.action, step.locator) for step in with_reveal_steps(case, catalog).steps]
    assert actions == [("click", SIGN_IN), ("wait", ""), ("fill", fill.locator), ("fill", fill.locator),
                       ("reload", ""), ("click", SIGN_IN), ("wait", ""), ("fill", fill.locator)]


def test_case_that_already_opens_the_dialog_is_left_alone():
    catalog = catalog_with_reveals(_graph())
    case = TestCase(id="c", journey="j", description="d", steps=[
        Step(action="click", locator=SIGN_IN),
        Step(action="fill", locator='role=textbox[name="Display name"]', value="ada")])
    assert with_reveal_steps(case, catalog) == case


@contextmanager
def realworld() -> Iterator[str]:
    loader = importlib.util.spec_from_file_location("reveal_realworld", REPO_ROOT / "apps" / "sample-realworld" / "app.py")
    assert loader is not None and loader.loader is not None
    module = importlib.util.module_from_spec(loader)
    loader.loader.exec_module(module)
    module.BUGS = module.BugRegistry("")
    module.reset_state()
    server = ThreadingHTTPServer(("127.0.0.1", 0), module.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_story_form_inside_a_dialog_is_found_and_filled(tmp_path):
    with realworld() as url:
        graph = asyncio.run(crawl_app(url, tmp_path / "graph.json", max_pages=3, max_steps=60))
        catalog = {element.name: element for element in catalog_with_reveals(graph)}
        title = catalog["Title"]
        assert title.visible and title.state["reveal"] == ['role=button[name="Write a story"]']

        case = with_reveal_steps(TestCase(id="story", journey="Write a story", description="d", steps=[
            Step(action="fill", locator=title.semantic_locator, value="Dialogs work", timeout_ms=4000),
            Step(action="assert_input_value", locator=title.semantic_locator, value="Dialogs work")]),
            list(catalog.values()), url)
        layout = RunArtifactLayout(tmp_path / "runs", "run-reveal").initialize()

        async def scenario():
            async with BrowserSessionFactory(artifact_dir=layout.artifacts_dir) as factory:
                session, _ = await factory.new_context("chromium", artifact_id="story")
                try:
                    return await execute_case(session, case, layout, initial_url=url)
                finally:
                    await session.close()

        verdict, evidence, _ = asyncio.run(asyncio.wait_for(scenario(), timeout=120))
    assert verdict == "PASS", evidence.actual
    assert case.steps[0].action == "click" and case.steps[0].locator == 'role=button[name="Write a story"]'


def test_close_button_leading_back_to_the_page_still_finds_the_plain_page():
    graph = _graph()
    graph = graph.model_copy(update={"edges": [*graph.edges, AppGraphEdge(
        source="dialog", target="page", action="button", locator='role=button[name="Close"]')]})
    catalog = {element.name: element for element in catalog_with_reveals(graph)}
    assert catalog["Display name"].state["reveal"] == [SIGN_IN]
    assert "reveal" not in catalog["Sign in"].state
