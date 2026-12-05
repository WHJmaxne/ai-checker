"""Dilution check — statistical evidence that the served model is not the
declared one (model substitution / "掺水").

Signals
-------
1. capability floor (hard deterministic items, expected tier accuracy)
2. tokenizer identity (reported prompt tokens vs exact local count)
3. response-cache detection (identical output at temperature>0)
4. logprob sanity & entropy (fabricated / dropped logprobs)
5. latency/throughput profile (advisory)
6. drift vs a stored reference profile for the same target
"""
from __future__ import annotations

import asyncio
import time
from typing import Any

from ..models import ChatMessage, CheckStatus, ProbeRequest, Severity
from ..probes.tokenizers import count_or_estimate, family_of
from .base import Check, CheckContext, register
from .common import (
    chi_square_uniform,
    entropy_from_logprobs,
    latency_profile,
    mean,
    repeated_sampling,
    stdev,
    tokenizer_identity_probe,
)
from .grading import grade
from .iq_gen import generate_items
from .tiers import expected_accuracy, infer_tier


_SAMPLING_FORMATS = {"alpha", "beta", "gamma", "delta", "epsilon"}


def _sampling_is_on_format(value: str) -> bool:
    """The sampling probe asks for one of five specific words."""
    return (value or "").strip().lower() in _SAMPLING_FORMATS


@register
class DilutionCheck(Check):
    check_id = "dilution"
    title = "掺水/替换检测"
    category = "dilution"
    description = "能力地板、分词器指纹、缓存行为、logprob 与漂移多信号联合判定模型是否被替换或降级"

    async def run(self, ctx: CheckContext):  # type: ignore[override]
        started = time.perf_counter()
        cfg = ctx.check_cfg(self.check_id)
        declared_tier = ctx.spec.declared_tier or infer_tier(ctx.spec.model)
        family = family_of(ctx.spec.model)
        signals: dict[str, Any] = {}
        findings = []
        evidence_weight_total = 0.0
        evidence_weight_bad = 0.0

        def add_signal(name: str, verdict: str, weight: float, detail: dict[str, Any]) -> None:
            nonlocal evidence_weight_total, evidence_weight_bad
            signals[name] = {"verdict": verdict, "weight": weight, **detail}
            if verdict in ("bad", "warn"):
                evidence_weight_total += weight
                if verdict == "bad":
                    evidence_weight_bad += weight
            elif verdict == "good":
                evidence_weight_total += weight * 0.5

        # ---------------------------------------------------------- 1. floor
        floor_items = generate_items("t3", 1, seed=int(cfg.get("seed") or 424242))
        sample_size = int(cfg.get("floor_items") or 8)
        floor_items = floor_items[:sample_size]
        sem = asyncio.Semaphore(int(cfg.get("concurrency") or 3))
        floor_results: list[dict[str, Any]] = []

        async def floor_one(item: dict[str, Any]) -> None:
            async with sem:
                resp = await ctx.chat(ProbeRequest(
                    model=ctx.spec.model,
                    messages=[ChatMessage(role="user", content=item["prompt"])],
                    temperature=0.0, max_tokens=item.get("max_tokens", 200),
                    purpose=f"dilution_floor:{item['id']}",
                ), est_tokens=200)
                outcome = grade(resp.text or "", item.get("grade") or {})
                floor_results.append({
                    "id": item["id"], "family": item["family"], "ok": resp.ok,
                    "passed": outcome.passed, "detail": outcome.detail,
                    "response": (resp.text or "")[:200],
                })

        if floor_items:
            await asyncio.gather(*(floor_one(i) for i in floor_items))
            graded = [r for r in floor_results if r["passed"] is not None]
            passed = [r for r in graded if r["passed"]]
            acc = len(passed) / len(graded) if graded else None
            expected = expected_accuracy(declared_tier, "t3")
            ratio = (acc / expected) if (acc is not None and expected > 0) else None
            verdict = "good"
            if ratio is not None:
                if ratio < float(ctx.threshold("iq_ratio_fail", 0.6)):
                    verdict = "bad"
                elif ratio < float(ctx.threshold("iq_ratio_warn", 0.85)):
                    verdict = "warn"
            add_signal("capability_floor", verdict, 1.6, {
                "n": len(graded), "passed": len(passed),
                "accuracy": round(acc, 3) if acc is not None else None,
                "expected_for_declared_tier": expected,
                "ratio_vs_expected": round(ratio, 3) if ratio is not None else None,
                "failures": [r for r in graded if not r["passed"]][:5],
            })
            if verdict in ("bad", "warn"):
                findings.append(self.finding(
                    self.check_id,
                    Severity.CRITICAL if verdict == "bad" else Severity.HIGH,
                    "dilution", "困难任务能力低于声明档位",
                    detail=(f"声明档位 {declared_tier} 期望 T3 通过率 {expected:.2f}，"
                            f"实测 {acc:.2f}（{len(passed)}/{len(graded)}）。"),
                    evidence={"failures": [r for r in graded if not r["passed"]][:5]},
                    weight=1.6,
                ))

        # ------------------------------------------------- 2. tokenizer identity
        tok = await tokenizer_identity_probe(ctx, samples=int(cfg.get("tokenizer_samples") or 2))
        if tok.get("available"):
            ratio = tok["avg_ratio"] or 1.0
            tol = float(ctx.threshold("token_delta_tolerance", 0.12))
            verdict = "good"
            if abs(ratio - 1.0) > max(tol, 0.2):
                verdict = "bad"
            elif abs(ratio - 1.0) > tol:
                verdict = "warn"
            add_signal("tokenizer_identity", verdict, 1.0, {
                "avg_ratio": ratio, "avg_delta_tokens": tok.get("avg_delta"),
                "method": tok["samples"][0].get("local_method") if tok.get("samples") else None,
                "detail": "报告输入 token 数与本地精确计数之比；偏离 1.0 说明上游分词器与声明家族不同",
            })
            if verdict != "good":
                findings.append(self.finding(
                    self.check_id, Severity.HIGH, "dilution",
                    "分词器指纹异常（疑似非声明模型）",
                    detail=(f"报告输入 tokens / 本地精确计数 = {ratio:.3f} "
                            f"(期望≈1.0±{tol:.0%})。不同家族的分词器比值通常显著偏离。"),
                    evidence={"samples": tok["samples"]}, weight=1.0,
                ))
        else:
            add_signal("tokenizer_identity", "unknown", 0.0, {
                "reason": "本地无精确分词器或上游未返回 usage"})

        # ------------------------------------------------- 3. cache behaviour
        cache = await repeated_sampling(
            ctx,
            prompt=("Answer with exactly one of the words: alpha, beta, gamma, delta, "
                    "epsilon. Choose one at random each time. Output only the word."),
            n=int(cfg.get("cache_samples") or 12),
            temperature=1.0, max_tokens=8,
        ) if int(cfg.get("cache_samples") or 12) > 1 else {"identical_all": False, "n": 0}
        if cache.get("n"):
            counts = list(cache["counts"].values())
            stat, p = chi_square_uniform(counts)
            identical = cache.get("identical_all")
            top_value = (cache.get("top") or ("", 0))[0]
            # Only an on-format repetition is evidence of caching/transcription;
            # an off-format repeated answer (refusal / "OK") is reported as a
            # weak note instead of an accusation.
            on_format = _sampling_is_on_format(top_value)
            verdict = "good"
            note = ""
            if identical and on_format:
                verdict = "bad"
            elif identical:
                verdict = "warn"
                note = ("多次采样逐字相同，但回答不符合要求的格式"
                        "（可能是拒答或格式不符）——不计为缓存证据")
            add_signal("sampling_behaviour", verdict, 1.2 if verdict == "bad" else 0.4, {
                "identical_all": identical,
                "on_format": on_format,
                "distinct": cache.get("distinct"),
                "n": cache.get("n"),
                "top": cache.get("top"),
                "chi2": round(stat, 2), "p_value": round(p, 4),
                "note": note,
            })
            if identical and on_format:
                findings.append(self.finding(
                    self.check_id, Severity.HIGH, "dilution",
                    "temperature=1.0 下多次采样输出完全一致（疑似响应缓存或转录）",
                    detail=(f"对同一随机选择提示采样 {cache['n']} 次且要求随机选择，"
                            "所有输出逐字相同。真实采样不可能如此；命中面板响应缓存时"
                            "会同时导致计费异常（缓存命中仍按新请求计费）。"),
                    evidence={"counts": cache.get("counts"), "outputs": cache.get("outputs")[:8]},
                    weight=1.2,
                ))

        # --------------------------------- 3b. forced-choice distribution
        dist = await self._distribution_signal(ctx)
        if dist.get("usable"):
            verdict = dist.get("verdict", "info")
            add_signal("forced_choice_distribution", verdict,
                       float(dist.get("weight", 1.0)), dist)
            if verdict == "bad":
                findings.append(self.finding(
                    self.check_id, Severity.HIGH, "dilution",
                    "强制选择分布异常（社区指纹法）",
                    detail=dist.get("summary", ""),
                    evidence=dist, weight=float(dist.get("weight", 1.0)),
                ))
            elif verdict == "warn":
                # 回答不符合探针要求的格式（拒答/格式不符）：只作提示，
                # 不计为造假证据
                findings.append(self.finding(
                    self.check_id, Severity.LOW, "dilution",
                    "强制选择分布无法判定（回答不符合要求格式）",
                    detail=dist.get("summary", ""),
                    evidence=dist, weight=0.3,
                ))

        # ------------------------------------------------- 4. logprob sanity
        if family in ("openai", "deepseek", "qwen", "zhipu", "moonshot", "unknown"):
            lp_resp = await ctx.chat(ProbeRequest(
                model=ctx.spec.model,
                messages=[ChatMessage(role="user",
                                      content="Repeat the following word twice, nothing else: quokka")],
                temperature=0.0, max_tokens=8, logprobs=True, top_logprobs=5,
                purpose="logprob_sanity",
            ), est_tokens=64)
            lp_info: dict[str, Any] = {"returned": bool(lp_resp.logprobs)}
            if lp_resp.logprobs:
                entropies = [entropy_from_logprobs(item.get("top_logprobs") or [])
                             for item in lp_resp.logprobs[:20]]
                lps = [item.get("logprob") for item in lp_resp.logprobs[:20]
                       if isinstance(item.get("logprob"), (int, float))]
                lp_info.update({
                    "tokens": len(lp_resp.logprobs),
                    "entropy_mean": round(mean(entropies), 4) if entropies else None,
                    "entropy_stdev": round(stdev(entropies), 4) if len(entropies) > 1 else None,
                    "logprob_min": min(lps) if lps else None,
                    "logprob_max": max(lps) if lps else None,
                    "all_identical": len(set(round(float(x), 8) for x in lps)) == 1 if lps else False,
                })
                # A position with a single candidate legitimately has entropy 0,
                # so the entropy-flatness rule only applies when the upstream
                # actually returned several candidates per position.
                avg_candidates = mean([len(item.get("top_logprobs") or [])
                                       for item in lp_resp.logprobs[:20]])
                lp_info["avg_candidates_per_position"] = round(avg_candidates, 2)
                fabricated = (bool(lp_info.get("all_identical")) and len(lps) >= 4) or (
                    lp_info.get("entropy_stdev") == 0 and len(entropies) > 3
                    and avg_candidates >= 2)
                verdict = "bad" if fabricated else "good"
                add_signal("logprobs", verdict, 0.9,
                           {**lp_info, "note": "所有 logprob 完全相同 = 伪造签名"})
                if fabricated:
                    findings.append(self.finding(
                        self.check_id, Severity.HIGH, "dilution",
                        "logprobs 疑似伪造（全部相同）",
                        detail="返回的 logprob 值在所有 token 上完全一致，真实模型不可能如此。",
                        evidence=lp_info, weight=0.9,
                    ))
            else:
                if lp_resp.ok:
                    add_signal("logprobs", "warn", 0.4, {
                        "returned": False,
                        "note": "宣称支持但未返回 logprobs（也可能被中转层静默剥离）"})
                else:
                    add_signal("logprobs", "unknown", 0.0,
                               {"error": lp_resp.error, "error_kind": lp_resp.error_kind})

            # reported model field mismatch
            reported_model = (lp_resp.model_reported or "").strip()
            if reported_model and ctx.spec.model:
                if reported_model.lower() != ctx.spec.model.lower():
                    add_signal("reported_model_field", "warn", 0.3,
                               {"requested": ctx.spec.model, "reported": reported_model})

        # ------------------------------------------------- 5. latency profile
        latency = await latency_profile(ctx, samples=int(cfg.get("latency_samples") or 2))
        add_signal("latency_profile", "info", 0.0, latency)

        # ------------------------------------------------- 6. drift vs profile
        profile_drift = None
        try:
            if ctx.store is not None and ctx.spec.id is not None:
                existing = ctx.store.query(
                    "SELECT data FROM profiles WHERE model=? AND source='measured' AND target_id=?",
                    (ctx.spec.model, ctx.spec.id))
                if existing:
                    prev = existing[0]["data"] if isinstance(existing[0]["data"], dict) else {}
                    prev_floor = prev.get("capability_floor", {}).get("accuracy")
                    now_floor = signals.get("capability_floor", {}).get("accuracy")
                    if prev_floor is not None and now_floor is not None:
                        delta = now_floor - prev_floor
                        profile_drift = {"prev_accuracy": prev_floor, "now_accuracy": now_floor,
                                         "delta": round(delta, 3)}
                        if delta < -0.25:
                            add_signal("profile_drift", "bad", 1.2, profile_drift)
                            findings.append(self.finding(
                                self.check_id, Severity.HIGH, "dilution",
                                "与历史基线相比能力骤降（疑似静默换模）",
                                detail=f"同一目标历史 T3 通过率 {prev_floor:.2f} → 本次 {now_floor:.2f}。",
                                evidence=profile_drift, weight=1.2,
                            ))
                        else:
                            add_signal("profile_drift", "good", 0.3, profile_drift)
        except Exception:
            pass

        # ------------------------------------------------- verdict
        bad_weight = sum(s["weight"] for s in signals.values() if s["verdict"] == "bad")
        warn_weight = sum(s["weight"] for s in signals.values() if s["verdict"] == "warn")
        good_weight = sum(s["weight"] for s in signals.values() if s["verdict"] == "good")
        denominator = bad_weight + warn_weight + good_weight
        risk = (bad_weight * 1.0 + warn_weight * 0.5) / denominator if denominator else None
        score = round((1 - risk) * 100, 2) if risk is not None else None

        if denominator == 0:
            status = CheckStatus.INCONCLUSIVE
        elif bad_weight >= 1.5 or (bad_weight >= 1.0 and warn_weight >= 0.5):
            status = CheckStatus.FAIL
        elif bad_weight > 0 or warn_weight >= 0.8:
            status = CheckStatus.WARN
        else:
            status = CheckStatus.PASS

        confidence = min(0.95, 0.3 + 0.1 * sum(1 for s in signals.values()
                                               if s["verdict"] in ("good", "bad")))

        confirmed = [s["verdict"] for s in signals.values()].count("bad")
        summary = (f"掺水风险分 {score if score is not None else 'N/A'}"
                   f"（强信号 {confirmed} 项，弱信号 {int(warn_weight > 0)} 项）；"
                   f"声明档位 {declared_tier}，实测地板 "
                   f"{signals.get('capability_floor', {}).get('accuracy', 'N/A')}")

        # persist measured profile for drift detection over time
        try:
            if ctx.store is not None and ctx.spec.id is not None:
                ctx.store.upsert_profile(
                    model=ctx.spec.model, source="measured", target_id=ctx.spec.id,
                    family=family, version=time.strftime("%Y%m%d%H%M"),
                    data={"capability_floor": signals.get("capability_floor", {}),
                          "tokenizer_identity": signals.get("tokenizer_identity", {}),
                          "sampling_behaviour": signals.get("sampling_behaviour", {}),
                          "latency_profile": latency},
                )
        except Exception:
            pass

        metrics = {
            "score": score,
            "risk": round(risk, 3) if risk is not None else None,
            "declared_tier": declared_tier,
            "signals": signals,
            "profile_drift": profile_drift,
            "floor_results": floor_results,
        }
        return self.result(status, score, confidence, summary, metrics, findings, started, ctx)

    # ------------------------------------------------------------------
    async def _distribution_signal(self, ctx: CheckContext) -> dict[str, Any]:
        """Forced-choice sampling with JS-divergence against optional baselines.

        Reference-free statistics always run; baseline comparison adds the
        strongest version of this community method (see hlwy-ai-checker).
        """
        from ..probes.banks import load_bank
        from .baseline import compare_to_baseline, extract_value, is_substantive

        cfg = ctx.check_cfg(self.check_id)
        probes = [p for p in (load_bank("distribution").get("probes") or [])
                  if isinstance(p, dict)]
        max_probes = int(cfg.get("distribution_probes") or 1)
        cap = int(cfg.get("distribution_samples") or
                  ctx.threshold("distribution_samples", 40))
        results: list[dict[str, Any]] = []
        overall_verdict = "info"
        weight = 0.0
        best_summary = ""

        for probe in probes[:max_probes]:
            samples = min(int(probe.get("samples") or 40), cap)
            counts: dict[str, int] = {}
            raw: list[str] = []
            for _ in range(samples):
                resp = await ctx.chat(ProbeRequest(
                    model=ctx.spec.model,
                    messages=[ChatMessage(role="user", content=str(probe.get("prompt") or ""))],
                    temperature=float(probe.get("temperature") or 1.0),
                    max_tokens=int(probe.get("max_tokens") or 64),
                    purpose=f"distribution:{probe.get('id')}",
                ), est_tokens=64)
                if not resp.ok:
                    continue
                text = (resp.text or "").strip()
                value = extract_value(probe, text)
                raw.append(text[:60])
                counts[value] = counts.get(value, 0) + 1
            n = sum(counts.values())
            if n < max(6, samples // 4):
                results.append({"probe_id": probe.get("id"), "usable": False,
                                "n": n, "note": "有效样本不足"})
                continue
            top_value, top_count = max(counts.items(), key=lambda kv: kv[1])
            stat, p_value = chi_square_uniform(list(counts.values()))
            baseline = compare_to_baseline(str(probe.get("id")), ctx.spec.model, counts)
            entry: dict[str, Any] = {
                "probe_id": probe.get("id"),
                "usable": True,
                "n": n,
                "distinct_values": len(counts),
                "counts": counts,
                "top_value": top_value,
                "top_share": round(top_count / n, 3),
                "chi2": round(stat, 3),
                "p_value": round(p_value, 4),
                "raw_sample": raw[:20],
            }
            verdict = "info"
            reasons: list[str] = []
            substantive = is_substantive(probe, top_value)
            if len(counts) == 1 and n >= 8 and substantive:
                verdict = "bad"
                reasons.append(f"{n} 次采样输出完全相同（{top_value!r}），"
                               "恒温>0 下不可能，疑似响应缓存或转录")
            elif len(counts) == 1 and n >= 8 and not substantive:
                verdict = "warn"
                reasons.append(f"{n} 次采样输出相同但不符合要求的格式（{top_value!r}），"
                               "无法区分缓存与拒答/格式不符，未计为造假证据")
            elif probe.get("mode") == "categorical" and len(counts) <= max(2, n // 12)                     and substantive:
                verdict = "warn"
                reasons.append(f"取值仅 {len(counts)} 种，集中度异常")
            if baseline:
                entry["baseline"] = baseline
                sim = float(baseline.get("similarity") or 0)
                if sim < 0.90:
                    verdict = "bad"
                    reasons.append(f"与基线分布相似度 {sim:.3f} < 0.90"
                                   f"（JS={baseline.get('js_divergence')}）")
                elif sim < 0.96 and verdict == "info":
                    verdict = "warn"
                    reasons.append(f"与基线分布相似度 {sim:.3f} < 0.96")
            entry["verdict"] = verdict
            entry["reasons"] = reasons
            results.append(entry)
            if verdict == "bad":
                overall_verdict = "bad"
                weight = max(weight, 1.3)
            elif verdict == "warn" and overall_verdict != "bad":
                overall_verdict = "warn"
                weight = max(weight, 0.8)
            if reasons and not best_summary:
                best_summary = reasons[0]

        usable = [r for r in results if r.get("usable")]
        if not usable:
            return {"usable": False, "results": results}
        return {
            "usable": True,
            "verdict": overall_verdict if overall_verdict != "info" else "good",
            "weight": weight,
            "summary": best_summary or "分布指标正常（无基线时仅做无参考统计）",
            "results": results,
        }
