from __future__ import annotations

import asyncio
import re
from typing import Any

from aichecker.checks.base import Budget, CheckContext
from aichecker.checks.cache import CacheCheck
from aichecker.checks.token_inflation import TokenInflationCheck
from aichecker.config import Config
from aichecker.models import (
    ProbeResponse,
    Protocol,
    TargetSpec,
    Usage,
)
from aichecker.probes.tokenizers import count_messages, count_or_estimate


class CacheClient:
    def __init__(self, *, missing: bool = False):
        self.calls: list[Any] = []
        self.missing = missing

    async def chat(self, req, recorder=None):
        self.calls.append(req)
        if self.missing:
            return ProbeResponse(ok=True, text="noted-1")
        turn = int(req.tags["round"])
        usage = Usage(
            prompt_tokens=2400,
            completion_tokens=1,
            total_tokens=2401,
            cache_read_tokens=0 if turn == 1 else 1800,
            cache_creation_tokens=1800 if turn == 1 else 0,
        )
        return ProbeResponse(ok=True, text=f"noted-{turn}\n" + ("x" * 100), usage=usage)


class InflationClient:
    def __init__(self, *, input_delta: float = 0.0, missing: bool = False,
                 anthropic: bool = False):
        self.calls: list[Any] = []
        self.input_delta = input_delta
        self.missing = missing
        self.anthropic = anthropic

    async def chat(self, req, recorder=None):
        self.calls.append(req)
        prompt_tokens, _ = count_messages(
            req.model, [message.model_dump() for message in req.messages])
        requested = int(re.search(r"approximately (\d+) tokens", req.messages[-1].content).group(1))
        text = " ".join(["ordinary"] * requested)
        output_tokens, _ = count_or_estimate(req.model, text)
        if self.missing:
            return ProbeResponse(ok=True, text=text)

        if self.anthropic:
            # Anthropic input_tokens excludes these explicit cache counters.
            prompt_reported = max(0, prompt_tokens - 100)
            cache_read, cache_creation = 75, 25
        else:
            prompt_reported = round(prompt_tokens * (1 + self.input_delta))
            cache_read, cache_creation = 0, 0
        usage = Usage(
            prompt_tokens=prompt_reported,
            completion_tokens=output_tokens + 7,
            reasoning_tokens=7,
            total_tokens=prompt_reported + output_tokens + 7,
            cached_tokens=cache_read,
            cache_read_tokens=cache_read,
            cache_creation_tokens=cache_creation,
        )
        return ProbeResponse(ok=True, text=text, usage=usage)


def _context(client, *, protocol: Protocol = Protocol.OPENAI_CHAT,
             budget: Budget | None = None, seed: int = 19) -> CheckContext:
    cfg = Config({"checks": {}, "thresholds": {}})
    spec = TargetSpec(model="gpt-4o-mini", protocol=protocol)
    return CheckContext(spec, client, cfg, store=None,
                        budget=budget or Budget(max_requests=20, max_tokens=100_000),
                        seed=seed)


def test_cache_runs_six_serial_anthropic_rounds_with_shared_prefix_and_markers():
    client = CacheClient()
    result = asyncio.run(CacheCheck().run(
        _context(client, protocol=Protocol.ANTHROPIC_MESSAGES)))

    assert result.score is None
    assert result.status.value == "pass"
    assert result.requests_used == 6
    assert len(client.calls) == 6
    assert result.metrics["shared_prefix_sentence_count"] == 170
    assert result.metrics["continuity"] == "confirmed"
    assert result.metrics["cache_usage_fields_observed"] is True
    assert all(req.max_tokens == 64 and req.stream is False for req in client.calls)
    assert all(req.protocol == Protocol.ANTHROPIC_MESSAGES for req in client.calls)
    assert len({req.messages[0].content for req in client.calls}) == 1
    assert [len(req.messages) for req in client.calls] == [2, 4, 6, 8, 10, 12]

    for round_index, req in enumerate(client.calls, start=1):
        raw = req.extra["raw_body"]
        assert raw["system"][0]["cache_control"] == {}
        assert raw["system"][0]["text"] == req.messages[0].content
        user_blocks = [message["content"] for message in raw["messages"]
                       if message["role"] == "user"]
        marked = [block for block in user_blocks if isinstance(block, list)]
        assert len(marked) == (1 if round_index == 1 else 2)
        assert all(block[0]["cache_control"] == {} for block in marked)
        assistant_texts = [message.content for message in req.messages
                           if message.role == "assistant"]
        assert all(len(text.splitlines()[0]) <= 80 for text in assistant_texts)


def test_cache_missing_read_and_write_fields_remain_unknown():
    result = asyncio.run(CacheCheck().run(_context(CacheClient(missing=True))))

    assert result.status.value == "inconclusive"
    assert result.score is None
    assert result.metrics["continuity"] == "unknown"
    assert result.metrics["cache_usage_fields_observed"] is False
    assert all(row["cache_read_tokens"] is None
               and row["cache_creation_tokens"] is None
               for row in result.metrics["rounds"])
    assert not result.findings


def test_cache_budget_exhaustion_does_not_invent_zero_usage():
    client = CacheClient()
    result = asyncio.run(CacheCheck().run(
        _context(client, budget=Budget(max_requests=0, max_tokens=0))))

    assert client.calls == []
    assert result.status.value == "inconclusive"
    assert result.metrics["attempted_rounds"] == 0
    assert all(row["cache_read_tokens"] is None
               and row["cache_creation_tokens"] is None
               for row in result.metrics["rounds"])


def test_cache_read_on_unseen_first_round_prefix_is_fake_hit():
    """The shared prefix is generated per run: a first-round read cannot be real."""
    class FakeHitClient:
        def __init__(self):
            self.calls: list[Any] = []

        async def chat(self, req, recorder=None):
            self.calls.append(req)
            turn = int(req.tags["round"])
            usage = Usage(prompt_tokens=2400, completion_tokens=1, total_tokens=2401,
                          cached_tokens=1200)
            return ProbeResponse(ok=True, text=f"noted-{turn}", usage=usage)

    result = asyncio.run(CacheCheck().run(_context(FakeHitClient())))

    assert result.status.value == "fail"
    assert result.metrics["issue"] == "read_on_unseen_prefix"
    assert result.metrics["continuity"] == "inconsistent"
    assert any("超出可复用前缀上界" in finding.title for finding in result.findings)
    assert any(finding.severity.value == "high" for finding in result.findings)
    assert result.metrics["cache_accounting"]["abnormal_read_tokens"] == 1136


def test_token_inflation_uses_three_streaming_ranges_and_classifies_20_percent():
    client = InflationClient(input_delta=0.25)
    result = asyncio.run(TokenInflationCheck().run(_context(client)))

    assert result.score is None
    assert result.metrics["scored"] is False
    assert result.status.value == "warn"
    assert result.metrics["reference_status"] == "elevated"
    assert [req.max_tokens for req in client.calls] == [256, 1600, 4096]
    assert all(req.stream is True for req in client.calls)
    assert [row["range"] for row in result.metrics["turns"]] == ["small", "medium", "large"]
    assert result.metrics["ranges"] == [
        {"name": "small", "input_tokens": [35, 80], "output_tokens": [35, 80], "max_tokens": 256},
        {"name": "medium", "input_tokens": [300, 760], "output_tokens": [220, 620], "max_tokens": 1600},
        {"name": "large", "input_tokens": [1800, 4800], "output_tokens": [1200, 2200], "max_tokens": 4096},
    ]
    input_classes = [row["input_comparison"]["classification"]
                     for row in result.metrics["turns"]]
    assert input_classes == ["over_20_to_35_percent"] * 3
    assert all(row["output_comparison"]["classification"] == "within_20_percent"
               for row in result.metrics["turns"])
    assert len(client.calls[1].messages) > len(client.calls[0].messages)
    for req, row in zip(client.calls, result.metrics["turns"]):
        local, _ = count_messages(req.model, [m.model_dump() for m in req.messages])
        assert row["local_input_tokens"] == local
        assert row["reported_reasoning_tokens"] == 7
        assert row["reported_visible_output_tokens"] == row["local_visible_output_tokens"]


def test_token_inflation_large_overreport_crosses_35_percent_threshold():
    result = asyncio.run(TokenInflationCheck().run(
        _context(InflationClient(input_delta=0.50))))

    assert result.status.value == "fail"
    assert result.metrics["reference_status"] == "inflated"
    assert result.score is None
    assert any(row["classification"] == "over_35_percent"
               for row in result.metrics["comparisons"])
    assert result.findings


def test_token_underreport_is_recorded_but_remains_normal_per_reference_thresholds():
    result = asyncio.run(TokenInflationCheck().run(
        _context(InflationClient(input_delta=-0.40))))

    assert result.metrics["reference_status"] == "normal"
    assert result.status.value == "pass"
    assert not result.findings
    assert any(row["classification"] == "under_35_percent"
               for row in result.metrics["comparisons"])


def test_token_inflation_missing_usage_stays_unknown_not_zero():
    result = asyncio.run(TokenInflationCheck().run(
        _context(InflationClient(missing=True))))

    assert result.status.value == "inconclusive"
    assert result.score is None
    assert result.metrics["usable_comparisons"] == 0
    assert result.metrics["unknown_comparisons"] == 6
    assert all(row["reported_prompt_tokens"] is None
               and row["reported_completion_tokens"] is None
               and row["input_comparison"]["classification"] == "unknown"
               and row["output_comparison"]["classification"] == "unknown"
               for row in result.metrics["turns"])


def test_token_inflation_anthropic_input_total_requires_explicit_cache_fields():
    result = asyncio.run(TokenInflationCheck().run(
        _context(InflationClient(anthropic=True), protocol=Protocol.ANTHROPIC_MESSAGES)))

    assert result.metrics["turns"][0]["reported_input_basis"] == "input_plus_explicit_cache"
    assert result.metrics["turns"][0]["reported_input_tokens_comparable"] == \
        result.metrics["turns"][0]["local_input_tokens"]
    assert result.metrics["turns"][0]["reported_visible_output_tokens"] == \
        result.metrics["turns"][0]["local_visible_output_tokens"]
