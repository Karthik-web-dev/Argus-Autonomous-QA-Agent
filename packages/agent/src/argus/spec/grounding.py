"""Keep model-planned journeys grounded in the app that was actually explored.

A vague request ("test the site") lets the planner invent pages from apps it has seen
before (/signup, /articles/...). Such a journey can only end INCONCLUSIVE and drags
coverage down. A journey is kept when every page it opens was explored, is linked from
an explored page, or is named in the user's own description."""
from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from typing import Any
from urllib.parse import urljoin, urlparse

from argus_contracts.models import TestCase

_LINK = re.compile(r"/url:\s*(\S+)")


def _path(url: str, base: str) -> str | None:
    parsed = urlparse(urljoin(base, url))
    if parsed.scheme not in {"http", "https"} or parsed.netloc != urlparse(base).netloc:
        return None
    return parsed.path.rstrip("/") or "/"


def known_paths(app_graph: dict[str, Any], target_url: str) -> set[str]:
    paths: set[str] = set()
    for node in app_graph.get("nodes", []):
        for url in [str(node.get("url") or ""), *_LINK.findall(str(node.get("accessibility_snapshot") or ""))]:
            path = _path(url, target_url) if url else None
            if path:
                paths.add(path)
    return paths


def _goto_targets(case: TestCase) -> Iterable[str]:
    for step in case.steps:
        if step.action == "goto":
            target = step.value or step.locator
            if target and not target.startswith("?"):
                yield target


def split_grounded(journeys: Sequence[TestCase], app_graph: dict[str, Any], target_url: str,
                   description: str) -> tuple[list[TestCase], list[tuple[TestCase, str]]]:
    """Return (kept, dropped-with-reason). With no explored pages, keep everything."""
    paths = known_paths(app_graph, target_url)
    if not paths:
        return list(journeys), []
    text = description.casefold()
    kept: list[TestCase] = []
    dropped: list[tuple[TestCase, str]] = []
    for case in journeys:
        unknown = [target for target in _goto_targets(case)
                   if (path := _path(target, target_url)) is not None and path not in paths
                   and path.casefold() not in text and target.casefold() not in text]
        if unknown:
            dropped.append((case, f"opens {unknown[0]}, which the explorer never found and the description never names"))
        else:
            kept.append(case)
    return kept, dropped
