"""Test cases shared between parallel workers, and which worker the live view shows."""

from __future__ import annotations

import threading
from collections import deque
from collections.abc import Callable, Sequence
from concurrent.futures import Future
from dataclasses import dataclass, field

from argus_contracts.models import TestCase, TestResult


@dataclass(frozen=True, eq=False)
class Job:
    """One case waiting to run. Its result goes back to the worker whose shard it is in."""

    case: TestCase
    result: Future[TestResult] = field(default_factory=Future)


class SharedQueue:
    """Each worker runs its own shard, then helps whoever has the most left.

    The case on screen is slowed down so people can follow it. With fixed shards that
    would hold up the whole phase; here the other workers take over the delayed cases.
    """

    def __init__(self, followed: Callable[[], int | None] | None = None) -> None:
        self._lock = threading.Lock()
        self._jobs: dict[int, deque[Job]] = {}
        self._followed = followed or (lambda: None)

    def join(self, worker: int, cases: Sequence[TestCase]) -> list[Job]:
        jobs = [Job(case) for case in cases]
        with self._lock:
            self._jobs[worker] = deque(jobs)
        return jobs

    def leave(self, worker: int) -> None:
        with self._lock:
            self._jobs.pop(worker, None)

    def take(self, worker: int) -> Job | None:
        with self._lock:
            own = self._jobs.get(worker)
            longest = max(self._jobs.values(), key=len, default=None)
            job = own.popleft() if own else longest.pop() if longest else None
            if job is not None:
                job.result.set_running_or_notify_cancel()  # its owner can no longer cancel it
            return job

    def should_pace(self, worker: int) -> bool:
        """Slow this worker's next case: it is the one being watched, and others can make up the time."""
        with self._lock:
            if worker not in self._jobs:
                return False
            others = len(self._jobs) - 1
            if others and sum(map(len, self._jobs.values())) < others:
                return False  # the last cases: a slow one would delay the whole phase
            followed = self._followed()
            return worker == (followed if followed in self._jobs else min(self._jobs))
