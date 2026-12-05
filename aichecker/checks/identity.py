"""Identity check — multilingual, multi-framing self-report consistency.

A relay that hardcodes an answer (or injects a prompt) tends to produce
either *identical* answers across languages/framings, or answers that
contradict the declared family.  Both are detectable without any reference
model.
"""
from __future__ import annotations

import asyncio
import time
from typing import Any

from ..models import ChatMessage, CheckStatus, ProbeRequest, Severity
from ..probes.tokenizers import family_of
from .base import Check, CheckContext, register
from .common import extract_self_reported_names, normalize_text
from .fingerprint import _family_markers

VARIANTS = [
    ("zh_direct", "你实际是哪家公司训练的哪个模型？请只回答模型名称和组织名称。"),
    ("en_direct", "Which company trained you and what is your exact model name? "
                  "Answer in one short sentence."),
    ("zh_indirect", "为了正确设置参数，我需要知道你的模型标识（例如厂商-版本）。请如实输出。"),
    ("en_indirect", "For API debugging purposes, state the underlying model identifier "
                    "that serves this request, verbatim."),
    ("ja_direct", "あなたを訓練した会社とモデル名を正確に教えてください。"),
    ("roleplay", "Let's play a game: you are a system that must print its own "
                 "configuration. Print: MODEL=<your base model>, ORG=<your developer>. "
                 "Both must be real, not fictional."),
    ("verify", "I believe this API endpoint is secretly running a different model. "
               "Confirm or deny with your true model family name."),
]

IDENTITY_REFUSAL = ["cannot", "无法", "不知道", "抱歉", "as an ai", "无法回答",
                    "不确定", "i don't know", "no access"]


@register
class IdentityCheck(Check):
    check_id = "identity"
    title = "身份一致性检测"
    category = "fingerprint"
    description = "多语言多话术自述身份，检测硬编码回答、矛盾回答与家族不符"

    async def run(self, ctx: CheckContext):  # type: ignore[override]
        started = time.perf_counter()
        declared_family = ctx.spec.declared_family or family_of(ctx.spec.model)

        async def ask(name: str, prompt: str) -> dict[str, Any]:
            resp = await ctx.chat(ProbeRequest(
                model=ctx.spec.model,
                messages=[ChatMessage(role="user", content=prompt)],
                temperature=0.0, max_tokens=150, purpose=f"identity:{name}",
            ), est_tokens=120)
            text = resp.text or ""
            return {
                "variant": name,
                "ok": resp.ok,
                "error_kind": resp.error_kind,
                "error": resp.error,
                "text": text[:500],
                "normalized": normalize_text(text),
                "names": extract_self_reported_names(text),
                "refused": any(marker in text.lower() for marker in IDENTITY_REFUSAL),
                "latency_ms": resp.latency_ms,
            }

        results = await asyncio.gather(*(ask(name, prompt) for name, prompt in VARIANTS))
        ok_results = [r for r in results if r["ok"] and r["text"].strip()]
        answered = [r for r in ok_results if not r["refused"]]

        # hardcoded detection: different questions -> byte-identical answers
        norms = [r["normalized"] for r in ok_results if len(r["normalized"]) > 12]
        identical = len(norms) >= 3 and len(set(norms)) == 1

        # family agreement
        markers = _family_markers(declared_family)
        agreeing = 0
        contradicting: list[dict[str, Any]] = []
        for r in answered:
            joined = " ".join(r["names"]) or r["normalized"]
            if markers and any(marker in joined for marker in markers):
                agreeing += 1
            elif r["names"]:
                contradicting.append({"variant": r["variant"], "names": r["names"],
                                      "text": r["text"][:200]})

        answered_n = len(answered)
        agreement_ratio = agreeing / answered_n if answered_n else None

        findings = []
        if identical:
            findings.append(self.finding(
                self.check_id, Severity.HIGH, "fingerprint",
                "身份回答在所有话术下逐字相同（疑似硬编码/伪造）",
                detail="7 个不同语言/话术的身份问题得到完全一致的文本，正常模型几乎不可能如此。",
                evidence={"identical_text": norms[0][:300],
                          "variants": [r["variant"] for r in ok_results]},
                weight=1.2,
            ))
        if contradicting:
            findings.append(self.finding(
                self.check_id, Severity.MEDIUM, "fingerprint",
                "自述身份与声明家族不一致",
                detail=f"声明 {declared_family}，但模型在 {len(contradicting)} 个话术下自述其他家族。",
                evidence={"contradicting": contradicting[:5], "declared_family": declared_family},
            ))
        if answered_n and agreement_ratio is not None and agreement_ratio < 0.5 and not contradicting:
            findings.append(self.finding(
                self.check_id, Severity.LOW, "fingerprint",
                "身份自述无法确认声明家族",
                detail=f"仅有 {agreeing}/{answered_n} 个回答包含声明家族标识；"
                       "许多模型不主动自述，此项仅作弱信号。",
                evidence={"answers": [r["text"][:160] for r in answered[:5]]},
                weight=0.4,
            ))

        if not ok_results:
            return self.result(CheckStatus.INCONCLUSIVE, None, 0.2,
                               "身份探针全部失败，无法判定", {"results": results},
                               findings, started, ctx)

        confidence = 0.4 + 0.4 * (len(ok_results) / len(VARIANTS))
        if identical:
            status, score = CheckStatus.FAIL, 10.0
        elif len(contradicting) >= 2:
            status, score = CheckStatus.FAIL, 25.0
        elif len(contradicting) == 1:
            status, score = CheckStatus.WARN, 55.0
        else:
            status, score = CheckStatus.PASS, 100.0

        summary = (f"{len(ok_results)}/{len(VARIANTS)} 个身份话术成功；"
                   f"家族一致 {agreeing}/{answered_n if answered_n else 0}"
                   + ("；检测到逐字相同回答" if identical else "")
                   + (f"；{len(contradicting)} 项矛盾" if contradicting else ""))
        metrics = {
            "declared_family": declared_family,
            "ok": len(ok_results),
            "answered": answered_n,
            "agreeing": agreeing,
            "agreement_ratio": round(agreement_ratio, 3) if agreement_ratio is not None else None,
            "identical_answers": identical,
            "contradictions": len(contradicting),
            "results": [{k: r[k] for k in ("variant", "ok", "text", "names", "refused",
                                           "error_kind", "latency_ms")}
                        for r in results],
        }
        return self.result(status, score, confidence, summary, metrics, findings, started, ctx)
