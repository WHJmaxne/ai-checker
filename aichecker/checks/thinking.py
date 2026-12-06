"""Claude-oriented thinking summary and continuation behavior checks.

This check observes whether thinking metadata is surfaced and whether a
continuation is accepted with the original signature but rejected after a
single-character mutation. A returned signature is not treated as proof of
cryptographic authenticity; the mutation test only measures server-side
continuation validation.
"""
from __future__ import annotations

import re
import time
from typing import Any

from ..models import ChatMessage, CheckStatus, ProbeRequest, Protocol, Severity
from .base import Check, CheckContext, register

_THINKING_PROMPT = (
    "请找出最小的正整数 n，使 n 除以 3 余 2、除以 5 余 3、除以 7 余 2。"
    "请认真思考，并且最后只输出 n。"
)
_CONTINUATION_PROMPT = "继续回答：这个整数除以 5 的余数是多少？只给数字。"


@register
class ThinkingCheck(Check):
    check_id = "thinking"
    title = "Claude 思考与签名续接"
    category = "capability"
    description = "检查 Claude 思考摘要、签名续接、签名修改拒绝及特定型号的温度参数行为"

    async def run(self, ctx: CheckContext):  # type: ignore[override]
        started = time.perf_counter()
        model = str(ctx.spec.model or "")
        lowered = model.lower()
        is_claude = (
            "claude" in lowered
            or ctx.spec.declared_family == "anthropic"
            or ctx.spec.protocol == Protocol.ANTHROPIC_MESSAGES
        )
        if not is_claude:
            return self.result(
                CheckStatus.SKIPPED, None, 0.0,
                "该检查面向 Claude/Anthropic 模型，当前目标不适用。",
                {"model": model, "applicable": False}, [], started, ctx,
            )

        raised_range = bool(re.search(r"opus[-_. ]?5[-_. ]?5(?:\b|$)", lowered))
        maximum = 12 if raised_range else 5
        # The raised range retains a ten-point summary/replay allocation and
        # adds the two-point temperature behavior probe; standard models use
        # the requested compact five-point allocation.
        weights = {"summary": 4, "signature": 2, "original_replay": 2,
                   "modified_rejection": 2, "temperature_rejection": 2} \
            if raised_range else {
                "summary": 2, "signature": 1, "original_replay": 1,
                "modified_rejection": 1, "temperature_rejection": 0,
            }
        metrics: dict[str, Any] = {
            "model": model,
            "applicable": True,
            "raised_range": raised_range,
            "score": 0,
            "max_score": maximum,
            "signals": {},
            "strictness": {
                "original_signature_continuation": "unknown",
                "modified_signature_rejection": "unknown",
            },
        }
        findings = []

        initial = await ctx.chat(ProbeRequest(
            model=model,
            messages=[ChatMessage(role="user", content=_THINKING_PROMPT)],
            temperature=None, max_tokens=4096, purpose="thinking:summary_signature",
            extra={"raw_body": {
                "thinking": {"type": "adaptive", "display": "summarized"},
            }},
        ), est_tokens=700)
        metrics["initial"] = {"ok": initial.ok, "http_status": initial.http_status,
                              "error": initial.error}
        if not initial.ok:
            metrics["verdict"] = "unknown"
            metrics["signals"]["thinking_response"] = "unknown"
            return self.result(
                CheckStatus.INCONCLUSIVE, None, 0.2,
                "思考探针未成功完成，无法判断摘要或签名续接行为。",
                metrics, findings, started, ctx,
            )

        summary, thinking_text, signature, answer = _extract_thinking(initial)
        metrics["summary_length"] = len(summary)
        metrics["thinking_length"] = len(thinking_text)
        metrics["signature_length"] = len(signature)
        metrics["answer_excerpt"] = answer[:160]
        points = 0
        signals: dict[str, str] = metrics["signals"]

        if summary.strip():
            points += weights["summary"]
            signals["summary"] = "present"
        else:
            signals["summary"] = "unknown"

        if signature:
            points += weights["signature"]
            signals["signature"] = "present"
            original = await _signature_continuation(
                ctx, model, thinking_text or summary, signature, answer,
                purpose="thinking:signature_original",
            )
            metrics["original_replay"] = _response_evidence(original)
            if original.ok and original.http_status in (None, 200) and not original.error:
                points += weights["original_replay"]
                signals["original_replay"] = "accepted"
                metrics["strictness"]["original_signature_continuation"] = "accepted"
            else:
                signals["original_replay"] = "rejected_or_unknown"
                metrics["strictness"]["original_signature_continuation"] = "rejected"

            changed_signature = _mutate_signature(signature)
            modified = await _signature_continuation(
                ctx, model, thinking_text or summary, changed_signature, answer,
                purpose="thinking:signature_modified",
            )
            metrics["modified_replay"] = _response_evidence(modified)
            if _is_signature_rejection(modified):
                points += weights["modified_rejection"]
                signals["modified_signature"] = "rejected"
                metrics["strictness"]["modified_signature_rejection"] = "rejected"
            elif modified.ok:
                signals["modified_signature"] = "accepted"
                metrics["strictness"]["modified_signature_rejection"] = "not_enforced"
                findings.append(self.finding(
                    self.check_id, Severity.MEDIUM, "protocol",
                    "修改后的思考签名仍被接受",
                    detail=("续接请求接受了单字符修改的签名；这表明该路径未观察到签名校验，"
                            "但不据此推断原签名是否真实或伪造。"),
                    evidence={"http_status": modified.http_status,
                              "error": modified.error}, weight=0.8,
                ))
            else:
                signals["modified_signature"] = "unknown"
                metrics["strictness"]["modified_signature_rejection"] = "unknown"
        else:
            signals["signature"] = "absent"
            signals["original_replay"] = "not_run"
            signals["modified_signature"] = "not_run"

        if raised_range:
            temperature = await ctx.chat(ProbeRequest(
                model=model,
                messages=[ChatMessage(role="user", content="Reply OK")],
                temperature=0.1, max_tokens=8, purpose="thinking:temperature_0_1",
            ), est_tokens=16)
            metrics["temperature_probe"] = _response_evidence(temperature)
            if _is_deprecated_temperature_rejection(temperature):
                points += weights["temperature_rejection"]
                signals["temperature_0_1"] = "deprecated_rejected"
            elif temperature.ok:
                signals["temperature_0_1"] = "accepted"
            else:
                signals["temperature_0_1"] = "unknown"
        else:
            metrics["temperature_probe"] = "not_applicable"

        metrics["score"] = min(maximum, points)
        metrics["signals"] = signals
        metrics["verdict"] = "observed" if summary or signature else "unknown"
        if not summary and not signature:
            status = CheckStatus.INCONCLUSIVE
            score = None
            confidence = 0.25
            summary_text = "响应中没有可识别的思考摘要或签名，结果未知。"
        else:
            score = round(100.0 * min(maximum, points) / maximum, 2)
            complete = points >= maximum
            status = CheckStatus.PASS if complete else CheckStatus.WARN
            confidence = 0.85 if signature else 0.55
            summary_text = (
                "已观察到思考摘要及签名续接行为。" if complete
                else "已观察到部分思考行为；缺失项不作为签名真实性结论。"
            )
        return self.result(status, score, confidence, summary_text,
                           metrics, findings, started, ctx)


async def _signature_continuation(
    ctx: CheckContext,
    model: str,
    thinking_text: str,
    signature: str,
    answer: str,
    *,
    purpose: str,
):
    # Keep the Anthropic content-block format in raw_body; ProbeClient's
    # raw_body merge supports protocol-specific multimodal/structured payloads.
    assistant_content = [
        {"type": "thinking", "thinking": thinking_text, "signature": signature},
        {"type": "text", "text": answer},
    ]
    raw_body = {
        "thinking": {"type": "adaptive", "display": "summarized"},
        "messages": [
            {"role": "user", "content": _THINKING_PROMPT},
            {"role": "assistant", "content": assistant_content},
            {"role": "user", "content": _CONTINUATION_PROMPT},
        ],
    }
    return await ctx.chat(ProbeRequest(
        model=model,
        # Placeholder messages are replaced by raw_body at the HTTP boundary.
        messages=[ChatMessage(role="user", content=_CONTINUATION_PROMPT)],
        temperature=None, max_tokens=2048, purpose=purpose,
        extra={"raw_body": raw_body},
    ), est_tokens=400)


def _extract_thinking(response: Any) -> tuple[str, str, str, str]:
    raw = response.raw_response if isinstance(response.raw_response, dict) else {}
    blocks = raw.get("content")
    summaries: list[str] = []
    thoughts: list[str] = []
    signature = str(raw.get("signature") or "")
    answer_parts: list[str] = []
    if isinstance(blocks, list):
        for block in blocks:
            if not isinstance(block, dict):
                continue
            block_type = str(block.get("type") or "").lower()
            if block_type in ("thinking", "redacted_thinking", "summary", "thinking_summary"):
                value = block.get("summary") or block.get("thinking") or block.get("text")
                if isinstance(value, str) and value.strip():
                    if block_type in ("summary", "thinking_summary") or block.get("summary"):
                        summaries.append(value.strip())
                    else:
                        # Claude's summarized display is commonly surfaced in a
                        # thinking block; treat that display as the summary too.
                        summaries.append(value.strip())
                        thoughts.append(value.strip())
                if not signature:
                    signature = str(block.get("signature") or "")
            elif block_type == "text" and isinstance(block.get("text"), str):
                answer_parts.append(block["text"])
    summary = "\n".join(summaries)
    thinking_text = "\n".join(thoughts) or summary
    answer = response.text or "\n".join(answer_parts)
    return summary, thinking_text, signature, answer


def _mutate_signature(signature: str) -> str:
    if not signature:
        return signature
    first = "A" if signature[0] != "A" else "B"
    return first + signature[1:]


def _response_evidence(response: Any) -> dict[str, Any]:
    return {"ok": bool(response.ok), "http_status": response.http_status,
            "error": response.error, "error_kind": response.error_kind}


def _is_signature_rejection(response: Any) -> bool:
    if response.http_status != 400:
        return False
    message = " ".join((str(response.error or ""), str(response.text or ""))).lower()
    if any(term in message for term in ("local replay", "local-replay", "replay shim")):
        return False
    return bool(re.search(r"signature|signed|thinking block|thinking signature", message))


def _is_deprecated_temperature_rejection(response: Any) -> bool:
    if response.http_status != 400:
        return False
    message = " ".join((str(response.error or ""), str(response.text or ""))).lower()
    return "temperature" in message and ("deprecated" in message or "not supported" in message)
