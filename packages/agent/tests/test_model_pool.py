"""Model pools: key|model pairs routed by key prefix, with failover on rate limits."""
from __future__ import annotations

import asyncio
import time

import pytest

from argus.models import (
    TIERS,
    ModelConfigurationError,
    ModelGateway,
    ModelRoute,
    ModelSettings,
    OpenAICompatibleProvider,
    RateLimited,
    parse_pool,
    platform_for_key,
)

SCHEMA = {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]}
GROQ = "gsk_" + "a" * 20
OPENROUTER = "sk-or-v1-" + "b" * 20
NVIDIA = "nvapi-" + "c" * 20


def test_platform_is_read_from_the_key_prefix():
    assert platform_for_key(GROQ) == ("groq", "https://api.groq.com/openai/v1")
    assert platform_for_key(OPENROUTER) == ("openrouter", "https://openrouter.ai/api/v1")
    assert platform_for_key(NVIDIA) == ("nvidia_nim", "https://integrate.api.nvidia.com/v1")
    with pytest.raises(ModelConfigurationError, match="Unrecognised API key prefix"):
        platform_for_key("sk-unknown-123")


def test_pool_entries_are_key_model_pairs_across_platforms(monkeypatch):
    monkeypatch.setenv("MY_NIM_KEY", NVIDIA)
    pool = parse_pool(f"{GROQ}|llama-3.3-70b-versatile, {OPENROUTER}|meta-llama/llama-3.3-70b-instruct:free,"
                      " $MY_NIM_KEY|meta/llama-3.3-70b-instruct")
    assert [(route.provider, route.model) for route in pool] == [
        ("groq", "llama-3.3-70b-versatile"),
        ("openrouter", "meta-llama/llama-3.3-70b-instruct:free"),
        ("nvidia_nim", "meta/llama-3.3-70b-instruct"),
    ]
    assert pool[2].api_key == NVIDIA


@pytest.mark.parametrize("raw", ["gsk_abc", f"{GROQ}|", "|model", "$MISSING_KEY_VAR|model"])
def test_malformed_pool_entries_are_rejected(raw):
    with pytest.raises(ModelConfigurationError):
        parse_pool(raw)


def test_route_labels_never_contain_the_key():
    route = parse_pool(f"{GROQ}|m")[0]
    assert GROQ not in route.label and route.label.startswith("groq:m")


def test_explorer_and_red_team_pools_may_not_share_a_model(tmp_path):
    routes = {tier: ModelRoute("test", f"{tier}-model", "https://unused.invalid") for tier in TIERS}
    shared = parse_pool(f"{GROQ}|same-model, {NVIDIA}|other")
    red_team = parse_pool(f"{OPENROUTER}|same-model")   # same model on another platform
    with pytest.raises(ModelConfigurationError, match="must not share"):
        ModelSettings(routes=routes, pools={"cheap": shared, "strong_alt": red_team},
                      cassette_dir=tmp_path).validate()


class ScriptedProvider(OpenAICompatibleProvider):
    """Answers per model name: 'limited' models return 429 until their bench passes."""

    def __init__(self, limited: dict[str, float] | None = None, delay: float = 0.0) -> None:
        self.limited = dict(limited or {})
        self.delay = delay
        self.calls: list[str] = []

    async def generate(self, *, route, system, prompt, schema, max_tokens, timeout_seconds=60.0,
                       fail_fast_on_429=False, rate_limiter=None):
        self.calls.append(route.model)
        if route.model in self.limited:
            raise RateLimited("429", retry_after=self.limited.pop(route.model))
        if self.delay:
            await asyncio.sleep(self.delay)
        return {"ok": True}, 10


def gateway_with(tmp_path, pool: str, provider: ScriptedProvider) -> ModelGateway:
    routes = {tier: ModelRoute("test", f"{tier}-model", "https://unused.invalid") for tier in TIERS}
    parsed = parse_pool(pool)
    routes["cheap"] = parsed[0]
    settings = ModelSettings(routes=routes, pools={"cheap": parsed}, cassette_dir=tmp_path,
                             requests_per_minute=600)
    return ModelGateway(settings, provider=provider)


async def call(gateway: ModelGateway) -> dict:
    return await gateway.generate(tier="cheap", run_id="r", system="s", prompt="p", schema=SCHEMA)


async def test_a_rate_limited_route_hands_the_call_to_the_next_one_at_once(tmp_path):
    provider = ScriptedProvider(limited={"a": 30.0})
    gateway = gateway_with(tmp_path, f"{GROQ}|a, {OPENROUTER}|b", provider)
    started = time.monotonic()
    assert await call(gateway) == {"ok": True}
    assert provider.calls == ["a", "b"]
    assert time.monotonic() - started < 2      # no waiting out a's 30 s
    # a stays benched: the next call goes straight to b.
    await call(gateway)
    assert provider.calls[-1] == "b"


async def test_parallel_calls_spread_over_the_pool(tmp_path):
    provider = ScriptedProvider(delay=0.05)
    gateway = gateway_with(tmp_path, f"{GROQ}|a, {OPENROUTER}|b, {NVIDIA}|c", provider)
    await asyncio.gather(*(call(gateway) for _ in range(3)))
    assert sorted(provider.calls) == ["a", "b", "c"]


async def test_when_every_route_is_limited_the_call_waits_for_the_first_to_free_up(tmp_path):
    provider = ScriptedProvider(limited={"a": 0.2, "b": 5.0})
    gateway = gateway_with(tmp_path, f"{GROQ}|a, {OPENROUTER}|b", provider)
    started = time.monotonic()
    assert await call(gateway) == {"ok": True}
    elapsed = time.monotonic() - started
    assert provider.calls == ["a", "b", "a"]
    assert 0.15 <= elapsed < 2               # waited for a (0.2 s), not for b (5 s)


async def test_a_failing_route_fails_over_too(tmp_path):
    class Flaky(ScriptedProvider):
        async def generate(self, *, route, **kwargs):
            if route.model == "a":
                self.calls.append("a")
                raise RuntimeError("Model provider returned HTTP 503: unavailable")
            return await super().generate(route=route, **kwargs)

    provider = Flaky()
    gateway = gateway_with(tmp_path, f"{NVIDIA}|a, {GROQ}|b", provider)
    assert await call(gateway) == {"ok": True}
    assert provider.calls == ["a", "b"]
