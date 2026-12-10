"""LLM-guided Explorer policy with deterministic crawler fallback and prompt-injection defense."""

from __future__ import annotations

import asyncio
import logging
import re
from collections import deque
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urljoin, urlsplit
from uuid import uuid4

from argus_contracts.artifacts import RunArtifactLayout
from argus_contracts.models import (
    AppGraph,
    AppGraphEdge,
    AppGraphNode,
    ElementCatalogEntry,
    RunEvent,
    Spec,
)
from playwright.async_api import BrowserContext, Page
from playwright.async_api import Error as PlaywrightError

from argus.agents.explorer_crawler import (
    _NAVIGATION_BUTTON,
    _UNSAFE_BUTTON,
    _canonical_url,
    _default_navigation_guard,
)
from argus.agents.explorer_prompts import (
    ALLOWED_EXPLORER_ACTIONS,
    EXPLORER_SYSTEM_PROMPT,
    PAGE_CONTENT_END,
    PAGE_CONTENT_START,
    build_explorer_prompt,
    explorer_action_schema,
    extract_spec_route_candidates,
    quote_untrusted_page_data,
    sanitize_rationale,
    summarize_spec_priorities,
)
from argus.browser.session import BrowserSessionFactory
from argus.config import settings
from argus.interfaces import EventBus
from argus.models import (
    BudgetExceeded,
    MalformedModelResponse,
    ModelConfigurationError,
    ModelGateway,
    ModelTier,
)
from argus.perception.a11y import (
    capture_accessibility,
    capture_element_catalog,
    render_compact,
    resolve_semantic_locator,
    state_signature,
)
from argus.safety.guard import (
    ActionGuard,
    ProposedAction,
    get_run_guard,
    install_navigation_guard,
)

logger = logging.getLogger(__name__)

DEFAULT_MAX_STEPS = 100
DEFAULT_NO_PROGRESS_LIMIT = 3
# Exploration stops asking the model once the run has used this share of its tokens.
MAX_TOKEN_SHARE = 0.5
_INTERACTIVE_CLICK_ROLES = {"link", "button", "tab", "menuitem"}
# Guard truly destructive, financial, or session-ending actions during LLM-guided
# exploration while still allowing safe spec forms (sign up, login, publish, submit).
_DESTRUCTIVE_CONTROL_RE = re.compile(
    r"\b(delete|remove|destroy|purge|deactivate|close\s+account|"
    r"log\s*out|logout|sign\s*out|signout|purchase|pay|buy|charge|transfer|reset)\b",
    re.IGNORECASE,
)


async def explore(page: Page) -> tuple[str, list[ElementCatalogEntry]]:
    """Capture the a11y snapshot and a typed semantic control catalog."""
    snapshot = await capture_accessibility(page)
    return snapshot, await capture_element_catalog(page)


def _node_id_for_state(
    canonical_url: str,
    signature: str,
    node_ids_by_url: dict[str, str],
    nodes_by_key: dict[tuple[str, str], AppGraphNode],
) -> str:
    state_key = (canonical_url, signature)
    existing = nodes_by_key.get(state_key)
    if existing is not None:
        return existing.id
    if canonical_url not in node_ids_by_url:
        node_ids_by_url[canonical_url] = canonical_url
        return canonical_url
    return f"{canonical_url}#state-{signature[:8]}"


def _edge_action_for(action: str, element: ElementCatalogEntry | None = None) -> Literal["link", "button"]:
    if element is not None and element.role in {"button", "tab", "menuitem"}:
        return "button"
    if action == "press":
        return "button"
    return "link"


def _is_unsafe_control(
    element: ElementCatalogEntry,
    *,
    allow_unsafe: bool = False,
    fallback_mode: bool = False,
) -> bool:
    if allow_unsafe:
        return False
    pattern = _UNSAFE_BUTTON if fallback_mode else _DESTRUCTIVE_CONTROL_RE
    return bool(pattern.search(element.name))


async def _wait_for_settle(page: Page) -> None:
    """Wait for the DOM, then until the page stops reacting (temporal observer)."""
    from argus.config import settings
    from argus.perception.temporal import settle_page

    try:
        await page.wait_for_load_state("domcontentloaded", timeout=2000)
    except PlaywrightError:
        pass
    await settle_page(page, timeout=settings.settle_timeout_ms / 1000)


async def _settle_after_trigger(page: Page, previous_url: str) -> None:
    """Allow JS-initiated form submits or redirects a brief window to start."""
    try:
        await page.wait_for_url(lambda current: current != previous_url, timeout=150)
    except PlaywrightError:
        pass
    await _wait_for_settle(page)


async def _safe_title(page: Page) -> str:
    try:
        return await page.title()
    except PlaywrightError:
        return ""


async def _viewport_size(page: Page) -> dict[str, float]:
    try:
        size = await page.evaluate(
            "() => ({width: Number(innerWidth || 1280), height: Number(innerHeight || 720)})"
        )
        return {
            "width": float(size.get("width", 1280)),
            "height": float(size.get("height", 720)),
        }
    except PlaywrightError:
        return {"width": 1280.0, "height": 720.0}


async def _measure_action_box(page: Page, locator: Any | None) -> dict[str, float]:
    viewport = await _viewport_size(page)
    if locator is not None:
        try:
            target = locator.first
            await target.scroll_into_view_if_needed(timeout=1500)
            box = await target.bounding_box()
            if box is not None:
                x = float(box["x"]) + float(box["width"]) / 2.0
                y = float(box["y"]) + float(box["height"]) / 2.0
                await page.mouse.move(x, y)
                return {
                    "x": x,
                    "y": y,
                    "width": float(box["width"]),
                    "height": float(box["height"]),
                    "viewport_width": viewport["width"],
                    "viewport_height": viewport["height"],
                }
        except PlaywrightError:
            pass
    return {
        "x": viewport["width"] / 2.0,
        "y": viewport["height"] / 2.0,
        "width": 0.0,
        "height": 0.0,
        "viewport_width": viewport["width"],
        "viewport_height": viewport["height"],
    }


async def _element_target_href(locator: Any) -> str:
    try:
        href = await locator.first.evaluate(
            """(el) => {
                const link = el.closest && el.closest('a[href]');
                if (link && link.href) return String(link.href);
                const formAction = el.getAttribute && el.getAttribute('formaction');
                if (formAction) return new URL(formAction, document.baseURI).href;
                return '';
            }"""
        )
        return str(href or "").strip()
    except PlaywrightError:
        return ""


async def _read_same_origin_links(
    page: Page,
    start_url: str,
    guard: Callable[[str, str], bool],
) -> list[tuple[str, str]]:
    try:
        raw_links = await page.evaluate(
            """() => Array.from(document.querySelectorAll('a[href]')).map(el => ({
                href: el.href || el.getAttribute('href') || '',
                text: (el.innerText || el.getAttribute('aria-label') || el.getAttribute('title') || '').trim()
            }))"""
        )
    except PlaywrightError:
        return []

    links: list[tuple[str, str]] = []
    seen: set[str] = set()
    base_url = page.url or start_url
    for item in raw_links:
        raw_href = str(item.get("href", "")).strip()
        if not raw_href or raw_href.startswith(("javascript:", "mailto:", "tel:", "data:")):
            continue
        resolved = urljoin(base_url, raw_href)
        parsed = urlsplit(resolved)
        if parsed.scheme not in {"http", "https"}:
            continue
        if not guard(start_url, resolved):
            continue
        canonical = _canonical_url(resolved)
        if canonical not in seen:
            seen.add(canonical)
            links.append((str(item.get("text", "")), canonical))
    return links


class GuidedExplorer:
    """Explore an app using an LLM policy guided by a spec, falling back cleanly."""

    def __init__(
        self,
        *,
        gateway: ModelGateway | None = None,
        spec: Spec | str | None = None,
        run_id: str = "explore-run",
        layout: RunArtifactLayout | None = None,
        event_bus: EventBus | None = None,
        on_action: Callable[[dict[str, Any]], None] | None = None,
        on_screencast_frame: Callable[[dict[str, Any]], None] | None = None,
        navigation_guard: Callable[[str, str], bool] | None = None,
        action_guard: ActionGuard | None = None,
        session_factory: Callable[[Path], Any] | None = None,
        browser_type: str | None = None,
        max_pages: int = 50,
        max_steps: int = DEFAULT_MAX_STEPS,
        no_progress_limit: int = DEFAULT_NO_PROGRESS_LIMIT,
        tier: ModelTier | None = None,
        auth_bootstrap: Callable[[Page, BrowserContext], Awaitable[bool]] | None = None,
        allow_unsafe_controls: bool = False,
        emit_coverage: bool = True,
    ) -> None:
        if max_pages < 1:
            raise ValueError("max_pages must be positive")
        if max_steps < 1:
            raise ValueError("max_steps must be positive")
        if no_progress_limit < 1:
            raise ValueError("no_progress_limit must be positive")

        self.gateway = gateway
        self.spec = spec
        self.run_id = run_id
        self.layout = layout
        self.event_bus = event_bus
        self.on_action = on_action
        self.on_screencast_frame = on_screencast_frame
        self.navigation_guard = navigation_guard or _default_navigation_guard
        self.action_guard = action_guard
        self.session_factory = session_factory or (
            lambda artifact_dir: BrowserSessionFactory(artifact_dir=artifact_dir)
        )
        self.browser_type = browser_type or settings.browser
        self.max_pages = max_pages
        self.max_steps = min(max_steps, DEFAULT_MAX_STEPS)
        self.no_progress_limit = no_progress_limit
        self.tier: ModelTier | None = tier
        self.auth_bootstrap = auth_bootstrap
        self.allow_unsafe_controls = allow_unsafe_controls
        self.emit_coverage = emit_coverage

        self.action_events: list[dict[str, Any]] = []
        self.steps_taken = 0
        self.fallback_triggered = False
        self.fallback_reason: str | None = None
        self.last_coverage: Any = None

    async def explore(
        self,
        start_url: str,
        output_path: str | Path | None = None,
    ) -> AppGraph:
        """Open a browser session, explore start_url, and return an AppGraph."""
        destination = Path(output_path) if output_path is not None else None
        artifact_dir = (
            destination.parent / "browser"
            if destination is not None
            else (self.layout.artifacts_dir if self.layout is not None else Path("artifacts") / "browser")
        )
        factory = self.session_factory(artifact_dir)
        session = None
        capture = None
        try:
            guard = self._resolve_action_guard(start_url)
            async with factory:
                session, cdp_session = await factory.new_context(self.browser_type)
                await self._install_navigation_guard(session.context, start_url, guard)
                if cdp_session is not None and self.on_screencast_frame is not None:
                    from argus.browser.screencast import CdpScreencastCapture

                    capture = CdpScreencastCapture(
                        cdp_session, self.on_screencast_frame, page=session.page,
                    )
                    await capture.start()
                authenticated = False
                if self.auth_bootstrap is not None:
                    authenticated = bool(await self.auth_bootstrap(session.page, session.context))
                await session.page.goto(start_url, wait_until="domcontentloaded", timeout=30000)
                return await self.explore_page(
                    session.page,
                    start_url=start_url,
                    output_path=destination,
                    authenticated=authenticated,
                )
        finally:
            try:
                if capture is not None:
                    await capture.stop()
            finally:
                if session is not None:
                    await session.close()

    async def explore_page(
        self,
        page: Page,
        start_url: str | None = None,
        *,
        output_path: str | Path | None = None,
        authenticated: bool = False,
    ) -> AppGraph:
        """Run LLM-guided exploration on an existing Playwright page."""
        origin_url = start_url or page.url
        parsed = urlsplit(origin_url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError(f"Explorer start_url must be HTTP(S): {origin_url!r}")

        self.action_events = []
        self.steps_taken = 0
        self.fallback_triggered = False
        self.fallback_reason = None

        guard = self._resolve_action_guard(origin_url)
        spec_summary = summarize_spec_priorities(self.spec)
        nodes_by_key: dict[tuple[str, str], AppGraphNode] = {}
        node_ids_by_url: dict[str, str] = {}
        edges: list[AppGraphEdge] = []
        edge_seen: set[tuple[str, str, str, str]] = set()
        adjacency: dict[str, list[str]] = {}
        visited_url_set: set[str] = set()
        visited_urls: list[str] = []
        discovered_url_set: set[str] = set()
        discovered_urls: list[str] = []
        recent_actions: list[str] = []
        tried_actions: set[tuple[tuple[str, str], str, str]] = set()
        # (page URL, action, target) already done, whatever state the page was in. A repeat
        # that only changes a message or a count is not progress, so it cannot loop forever.
        done_on_page: dict[str, dict[tuple[str, str], None]] = {}

        def register_discovered(candidate_url: str) -> None:
            if not self.navigation_guard(origin_url, candidate_url):
                return
            canonical = _canonical_url(candidate_url)
            if canonical not in discovered_url_set:
                discovered_url_set.add(canonical)
                discovered_urls.append(canonical)

        register_discovered(origin_url)
        for spec_route in extract_spec_route_candidates(self.spec, origin_url):
            register_discovered(spec_route)

        def record_edge(
            source_id: str,
            target_id: str,
            action: Literal["link", "button"],
            locator: str,
        ) -> None:
            edge_key = (source_id, target_id, action, locator)
            if edge_key not in edge_seen:
                edge_seen.add(edge_key)
                edges.append(AppGraphEdge(source=source_id, target=target_id, action=action, locator=locator))
            neighbors = adjacency.setdefault(source_id, [])
            if target_id not in neighbors:
                neighbors.append(target_id)
            adjacency.setdefault(target_id, [])

        async def observe() -> tuple[
            AppGraphNode, str, list[ElementCatalogEntry], list[tuple[str, str]]
        ]:
            await _wait_for_settle(page)
            current_url = page.url or origin_url
            canonical = _canonical_url(current_url)
            snapshot = await capture_accessibility(page)
            elements = await capture_element_catalog(page)
            title = await _safe_title(page)
            sig = state_signature(current_url, snapshot, elements)
            links = await _read_same_origin_links(page, origin_url, self.navigation_guard)
            for _label, link_url in links:
                register_discovered(link_url)
            register_discovered(canonical)
            if canonical not in visited_url_set:
                visited_url_set.add(canonical)
                visited_urls.append(canonical)

            state_key = (canonical, sig)
            node_id = _node_id_for_state(canonical, sig, node_ids_by_url, nodes_by_key)
            node = nodes_by_key.get(state_key)
            if node is None:
                node = AppGraphNode(
                    id=node_id,
                    url=canonical,
                    signature=sig,
                    title=title,
                    accessibility_snapshot=snapshot,
                    elements=elements,
                    authenticated=authenticated,
                    captured=True,
                )
                nodes_by_key[state_key] = node
                adjacency.setdefault(node.id, [])
            return node, title, elements, links

        current_node, title, elements, links = await observe()
        no_progress_streak = 0
        iterations = 0
        max_iterations = self.max_steps * 2

        while (
            self.steps_taken < self.max_steps
            and iterations < max_iterations
            and len(visited_url_set) <= self.max_pages
        ):
            iterations += 1
            if self.gateway is None:
                self._activate_fallback("no_gateway")
                break

            unexplored_urls = [u for u in discovered_urls if u not in visited_url_set]
            compact_obs, _ = render_compact(
                current_node.url, title, current_node.accessibility_snapshot, elements, max_tokens=1500,
            )
            prompt = build_explorer_prompt(
                start_url=origin_url,
                spec_summary=spec_summary,
                current_url=page.url or current_node.url,
                title=title,
                compact_observation=compact_obs,
                elements=elements,
                visited_urls=visited_urls,
                unexplored_urls=unexplored_urls,
                recent_actions=recent_actions,
                done_on_page=[f"{name}:{ref}" for name, ref in done_on_page.get(current_node.url, {})],
                step_index=self.steps_taken,
                max_steps=self.max_steps,
            )
            schema = explorer_action_schema(
                [item.id for item in elements],
                discovered_urls,
            )

            effective_tier: ModelTier = self.tier or getattr(
                getattr(self.gateway, "settings", None), "explorer_tier", "cheap",
            )
            from argus.safety.budget import (
                BudgetKillSwitch,
                CredentialLeakError,
                CredentialStore,
                get_run_budget,
                get_run_credentials,
            )

            run_budget = get_run_budget(self.run_id)
            cred_store = get_run_credentials(self.run_id) or CredentialStore.from_env()
            if cred_store.names():
                prompt = cred_store.redact(prompt)
            try:
                if run_budget is not None:
                    run_budget.check(phase="explore")
                    used = run_budget.snapshot()
                    if used["max_tokens"] and used["tokens_used"] >= used["max_tokens"] * MAX_TOKEN_SHARE:
                        # Leave the rest of the run enough to test and report what was found.
                        self._activate_fallback("token_share")
                        break
                decision = await self.gateway.generate(
                    tier=effective_tier,
                    run_id=self.run_id,
                    system=EXPLORER_SYSTEM_PROMPT,
                    prompt=prompt,
                    schema=schema,
                    max_tokens=600,
                )
            except (BudgetKillSwitch, CredentialLeakError):
                # Kill switch / credential violation stops exploration cleanly without fallback.
                break
            except (
                BudgetExceeded,
                MalformedModelResponse,
                ModelConfigurationError,
                OSError,
                TimeoutError,
                ValueError,
                TypeError,
                RuntimeError,
            ) as exc:
                logger.warning("LLM explorer decision failed (%s); falling back to crawler.", exc)
                self._activate_fallback(f"llm_error:{type(exc).__name__}")
                break

            action = str(decision.get("action", "")).strip()
            if action not in ALLOWED_EXPLORER_ACTIONS:
                no_progress_streak += 1
                if no_progress_streak >= self.no_progress_limit:
                    self._activate_fallback("invalid_action")
                    break
                continue

            if action == "done":
                if len(nodes_by_key) <= 1 and unexplored_urls:
                    self._activate_fallback("premature_done")
                break

            executed, step_progressed, safe_prev_url, action_locator = await self._execute_llm_step(
                page=page,
                origin_url=origin_url,
                guard=guard,
                current_node=current_node,
                elements=elements,
                discovered_url_set=discovered_url_set,
                decision=decision,
                tried_actions=tried_actions,
            )
            if not executed:
                no_progress_streak += 1
                recent_actions.append(f"rejected:{action}")
                if no_progress_streak >= self.no_progress_limit:
                    self._activate_fallback("no_progress")
                    break
                continue

            self.steps_taken += 1
            if run_budget is not None:
                try:
                    run_budget.record_step(phase="explore")
                except BudgetKillSwitch:
                    break
            if not self.navigation_guard(origin_url, page.url):
                await page.goto(safe_prev_url, wait_until="domcontentloaded", timeout=10000)

            next_node, title, elements_next, links = await observe()
            state_changed = next_node.id != current_node.id
            if next_node.id != current_node.id:
                chosen_el = next(
                    (item for item in elements if item.id == str(decision.get("element_id", ""))),
                    None,
                )
                record_edge(
                    current_node.id,
                    next_node.id,
                    _edge_action_for(action, chosen_el),
                    action_locator,
                )
            elements = elements_next
            target_ref = str(decision.get("element_id", "")).strip() or str(decision.get("target_url", "")).strip()
            recent_actions.append(f"{action}:{target_ref or action_locator or next_node.url}")

            done_here = done_on_page.setdefault(current_node.url, {})
            repeated = (action, target_ref) in done_here
            done_here[(action, target_ref)] = None
            reached_new_page = next_node.url != current_node.url and next_node.url not in done_on_page
            if reached_new_page or ((state_changed or step_progressed) and not repeated):
                no_progress_streak = 0
            else:
                no_progress_streak += 1

            current_node = next_node
            if no_progress_streak >= self.no_progress_limit:
                self._activate_fallback("no_progress")
                break

        if self.fallback_triggered and self.steps_taken < self.max_steps:
            await self._run_deterministic_fallback(
                page=page,
                origin_url=origin_url,
                current_node=current_node,
                elements=elements,
                links=links,
                visited_url_set=visited_url_set,
                discovered_urls=discovered_urls,
                tried_actions=tried_actions,
                observe=observe,
                record_edge=record_edge,
            )

        graph = AppGraph(
            adjacency=adjacency,
            nodes=list(nodes_by_key.values()),
            edges=edges,
        )
        from argus.coverage import compute_coverage, emit_coverage_update

        captured_elements = [
            element for node in graph.nodes if node.captured for element in node.elements
        ]
        coverage_report = compute_coverage(
            app_graph=graph,
            discovered_elements=captured_elements,
            spec=self.spec if isinstance(self.spec, Spec) else None,
            action_events=self.action_events,
            target_url=origin_url,
        )
        self.last_coverage = coverage_report
        if self.emit_coverage and (self.layout is not None or self.event_bus is not None):
            emit_coverage_update(
                coverage_report,
                run_id=self.run_id,
                event_bus=self.event_bus,
                layout=self.layout,
                agent="explorer",
                phase="explore",
            )
        if output_path is not None:
            dest = Path(output_path)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(graph.model_dump_json(indent=2) + "\n", encoding="utf-8")
        return graph

    def _resolve_action_guard(self, origin_url: str) -> ActionGuard:
        if self.action_guard is not None:
            return self.action_guard
        if self.layout is not None:
            guard = get_run_guard(self.run_id, target_url=origin_url)
            if guard.is_domain_allowed(origin_url):
                return guard
        return ActionGuard.for_target(origin_url, allow_destructive=self.allow_unsafe_controls)

    async def _install_navigation_guard(
        self,
        context: BrowserContext,
        origin_url: str,
        guard: ActionGuard,
    ) -> None:
        async def _same_origin_guard(route: Any) -> None:
            request = route.request
            try:
                is_top_nav = request.is_navigation_request() and request.frame.parent_frame is None
            except Exception:  # noqa: BLE001 - frame may detach mid-request
                is_top_nav = False
            if is_top_nav and not self.navigation_guard(origin_url, request.url):
                await route.abort("aborted")
                return
            await route.fallback()

        try:
            await install_navigation_guard(context, guard)
            await context.route("**/*", _same_origin_guard)
        except PlaywrightError:
            pass

    def _activate_fallback(self, reason: str) -> None:
        self.fallback_triggered = True
        self.fallback_reason = reason

    async def _execute_llm_step(
        self,
        *,
        page: Page,
        origin_url: str,
        guard: ActionGuard,
        current_node: AppGraphNode,
        elements: list[ElementCatalogEntry],
        discovered_url_set: set[str],
        decision: dict[str, Any],
        tried_actions: set[tuple[tuple[str, str], str, str]],
    ) -> tuple[bool, bool, str, str]:
        action = str(decision["action"])
        element_id = str(decision.get("element_id", "")).strip()
        target_url = str(decision.get("target_url", "")).strip()
        value = str(decision.get("value", ""))
        rationale = sanitize_rationale(
            decision.get("rationale"),
            fallback=f"Execute {action} during spec-guided exploration.",
        )
        safe_prev_url = page.url or origin_url
        state_key = (current_node.url, current_node.signature)
        target_key = target_url if action == "goto" else (element_id or action)
        action_key = (state_key, action, target_key)
        already_tried = action_key in tried_actions

        if action == "goto":
            resolved = urljoin(safe_prev_url, target_url)
            canonical = _canonical_url(resolved)
            if not target_url or not self.navigation_guard(origin_url, resolved):
                return False, False, safe_prev_url, ""
            if canonical not in discovered_url_set:
                return False, False, safe_prev_url, ""
            if not guard.check(ProposedAction("goto", locator=canonical, value=canonical), current_url=safe_prev_url).allowed:
                return False, False, safe_prev_url, canonical
            tried_actions.add(action_key)
            box = await _measure_action_box(page, None)
            self._emit_action_event(
                action="goto",
                locator=canonical,
                rationale=rationale,
                box=box,
                url=safe_prev_url,
                mode="llm",
            )
            try:
                await page.goto(canonical, wait_until="domcontentloaded", timeout=15000)
            except PlaywrightError:
                return False, False, safe_prev_url, canonical
            return True, not already_tried, safe_prev_url, canonical

        if action == "back":
            if not guard.check(ProposedAction("back", locator=""), current_url=safe_prev_url).allowed:
                return False, False, safe_prev_url, ""
            tried_actions.add(action_key)
            box = await _measure_action_box(page, None)
            self._emit_action_event(
                action="back",
                locator="",
                rationale=rationale,
                box=box,
                url=safe_prev_url,
                mode="llm",
            )
            try:
                await page.go_back(wait_until="domcontentloaded", timeout=10000)
            except PlaywrightError:
                return False, False, safe_prev_url, ""
            return True, not already_tried, safe_prev_url, "back"

        elements_by_id = {item.id: item for item in elements}
        element = elements_by_id.get(element_id)
        if element is None:
            return False, False, safe_prev_url, ""
        if not guard.check(
            ProposedAction(action=action, locator=element.semantic_locator, value=value or None),
            current_url=safe_prev_url,
        ).allowed:
            return False, False, safe_prev_url, element.semantic_locator
        if _is_unsafe_control(element, allow_unsafe=self.allow_unsafe_controls):
            logger.info("Blocked unsafe control during exploration: %s", element.name)
            return False, False, safe_prev_url, element.semantic_locator

        try:
            locator = resolve_semantic_locator(page, element.semantic_locator)
        except ValueError:
            return False, False, safe_prev_url, element.semantic_locator

        if action == "click":
            href = await _element_target_href(locator)
            if href and not self.navigation_guard(origin_url, href):
                logger.info("Blocked off-origin link click: %s", href)
                return False, False, safe_prev_url, element.semantic_locator

        if already_tried and action in {"click", "hover"}:
            return False, False, safe_prev_url, element.semantic_locator

        box = await _measure_action_box(page, locator)
        self._emit_action_event(
            action=action,
            locator=element.semantic_locator,
            rationale=rationale,
            box=box,
            url=safe_prev_url,
            mode="llm",
        )
        try:
            target = locator.first
            if action == "click":
                await target.click(timeout=5000)
                await _settle_after_trigger(page, safe_prev_url)
            elif action == "fill":
                from argus.safety.budget import CredentialStore, get_run_credentials

                cred_store = get_run_credentials(self.run_id) or CredentialStore.from_env()
                fill_value = cred_store.resolve_for_fill(value)
                await target.fill(fill_value, timeout=5000)
            elif action == "hover":
                await target.hover(timeout=5000)
            elif action == "press":
                await target.press(value or "Enter", timeout=5000)
                await _settle_after_trigger(page, safe_prev_url)
        except PlaywrightError:
            tried_actions.add(action_key)
            return False, False, safe_prev_url, element.semantic_locator

        tried_actions.add(action_key)
        progressed = (not already_tried) and action in {"fill", "press"}
        return True, progressed, safe_prev_url, element.semantic_locator

    async def _run_deterministic_fallback(
        self,
        *,
        page: Page,
        origin_url: str,
        current_node: AppGraphNode,
        elements: list[ElementCatalogEntry],
        links: list[tuple[str, str]],
        visited_url_set: set[str],
        discovered_urls: list[str],
        tried_actions: set[tuple[tuple[str, str], str, str]],
        observe: Callable[[], Awaitable[tuple[AppGraphNode, str, list[ElementCatalogEntry], list[tuple[str, str]]]]],
        record_edge: Callable[[str, str, str, str], None],
    ) -> None:
        queue: deque[str] = deque(u for u in discovered_urls if u not in visited_url_set)
        node = current_node
        page_elements = elements
        page_links = links

        while self.steps_taken < self.max_steps and len(visited_url_set) < self.max_pages:
            next_url = self._pop_next_unvisited(queue, visited_url_set, origin_url)
            if next_url is not None:
                prev_url = page.url or origin_url
                locator_hint, locator = self._matching_link_locator(
                    page, page_elements, page_links, next_url,
                )
                box = await _measure_action_box(page, locator)
                self._emit_action_event(
                    action="click" if locator is not None else "goto",
                    locator=locator_hint or next_url,
                    rationale=sanitize_rationale(
                        f"Fallback crawler: navigate to unexplored route {next_url}.",
                    ),
                    box=box,
                    url=prev_url,
                    mode="crawler_fallback",
                )
                try:
                    if locator is not None:
                        await locator.first.click(timeout=5000)
                        await _settle_after_trigger(page, prev_url)
                    else:
                        await page.goto(next_url, wait_until="domcontentloaded", timeout=15000)
                except PlaywrightError:
                    try:
                        await page.goto(next_url, wait_until="domcontentloaded", timeout=15000)
                    except PlaywrightError:
                        self.steps_taken += 1
                        continue
                self.steps_taken += 1
                if not self.navigation_guard(origin_url, page.url):
                    await page.goto(prev_url, wait_until="domcontentloaded", timeout=10000)
                    continue
                next_node, _title, page_elements, page_links = await observe()
                record_edge(node.id, next_node.id, "link", next_url)
                node = next_node
                for _label, link_url in page_links:
                    if link_url not in visited_url_set and link_url not in queue:
                        queue.append(link_url)
                continue

            button = self._next_safe_navigation_control(
                node, page_elements, tried_actions,
            )
            if button is None:
                break

            state_key = (node.url, node.signature)
            tried_actions.add((state_key, "click", button.id))
            try:
                locator = resolve_semantic_locator(page, button.semantic_locator)
            except ValueError:
                continue
            href = await _element_target_href(locator)
            if href and not self.navigation_guard(origin_url, href):
                continue
            if href and button.role == "link" and _canonical_url(href) in visited_url_set:
                continue
            prev_url = page.url or origin_url
            box = await _measure_action_box(page, locator)
            self._emit_action_event(
                action="click",
                locator=button.semantic_locator,
                rationale=sanitize_rationale(
                    f"Fallback crawler: explore {button.role} {button.name!r}.",
                ),
                box=box,
                url=prev_url,
                mode="crawler_fallback",
            )
            try:
                await locator.first.click(timeout=5000)
                await _settle_after_trigger(page, prev_url)
            except PlaywrightError:
                self.steps_taken += 1
                continue
            self.steps_taken += 1
            from argus.safety.budget import BudgetKillSwitch, get_run_budget

            fallback_budget = get_run_budget(self.run_id)
            if fallback_budget is not None:
                try:
                    fallback_budget.record_step(phase="explore")
                except BudgetKillSwitch:
                    break
            if not self.navigation_guard(origin_url, page.url):
                await page.goto(prev_url, wait_until="domcontentloaded", timeout=10000)
                continue
            next_node, _title, page_elements, page_links = await observe()
            if next_node.id != node.id:
                record_edge(
                    node.id,
                    next_node.id,
                    _edge_action_for("click", button),
                    button.semantic_locator,
                )
                node = next_node
            for _label, link_url in page_links:
                if link_url not in visited_url_set and link_url not in queue:
                    queue.append(link_url)

    def _pop_next_unvisited(
        self,
        queue: deque[str],
        visited_url_set: set[str],
        origin_url: str,
    ) -> str | None:
        while queue:
            candidate = queue.popleft()
            if candidate in visited_url_set:
                continue
            if not self.navigation_guard(origin_url, candidate):
                continue
            return candidate
        return None

    def _matching_link_locator(
        self,
        page: Page,
        elements: list[ElementCatalogEntry],
        links: list[tuple[str, str]],
        target_url: str,
    ) -> tuple[str, Any | None]:
        matching_labels = {label.strip() for label, href in links if href == target_url and label.strip()}
        for element in elements:
            if element.role == "link" and element.visible and element.name.strip() in matching_labels:
                if _is_unsafe_control(element, allow_unsafe=self.allow_unsafe_controls, fallback_mode=True):
                    continue
                try:
                    return element.semantic_locator, resolve_semantic_locator(page, element.semantic_locator)
                except ValueError:
                    continue
        return "", None

    def _next_safe_navigation_control(
        self,
        node: AppGraphNode,
        elements: list[ElementCatalogEntry],
        tried_actions: set[tuple[tuple[str, str], str, str]],
    ) -> ElementCatalogEntry | None:
        state_key = (node.url, node.signature)
        for element in elements:
            if not element.visible:
                continue
            if element.role not in _INTERACTIVE_CLICK_ROLES:
                continue
            if (state_key, "click", element.id) in tried_actions:
                continue
            if _is_unsafe_control(element, allow_unsafe=self.allow_unsafe_controls, fallback_mode=True):
                continue
            if element.role == "button" and not _NAVIGATION_BUTTON.search(element.name):
                continue
            return element
        return None

    def _emit_action_event(
        self,
        *,
        action: str,
        locator: str,
        rationale: str,
        box: dict[str, float],
        url: str,
        mode: str,
    ) -> None:
        payload: dict[str, Any] = {
            "action": action,
            "locator": locator,
            "rationale": sanitize_rationale(rationale),
            "x": box["x"],
            "y": box["y"],
            "width": box["width"],
            "height": box["height"],
            "viewport_width": box["viewport_width"],
            "viewport_height": box["viewport_height"],
            "url": url,
            "step_index": self.steps_taken,
            "mode": mode,
        }
        self.action_events.append(payload)
        event = RunEvent(
            id=uuid4().hex,
            run_id=self.run_id,
            agent="explorer",
            correlation_id=self.run_id,
            type="action",
            payload=payload,
        )
        if self.layout is not None:
            self.layout.append_event(event)
        if self.event_bus is not None:
            self.event_bus.emit(event)
        if self.on_action is not None:
            self.on_action(payload)


async def explore_app(
    start_url: str,
    output_path: str | Path | None = None,
    *,
    gateway: ModelGateway | None = None,
    spec: Spec | str | None = None,
    run_id: str = "explore-run",
    layout: RunArtifactLayout | None = None,
    on_action: Callable[[dict[str, Any]], None] | None = None,
    on_screencast_frame: Callable[[dict[str, Any]], None] | None = None,
    navigation_guard: Callable[[str, str], bool] | None = None,
    max_pages: int = 50,
    max_steps: int = DEFAULT_MAX_STEPS,
    tier: ModelTier | None = None,
    emit_coverage: bool = True,
) -> AppGraph:
    """Convenience entry point to run LLM-guided exploration against a URL."""
    explorer = GuidedExplorer(
        gateway=gateway,
        spec=spec,
        run_id=run_id,
        layout=layout,
        on_action=on_action,
        on_screencast_frame=on_screencast_frame,
        navigation_guard=navigation_guard,
        max_pages=max_pages,
        max_steps=max_steps,
        tier=tier,
        emit_coverage=emit_coverage,
    )
    return await explorer.explore(start_url, output_path=output_path)


def explore_app_sync(
    start_url: str,
    output_path: str | Path | None = None,
    **kwargs: Any,
) -> AppGraph:
    """Synchronous wrapper around ``explore_app``."""
    return asyncio.run(explore_app(start_url, output_path=output_path, **kwargs))


__all__ = [
    "ALLOWED_EXPLORER_ACTIONS",
    "DEFAULT_MAX_STEPS",
    "DEFAULT_NO_PROGRESS_LIMIT",
    "EXPLORER_SYSTEM_PROMPT",
    "PAGE_CONTENT_END",
    "PAGE_CONTENT_START",
    "GuidedExplorer",
    "build_explorer_prompt",
    "explore",
    "explore_app",
    "explore_app_sync",
    "explorer_action_schema",
    "quote_untrusted_page_data",
    "sanitize_rationale",
    "summarize_spec_priorities",
]
