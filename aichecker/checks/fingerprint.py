"""Fingerprint check — bank-driven behavioural identity probes.

Each probe is a small, cheap request whose expected answer shape is known
for the declared model family.  Failures of *mismatch* probes are treated as
evidence that a different model/family is answering.
"""
from __future__ import annotations

import asyncio
from typing import Any

from ..models import ChatMessage, CheckStatus, ProbeRequest, Severity
from ..probes.banks import load_bank
from ..probes.tokenizers import family_of
from .base import Check, CheckContext, register
from .common import extract_self_reported_names
from .grading import grade


@register
class FingerprintCheck(Check):
    check_id = "fingerprint"
    title = "指纹检测"
    category = "fingerprint"
    description = "基于行为指纹库判断实际服务的模型家族/版本是否与声明一致"

    async def run(self, ctx: CheckContext):  # type: ignore[override]
        import time
        started = time.perf_counter()
        bank = load_bank("fingerprint")
        declared_family = family_of(ctx.spec.model) if not ctx.spec.declared_family else ctx.spec.declared_family
        probes = [p for p in bank.get("probes", []) if isinstance(p, dict)]
        applicable = []
        for probe in probes:
            applies = probe.get("applies_to") or ["*"]
            if "*" in applies or declared_family in applies:
                applicable.append(probe)

        cfg = ctx.check_cfg(self.check_id)
        max_probes = int(cfg.get("max_probes") or 60)
        concurrency = int(cfg.get("concurrency") or 3)
        applicable = applicable[:max_probes]

        sem = asyncio.Semaphore(max(1, concurrency))
        results: list[dict[str, Any]] = []

        async def run_one(probe: dict[str, Any]) -> None:
            async with sem:
                params = probe.get("params") or {}
                messages = []
                if probe.get("system"):
                    messages.append(ChatMessage(role="system", content=str(probe["system"])))
                messages.append(ChatMessage(role="user", content=str(probe.get("prompt", ""))))
                resp = await ctx.chat(ProbeRequest(
                    model=ctx.spec.model,
                    messages=messages,
                    temperature=params.get("temperature", 0.0),
                    max_tokens=int(params.get("max_tokens") or 120),
                    top_p=params.get("top_p"),
                    stop=params.get("stop"),
                    purpose=f"fingerprint:{probe.get('id')}",
                    tags={"probe_id": probe.get("id")},
                ), est_tokens=200)
                outcome = grade(resp.text or "", probe.get("grade") or {},
                                raw=resp.raw_response, finish_reason=resp.finish_reason)
                results.append({
                    "probe_id": probe.get("id"),
                    "category": probe.get("category", "misc"),
                    "weight": float(probe.get("weight", 1.0)),
                    "mismatch": bool(probe.get("mismatch", False)),
                    "severity": probe.get("severity", "low"),
                    "rationale": probe.get("rationale", ""),
                    "prompt": str(probe.get("prompt", ""))[:400],
                    "ok": resp.ok,
                    "error": resp.error,
                    "error_kind": resp.error_kind,
                    "passed": outcome.passed,
                    "detail": outcome.detail,
                    "extracted": outcome.extracted,
                    "response_excerpt": (resp.text or "")[:600],
                    "self_reported": extract_self_reported_names(resp.text or ""),
                    "latency_ms": resp.latency_ms,
                })

        await asyncio.gather(*(run_one(p) for p in applicable))

        # ---- aggregate -------------------------------------------------
        determinate = [r for r in results if r["passed"] is not None]
        passed = [r for r in determinate if r["passed"]]
        weight_total = sum(r["weight"] for r in determinate) or 1.0
        weight_passed = sum(r["weight"] for r in passed)
        score = 100.0 * weight_passed / weight_total if determinate else None

        by_category: dict[str, dict[str, int]] = {}
        for r in determinate:
            cat = by_category.setdefault(r["category"], {"pass": 0, "total": 0})
            cat["total"] += 1
            if r["passed"]:
                cat["pass"] += 1

        findings = []
        mismatch_failures = [r for r in determinate if not r["passed"] and r["mismatch"]]
        severity_map = {"low": Severity.LOW, "medium": Severity.MEDIUM,
                        "high": Severity.HIGH, "critical": Severity.CRITICAL}
        for r in mismatch_failures:
            sev = severity_map.get(str(r["severity"]), Severity.MEDIUM)
            findings.append(self.finding(
                self.check_id, sev, "fingerprint",
                f"指纹不匹配：{r['probe_id']}",
                detail=(f"声明家族 {declared_family} 下该探针应通过但失败：{r['detail']}。"
                        f"模型回答片段：{r['response_excerpt'][:200]}"),
                evidence={"probe_id": r["probe_id"], "category": r["category"],
                          "response": r["response_excerpt"], "detail": r["detail"],
                          "self_reported": r["self_reported"]},
                weight=r["weight"],
            ))

        # self-report consensus
        reports: list[str] = []
        for r in results:
            reports.extend(r.get("self_reported") or [])
        consensus = max(set(reports), key=reports.count) if reports else ""
        expected_markers = _family_markers(declared_family)
        if consensus and expected_markers and not any(
            marker in " ".join(reports).lower() for marker in expected_markers
        ):
            findings.append(self.finding(
                self.check_id, Severity.HIGH, "fingerprint",
                "自述身份与声明家族不符",
                detail=f"声明家族 {declared_family}，但模型多次自述为：{reports[:8]}",
                evidence={"reports": reports[:20], "declared_family": declared_family},
            ))

        determinate_ratio = len(determinate) / max(1, len(results))
        confidence = min(0.95, 0.35 + 0.5 * determinate_ratio + (0.1 if len(determinate) >= 8 else 0))

        if not determinate:
            return self.result(CheckStatus.INCONCLUSIVE, None, 0.2,
                               "没有可判定的指纹探针（全部请求失败或等级库为空）",
                               {"results": results}, findings, started, ctx)

        if score is None:
            status = CheckStatus.INCONCLUSIVE
        elif mismatch_failures:
            status = CheckStatus.FAIL if len(mismatch_failures) >= 2 else CheckStatus.WARN
        elif score >= 85:
            status = CheckStatus.PASS
        elif score >= 65:
            status = CheckStatus.WARN
        else:
            status = CheckStatus.FAIL

        summary = (f"加权通过率 {score:.1f}%（{len(passed)}/{len(determinate)} 探针），"
                   f"声明家族 {declared_family}，自述标识 {consensus or '未提取到'}"
                   + (f"，不匹配探针失败 {len(mismatch_failures)} 项" if mismatch_failures else ""))
        metrics = {
            "score": round(score, 2),
            "declared_family": declared_family,
            "probes_total": len(results),
            "probes_determinate": len(determinate),
            "probes_passed": len(passed),
            "mismatch_failures": len(mismatch_failures),
            "by_category": by_category,
            "self_reported": reports[:20],
            "self_reported_consensus": consensus,
            "probe_results": [
                {k: r[k] for k in ("probe_id", "category", "passed", "detail",
                                   "ok", "error_kind", "response_excerpt", "latency_ms")}
                for r in results
            ],
        }
        return self.result(status, round(score, 2), confidence, summary,
                           metrics, findings, started, ctx)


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


def _family_markers(family: str) -> list[str]:
    return _FAMIY_MARKER_TABLE.get(family, [])
