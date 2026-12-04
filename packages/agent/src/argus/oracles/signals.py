"""Evidence readers shared by the correlation and invariant oracles.

They turn raw evidence (network events, per-step accessibility snapshots, JSON
bodies) into the few facts the oracles reason about. Everything here is
conservative: when a fact cannot be established, the helper says so (returns
``None``) and the oracle stays silent rather than guess.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from argus_contracts.models import Evidence, NetworkEvent

MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
# Steps a person performs; network activity during them counts as user-triggered.
USER_ACTIONS = frozenset({"click", "double_click", "fill", "type_text", "press", "assert_keyboard_submit"})
ID_KEYS = ("id", "slug", "uuid", "_id", "key")

_SUCCESS = re.compile(
    r"\b(success(?:ful(?:ly)?)?|created|saved|placed|submitted|published|sent|thank you|confirmed|"
    r"confirmation|completed|signed in|welcome back|on its way)\b",
    re.IGNORECASE,
)
_ERROR = re.compile(
    r"\b(error|errors|failed|failure|couldn'?t|could not|can'?t|cannot|unable|invalid|something went wrong|"
    r"try again|not recognised|not recognized|denied|unauthori[sz]ed|forbidden|not found|rejected|"
    r"unavailable|timed out)\b",
    re.IGNORECASE,
)
_BODY_FAILURE_KEYS = ("error", "errors", "exception", "fault")
_NOISE_PREFIX = re.compile(r"^[\s\-]+")


def is_api_event(event: NetworkEvent) -> bool:
    """XHR/fetch calls; for older evidence without a resource type, API-looking requests."""
    if event.resource_type is not None:
        return event.resource_type in {"xhr", "fetch"}
    return event.method.upper() in MUTATING_METHODS or "/api/" in urlsplit(event.url).path


def request_failed(event: NetworkEvent) -> bool:
    """True for an error status, a network failure, or a request that never got a response."""
    return event.failed or (event.status is not None and event.status >= 400)


def parse_json(body: str | None) -> Any | None:
    """Parse a captured body; truncated or non-JSON bodies yield ``None``."""
    if not body:
        return None
    try:
        return json.loads(body)
    except (json.JSONDecodeError, ValueError):
        return None


def body_reports_failure(payload: Any) -> bool:
    """True when a 2xx JSON body itself says the operation failed (e.g. ``valid: false``)."""
    if not isinstance(payload, dict):
        return False
    if any(payload.get(key) for key in _BODY_FAILURE_KEYS):
        return True
    return any(payload.get(key) is False for key in ("ok", "success", "valid", "succeeded"))


def query_params(url: str) -> dict[str, str]:
    """Non-empty query parameters (empty values carry no filter, so they are dropped)."""
    return {key: value for key, value in parse_qsl(urlsplit(url).query, keep_blank_values=True) if value != ""}


def url_path(url: str) -> str:
    return urlsplit(url).path or "/"


# ------------------------------------------------------------------------ UI state


def _normalize_line(line: str) -> str:
    return _NOISE_PREFIX.sub("", line).strip().casefold()


def _snapshots(evidence: Evidence) -> dict[int, str]:
    return {item.step_index: item.dom_snapshot for item in evidence.step_evidence if item.dom_snapshot}


def new_ui_lines(evidence: Evidence, step_index: int, window: int = 3) -> list[str] | None:
    """Lines that appeared on screen after ``step_index`` (looking ``window`` steps ahead).

    Compared with the snapshot taken after the previous step. Returns ``None`` when
    there is no earlier snapshot, because then nothing can be proved about what
    changed (and "nothing changed" claims would be guesses).
    """
    snapshots = _snapshots(evidence)
    before = snapshots.get(step_index - 1)
    if before is None or step_index not in snapshots:
        return None
    baseline = {_normalize_line(line) for line in before.splitlines() if line.strip()}
    fresh: list[str] = []
    seen: set[str] = set()
    for index in range(step_index, step_index + window):
        for line in (snapshots.get(index) or "").splitlines():
            normalized = _normalize_line(line)
            if normalized and normalized not in baseline and normalized not in seen:
                seen.add(normalized)
                fresh.append(_NOISE_PREFIX.sub("", line).strip())  # keep the original wording
    return fresh


def ui_feedback(lines: list[str]) -> tuple[str | None, str | None]:
    """The first success-sounding and error-sounding line among new UI lines."""
    success = next((line for line in lines if _SUCCESS.search(line) and not _ERROR.search(line)), None)
    error = next((line for line in lines if _ERROR.search(line)), None)
    return success, error


def final_ui_text(evidence: Evidence) -> str:
    snapshots = _snapshots(evidence)
    return snapshots[max(snapshots)] if snapshots else (evidence.dom_snapshot_after or "")


# ------------------------------------------------------------------------ JSON data


def identity(item: Any) -> tuple[str, Any] | None:
    """``(key, value)`` identifying a JSON object, or ``None`` when it has no id."""
    if not isinstance(item, dict):
        return None
    for key in ID_KEYS:
        value = item.get(key)
        if isinstance(value, (str, int)) and not isinstance(value, bool) and value != "":
            return key, value
    return None


def collections(payload: Any) -> Iterator[tuple[str, list[dict[str, Any]]]]:
    """Every list of objects in a response: ``("", items)`` for a bare list, else by key."""
    if isinstance(payload, list):
        if all(isinstance(item, dict) for item in payload):
            yield "", payload
    elif isinstance(payload, dict):
        for key, value in payload.items():
            if isinstance(value, list) and all(isinstance(item, dict) for item in value):
                yield key, value


def envelope(payload: Any) -> dict[str, Any]:
    """Scalar siblings of the lists in a response (``page``, ``pages``, ``total`` ...)."""
    if not isinstance(payload, dict):
        return {}
    return {key: value for key, value in payload.items()
            if isinstance(value, (int, float, str)) and not isinstance(value, bool)}


def entity(payload: Any) -> dict[str, Any] | None:
    """The single object a create/update response returns (top level or one level down)."""
    if identity(payload):
        return payload
    if isinstance(payload, dict):
        candidates = [value for value in payload.values() if identity(value)]
        if len(candidates) == 1:
            return candidates[0]
    return None


def strings(payload: Any, *, minimum: int = 4) -> set[str]:
    """All string values in a JSON document, as markers for 'which response is on screen'."""
    found: set[str] = set()
    stack = [payload]
    while stack:
        current = stack.pop()
        if isinstance(current, dict):
            stack.extend(current.values())
        elif isinstance(current, list):
            stack.extend(current)
        elif isinstance(current, str) and len(current.strip()) >= minimum:
            found.add(current.strip())
    return found
