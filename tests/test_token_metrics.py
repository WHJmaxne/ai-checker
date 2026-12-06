from __future__ import annotations

import asyncio

from aichecker.checks.base import Budget, CheckContext
from aichecker.checks import token_audit as token_audit_module
from aichecker.checks.token_audit import TokenAuditCheck
from aichecker.config import Config
from aichecker.models import ProbeResponse, Protocol, TargetSpec, Usage


def _context(client, *, protocol=Protocol.OPENAI_CHAT):
    return CheckContext(
        spec=TargetSpec(model="claude-3-sonnet", protocol=protocol),
        client=client, cfg=Config({"checks": {}, "thresholds": {}}),
        store=None, budget=Budget(30, 100_000),
    )


def test_prompt_inflation_is_weighted_by_local_tokens_and_does_not_add_cache_subsets(monkeypatch):
    async def identity_probe(_ctx, **_kwargs):
        return {
            "available": True,
            "avg_ratio": 1.5,
            "avg_delta": 50,
            "samples": [
                {"ok": True, "local_tokens": 100, "reported_prompt_tokens": 200,
                 "local_method": "estimate", "cached_tokens": 80,
                 "cache_read_tokens": 80},
                {"ok": True, "local_tokens": 300, "reported_prompt_tokens": 300,
                 "local_method": "estimate", "cached_tokens": 100,
                 "cache_read_tokens": 100},
                {"ok": False, "local_tokens": 500, "reported_prompt_tokens": 900,
                 "local_method": "estimate"},
            ],
        }

    async def completion(_self, _ctx):
        return {"usable": True, "local": 12, "reported": 18, "ratio": 1.5,
                "inflation_percent": 50.0, "local_method": "estimate",
                "estimated": True}

    async def unavailable(_self, _ctx):
        return {"usable": False}

    async def no_cache(_self, _ctx):
        return {"findings": [("cache_audit", "unknown", None)]}

    monkeypatch.setattr(token_audit_module, "tokenizer_identity_probe", identity_probe)
    monkeypatch.setattr(TokenAuditCheck, "_completion_audit", completion)
    monkeypatch.setattr(TokenAuditCheck, "_hidden_overhead", unavailable)
    monkeypatch.setattr(TokenAuditCheck, "_stream_consistency", unavailable)
    monkeypatch.setattr(TokenAuditCheck, "_cache_audit", no_cache)
    result = asyncio.run(TokenAuditCheck().run(_context(object())))

    prompt = result.metrics["prompt_tokens"]
    assert prompt["local_total"] == 400
    assert prompt["reported_total"] == 500
    assert prompt["inflation_percent"] == 25.0
    assert prompt["usable_samples"] == 2
    assert prompt["estimated"] is True
    assert result.metrics["completion_tokens"]["inflation_percent"] == 50.0


def test_estimated_output_measurement_is_usable_and_marked_estimated():
    class Client:
        async def chat(self, _req, recorder=None):
            text = " ".join(f"{index:06x}" for index in range(12))
            return ProbeResponse(ok=True, text=text,
                                 usage=Usage(completion_tokens=20))

    info = asyncio.run(TokenAuditCheck()._completion_audit(_context(Client())))
    assert info["usable"] is True
    assert info["local_method"] == "estimate"
    assert info["estimated"] is True
    assert info["inflation_percent"] is not None


def test_cached_and_cache_read_aliases_are_counted_once():
    class Client:
        async def chat(self, _req, recorder=None):
            return ProbeResponse(
                ok=True, text="ok",
                usage=Usage(prompt_tokens=100, cached_tokens=20,
                            cache_read_tokens=20),
            )

    result = asyncio.run(TokenAuditCheck()._cache_audit(_context(Client())))
    finding = next(entry[2] for entry in result["findings"]
                   if entry[0] == "cache_fake_hit")
    assert "cached/read tokens=20" in finding.detail
    assert "cached/read tokens=40" not in finding.detail


def test_estimated_underreported_tokens_are_not_classified_as_inflation(monkeypatch):
    async def identity_probe(_ctx, **_kwargs):
        return {
            "available": True,
            "samples": [
                {"ok": True, "local_tokens": 1780, "reported_prompt_tokens": 1055,
                 "local_method": "estimate"},
                {"ok": True, "local_tokens": 1780, "reported_prompt_tokens": 1055,
                 "local_method": "estimate"},
            ],
        }

    async def completion(_self, _ctx):
        return {"usable": True, "local": 100, "reported": 60, "ratio": 0.6,
                "inflation_percent": -40.0, "local_method": "estimate",
                "estimated": True}

    async def unavailable(_self, _ctx):
        return {"usable": False}

    async def consistent(_self, _ctx):
        return {"usable": True, "prompt_ratio": 1.0}

    async def no_cache(_self, _ctx):
        return {"findings": [("cache_unique_prefix", "good", None)]}

    monkeypatch.setattr(token_audit_module, "tokenizer_identity_probe", identity_probe)
    monkeypatch.setattr(TokenAuditCheck, "_completion_audit", completion)
    monkeypatch.setattr(TokenAuditCheck, "_hidden_overhead", unavailable)
    monkeypatch.setattr(TokenAuditCheck, "_stream_consistency", consistent)
    monkeypatch.setattr(TokenAuditCheck, "_cache_audit", no_cache)

    result = asyncio.run(TokenAuditCheck().run(_context(object())))

    assert result.status.value == "pass"
    assert result.metrics["signals"]["prompt_inflation"] == "good"
    assert result.metrics["signals"]["completion_inflation"] == "good"
    assert result.metrics["prompt_tokens"]["inflation_percent"] < -40
    assert not result.findings


def test_equal_usage_does_not_hide_missing_stream_text(monkeypatch):
    async def identity_probe(_ctx, **_kwargs):
        return {
            "available": True,
            "samples": [{"ok": True, "local_tokens": 100,
                         "reported_prompt_tokens": 100, "local_method": "exact"}],
        }

    async def completion(_self, _ctx):
        return {"usable": False}

    async def unavailable(_self, _ctx):
        return {"usable": False}

    async def empty_stream(_self, _ctx):
        return {
            "usable": True, "prompt_ratio": 1.0, "completion_ratio": 1.0,
            "stream_prompt": 38, "nonstream_prompt": 38,
            "stream_completion": 24, "nonstream_completion": 24,
            "text_similarity": 0.0, "text_presence_mismatch": True,
            "stream_text_chars": 0, "nonstream_text_chars": 21,
        }

    async def no_cache(_self, _ctx):
        return {"findings": [("cache_unique_prefix", "good", None)]}

    monkeypatch.setattr(token_audit_module, "tokenizer_identity_probe", identity_probe)
    monkeypatch.setattr(TokenAuditCheck, "_completion_audit", completion)
    monkeypatch.setattr(TokenAuditCheck, "_hidden_overhead", unavailable)
    monkeypatch.setattr(TokenAuditCheck, "_stream_consistency", empty_stream)
    monkeypatch.setattr(TokenAuditCheck, "_cache_audit", no_cache)

    result = asyncio.run(TokenAuditCheck().run(_context(object())))

    assert result.status.value == "warn"
    assert result.metrics["signals"]["stream_consistency"] == "warn"
    assert any("流式响应正文缺失" in finding.title for finding in result.findings)
