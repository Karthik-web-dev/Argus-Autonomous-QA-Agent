"""apps/temporal-rig: served on a fixed port, with a positive and a negative example per rule.

The temporal oracle rules (TR-01..06) are checked bug-by-bug and clean in
test_temporal_oracles.py; this file covers the server and the hover rules (HP-01..03).
"""

from __future__ import annotations

import asyncio
import importlib.util
import threading
import urllib.request
from collections.abc import Iterator
from pathlib import Path

import pytest
from argus.browser.session import BrowserSessionFactory
from argus.perception.hover_probe import (
    ORACLE_HOVER_ONLY,
    ORACLE_OPACITY_FOCUSABLE,
    ORACLE_STUCK_MENU,
    run_hover_probe,
)
from argus_contracts.artifacts import RunArtifactLayout

RIG = Path(__file__).resolve().parents[3] / "apps" / "temporal-rig"


def _serve_module():
    spec = importlib.util.spec_from_file_location("temporal_rig_serve", RIG / "serve.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def rig() -> Iterator[str]:
    server = _serve_module().make_server(0, host="127.0.0.1")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def _get(url: str) -> tuple[int, str]:
    with urllib.request.urlopen(url, timeout=5) as response:
        return response.status, response.read().decode("utf-8")


def test_fixed_port_and_pages(rig):
    assert _serve_module().DEFAULT_PORT == 3200
    compose = (RIG.parents[1] / "docker-compose.yml").read_text(encoding="utf-8")
    assert '"3200:3200"' in compose
    assert _get(rig + "/api/health") == (200, '{"ok": true}')
    for page in ("index.html", "oracle_rig.html", "hover_probe_rig.html", "settle_rig.html"):
        assert _get(f"{rig}/{page}")[0] == 200


def test_index_lists_a_positive_and_negative_for_every_rule(rig):
    index = _get(rig + "/")[1]
    for bug in ("TR-01", "TR-02", "TR-03", "TR-04", "TR-05", "TR-06", "HP-01", "HP-02", "HP-03"):
        assert f"?bugs={bug}" in index
    assert "oracle_rig.html?clean" in index and "hover_probe_rig.html?clean" in index


def _hover_findings(url: str, tmp_path: Path) -> set[str]:
    async def scenario() -> set[str]:
        layout = RunArtifactLayout(tmp_path / "runs", "rig").initialize()
        async with BrowserSessionFactory(artifact_dir=layout.artifacts_dir) as factory:
            result = await run_hover_probe(url, layout=layout, browser_factory=factory)
            return {finding.oracle_id for finding in result.findings}

    return asyncio.run(asyncio.wait_for(scenario(), timeout=120))


@pytest.mark.parametrize("bug, rule", [
    ("HP-01", ORACLE_HOVER_ONLY),
    ("HP-02", ORACLE_OPACITY_FOCUSABLE),
    ("HP-03", ORACLE_STUCK_MENU),
])
def test_hover_rule_finds_only_its_planted_bug(rig, tmp_path, bug, rule):
    assert _hover_findings(f"{rig}/hover_probe_rig.html?bugs={bug}", tmp_path) == {rule}


def test_clean_hover_rig_gives_zero_findings(rig, tmp_path):
    assert _hover_findings(f"{rig}/hover_probe_rig.html?clean", tmp_path) == set()
