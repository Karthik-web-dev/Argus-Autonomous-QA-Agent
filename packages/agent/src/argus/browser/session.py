"""Isolated Playwright browser contexts for all Argus agents."""
from __future__ import annotations

import asyncio
import json
import re
import threading
import urllib.error
import urllib.request
import uuid
from collections.abc import Awaitable
from dataclasses import dataclass, field
from pathlib import Path
from types import TracebackType
from typing import Any, Literal, Self

from playwright.async_api import (
    Browser,
    BrowserContext,
    CDPSession,
    Page,
    Playwright,
    async_playwright,
)
from playwright.async_api import Error as PlaywrightError

from argus.recorded.tape import is_offline_path

BrowserTypeName = Literal["chromium", "firefox", "webkit", "obscura"]
SUPPORTED_BROWSER_TYPES: tuple[BrowserTypeName, ...] = ("chromium", "firefox", "webkit", "obscura")
DEFAULT_VIEWPORT = {"width": 1280, "height": 720}
_MUTATION_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_MAX_KEPT_BODY = 4096
# Playwright calls on a crashed page can wait forever, so opening and closing are bounded.
_OPEN_SECONDS = 60.0
_CLOSE_SECONDS = 15.0
# Chromium flag: every address except this computer fails as if there were no internet.
_LOCAL_ONLY = "--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE localhost , EXCLUDE 127.0.0.1"

_RUN_BROWSERS_LOCK = threading.Lock()
_RUN_BROWSERS: dict[str, BrowserTypeName] = {}


def set_run_browser(run_id: str, browser_type: str) -> None:
    """Bind a browser engine choice to ``run_id`` for all phases of that run."""
    normalized = browser_type.strip().lower()
    if normalized not in SUPPORTED_BROWSER_TYPES:
        raise ValueError(f"Unsupported browser type: {browser_type}")
    with _RUN_BROWSERS_LOCK:
        _RUN_BROWSERS[run_id] = normalized  # type: ignore[assignment]


def get_run_browser(run_id: str | None) -> BrowserTypeName:
    """Return the browser engine selected for ``run_id``, else ``settings.browser``."""
    if run_id is not None:
        with _RUN_BROWSERS_LOCK:
            chosen = _RUN_BROWSERS.get(run_id)
        if chosen is not None:
            return chosen
    from argus.config import settings

    configured = settings.browser.strip().lower()
    if configured in SUPPORTED_BROWSER_TYPES:
        return configured  # type: ignore[return-value]
    return "chromium"


def release_run_browser(run_id: str) -> None:
    with _RUN_BROWSERS_LOCK:
        _RUN_BROWSERS.pop(run_id, None)


def obscura_health(cdp_url: str | None = None, *, timeout: float = 0.6) -> dict[str, Any]:
    """Check whether an Obscura CDP endpoint is reachable via ``/json/version``."""
    from argus.config import settings

    raw_url = (cdp_url or settings.obscura_cdp_url).strip().rstrip("/")
    probe_base = raw_url
    if probe_base.startswith("ws://"):
        probe_base = "http://" + probe_base.removeprefix("ws://")
    elif probe_base.startswith("wss://"):
        probe_base = "https://" + probe_base.removeprefix("wss://")
    version_url = f"{probe_base}/json/version"
    try:
        with urllib.request.urlopen(version_url, timeout=timeout) as response:
            status = getattr(response, "status", 200)
            body = response.read(512).decode("utf-8", errors="ignore")
        if 200 <= status < 400:
            try:
                data = json.loads(body) if body else {}
                browser_name = data.get("Browser") if isinstance(data, dict) else None
            except json.JSONDecodeError:
                browser_name = None
            return {"reachable": True, "cdp_url": raw_url, "browser": browser_name, "error": None}
        return {"reachable": False, "cdp_url": raw_url, "browser": None, "error": f"HTTP {status}"}
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        return {"reachable": False, "cdp_url": raw_url, "browser": None, "error": str(exc)}


class BrowserUnresponsive(RuntimeError):
    """The browser did not open a page in time, even after a fresh launch."""


async def _close_quietly(closing: Awaitable[Any]) -> bool:
    """Await a clean-up call; False if it got no answer in time."""
    try:
        await asyncio.wait_for(closing, _CLOSE_SECONDS)
    except TimeoutError:
        return False
    except PlaywrightError:
        pass
    return True


def _request_event(request: Any) -> dict[str, Any]:
    """One request for session telemetry. State-changing requests also keep their body and
    content type, so a check can replay them (the CSRF check sends one cross-site)."""
    event: dict[str, Any] = {"url": request.url, "method": request.method,
                             "resource_type": request.resource_type}
    if request.method.upper() in _MUTATION_METHODS:
        try:
            body = request.post_data
        except (PlaywrightError, UnicodeDecodeError):
            body = None
        event["post_data"] = body[:_MAX_KEPT_BODY] if body else None
        event["content_type"] = (request.headers or {}).get("content-type", "")
    return event


@dataclass(frozen=True)
class RecordingOptions:
    """Requested evidence outputs for a browser session."""

    trace: bool = False
    video: bool = False
    har: bool = False

    @classmethod
    def from_value(cls, value: RecordingOptions | dict[str, bool] | None) -> RecordingOptions:
        if value is None:
            return cls()
        if isinstance(value, cls):
            return value
        unknown = set(value) - {"trace", "video", "har"}
        if unknown:
            raise ValueError(f"Unknown recording options: {', '.join(sorted(unknown))}")
        if any(not isinstance(flag, bool) for flag in value.values()):
            raise TypeError("record options must be booleans")
        return cls(**value)


@dataclass
class BrowserSession:
    """Context wrapper and collected browser telemetry."""

    browser_type: BrowserTypeName
    context: BrowserContext
    page: Page
    cdp_session: CDPSession | None
    session_id: str
    artifact_dir: Path
    recording: RecordingOptions
    requests: list[dict[str, Any]] = field(default_factory=list)
    responses: list[dict[str, Any]] = field(default_factory=list)
    console: list[dict[str, Any]] = field(default_factory=list)
    _factory: BrowserSessionFactory | None = field(default=None, repr=False)
    _closed: bool = field(default=False, init=False, repr=False)

    @property
    def trace_path(self) -> Path:
        return self.artifact_dir / "trace.zip"

    @property
    def har_path(self) -> Path:
        return self.artifact_dir / "network.har"

    @property
    def video_dir(self) -> Path:
        return self.artifact_dir / "videos"

    async def close(self) -> None:
        """Flush requested evidence and release this context's concurrency slot."""
        if self._closed:
            return
        self._closed = True
        try:
            if self.recording.trace:
                await _close_quietly(self.context.tracing.stop(path=str(self.trace_path)))
            if self.cdp_session is not None:
                await _close_quietly(self.cdp_session.detach())
        finally:
            try:
                if not await _close_quietly(self.context.close()) and self._factory is not None:
                    self._factory._retire(self.browser_type)
            finally:
                if self._factory is not None:
                    self._factory._release(self)

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.close()


class BrowserSessionFactory:
    """Lazily launches browsers and bounds the number of open contexts.

    Contexts do not share cookies, localStorage or IndexedDB. Pass a
    ``storage_state`` only when an intentionally pre-authenticated context is
    required. Each context receives a fresh page, telemetry listeners and, for
    Chromium only, a CDP session attached to that page.
    """

    def __init__(self, *, artifact_dir: str | Path = "artifacts/browser",
                 concurrency_cap: int = 4, headless: bool = True,
                 ignore_https_errors: bool | None = None) -> None:
        if concurrency_cap < 1:
            raise ValueError("concurrency_cap must be at least 1")
        self.artifact_dir = Path(artifact_dir)
        self.concurrency_cap = concurrency_cap
        self.headless = headless
        if ignore_https_errors is None:
            from argus.config import settings

            ignore_https_errors = settings.ignore_https_errors
        self.ignore_https_errors = ignore_https_errors
        self._slots = asyncio.Semaphore(concurrency_cap)
        self._playwright: Playwright | None = None
        self._browsers: dict[str, Browser] = {}
        self._retired: list[Browser] = []
        self._launch_lock = asyncio.Lock()
        self._sessions: list[BrowserSession] = []
        self._closed = False

    async def start(self) -> BrowserSessionFactory:
        if self._closed:
            raise RuntimeError("This BrowserSessionFactory is closed")
        if self._playwright is None:
            async with self._launch_lock:
                if self._playwright is None:
                    self._playwright = await async_playwright().start()
        return self

    async def new_context(
        self,
        browser_type: BrowserTypeName = "chromium",
        viewport: dict[str, int] | None = None,
        storage_state: str | Path | dict[str, Any] | None = None,
        record: RecordingOptions | dict[str, bool] | None = None,
        *,
        init_scripts: list[str] | None = None,
        artifact_id: str | None = None,
    ) -> tuple[BrowserSession, CDPSession | None]:
        """Create a fresh isolated context and return ``(wrapper, cdp_handle)``.

        ``init_scripts`` accepts JavaScript source strings that run before page
        scripts. Keep these script-only: DOM and style injection are not exposed
        through the factory API.
        """
        if browser_type not in SUPPORTED_BROWSER_TYPES:
            raise ValueError(f"Unsupported browser type: {browser_type}")
        options = RecordingOptions.from_value(record)
        scripts = init_scripts or []
        if any(not isinstance(script, str) or not script.strip() for script in scripts):
            raise ValueError("init_scripts must contain non-empty JavaScript source strings")
        if artifact_id is not None and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", artifact_id):
            raise ValueError("artifact_id must be a safe path segment")

        await self.start()
        await self._slots.acquire()
        try:
            for _ in range(2):
                try:
                    async with asyncio.timeout(_OPEN_SECONDS):
                        return await self._open(browser_type, viewport, storage_state, options,
                                                scripts, artifact_id)
                except TimeoutError:
                    self._retire(browser_type)  # the next attempt launches a fresh browser
            raise BrowserUnresponsive(f"{browser_type} did not open a page within {_OPEN_SECONDS:.0f} s")
        except BaseException:
            self._slots.release()
            raise

    async def _open(
        self,
        browser_type: BrowserTypeName,
        viewport: dict[str, int] | None,
        storage_state: str | Path | dict[str, Any] | None,
        options: RecordingOptions,
        scripts: list[str],
        artifact_id: str | None,
    ) -> tuple[BrowserSession, CDPSession | None]:
        context: BrowserContext | None = None
        try:
            browser = await self._browser(browser_type)
            session_id = uuid.uuid4().hex
            session_dir = self.artifact_dir / (artifact_id or session_id)
            context_options: dict[str, Any] = {
                "viewport": viewport if viewport is not None else DEFAULT_VIEWPORT,
                "storage_state": str(storage_state) if isinstance(storage_state, Path) else storage_state,
                "ignore_https_errors": self.ignore_https_errors,
            }
            if options.video:
                (session_dir / "videos").mkdir(parents=True, exist_ok=True)
                context_options["record_video_dir"] = str(session_dir / "videos")
            if options.har:
                session_dir.mkdir(parents=True, exist_ok=True)
                context_options["record_har_path"] = str(session_dir / "network.har")
                context_options["record_har_mode"] = "full"
            context = await browser.new_context(**context_options)
            # Every Argus page carries the temporal observer, so agents can wait for the
            # page to settle instead of sleeping a fixed time. It adds no DOM or styles.
            from argus.perception.temporal import TEMPORAL_OBSERVER_SCRIPT

            for script in [TEMPORAL_OBSERVER_SCRIPT, *scripts]:
                await context.add_init_script(script=script)
            if options.trace:
                session_dir.mkdir(parents=True, exist_ok=True)
                await context.tracing.start(screenshots=True, snapshots=True, sources=True)
            page = await context.new_page()
            session = BrowserSession(
                browser_type=browser_type,
                context=context,
                page=page,
                cdp_session=None,
                session_id=session_id,
                artifact_dir=session_dir,
                recording=options,
                _factory=self,
            )
            self._attach_listeners(session, page)
            context.on("page", lambda new_page: self._attach_listeners(session, new_page))
            if browser_type == "chromium":
                session.cdp_session = await context.new_cdp_session(page)
            elif browser_type == "obscura":
                try:
                    session.cdp_session = await context.new_cdp_session(page)
                except PlaywrightError:
                    session.cdp_session = None
            self._sessions.append(session)
            return session, session.cdp_session
        except BaseException:
            if context is not None:
                await _close_quietly(context.close())
            raise

    def _retire(self, browser_type: str) -> None:
        """Stop giving out a browser that no longer answers; ``close`` still shuts it down."""
        browser = self._browsers.pop(browser_type, None)
        if browser is not None:
            self._retired.append(browser)

    async def _browser(self, browser_type: BrowserTypeName) -> Browser:
        browser = self._browsers.get(browser_type)
        if browser is not None and browser.is_connected():
            return browser
        async with self._launch_lock:
            browser = self._browsers.get(browser_type)
            if browser is None or not browser.is_connected():
                assert self._playwright is not None
                if browser_type == "obscura":
                    from argus.config import settings

                    browser = await self._playwright.chromium.connect_over_cdp(settings.obscura_cdp_url)
                else:
                    engine = getattr(self._playwright, browser_type)
                    options: dict[str, Any] = {"headless": self.headless}
                    if browser_type == "chromium" and is_offline_path(self.artifact_dir):
                        # A recorded run must behave the same with and without internet.
                        options["args"] = [_LOCAL_ONLY]
                    browser = await engine.launch(**options)
                self._browsers[browser_type] = browser
        return browser

    @staticmethod
    def _attach_listeners(session: BrowserSession, page: Page) -> None:
        page.on("request", lambda request: session.requests.append(_request_event(request)))
        page.on("response", lambda response: session.responses.append({
            "url": response.url, "status": response.status, "ok": response.ok,
        }))
        page.on("console", lambda message: session.console.append({
            "type": message.type, "text": message.text, "location": message.location,
        }))
        page.on("pageerror", lambda error: session.console.append({
            "type": "error", "text": str(error), "source": "pageerror",
        }))

        def dismiss_dialog(dialog) -> None:
            session.console.append({
                "type": "error", "text": f"JavaScript dialog: {dialog.type}", "source": "dialog",
            })
            asyncio.create_task(dialog.dismiss())

        page.on("dialog", dismiss_dialog)

    def _release(self, session: BrowserSession) -> None:
        if session in self._sessions:
            self._sessions.remove(session)
        self._slots.release()

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        for session in list(self._sessions):
            await session.close()
        for browser in [*self._browsers.values(), *self._retired]:
            if browser.is_connected():
                await _close_quietly(browser.close())
        self._browsers.clear()
        self._retired.clear()
        if self._playwright is not None:
            await _close_quietly(self._playwright.stop())
            self._playwright = None

    async def __aenter__(self) -> Self:
        return await self.start()

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.close()
