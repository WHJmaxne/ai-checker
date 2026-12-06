"""Numerical model attribution with a conservative behavioral fallback.

An exact bank entry enables numeric attribution; unknown models use the local
behavior probes. Neither self-report nor compatibility fields prove identity.
"""
from __future__ import annotations

import asyncio
import time
from typing import Any

from ..models import ChatMessage, CheckStatus, ProbeRequest, Severity
from ..probes.banks import load_bank
from ..probes.numeric_fingerprint import (
    attribute as attribute_numeric,
    find_numeric_reference,
    generate_challenges,
    parse_number_group,
    usable as numeric_usable,
)
from ..probes.tokenizers import family_of
from .base import Check, CheckContext, register
from .common import extract_self_reported_names
from .grading import grade


@register
class FingerprintCheck(Check):
    check_id = "fingerprint"
    title = "模型行为指纹"
    category = "fingerprint"
    description = "用少量可复现行为题记录模型家族线索，不宣称精确型号验证"

    async def run(self, ctx: CheckContext):  # type: ignore[override]
        started = time.perf_counter()
        mark = ctx.probe_mark()
        cfg = ctx.check_cfg(self.check_id)
        declared_family = ctx.spec.declared_family or family_of(ctx.spec.model)
        numeric_reference = (None if cfg.get("numeric_attribution") is False
                             else find_numeric_reference(ctx.spec.model))
        if numeric_reference is not None:
            return await self._run_numeric(ctx, started, declared_family,
                                           numeric_reference, mark)
        mode = str(cfg.get("mode") or "core").lower()
        extended = mode in {"extended", "full"}
        max_probes = int(cfg.get("max_probes") or (18 if extended else 10))

        bank = load_bank("fingerprint")
        probes = _select_probes(
            [p for p in bank.get("probes", []) if isinstance(p, dict)],
            declared_family,
            max_probes,
            extended=extended,
            include_identity=cfg.get("include_identity_clue") is not False,
        )

        async def run_one(probe: dict[str, Any]) -> dict[str, Any]:
            probe_id = str(probe.get("id") or "unknown")
            try:
                params = probe.get("params") or {}
                messages: list[ChatMessage] = []
                if probe.get("system"):
                    messages.append(ChatMessage(role="system", content=str(probe["system"])))
                messages.append(ChatMessage(role="user", content=str(probe.get("prompt") or "")))
                resp = await ctx.chat(ProbeRequest(
                    model=ctx.spec.model,
                    messages=messages,
                    temperature=params.get("temperature", 0.0),
                    max_tokens=int(params.get("max_tokens") or 120),
                    top_p=params.get("top_p"),
                    stop=params.get("stop"),
                    purpose=f"fingerprint:{probe_id}",
                    tags={"probe_id": probe_id},
                ), est_tokens=200)
                text = (resp.text or "").strip()
                # regex_none and similar graders can otherwise treat an empty
                # response as a pass.  Empty/failed calls are always missing.
                if not resp.ok or not text:
                    return {
                        "probe_id": probe_id,
                        "category": str(probe.get("category") or "misc"),
                        "passed": False,
                        "available": False,
                        "reason": resp.error or "empty response",
                        "error_kind": resp.error_kind,
                        "response_excerpt": text[:400],
                        "self_reported": [],
                        "reported_model": resp.model_reported or "",
                    }
                outcome = grade(text, probe.get("grade") or {},
                                raw=resp.raw_response, finish_reason=resp.finish_reason)
                passed = outcome.passed is True
                return {
                    "probe_id": probe_id,
                    "category": str(probe.get("category") or "misc"),
                    "passed": passed,
                    "available": outcome.passed is not None,
                    "mismatch": bool(probe.get("mismatch", False)),
                    "severity": str(probe.get("severity") or "low"),
                    "detail": outcome.detail,
                    "extracted": outcome.extracted,
                    "response_excerpt": text[:400],
                    # These two fields are clues only.  They never create a
                    # mismatch finding by themselves.
                    "self_reported": extract_self_reported_names(text),
                    "reported_model": resp.model_reported or "",
                    "latency_ms": resp.latency_ms,
                }
            except Exception as exc:
                return {
                    "probe_id": probe_id,
                    "category": str(probe.get("category") or "misc"),
                    "passed": False,
                    "available": False,
                    "reason": f"{type(exc).__name__}: {exc}",
                    "error_kind": "probe_exception",
                    "response_excerpt": "",
                    "self_reported": [],
                    "reported_model": "",
                }

        results = []
        for offset in range(0, len(probes), 3):
            results.extend(await asyncio.gather(
                *(run_one(probe) for probe in probes[offset:offset + 3])
            ))
        complete = [r for r in results if r.get("available")]
        missing = [r for r in results if not r.get("available")]
        passed = [r for r in complete if r.get("passed")]
        failed = [r for r in complete if not r.get("passed")]

        # Only behavioural probes can contribute to a mismatch.  Identity
        # answers are deliberately kept in clues for human review.
        behaviour_failed = [r for r in failed if r.get("category") != "self_identity"]
        mismatch_failed = [r for r in behaviour_failed if r.get("mismatch")]
        distinct_failed_categories = {r.get("category") for r in behaviour_failed}

        findings: list[Any] = []
        if len(mismatch_failed) >= 2:
            findings.append(self.finding(
                self.check_id, Severity.HIGH, "fingerprint",
                "行为指纹与声明家族存在多项不一致",
                detail=(f"{len(mismatch_failed)} 个带有明确反向判定的行为探针未通过，"
                        "这只能说明行为与声明家族不一致，不能证明具体替换型号。"),
                evidence={"probes": _evidence_rows(mismatch_failed),
                          "declared_family": declared_family},
                weight=1.0,
            ))
        elif mismatch_failed:
            findings.append(self.finding(
                self.check_id, Severity.MEDIUM, "fingerprint",
                "单项行为指纹与声明家族不一致",
                detail=("一个行为探针未通过；单项结果不足以判定模型替换。"),
                evidence={"probes": _evidence_rows(mismatch_failed),
                          "declared_family": declared_family},
                weight=0.5,
            ))
        elif behaviour_failed:
            findings.append(self.finding(
                self.check_id, Severity.LOW, "fingerprint",
                "部分行为指纹题未通过",
                detail=(f"{len(behaviour_failed)} 个行为题未通过，可能是能力、版本或协议差异；"
                        "没有据此断言具体型号。"),
                evidence={"probes": _evidence_rows(behaviour_failed),
                          "declared_family": declared_family},
                weight=0.3,
            ))

        reports: list[str] = []
        reported_models: list[str] = []
        for row in results:
            reports.extend(row.get("self_reported") or [])
            model = str(row.get("reported_model") or "").strip()
            if model and model not in reported_models:
                reported_models.append(model)
        expected_markers = _family_markers(declared_family)
        identity_conflicts = []
        if expected_markers:
            expected_lower = [marker.lower() for marker in expected_markers]
            for row in results:
                names = row.get("self_reported") or []
                if names and not any(
                    marker in " ".join(names).lower() for marker in expected_lower
                ):
                    identity_conflicts.append({
                        "probe_id": row.get("probe_id"),
                        "self_reported": names,
                        "response_excerpt": row.get("response_excerpt", ""),
                    })
        if identity_conflicts:
            findings.append(self.finding(
                self.check_id, Severity.LOW, "fingerprint",
                "模型自述身份与声明家族不一致",
                detail=(f"{len(identity_conflicts)} 个身份回答包含其他厂商标识；"
                        "模型自述可能受提示或拒答策略影响，不作为模型不符结论。"),
                evidence={"identity_conflicts": identity_conflicts[:8],
                          "declared_family": declared_family,
                          "expected_markers": expected_markers},
                weight=0.2,
            ))
        clue_text = ""
        if reports:
            clue_text = f"自述线索={reports[:5]}"
        elif reported_models:
            clue_text = f"响应模型字段线索={reported_models[:3]}"
        else:
            clue_text = "未取得身份线索"

        if not complete:
            reason = ctx.no_evidence_reason(mark)
            if reason:
                metrics = dict(metrics or {})
                metrics["probe_failures"] = reason
                return self.result(
                    CheckStatus.ERROR, None, 0.0,
                    f"上游未能返回可用响应，指纹验证未完成（{reason}）",
                    metrics, [], started, ctx, error="upstream_unavailable")
            status = CheckStatus.INCONCLUSIVE
            summary = f"模型指纹验证不完整：没有成功完成探针；{clue_text}"
        elif mismatch_failed:
            status = CheckStatus.FAIL if len(mismatch_failed) >= 2 else CheckStatus.WARN
            summary = (f"模型指纹发现行为不一致：{len(mismatch_failed)} 个反向探针未通过；"
                       f"完成 {len(complete)} 个，缺少 {len(missing)} 个；{clue_text}")
        elif behaviour_failed or missing:
            status = CheckStatus.WARN
            summary = (f"模型指纹部分完成：{len(passed)} 个行为探针通过，"
                       f"{len(behaviour_failed)} 个未通过，缺少 {len(missing)} 个；{clue_text}")
        else:
            status = CheckStatus.PASS
            summary = f"模型行为指纹探针均通过：完成 {len(complete)} 个；{clue_text}"

        # Make the limitation explicit in machine-readable output.  The
        # self-report and response model are clues, never an exact-model claim.
        metrics = {
            "mode": mode,
            "declared_family": declared_family,
            "declared_model": ctx.spec.model,
            "probes_requested": len(probes),
            "completed_probe_ids": [r["probe_id"] for r in complete],
            "passed_probe_ids": [r["probe_id"] for r in passed],
            "failed_probe_ids": [r["probe_id"] for r in failed],
            "missing": [{"probe_id": r["probe_id"], "reason": r.get("reason", "")}
                        for r in missing],
            "behaviour_failed_categories": sorted(str(x) for x in distinct_failed_categories if x),
            "clues": {
                "self_reported": reports[:20],
                "reported_models": reported_models[:10],
                "expected_family_markers": expected_markers,
                "identity_conflicts_for_review": identity_conflicts[:8],
            },
            "probe_results": [
                {k: r.get(k) for k in (
                    "probe_id", "category", "passed", "available", "mismatch",
                    "detail", "reason", "error_kind", "response_excerpt",
                    "self_reported", "reported_model", "latency_ms")}
                for r in results
            ],
            "limitation": "行为题与自述只提供家族线索，不能仅凭本检查验证精确型号或断言换模。",
        }
        confidence = min(0.9, 0.25 + 0.1 * len(complete))
        return self.result(status, None, confidence, summary, metrics, findings, started, ctx)

    async def _run_numeric(self, ctx: CheckContext, started: float,
                           declared_family: str,
                           reference: tuple[dict[str, Any], dict[str, Any]],
                           mark: tuple[int, int] | None = None):
        reference_model, bank = reference
        challenges = generate_challenges(ctx.rng)
        deepseek = "deepseek" in str(reference_model.get("family") or "").casefold()
        max_tokens = 16_384 if deepseek else 4_096
        stream = ctx.spec.protocol.value != "anthropic_messages"
        rows: list[dict[str, Any]] = []
        samples: list[list[int]] = []
        latest: dict[str, Any] | None = None

        async def run_one(challenge: dict[str, Any]):
            response = await ctx.chat(ProbeRequest(
                model=ctx.spec.model,
                messages=[ChatMessage(role="user", content=challenge["prompt"])],
                temperature=0.0,
                max_tokens=max_tokens,
                stream=stream,
                purpose=f"fingerprint:{challenge['id']}",
                tags={"challenge_id": challenge["id"],
                      "expected_count": challenge["expected_count"]},
            ), est_tokens=max_tokens)
            numbers = parse_number_group(response.text)
            valid = response.ok and numeric_usable(
                numbers, challenge["expected_count"], int(bank.get("minimum_valid_numbers") or 80))
            row = {
                "probe_id": challenge["id"],
                "category": "numeric_attribution",
                "expected_count": challenge["expected_count"],
                "parsed_numbers": len(numbers),
                "passed": valid,
                "available": valid,
                "ok": response.ok,
                "http_status": response.http_status,
                "error_kind": response.error_kind,
                "reason": None if valid else response.error or "too few valid numbers",
                "latency_ms": response.latency_ms,
                "finish_reason": response.finish_reason,
            }
            return row, numbers if valid else None

        stop = False
        for offset in range(0, len(challenges), 3):
            batch = await asyncio.gather(*(run_one(item)
                                           for item in challenges[offset:offset + 3]),
                                         return_exceptions=True)
            batch_rows = []
            for challenge, outcome in zip(challenges[offset:offset + 3], batch):
                if isinstance(outcome, BaseException):
                    row = {
                        "probe_id": challenge["id"], "category": "numeric_attribution",
                        "expected_count": challenge["expected_count"], "parsed_numbers": 0,
                        "passed": False, "available": False, "ok": False,
                        "reason": f"{type(outcome).__name__}: {outcome}",
                    }
                    values = None
                else:
                    row, values = outcome
                rows.append(row)
                batch_rows.append(row)
                if values is not None:
                    samples.append(values)
            if len(samples) >= 3:
                latest = attribute_numeric(samples, bank)
                if float(latest.get("TopProb") or 0.0) >= 0.90:
                    stop = True
            if stop or ctx.budget.exhausted:
                break
            if batch_rows and all(not row.get("ok") for row in batch_rows):
                break

        attribution = latest
        if attribution is None and len(samples) >= 3:
            attribution = attribute_numeric(samples, bank)
        if attribution is None:
            reason = ctx.no_evidence_reason(mark) if mark is not None else None
            if reason and not samples:
                return self.result(
                    CheckStatus.ERROR, None, 0.0,
                    f"上游未能返回可用响应，数值指纹未完成（{reason}）",
                    {"probe_failures": reason, "usable_samples": len(samples)},
                    [], started, ctx, error="upstream_unavailable")
            status = CheckStatus.INCONCLUSIVE
            score = None
            confidence = 0.2
            summary = (f"数值指纹只获得 {len(samples)} 个可用输出；至少需要 3 个，"
                       "无法形成候选归因。")
            family = "unknown"
            family_prob = 0.0
            top_model = ""
            top_prob = 0.0
            findings: list[Any] = []
        else:
            family = str(attribution.get("Family") or "unknown")
            family_prob = float(attribution.get("FamilyProb") or 0.0)
            top_model = str(attribution.get("TopModel") or "")
            top_prob = float(attribution.get("TopProb") or 0.0)
            score = round(family_prob * 100, 2)
            confidence = min(0.95, 0.35 + 0.6 * family_prob)
            if family_prob < 0.6:
                status = CheckStatus.INCONCLUSIVE
                summary = (f"数值指纹最高家族候选为 {attribution.get('FamilyName')}，"
                           f"概率 {family_prob:.1%}，证据置信度不足。")
            elif family.casefold() == declared_family.casefold():
                status = CheckStatus.PASS
                summary = (f"数值指纹候选家族与声明家族一致：{attribution.get('FamilyName')}；"
                           f"最高型号候选 {top_model}，候选概率 {top_prob:.1%}。")
            else:
                status = CheckStatus.WARN
                summary = (f"数值指纹候选家族为 {attribution.get('FamilyName')}，"
                           f"与声明家族 {declared_family} 不同；此行为归因不证明模型替换。")
            findings = []
            if status == CheckStatus.WARN:
                findings.append(self.finding(
                    self.check_id, Severity.MEDIUM, "fingerprint",
                    "数值指纹最高家族与声明家族不同",
                    detail="参考向量给出不同家族的较高候选概率；这只是统计归因线索，不证明模型来源。",
                    evidence={"declared_family": declared_family,
                              "candidate_family": family,
                              "family_probability": family_prob,
                              "top_model": top_model, "top_probability": top_prob},
                    weight=0.6,
                ))

        metrics = {
            "mode": "numeric_attribution",
            "numeric_attribution": True,
            "basis": "numeric",
            "declared_family": declared_family,
            "declared_model": ctx.spec.model,
            "reference_model": reference_model.get("id"),
            "probes_requested": len(challenges),
            "used_outputs": len(samples),
            "completed_probe_ids": [row["probe_id"] for row in rows if row.get("available")],
            "missing": [{"probe_id": row["probe_id"], "reason": row.get("reason")}
                        for row in rows if not row.get("available")],
            "probe_results": rows,
            "family": family,
            "family_prob": family_prob,
            "top_model": top_model,
            "top_prob": top_prob,
            "low_confidence": bool(attribution.get("LowConfidence")) if attribution else True,
            "results": attribution.get("Results", []) if attribution else [],
            "score": score,
            "max_score": 100,
            "limitation": ("数值分布与该参考银行最相似的候选；参考样本可能受版本、路由、采样参数和部署环境影响，"
                           "不能单独证明模型身份或替换。"),
        }
        return self.result(status, score, confidence, summary, metrics,
                           findings, started, ctx)


def _select_probes(probes: list[dict[str, Any]], declared_family: str,
                   max_probes: int, *, extended: bool,
                   include_identity: bool) -> list[dict[str, Any]]:
    """Select a small deterministic, category-diverse probe set."""
    applicable = []
    for index, probe in enumerate(probes):
        if probe.get("disabled") or probe.get("enabled") is False:
            continue
        applies = probe.get("applies_to") or ["*"]
        if "*" not in applies and declared_family not in applies:
            continue
        category = str(probe.get("category") or "misc")
        if category == "self_identity" and not include_identity:
            continue
        applicable.append((index, probe))

    priority = {
        "special_token": 0,
        "instruction": 1,
        "language": 2,
        "capability": 3,
        "refusal_style": 4,
        "knowledge_cutoff": 5,
        "self_identity": 6,
    }
    applicable.sort(key=lambda pair: (priority.get(
        str(pair[1].get("category") or "misc"), 7), pair[0]))

    selected: list[dict[str, Any]] = []
    category_count: dict[str, int] = {}
    per_category = 3 if extended else 1
    for _, probe in applicable:
        category = str(probe.get("category") or "misc")
        if category_count.get(category, 0) >= per_category:
            continue
        selected.append(probe)
        category_count[category] = category_count.get(category, 0) + 1
        if len(selected) >= max(1, max_probes):
            break
    return selected


def _evidence_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{k: row.get(k) for k in (
        "probe_id", "category", "passed", "detail", "response_excerpt", "error_kind")}
            for row in rows]


_FAMIY_MARKER_TABLE = {
    "openai": ["openai", "gpt", "chatgpt"],
    "anthropic": ["anthropic", "claude"],
    "google": ["google", "gemini", "deepmind"],
    "xai": ["xai", "x.ai", "grok"],
    "deepseek": ["deepseek", "深度求索"],
    "qwen": ["qwen", "tongyi", "通义", "alibaba", "阿里"],
    "zhipu": ["glm", "zhipu", "智谱"],
    "moonshot": ["moonshot", "kimi", "月之暗面"],
    "baidu": ["ernie", "文心", "baidu", "百度"],
    "minimax": ["minimax", "abab"],
    "bytedance": ["doubao", "豆包", "bytedance", "字节"],
    "meta/mistral": ["llama", "meta", "mistral", "mixtral"],
    "stepfun": ["step-", "阶跃"],
    "tencent": ["hunyuan", "混元", "tencent", "腾讯"],
}


# Keep the existing helper name used by identity.py.
def _family_markers(family: str) -> list[str]:
    return _FAMIY_MARKER_TABLE.get(family, [])
