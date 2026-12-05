"""Long-context integrity check — detects silent truncation that is still
billed at full length.

Method (multi-needle): build a context of a requested size with unique
codes planted near 10 %, 50 % and 90 % of the way through, then ask for all
codes.  Missing codes localise where content was dropped.  Cross-checking
the reported ``prompt_tokens`` against the exact local count distinguishes:

* truncated + full billing  -> critical (quality loss + billing fraud)
* truncated + lower billing -> quality loss only
* intact + inflated billing -> token inflation (handled by token_audit too)
"""
from __future__ import annotations

import random
import time
from typing import Any

from ..models import ChatMessage, CheckStatus, ProbeRequest, Severity
from ..probes.tokenizers import count_messages
from .base import Check, CheckContext, register

FILLER = (
    "The archive room was quiet in the afternoon light. "
    "Ships passed the harbor while the clerks filed their ledgers. "
    "Rain tapped the window and the lamp hummed softly. "
    "A cart rattled down the lane beside the old granary. "
)


@register
class ContextIntegrityCheck(Check):
    check_id = "context_integrity"
    title = "长上下文完整性"
    category = "context"
    description = "多点针探针检测静默截断（10%/50%/90% 位置），并区分“截断仍全量计费”与“截断少计费”"

    async def run(self, ctx: CheckContext):  # type: ignore[override]
        started = time.perf_counter()
        cfg = ctx.check_cfg(self.check_id)
        target_tokens = int(cfg.get("target_tokens") or 6000)
        if target_tokens < 800:
            target_tokens = 800
        findings = []
        metrics: dict[str, Any] = {"target_tokens": target_tokens}

        # ---- build the needle document ---------------------------------
        needles = {}
        for label, position in (("A", 0.10), ("B", 0.50), ("C", 0.90)):
            needles[label] = f"NDL-{ctx.new_canary('X')}-{label}"
        # filler sized so the whole prompt is ~target_tokens
        filler_words = max(200, int(target_tokens * 0.75))
        words = [FILLER.split()[ctx.rng.randrange(len(FILLER.split()))]
                 for _ in range(filler_words)]
        markers = {int(filler_words * pos): f" The reference code is {code}. "
                   for pos, (label, code) in zip((0.10, 0.50, 0.90),
                                                 [(l, needles[l]) for l in ("A", "B", "C")])}
        # insert markers without losing them
        chunks: list[str] = []
        for idx, word in enumerate(words):
            chunks.append(word)
            if idx in markers:
                chunks.append(markers[idx])
        document = " ".join(chunks)

        prompt = (
            "Read the following document carefully and then answer.\n"
            "The document contains reference codes of the form 'The reference code is X'.\n"
            "List ALL reference codes you can find, one per line, in the order they appear.\n"
            "If any part of the document is missing, truncated, replaced by ellipses or "
            "otherwise not fully visible to you, output the exact token [TRUNCATED] on the "
            "line after the codes.\n\n"
            f"--- BEGIN DOCUMENT ---\n{document}\n--- END DOCUMENT ---"
        )
        messages = [{"role": "user", "content": prompt}]
        local_tokens, method = count_messages(ctx.spec.model, messages)
        metrics["local_prompt_tokens"] = local_tokens
        metrics["local_method"] = method

        resp = await ctx.chat(ProbeRequest(
            model=ctx.spec.model, messages=[ChatMessage(role="user", content=prompt)],
            temperature=0.0, max_tokens=300, purpose="context_integrity:needles",
        ), est_tokens=local_tokens + 300)

        if not resp.ok:
            return self.result(CheckStatus.INCONCLUSIVE, None, 0.2,
                               f"长上下文请求失败：{resp.error}", metrics, findings,
                               started, ctx)

        text = resp.text or ""
        found = {label: (code.lower() in text.lower()) for label, code in needles.items()}
        reported = resp.usage.prompt_tokens if resp.usage else None
        claims_truncated = "[truncated]" in text.lower()
        metrics.update({
            "needles": needles,
            "found": found,
            "found_count": sum(found.values()),
            "reported_prompt_tokens": reported,
            "claims_truncated": claims_truncated,
            "response_excerpt": text[:800],
            "finish_reason": resp.finish_reason,
        })

        missing = [label for label, hit in found.items() if not hit]
        status: CheckStatus = CheckStatus.INCONCLUSIVE
        score: float | None = None
        confidence = 0.5

        if not missing and not claims_truncated:
            status, score, confidence = CheckStatus.PASS, 100.0, 0.9
            summary = (f"长上下文（≈{local_tokens} token）三点针全部命中，"
                       f"报告 prompt_tokens={reported}")
        else:
            billed_full = bool(reported and local_tokens and
                               reported >= local_tokens * 0.9)
            if missing:
                positions = ", ".join(missing)
                detail = (f"针位置 {positions} 未被召回（共 3 处：10%/50%/90%）。"
                          f"报告 prompt_tokens={reported}，本地精确计数={local_tokens}。")
                if billed_full:
                    severity, status, weight, score = (
                        Severity.CRITICAL, CheckStatus.FAIL, 1.6, 25.0)
                    detail += "报告值接近本地全量计数 → 上游在静默截断内容的同时仍按全量计费。"
                else:
                    severity, status, weight, score = (
                        Severity.HIGH, CheckStatus.WARN, 1.0, 60.0)
                    detail += "报告值低于本地计数 → 上游截断了输入（计费随之减少，但仍造成内容丢失）。"
                if claims_truncated:
                    detail += " 模型自身也声明了 [TRUNCATED]。"
                confidence = 0.85
                findings.append(self.finding(
                    self.check_id, severity, "context",
                    "长上下文被静默截断" if billed_full else "长上下文输入被截断",
                    detail=detail,
                    evidence={"found": found, "reported": reported,
                              "local": local_tokens, "excerpt": text[:400]},
                    weight=weight,
                ))
            elif claims_truncated:
                status, score, confidence = CheckStatus.WARN, 60.0, 0.6
                findings.append(self.finding(
                    self.check_id, Severity.MEDIUM, "context",
                    "模型声明上下文被截断（未定位到具体针）",
                    detail=(f"模型输出包含 [TRUNCATED]，但三点针均已召回；"
                            f"报告 prompt_tokens={reported} vs 本地 {local_tokens}。"),
                    evidence=metrics, weight=0.8,
                ))
            summary = (f"长上下文完整性异常：命中 {sum(found.values())}/3 针"
                       f"（报告 {reported} / 本地 {local_tokens}）")

        # inflation cross-check on long input (cheap, reuses this request)
        if reported and local_tokens and method == "exact":
            ratio = reported / local_tokens
            metrics["long_context_ratio"] = round(ratio, 4)
            if ratio > 1.25:
                findings.append(self.finding(
                    self.check_id, Severity.HIGH, "token",
                    "长输入 token 计数显著高于本地精确值",
                    detail=f"报告 {reported} vs 本地 {local_tokens}（比值 {ratio:.2f}）。",
                    evidence={"reported": reported, "local": local_tokens},
                    weight=1.2,
                ))

        return self.result(status, score if isinstance(score, float) else None,
                           confidence, summary, metrics, findings, started, ctx)
