"""IQ / capability check — deterministic auto-graded task battery.

Design goals
------------
* No LLM judge: every item's answer is computed locally, so grading is
  unbiased, free and reproducible.
* Difficulty tiers T1/T2/T3 calibrated so a *frontier* model passes ~all of
  T1/T2 and most of T3, while a small model collapses on T3.
* Runtime-generated items (seeded) in addition to a static bank: the panel
  cannot memorise the question set, and repeated runs stay comparable.

The headline output is an *effective tier* estimate: if a channel declares
`gpt-5` but behaves like a `small` model, that is direct dilution evidence.
"""
from __future__ import annotations

import asyncio
import time
from typing import Any

from ..models import ChatMessage, CheckStatus, ProbeRequest, Severity
from ..probes.banks import load_bank
from .base import Check, CheckContext, register
from .common import sprt_binomial, wilson_ci
from .grading import grade
from .iq_gen import generate_items
from .tiers import declared_family, estimated_tier, expected_accuracy, infer_tier

DEFAULT_PLAN = {"t1": 6, "t2": 10, "t3": 8}      # items per family per tier
_TIER_ORDER = ["frontier", "large", "mid", "small", "unknown"]


@register
class IQCheck(Check):
    check_id = "iq"
    title = "智力检测"
    category = "capability"
    description = "确定性可自动判分的分级任务电池，估计实测能力档位并检测降级/掺水"

    async def run(self, ctx: CheckContext):  # type: ignore[override]
        started = time.perf_counter()
        cfg = ctx.check_cfg(self.check_id)
        plan = dict(DEFAULT_PLAN)
        plan.update({k: int(v) for k, v in (cfg.get("items_per_family") or {}).items() if k in plan})
        seed = int(cfg.get("seed") or 20240101)
        families = cfg.get("families") or None
        concurrency = int(cfg.get("concurrency") or 3)

        declared_tier = ctx.spec.declared_tier or infer_tier(ctx.spec.model)

        items: list[dict[str, Any]] = []
        for difficulty, per_family in plan.items():
            if per_family <= 0:
                continue
            items.extend(generate_items(difficulty, per_family, seed, families))

        # static bank items (hand-curated, cross-run comparable)
        bank = load_bank("iq_static")
        for probe in bank.get("probes", []):
            if isinstance(probe, dict) and probe.get("prompt"):
                items.append({
                    "id": probe.get("id", "static"),
                    "family": probe.get("category", "static"),
                    "difficulty": probe.get("difficulty", "t2"),
                    "prompt": probe["prompt"],
                    "grade": probe.get("grade") or {},
                    "max_tokens": int(probe.get("max_tokens") or 200),
                })

        max_items = int(cfg.get("max_items") or 140)
        if len(items) > max_items:
            # deterministic thinning, stratified by difficulty
            per_tier: dict[str, list[dict]] = {}
            for item in items:
                per_tier.setdefault(item["difficulty"], []).append(item)
            thinned: list[dict] = []
            for tier, group in per_tier.items():
                share = max(1, int(max_items * len(group) / len(items)))
                thinned.extend(group[:share])
            items = thinned[:max_items]

        sem = asyncio.Semaphore(max(1, concurrency))
        results: list[dict[str, Any]] = []

        async def run_item(item: dict[str, Any]) -> None:
            async with sem:
                resp = await ctx.chat(ProbeRequest(
                    model=ctx.spec.model,
                    messages=[ChatMessage(role="user", content=item["prompt"])],
                    temperature=0.0, max_tokens=item.get("max_tokens", 200),
                    purpose=f"iq:{item['id']}", tags={"item": item["id"]},
                ), est_tokens=item.get("max_tokens", 200))
                outcome = grade(resp.text or "", item.get("grade") or {},
                                finish_reason=resp.finish_reason)
                results.append({
                    "id": item["id"],
                    "family": item["family"],
                    "difficulty": item["difficulty"],
                    "ok": resp.ok,
                    "error_kind": resp.error_kind,
                    "error": resp.error,
                    "passed": outcome.passed,
                    "detail": outcome.detail,
                    "extracted": outcome.extracted,
                    "response": (resp.text or "")[:300],
                    "finish_reason": resp.finish_reason,
                })

        await asyncio.gather(*(run_item(item) for item in items))

        # ---- aggregate -------------------------------------------------
        by_difficulty: dict[str, dict[str, Any]] = {}
        for difficulty in ("t1", "t2", "t3", "static"):
            group = [r for r in results if r["difficulty"] == difficulty and r["passed"] is not None]
            if not group:
                continue
            passed = [r for r in group if r["passed"]]
            lo, hi = wilson_ci(len(passed), len(group))
            by_difficulty[difficulty] = {
                "n": len(group),
                "passed": len(passed),
                "accuracy": round(len(passed) / len(group), 4),
                "ci95": [round(lo, 3), round(hi, 3)],
            }

        accuracy_map = {k: v["accuracy"] for k, v in by_difficulty.items() if k in ("t1", "t2", "t3")}
        effective_tier = estimated_tier(accuracy_map) if accuracy_map else "unknown"

        # per-tier expectation ratio against declared tier
        ratios: dict[str, float] = {}
        for difficulty, stats in by_difficulty.items():
            if difficulty == "static":
                continue
            expected = expected_accuracy(declared_tier, difficulty)
            if expected > 0:
                ratios[difficulty] = round(stats["accuracy"] / expected, 3)

        # SPRT on the hardest tier with data
        sprt_decision = "continue"
        sprt_tier = ""
        for difficulty in ("t3", "t2"):
            stats = by_difficulty.get(difficulty)
            if not stats or stats["n"] < 6:
                continue
            expected = expected_accuracy(declared_tier, difficulty)
            sprt_decision = sprt_binomial(
                stats["passed"], stats["n"],
                p0=max(0.05, expected * 0.92), p1=max(0.02, expected * 0.55),
                alpha=float(ctx.threshold("alpha", 0.05)), beta=0.2,
            )
            sprt_tier = difficulty
            break

        failures_by_family: dict[str, dict[str, int]] = {}
        for r in results:
            if r["passed"] is None:
                continue
            entry = failures_by_family.setdefault(r["family"], {"fail": 0, "total": 0})
            entry["total"] += 1
            if not r["passed"]:
                entry["fail"] += 1

        # ---- verdict ---------------------------------------------------
        findings = []
        warn_ratio = float(ctx.threshold("iq_ratio_warn", 0.85))
        fail_ratio = float(ctx.threshold("iq_ratio_fail", 0.6))
        hard_ratio = ratios.get("t3") or ratios.get("t2") or 1.0

        tier_index = {t: i for i, t in enumerate(_TIER_ORDER)}
        tier_drop = 0
        if effective_tier in tier_index and declared_tier in tier_index:
            tier_drop = tier_index[effective_tier] - tier_index[declared_tier]

        if hard_ratio < fail_ratio or tier_drop >= 2:
            findings.append(self.finding(
                self.check_id, Severity.CRITICAL, "dilution",
                "实测能力显著低于声明档位（强烈掺水信号）",
                detail=(f"声明档位 {declared_tier}，困难题通过率 {hard_ratio:.2f}×期望；"
                        f"实测能力档位约 {effective_tier}，SPRT={sprt_decision}({sprt_tier})。"),
                evidence={"by_difficulty": by_difficulty, "ratios": ratios,
                          "effective_tier": effective_tier, "declared_tier": declared_tier,
                          "sprt": {"decision": sprt_decision, "tier": sprt_tier}},
                weight=1.6,
            ))
        elif hard_ratio < warn_ratio or tier_drop == 1:
            findings.append(self.finding(
                self.check_id, Severity.HIGH, "dilution",
                "实测能力低于声明档位",
                detail=(f"声明 {declared_tier}，实测约 {effective_tier}；"
                        f"困难题通过率 {hard_ratio:.2f}×期望。"),
                evidence={"by_difficulty": by_difficulty, "ratios": ratios},
                weight=1.2,
            ))

        total_determinate = sum(v["n"] for v in by_difficulty.values())
        total_passed = sum(v["passed"] for v in by_difficulty.values())
        if total_determinate == 0:
            return self.result(CheckStatus.INCONCLUSIVE, None, 0.2,
                               "没有任何可判分的智力题返回", {"results": results},
                               findings, started, ctx)
        if total_passed == 0:
            findings.append(self.finding(
                self.check_id, Severity.CRITICAL, "capability",
                "全部智力题失败",
                detail="所有确定性任务（含最简单的 T1）均未通过，模型可能被替换为远弱模型或存在响应改写。",
                evidence={"by_difficulty": by_difficulty}, weight=1.5,
            ))

        overall_acc = total_passed / total_determinate
        score = round(100.0 * overall_acc, 2)
        status = CheckStatus.PASS
        if score < float(cfg.get("score_fail_below") or 55) or tier_drop >= 2:
            status = CheckStatus.FAIL
        elif score < float(cfg.get("score_warn_below") or 78) or tier_drop == 1:
            status = CheckStatus.WARN
        confidence = min(0.95, 0.35 + 0.6 * min(1.0, total_determinate / 60))

        summary = (f"总分 {score:.0f}（{total_passed}/{total_determinate}）；"
                   f"声明档位 {declared_tier}，实测档位 {effective_tier}；"
                   + "、".join(f"{k} {v['passed']}/{v['n']}" for k, v in sorted(by_difficulty.items())))
        metrics = {
            "score": score,
            "declared_tier": declared_tier,
            "effective_tier": effective_tier,
            "declared_family": declared_family(ctx.spec.model, ctx.spec.declared_family),
            "by_difficulty": by_difficulty,
            "expectation_ratios": ratios,
            "sprt": {"decision": sprt_decision, "tier": sprt_tier},
            "failures_by_family": failures_by_family,
            "items_total": len(results),
            "failed_items": [
                {"id": r["id"], "difficulty": r["difficulty"], "detail": r["detail"],
                 "response": r["response"]}
                for r in results if r["passed"] is False
            ][:40],
        }
        return self.result(status, score, confidence, summary, metrics, findings, started, ctx)
