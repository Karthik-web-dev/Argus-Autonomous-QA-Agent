"""Deterministic plugin-based edge-case generation."""

from __future__ import annotations

import importlib
import json
import pkgutil
import re
from collections.abc import Sequence
from pathlib import Path

from argus_contracts.models import ElementCatalogEntry, Spec, Step, TestCase

from . import checks
from .checks.common import Check


def registered_checks() -> tuple[Check, ...]:
    """Load each check module once in stable order and reject duplicate IDs."""
    loaded: list[Check] = []
    for module_info in sorted(pkgutil.iter_modules(checks.__path__), key=lambda item: item.name):
        if module_info.name.startswith("_") or module_info.name == "common":
            continue
        module = importlib.import_module(f"{checks.__name__}.{module_info.name}")
        check = getattr(module, "CHECK", None)
        if not isinstance(check, Check):
            raise TypeError(f"{module.__name__} must export a Check as CHECK")
        loaded.append(check)
    ids = [check.id for check in loaded]
    if len(ids) != len(set(ids)):
        raise ValueError("playbook check IDs must be unique")
    return tuple(loaded)


def _fixture_catalog() -> list[ElementCatalogEntry]:
    import json

    path = Path(__file__).resolve().parents[5] / "fixtures" / "element_catalog.json"
    rows = json.loads(path.read_text(encoding="utf-8"))
    return [ElementCatalogEntry.model_validate(row) for row in rows]


def generate(spec: Spec, elements: Sequence[ElementCatalogEntry] | None = None) -> list[TestCase]:
    """Generate schema-valid cases for checks applicable to the element catalog.

    ``elements`` should be the current Explorer catalog. It defaults to the
    checked-in Conduit catalog to support offline use and reproducible demos.
    """
    catalog = list(elements) if elements is not None else _fixture_catalog()
    generated: list[TestCase] = []
    for check in registered_checks():
        if not check.condition(catalog):
            continue
        for target in check.targets(catalog):
            generated.append(check.build(catalog, target))
    generated.extend(threshold_cases(spec, catalog))
    return generated


THRESHOLD_CHECK = "spec-threshold-message"
# "a 'Free shipping unlocked!' banner ... once it is over $50": a quoted message promised
# once an amount passes a threshold. Both orders of message and threshold are accepted.
_AMOUNT = r"(?:over|above|more than|exceeds?|greater than|at least)\s+[$€£]\s?(\d+(?:[.,]\d+)?)"
_QUOTE = r"['\"“‘]([^'\"”’]{4,80})['\"”’]"
_THRESHOLD_CLAIMS = (re.compile(_QUOTE + r"[^.;]{0,120}?" + _AMOUNT, re.IGNORECASE),
                     re.compile(_AMOUNT + r"[^.;]{0,120}?" + _QUOTE, re.IGNORECASE))


def threshold_claims(text: str) -> list[tuple[float, str]]:
    """(threshold, promised message) pairs stated in the description or its claims."""
    found: dict[str, float] = {}
    for index, pattern in enumerate(_THRESHOLD_CLAIMS):
        for match in pattern.finditer(text):
            message, amount = (match.group(1), match.group(2)) if index == 0 else (match.group(2), match.group(1))
            found.setdefault(message.strip(), float(amount.replace(",", ".")))
    return [(amount, message) for message, amount in found.items()]


def threshold_cases(spec: Spec | None, elements: Sequence[ElementCatalogEntry]) -> list[TestCase]:
    """Add items until the shown total passes a promised threshold, then expect the message.

    Model-written journeys often stop below the threshold (one jar of honey is not $50),
    so a claim like "free shipping over $50" was never really exercised."""
    if spec is None:
        return []
    from .checks.common import _ADD_BUTTON

    adders = [element for element in elements if element.visible and element.enabled
              and element.role.casefold() == "button" and _ADD_BUTTON.search(element.name)]
    if not adders:
        return []
    text = " ".join([spec.description, *(claim.statement for claim in spec.claims)])
    cases = []
    for amount, message in threshold_claims(text):
        target = adders[0]
        cases.append(TestCase(
            id=f"playbook-{THRESHOLD_CHECK}-element-{target.id}-{len(cases)}",
            journey="Promised message once a total passes a threshold",
            description=f"Add items until the total is over {amount:g}, then expect {message!r}.",
            steps=[Step(action="assert_threshold_message", locator=target.semantic_locator,
                        value=json.dumps({"over": amount, "text": message,
                                              "more": list(dict.fromkeys(other.semantic_locator for other in adders[1:8]
                                                                     if other.semantic_locator != target.semantic_locator))}))],
            expected=f"{message!r} is shown once the total is over {amount:g}.",
            category="edge_case",
            source="playbook",
        ))
    return cases


class HeuristicPlaybookGenerator:
    """Component-registry adapter for the deterministic check catalog."""

    def generate(
        self, spec: Spec, elements: Sequence[ElementCatalogEntry] | None = None
    ) -> list[TestCase]:
        return generate(spec, elements)
