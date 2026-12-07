"""Cache counter normalization uses mock HTTP only, never a real upstream."""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from aichecker.models import ChatMessage, ProbeRequest, Protocol, TargetSpec
from aichecker.probes.client import ProbeClient
from aichecker.probes.usage import reported_input


async def _probe(usage: dict, *, stream: bool, anthropic: bool = False):
    protocol = Protocol.ANTHROPIC_MESSAGES if anthropic else Protocol.OPENAI_CHAT
    spec = TargetSpec(base_url="https://upstream.invalid", model="deepseek-test",
                      protocol=protocol)

    def handle(request: httpx.Request) -> httpx.Response:
        if stream:
            frames = [
                {"choices": [{"delta": {"content": "noted-1"}}]},
                {"choices": [], "usage": usage},
            ]
            wire = "".join(f"data: {json.dumps(frame)}\n\n" for frame in frames)
            return httpx.Response(200, text=wire + "data: [DONE]\n\n",
                                  headers={"content-type": "text/event-stream"})
        if anthropic:
            body = {"content": [{"type": "text", "text": "noted-1"}],
                    "stop_reason": "end_turn", "usage": usage}
        else:
            body = {"choices": [{"message": {"content": "noted-1"}}],
                    "usage": usage}
        return httpx.Response(200, json=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        client = ProbeClient(spec, allow_direct_fallback=False)
        client._client = http
        return await client.chat(ProbeRequest(
            model=spec.model, protocol=protocol, stream=stream,
            messages=[ChatMessage(role="user", content="reply noted-1")],
        ))


@pytest.mark.parametrize("stream", [False, True], ids=["nonstream", "stream"])
@pytest.mark.parametrize("fields,cached,read", [
    ({"prompt_cache_hit_tokens": 80, "prompt_cache_miss_tokens": 20}, 80, 80),
    ({"prompt_cache_hit_tokens": 0, "prompt_cache_miss_tokens": 100}, 0, 0),
    ({"prompt_cache_hit_tokens": 80.0}, 80, 80),
    ({"prompt_cache_miss_tokens": 100}, None, None),
    ({"prompt_cache_hit_tokens": None}, None, None),
    ({}, None, None),
    ({"prompt_tokens_details": {"cached_tokens": 20}}, 20, None),
    ({"prompt_tokens_details": {"cached_tokens": 0}, "prompt_cache_hit_tokens": 80}, 0, None),
    ({"prompt_tokens_details": {"cached_tokens": 20}, "prompt_cache_hit_tokens": 80}, 20, None),
    ({"prompt_tokens_details": {"cached_tokens": None}, "prompt_cache_hit_tokens": 80}, 80, 80),
    ({"cache_read_input_tokens": 40, "prompt_cache_hit_tokens": 80}, 40, 40),
    ({"cache_read_input_tokens": 0, "prompt_cache_hit_tokens": 80}, 0, 0),
    ({"cache_read_input_tokens": None, "prompt_cache_hit_tokens": 80}, 80, 80),
    ({"prompt_tokens_details": {"cached_tokens": 20}, "cache_read_input_tokens": 40,
      "prompt_cache_hit_tokens": 80}, 20, 40),
    ({"cache_creation_input_tokens": 25, "prompt_cache_hit_tokens": 80}, 80, 80),
])
def test_cache_read_aliases_preserve_precedence_zero_and_missing(stream, fields, cached, read):
    raw_usage = {"prompt_tokens": 100, "completion_tokens": 1, "total_tokens": 101, **fields}
    response = asyncio.run(_probe(raw_usage, stream=stream))

    assert response.ok and response.http_status == 200
    assert response.usage is not None
    assert response.usage.cached_tokens == cached
    assert response.usage.cache_read_tokens == read
    assert response.usage.cache_creation_tokens == fields.get("cache_creation_input_tokens")
    # OpenAI/DeepSeek prompt_tokens is already the total, not total plus cache.
    assert reported_input(response.usage, Protocol.OPENAI_CHAT) == (100, "prompt_tokens_total")
    assert response.usage.raw == raw_usage
    if stream:
        assert response.stream_complete is True
        assert response.stream_frames[-1]["usage"] == raw_usage


@pytest.mark.parametrize("stream", [False, True], ids=["nonstream", "stream"])
@pytest.mark.parametrize("hit", [False, True, -1, 1.5, "80", "bad", [], {}])
def test_invalid_deepseek_hit_does_not_become_a_measured_counter(stream, hit):
    response = asyncio.run(_probe({"prompt_tokens": 100, "prompt_cache_hit_tokens": hit},
                                 stream=stream))
    assert response.ok
    assert response.usage is not None
    assert response.usage.cached_tokens is None
    assert response.usage.cache_read_tokens is None


@pytest.mark.parametrize("stream", [False, True], ids=["nonstream", "stream"])
def test_deepseek_hit_does_not_invent_missing_full_input(stream):
    response = asyncio.run(_probe({"prompt_cache_hit_tokens": 80,
                                  "prompt_cache_miss_tokens": 20}, stream=stream))
    assert response.usage is not None
    assert response.usage.prompt_tokens is None
    assert response.usage.cache_creation_tokens is None
    assert reported_input(response.usage, Protocol.OPENAI_CHAT) == (None, "input_counter_missing")


def test_anthropic_nonstream_usage_keeps_its_explicit_counters():
    response = asyncio.run(_probe({"input_tokens": 4, "output_tokens": 1,
                                  "cache_read_input_tokens": 80,
                                  "cache_creation_input_tokens": 20,
                                  "prompt_cache_hit_tokens": 99},
                                 stream=False, anthropic=True))
    assert response.usage is not None
    assert response.usage.cached_tokens == 80
    assert response.usage.cache_read_tokens == 80
    assert response.usage.cache_creation_tokens == 20
    assert reported_input(response.usage, Protocol.ANTHROPIC_MESSAGES) == (104, "input_plus_explicit_cache")


def test_six_round_cache_check_consumes_deepseek_hit_counters():
    from aichecker.checks.base import Budget, CheckContext
    from aichecker.checks.cache import CacheCheck
    from aichecker.config import Config

    async def run():
        calls = []

        def handle(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            calls.append(body)
            turn = len(calls)
            hit = 0 if turn == 1 else 6000
            return httpx.Response(200, json={
                "choices": [{"message": {"content": f"noted-{turn}"}}],
                "usage": {"prompt_tokens": 6000 + turn * 20, "completion_tokens": 1,
                          "prompt_cache_hit_tokens": hit,
                          "prompt_cache_miss_tokens": 6000 + turn * 20 - hit},
            })

        spec = TargetSpec(base_url="https://upstream.invalid", model="deepseek-test")
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
            client = ProbeClient(spec, allow_direct_fallback=False)
            client._client = http
            context = CheckContext(spec, client, Config({"engine": {"retries": 0}}),
                                   store=None, budget=Budget(10, 100_000))
            return await CacheCheck().run(context), calls

    result, calls = asyncio.run(run())
    assert len(calls) == 6
    assert result.status.value == "pass"
    assert result.metrics["cache_accounting"]["valid_rounds"] == 6
    assert result.metrics["cache_accounting"]["injection_percent"] == 0
    assert [row["cache_read_tokens"] for row in result.metrics["rounds"]] == [0] + [6000] * 5
    assert all(row["cache_creation_tokens"] is None for row in result.metrics["rounds"])
