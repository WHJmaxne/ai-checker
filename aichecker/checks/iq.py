"""Deterministic capability checks with a Chanshui-compatible IQ paper.

The default nine-question paper uses reference scoring. Explicit legacy task
configuration retains the completion-only checks without a capability score.
Neither mode infers model identity or replacement from unsuccessful tasks.
"""
from __future__ import annotations

import asyncio
import time
from typing import Any

from ..models import ChatMessage, CheckStatus, ProbeRequest, Severity
from ..probes.banks import load_bank
from .base import Check, CheckContext, register
from .grading import grade
from .iq_gen import generate_items
from .iq_reference import generate_reference_items, judge_reference_answer


CORE_FAMILIES = (
    "arithmetic", "logic", "string_ops", "code_trace", "sequence", "json_compliance",
)
ALL_FAMILIES = (
    "arithmetic", "letter_count", "string_ops", "modular", "date_math", "base_convert",
    "json_compliance", "instruction", "logic", "code_trace", "base64", "needle", "sequence",
)
DEFAULT_PLAN = {"t1": 1, "t2": 1, "t3": 1}

# Reasoning-style endpoints spend output tokens on a trace before the visible
# answer, so a small max_tokens yields an empty or cut-off reply.
_REASONING_HINTS = ("think", "reason", "-r1", "r1-", "qwq", "o1", "o3", "o4",
                    "deepseek-r", "glm-z", "kimi-k2")
_ANSWER_BUDGET = 512
_ANSWER_BUDGET_REASONING = 2048


def _output_budget(model: str) -> int:
    """Starting visible-answer budget for one paper item."""
    name = (model or "").casefold()
    return (_ANSWER_BUDGET_REASONING if any(hint in name for hint in _REASONING_HINTS)
            else _ANSWER_BUDGET)


def _hit_output_cap(response: Any, budget: int) -> bool:
    """Shared with token_audit: reasoning traces count against completion tokens."""
    from .common import hit_output_cap
    return hit_output_cap(response, budget)


@register
class IQCheck(Check):
    check_id = "iq"
    title = "确定性能力验证"
    category = "capability"
    description = "用少量跨领域确定性题报告完成、未通过和缺项，不输出分数或换模结论"

    async def run(self, ctx: CheckContext):  # type: ignore[override]
        started = time.perf_counter()
        mark = ctx.probe_mark()
        cfg = ctx.check_cfg(self.check_id)
        configured_mode = str(cfg.get("mode") or "").lower()
        legacy_config = any(key in cfg for key in (
            "families", "items_per_family", "include_static", "static_limit", "max_items",
        ))
        if configured_mode not in {"core", "extended", "full", "legacy"} and not legacy_config:
            return await self._run_chanshui(ctx, started, mark)
        mode = configured_mode or "core"
        extended = mode in {"extended", "full"}
        families_cfg = cfg.get("families")
        if isinstance(families_cfg, list) and families_cfg:
            families = [str(x) for x in families_cfg]
        else:
            families = list(ALL_FAMILIES if extended else CORE_FAMILIES)

        plan = dict(DEFAULT_PLAN)
        for difficulty, value in (cfg.get("items_per_family") or {}).items():
            if difficulty in plan:
                try:
                    plan[difficulty] = max(0, int(value))
                except (TypeError, ValueError):
                    continue
        seed = int(cfg.get("seed") or 20240101)
        items: list[dict[str, Any]] = []
        for difficulty in ("t1", "t2", "t3"):
            if plan[difficulty] <= 0:
                continue
            items.extend(generate_items(difficulty, plan[difficulty], seed, families))

        # A few static items keep the core run comparable across runs while
        # avoiding the old full-bank duplication of generated tasks.
        include_static = cfg.get("include_static", True) is not False
        if include_static:
            static_limit = int(cfg.get("static_limit") or (len(families) if extended else 6))
            items.extend(_static_items(families, static_limit))

        max_items = int(cfg.get("max_items") or (48 if extended else 24))
        items = _thin_items(items, max_items)
        concurrency = max(1, int(cfg.get("concurrency") or 3))
        semaphore = asyncio.Semaphore(concurrency)

        async def run_item(item: dict[str, Any]) -> dict[str, Any]:
            async with semaphore:
                try:
                    resp = await ctx.chat(ProbeRequest(
                        model=ctx.spec.model,
                        messages=[ChatMessage(role="user", content=str(item.get("prompt") or ""))],
                        temperature=0.0,
                        max_tokens=int(item.get("max_tokens") or 120),
                        purpose=f"iq:{item.get('id')}",
                        tags={"item": item.get("id"), "family": item.get("family")},
                    ), est_tokens=int(item.get("max_tokens") or 120))
                    text = (resp.text or "").strip()
                    if not resp.ok or not text:
                        return {
                            "id": item.get("id"), "family": item.get("family"),
                            "difficulty": item.get("difficulty"), "state": "missing",
                            "reason": resp.error or "empty response", "response": text[:400],
                            "prompt": str(item.get("prompt") or "")[:1000],
                            "grade": item.get("grade") or {},
                            "error_kind": resp.error_kind,
                        }
                    outcome = grade(text, item.get("grade") or {},
                                    finish_reason=resp.finish_reason)
                    if outcome.passed is True:
                        state = "passed"
                    elif outcome.passed is False:
                        state = "failed"
                    else:
                        state = "missing"
                    return {
                        "id": item.get("id"), "family": item.get("family"),
                        "difficulty": item.get("difficulty"), "state": state,
                        "detail": outcome.detail, "extracted": outcome.extracted,
                        "prompt": str(item.get("prompt") or "")[:1000],
                        "grade": item.get("grade") or {},
                        "response": text[:400], "error_kind": resp.error_kind,
                    }
                except Exception as exc:
                    return {
                        "id": item.get("id"), "family": item.get("family"),
                        "difficulty": item.get("difficulty"), "state": "missing",
                        "reason": f"{type(exc).__name__}: {exc}", "response": "",
                        "prompt": str(item.get("prompt") or "")[:1000],
                        "grade": item.get("grade") or {},
                        "error_kind": "probe_exception",
                    }

        results = list(await asyncio.gather(*(run_item(item) for item in items)))
        passed = [r for r in results if r["state"] == "passed"]
        failed = [r for r in results if r["state"] == "failed"]
        missing = [r for r in results if r["state"] == "missing"]
        failed_families = {str(r.get("family")) for r in failed}

        findings: list[Any] = []
        if failed:
            severity = Severity.HIGH if len(failed) >= 2 or len(failed_families) >= 2 else Severity.MEDIUM
            findings.append(self.finding(
                self.check_id, severity, "capability",
                "确定性能力题未通过",
                detail=(f"{len(failed)} 道题返回了可判定但不符合预期的答案；"
                        "这说明本次请求未完成这些任务，不能单凭此项断言降智或换模型。"),
                evidence={"failed_items": _item_evidence(failed),
                          "failed_families": sorted(failed_families)},
                weight=1.0,
            ))
        if missing:
            findings.append(self.finding(
                self.check_id, Severity.LOW, "capability",
                "确定性能力验证有缺项",
                detail=(f"{len(missing)} 道题没有得到可判分的非空响应；"
                        "缺项不计为通过，也不计为能力失败。"),
                evidence={"missing_items": _item_evidence(missing)},
                weight=0.2,
            ))

        if not passed and not failed:
            reason = ctx.no_evidence_reason(mark)
            if reason:
                return self.result(
                    CheckStatus.ERROR, None, 0.0,
                    f"上游未能返回可用响应，能力验证未完成（{reason}）",
                    {"probe_failures": reason, "missing_items": _item_evidence(missing)},
                    findings, started, ctx, error="upstream_unavailable")
            status = CheckStatus.INCONCLUSIVE
            summary = (f"能力验证不完整：没有可判分的完成题；"
                       f"题目 {len(results)}，缺项 {len(missing)}")
        elif failed:
            status = CheckStatus.FAIL if len(failed) >= 2 or len(failed_families) >= 2 else CheckStatus.WARN
            summary = (f"能力验证未通过：{len(failed)} 道题未通过，"
                       f"{len(passed)} 道题完成，{len(missing)} 道题缺项；"
                       "未据此判定模型替换")
        elif missing:
            status = CheckStatus.WARN
            summary = (f"能力验证已完成的题目均通过：完成 {len(passed)} 道，"
                       f"缺项 {len(missing)} 道；缺项需补测")
        else:
            status = CheckStatus.PASS
            summary = f"能力验证通过：{len(passed)} 道确定性题均完成"

        by_family: dict[str, dict[str, int]] = {}
        for row in results:
            family = str(row.get("family") or "unknown")
            bucket = by_family.setdefault(family, {"passed": 0, "failed": 0, "missing": 0})
            bucket[row["state"]] = bucket.get(row["state"], 0) + 1

        metrics = {
            "mode": mode,
            "items_total": len(results),
            "completed_items": [r["id"] for r in passed],
            "failed_items": _item_evidence(failed),
            "missing_items": _item_evidence(missing),
            "by_family": by_family,
            "families": families,
            "limitation": "没有官方或已知模型对照基线；本结果不能单独证明降智、掺水或换模。",
            "items": results,
        }
        confidence = min(0.9, 0.25 + 0.03 * len(passed))
        return self.result(status, None, confidence, summary, metrics, findings, started, ctx)

    async def _run_chanshui(self, ctx: CheckContext, started: float,
                            mark: tuple[int, int] | None = None):
        items = generate_reference_items(ctx.rng)
        semaphore = asyncio.Semaphore(3)

        async def run_item(item: dict[str, Any]) -> dict[str, Any]:
            metadata = {key: item[key] for key in (
                "id", "title", "family", "max_score", "limit_sec", "encoding",
            )}
            metadata.update(question_tags=item["tags"], tags=[], expected=item["answer"],
                            prompt=item["prompt"], grade=item["grade"])

            async def ask(max_tokens: int) -> tuple[Any, str]:
                response = await asyncio.wait_for(ctx.chat(ProbeRequest(
                    model=ctx.spec.model,
                    messages=[ChatMessage(role="user", content=item["prompt"])],
                    temperature=0.0,
                    max_tokens=max_tokens,
                    purpose=f"iq:{item['id']}",
                    tags={"question_id": item["id"], "family": item["family"],
                          "encoding": item["encoding"]},
                ), est_tokens=max(600, max_tokens)), timeout=item["limit_sec"])
                return response, (response.text or "").strip()

            async with semaphore:
                item_started = time.perf_counter()
                budget = _output_budget(ctx.spec.model)
                outcome = None
                try:
                    response, response_text = await ask(budget)
                    if response_text:
                        outcome = judge_reference_answer(response_text, item)
                    # Reasoning models can spend the whole output budget on their
                    # trace: the visible answer is either empty or cut before the
                    # final result line. One retry with a larger budget recovers
                    # it instead of scoring the item as unanswered/wrong.
                    if (response.ok and _hit_output_cap(response, budget)
                            and (not response_text or outcome is None
                                 or not outcome.normalized)):
                        # Reasoning traces on such relays run 1-4k tokens, so a
                        # stepwise doubling usually wastes a request and still
                        # truncates. Jump straight to a budget that fits a long
                        # trace (bounded to keep the run's token budget sane).
                        retry_budget = min(8192, max(4096, budget * 8))
                        if retry_budget > budget:
                            retried, retried_text = await ask(retry_budget)
                            budget = retry_budget
                            if retried.ok and retried_text:
                                retried_outcome = judge_reference_answer(retried_text, item)
                                if retried_outcome.normalized or outcome is None:
                                    response, response_text = retried, retried_text
                                    outcome = retried_outcome
                except Exception as exc:
                    return {
                        **metadata, "state": "missing", "score": 0, "half_credit": False,
                        "reason": f"{type(exc).__name__}: {exc}",
                        "error_kind": "timeout" if isinstance(exc, asyncio.TimeoutError) else "probe_exception",
                        "duration_ms": int((time.perf_counter() - item_started) * 1000),
                        "response": "",
                    }
            duration_ms = int((time.perf_counter() - item_started) * 1000)
            if not response.ok or not response_text:
                truncated = bool(response.ok) and _hit_output_cap(response, budget)
                reason = ("输出被 max_tokens 截断：reasoning 占满预算，未见可见回答"
                          if truncated else (response.error or "empty response"))
                return {
                    **metadata, "state": "missing", "score": 0, "half_credit": False,
                    "reason": reason, "truncated": truncated,
                    "error_kind": response.error_kind or ("truncated" if truncated else ""),
                    "duration_ms": duration_ms, "response": response_text[:500],
                    "max_tokens": budget,
                }
            if outcome is None:
                outcome = judge_reference_answer(response_text, item)
            state = "passed" if outcome.earned == item["max_score"] else (
                "partial" if outcome.earned else "failed")
            row = {
                **metadata, "state": state, "score": outcome.earned,
                "half_credit": outcome.half, "tags": list(outcome.tags),
                "answer": outcome.normalized, "duration_ms": duration_ms,
                "response": response_text[:500], "max_tokens": budget,
            }
            if (state == "failed" and _hit_output_cap(response, budget)
                    and not outcome.normalized):
                row["truncated"] = True
                row["reason"] = "输出达到 max_tokens 上限，最终答案可能被截断"
            return row

        results = list(await asyncio.gather(*(run_item(item) for item in items)))
        earned, half_credit_points = _score_reference_items(results)
        completed = [item for item in results if item["state"] != "missing"]
        passed = [item for item in results if item["state"] == "passed"]
        failed = [item for item in results if item["state"] in {"failed", "partial"}]
        missing = [item for item in results if item["state"] == "missing"]
        truncated = [item for item in results if item.get("truncated")]
        metrics = {
            "mode": "chanshui",
            "paper": "nine_question_100_point",
            "score": earned,
            "max_score": sum(item["max_score"] for item in results),
            "half_credit_points_excluded": half_credit_points,
            "items_total": len(results),
            "completed": len(completed),
            "completed_items": [item["id"] for item in completed],
            "passed": len(passed),
            "failed": len(failed),
            "missing": len(missing),
            "truncated": len(truncated),
            "truncated_items": [item["id"] for item in truncated],
            "output_budget_tokens": _output_budget(ctx.spec.model),
            "failed_items": [row for row in results if row["state"] in {"failed", "partial"}],
            "missing_items": missing,
            "encoding_counts": {
                encoding: sum(item["encoding"] == encoding for item in items)
                for encoding in ("url", "hex", "base64")
            },
            "per_question": [
                {key: item.get(key) for key in (
                    "id", "title", "family", "state", "score", "max_score", "half_credit",
                    "duration_ms", "limit_sec", "encoding", "answer", "expected", "reason",
                    "tags", "question_tags", "error_kind", "truncated", "max_tokens",
                )}
                for item in results
            ],
            "items": results,
            "limitation": ("题目回答反映本次确定性题目的完成情况，不证明模型来源、等级或推理能力上限。"),
        }
        findings: list[Any] = []
        if failed:
            findings.append(self.finding(
                self.check_id, Severity.MEDIUM if len(failed) < 3 else Severity.HIGH,
                "capability", "IQ 题目存在可判定的答案差异",
                detail=f"{len(failed)} 道题回答不完全符合预期；可逐题查看题目、答案与计分。",
                evidence={"questions": metrics["per_question"]}, weight=0.8,
            ))
        if missing:
            truncated_note = ""
            if truncated:
                truncated_note = (f"其中 {len(truncated)} 道题输出被截断"
                                  f"（reasoning 占满最大输出预算，已自动加倍预算重试一次）；")
            findings.append(self.finding(
                self.check_id, Severity.LOW, "capability", "IQ 题目存在未完成项",
                detail=f"{len(missing)} 道题未获得可判定响应；{truncated_note}"
                       "缺项不计为通过，也不计作答错。",
                evidence={"questions": [row["id"] for row in missing],
                          "truncated_items": [row["id"] for row in truncated]},
                weight=0.2,
            ))
        if not completed:
            reason = ctx.no_evidence_reason(mark) if mark is not None else None
            if reason:
                metrics["probe_failures"] = reason
                return self.result(
                    CheckStatus.ERROR, None, 0.0,
                    f"上游未能返回可用响应，能力题未完成（{reason}）",
                    metrics, findings, started, ctx, error="upstream_unavailable")
            status = CheckStatus.INCONCLUSIVE
        elif missing:
            # Most items unanswered is not a capability verdict: with only a
            # minority of the paper answered, any score reads as "the model
            # scored 0" instead of "the answers never arrived".
            status = (CheckStatus.INCONCLUSIVE if len(completed) < len(missing)
                      else CheckStatus.WARN)
        elif earned == 100:
            status = CheckStatus.PASS
        elif earned < 50:
            status = CheckStatus.FAIL
        else:
            status = CheckStatus.WARN
        truncated_note = f"，输出截断 {len(truncated)}" if truncated else ""
        summary = (f"IQ 任务完成 {len(passed)}/9，部分完成 {sum(r['state'] == 'partial' for r in results)}，"
                   f"未通过 {sum(r['state'] == 'failed' for r in results)}，缺项 {len(missing)}"
                   f"{truncated_note}；仅报告本次题目表现，未据此判定模型替换。")
        scored = bool(completed) and len(completed) >= len(missing)
        confidence = min(0.92, 0.2 + 0.08 * len(completed))
        return self.result(status, float(earned) if scored else None, confidence,
                           summary, metrics, findings, started, ctx)


def _score_reference_items(results: list[dict[str, Any]]) -> tuple[int, int]:
    """Match the reference paper: half-credit is displayed but excluded from score."""
    earned = sum(int(item.get("score") or 0) for item in results
                 if not item.get("half_credit"))
    half_credit_points = sum(int(item.get("score") or 0) for item in results
                             if item.get("half_credit"))
    maximum = sum(int(item.get("max_score") or 0) for item in results)
    # Go math.Round uses half-away-from-zero; paper points are nonnegative.
    score = (200 * earned + maximum) // (2 * maximum) if maximum > 0 else 0
    return score, half_credit_points


def _static_items(families: list[str], limit: int) -> list[dict[str, Any]]:
    probes = [p for p in (load_bank("iq_static").get("probes") or [])
              if isinstance(p, dict) and p.get("prompt")]
    selected: list[dict[str, Any]] = []
    seen_families: set[str] = set()
    for probe in probes:
        family = str(probe.get("category") or "static")
        if family not in families and "static" not in families:
            continue
        if family in seen_families and len(selected) < limit:
            continue
        selected.append({
            "id": probe.get("id", "static"),
            "family": family,
            "difficulty": str(probe.get("difficulty") or "t2"),
            "prompt": probe["prompt"],
            "grade": {**(probe.get("grade") or {}), "strict": True},
            "max_tokens": int(probe.get("max_tokens") or 120),
        })
        seen_families.add(family)
        if len(selected) >= max(0, limit):
            break
    return selected


def _thin_items(items: list[dict[str, Any]], max_items: int) -> list[dict[str, Any]]:
    if max_items <= 0:
        return []
    if len(items) <= max_items:
        return items
    # Keep all domains represented before truncating the tail.
    selected: list[dict[str, Any]] = []
    seen: set[str] = set()
    remaining: list[dict[str, Any]] = []
    for item in items:
        family = str(item.get("family") or "unknown")
        if family not in seen:
            selected.append(item)
            seen.add(family)
        else:
            remaining.append(item)
        if len(selected) == max_items:
            return selected
    return (selected + remaining)[:max_items]


def _item_evidence(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{k: row.get(k) for k in (
        "id", "family", "difficulty", "state", "detail", "reason",
        "prompt", "grade", "response", "error_kind")}
            for row in rows]
