"""Protocol / cryptographic attestation check (highest evidential tier).

Per the research synthesis, the strongest single piece of evidence that a
relay really talks to the declared vendor is *protocol-level* or
*cryptographic* — it cannot be imitated by a different model:

* Anthropic **thinking signature**: server-encrypted, unforgeable.  Its
  presence (>= 50 chars) is near-proof of a genuine Anthropic backend.
* Anthropic **inference_geo**: emitted by the Anthropic API, absent on
  Bedrock/Vertex.  Presence is a strong genuine-Anthropic anchor.
* Anthropic **rate-limit headers that actually decrement**: maintaining a
  real quota counter is hard to fake; a frozen value is suspicious.
* OpenAI-family **response object shape** (`id` prefix, `system_fingerprint`,
  `service_tier`, request-id headers) — supporting evidence only, because
  relays commonly rewrite ids.

Findings here are graded as 铁证 (strong) when the signal is cryptographic or
protocol-mandatory, and as 弱信号 (info) for shape-only signals.
"""
from __future__ import annotations

import time
from typing import Any

from ..models import ChatMessage, CheckStatus, ProbeRequest, Protocol, Severity
from ..probes.tokenizers import family_of
from .base import Check, CheckContext, register


@register
class ProtocolAttestationCheck(Check):
    check_id = "protocol_attestation"
    title = "协议/加密级取证"
    category = "attestation"
    description = ("Anthropic thinking signature / inference_geo / 限流头动态递减、"
                   "OpenAI 响应对象与请求头形态——不可伪造或协议必备字段的取证")

    async def run(self, ctx: CheckContext):  # type: ignore[override]
        started = time.perf_counter()
        family = ctx.spec.declared_family or family_of(ctx.spec.model)
        protocol = ctx.spec.protocol
        findings: list[Any] = []
        metrics: dict[str, Any] = {"declared_family": family, "protocol": protocol.value}
        signals: dict[str, str] = {}

        if protocol == Protocol.ANTHROPIC_MESSAGES or family == "anthropic":
            await self._anthropic_attestation(ctx, signals, findings, metrics)
        if protocol == Protocol.OPENAI_CHAT or family in ("openai", "unknown"):
            await self._openai_attestation(ctx, signals, findings, metrics)

        bad = [k for k, v in signals.items() if v == "bad"]
        warn = [k for k, v in signals.items() if v == "warn"]
        good = [k for k, v in signals.items() if v == "good"]
        known = len(bad) + len(warn) + len(good)
        if known == 0:
            return self.result(CheckStatus.INCONCLUSIVE, None, 0.2,
                               "未取得协议级证据（请求失败或上游剥离了相关字段）",
                               metrics, findings, started, ctx)

        strong_good = sum(1 for k in good if k in ("thinking_signature", "inference_geo"))
        score = round(100.0 * (len(good) + 0.5 * len(warn)) / known, 2)
        # crypto-grade failure is decisive
        crypto_bad = [k for k in bad if k in ("thinking_signature", "inference_geo_claim")]
        if crypto_bad:
            status = CheckStatus.FAIL
        elif bad or (warn and strong_good == 0):
            status = CheckStatus.WARN
        else:
            status = CheckStatus.PASS
        confidence = min(0.95, 0.35 + 0.15 * known + (0.2 if strong_good else 0))
        summary = (f"协议取证得分 {score}（强证据 {strong_good} 项）；"
                   + "、".join(f"{k}={v}" for k, v in signals.items()))
        metrics["signals"] = signals
        return self.result(status, score, confidence, summary, metrics, findings, started, ctx)

    # ------------------------------------------------------------------
    async def _anthropic_attestation(self, ctx: CheckContext, signals: dict[str, str],
                                     findings: list[Any], metrics: dict[str, Any]) -> None:
        # --- thinking signature (unforgeable) ---------------------------
        thinking_resp = await ctx.chat(ProbeRequest(
            model=ctx.spec.model,
            messages=[ChatMessage(role="user",
                                  content="Solve carefully: what is 23*17+9? Then answer with only the number.")],
            temperature=0.0, max_tokens=3000, purpose="attestation:thinking",
            extra={"raw_body": {"thinking": {"type": "enabled", "budget_tokens": 1024}}},
        ), est_tokens=400)
        signature = ""
        reasoning_tokens = None
        if thinking_resp.ok and isinstance(thinking_resp.raw_response, dict):
            content = thinking_resp.raw_response.get("content")
            if isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "thinking":
                        signature = str(block.get("signature") or "")
        if thinking_resp.ok:
            if len(signature) >= 50:
                signals["thinking_signature"] = "good"
            elif signature or "thinking" in str(thinking_resp.raw_response or "")[:2000]:
                signals["thinking_signature"] = "warn"
                findings.append(self.finding(
                    self.check_id, Severity.MEDIUM, "attestation",
                    "thinking 块存在但缺少有效加密签名",
                    detail=(f"thinking 返回长度 {len(signature)}（官方签名通常 ≥50 字符）。"
                            "可能是中转层截断/重写了 thinking 内容。"),
                    evidence={"signature_len": len(signature),
                              "text": (thinking_resp.text or "")[:200]},
                    weight=0.8,
                ))
            else:
                signals["thinking_signature"] = "warn"
                findings.append(self.finding(
                    self.check_id, Severity.MEDIUM, "attestation",
                    "声明 Claude 家族但未返回 thinking 签名",
                    detail=("开启 thinking 后未取得加密 signature 块。若模型/协议确实支持 thinking，"
                            "缺失签名说明响应被中转层改写；若不支持则此项不适用。"),
                    evidence={"error": thinking_resp.error,
                              "response_keys": list((thinking_resp.raw_response or {}).keys())[:20]},
                    weight=0.7,
                ))
        else:
            metrics["thinking_probe_error"] = thinking_resp.error

        # --- inference_geo / message id / ratelimit headers -------------
        resp = await ctx.chat(ProbeRequest(
            model=ctx.spec.model,
            messages=[ChatMessage(role="user", content="Reply with the word: ok")],
            temperature=0.0, max_tokens=16, purpose="attestation:headers",
        ), est_tokens=64)
        raw = resp.raw_response if isinstance(resp.raw_response, dict) else {}
        headers = resp.response_headers or {}
        metrics["anthropic_response"] = {
            "ok": resp.ok,
            "id": raw.get("id"),
            "has_inference_geo": "inference_geo" in raw,
            "inference_geo": raw.get("inference_geo"),
            "model_reported": resp.model_reported,
            "usage_keys": list((raw.get("usage") or {}).keys()) if isinstance(raw.get("usage"), dict) else [],
        }
        if resp.ok:
            if "inference_geo" in raw:
                signals["inference_geo"] = "good"
            msg_id = str(raw.get("id") or "")
            if msg_id.startswith("msg_"):
                signals["message_id_prefix"] = "good"
            elif msg_id:
                signals["message_id_prefix"] = "warn"
                metrics["message_id_note"] = f"id={msg_id[:40]}（官方为 msg_ 前缀）"

        # ratelimit headers must exist and move
        rl_keys = [k for k in headers if "ratelimit" in k and "remaining" in k]
        metrics["ratelimit_headers"] = {k: headers[k] for k in rl_keys}
        if rl_keys:
            second = await ctx.chat(ProbeRequest(
                model=ctx.spec.model,
                messages=[ChatMessage(role="user", content="Reply with the word: ok")],
                temperature=0.0, max_tokens=16, purpose="attestation:headers2",
            ), est_tokens=64)
            headers2 = second.response_headers or {}
            moved = any(headers2.get(k) != headers.get(k) for k in rl_keys if k in headers2)
            metrics["ratelimit_second"] = {k: headers2.get(k) for k in rl_keys}
            if moved:
                signals["ratelimit_dynamic"] = "good"
            else:
                signals["ratelimit_dynamic"] = "warn"
                findings.append(self.finding(
                    self.check_id, Severity.LOW, "attestation",
                    "限流头数值不随请求变化",
                    detail=("连续两次请求的 anthropic-ratelimit-*-remaining 完全相同。"
                            "真实上游配额会递减；固定值可能是中转层伪造的响应头（弱信号）。"),
                    evidence={"first": metrics["ratelimit_headers"],
                              "second": metrics["ratelimit_second"]},
                    weight=0.4,
                ))

    # ------------------------------------------------------------------
    async def _openai_attestation(self, ctx: CheckContext, signals: dict[str, str],
                                  findings: list[Any], metrics: dict[str, Any]) -> None:
        resp = await ctx.chat(ProbeRequest(
            model=ctx.spec.model,
            messages=[ChatMessage(role="user", content="Reply with the word: ok")],
            temperature=0.0, max_tokens=16, purpose="attestation:openai_shape",
        ), est_tokens=64)
        if not resp.ok or not isinstance(resp.raw_response, dict):
            metrics["openai_probe_error"] = resp.error
            return
        raw = resp.raw_response
        headers = resp.response_headers or {}
        shape = {
            "id": raw.get("id"),
            "object": raw.get("object"),
            "has_system_fingerprint": "system_fingerprint" in raw,
            "system_fingerprint": raw.get("system_fingerprint"),
            "service_tier": raw.get("service_tier"),
            "model_reported": resp.model_reported,
            "request_id_headers": {k: v for k, v in headers.items()
                                   if "request-id" in k or "processing-ms" in k},
        }
        metrics["openai_response"] = shape
        # Vendor-id heuristics: strong only when it clearly belongs to another vendor.
        ident = str(shape["id"] or "")
        if ident:
            if ident.startswith(("chatcmpl-", "cmpl-")):
                signals["id_prefix"] = "good"
            elif ident.startswith(("msg_", "gen-", "resp_", "chatcmpl_")):
                signals["id_prefix"] = "warn"
                metrics["id_prefix_note"] = f"id={ident[:40]} 疑似其他厂商/包装格式"
        if shape["has_system_fingerprint"]:
            signals["system_fingerprint"] = "good"
        foreign = [k for k in headers if k.startswith("anthropic-")]
        if foreign and (ctx.spec.declared_family or family_of(ctx.spec.model)) == "openai":
            signals["foreign_headers"] = "warn"
            findings.append(self.finding(
                self.check_id, Severity.MEDIUM, "attestation",
                "OpenAI 通道出现 Anthropic 专有响应头（疑似中转层聚合）",
                detail=f"响应头包含：{foreign[:6]}。这通常说明请求实际被路由到 Claude 系上游。",
                evidence={"headers": foreign[:10]}, weight=0.7,
            ))
