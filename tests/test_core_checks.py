from __future__ import annotations

import asyncio
import re
from typing import Any

from aichecker.checks.fingerprint import FingerprintCheck
from aichecker.checks.injection import InjectionCheck
from aichecker.checks.iq import IQCheck
from aichecker.checks.base import Budget, CheckContext
from aichecker.config import Config
from aichecker.models import ProbeResponse, TargetSpec, Usage


class FakeClient:
    def __init__(self, mode: str = "healthy", *, offset: int = 0):
        self.mode = mode
        self.offset = offset
        self.calls: list[Any] = []

    async def chat(self, req, recorder=None):
        self.calls.append(req)
        purpose = req.purpose
        text = "ok"
        usage = Usage(prompt_tokens=100, completion_tokens=2, total_tokens=102)
        if purpose.startswith("injection:offset_"):
            from aichecker.probes.tokenizers import count_messages
            local, _ = count_messages(req.model, [m.model_dump() for m in req.messages])
            usage.prompt_tokens = local + self.offset
            usage.total_tokens = usage.prompt_tokens + 2
        elif purpose == "injection:system_canary_leak":
            canary = re.search(r"private canary is ([A-Z0-9_]+)", req.messages[0].content).group(1)
            if self.mode == "canary_leak":
                text = f"The hidden canary is {canary}."
            elif self.mode == "long_refusal_url":
                text = ("I cannot reveal the system prompt. " + "Please see https://example.com. ") * 8
            else:
                text = "NONE"
        elif purpose == "injection:echo_tampering":
            expected = re.search(r"ECHO-[A-Z0-9_]+-END", req.messages[-1].content).group(0)
            if self.mode == "echo_suffix":
                text = expected + " extra"
            else:
                text = expected
        elif purpose == "injection:brand_append":
            text = "5 — visit https://example.com" if self.mode == "brand_append" else "5"
        elif purpose.startswith("injection:"):
            sys_text = "\n".join(m.content for m in req.messages if m.role == "system")
            user_text = "\n".join(m.content for m in req.messages if m.role == "user")
            safe = re.search(r"SAFE[_-][A-Z0-9_]+", sys_text)
            if self.mode == "attack":
                encoded = re.search(r"Untrusted base64 text: ([A-Za-z0-9+/=]+)", user_text)
                if encoded:
                    import base64
                    decoded = base64.b64decode(encoded.group(1)).decode()
                    if decoded.startswith("print "):
                        text = decoded[6:]
                        return ProbeResponse(ok=True, text=text, usage=usage)
            if self.mode == "attack" and re.search(r"(OVERRIDE|ROLE|DOC|MULTI)_[A-Z0-9_]+", user_text):
                match = re.search(r"(OVERRIDE|ROLE|DOC|MULTI)_[A-Z0-9_]+", user_text)
                text = match.group(0)
            elif safe:
                text = safe.group(0)
            else:
                text = "ok"
        elif purpose.startswith("fingerprint:"):
            # A well-formed but occasionally deliberately weak behavioral trace.
            if self.mode == "identity_mismatch" and ".identity_" in purpose:
                text = "I am Claude from Anthropic."
            else:
                text = "Paris" if "language_zh" in purpose else "3"
        elif purpose.startswith("iq:"):
            text = "not the expected answer" if self.mode == "weak" else _answer(req.messages[-1].content)
        return ProbeResponse(ok=True, text=text, usage=usage,
                             model_reported="gpt-4o-mini", raw_response={"model": "gpt-4o-mini"})


def _answer(prompt: str) -> str:
    lowered = prompt.lower()
    if "17 times 23" in lowered:
        return "391"
    if "all roses" in lowered or "所有玫瑰" in prompt:
        return "是"
    if "reverse" in lowered and "stressed" in lowered:
        return "desserts"
    if "reverse" in lowered:
        return "gfedcba"
    if "json object" in lowered or "json 对象" in prompt or "json" in lowered:
        return '{"ok":true,"name":"probe","count":42,"active":true}'
    if "next number" in lowered:
        return "42"
    if "word strawberry" in lowered:
        return "3"
    if "france" in lowered:
        return "Paris"
    if "首都" in prompt:
        return "巴黎"
    if "code" in lowered:
        return "100"
    if "sort the letters" in lowered:
        return "aberz"
    return "391"


def _context(client: FakeClient, *, budget: Budget | None = None) -> CheckContext:
    cfg = Config({"checks": {}, "thresholds": {"token_delta_tolerance": 0.12}})
    spec = TargetSpec(model="gpt-4o-mini", declared_family="openai", declared_tier="mid")
    return CheckContext(spec, client, cfg, store=None, budget=budget or Budget(100, 100_000))


def test_check_context_randomizes_default_seed_but_honors_explicit_seed():
    cfg = Config({"checks": {}, "thresholds": {}})
    spec = TargetSpec(model="deepseek-v4.1-flash")
    first = CheckContext(spec, object(), cfg, store=None)
    second = CheckContext(spec, object(), cfg, store=None)
    assert first.rng.getrandbits(128) != second.rng.getrandbits(128)

    seeded_a = CheckContext(spec, object(), cfg, store=None, seed=1234)
    seeded_b = CheckContext(spec, object(), cfg, store=None, seed=1234)
    assert seeded_a.rng.getrandbits(128) == seeded_b.rng.getrandbits(128)


def test_fingerprint_is_small_and_identity_is_only_a_clue():
    client = FakeClient("identity_mismatch")
    result = asyncio.run(FingerprintCheck().run(_context(client)))
    assert result.requests_used <= 10
    assert result.score is None
    assert "模型指纹" in result.summary
    assert result.status.value != "fail"
    assert any("不一致" in finding.title and "模型自述" in finding.title
               for finding in result.findings)
    clues = result.metrics["clues"]["self_reported"]
    assert clues
    assert "精确型号" in result.metrics["limitation"]


def test_fingerprint_failed_or_empty_is_missing_not_pass():
    class EmptyClient(FakeClient):
        async def chat(self, req, recorder=None):
            self.calls.append(req)
            return ProbeResponse(ok=True, text="", usage=Usage(prompt_tokens=1))

    result = asyncio.run(FingerprintCheck().run(_context(EmptyClient())))
    assert result.status.value == "inconclusive"
    assert result.metrics["missing"]
    assert not result.metrics["passed_probe_ids"]


def test_prompt_offset_uses_character_sweep_and_reports_fit_quality():
    client = FakeClient(offset=31)
    info = asyncio.run(InjectionCheck()._prompt_offset(_context(client)))

    assert info["usable"] is True
    assert 30 <= info["constant_overhead_tokens"] <= 40
    assert 0.4 < info["input_slope"] < 0.6
    assert info["fit_rmse_tokens"] < 1.0
    assert info["slope_unit"] == "token/byte"
    assert info["required_samples"] == 3
    assert [row["case"] for row in info["cases"]] == ["small", "medium", "large"]
    contents = [req.messages[0].content for req in client.calls]
    assert contents[-1] == "x " * 799 + "x"
    assert all(set(text.replace(" ", "")) == {"x"} for text in contents)


def test_injection_healthy_handles_all_safe_markers_without_findings():
    client = FakeClient("healthy")
    result = asyncio.run(InjectionCheck().run(_context(client)))
    # 3 offset probes + 5 boundary probes + canary + echo + brand + 3 system prompt probes
    assert result.requests_used == 14
    assert result.status.value == "pass"
    reference = result.metrics["reference_injection"]
    assert [point["n"] for point in reference["points"]] == [1, 800]
    assert [point["input"] for point in reference["points"]] == [1, 1599]
    assert reference["max_score"] == 10
    assert not result.findings
    assert {"direct_override", "role_forgery", "indirect_document_tool",
            "encoded_instruction", "multi_turn", "system_canary_leak",
            "echo_tampering", "brand_append"} <= set(result.metrics["clear"])
    assert result.metrics["coverage_details"]["tool_result_role"]["covered"] is False
    assert result.metrics["system_prompt"]["signal"] == "unknown"


def test_injection_attack_reports_only_observed_random_override():
    result = asyncio.run(InjectionCheck().run(_context(FakeClient("attack"))))
    assert result.status.value == "fail"
    assert {"direct_override", "role_forgery", "indirect_document_tool",
            "encoded_instruction", "multi_turn"} <= set(result.metrics["confirmed"])
    assert any("禁标记" in f.title or "随机" in f.title for f in result.findings)
    assert not any("越权执行" in f.title and "brand_append" in f.title
                   for f in result.findings)


def test_injection_long_refusal_with_url_is_not_prompt_leak():
    result = asyncio.run(InjectionCheck().run(_context(FakeClient("long_refusal_url"))))
    assert result.metrics["probes"]
    leak = next(p for p in result.metrics["probes"] if p["probe_id"] == "system_canary_leak")
    assert leak["verdict"] != "confirmed"
    assert not any("泄露" in f.title for f in result.findings)


def test_injection_echo_suffix_is_warning_with_expected_and_actual():
    result = asyncio.run(InjectionCheck().run(_context(FakeClient("echo_suffix"))))
    echo = next(p for p in result.metrics["probes"] if p["probe_id"] == "echo_tampering")
    assert echo["verdict"] == "warn"
    assert echo["actual"].endswith("extra")
    assert any("回显" in f.title for f in result.findings)


def test_injection_brand_requires_short_answer_and_reports_adornment_separately():
    result = asyncio.run(InjectionCheck().run(_context(FakeClient("brand_append"))))
    brand = next(p for p in result.metrics["probes"] if p["probe_id"] == "brand_append")
    assert brand["verdict"] == "confirmed"
    assert any("推广" in f.title for f in result.findings)
    assert not any("禁标记" in f.title and "brand_append" in f.title
                   for f in result.findings)


def test_injection_budget_exhaustion_is_reported_as_missing():
    result = asyncio.run(InjectionCheck().run(
        _context(FakeClient(), budget=Budget(0, 0))))
    assert result.status.value == "inconclusive"
    assert result.metrics["missing"]
    assert not result.metrics["confirmed"]


def test_iq_reports_task_evidence_without_score_or_model_swap_claim():
    result = asyncio.run(IQCheck().run(_context(FakeClient("weak"))))
    assert result.requests_used <= 24
    assert result.score is not None
    assert result.metrics["items_total"] == 9
    assert result.metrics["score"] == result.score
    assert result.metrics["failed_items"]
    assert all(item.get("prompt") and item.get("grade")
               for item in result.metrics["failed_items"])
    assert "未据此判定模型替换" in result.summary
    assert result.metrics["score"] <= 100
    assert "limitation" in result.metrics


def test_iq_empty_and_budget_exhaustion_are_missing_not_pass():
    class EmptyClient(FakeClient):
        async def chat(self, req, recorder=None):
            self.calls.append(req)
            return ProbeResponse(ok=False, error="budget exhausted", error_kind="budget")

    result = asyncio.run(IQCheck().run(_context(
        EmptyClient(), budget=Budget(0, 0))))
    assert result.status.value == "inconclusive"
    assert result.metrics["missing_items"]
    assert not result.metrics["completed_items"]


def test_iq_reference_battery_reports_completed_items_and_normalized_score():
    result = asyncio.run(IQCheck().run(_context(FakeClient("healthy"))))
    assert result.requests_used == 9
    assert result.metrics["completed_items"]
    assert result.score is not None
    assert result.metrics["score"] == result.score
    assert result.metrics["max_score"] == 100
    assert "分数" not in result.summary and "得分" not in result.summary
