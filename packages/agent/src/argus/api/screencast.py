"""CDP screencast capture and bounded fan-out for live browser views."""

from __future__ import annotations

import asyncio
from typing import Any

# Replay history kept for viewers who join mid-case, across all of a run's active cases.
_MAX_REPLAY_HISTORY_BYTES = 20 * 1024 * 1024
# Messages a slow viewer still needs all of; frames and cues can be skipped.
_RECORDINGS = ("replay", "clip")


class ScreencastHub:
    """Publish the newest browser frames and action cues to websocket clients."""

    def __init__(self, run_id: str, *, queue_size: int = 3) -> None:
        if queue_size < 2:
            raise ValueError("queue_size must be at least 2")
        self.run_id = run_id
        self.queue_size = queue_size
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()
        self._sequence = 0
        self._latest_frame: dict[str, Any] | None = None
        self._latest_action: dict[str, Any] | None = None
        # C-08: every replay event of the cases still running, so a viewer who connects
        # mid-case can rebuild the page (rrweb needs the full snapshot and every change).
        self._replays: dict[str, dict[str, Any]] = {}
        self._replay_bytes = 0
        self._latest_clip: dict[str, Any] | None = None
        self._closed = False
        #: The test worker a viewer chose to watch; its cases are the ones slowed down.
        self.followed_worker: int | None = None

    @property
    def closed(self) -> bool:
        return self._closed

    def subscribe(self) -> asyncio.Queue[dict[str, Any]]:
        # Unbounded: replay events must never be dropped. Frames and action cues are
        # still capped at ``queue_size`` per subscriber (see _offer).
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._subscribers.add(queue)
        for case_id, replay in self._replays.items():
            self._offer(queue, {"kind": "replay", "run_id": self.run_id, "sequence": self._sequence,
                                "case_id": case_id, "worker_id": replay["worker_id"],
                                "events": list(replay["events"]), "catch_up": True,
                                "foreground": replay.get("foreground", False)})
        initial_messages = sorted(
            (message for message in (self._latest_action, self._latest_frame) if message is not None),
            key=lambda message: message["sequence"],
        )
        for message in initial_messages:
            self._offer(queue, message)
        if self._latest_clip is not None:
            self._offer(queue, self._latest_clip)
        if self._closed:
            self._offer(queue, {"kind": "closed", "run_id": self.run_id})
        return queue

    def unsubscribe(self, queue: asyncio.Queue[dict[str, Any]]) -> None:
        self._subscribers.discard(queue)

    def publish_frame(self, frame: dict[str, Any]) -> None:
        message = {
            "kind": "frame",
            "run_id": self.run_id,
            "sequence": self._next_sequence(),
            "data": frame.get("data", ""),
            "metadata": frame.get("metadata", {}),
        }
        self._latest_frame = message
        self._publish(message)

    def publish_action(self, action: dict[str, Any]) -> None:
        message = {
            "kind": "action",
            "run_id": self.run_id,
            "sequence": self._next_sequence(),
            **action,
        }
        self._latest_action = message
        self._publish(message)

    def publish_replay(self, update: dict[str, Any]) -> None:
        """Forward one case's rrweb events (or its end) to every viewer, in order."""
        case_id = str(update.get("case_id", ""))
        message = {"kind": "replay", "run_id": self.run_id, "sequence": self._next_sequence(),
                   "case_id": case_id, "worker_id": update.get("worker_id"),
                   "events": list(update.get("events") or []), "end": bool(update.get("end")),
                   # The paced case the viewer should follow (the others run at full speed).
                   "foreground": bool(update.get("foreground"))}
        if message["end"]:
            dropped = self._replays.pop(case_id, None)
            if dropped is not None:
                self._replay_bytes -= dropped["bytes"]
        else:
            replay = self._replays.setdefault(case_id, {"worker_id": message["worker_id"], "events": [],
                                                        "bytes": 0, "foreground": message["foreground"]})
            size = sum(len(str(event)) for event in message["events"])
            if self._replay_bytes + size <= _MAX_REPLAY_HISTORY_BYTES:
                replay["events"].extend(message["events"])
                replay["bytes"] += size
                self._replay_bytes += size
        self._publish(message)

    def publish_clip(self, clip: dict[str, Any]) -> None:
        """Send one finished Evidence Gate replay, for the viewer to play at its own speed."""
        self._latest_clip = {"kind": "clip", "run_id": self.run_id, "sequence": self._next_sequence(), **clip}
        self._publish(self._latest_clip)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._publish({"kind": "closed", "run_id": self.run_id})

    def _next_sequence(self) -> int:
        self._sequence += 1
        return self._sequence

    def _publish(self, message: dict[str, Any]) -> None:
        for queue in tuple(self._subscribers):
            self._offer(queue, message)

    def _offer(self, queue: asyncio.Queue[dict[str, Any]], message: dict[str, Any]) -> None:
        """Queue a message; a slow viewer loses its oldest frame or cue, never a recording."""
        if message.get("kind") not in _RECORDINGS:
            queued: list[dict[str, Any]] = []
            while not queue.empty():
                queued.append(queue.get_nowait())
            views = [index for index, item in enumerate(queued) if item.get("kind") not in _RECORDINGS]
            while len(views) >= self.queue_size:
                drop = next((index for index in views if queued[index].get("kind") == "frame"), views[0])
                queued[drop] = {}
                views.remove(drop)
            for item in queued:
                if item:
                    queue.put_nowait(item)
        queue.put_nowait(message)
