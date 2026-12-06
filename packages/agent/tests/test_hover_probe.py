from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from argus.agents.evidence_gate import gate_findings
from argus.browser.session import BrowserSessionFactory
from argus.cli import app
from argus.perception.hover_probe import (
    ORACLE_HOVER_ONLY,
    ORACLE_OPACITY_FOCUSABLE,
    ORACLE_STUCK_MENU,
    hover_symptom_matcher,
    probe_page_hover,
    run_hover_probe,
)
from argus.replay import replay
from argus_contracts.artifacts import RunArtifactLayout
from typer.testing import CliRunner

_REPO_ROOT = Path(__file__).resolve().parents[3]
_RIG_HTML = (_REPO_ROOT / "apps" / "temporal-rig" / "hover_probe_rig.html").read_text(encoding="utf-8")
_WORKBENCH_HTML = (_REPO_ROOT / "apps" / "sample-realworld" / "index.html").read_text(encoding="utf-8")

_CLEAN_ACCESSIBLE_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <title>Clean Accessible Menu App</title>
  <style>
    body { font-family: system-ui, sans-serif; margin: 24px; }
    .card { border: 1px solid #d0d7de; padding: 14px; margin-bottom: 16px; max-width: 360px; }
    .dropdown-menu { display: none; margin-top: 8px; }
    .dropdown:hover .dropdown-menu,
    .dropdown:focus-within .dropdown-menu { display: block; }
    .fade-actions { opacity: 0; }
    .fade-card:hover .fade-actions,
    .fade-card:focus-within .fade-actions { opacity: 1; }
  </style>
</head>
<body>
  <header><h1>Clean App</h1></header>
  <main>
    <div class="card dropdown">
      <button type="button">Account Menu</button>
      <div class="dropdown-menu">
        <a href="#profile">Profile</a>
        <a href="#settings">Settings</a>
      </div>
    </div>
    <article class="card fade-card">
      <h2>Accessible Card</h2>
      <div class="fade-actions">
        <button type="button">Share</button>
      </div>
    </article>
  </main>
</body>
</html>
"""

_DOM_INSERTED_HTML = """<!doctype html>
<html lang="en">
<head><meta charset="utf-8" /><title>Dynamic Hover App</title></head>
<body>
  <header><h1>Shop</h1></header>
  <main>
    <div id="product-card" style="border:1px solid #ccc;padding:16px;width:240px;">
      <h2>Notebook</h2>
    </div>
  </main>
  <script>
    const card = document.getElementById('product-card');
    card.addEventListener('mouseenter', () => {
      if (!document.getElementById('quick-buy-btn')) {
        const btn = document.createElement('button');
        btn.id = 'quick-buy-btn';
        btn.type = 'button';
        btn.textContent = 'Quick Save';
        card.appendChild(btn);
      }
    });
    card.addEventListener('mouseleave', () => {
      const btn = document.getElementById('quick-buy-btn');
      if (btn) btn.remove();
    });
  </script>
</body>
</html>
"""


def _serve_pages() -> Iterator[str]:
    stories = {
        "stories": [
            {
                "slug": "welcome",
                "title": "Welcome Story",
                "description": "Clean story card",
                "body": "Body",
                "tagList": ["welcome"],
                "author": "Mira",
                "favoritesCount": 1,
                "favorited": False,
            }
        ],
        "currentUser": None,
        "demoMode": False,
    }

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path == "/rig":
                body = _RIG_HTML.encode("utf-8")
                ctype = "text/html; charset=utf-8"
            elif self.path == "/clean":
                body = _CLEAN_ACCESSIBLE_HTML.encode("utf-8")
                ctype = "text/html; charset=utf-8"
            elif self.path == "/dynamic":
                body = _DOM_INSERTED_HTML.encode("utf-8")
                ctype = "text/html; charset=utf-8"
            elif self.path == "/workbench":
                body = _WORKBENCH_HTML.encode("utf-8")
                ctype = "text/html; charset=utf-8"
            elif self.path.startswith("/api/stories"):
                body = json.dumps(stories).encode("utf-8")
                ctype = "application/json; charset=utf-8"
            elif self.path == "/api/topics":
                body = json.dumps({"topics": ["welcome"]}).encode("utf-8")
                ctype = "application/json; charset=utf-8"
            else:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


@pytest.fixture(scope="module")
def test_origin() -> Iterator[str]:
    yield from _serve_pages()


def test_hover_probe_detects_rig_bugs_with_evidence_and_replays_via_c01(
    tmp_path: Path,
    test_origin: str,
) -> None:
    async def scenario() -> None:
        layout = RunArtifactLayout(tmp_path / "runs", "hover-rig-run").initialize()
        rig_url = f"{test_origin}/rig"

        async with BrowserSessionFactory(artifact_dir=layout.artifacts_dir) as factory:
            result = await run_hover_probe(rig_url, layout=layout, browser_factory=factory)

        assert result.targets_probed >= 3
        assert result.evidence is not None

        findings_by_oracle: dict[str, list[Any]] = {}
        for finding in result.findings:
            findings_by_oracle.setdefault(finding.oracle_id, []).append(finding)

        # 1) Planted hover-only Delete bug (display:none, unreachable by keyboard).
        assert ORACLE_HOVER_ONLY in findings_by_oracle
        hover_only = findings_by_oracle[ORACLE_HOVER_ONLY][0]
        assert "Delete" in hover_only.actual
        assert "display:none" in hover_only.actual
        assert hover_only.steps[0].action == "goto"
        assert any(step.action == "hover" for step in hover_only.steps)

        # 2) Planted opacity:0 yet focusable bug.
        assert ORACLE_OPACITY_FOCUSABLE in findings_by_oracle
        opacity_finding = findings_by_oracle[ORACLE_OPACITY_FOCUSABLE][0]
        assert "Ghost Edit" in opacity_finding.actual
        assert "opacity was 0" in opacity_finding.actual

        # 3) Planted sticky hover menu doesn't dismiss bug.
        assert ORACLE_STUCK_MENU in findings_by_oracle
        stuck_finding = findings_by_oracle[ORACLE_STUCK_MENU][0]
        assert "Export CSV" in stuck_finding.actual

        # Clean counterpart (:hover + :focus-within link "View Help") must NOT be flagged.
        assert all("View Help" not in f.actual for f in result.findings)

        # Verify revealed catalog metadata + hiding mechanism recorded properly.
        revealed_items = [rev for target in result.target_results for rev in target.revealed]
        delete_rev = next(rev for rev in revealed_items if rev.element.name == "Delete")
        assert delete_rev.hiding_mechanism == "display:none"
        assert not delete_rev.keyboard_reachable
        assert delete_rev.dismissed_on_unhover

        export_rev = next(rev for rev in revealed_items if rev.element.name == "Export CSV")
        assert export_rev.keyboard_reachable
        assert not export_rev.dismissed_on_unhover
        assert not export_rev.dismissed_on_escape

        # Acceptance Condition: Steps replay via C-01 (both default matcher and semantic matcher) & C-02 gate.
        async with BrowserSessionFactory(artifact_dir=layout.artifacts_dir) as replay_factory:
            for finding in (hover_only, opacity_finding, stuck_finding):
                replay_res = await replay(
                    finding,
                    3,
                    target_url=rig_url,
                    browser_factory=replay_factory,
                    layout=layout,
                )
                assert replay_res.reproduced, f"{finding.oracle_id} failed default C-01 replay"
                assert replay_res.successes == 3
                for attempt in replay_res.attempts:
                    assert attempt.matched
                    assert attempt.evidence.failed_step_index is None
                    assert attempt.evidence.actual == "Replay completed."
                    assert attempt.evidence.trace_path and Path(attempt.evidence.trace_path).is_file()
                    assert attempt.evidence.screenshots
                    assert hover_symptom_matcher(finding, attempt.evidence)

            gate_decisions = await gate_findings(
                [hover_only],
                target_url=rig_url,
                browser_factory=replay_factory,
                layout=layout,
            )
            assert [d.result.verdict for d in gate_decisions] == ["ACCEPTED"]

    asyncio.run(scenario())


def test_hover_probe_returns_zero_findings_on_clean_and_sample_app(
    tmp_path: Path,
    test_origin: str,
) -> None:
    async def scenario() -> None:
        layout = RunArtifactLayout(tmp_path / "runs", "clean-hover-run").initialize()
        async with BrowserSessionFactory(artifact_dir=layout.artifacts_dir) as factory:
            clean_res = await run_hover_probe(f"{test_origin}/clean", layout=layout, browser_factory=factory)
            assert clean_res.findings == ()
            assert clean_res.targets_probed >= 2
            # Accessible :hover + :focus-within reveals items cleanly on hover and hides on unhover.
            revealed = [rev for target in clean_res.target_results for rev in target.revealed]
            assert any(rev.element.name == "Profile" and rev.keyboard_reachable for rev in revealed)
            assert any(rev.element.name == "Share" and rev.keyboard_reachable for rev in revealed)

            workbench_res = await run_hover_probe(
                f"{test_origin}/workbench",
                layout=layout,
                browser_factory=factory,
            )
            assert workbench_res.findings == ()

    asyncio.run(scenario())


def test_hover_probe_detects_dom_inserted_hover_only_control_and_validates_url(
    tmp_path: Path,
    test_origin: str,
) -> None:
    async def scenario() -> None:
        layout = RunArtifactLayout(tmp_path / "runs", "dynamic-hover-run").initialize()
        dyn_url = f"{test_origin}/dynamic"
        async with BrowserSessionFactory(artifact_dir=layout.artifacts_dir) as factory:
            session, _ = await factory.new_context()
            try:
                await session.page.goto(dyn_url, wait_until="domcontentloaded")
                result = await probe_page_hover(session.page, url=dyn_url)
            finally:
                await session.close()

            assert len(result.findings) == 1
            finding = result.findings[0]
            assert finding.oracle_id == ORACLE_HOVER_ONLY
            assert "dom-inserted" in finding.actual
            assert "Quick Save" in finding.actual

            replay_res = await replay(
                finding,
                2,
                target_url=dyn_url,
                browser_factory=factory,
                layout=layout,
            )
            assert replay_res.reproduced
            assert replay_res.successes == 2

        with pytest.raises(ValueError, match="HTTP"):
            await run_hover_probe("ftp://invalid.test/")

    asyncio.run(scenario())


def test_hover_probe_cli_command_writes_report(tmp_path: Path, test_origin: str) -> None:
    report_path = tmp_path / "out" / "hover.json"
    res = CliRunner().invoke(
        app,
        ["hover-probe", f"{test_origin}/rig", "--output", str(report_path)],
    )
    assert res.exit_code == 0
    assert report_path.is_file()
    data = json.loads(report_path.read_text(encoding="utf-8"))
    assert data["targets_probed"] >= 3
    assert {f["oracle_id"] for f in data["findings"]} >= {
        ORACLE_HOVER_ONLY,
        ORACLE_OPACITY_FOCUSABLE,
        ORACLE_STUCK_MENU,
    }
