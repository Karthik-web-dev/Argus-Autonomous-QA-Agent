"""Capture per-step browser evidence into the shared run artifact layout."""
from __future__ import annotations

import asyncio
import json
import re
from collections import defaultdict, deque
from collections.abc import Coroutine, Iterable
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from argus_contracts.artifacts import RunArtifactLayout
from argus_contracts.models import (
    ConsoleEvent,
    CookieFlags,
    Evidence,
    NetworkEvent,
    Step,
    StepEvidence,
)
from playwright.async_api import Error as PlaywrightError

from argus import config

if TYPE_CHECKING:
    from playwright.async_api import Locator

    from argus.browser.session import BrowserSession
    from argus.evidence.dom_replay import DomReplayRecorder

# Network capture limits: bodies are kept only for JSON API calls and are truncated,
# so evidence stays small. Correlation and invariant oracles read them.
_API_RESOURCE_TYPES = frozenset({"xhr", "fetch"})
# After the initial page load: how long nothing may be in flight before step 0 starts.
_INITIAL_QUIET_SECONDS = 0.15
# Loads a render kicks off whose failures surface as console errors.
_SUBRESOURCE_TYPES = frozenset({"image", "stylesheet", "script", "font"})
_MAX_REQUEST_BODY = 2000
_MAX_RESPONSE_BODY = 8000
_MAX_CAPTURED_BODIES = 80
_SETTLE_MAX_SECONDS = 1.5
# How far past the slow-response limit an unanswered API call is followed at the end of a case.
_SLOW_ANSWER_GRACE_SECONDS = 2.0
_SETTLE_RENDER_SECONDS = 0.06
_BODY_READ_SECONDS = 3.0
_CAPTURE_TIMEOUT_MS = 3000
# The only response headers kept in evidence; HeadersOracle reads them.
_SECURITY_HEADERS = ("content-security-policy", "content-type", "x-content-type-options", "x-frame-options")
_COOKIE_RESOURCE_TYPES = _API_RESOURCE_TYPES | {"document"}

_SECRET_LOCATOR = re.compile(r"password|passcode|secret|token|api[-_ ]?key|authorization|credential", re.IGNORECASE)
_SECRET_ASSIGNMENT = re.compile(
    r"(?i)(\b(?:password|passwd|passcode|secret|access[_-]?token|refresh[_-]?token|token|api[_-]?key|authorization|credential)\b\s*[:=]\s*)(Bearer\s+[^\s&;,]+|\"[^\"]*\"|'[^']*'|[^\s&;,]+)"
)
_BEARER = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/-]+=*")
_JWT = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")


def parse_set_cookie(header: str) -> CookieFlags | None:
    """The name and flags of a Set-Cookie header, or None when it clears the cookie.

    The value is dropped here, so it never reaches saved evidence.
    """
    pair, *attributes = header.split(";")
    name, separator, value = pair.partition("=")
    flags = {key.strip().lower(): setting.strip()
             for key, _, setting in (attribute.partition("=") for attribute in attributes)}
    if not separator or not name.strip() or not value.strip().strip('"'):
        return None
    if "max-age" in flags:  # Max-Age beats Expires
        if re.fullmatch(r"0+|-\d+", flags["max-age"]):
            return None
    elif "expires" in flags:
        try:
            expires = parsedate_to_datetime(flags["expires"].replace("-", " "))
            if expires.replace(tzinfo=expires.tzinfo or UTC) <= datetime.now(UTC):
                return None
        except ValueError:
            pass  # an unreadable date is ignored by browsers too
    return CookieFlags(name=name.strip(), http_only="httponly" in flags, secure="secure" in flags,
                       same_site=flags.get("samesite") or None)


class EvidenceRedactor:
    """Redact known credentials while preserving explicitly synthetic values."""

    def __init__(self, *, secret_values: Iterable[str] = (), synthetic_values: Iterable[str] = ()) -> None:
        self.synthetic_values = {str(value) for value in synthetic_values if str(value)}
        self.secret_values = {
            str(value) for value in secret_values
            if str(value) and str(value) not in self.synthetic_values
        }

    @classmethod
    def for_steps(cls, steps: Iterable[Step], *, secret_values: Iterable[str] = (),
                  synthetic_values: Iterable[str] = ()) -> EvidenceRedactor:
        synthetic = {str(value) for value in synthetic_values if str(value)}
        secrets = {str(value) for value in secret_values if str(value)}
        for step in steps:
            if (
                step.action == "fill"
                and step.value
                and step.locator
                and _SECRET_LOCATOR.search(step.locator)
                and step.value not in synthetic
            ):
                secrets.add(step.value)
        return cls(secret_values=secrets, synthetic_values=synthetic)

    def redact_text(self, value: str | None) -> str | None:
        if value is None:
            return None
        protected: dict[str, str] = {}
        text = value
        # Protect factory values before generic token heuristics run. This
        # preserves synthetic fixtures even when they are placed in a token field.
        for index, synthetic in enumerate(sorted(self.synthetic_values, key=len, reverse=True)):
            marker = f"\u0000ARGUS_SYNTHETIC_{index}\u0000"
            if synthetic in text:
                text = text.replace(synthetic, marker)
                protected[marker] = synthetic
        for secret in sorted(self.secret_values, key=len, reverse=True):
            if secret:
                text = text.replace(secret, "***")
        def hide_assignment(match: re.Match[str]) -> str:
            captured = match.group(2)
            if any(marker in captured for marker in protected):
                return match.group(0)
            return f"{match.group(1)}***"

        def hide_bearer(match: re.Match[str]) -> str:
            return match.group(0) if any(marker in match.group(0) for marker in protected) else "Bearer ***"

        text = _SECRET_ASSIGNMENT.sub(hide_assignment, text)
        text = _BEARER.sub(hide_bearer, text)
        text = _JWT.sub("***", text)
        for marker, synthetic in protected.items():
            text = text.replace(marker, synthetic)
        return text

    def redact_step(self, step: Step) -> Step:
        values = step.model_dump()
        for key, value in values.items():
            if isinstance(value, str):
                values[key] = self.redact_text(value)
        return Step.model_validate(values)


def _server_time_ms(request: Any) -> int | None:
    """Time the server took to start answering, without any time Argus held the request."""
    timing = getattr(request, "timing", None) or {}
    start, end = timing.get("requestStart", -1), timing.get("responseStart", -1)
    return round(end - start) if 0 <= start <= end else None


class EvidenceRecorder:
    """Collect a consistent evidence bundle for one browser journey.

    The associated BrowserSession should have trace recording enabled. Its
    artifact directory is the F-01 ``artifacts/<artifact_id>`` directory.
    ``synthetic_values`` carries provenance from test-data factories so these
    deterministic fixtures are not mistaken for credentials.
    """

    def __init__(self, session: BrowserSession, layout: RunArtifactLayout, artifact_id: str,
                 steps: Iterable[Step], *, expected: str = "", synthetic_values: Iterable[str] = (),
                 secret_values: Iterable[str] = ()) -> None:
        self.session = session
        self.page = session.page
        self.artifact_id = artifact_id
        self.layout = layout
        self.paths = layout.initialize_finding(artifact_id)
        self.steps = list(steps)
        self.expected = expected
        self.redactor = EvidenceRedactor.for_steps(
            self.steps, secret_values=secret_values, synthetic_values=synthetic_values,
        )
        self.current_step_index: int | None = None
        self._network_entries: list[dict[str, Any]] = []
        self._pending_requests: dict[tuple[int, str, str], deque[dict[str, Any]]] = defaultdict(deque)
        self._response_seq = 0
        self._captured_bodies = 0
        self._body_tasks: set[asyncio.Future[None]] = set()
        self.console: list[ConsoleEvent] = []
        self.step_evidence: list[StepEvidence] = []
        self.screenshots: list[str] = []
        self._sensitive_locators: list[Locator] = []
        self._finished = False
        # C-08 DOM replay of this case, when the caller records one (see attach_replay).
        self.replay: DomReplayRecorder | None = None
        self.save_replay = True
        self.page.on("request", self._on_request)
        self.page.on("response", self._on_response)
        self.page.on("requestfailed", self._on_request_failed)
        self.page.on("console", self._on_console)
        self.page.on("pageerror", self._on_page_error)
        self.page.on("dialog", self._on_dialog)

    @staticmethod
    def _now() -> str:
        return datetime.now(UTC).isoformat()

    @staticmethod
    def _request_key(request: Any) -> tuple[int, str, str]:
        # Playwright may create a new public wrapper when accessing
        # response.request; the underlying implementation object is stable.
        implementation = getattr(request, "_impl_obj", request)
        return id(implementation), request.url, request.method

    def _on_request(self, request: Any) -> None:
        entry = {
            "url": self.redactor.redact_text(request.url) or "",
            "method": request.method,
            "status": None,
            "failed": False,
            "timestamp": self._now(),
            "step_index": self.current_step_index,
            "resource_type": request.resource_type,
            "response_seq": None,
            "request_body": self._request_body(request),
            "response_body": None,
            "page_origin": self._page_origin(request),
        }
        self._network_entries.append(entry)
        self._pending_requests[self._request_key(request)].append(entry)

    @staticmethod
    def _is_main_document(request: Any) -> bool:
        try:
            return request.is_navigation_request() and request.frame.parent_frame is None
        except PlaywrightError:  # the frame is not known yet, or already gone
            return False

    @staticmethod
    def _page_origin(request: Any) -> str | None:
        """Origin of the document that asked for this request; None for a page's own navigation."""
        try:
            frame = request.frame
            if request.is_navigation_request():
                frame = frame.parent_frame
            parts = urlsplit(frame.url) if frame is not None else None
        except PlaywrightError:  # e.g. a service worker's request has no frame
            return None
        return f"{parts.scheme}://{parts.netloc.rpartition('@')[2]}" if parts and parts.netloc else None

    def _take_request_entry(self, request: Any) -> dict[str, Any] | None:
        queue = self._pending_requests.get(self._request_key(request))
        if not queue:
            return None
        entry = queue.popleft()
        if not queue:
            self._pending_requests.pop(self._request_key(request), None)
        return entry

    def _request_body(self, request: Any) -> str | None:
        if request.method.upper() in {"GET", "HEAD", "OPTIONS"}:
            return None
        try:
            body = request.post_data
        except (PlaywrightError, UnicodeDecodeError):
            return None
        return self.redactor.redact_text(body[:_MAX_REQUEST_BODY]) if body else None

    def _next_seq(self) -> int:
        self._response_seq += 1
        return self._response_seq

    def _on_response(self, response: Any) -> None:
        entry = self._take_request_entry(response.request)
        if entry is None:
            return
        entry["status"] = response.status
        entry["duration_ms"] = _server_time_ms(response.request)
        entry["response_seq"] = self._next_seq()
        if self._is_main_document(response.request):
            entry["response_headers"] = {
                name: self.redactor.redact_text(response.headers[name]) or ""
                for name in _SECURITY_HEADERS if name in response.headers}
        if entry["resource_type"] in _COOKIE_RESOURCE_TYPES:
            self._track(self._capture_cookies(response, entry))
        content_type = str(response.headers.get("content-type", "")).lower()
        if (entry["resource_type"] in _API_RESOURCE_TYPES and "json" in content_type
                and self._captured_bodies < _MAX_CAPTURED_BODIES):
            self._captured_bodies += 1
            self._track(self._capture_body(response, entry))

    def _track(self, work: Coroutine[Any, Any, None]) -> None:
        task = asyncio.ensure_future(work)
        self._body_tasks.add(task)
        task.add_done_callback(self._body_tasks.discard)

    async def _capture_cookies(self, response: Any, entry: dict[str, Any]) -> None:
        # response.headers leaves Set-Cookie out; only the full header list has it.
        try:
            headers = await asyncio.wait_for(response.headers_array(), timeout=_BODY_READ_SECONDS)
        except (TimeoutError, PlaywrightError):
            return
        # Some engines join several Set-Cookie headers with newlines.
        cookies = (parse_set_cookie(line) for header in headers if header["name"].lower() == "set-cookie"
                   for line in header["value"].split("\n"))
        entry["set_cookies"] = [cookie for cookie in cookies if cookie is not None]

    async def _capture_body(self, response: Any, entry: dict[str, Any]) -> None:
        try:
            # Bounded: Chromium can leave a body read pending forever when the request is
            # aborted mid-body (e.g. a reload during a fetch). The event is kept either way.
            text = await asyncio.wait_for(response.text(), timeout=_BODY_READ_SECONDS)
        except TimeoutError:
            return
        except PlaywrightError:
            return  # the body is gone (redirect, closed page); the event is still recorded
        entry["response_body"] = self.redactor.redact_text(text[:_MAX_RESPONSE_BODY])

    def _on_request_failed(self, request: Any) -> None:
        entry = self._take_request_entry(request)
        if entry is not None:
            entry["failed"] = True
            entry["response_seq"] = self._next_seq()
            failure = request.failure
            if failure:
                entry["failure"] = failure

    def _api_requests_in_flight(self) -> bool:
        return any(entry["resource_type"] in _API_RESOURCE_TYPES
                   for queue in self._pending_requests.values() for entry in queue)

    async def _await_slow_answers(self) -> None:
        """Give API calls still unanswered at the end time to show how slow they are (Bug-10)."""
        limit = config.settings.slow_response_ms / 1000 + _SLOW_ANSWER_GRACE_SECONDS
        waited = False
        while not self.page.is_closed() and any(
                entry["resource_type"] in _API_RESOURCE_TYPES
                and (datetime.now(UTC) - datetime.fromisoformat(entry["timestamp"])).total_seconds() < limit
                for queue in self._pending_requests.values() for entry in queue):
            waited = True
            await asyncio.sleep(0.05)
        if waited:
            await asyncio.sleep(_SETTLE_RENDER_SECONDS)  # the page may react to it, or crash on it

    def _subresources_in_flight(self) -> bool:
        return any(entry["resource_type"] in _SUBRESOURCE_TYPES
                   for queue in self._pending_requests.values() for entry in queue)

    async def settle(self) -> None:
        """Wait for the initial page load to go quiet (used once, after the tester's goto).

        A page usually renders an API response and only then requests its images; under
        parallel load that can start well after the response. So, unlike the per-step
        settle, wait until nothing has been in flight for a short quiet period (still
        within the same bound): a failing image then belongs to the page load, not to
        whichever step happens to be running when it lands.
        """
        await self._settle()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _SETTLE_MAX_SECONDS
        quiet_since = loop.time()
        while loop.time() < deadline and loop.time() - quiet_since < _INITIAL_QUIET_SECONDS:
            await asyncio.sleep(0.03)
            if self._api_requests_in_flight() or self._subresources_in_flight():
                quiet_since = loop.time()
        await self._drain_body_tasks()

    async def _settle(self) -> None:
        """Let in-flight API calls finish and the page react before snapshotting.

        Correlation oracles compare the UI with the network, so the snapshot must
        include the page's reaction to a response. Bounded, so a hung request
        (a dropped response, say) delays a step by at most ~1.5s.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _SETTLE_MAX_SECONDS
        while self._api_requests_in_flight() and loop.time() < deadline:
            await asyncio.sleep(0.03)
        await asyncio.sleep(_SETTLE_RENDER_SECONDS)
        # Rendering a response often starts more loads (product images, say). Let those
        # finish inside the same budget, so their errors are attributed to this step rather
        # than to whichever step happens to be running when they land (timing-dependent,
        # and worse under parallel load).
        if self._subresources_in_flight():
            while self._subresources_in_flight() and loop.time() < deadline:
                await asyncio.sleep(0.03)
            await asyncio.sleep(_SETTLE_RENDER_SECONDS)
        await self._drain_body_tasks()

    async def _drain_body_tasks(self) -> None:
        """Wait (bounded) for pending body reads; cancel any that are still stuck."""
        if not self._body_tasks:
            return
        _done, pending = await asyncio.wait(list(self._body_tasks), timeout=_BODY_READ_SECONDS)
        for task in pending:
            task.cancel()

    def _on_console(self, message: Any) -> None:
        level = message.type if message.type in {"debug", "info", "warning", "error"} else "info"
        self.console.append(ConsoleEvent(
            level=level,
            message=self.redactor.redact_text(message.text) or "",
            timestamp=self._now(),
            step_index=self.current_step_index,
        ))

    def _on_page_error(self, error: Any) -> None:
        self.console.append(ConsoleEvent(
            level="error",
            message=self.redactor.redact_text(str(error)) or "Uncaught page error",
            timestamp=self._now(),
            step_index=self.current_step_index,
        ))

    def _on_dialog(self, dialog: Any) -> None:
        self.console.append(ConsoleEvent(
            level="error",
            message=self.redactor.redact_text(f"JavaScript dialog: {dialog.type}") or "JavaScript dialog",
            timestamp=self._now(),
            step_index=self.current_step_index,
        ))

    async def attach_replay(self, *, worker_id: int | None = None, max_bytes: int,
                            on_events=None, save: bool = True) -> None:
        """Record a DOM replay of this case (C-08). Call before the first navigation.

        ``save=False`` only passes the events on, leaving the case's saved replay alone.
        """
        from argus.evidence.dom_replay import DomReplayRecorder

        replay = DomReplayRecorder(run_dir=self.layout.run_dir, case_id=self.artifact_id,
                                   redactor=self.redactor, worker_id=worker_id, max_bytes=max_bytes,
                                   on_events=on_events)
        try:
            await replay.attach(self.session.context, self.page)
        except PlaywrightError:
            return  # no replay for this case; the trace and screenshots still cover it
        self.replay = replay
        self.save_replay = save

    async def begin_step(self, step_index: int, element: Locator | None = None,
                         *, step: Step | None = None, sensitive: bool = False) -> None:
        """Set the network attribution index and capture the target before action."""
        self.current_step_index = step_index
        if self.replay is not None:
            self.replay.mark_step(step_index, action=step.action if step is not None else "step",
                                  target=step.locator if step is not None else None)
        if element is not None:
            # Never wait for a target that is not on the page: Playwright's element
            # screenshot ignores its timeout while waiting and stalled 30 s per step, and
            # evaluate() below has no timeout at all. The step itself reports the miss.
            # wait_for honours its timeout, so a late-rendering field still gets the
            # password check, and a missing one costs at most 1.5 s.
            try:
                await element.first.wait_for(state="visible", timeout=1500)
            except PlaywrightError:
                element = None
        if element is not None and step is not None and step.action == "fill" and step.value:
            try:
                field_info = await element.first.evaluate(
                    "el => ({type: el.type || '', name: el.name || '', autocomplete: el.autocomplete || '', label: el.labels?.[0]?.innerText || ''})"
                )
                field_name = " ".join(str(value) for value in field_info.values())
                if _SECRET_LOCATOR.search(field_name) and step.value not in self.redactor.synthetic_values:
                    self.redactor.secret_values.add(step.value)
                    sensitive = True
            except PlaywrightError:
                pass
        if element is None:
            return
        if sensitive:
            self._sensitive_locators.append(element.first)
        element_path = self.paths["screenshots"] / f"step-{step_index:03d}-element.png"
        try:
            screenshot_options: dict[str, Any] = {"path": str(element_path), "timeout": 1500}
            if sensitive:
                screenshot_options.update(mask=[element], mask_color="#000000")
            await element.first.screenshot(**screenshot_options)
        except PlaywrightError:
            return

    async def finish_step(self, step_index: int, *, navigated: bool = False) -> StepEvidence:
        """Capture a full screenshot and an accessibility snapshot after a step.

        ``navigated``: the step loaded a page, so wait for the load to go quiet (see settle).
        """
        if navigated:
            await self.settle()
        else:
            await self._settle()
        screenshot = self.paths["screenshots"] / f"step-{step_index:03d}.png"
        try:
            # Bounded: Playwright's default 30 s wait (fonts, an unresolved mask) cost ~31 s
            # on every failing assert in real runs.
            await self.page.screenshot(path=str(screenshot), full_page=True, timeout=_CAPTURE_TIMEOUT_MS,
                                       mask=self._sensitive_locators, mask_color="#000000")
            screenshot_path: str | None = str(screenshot)
            self.screenshots.append(screenshot_path)
        except PlaywrightError:
            screenshot_path = None
        element_path = self.paths["screenshots"] / f"step-{step_index:03d}-element.png"
        element_screenshot = str(element_path) if element_path.is_file() else None
        try:
            dom_snapshot = await self.page.locator("body").aria_snapshot(timeout=_CAPTURE_TIMEOUT_MS)
        except PlaywrightError:
            dom_snapshot = None
        dom_snapshot = self.redactor.redact_text(dom_snapshot)
        evidence = StepEvidence(
            step_index=step_index,
            screenshot=screenshot_path,
            element_screenshot=element_screenshot,
            dom_snapshot=dom_snapshot,
        )
        self.step_evidence.append(evidence)
        return evidence

    async def finish(
        self,
        *,
        actual: str,
        failure_kind: str | None = None,
        failed_step_index: int | None = None,
    ) -> Evidence:
        """Flush traces, serialize logs, and return an F-01-validated Evidence."""
        if self._finished:
            raise RuntimeError("EvidenceRecorder.finish() can only be called once")
        self._finished = True
        await self._await_slow_answers()
        await self._drain_body_tasks()
        # Retain requests that never received a response/failure callback.
        for queue in self._pending_requests.values():
            for entry in queue:
                entry["failed"] = True
        self._pending_requests.clear()
        replay_info = None
        if self.replay is not None:
            await self.replay.flush()
            try:
                replay_info = self.replay.save() if self.save_replay else None
            except OSError:
                replay_info = None
        await self.session.close()

        network = [NetworkEvent.model_validate(event) for event in self._network_entries]
        console = self.console
        self.paths["network"].write_text(
            json.dumps([event.model_dump(mode="json") for event in network], indent=2) + "\n",
            encoding="utf-8",
        )
        self.paths["console"].write_text(
            json.dumps([event.model_dump(mode="json") for event in console], indent=2) + "\n",
            encoding="utf-8",
        )
        trace_path = None
        if self.session.recording.trace and self.session.trace_path.is_file():
            if self.session.trace_path.resolve() != self.paths["trace"].resolve():
                self.paths["trace"].write_bytes(self.session.trace_path.read_bytes())
            trace_path = str(self.paths["trace"])
        videos = sorted(self.session.video_dir.glob("*.webm")) if self.session.video_dir.exists() else []
        last_snapshot = self.step_evidence[-1].dom_snapshot if self.step_evidence else None
        return Evidence.model_validate({
            "steps": [self.redactor.redact_step(step).model_dump(mode="json") for step in self.steps],
            "expected": self.redactor.redact_text(self.expected) or "",
            "actual": self.redactor.redact_text(actual) or "",
            "failure_kind": failure_kind,
            "failed_step_index": failed_step_index,
            "network": network,
            "console": console,
            "screenshots": self.screenshots + [item.element_screenshot for item in self.step_evidence
                                               if item.element_screenshot],
            "step_evidence": self.step_evidence,
            "dom_snapshot_after": last_snapshot,
            "trace_path": trace_path,
            "video_path": str(videos[0]) if videos else None,
            "replay": replay_info,
        })
