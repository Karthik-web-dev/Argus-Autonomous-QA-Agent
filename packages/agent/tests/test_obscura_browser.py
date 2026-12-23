"""Dual browser engine support: Chromium (default) and Obscura (CDP)."""

from __future__ import annotations

import asyncio
import json
import threading
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from argus.api import app, run_service
from argus.browser import session as browser_session
from argus.browser.session import (
    BrowserSessionFactory,
    get_run_browser,
    obscura_health,
    release_run_browser,
    set_run_browser,
)
from argus.config import settings
from fastapi.testclient import TestClient
from playwright.async_api import Error as PlaywrightError


def test_run_browser_registry_lifecycle(monkeypatch):
    monkeypatch.setattr(browser_session, "_RUN_BROWSERS", {})
    run_id = "run-obscura-test"
    try:
        assert get_run_browser(run_id) == settings.browser
        set_run_browser(run_id, "obscura")
        assert get_run_browser(run_id) == "obscura"
        assert get_run_browser("other-run") == settings.browser
        release_run_browser(run_id)
        assert get_run_browser(run_id) == settings.browser
    finally:
        release_run_browser(run_id)


def test_set_run_browser_rejects_unknown_engine():
    with pytest.raises(ValueError, match="Unsupported browser type"):
        set_run_browser("run-bad", "opera")


def test_factory_connects_over_cdp_for_obscura_and_launches_for_chromium(tmp_path, monkeypatch):
    import argus.config as cfg

    monkeypatch.setattr(cfg, "settings", replace(cfg.settings, obscura_cdp_url="http://127.0.0.1:9333"))

    cdp_browser = MagicMock()
    cdp_browser.is_connected.return_value = True
    launched_browser = MagicMock()
    launched_browser.is_connected.return_value = True

    chromium = SimpleNamespace(
        connect_over_cdp=AsyncMock(return_value=cdp_browser),
        launch=AsyncMock(return_value=launched_browser),
    )
    factory = BrowserSessionFactory(artifact_dir=tmp_path)
    factory._playwright = SimpleNamespace(chromium=chromium)

    got_obscura = asyncio.run(factory._browser("obscura"))
    got_chromium = asyncio.run(factory._browser("chromium"))

    assert got_obscura is cdp_browser
    assert got_chromium is launched_browser
    chromium.connect_over_cdp.assert_awaited_once_with("http://127.0.0.1:9333")
    chromium.launch.assert_awaited_once_with(headless=True)


def test_factory_open_tolerates_missing_cdp_session_on_obscura(tmp_path):
    page = MagicMock()
    page.on = MagicMock()
    context = MagicMock()
    context.add_init_script = AsyncMock()
    context.new_page = AsyncMock(return_value=page)
    context.new_cdp_session = AsyncMock(side_effect=PlaywrightError("CDP session unsupported"))
    context.on = MagicMock()
    context.close = AsyncMock()

    browser = MagicMock()
    browser.is_connected.return_value = True
    browser.new_context = AsyncMock(return_value=context)

    factory = BrowserSessionFactory(artifact_dir=tmp_path)
    factory._browsers["obscura"] = browser
    factory._playwright = MagicMock()

    session, cdp = asyncio.run(factory.new_context("obscura", artifact_id="obscura-case"))
    assert session.browser_type == "obscura"
    assert cdp is None
    assert session.cdp_session is None


def test_factory_rejects_unsupported_browser(tmp_path):
    factory = BrowserSessionFactory(artifact_dir=tmp_path)
    with pytest.raises(ValueError, match="Unsupported browser type"):
        asyncio.run(factory.new_context("opera"))  # type: ignore[arg-type]


def test_obscura_health_reports_reachable_and_unreachable():
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/json/version":
                body = json.dumps({"Browser": "Obscura/0.1"}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(404)
                self.end_headers()

        def log_message(self, format, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_port
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        ok = obscura_health(f"ws://127.0.0.1:{port}", timeout=2.0)
        assert ok["reachable"] is True
        assert ok["browser"] == "Obscura/0.1"
    finally:
        server.shutdown()
        server.server_close()

    down = obscura_health(f"http://127.0.0.1:{port}", timeout=0.3)
    assert down["reachable"] is False
    assert down["error"]


def test_api_browsers_and_create_run_validation(monkeypatch):
    monkeypatch.setattr(
        "argus.api.obscura_health",
        lambda: {"reachable": True, "cdp_url": "http://127.0.0.1:9222", "browser": "Obscura/0.1", "error": None},
    )
    started = []

    def fake_start(req, mode, recording=None):
        started.append((req.browser, mode))
        return {"run_id": "test-run-1", "status": "queued"}

    monkeypatch.setattr(run_service, "start", fake_start)

    client = TestClient(app)
    res = client.get("/browsers")
    assert res.status_code == 200
    items = {item["id"]: item for item in res.json()["items"]}
    assert items["chromium"]["available"] is True
    assert items["obscura"]["available"] is True
    assert items["obscura"]["cdp_url"] == "http://127.0.0.1:9222"

    ok_obscura = client.post("/runs?mode=real", json={"url": "http://127.0.0.1:3100", "spec": "Check home", "browser": "obscura"})
    assert ok_obscura.status_code == 202
    ok_chromium = client.post("/runs?mode=real", json={"url": "http://127.0.0.1:3100", "spec": "Check home", "browser": "chromium"})
    assert ok_chromium.status_code == 202
    bad = client.post("/runs?mode=real", json={"url": "http://127.0.0.1:3100", "spec": "Check home", "browser": "opera"})
    assert bad.status_code == 422
    assert started == [("obscura", "real"), ("chromium", "real")]
