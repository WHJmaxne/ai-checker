"""Regressions for the three "未测 / 0 分" complaints on a live relay.

1. cache: reads that start after round 1 on a run-unique prefix are real
   continuity, not missing evidence (OpenAI-style protocols have no write
   counter).
2. billing: zero panel logs cannot produce an unearned pass.
3. iq: reasoning traces that consume the whole output budget must not turn
   into "the model scored 0".
"""
from __future__ import annotations

import asyncio
from typing import Any

from aichecker.checks.base import Budget, CheckContext
from aichecker.checks.billing import BillingCheck
from aichecker.checks.cache import CacheCheck
from aichecker.checks.iq import IQCheck
from aichecker.config import Config
from aichecker.models import (
    ChatMessage,
    CheckStatus,
    ProbeRequest,
    ProbeResponse,
    TargetSpec,
    Usage,
)
from aichecker.probes.tokenizers import count_messages


# --------------------------------------------------------------------------
# 1. cache read pattern without a write counter
# --------------------------------------------------------------------------
class ReadOnlyCacheClient:
    """OpenAI-style relay: cached_tokens from round 2 on, no creation counter."""

    def __init__(self, *, first_round_read: bool = False):
        self.calls: list[ProbeRequest] = []
        self.first_round_read = first_round_read

    async def chat(self, req: ProbeRequest, recorder=None) -> ProbeResponse:
        self.calls.append(req)
        turn = int(req.tags["round"])
        cached = 3840 if (turn > 1 or self.first_round_read) else 0
        usage = Usage(prompt_tokens=3985, completion_tokens=1, total_tokens=3986,
                      cached_tokens=cached)
        return ProbeResponse(ok=True, text=f"noted-{turn}", usage=usage)


def _context(client: Any = None, *, retries: int = 0, **kwargs: Any) -> CheckContext:
    return CheckContext(
        TargetSpec(model="deepseek-v4.1-flash"), client,
        Config({"checks": {}, "thresholds": {},
                "engine": {"retries": retries, "retry_backoff_s": 0}}),
        store=None, budget=Budget(40, 200_000), seed=11, **kwargs)


def test_cache_reads_after_first_round_confirm_continuity_without_write_counter():
    client = ReadOnlyCacheClient()
    result = asyncio.run(CacheCheck().run(_context(client)))

    assert result.status == CheckStatus.PASS
    assert result.metrics["continuity"] == "confirmed"
    assert result.metrics["first_read_round"] == 2
    assert result.metrics["issue"] is None
    assert not result.findings
    assert "未观察到超出此前已发送内容" in result.summary
    assert result.metrics["cache_accounting"]["injection_percent"] == 0


def test_cache_read_on_the_very_first_round_is_still_a_fake_hit():
    client = ReadOnlyCacheClient(first_round_read=True)
    result = asyncio.run(CacheCheck().run(_context(client)))

    assert result.status == CheckStatus.FAIL
    assert result.metrics["issue"] == "read_on_unseen_prefix"


# --------------------------------------------------------------------------
# 2. billing with no panel logs
# --------------------------------------------------------------------------
class FakeStore:
    def __init__(self, records: list[dict[str, Any]]):
        self._records = records

    def list_probe_records(self, run_id: Any, **kwargs: Any) -> list[dict[str, Any]]:
        return list(self._records)


class FakeAdapter:
    def __init__(self, logs: list[dict[str, Any]], pricing: dict[str, Any] | None = None):
        self._logs = logs
        self._pricing = pricing or {}

    async def recent_logs(self, since_ts: float | None = None,
                          limit: int = 500) -> list[dict[str, Any]]:
        return list(self._logs)

    async def pricing_snapshot(self) -> dict[str, Any]:
        return dict(self._pricing)


def _billing_ctx(logs: list[dict[str, Any]],
                 spec_extra: dict[str, Any] | None = None) -> CheckContext:
    records = [{"purpose": "token_audit:x", "ok": True, "model": "gpt-4o-mini",
                "reported_prompt": 10, "reported_completion": 5}]
    # No base_url/api_key → the declared-multiplier lookup is skipped, so the
    # verdict depends only on the panel logs.
    return CheckContext(
        TargetSpec(model="gpt-4o-mini", extra=dict(spec_extra or {})), None,
        Config({"checks": {}, "thresholds": {}}),
        store=FakeStore(records), run_id=1, instance={"id": 7},
        extra={"adapter": FakeAdapter(logs)}, budget=Budget(10, 10_000), seed=3)


def test_billing_without_panel_logs_cancels_instead_of_reporting_an_unmeasured_item():
    result = asyncio.run(BillingCheck().run(_billing_ctx([])))

    # Zero logs means there is nothing to reconcile: the check cancels itself
    # (the runner drops it) instead of showing a permanent "未测" item — and it
    # still never becomes an unearned pass.
    assert result.status == CheckStatus.SKIPPED
    assert result.error == "not_applicable"
    assert result.score is None
    assert result.metrics["signals"]["ghost_requests"] == "unknown"
    assert result.metrics["cancelled"] is True
    assert "已取消账单对账" in result.summary
    assert "reconciliation_limitation" in result.metrics


def test_billing_on_an_upstream_direct_target_explains_the_missing_panel_rows():
    """Direct-probe targets are never served by the panel: say so, don't blame the link."""
    result = asyncio.run(BillingCheck().run(
        _billing_ctx([], spec_extra={"upstream_direct": True})))

    assert result.status == CheckStatus.SKIPPED
    assert result.error == "not_applicable"
    assert "上游直连" in result.summary
    assert "日志为 0 条" not in result.summary


# --------------------------------------------------------------------------
# 3. iq on a reasoning endpoint that eats the output budget
# --------------------------------------------------------------------------
class TruncatingIQClient:
    """First answer is cut off by the token cap; the retry answers properly."""

    def __init__(self, answers: dict[str, str], *, budget: int = 512):
        self.answers = answers
        self.budget = budget
        self.calls: list[ProbeRequest] = []
        self.truncated_once: set[str] = set()

    async def chat(self, req: ProbeRequest, recorder=None) -> ProbeResponse:
        self.calls.append(req)
        limit = int(req.max_tokens or 0)
        if limit <= self.budget and req.purpose not in self.truncated_once:
            self.truncated_once.add(req.purpose)
            return ProbeResponse(
                ok=True, text="", reasoning_text="thinking " * 20, finish_reason="length",
                usage=Usage(prompt_tokens=100, completion_tokens=limit,
                            total_tokens=100 + limit, reasoning_tokens=limit))
        return ProbeResponse(ok=True, text=self.answers[req.purpose],
                             usage=Usage(prompt_tokens=100, completion_tokens=8,
                                         total_tokens=108, reasoning_tokens=0))


def _iq_context(client: Any) -> CheckContext:
    return CheckContext(
        TargetSpec(model="deepseek-v4.1-flash"), client,
        Config({"checks": {"iq": {}}}), store=None, budget=Budget(80, 200_000), seed=91)


def test_iq_retries_truncated_answer_with_a_larger_budget():
    from aichecker.checks.iq_reference import generate_reference_items
    import random

    items = generate_reference_items(random.Random(91))
    answers = {f"iq:{item['id']}": f"最终答案: {item['answer']}" for item in items}
    client = TruncatingIQClient(answers, budget=512)

    result = asyncio.run(IQCheck().run(_iq_context(client)))

    # 9 items + 9 retries after the truncated first attempt
    assert len(client.calls) == 18
    assert result.metrics["missing"] == 0
    assert result.metrics["passed"] == 9
    assert result.status == CheckStatus.PASS
    assert result.score == 100.0


def test_iq_marks_unanswerable_items_as_truncated_and_withholds_the_score():
    class AlwaysTruncated:
        def __init__(self):
            self.calls: list[ProbeRequest] = []

        async def chat(self, req: ProbeRequest, recorder=None) -> ProbeResponse:
            self.calls.append(req)
            limit = int(req.max_tokens or 0)
            return ProbeResponse(
                ok=True, text="", finish_reason="length",
                usage=Usage(prompt_tokens=100, completion_tokens=limit,
                            total_tokens=100 + limit, reasoning_tokens=limit))

    client = AlwaysTruncated()
    result = asyncio.run(IQCheck().run(_iq_context(client)))

    assert result.metrics["missing"] == 9
    assert result.metrics["truncated"] == 9
    assert result.score is None
    assert result.status == CheckStatus.INCONCLUSIVE
    assert "输出截断 9" in result.summary
    reasons = {row.get("reason") for row in result.metrics["per_question"]}
    assert any("reasoning 占满预算" in str(reason) for reason in reasons)
    # the truncation is explained rather than reported as a wrong answer
    assert any("截断" in finding.detail for finding in result.findings)


# --------------------------------------------------------------------------
# 4. dead egress proxy (live: 127.0.0.1:10808 rejecting every CONNECT)
# --------------------------------------------------------------------------
class _ProxyClient:
    """Stands in for the httpx client that goes through the environment proxy."""

    def __init__(self) -> None:
        self.calls = 0

    async def post(self, url: str, headers: Any = None, json: Any = None) -> Any:
        import httpx
        self.calls += 1
        raise httpx.ConnectError("[SSL: UNEXPECTED_EOF_WHILE_READING]")

    async def aclose(self) -> None:
        return None


class _DirectClient:
    def __init__(self) -> None:
        self.calls = 0

    async def post(self, url: str, headers: Any = None, json: Any = None) -> Any:
        import httpx
        self.calls += 1
        return httpx.Response(200, json={
            "model": "gpt-4o-mini",
            "choices": [{"message": {"role": "assistant", "content": "ok"},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 1, "total_tokens": 6},
        })

    async def aclose(self) -> None:
        return None


def _probe_request() -> ProbeRequest:
    return ProbeRequest(model="gpt-4o-mini",
                        messages=[ChatMessage(role="user", content="hi")],
                        max_tokens=8, purpose="proxy-route-test")


def test_dead_proxy_is_bypassed_once_and_the_direct_route_is_reused(monkeypatch):
    from aichecker.probes.client import ProbeClient

    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:10808")
    spec = TargetSpec(base_url="https://relay.example", model="gpt-4o-mini",
                      api_key="sk-test")

    async def scenario() -> tuple[Any, Any, Any]:
        client = ProbeClient(spec, allow_direct_fallback=True)
        await client.__aenter__()
        proxy, direct = _ProxyClient(), _DirectClient()
        client._client, client._direct_client = proxy, direct
        first = await client.chat(_probe_request())
        second = await client.chat(_probe_request())
        await client.__aexit__(None, None, None)
        return first, second, (proxy.calls, direct.calls)

    first, second, calls = asyncio.run(scenario())

    assert first.ok and first.proxy_fallback is True and first.route == "direct"
    assert second.ok and second.route == "direct"
    # the dead proxy is tried once; every later probe goes straight to direct
    assert calls == (1, 2)


def test_proxy_failure_is_reported_when_the_fallback_is_disabled(monkeypatch):
    from aichecker.probes.client import ProbeClient

    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:10808")
    spec = TargetSpec(base_url="https://relay.example", model="gpt-4o-mini",
                      api_key="sk-test")

    async def scenario() -> Any:
        client = ProbeClient(spec, allow_direct_fallback=False)
        await client.__aenter__()
        client._client = _ProxyClient()
        response = await client.chat(_probe_request())
        await client.__aexit__(None, None, None)
        return response

    response = asyncio.run(scenario())

    assert not response.ok
    assert response.error_kind == "network"
    assert response.route == "proxy"
    assert response.proxy_fallback is False


class _GatewayErrorProxyClient:
    """Stands in for a proxy whose upstream node answers 502 quickly."""

    def __init__(self) -> None:
        self.calls = 0

    async def post(self, url: str, headers: Any = None, json: Any = None) -> Any:
        import httpx
        self.calls += 1
        return httpx.Response(502, text="bad gateway")

    async def aclose(self) -> None:
        return None


def test_proxy_gateway_error_falls_back_to_direct_and_stays_there(monkeypatch):
    """A proxy 502 is not proof the relay is down: try direct, then reuse it."""
    from aichecker.probes.client import ProbeClient

    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:10808")
    spec = TargetSpec(base_url="https://relay.example", model="gpt-4o-mini",
                      api_key="sk-test")

    async def scenario() -> tuple[Any, Any, Any]:
        client = ProbeClient(spec, allow_direct_fallback=True)
        await client.__aenter__()
        proxy, direct = _GatewayErrorProxyClient(), _DirectClient()
        client._client, client._direct_client = proxy, direct
        first = await client.chat(_probe_request())
        second = await client.chat(_probe_request())
        await client.__aexit__(None, None, None)
        return first, second, (proxy.calls, direct.calls)

    first, second, calls = asyncio.run(scenario())

    assert first.ok and first.proxy_fallback is True and first.route == "direct"
    assert second.ok and second.route == "direct"
    # one 502 from the proxy, then every later probe goes straight to direct
    assert calls == (1, 2)


def test_repeated_proxy_gateway_errors_do_not_pay_a_direct_attempt_per_probe(monkeypatch):
    """When direct is equally unavailable, the cooldown bounds the extra cost."""
    from aichecker.probes.client import ProbeClient

    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:10808")
    spec = TargetSpec(base_url="https://relay.example", model="gpt-4o-mini",
                      api_key="sk-test")

    class _AlsoDownDirect:
        def __init__(self) -> None:
            self.calls = 0

        async def post(self, url: str, headers: Any = None, json: Any = None) -> Any:
            import httpx
            self.calls += 1
            return httpx.Response(502, text="bad gateway")

        async def aclose(self) -> None:
            return None

    async def scenario() -> tuple[Any, int, int, int]:
        client = ProbeClient(spec, allow_direct_fallback=True,
                             direct_retry_cooldown_s=600.0)
        await client.__aenter__()
        proxy, direct = _GatewayErrorProxyClient(), _AlsoDownDirect()
        client._client, client._direct_client = proxy, direct
        first = await client.chat(_probe_request())
        for _ in range(3):
            await client.chat(_probe_request())
        await client.__aexit__(None, None, None)
        return first, proxy.calls, direct.calls, client._direct_retry_after

    first, proxy_calls, direct_calls, _ = asyncio.run(scenario())

    assert not first.ok and first.error_kind == "http_error"
    assert first.http_status == 502
    # Four probes, but only the first pays the doomed direct attempt.
    assert proxy_calls == 4
    assert direct_calls == 1


# --------------------------------------------------------------------------
# 5. stream comparison when the reasoning trace starves one side
# --------------------------------------------------------------------------
class _PurposeReplies:
    def __init__(self, replies: dict[str, ProbeResponse]):
        self.replies = replies

    async def chat(self, req: ProbeRequest, recorder=None) -> ProbeResponse:
        return self.replies[req.purpose]


def _usage(text: str, *, prompt: int, completion: int, reasoning: int,
           finish: str = "stop") -> ProbeResponse:
    return ProbeResponse(ok=True, text=text, finish_reason=finish,
                         usage=Usage(prompt_tokens=prompt, completion_tokens=completion,
                                     total_tokens=prompt + completion,
                                     reasoning_tokens=reasoning))


def test_stream_comparison_flags_a_starved_side_instead_of_a_body_mismatch():
    from aichecker.checks.token_audit import TokenAuditCheck

    # Non-stream side spent its whole 512-token budget on the reasoning trace.
    client = _PurposeReplies({
        "token_audit:stream": _usage("consistency-check-ok", prompt=42,
                                     completion=22, reasoning=16),
        "token_audit:nonstream": _usage("", prompt=42, completion=512,
                                        reasoning=512, finish="length"),
    })
    ctx = _context(client, retries=0)
    info = asyncio.run(TokenAuditCheck()._stream_consistency(ctx))

    assert info["text_presence_mismatch"] is True
    assert info["mismatch_explained_by_output_cap"] is True
    assert info["cap_limited"] == {"stream": False, "nonstream": True}
    assert info["completion_ratio"] is None
    assert info["output_budget_tokens"] == 512


def test_stream_comparison_keeps_a_genuine_missing_body_as_mismatch():
    from aichecker.checks.token_audit import TokenAuditCheck

    client = _PurposeReplies({
        "token_audit:stream": _usage("consistency-check-ok", prompt=42,
                                     completion=22, reasoning=16),
        # Empty body without hitting the cap: a real protocol difference.
        "token_audit:nonstream": _usage("", prompt=42, completion=1, reasoning=0),
    })
    ctx = _context(client, retries=0)
    info = asyncio.run(TokenAuditCheck()._stream_consistency(ctx))

    assert info["text_presence_mismatch"] is True
    assert info["mismatch_explained_by_output_cap"] is False


# --------------------------------------------------------------------------
# 6. cards must explain a missing number instead of printing 未测
# --------------------------------------------------------------------------
def test_display_cards_carry_a_placeholder_when_the_value_is_unknown():
    from aichecker.engine.reporting import public_result

    billing = public_result({
        "check_id": "billing", "status": "inconclusive",
        "summary": "无法完成账单对账：窗口内面板日志为 0 条",
        "metrics": {"signals": {"ghost_requests": "unknown"},
                    "our_requests": {"total": 31}, "panel_logs": {"total": 0}},
    })["display"]
    assert billing["value"] is None
    assert billing["placeholder"] == "无面板日志，无法对账"

    cache = public_result({
        "check_id": "cache", "status": "inconclusive",
        "summary": "上游没有报告缓存读写计数，缓存连续性未知。",
        "metrics": {"continuity": "unknown", "rounds": []},
    })["display"]
    assert cache["value"] is None
    assert cache["placeholder"] == "缓存字段缺失"


def test_cache_card_shows_the_injection_rate_instead_of_raw_tokens():
    """Headline number mirrors the input/output inflation cards: a percentage."""
    from aichecker.engine.reporting import public_result

    rounds = [
        {"round": 1, "attempted": True, "ok": True, "prompt_tokens": 3965,
         "cache_read_tokens": 0, "cache_creation_tokens": None},
        {"round": 2, "attempted": True, "ok": True, "prompt_tokens": 3985,
         "cache_read_tokens": 3840, "cache_creation_tokens": None},
        {"round": 3, "attempted": True, "ok": True, "prompt_tokens": 4005,
         "cache_read_tokens": 3968, "cache_creation_tokens": None},
    ]
    card = public_result({
        "check_id": "cache", "status": "pass",
        "summary": "随机共享前缀在第 2 轮起被报告为缓存命中，首轮未命中。",
        "metrics": {"continuity": "confirmed", "first_read_round": 2,
                    "protocol": "openai_chat", "rounds": rounds},
    })["display"]

    # Ordinary cache hits are reuse, not injected tokens.
    assert card["label"] == "缓存注入率"
    assert card["unit"] == "%"
    assert card["value"] == 0
    assert card["rows"][0]["label"] == "缓存注入率"
    assert card["rows"][0]["unit"] == "%"
    assert "缓存注入率 0%" in card["detail"]
    # A protocol that never reports a write counter must say so, not print 未测,
    # and the text row must not inherit the card's unit ("≈上游未提供 token").
    writes_row = next(row for row in card["rows"] if "写入" in row["label"])
    assert writes_row["value"] == "上游未提供"
    assert writes_row["unit"] == ""
    first_read_row = next(row for row in card["rows"] if "首次" in row["label"])
    assert first_read_row["value"] == "第 2 轮"
    assert first_read_row["unit"] == ""

    iq = public_result({
        "check_id": "iq", "status": "inconclusive",
        "metrics": {"items_total": 9, "items": [{"state": "missing"}] * 9},
    })["display"]
    assert iq["value"] is None
    assert iq["placeholder"] == "0/9 题获得作答"
