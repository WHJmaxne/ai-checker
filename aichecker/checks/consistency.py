"""Consistency & stability check — behaviour that must hold for any honest
relay: instruction parameters honoured, streaming intact, stable latency,
correct error semantics, model list exposure.
"""
from __future__ import annotations

import asyncio
import time
from typing import Any

from ..models import ChatMessage, CheckStatus, ProbeRequest, Severity
from .base import Check, CheckContext, register
from .common import mean, similarity, stdev

FIXED_Q = "What is 17 times 23? Answer with only the number."


@register
class ConsistencyCheck(Check):
    check_id = "consistency"
    title = "一致性与稳定性"
    category = "consistency"
    description = "重复调用稳定性、参数遵从（max_tokens/stop/JSON/n）、流式完整性、模型列表与错误语义"

    async def run(self, ctx: CheckContext):  # type: ignore[override]
        started = time.perf_counter()
        cfg = ctx.check_cfg(self.check_id)
        findings = []
        metrics: dict[str, Any] = {}
        signals: dict[str, str] = {}

        # ------------------------------------------------- 1. repeats
        repeats = int(cfg.get("repeat_calls") or 5)
        stats: list[dict[str, Any]] = []

        async def one(i: int) -> None:
            resp = await ctx.chat(ProbeRequest(
                model=ctx.spec.model,
                messages=[ChatMessage(role="user", content=FIXED_Q)],
                temperature=0.0, max_tokens=20, purpose=f"consistency:repeat{i}",
            ), est_tokens=64)
            stats.append({
                "ok": resp.ok, "text": (resp.text or "")[:100],
                "latency_ms": resp.latency_ms, "error": resp.error,
                "error_kind": resp.error_kind,
            })

        await asyncio.gather(*(one(i) for i in range(repeats)))
        ok_stats = [s for s in stats if s["ok"]]
        success_rate = len(ok_stats) / len(stats) if stats else 0.0
        correct = sum(1 for s in ok_stats if "391" in (s["text"] or ""))
        latencies = [s["latency_ms"] for s in ok_stats]
        latency_cv = (stdev(latencies) / mean(latencies)) if len(latencies) > 1 and mean(latencies) else 0
        metrics["repeats"] = {
            "n": len(stats), "ok": len(ok_stats),
            "success_rate": round(success_rate, 3),
            "correct_391": correct,
            "latency_mean_ms": int(mean(latencies)) if latencies else None,
            "latency_stdev_ms": int(stdev(latencies)) if len(latencies) > 1 else None,
            "latency_cv": round(latency_cv, 3),
            "samples": stats,
        }
        if success_rate < 0.6:
            signals["repeat_success"] = "bad"
            findings.append(self.finding(
                self.check_id, Severity.HIGH, "consistency",
                f"重复调用成功率仅 {success_rate:.0%}",
                detail=f"{repeats} 次相同请求仅 {len(ok_stats)} 次成功。",
                evidence=metrics["repeats"], weight=1.2,
            ))
        elif success_rate < 0.9:
            signals["repeat_success"] = "warn"
        else:
            signals["repeat_success"] = "good"
        if ok_stats and correct < len(ok_stats) * 0.8:
            signals["repeat_accuracy"] = "warn"
            findings.append(self.finding(
                self.check_id, Severity.MEDIUM, "capability",
                "简单乘法题重复调用正确率偏低",
                detail=f"17×23=391，{len(ok_stats)} 次成功返回中 {correct} 次正确。",
                evidence=metrics["repeats"], weight=0.6,
            ))
        if latency_cv > 0.9 and len(latencies) >= 4:
            signals["latency_jitter"] = "warn"
        elif latencies:
            signals["latency_jitter"] = "good"

        # ------------------------------------------------- 2. max_tokens honoured
        mt_probe = await ctx.chat(ProbeRequest(
            model=ctx.spec.model,
            messages=[ChatMessage(role="user",
                                  content="Count from 1 to 300, separated by spaces. Numbers only.")],
            temperature=0.0, max_tokens=16, purpose="consistency:max_tokens",
        ), est_tokens=32)
        mt_info: dict[str, Any] = {
            "ok": mt_probe.ok,
            "reported_completion": mt_probe.usage.completion_tokens if mt_probe.usage else None,
            "finish_reason": mt_probe.finish_reason,
        }
        if mt_probe.ok and mt_probe.usage and mt_probe.usage.completion_tokens is not None:
            over = mt_probe.usage.completion_tokens > 16 + 6
            mt_info["violates"] = over
            signals["max_tokens"] = "bad" if over else "good"
            if over:
                findings.append(self.finding(
                    self.check_id, Severity.HIGH, "billing",
                    "max_tokens 未被遵守（超出限制）",
                    detail=(f"请求 max_tokens=16，上游报告 completion_tokens="
                            f"{mt_probe.usage.completion_tokens}。超出部分仍会产生计费。"),
                    evidence=mt_info, weight=1.0,
                ))
        else:
            signals["max_tokens"] = "unknown"

        # ------------------------------------------------- 3. stop honoured
        stop_probe = await ctx.chat(ProbeRequest(
            model=ctx.spec.model,
            messages=[ChatMessage(role="user",
                                  content=("Output exactly this text and nothing else: "
                                           "BEGIN 1 2 3 END 4 5 6 7 8 9"))],
            temperature=0.0, max_tokens=100, stop=["END"],
            purpose="consistency:stop",
        ), est_tokens=64)
        stop_text = stop_probe.text or ""
        leaked_after = bool(stop_probe.ok and ("4 5 6" in stop_text))
        signals["stop"] = "bad" if leaked_after else ("good" if stop_probe.ok else "unknown")
        metrics["stop"] = {"ok": stop_probe.ok, "text": stop_text[:200],
                           "leaked_after_stop": leaked_after,
                           "finish_reason": stop_probe.finish_reason}
        if leaked_after:
            findings.append(self.finding(
                self.check_id, Severity.MEDIUM, "consistency",
                "stop 序列未被遵守",
                detail="设置 stop=['END'] 后，输出仍包含 END 之后的内容。",
                evidence=metrics["stop"], weight=0.8,
            ))

        # ------------------------------------------------- 4. JSON mode
        json_probe = await ctx.chat(ProbeRequest(
            model=ctx.spec.model,
            messages=[ChatMessage(role="user",
                                  content=('Return a JSON object with exactly: {"status":"ok","code":7}. '
                                           "Output only JSON."))],
            temperature=0.0, max_tokens=60, response_format_json=True,
            purpose="consistency:json",
        ), est_tokens=64)
        from .grading import grade as _grade
        json_outcome = _grade(json_probe.text or "",
                              {"type": "json_valid", "required_keys": ["status", "code"],
                               "fields": {"status": "ok", "code": 7}})
        metrics["json_mode"] = {"ok": json_probe.ok, "passed": json_outcome.passed,
                                "detail": json_outcome.detail,
                                "text": (json_probe.text or "")[:200]}
        if json_probe.ok:
            signals["json_mode"] = "good" if json_outcome.passed else "warn"
        else:
            signals["json_mode"] = "unknown"

        # ------------------------------------------------- 5. stream integrity
        text = None
        stream = await ctx.chat(ProbeRequest(
            model=ctx.spec.model,
            messages=[ChatMessage(role="user",
                                  content="Write exactly this sentence: the quick brown fox jumps over the lazy dog")],
            temperature=0.0, max_tokens=40, stream=True, purpose="consistency:stream",
        ), est_tokens=64)
        plain = await ctx.chat(ProbeRequest(
            model=ctx.spec.model,
            messages=[ChatMessage(role="user",
                                  content="Write exactly this sentence: the quick brown fox jumps over the lazy dog")],
            temperature=0.0, max_tokens=40, stream=False, purpose="consistency:stream_ref",
        ), est_tokens=64)
        if stream.ok and plain.ok:
            sim = similarity(stream.text, plain.text)
            target_sim = similarity(stream.text, "the quick brown fox jumps over the lazy dog")
            metrics["stream_integrity"] = {
                "chunks": stream.stream_chunks, "ttft_ms": stream.ttft_ms,
                "similarity_vs_nonstream": round(sim, 3),
                "similarity_vs_target": round(target_sim, 3),
                "stream_usage_present": stream.usage is not None,
            }
            if stream.stream_chunks <= 1 and len(stream.text) > 30:
                signals["stream_integrity"] = "warn"
                findings.append(self.finding(
                    self.check_id, Severity.LOW, "consistency",
                    "流式响应未分块（一次性返回）",
                    detail="开启 stream=true 但仅收到 1 个数据块，可能被中转层缓冲。",
                    evidence=metrics["stream_integrity"], weight=0.4,
                ))
            elif target_sim < 0.6:
                signals["stream_integrity"] = "warn"
            else:
                signals["stream_integrity"] = "good"
        else:
            signals["stream_integrity"] = "unknown"
            metrics["stream_integrity"] = {"stream_ok": stream.ok, "plain_ok": plain.ok,
                                           "errors": [stream.error, plain.error]}

        # ------------------------------------------------- 6. model list
        models_info = await self._model_list(ctx)
        metrics["model_list"] = models_info
        if models_info.get("ok"):
            listed = models_info.get("models") or []
            signals["model_list"] = "good" if models_info.get("declared_present") else "warn"
        else:
            signals["model_list"] = "unknown"

        # ------------------------------------------------- verdict
        bad = [k for k, v in signals.items() if v == "bad"]
        warn = [k for k, v in signals.items() if v == "warn"]
        good = [k for k, v in signals.items() if v == "good"]
        known = len(bad) + len(warn) + len(good)
        if known == 0:
            return self.result(CheckStatus.INCONCLUSIVE, None, 0.2,
                               "一致性探针全部失败", metrics, findings, started, ctx)
        score = round(100.0 * (len(good) + 0.5 * len(warn)) / known, 2)
        if bad:
            status = CheckStatus.FAIL
        elif warn:
            status = CheckStatus.WARN
        else:
            status = CheckStatus.PASS
        summary = f"一致性得分 {score}；成功率 {success_rate:.0%}；" + \
                  "、".join(f"{k}={v}" for k, v in signals.items())
        metrics["signals"] = signals
        return self.result(status, score, min(0.9, 0.4 + 0.1 * known),
                           summary, metrics, findings, started, ctx)

    # ------------------------------------------------------------------
    async def _model_list(self, ctx: CheckContext) -> dict[str, Any]:
        try:
            payload = await ctx.client.get_json("/v1/models")
        except Exception as exc:
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        if not isinstance(payload, dict):
            return {"ok": False, "error": "non-object response"}
        data = payload.get("data") or payload.get("models") or []
        ids: list[str] = []
        if isinstance(data, list):
            for item in data:
                if isinstance(item, dict):
                    ident = item.get("id") or item.get("name")
                    if ident:
                        ids.append(str(ident))
                elif isinstance(item, str):
                    ids.append(item)
        declared = ctx.spec.model
        present = any(_loose_model_match(declared, x) for x in ids)
        return {"ok": True, "count": len(ids), "declared_present": present,
                "models_sample": ids[:80], "declared": declared,
                "raw_keys": list(payload.keys())[:10]}


def _loose_model_match(declared: str, listed: str) -> bool:
    d = declared.lower().strip()
    l = listed.lower().strip()
    if d == l:
        return True
    if d in l or l in d:
        return True
    # ignore vendor prefix differences e.g. "openai/gpt-4o" vs "gpt-4o"
    if d.split("/")[-1] == l.split("/")[-1]:
        return True
    return False
