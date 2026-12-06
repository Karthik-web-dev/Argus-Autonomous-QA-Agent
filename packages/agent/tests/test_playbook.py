from __future__ import annotations

import json
from pathlib import Path

from argus.spec.playbook import generate, registered_checks
from argus_contracts.models import ElementCatalogEntry
from argus_contracts.models import Spec as ProductSpec
from argus_contracts.models import TestCase as ContractTestCase

ROOT = Path(__file__).resolve().parents[3]
FIXTURES = ROOT / "fixtures"


def test_playbook_emits_over_forty_schema_valid_cases_from_catalog():
    spec = ProductSpec.model_validate(json.loads((FIXTURES / "spec.json").read_text(encoding="utf-8")))
    elements = [
        ElementCatalogEntry.model_validate(item)
        for item in json.loads((FIXTURES / "element_catalog.json").read_text(encoding="utf-8"))
    ]

    cases = generate(spec, elements)

    assert len(cases) >= 40
    assert len({case.id for case in cases}) == len(cases)
    assert all(ContractTestCase.model_validate(case.model_dump()) == case for case in cases)


def test_every_check_is_a_documented_plugin_with_a_unique_id():
    checks = registered_checks()
    documentation = (ROOT / "docs" / "playbook.md").read_text(encoding="utf-8")

    ids = [check.id for check in checks]
    assert len(checks) >= 40
    assert len(ids) == len(set(ids))
    assert all(f"`{check_id}`" in documentation for check_id in ids)


def test_check_targets_take_one_field_per_form_before_a_second():
    """With a per-check cap of two, a separate search box must not lose both slots to one big form."""
    from argus_contracts.models import ElementCatalogEntry

    from argus.spec.checks.security_reflected_xss import CHECK

    def field(name: str, role: str, form: str) -> ElementCatalogEntry:
        return ElementCatalogEntry(id=name, role=role, name=name, visible=True, enabled=True, in_viewport=True,
                                   form_group=form, semantic_locator=f'role={role}[name="{name}"]')

    elements = [field("Subject", "textbox", "New ticket"), field("Description", "textbox", "New ticket"),
                field("Your email", "textbox", "New ticket"), field("Search tickets", "searchbox", "Search")]
    assert [item.name for item in CHECK.targets(elements)][:2] == ["Description", "Search tickets"]
