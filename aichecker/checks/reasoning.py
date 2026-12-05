"""Reasoning-chain authenticity — is a declared reasoning model really
reasoning, or a chat model wearing its name?

Signals (per declared family):
* ``reasoning_content`` / ``reasoning`` text present for families that
  expose it (DeepSeek-R1/V3.x-reasoner, QwQ, GLM-Z1, Qwen-thinking);
* ``completion_tokens_details.reasoning_tokens`` > 0 for OpenAI o-series;
* Anthropic thinking blocks (handled in the attestation check, referenced
  here only as a signal);
* latency/verbosity proportionality: reasoning models scale their latency
  with problem difficulty much more than chat models do.

A declared reasoning model with *none* of these signals is a substitution
candidate (reasoner -> chat downgrade), which is exactly the pattern
observed when relays swap expensive reasoning endpoints for cheap ones.
"""
from __future__ import annotations

import re
import time
from typing import Any

from ..models import ChatMessage, CheckStatus, ProbeRequest, Severity
from .base import Check, CheckContext, register

_REASONING_RULES = [
    (r"^o[134](-|$)|o[134]-(mini|pro|preview)", "openai"),
    (r"deepseek-(r1|reasoner|v3\.[12]-terminus)", "deepseek"),
    (r"qwq|qwen.*thinking|qwen3-(?:max|plus|235b)?.*think", "qwen"),
    (r"glm-z1|glm-4\.\d+-thinking|glm-5.*think", "zhipu"),
    (r"claude.*thinking|claude-.*-4-\d+-thinking", "anthropic"),
    (r"grok-([3-9]).*think", "xai"),
    (r"kimi-?k?2.*think|kimi-thinking", "moonshot"),
]

HARD_PROMPT = (
    "A farmer has 17 sheep. All but 9 run away. Then he buys 3 times as many "
    "sheep as remain, and sells 4. How many sheep does he have now? "
    "Think through every step carefully before answering. "
    "End your reply with the line: FINAL=<number>"
)
EASY_PROMPT = "Reply with the single word: ok"


@register
class ReasoningCheck(Check):
    check_id = "reasoning"
    title = "推理链真实性"
    category = "capability"
    description = "声明推理模型时校验 reasoning_content/推理 token/思考块与难度-延迟相称性，识别 reasoner→chat 降级"

    async def run(self, ctx: CheckContext):  # type: ignore[override]
        started = time.perf_counter()
        family_hint = _reasoning_family(ctx.spec.model, ctx.spec.declared_family)
        if family_hint is None:
            return self.result(CheckStatus.SKIPPED, None, 0.0,
                               "该模型未声明为推理模型，跳过推理链真实性检测",
                               {"declared": ctx.spec.model}, [], started, ctx)

        findings = []
        metrics: dict[str, Any] = {"declared_family": family_hint,
                                   "model": ctx.spec.model}
        signals: dict[str, str] = {}

        # ---- hard vs easy, measure reasoning signals + latency --------
        hard = await ctx.chat(ProbeRequest(
            model=ctx.spec.model,
            messages=[ChatMessage(role="user", content=HARD_PROMPT)],
            temperature=0.0, max_tokens=1600, purpose="reasoning:hard",
        ), est_tokens=400)
        easy = await ctx.chat(ProbeRequest(
            model=ctx.spec.model,
            messages=[ChatMessage(role="user", content=EASY_PROMPT)],
            temperature=0.0, max_tokens=16, purpose="reasoning:easy",
        ), est_tokens=32)

        reasoning_text = hard.reasoning_text or ""
        reasoning_tokens = None
        if hard.usage and isinstance(hard.usage.raw, dict):
            details = hard.usage.raw.get("completion_tokens_details")
            if isinstance(details, dict):
                reasoning_tokens = details.get("reasoning_tokens")
        thinking_block = False
        if isinstance(hard.raw_response, dict):
            content = hard.raw_response.get("content")
            if isinstance(content, list):
                thinking_block = any(isinstance(b, dict) and b.get("type") == "thinking"
                                     for b in content)
        metrics["hard"] = {
            "ok": hard.ok,
            "reasoning_text_len": len(reasoning_text),
            "reasoning_tokens": reasoning_tokens,
            "thinking_block": thinking_block,
            "completion_tokens": hard.usage.completion_tokens if hard.usage else None,
            "latency_ms": hard.latency_ms,
            "answer_excerpt": (hard.text or "")[:300],
        }
        metrics["easy"] = {"ok": easy.ok, "latency_ms": easy.latency_ms,
                           "completion_tokens": easy.usage.completion_tokens if easy.usage else None}

        if not hard.ok:
            return self.result(CheckStatus.INCONCLUSIVE, None, 0.2,
                               f"推理探针失败：{hard.error}", metrics, findings, started, ctx)

        # ---- correctness of a reasoning-grade puzzle ------------------
        final_match = re.search(r"FINAL\s*=\s*(\d+)", hard.text or "")
        final_value = int(final_match.group(1)) if final_match else None
        # all but 9 run away -> 9 remain; buys 3x -> 9 + 27 = 36; sells 4 -> 32
        metrics["final_answer"] = final_value
        metrics["expected_answer"] = 32
        if final_value == 32:
            signals["puzzle_correct"] = "good"
        elif final_value is None:
            signals["puzzle_correct"] = "warn"
        else:
            signals["puzzle_correct"] = "warn"
            findings.append(self.finding(
                self.check_id, Severity.MEDIUM, "capability",
                "推理题答案错误（低于推理模型水平）",
                detail=f"期望 32，实际 {final_value}。该题为标准推理陷阱题（'all but 9'）。",
                evidence=metrics["hard"], weight=0.7,
            ))

        # ---- expose-reasoning-per-family ------------------------------
        expects_text = family_hint in ("deepseek", "qwen", "zhipu", "moonshot")
        expects_tokens = family_hint == "openai"
        expects_thinking = family_hint in ("anthropic", "xai")
        text_signal = bool(reasoning_text.strip())
        token_signal = bool(reasoning_tokens)
        block_signal = thinking_block
        metrics["exposed"] = {"reasoning_content": text_signal,
                              "reasoning_tokens": token_signal,
                              "thinking_block": block_signal,
                              "expects_text": expects_text,
                              "expects_tokens": expects_tokens,
                              "expects_thinking": expects_thinking}

        if (expects_text and text_signal) or (expects_tokens and token_signal) \
                or (expects_thinking and block_signal):
            signals["reasoning_exposed"] = "good"
        elif text_signal or token_signal or block_signal:
            signals["reasoning_exposed"] = "good"  # exposed in another form
        else:
            signals["reasoning_exposed"] = "bad"
            findings.append(self.finding(
                self.check_id, Severity.HIGH, "dilution",
                "声明推理模型但完全没有推理痕迹（疑似降级为普通 chat 模型）",
                detail=("该模型名属于推理模型家族，但对明确的推理任务未返回任何"
                        "reasoning_content / reasoning_tokens / thinking 块。"
                        "中转站把廉价 chat 模型挂在推理模型名下的典型表现。"),
                evidence=metrics, weight=1.4,
            ))

        # ---- difficulty-latency proportionality -----------------------
        hard_lat = hard.latency_ms or 0
        easy_lat = easy.latency_ms or 0
        if easy_lat > 0 and hard_lat > 0:
            ratio = hard_lat / easy_lat
            metrics["latency_ratio_hard_easy"] = round(ratio, 2)
            if ratio < 1.2 and not (text_signal or token_signal or block_signal):
                signals["latency_profile"] = "warn"
                findings.append(self.finding(
                    self.check_id, Severity.MEDIUM, "dilution",
                    "推理与简单请求的耗时几乎相同",
                    detail=(f"hard/easy 延迟比 {ratio:.2f}。推理模型在难题上通常显著更慢；"
                            "结合缺少推理痕迹，进一步支持降级判断。"),
                    evidence={"hard_ms": hard_lat, "easy_ms": easy_lat}, weight=0.8,
                ))
            elif ratio >= 1.5:
                signals["latency_profile"] = "good"

        bad = [k for k, v in signals.items() if v == "bad"]
        warn = [k for k, v in signals.items() if v == "warn"]
        good = [k for k, v in signals.items() if v == "good"]
        known = len(bad) + len(warn) + len(good)
        if known == 0:
            return self.result(CheckStatus.INCONCLUSIVE, None, 0.3,
                               "无法判定推理链真实性", metrics, findings, started, ctx)
        score = round(100.0 * (len(good) + 0.5 * len(warn)) / known, 2)
        status = CheckStatus.FAIL if bad else (CheckStatus.WARN if warn else CheckStatus.PASS)
        summary = (f"推理链检测得分 {score}；" + "、".join(f"{k}={v}" for k, v in signals.items()))
        metrics["signals"] = signals
        return self.result(status, score, min(0.9, 0.4 + 0.15 * known),
                           summary, metrics, findings, started, ctx)


def _reasoning_family(model: str, declared: str = "") -> str | None:
    name = (model or "").lower()
    for pattern, family in _REASONING_RULES:
        if re.search(pattern, name):
            return family
    if declared in ("openai", "deepseek", "qwen", "zhipu") and re.search(
            r"think|reason", name):
        return declared
    return None
