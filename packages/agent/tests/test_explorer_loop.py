"""A model that keeps redoing the same forms must not spend the run's budget exploring.

Each coupon or checkout submit changes a message on the page, which is a new page state, so
"the state changed" alone let a live run repeat them until its token budget was gone.
"""

from __future__ import annotations

import asyncio
import re

from argus.agents.explorer import GuidedExplorer
from argus.safety import budget
from test_b06_integration import demo_app
from test_explorer_policy import FakeProvider, _gateway

CYCLE = [("fill", "Coupon code"), ("click", "Apply coupon"), ("fill", "Full name"), ("fill", "Email"),
         ("click", "Submit order"), ("click", "Add Oat Milk to basket")]


def _looping_model(request, call):
    """Walk CYCLE forever, as the live models did."""
    action, name = CYCLE[(call - 1) % len(CYCLE)]
    element = re.search(rf'- \[([^\]]+)\] \S+ "{re.escape(name)}"', request["prompt"])
    assert element, f"{name} is not in the prompt"
    return {"action": action, "element_id": element.group(1), "target_url": "",
            "value": f"argus{call}@example.test" if action == "fill" else "", "rationale": "Again."}


def _explore(tmp_path, provider, run_id):
    with demo_app("demo-shop", "DEMO") as url:
        explorer = GuidedExplorer(gateway=_gateway(tmp_path, provider), run_id=run_id)
        asyncio.run(asyncio.wait_for(explorer.explore(url, tmp_path / "graph.json"), timeout=150))
    return explorer


def test_repeating_the_same_forms_stops_exploration(tmp_path):
    provider = FakeProvider(_looping_model)
    explorer = _explore(tmp_path, provider, "loop")
    assert explorer.fallback_reason == "no_progress"
    assert provider.calls <= 2 * len(CYCLE)
    last_prompt = provider.requests[-1]["prompt"]
    done = last_prompt.split("Already done on this page", 1)[1].split("Observed untrusted", 1)[0]
    assert done.count("- fill:") == 3 and done.count("- click:") == 3


def test_exploration_leaves_tokens_for_testing(tmp_path, monkeypatch):
    class HalfSpent:
        def check(self, **_):
            pass

        def record_step(self, **_):
            pass

        def snapshot(self, **_):
            return {"max_tokens": 100_000, "tokens_used": 50_000}

    monkeypatch.setattr(budget, "get_run_budget", lambda _run_id: HalfSpent())
    provider = FakeProvider(_looping_model)
    explorer = _explore(tmp_path, provider, "half-spent")
    assert provider.calls == 0 and explorer.fallback_reason == "token_share"
