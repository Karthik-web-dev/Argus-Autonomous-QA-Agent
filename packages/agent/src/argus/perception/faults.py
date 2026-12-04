"""Fault-injection helpers (B-06): break chosen requests with Playwright ``route``.

They let the correlation and invariant oracles be exercised deterministically
against a known-good app: make one endpoint fail, vanish, arrive late, or serve
stale data, then check that the oracles notice the divergence.

Every helper takes a ``Page`` or ``BrowserContext`` and a URL pattern (glob, regex
or predicate, as for ``route``), and returns a :class:`FaultHandle` that counts
hits and can remove the fault. Requests a fault does not apply to are passed to
the next handler with ``route.fallback()`` (not ``continue_()``), so other route
handlers such as the safety guard's navigation blocker keep working.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from playwright.async_api import Error as PlaywrightError

if TYPE_CHECKING:
    from playwright.async_api import BrowserContext, Page, Route

Action = Callable[["Route"], Awaitable[None]]


@dataclass
class FaultHandle:
    """What a fault did, and how to take it away."""

    pattern: Any
    hits: int = 0
    urls: list[str] = field(default_factory=list)
    _target: Any = None
    _handler: Any = None

    async def remove(self) -> None:
        if self._target is not None and self._handler is not None:
            await self._target.unroute(self.pattern, self._handler)
            self._handler = None


async def _install(
    target: Page | BrowserContext,
    pattern: Any,
    action: Action,
    *,
    method: str | None = None,
    times: int | None = None,
    skip: int = 0,
    nth: int | None = None,
) -> FaultHandle:
    """Apply ``action`` to matching requests.

    ``skip`` lets the first N matches through untouched, ``times`` caps how many
    are faulted, and ``nth`` faults only the Nth match (1-based).
    """
    handle = FaultHandle(pattern=pattern, _target=target)
    seen = 0

    async def handler(route: Route) -> None:
        nonlocal seen
        request = route.request
        if method and request.method.upper() != method.upper():
            await route.fallback()
            return
        seen += 1
        eligible = seen > skip and (times is None or handle.hits < times) and (nth is None or seen == nth)
        if not eligible:
            await route.fallback()
            return
        handle.hits += 1
        handle.urls.append(request.url)
        try:
            await action(route)
        except PlaywrightError:
            pass  # the page navigated away or closed while the fault was in flight

    handle._handler = handler
    await target.route(pattern, handler)
    return handle


async def fail_requests(
    target: Page | BrowserContext,
    pattern: Any,
    *,
    status: int = 500,
    body: Any = None,
    method: str | None = None,
    times: int | None = None,
    skip: int = 0,
) -> FaultHandle:
    """Answer matching requests with an HTTP error (default 500 and a JSON body)."""
    payload = json.dumps(body if body is not None else {"error": "Injected fault"})

    async def action(route: Route) -> None:
        await route.fulfill(status=status, content_type="application/json", body=payload)

    return await _install(target, pattern, action, method=method, times=times, skip=skip)


async def abort_requests(
    target: Page | BrowserContext,
    pattern: Any,
    *,
    error_code: str = "failed",
    method: str | None = None,
    times: int | None = None,
    skip: int = 0,
) -> FaultHandle:
    """Make matching requests fail at the network level (no HTTP response at all)."""

    async def action(route: Route) -> None:
        await route.abort(error_code)

    return await _install(target, pattern, action, method=method, times=times, skip=skip)


async def delay_responses(
    target: Page | BrowserContext,
    pattern: Any,
    *,
    delay_ms: int,
    method: str | None = None,
    times: int | None = None,
    skip: int = 0,
    nth: int | None = None,
) -> FaultHandle:
    """Hold the real response back for ``delay_ms``; later requests can overtake it."""

    async def action(route: Route) -> None:
        response = await route.fetch()
        await asyncio.sleep(delay_ms / 1000)
        await route.fulfill(response=response)

    return await _install(target, pattern, action, method=method, times=times, skip=skip, nth=nth)


async def drop_responses(
    target: Page | BrowserContext,
    pattern: Any,
    *,
    method: str | None = None,
    times: int | None = None,
    skip: int = 0,
) -> FaultHandle:
    """Swallow matching requests: the server is never reached and nothing comes back.

    The request stays pending until the page or context closes, which models a
    hung connection (the "silent failure" case).
    """

    async def action(_route: Route) -> None:
        return None

    return await _install(target, pattern, action, method=method, times=times, skip=skip)


async def stale_responses(
    target: Page | BrowserContext,
    pattern: Any,
    *,
    method: str | None = "GET",
    cache_first: int = 1,
) -> FaultHandle:
    """Serve the first ``cache_first`` responses for real, then replay the last one forever.

    Models a cache that never refreshes: after the app changes data, reads keep
    returning the old state.
    """
    cached: dict[str, Any] = {}
    served = 0

    async def action(route: Route) -> None:
        nonlocal served
        if served < cache_first:
            response = await route.fetch()
            cached.update(status=response.status, headers=dict(response.headers), body=await response.body())
            served += 1
            await route.fulfill(response=response)
            return
        await route.fulfill(status=cached["status"], headers=cached["headers"], body=cached["body"])

    return await _install(target, pattern, action, method=method)
