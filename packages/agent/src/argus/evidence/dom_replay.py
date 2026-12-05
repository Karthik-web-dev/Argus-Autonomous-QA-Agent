"""C-08: DOM-level replay of a test case, recorded with rrweb.

The rrweb recorder is injected into every document of the case's browser context. It
batches its events in the page and hands them to Python through one exposed binding.
Each event passes through the case's evidence redactor before it is kept, and password
inputs are masked in the page by rrweb itself, so secrets never reach the replay file.

Step markers (rrweb custom events) let a finding jump straight to the step it came from.
The recording is saved gzipped to ``runs/<run>/replays/<case>.json.gz``; once it reaches
``ARGUS_REPLAY_MAX_MB`` it stops cleanly and is marked ``truncated``.

Screenshots and traces remain the official evidence; the replay is a viewing aid.
"""

from __future__ import annotations

import gzip
import json
import re
import time
from collections.abc import Callable
from functools import cache
from pathlib import Path
from typing import Any

from argus_contracts.models import ReplayInfo

from argus.evidence.recorder import EvidenceRedactor

_BUNDLE = Path(__file__).with_name("vendor") / "rrweb-record-2.3.1.min.js"
_BINDING = "__argusReplayEmit"
_FULL_SNAPSHOT = 2
_CUSTOM = 5
STEP_TAG = "argus-step"

# Runs in every document before the page's own scripts. Only the top frame is recorded;
# events are buffered and flushed every 100 ms (and before the page goes away).
_BOOTSTRAP = """
(() => {
  if (window.top !== window || window.__argusReplayStarted) return;
  window.__argusReplayStarted = true;
  const recorder = window.rrwebRecord;
  delete window.rrwebRecord;
  const buffer = [];
  const send = () => {
    if (!buffer.length || typeof window.__BINDING__ !== "function") return;
    const batch = buffer.splice(0, buffer.length);
    try { window.__BINDING__(JSON.stringify(batch)); } catch (error) { /* page is closing */ }
  };
  window.__argusReplayFlush = send;
  setInterval(send, 100);
  addEventListener("pagehide", send);
  const start = () => {
    try {
      recorder.record({
        emit(event) { buffer.push(event); },
        maskInputOptions: { password: true },
        // mousemoveCallback: hand positions over every 50 ms (rrweb default 500) so the live
        // mirror's cursor has them before it plays that moment.
        sampling: { mousemove: 16, mousemoveCallback: 50, scroll: 150, input: "last" },
        recordCanvas: false,
        collectFonts: false,
        inlineImages: false,
      });
    } catch (error) {
      buffer.push({ type: -1, message: String(error && error.message || error) });
    }
  };
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", start, { once: true });
  } else {
    start();
  }
})();
""".replace("__BINDING__", _BINDING)


@cache
def _init_script() -> str:
    # The bundle ends without a semicolon; without one, the bootstrap's leading "(" would
    # call the bundle's result and throw a TypeError on every page.
    return _BUNDLE.read_text(encoding="utf-8") + "\n;\n" + _BOOTSTRAP


def _is_marker(event: dict[str, Any]) -> bool:
    return event.get("type") == _CUSTOM and (event.get("data") or {}).get("tag") == STEP_TAG


def _safe_name(case_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", case_id)[:120] or "case"


class DomReplayRecorder:
    """Collect one case's rrweb events; save them when the case finishes."""

    def __init__(self, *, run_dir: Path, case_id: str, redactor: EvidenceRedactor,
                 worker_id: int | None = None, max_bytes: int = 5 * 1024 * 1024,
                 on_events: Callable[[list[dict[str, Any]]], None] | None = None) -> None:
        self.run_dir = run_dir
        self.case_id = case_id
        self.redactor = redactor
        self.worker_id = worker_id
        self.max_bytes = max_bytes
        self.on_events = on_events
        self.events: list[dict[str, Any]] = []
        self.step_offsets_ms: dict[str, int] = {}
        self.truncated = False
        self.errors: list[str] = []
        self._bytes = 0
        self._page = None

    @property
    def path(self) -> Path:
        return self.run_dir / "replays" / f"{_safe_name(self.case_id)}.json.gz"

    async def attach(self, context: Any, page: Any) -> None:
        """Inject the recorder into every document this context loads from now on."""
        self._page = page
        await context.expose_binding(_BINDING, self._receive)
        await context.add_init_script(script=_init_script())

    def _receive(self, _source: Any, payload: str) -> None:
        try:
            batch = json.loads(payload)
        except (TypeError, ValueError):
            return
        accepted = []
        for event in batch if isinstance(batch, list) else []:
            if not isinstance(event, dict):
                continue
            if event.get("type") == -1:
                self.errors.append(str(event.get("message", "recorder error"))[:300])
                continue
            kept = self._keep(event)
            if kept is not None:
                accepted.append(kept)
        if accepted and self.on_events is not None:
            self.on_events(accepted)

    def _keep(self, event: dict[str, Any]) -> dict[str, Any] | None:
        if self.truncated:
            return None
        text = self.redactor.redact_text(json.dumps(event, separators=(",", ":"))) or ""
        if self._bytes + len(text) > self.max_bytes:
            self.truncated = True
            return None
        try:
            kept = json.loads(text)
        except ValueError:  # redaction broke the JSON: drop the event rather than store a raw secret
            return None
        self._bytes += len(text)
        self.events.append(kept)
        return kept

    def mark_step(self, step_index: int, *, action: str, target: str | None = None) -> None:
        """Add a step marker at 'now' (the page's events for this moment arrive later, batched)."""
        marker = {"type": _CUSTOM, "timestamp": int(time.time() * 1000),
                  "data": {"tag": STEP_TAG, "payload": {"step_index": step_index, "action": action,
                                                        "target": target}}}
        kept = self._keep(marker)
        if kept is not None and self.on_events is not None:
            self.on_events([kept])

    def _timeline(self) -> list[dict[str, Any]]:
        """Events in time order, the recording's own start first, and step offsets from it.

        Markers are stamped in Python the moment a step begins, while the page's events
        arrive in 100 ms batches, so the raw list is out of order. A player needs the
        page's first (meta and full snapshot) events first: a marker earlier than them is
        moved to the recording's start.
        """
        page_times = [event["timestamp"] for event in self.events
                      if not _is_marker(event) and isinstance(event.get("timestamp"), int | float)]
        start = min(page_times) if page_times else None
        if start is not None:
            for event in self.events:
                if _is_marker(event) and event["timestamp"] < start:
                    event["timestamp"] = start
        ordered = sorted(self.events, key=lambda event: (event.get("timestamp", 0), _is_marker(event)))
        self.step_offsets_ms = {}
        if start is not None:
            for event in ordered:
                if _is_marker(event):
                    index = str(event["data"]["payload"]["step_index"])
                    self.step_offsets_ms.setdefault(index, int(event["timestamp"] - start))
        return ordered

    async def flush(self) -> None:
        """Pull whatever the page has buffered (call before the page closes)."""
        if self._page is None:
            return
        try:
            await self._page.evaluate("() => window.__argusReplayFlush && window.__argusReplayFlush()")
        except Exception:  # noqa: BLE001 - the page may already be gone; keep what we have
            return

    def save(self) -> ReplayInfo:
        events = self._timeline()
        has_snapshot = any(event.get("type") == _FULL_SNAPSHOT for event in self.events)
        fallback = None
        if not has_snapshot:
            fallback = ("The DOM recorder could not capture this page"
                        + (f": {self.errors[0]}" if self.errors else "") + "; use the screenshots and trace.")
        document = {
            "version": 1,
            "run_id": self.run_dir.name,
            "case_id": self.case_id,
            "worker_id": self.worker_id,
            "truncated": self.truncated,
            "fallback": fallback,
            "step_offsets_ms": self.step_offsets_ms,
            "events": events,
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with gzip.open(self.path, "wt", encoding="utf-8") as stream:
            json.dump(document, stream, separators=(",", ":"))
        return ReplayInfo(
            path=str(self.path.relative_to(self.run_dir).as_posix()),
            step_offsets_ms=dict(self.step_offsets_ms),
            truncated=self.truncated,
            fallback=fallback,
        )
