"""A stand-in for the model provider: plausible answers for every agent, no network."""

from __future__ import annotations

import json
import re
from typing import Any

from argus.models import _LAST_CALL_META
from argus.recorded.tape import purpose_of, questions_in

ENVIRONMENT = {
    "ARGUS_MODEL_CHEAP_NAME": "scripted-small", "ARGUS_MODEL_CHEAP_BASE_URL": "http://model.invalid/v1",
    "ARGUS_MODEL_CHEAP_API_KEY": "scripted-secret-key",
    "ARGUS_MODEL_STRONG_ALT_NAME": "scripted-large", "ARGUS_MODEL_STRONG_ALT_BASE_URL": "http://model.invalid/v1",
    "ARGUS_MODEL_STRONG_ALT_API_KEY": "scripted-secret-key", "ARGUS_MODEL_RPM": "6000",
}
SHOP_SPEC = {
    "description": "A small grocery shop",
    "journeys": [{"id": "checkout", "journey": "Check out", "description": "Place an order", "expected": "Order placed",
                  "steps": [{"action": "click", "locator": "add oat milk"},
                            {"action": "fill", "locator": "the name field", "value": "Ada Lovelace"},
                            {"action": "fill", "locator": "email for the order", "value": "ada@example.test"},
                            {"action": "click", "locator": "place the order"},
                            {"action": "assert", "locator": "", "value": "will be delivered tomorrow"}]}],
    "claims": [{"id": "c1", "statement": "A shopper can place an order.", "journey_ids": ["checkout"]}],
}


class ScriptedProvider:
    """Use as ``monkeypatch.setattr(OpenAICompatibleProvider, "generate", ScriptedProvider().generate)``."""

    def __init__(self) -> None:
        self.purposes: list[str] = []

    async def generate(self, *, route: Any, prompt: Any, schema: dict[str, Any], **_: Any) -> tuple[dict[str, Any], int]:
        purpose = purpose_of(schema)
        self.purposes.append(purpose)
        _LAST_CALL_META.set({"route": route, "prompt_tokens": 80, "completion_tokens": 20, "total_tokens": 100})
        return getattr(self, "_" + purpose.replace(" ", "_"))(prompt, schema), 100

    def _spec_parser(self, _prompt: str, _schema: dict[str, Any]) -> dict[str, Any]:
        return json.loads(json.dumps(SHOP_SPEC))

    def _explorer(self, prompt: str, schema: dict[str, Any]) -> dict[str, Any]:
        done = prompt.split("Already done on this page")[1].split("Observed untrusted")[0]
        controls = [(ref, role) for ref, role in re.findall(r"- \[([^\]]+)\] (\w+) ", prompt)
                    if ref in schema["properties"]["element_id"]["enum"] and ref not in done]
        answer = {"element_id": "", "target_url": "", "value": "", "rationale": "Look at the next control."}
        if not controls or self.purposes.count("explorer") > 8:
            return {**answer, "action": "done"}
        ref, role = controls[0]
        return {**answer, "action": "fill" if role in {"textbox", "searchbox"} else "click", "element_id": ref, "value": "tea"}

    def _binder(self, prompt: str, _schema: dict[str, Any]) -> dict[str, Any]:
        return {"bindings": [{"step_index": step["step_index"], "element_id": step["compatible_element_ids"][0]}
                             for step in json.loads(prompt)["steps"]]}

    def _red_team(self, prompt: str, schema: dict[str, Any]) -> dict[str, Any]:
        review = {"verdict": "violation", "reason": "The evidence contradicts the claim."}
        if "reviews" not in schema["properties"]:
            return review
        return {"reviews": [{"item_id": item.place, **review} for item in questions_in("red team", prompt)]}
