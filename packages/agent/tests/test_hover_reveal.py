"""Controls that only appear on hover: the hover probe finds them, tests hover first."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from argus_contracts.artifacts import RunArtifactLayout
from argus_contracts.models import ElementCatalogEntry, Step, TestCase

from argus.agents.reveal import catalog_with_hover_reveals, with_reveal_steps
from argus.agents.tester import execute_case
from argus.browser.session import BrowserSessionFactory
from argus.perception.hover_probe import (
    HoverProbeResult,
    HoverProbeTargetResult,
    RevealedElement,
    probe_pages_hover,
)

ACCOUNT = 'role=button[name="Account"]'
LOG_OUT = 'role=button[name="Log out"]'

_PAGE = b"""<!doctype html><html><head><title>Hover menu</title><style>
  .menu .items { display: none; }
  .menu:hover .items, .menu:focus-within .items { display: block; }
</style></head><body><main>
  <nav class="menu"><button type="button">Account</button>
    <div class="items"><button type="button"
      onclick="document.getElementById('status').textContent='Logged out'">Log out</button></div>
  </nav>
  <p id="status" role="status">Signed in</p>
</main></body></html>"""


def _element(name: str, visible: bool) -> ElementCatalogEntry:
    return ElementCatalogEntry(id=name, role="button", name=name, visible=visible, enabled=True,
                               in_viewport=visible, semantic_locator=f'role=button[name="{name}"]')


def _result(url: str = "http://app.test/") -> HoverProbeResult:
    revealed = RevealedElement(element=_element("Log out", True), hiding_mechanism="display",
                               keyboard_reachable=True, dismissed_on_unhover=True,
                               dismissed_on_escape=True)
    target = HoverProbeTargetResult(trigger_locator=ACCOUNT, trigger_role="button",
                                    trigger_name="Account", revealed=(revealed,))
    return HoverProbeResult(url=url, pre_hover_catalog=(), keyboard_stops=(), targets_probed=1,
                            target_results=(target,), findings=())


def test_hover_revealed_control_records_its_trigger():
    catalog = {e.name: e for e in catalog_with_hover_reveals(
        [_element("Account", True), _element("Log out", False)], [_result()])}
    assert catalog["Log out"].visible is True
    assert catalog["Log out"].state["reveal_hover"] == ACCOUNT
    assert catalog["Log out"].state["reveal_url"] == "http://app.test/"
    assert "reveal_hover" not in catalog["Account"].state


def test_already_visible_control_is_left_alone():
    catalog = catalog_with_hover_reveals([_element("Account", True), _element("Log out", True)],
                                         [_result()])
    assert all("reveal_hover" not in e.state for e in catalog)


def test_hover_is_inserted_before_each_use_and_on_the_right_page():
    elements = catalog_with_hover_reveals([_element("Account", True)], [_result("http://app.test/a")])
    case = with_reveal_steps(TestCase(id="c", journey="j", description="d", steps=[
        Step(action="click", locator=LOG_OUT), Step(action="click", locator=LOG_OUT)]),
        elements, "http://app.test/")
    assert [(s.action, s.locator or s.value) for s in case.steps] == [
        ("goto", "http://app.test/a"), ("hover", ACCOUNT), ("click", LOG_OUT),
        ("hover", ACCOUNT), ("click", LOG_OUT)]


@contextmanager
def _serve() -> Iterator[str]:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(_PAGE)

        def log_message(self, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/"
    finally:
        server.shutdown()
        server.server_close()


def test_hover_menu_item_is_found_and_clicked(tmp_path):
    layout = RunArtifactLayout(tmp_path / "runs", "run-hover").initialize()
    with _serve() as url:
        results = asyncio.run(probe_pages_hover([url], target_url=url, layout=layout))
        catalog = {e.name: e for e in catalog_with_hover_reveals([_element("Account", True)], results)}
        assert catalog["Log out"].state["reveal_hover"]  # the menu or its button

        case = with_reveal_steps(TestCase(id="logout", journey="Log out", description="d", steps=[
            Step(action="click", locator=LOG_OUT, timeout_ms=4000),
            Step(action="assert", value="Logged out", timeout_ms=4000)]),
            list(catalog.values()), url)

        async def scenario():
            async with BrowserSessionFactory(artifact_dir=layout.artifacts_dir) as factory:
                session, _ = await factory.new_context("chromium", artifact_id="logout")
                try:
                    return await execute_case(session, case, layout, initial_url=url)
                finally:
                    await session.close()

        verdict, evidence, _ = asyncio.run(asyncio.wait_for(scenario(), timeout=120))
    assert verdict == "PASS", evidence.actual
