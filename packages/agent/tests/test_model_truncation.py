"""Responses cut off at max_tokens are retried with more tokens (reasoning models think first)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest

import argus.models as models
from argus.models import (
    MalformedModelResponse,
    ModelGateway,
    ModelRoute,
    ModelSettings,
    OpenAICompatibleProvider,
    TIERS,
    TruncatedModelResponse,
)

SCHEMA = {"type": "object", "properties": {"verdict": {"type": "string"}},
          "required": ["verdict"], "additionalProperties": False}
_REAL_CLIENT = httpx.AsyncClient
ROUTE = ModelRoute("test", "m", "https://provider.invalid/v1")


def _settings(tmp_path: Path, per_call: int = 8192) -> ModelSettings:
    routes = {tier: ModelRoute("test", f"{tier}-model", "https://unused.invalid") for tier in TIERS}
    return ModelSettings(routes=routes, mode="live", cassette_dir=tmp_path, max_calls_per_run=10,
                         max_tokens_per_run=100_000, max_tokens_per_call=per_call)


class RecordingProvider:
    def __init__(self, responses):
        self.responses = list(responses)
        self.max_tokens = []

    async def generate(self, **kwargs):
        self.max_tokens.append(kwargs["max_tokens"])
        value = self.responses.pop(0)
        if isinstance(value, Exception):
            raise value
        return value, 5


def test_truncated_answer_is_retried_with_double_the_tokens(tmp_path):
    provider = RecordingProvider([TruncatedModelResponse("cut"), {"verdict": "violation"}])
    gateway = ModelGateway(_settings(tmp_path), provider=provider)
    result = asyncio.run(gateway.generate(tier="strong", run_id="r", system="s", prompt="p",
                                          schema=SCHEMA, max_tokens=2000))
    assert result == {"verdict": "violation"}
    assert provider.max_tokens == [2000, 4000]


@pytest.mark.parametrize("first", [{"wrong": "shape"}, MalformedModelResponse("bad")])
def test_a_cut_off_answer_gets_more_room_after_a_malformed_one(tmp_path, first):
    provider = RecordingProvider([first, TruncatedModelResponse("cut"), {"verdict": "ok"}])
    gateway = ModelGateway(_settings(tmp_path), provider=provider)
    assert asyncio.run(gateway.generate(tier="strong", run_id="r", system="s", prompt="p",
                                        schema=SCHEMA, max_tokens=2500)) == {"verdict": "ok"}
    assert provider.max_tokens == [2500, 2500, 5000]


def test_doubling_stops_at_the_per_call_cap(tmp_path):
    provider = RecordingProvider([TruncatedModelResponse("cut"), {"verdict": "ok"}])
    gateway = ModelGateway(_settings(tmp_path, per_call=3000), provider=provider)
    asyncio.run(gateway.generate(tier="strong", run_id="r", system="s", prompt="p",
                                 schema=SCHEMA, max_tokens=2000))
    assert provider.max_tokens == [2000, 3000]


def test_other_malformed_answers_keep_the_same_budget(tmp_path):
    provider = RecordingProvider([MalformedModelResponse("bad"), {"verdict": "ok"}])
    gateway = ModelGateway(_settings(tmp_path), provider=provider)
    asyncio.run(gateway.generate(tier="strong", run_id="r", system="s", prompt="p",
                                 schema=SCHEMA, max_tokens=2000))
    assert provider.max_tokens == [2000, 2000]


def _provider_reply(monkeypatch, content, finish_reason):
    def handler(request):
        return httpx.Response(200, json={"choices": [{"message": {"content": content},
                                                      "finish_reason": finish_reason}],
                                         "usage": {"total_tokens": 10}})

    monkeypatch.setattr(models.httpx, "AsyncClient",
                        lambda **kwargs: _REAL_CLIENT(transport=httpx.MockTransport(handler), **kwargs))
    return asyncio.run(OpenAICompatibleProvider().generate(
        route=ROUTE, system="s", prompt="p", schema=SCHEMA, max_tokens=800))


@pytest.mark.parametrize("content", ['{\n  "verdict": "violation",\n  "reason": "saving an empty', None])
def test_provider_flags_a_cut_off_answer(monkeypatch, content):
    with pytest.raises(TruncatedModelResponse):
        _provider_reply(monkeypatch, content, "length")


def test_provider_keeps_plain_malformed_for_other_stops(monkeypatch):
    with pytest.raises(MalformedModelResponse) as info:
        _provider_reply(monkeypatch, '{"verdict": ', "stop")
    assert not isinstance(info.value, TruncatedModelResponse)
    assert _provider_reply(monkeypatch, json.dumps({"verdict": "ok"}), "stop")[0] == {"verdict": "ok"}


def test_red_team_review_budget_comes_from_settings():
    import os

    from argus.agents import red_team
    from argus.config import settings

    assert red_team.REVIEW_MAX_TOKENS == settings.red_team_max_tokens >= 200
    if "ARGUS_RED_TEAM_MAX_TOKENS" not in os.environ:
        assert settings.red_team_max_tokens == 2000
