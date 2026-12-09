"""Invariant oracles (B-06): rules that hold for any app, with no spec needed.

They read the JSON bodies of successful API calls (captured by the evidence
recorder) and check consistency *between* responses:

* ``duplicate-ids``: ids in one list are unique,
* ``pagination-duplicates``: an item never appears on two pages of the same list,
* ``total-mismatch``: a paged response's ``total`` agrees with the items it returns,
* ``round-trip``: what a create/update returned is what a later read shows,
* ``cross-view``: numeric and status fields agree between a list item and its detail view,
* ``line-item-sum``: a ``total`` equals the sum of its ``price * qty`` lines.

Each rule is guarded against false positives. A rule fires only when it can tell
the data should be identical, e.g. no mutation happened between two reads, the
read is unfiltered, and the list is not truncated by paging.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from typing import Any

from argus_contracts.models import Finding, NetworkEvent

from .common import Execution, is_ignored_resource, make_finding
from .signals import (
    MUTATING_METHODS,
    collections,
    entity,
    envelope,
    identity,
    is_api_event,
    parse_json,
    query_params,
    request_failed,
    url_path,
)

_PAGING_KEYS = frozenset({"page", "limit", "offset", "per_page", "page_size", "pagesize", "size"})
# Ordering parameters change the order of a list, never which items are in it.
_SORT_KEYS = frozenset({"sort", "sort_by", "sortby", "order", "order_by", "orderby", "dir", "direction"})
_TOTAL_KEYS = ("total", "count", "totalCount", "total_count")
_PAGING_FIELDS = ("page", "pages", "per_page", "page_size", "limit", "offset", "total_pages")
_VOLATILE = re.compile(r"(time|date|updated|created|_at$|seq|version|etag)", re.IGNORECASE)
_EXTRA_CHARGES = re.compile(r"discount|tax|shipping|fee|coupon|promo|tip", re.IGNORECASE)


@dataclass(frozen=True)
class _Exchange:
    """One successful JSON API call: where it sits in the journey, and what it returned."""

    index: int
    event: NetworkEvent
    payload: Any

    @property
    def method(self) -> str:
        return self.event.method.upper()

    @property
    def path(self) -> str:
        return url_path(self.event.url).rstrip("/") or "/"

    @property
    def label(self) -> str:
        return f"{self.method} {self.path}"


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _total(exchange: _Exchange) -> int | None:
    env = envelope(exchange.payload)
    return next((env[key] for key in _TOTAL_KEYS if isinstance(env.get(key), int)), None)


def _is_plain_read(exchange: _Exchange) -> bool:
    """An unfiltered first-page read: its content must reflect everything created so far."""
    params = query_params(exchange.event.url)
    return set(params) <= _PAGING_KEYS | _SORT_KEYS and params.get("page", "1") == "1"


def _truncated(items: list[dict[str, Any]], env: dict[str, Any]) -> bool:
    pages = env.get("pages", env.get("total_pages"))
    limit = env.get("limit", env.get("per_page", env.get("page_size")))
    total = next((env[key] for key in _TOTAL_KEYS if isinstance(env.get(key), int)), None)
    return bool(
        (isinstance(pages, int) and pages > 1)
        or (isinstance(limit, int) and len(items) >= limit)
        or (total is not None and total > len(items))
    )


# Short state labels ("Open", "Shipped") that a list and a detail view both show verbatim.
_STATE_KEYS = frozenset({"status", "state", "stage"})


def _numeric_mismatch(first: dict[str, Any], second: dict[str, Any]) -> tuple[str, Any, Any] | None:
    for key in first.keys() & second.keys():
        if _VOLATILE.search(key):
            continue
        a, b = first[key], second[key]
        if _is_number(a) and _is_number(b) and a != b:
            return key, a, b
        if (key.casefold() in _STATE_KEYS and isinstance(a, str) and isinstance(b, str)
                and a.strip().casefold() != b.strip().casefold()):
            return key, repr(a), repr(b)
    return None


class InvariantOracle:
    """Cross-response consistency findings. See the module docstring."""

    oracle_id = "invariant"

    def evaluate(self, execution: Execution) -> list[Finding]:
        evidence = execution.result.evidence
        exchanges: list[_Exchange] = []
        for index, event in enumerate(evidence.network):
            if (not is_api_event(event) or is_ignored_resource(event.url)
                    or event.status is None or not 200 <= event.status < 300):
                continue
            payload = parse_json(event.response_body)
            if payload is not None:
                exchanges.append(_Exchange(index, event, payload))
        if not exchanges:
            return []
        # Positions of mutations that succeeded: between two reads they may legitimately change data.
        mutations = [index for index, event in enumerate(evidence.network)
                     if event.method.upper() in MUTATING_METHODS and is_api_event(event)
                     and not request_failed(event)]
        findings: list[Finding] = []
        for check in (self._duplicate_ids, self._pagination_duplicates, self._totals,
                      self._round_trip, self._cross_view, self._line_item_sums):
            findings.extend(check(execution, exchanges, mutations))
        return findings

    def _finding(self, execution: Execution, exchange: _Exchange, signal: str, expected: str,
                 actual: str, confidence: float = 0.85) -> Finding:
        return make_finding(
            execution, oracle_id=self.oracle_id,
            normalized_signal=f"{signal} {exchange.method} {exchange.path}",
            step_index=exchange.event.step_index, expected=expected, actual=actual,
            affected_path=exchange.path, confidence=confidence,
        )

    # --------------------------------------------------------------- unique ids

    def _duplicate_ids(self, execution: Execution, exchanges: list[_Exchange], _mutations: list[int]) -> list[Finding]:
        findings: list[Finding] = []
        for exchange in exchanges:
            for _key, items in collections(exchange.payload):
                counts = Counter(ident for ident in map(identity, items) if ident)
                repeated = next(((ident, n) for ident, n in counts.items() if n > 1), None)
                if repeated:
                    findings.append(self._finding(
                        execution, exchange, "duplicate-ids",
                        "Ids within a list must be unique.",
                        f"{exchange.label} returned the {repeated[0][0]} {repeated[0][1]!r} {repeated[1]} times in one list.",
                    ))
        return findings

    # -------------------------------------------------------------- pagination

    def _pagination_duplicates(self, execution: Execution, exchanges: list[_Exchange],
                               mutations: list[int]) -> list[Finding]:
        groups: dict[tuple[str, tuple], list[tuple[int, _Exchange, set]]] = defaultdict(list)
        for exchange in exchanges:
            if exchange.method != "GET":
                continue
            params = query_params(exchange.event.url)
            raw_page = params.get("page") or envelope(exchange.payload).get("page")
            page = int(raw_page) if str(raw_page).isdigit() else None
            lists = list(collections(exchange.payload))
            if page is None or len(lists) != 1:
                continue
            ids = {ident for ident in map(identity, lists[0][1]) if ident}
            filters = tuple(sorted((k, v) for k, v in params.items() if k not in _PAGING_KEYS))
            groups[(exchange.path, filters)].append((page, exchange, ids))

        findings: list[Finding] = []
        for rows in groups.values():
            reported: set[tuple[int, int]] = set()
            for i, (page_a, first, ids_a) in enumerate(rows):
                for page_b, second, ids_b in rows[i + 1:]:
                    pair = (min(page_a, page_b), max(page_a, page_b))
                    if page_a == page_b or pair in reported:
                        continue
                    # Data legitimately shifts between pages when something was created in between,
                    # by us or by another client. Equal totals prove no row was added or removed.
                    if any(first.index < m < second.index for m in mutations):
                        continue
                    if _total(first) is None or _total(first) != _total(second):
                        continue
                    shared = ids_a & ids_b
                    if shared:
                        reported.add(pair)
                        item = min(shared, key=str)
                        findings.append(self._finding(
                            execution, second, "pagination-duplicates",
                            "An item must appear on only one page of a list.",
                            f"The {item[0]} {item[1]!r} appears on both page {pair[0]} and page {pair[1]} "
                            f"of {second.label}.",
                        ))
        return findings

    # ------------------------------------------------------------------ totals

    def _totals(self, execution: Execution, exchanges: list[_Exchange], _mutations: list[int]) -> list[Finding]:
        findings: list[Finding] = []
        for exchange in exchanges:
            if exchange.method != "GET":
                continue
            env = envelope(exchange.payload)
            total = _total(exchange)
            lists = list(collections(exchange.payload))
            # Only a real paging envelope makes "total" mean "number of items".
            if total is None or len(lists) != 1 or not any(field in env for field in _PAGING_FIELDS):
                continue
            items = lists[0][1]
            pages = env.get("pages", env.get("total_pages"))
            limit = env.get("limit", env.get("per_page", env.get("page_size")))
            single_page = (isinstance(pages, int) and pages <= 1) or (
                pages is None and isinstance(limit, int) and total <= limit)
            if len(items) > total or (single_page and len(items) != total):
                findings.append(self._finding(
                    execution, exchange, "total-mismatch",
                    "A list's reported total must agree with the items it returns.",
                    f"{exchange.label} reports a total of {total} but returned {len(items)} items"
                    f"{' on its only page' if single_page else ''}.",
                ))
        return findings

    # -------------------------------------------------------------- round trip

    def _round_trip(self, execution: Execution, exchanges: list[_Exchange], _mutations: list[int]) -> list[Finding]:
        findings: list[Finding] = []
        judged_reads: set[int] = set()  # one verdict per read, however many writes preceded it
        for write in exchanges:
            if write.method not in {"POST", "PUT", "PATCH"}:
                continue
            created = entity(write.payload)
            ident = identity(created) if created else None
            if not ident:
                continue
            collection = write.path if write.method == "POST" else (write.path.rsplit("/", 1)[0] or "/")
            reads = [ex for ex in exchanges if ex.method == "GET" and ex.path == collection and _is_plain_read(ex)]
            after = [ex for ex in reads if ex.index > write.index]
            lists = list(collections(after[-1].payload)) if after else []
            if not after or len(lists) != 1:
                continue
            latest, items = after[-1], lists[0][1]
            if latest.index in judged_reads:
                continue
            if write.method == "POST":
                finding = self._check_created(execution, write, latest, items, ident,
                                              [ex for ex in reads if ex.index < write.index], exchanges)
            else:
                finding = self._check_updated(execution, write, latest, items, ident)
            if finding:
                judged_reads.add(latest.index)
                findings.append(finding)
        return findings

    def _check_created(self, execution: Execution, write: _Exchange, latest: _Exchange,
                       items: list[dict[str, Any]], ident: tuple[str, Any], before: list[_Exchange],
                       exchanges: list[_Exchange]) -> Finding | None:
        # (a) Counting: after our own create(s) the total must have risen. Only "did not rise
        # at all" is flagged: other clients (parallel tests share a backend) may add rows
        # too, so a bigger rise than our own creates is normal.
        if before:
            baseline = before[-1]
            t0, t1 = _total(baseline), _total(latest)
            between = [ex for ex in exchanges if baseline.index < ex.index < latest.index
                       and ex.method in MUTATING_METHODS]
            only_creates = all(ex.method == "POST" and ex.path == write.path for ex in between)
            if t0 is not None and t1 is not None and only_creates and t1 <= t0:
                return self._finding(
                    execution, latest, "round-trip",
                    "After a successful create, the next read of the list must include the new item.",
                    f"{write.label} created {ident[0]} {ident[1]!r} but {latest.label} still reports "
                    f"a total of {t1} (it was {t0} before): the list is stale.",
                )
        # (b) Presence: only when the list shows every item (not truncated by paging).
        if not _truncated(items, envelope(latest.payload)) and ident not in {identity(i) for i in items}:
            return self._finding(
                execution, latest, "round-trip",
                "After a successful create, the next read of the list must include the new item.",
                f"{write.label} created {ident[0]} {ident[1]!r} but a later {latest.label} does not contain it.",
            )
        return None

    def _check_updated(self, execution: Execution, write: _Exchange, latest: _Exchange,
                       items: list[dict[str, Any]], ident: tuple[str, Any]) -> Finding | None:
        sent = parse_json(write.event.request_body)
        item = next((i for i in items if identity(i) == ident), None)
        if not isinstance(sent, dict) or item is None:
            return None
        for key, value in sent.items():
            if isinstance(value, (str, int, float)) and not isinstance(value, bool) and key in item \
                    and item[key] != value:
                return self._finding(
                    execution, latest, "round-trip",
                    "After a successful update, a later read must show the new values.",
                    f"{write.label} saved {key}={value!r} but a later {latest.label} still shows {item[key]!r}.",
                )
        return None

    # --------------------------------------------------------------- cross view

    def _cross_view(self, execution: Execution, exchanges: list[_Exchange], mutations: list[int]) -> list[Finding]:
        reads = [ex for ex in exchanges if ex.method == "GET"]
        listed: dict[tuple[str, Any], list[tuple[_Exchange, dict[str, Any]]]] = defaultdict(list)
        for read in reads:
            for _key, items in collections(read.payload):
                for item in items:
                    if ident := identity(item):
                        listed[ident].append((read, item))
        findings: list[Finding] = []
        for detail in reads:
            single = entity(detail.payload)
            ident = identity(single) if single else None
            if not ident:
                continue
            for read, item in listed.get(ident, []):
                low, high = sorted((read.index, detail.index))
                if read.index == detail.index or any(low < m < high for m in mutations):
                    continue
                mismatch = _numeric_mismatch(item, single)
                if mismatch:
                    key, a, b = mismatch
                    findings.append(self._finding(
                        execution, detail, "cross-view",
                        "The same item must show the same numbers and status in a list and in its detail view.",
                        f"{key} is {a} in {read.label} but {b} in {detail.label} for {ident[0]} {ident[1]!r}, "
                        "with nothing changed in between.",
                    ))
                    break
        return findings

    # ---------------------------------------------------------- line-item sums

    def _line_item_sums(self, execution: Execution, exchanges: list[_Exchange],
                        _mutations: list[int]) -> list[Finding]:
        findings: list[Finding] = []
        for exchange in exchanges:
            payload = exchange.payload
            if not isinstance(payload, dict) or any(_EXTRA_CHARGES.search(key) for key in payload):
                continue
            total_key = next((k for k in ("total", "subtotal") if _is_number(payload.get(k))), None)
            if total_key is None:
                continue
            for _key, items in collections(payload):
                lines = [(item.get("price"), item.get("qty", item.get("quantity"))) for item in items]
                if not lines or not all(_is_number(p) and _is_number(q) for p, q in lines):
                    continue
                expected_total = round(sum(p * q for p, q in lines), 2)
                if abs(payload[total_key] - expected_total) > 0.01:
                    findings.append(self._finding(
                        execution, exchange, "line-item-sum",
                        "A total must equal the sum of its line items (price x quantity).",
                        f"{exchange.label} reports a {total_key} of {payload[total_key]} but its line items "
                        f"add up to {expected_total}.",
                    ))
        return findings
