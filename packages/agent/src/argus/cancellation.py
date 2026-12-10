"""Cooperative run cancellation.

Live runs execute in a worker thread, so cancelling their asyncio task cannot
stop them. Instead the API flags a run here and the pipeline checks the flag at
safe points: between phases, before each test case and before each step.
``run_stoppable`` also watches the flag while async work runs, so a stop does not
have to wait for a slow model call or a browser that no longer answers.
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Coroutine
from typing import Any, TypeVar

T = TypeVar("T")

_POLL_SECONDS = 0.25
#: Clean-up gets this long before it is interrupted again.
_CLEANUP_SECONDS = 5.0

_cancelled: set[str] = set()
_lock = threading.Lock()


class RunCancelled(RuntimeError):
    """Raised at a phase boundary after a user stopped the run."""


def cancel(run_id: str) -> None:
    with _lock:
        _cancelled.add(run_id)


def is_cancelled(run_id: str) -> bool:
    with _lock:
        return run_id in _cancelled


def clear(run_id: str) -> None:
    with _lock:
        _cancelled.discard(run_id)


def raise_if_cancelled(run_id: str) -> None:
    if is_cancelled(run_id):
        raise RunCancelled("Run stopped by user")


def run_stoppable(run_id: str, work: Coroutine[Any, Any, T]) -> T:
    """``asyncio.run`` that raises RunCancelled soon after the run is stopped."""

    async def watch() -> T:
        task = asyncio.ensure_future(work)
        while not task.done():
            await asyncio.wait({task}, timeout=_POLL_SECONDS)
            if not task.done() and is_cancelled(run_id):
                while not task.done():
                    task.cancel()
                    await asyncio.wait({task}, timeout=_CLEANUP_SECONDS)
                if not task.cancelled():
                    task.exception()  # retrieved: the stop is what matters now
                raise RunCancelled("Run stopped by user")
        return task.result()

    return asyncio.run(watch())
