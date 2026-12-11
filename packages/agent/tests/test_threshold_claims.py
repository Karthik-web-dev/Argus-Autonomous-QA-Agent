from __future__ import annotations

import json

from argus.spec.playbook import generate, threshold_claims
from argus_contracts.models import ElementCatalogEntry, Spec, SpecClaim

SHOP = ("A small grocery shop. Shoppers add items to a basket whose total reflects quantities, see a "
        "'Free shipping unlocked!' banner in the basket once it is over $50, and check out.")


def _add_button() -> ElementCatalogEntry:
    return ElementCatalogEntry(id="add-honey", role="button", name="Add Wildflower Honey to basket",
                               semantic_locator='role=button[name="Add Wildflower Honey to basket"]',
                               visible=True, enabled=True, in_viewport=True)


def test_reads_message_and_threshold_in_either_order():
    assert threshold_claims(SHOP) == [(50.0, "Free shipping unlocked!")]
    assert threshold_claims('Orders above $25.50 show "Discount applied".') == [(25.5, "Discount applied")]
    assert threshold_claims("Orders over 50 items ship free.") == []


def test_claims_are_read_too_and_need_an_add_button():
    spec = Spec(description="A shop.", claims=[SpecClaim(id="c1", statement=SHOP)])
    cases = [case for case in generate(spec, [_add_button()]) if "threshold" in case.id]
    assert len(cases) == 1
    step = cases[0].steps[0]
    assert step.action == "assert_threshold_message"
    assert json.loads(step.value) == {"over": 50.0, "text": "Free shipping unlocked!", "more": []}
    assert not [case for case in generate(spec, []) if "threshold" in case.id]
