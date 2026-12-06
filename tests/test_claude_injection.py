from __future__ import annotations

import asyncio

from aichecker.checks.base import Budget, CheckContext
from aichecker.checks.injection import _claude_cache_threshold
from aichecker.config import Config
from aichecker.engine.reporting import public_result
from aichecker.models import ProbeResponse, Protocol, TargetSpec, Usage


class ClaudeCacheClient:
    def __init__(self, *, threshold_repetitions: int = 20):
        self.threshold_repetitions = threshold_repetitions
        self.calls = []

    async def chat(self, request, recorder=None):
        self.calls.append(request)
        system_text = request.extra["raw_body"]["system"][0]["text"]
        repetitions = request.tags["repetitions"]
        write = 0 if repetitions < self.threshold_repetitions else 512
        prompt_tokens = round(len(system_text) * 0.27) + 20
        write = 0 if repetitions < self.threshold_repetitions else prompt_tokens
        return ProbeResponse(
            ok=True, text="OK",
            usage=Usage(prompt_tokens=prompt_tokens, cache_creation_tokens=write,
                        total_tokens=prompt_tokens + write),
        )


def _context(client):
    return CheckContext(
        TargetSpec(model="claude-sonnet-5", protocol=Protocol.ANTHROPIC_MESSAGES),
        client,
        Config({"checks": {}, "thresholds": {}}),
        store=None,
        budget=Budget(80, 100_000),
        seed=42,
    )


def test_claude_injection_threshold_search_uses_cache_blocks_and_reference_score():
    client = ClaudeCacheClient(threshold_repetitions=20)
    result = asyncio.run(_claude_cache_threshold(_context(client), "claude-sonnet-5"))

    assert result["mode"] == "cache_threshold"
    assert result["nominal"] == 512
    assert result["threshold"] == 151
    assert result["inj"] == 361
    assert result["score"] == 8
    assert result["max_score"] == 10
    assert result["reliable"] is True
    assert result["points"]
    assert 1 < len(client.calls) <= 14
    assert all(call.max_tokens == 4 for call in client.calls)
    assert all(call.extra["raw_body"]["system"][0]["cache_control"] == {}
               for call in client.calls)


def test_claude_injection_fails_closed_without_anthropic_cache_usage():
    result = asyncio.run(_claude_cache_threshold(
        CheckContext(
            TargetSpec(model="claude-sonnet-5", protocol=Protocol.OPENAI_CHAT),
            ClaudeCacheClient(), Config({"checks": {}, "thresholds": {}}),
            store=None, budget=Budget(20, 100_000), seed=1,
        ),
        "claude-sonnet-5",
    ))

    assert result["score"] is None
    assert result["reliable"] is False
    assert "requires the Anthropic Messages" in result["error"]


def test_injection_display_uses_claude_threshold_estimate():
    projected = public_result({
        "check_id": "injection", "title": "注入大小", "status": "pass",
        "summary": "Claude 缓存阈值结果。",
        "metrics": {
            "prompt_offset": {"usable": False, "cases": []},
            "reference_injection": {
                "inj": 512, "score": 8, "max_score": 10,
                "reliable": True, "mode": "cache_threshold",
            },
        },
    })

    assert projected["display"]["value"] == 512
    assert projected["display"]["unit"] == "token"
    assert projected["display"]["estimated"] is True
