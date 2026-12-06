"""Controls that only appear after a click (a dialog, a menu, a drawer).

The explorer records each state it reaches by clicking a button on the same page as its
own graph node, joined to the page by a "button" edge. This module turns that into:

* a catalog where each element is taken from a state in which it is visible, carrying
  ``state["reveal"]`` (the clicks that open that state) and ``state["reveal_url"]``;
* test cases that perform those clicks before using such an element, so a form inside
  a "Sign in" dialog is opened before its fields are filled.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable, Sequence
from urllib.parse import urljoin, urlparse

from argus_contracts.models import AppGraph, ElementCatalogEntry, Step, TestCase

#: Pause after a reveal click so an opening dialog or menu is ready for input.
REVEAL_SETTLE_MS = 300


def reveal_paths(graph: AppGraph) -> dict[str, tuple[str, tuple[str, ...]]]:
    """For each captured state, (page URL, clicks from the plain page that reach it)."""
    nodes = {node.id: node for node in graph.nodes if node.captured}
    in_place = [edge for edge in graph.edges
                if edge.action == "button" and edge.source in nodes and edge.target in nodes
                and _same_page(nodes[edge.source].url, nodes[edge.target].url)]
    revealed = {edge.target for edge in in_place}
    paths: dict[str, tuple[str, tuple[str, ...]]] = {}
    queue: deque[str] = deque()
    # The plain page: a state no in-place click leads to. A model-driven explorer may
    # also click a dialog's Close button, which leads back to it; for a page whose
    # states all have an incoming click, take the state with the fewest visible
    # controls (closed dialogs hide theirs).
    by_page: dict[tuple[str, str], list[str]] = {}
    for node in nodes.values():
        by_page.setdefault(_page_key(node.url), []).append(node.id)
    for ids in by_page.values():
        roots = [node_id for node_id in ids if node_id not in revealed]
        if not roots:
            roots = [min(ids, key=lambda node_id: (sum(item.visible for item in nodes[node_id].elements), node_id))]
        for node_id in roots:
            paths[node_id] = (nodes[node_id].url, ())
            queue.append(node_id)
    while queue:
        current = queue.popleft()
        url, clicks = paths[current]
        for edge in in_place:
            if edge.source == current and edge.target not in paths:
                paths[edge.target] = (url, (*clicks, edge.locator))
                queue.append(edge.target)
    for node_id, node in nodes.items():  # unreachable states keep their controls, unopened
        paths.setdefault(node_id, (node.url, ()))
    return paths


def catalog_with_reveals(graph: AppGraph) -> list[ElementCatalogEntry]:
    """One entry per element, preferring a state where it is visible with the fewest clicks."""
    paths = reveal_paths(graph)
    ordered = sorted((node for node in graph.nodes if node.captured and node.id in paths),
                     key=lambda node: (len(paths[node.id][1]), node.url, node.id))
    chosen: dict[str, ElementCatalogEntry] = {}
    for node in ordered:
        url, clicks = paths[node.id]
        for element in node.elements:
            current = chosen.get(element.id)
            if current is not None and (current.visible or not element.visible):
                continue
            if clicks and element.visible and element.semantic_locator not in clicks:
                element = element.model_copy(update={"state": {
                    **element.state, "reveal": list(clicks), "reveal_url": url}})
            chosen[element.id] = element
    return list(chosen.values())


def with_reveal_steps(case: TestCase, elements: Sequence[ElementCatalogEntry],
                      start_url: str | None = None) -> TestCase:
    """Insert the clicks that open a dialog or menu before the steps that use what is in it.

    Clicks already in the case (the spec said "click Sign in") count as opened; a ``goto``
    or ``reload`` closes everything again."""
    reveal_by_locator = {element.semantic_locator: list(element.state.get("reveal") or [])
                         for element in elements if element.state.get("reveal")}
    page_by_locator = {element.semantic_locator: str(element.state.get("reveal_url") or "")
                       for element in elements if element.state.get("reveal")}
    if not reveal_by_locator:
        return case
    steps: list[Step] = []
    opened: list[str] = []
    changed = False
    navigated = False
    for step in case.steps:
        if step.action in {"goto", "reload", "back"}:
            opened = []
            navigated = navigated or step.action == "goto"
        clicks = reveal_by_locator.get(step.locator, [])
        missing = clicks[len(_common_prefix(opened, clicks)):] if clicks else []
        if missing and step.locator not in opened:
            page = page_by_locator.get(step.locator, "")
            if not navigated and start_url and page and not _same_page(page, start_url):
                # The dialog lives on another page than the one the test starts on.
                steps.append(Step(action="goto", value=page, timeout_ms=step.timeout_ms))
                navigated = True
            for locator in missing:
                steps.append(Step(action="click", locator=locator, timeout_ms=step.timeout_ms))
            steps.append(Step(action="wait", timeout_ms=REVEAL_SETTLE_MS))
            opened = list(clicks)
            changed = True
        steps.append(step)
        if step.action in {"click", "double_click"} and step.locator:
            opened.append(step.locator)
    return case.model_copy(update={"steps": steps}) if changed else case


def add_reveal_steps(cases: Iterable[TestCase], elements: Sequence[ElementCatalogEntry],
                     start_url: str | None = None) -> list[TestCase]:
    return [with_reveal_steps(case, elements, start_url) for case in cases]


def _common_prefix(opened: list[str], clicks: list[str]) -> list[str]:
    """How much of the reveal path is already open (the clicks happened in this order)."""
    prefix: list[str] = []
    for locator in clicks:
        if locator in opened:
            prefix.append(locator)
        else:
            break
    return prefix


def _page_key(url: str) -> tuple[str, str]:
    parsed = urlparse(urljoin(url, ""))
    return parsed.netloc, parsed.path.rstrip("/") or "/"


def _same_page(left: str, right: str) -> bool:
    return _page_key(left) == _page_key(right)
