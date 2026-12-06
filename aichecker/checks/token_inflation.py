"""Estimated input/output token usage comparison at three prompt scales.

This is an unscored diagnostic: the local tokenizer may be approximate for a
provider family, so discrepancies are classified rather than converted into a
health score.
"""
from __future__ import annotations

import time
from typing import Any

from ..models import ChatMessage, CheckStatus, ProbeRequest, Protocol, Severity
from ..probes.tokenizers import count_messages, count_or_estimate
from .base import Check, CheckContext, register
from .common import sample_measurement_words

# Payload and requested-output targets are intentionally bounded. max_tokens is
# capped to the matching row so the large case cannot turn into an open-ended run.
_CASES = (
    ("small", 35, 80, 35, 80, 256),
    ("medium", 300, 760, 220, 620, 1600),
    ("large", 1800, 4800, 1200, 2200, 4096),
)
_ALIGN_LIMIT = 0.20
_HIGH_LIMIT = 0.35


def _target_text(ctx: CheckContext, target_tokens: int) -> tuple[str, int, str]:
    """Generate ordinary text near a token target, then measure it locally."""
    words = sample_measurement_words(ctx, max(1, round(target_tokens * 0.78)))
    text = " ".join(words)
    local, method = count_or_estimate(ctx.spec.model, text)
    # Add bounded batches until the sampled payload reaches its requested scale.
    # The final measured count, not the requested count, is used in comparisons.
    while local < target_tokens and len(words) < target_tokens * 2:
        batch = min(128, max(1, target_tokens - local))
        words.extend(sample_measurement_words(ctx, batch))
        text = " ".join(words)
        local, method = count_or_estimate(ctx.spec.model, text)
    return text, local, method


def _compare(local: int | None, reported: int | None) -> dict[str, Any]:
    if local is None or local <= 0 or reported is None:
        return {"local_tokens": local, "reported_tokens": reported,
                "delta_percent": None, "classification": "unknown"}
    delta = (reported - local) / local
    if abs(delta) <= _ALIGN_LIMIT:
        classification = "within_20_percent"
    elif delta > _HIGH_LIMIT:
        classification = "over_35_percent"
    elif delta > _ALIGN_LIMIT:
        classification = "over_20_to_35_percent"
    elif delta < -_HIGH_LIMIT:
        classification = "under_35_percent"
    else:
        classification = "under_20_to_35_percent"
    return {
        "local_tokens": local,
        "reported_tokens": reported,
        "delta_percent": round(delta * 100, 2),
        "classification": classification,
    }


def _read_tokens(usage: Any) -> int | None:
    if usage is None:
        return None
    if usage.cache_read_tokens is not None:
        return usage.cache_read_tokens
    return usage.cached_tokens


def _reported_input(usage: Any, protocol: Protocol) -> tuple[int | None, str]:
    from ..probes.usage import reported_input
    return reported_input(usage, protocol)


def _reported_visible_output(usage: Any, reasoning_text: str) -> tuple[int | None, str | None]:
    if usage is None or usage.completion_tokens is None:
        return None, "unknown"
    if reasoning_text and usage.reasoning_tokens is None:
        return None, "reasoning_text_without_usage_counter"
    if usage.reasoning_tokens is None:
        return usage.completion_tokens, "completion_tokens"
    visible = usage.completion_tokens - usage.reasoning_tokens
    if visible < 0:
        return None, "reasoning_exceeds_completion"
    return visible, "completion_minus_reasoning"


@register
class TokenInflationCheck(Check):
    check_id = "token_inflation"
    title = "分档 Token 用量对照"
    category = "token"
    description = "三种输入规模下对比本地输入/可见输出估算与上游 usage"
    # Deep-scale diagnostic: token_audit covers the scored injection verdict and
    # this check is opt-in for runs that want a size sweep.
    default_suite = False

    async def run(self, ctx: CheckContext):  # type: ignore[override]
        started = time.perf_counter()
        mark = ctx.probe_mark()
        protocol = ctx.spec.protocol
        turns: list[dict[str, Any]] = []
        comparisons: list[dict[str, Any]] = []
        history: list[ChatMessage] = []

        for name, input_min, input_max, output_min, output_max, max_tokens in _CASES:
            input_target = ctx.rng.randint(input_min, input_max)
            output_target = ctx.rng.randint(output_min, output_max)
            payload, payload_local, payload_method = _target_text(ctx, input_target)
            prompt = (
                "Read the neutral measurement passage below. Then write approximately "
                f"{output_target} tokens of ordinary prose describing its tone. Do not quote it.\n\n"
                f"{payload}"
            )
            messages = [*history, ChatMessage(role="user", content=prompt)]
            local_input, input_method = count_messages(
                ctx.spec.model, [message.model_dump() for message in messages])
            request = ProbeRequest(
                model=ctx.spec.model,
                protocol=protocol,
                messages=messages,
                temperature=0.0,
                max_tokens=max_tokens,
                stream=True,
                purpose=f"token_inflation:{name}",
                tags={"range": name, "target_input_tokens": input_target,
                      "target_output_tokens": output_target},
            )
            response = await ctx.chat(request, est_tokens=local_input + max_tokens)
            usage = response.usage if response.ok else None
            visible_text = response.text or ""
            local_output, output_method = count_or_estimate(ctx.spec.model, visible_text)
            reported_input, input_basis = _reported_input(usage, protocol)
            reported_output, output_basis = _reported_visible_output(
                usage, response.reasoning_text or "")
            input_comparison = _compare(local_input, reported_input)
            output_comparison = _compare(local_output, reported_output)
            row = {
                "range": name,
                "purpose": request.purpose,
                "attempted": response.error_kind != "budget",
                "ok": response.ok,
                "error": response.error,
                "error_kind": response.error_kind,
                "target_input_tokens": input_target,
                "target_input_range": [input_min, input_max],
                "payload_local_tokens": payload_local,
                "payload_local_method": payload_method,
                "local_input_tokens": local_input,
                "local_input_method": input_method,
                "target_output_tokens": output_target,
                "target_output_range": [output_min, output_max],
                "max_tokens": max_tokens,
                "stream": True,
                "local_visible_output_tokens": local_output,
                "local_output_method": output_method,
                "reported_prompt_tokens": usage.prompt_tokens if usage else None,
                "reported_input_tokens_comparable": reported_input,
                "reported_input_basis": input_basis,
                "reported_completion_tokens": usage.completion_tokens if usage else None,
                "reported_reasoning_tokens": usage.reasoning_tokens if usage else None,
                "reported_visible_output_tokens": reported_output,
                "reported_output_basis": output_basis,
                "reported_cache_read_tokens": _read_tokens(usage),
                "reported_cache_creation_tokens": (usage.cache_creation_tokens if usage else None),
                "reported_cached_tokens": usage.cached_tokens if usage else None,
                "usage_reported": usage is not None,
                "input_comparison": input_comparison,
                "output_comparison": output_comparison,
            }
            turns.append(row)
            comparisons.extend([
                {"range": name, "kind": "input", **input_comparison},
                {"range": name, "kind": "output", **output_comparison},
            ])
            # The next prompt's local count includes prior user and assistant turns.
            history.append(ChatMessage(role="user", content=prompt))
            if response.ok and visible_text:
                history.append(ChatMessage(role="assistant", content=visible_text))
            if response.error_kind == "budget":
                break

        # Preserve a stable three-case shape when Budget stopped an early request.
        finished = {row["range"] for row in turns}
        for name, input_min, input_max, output_min, output_max, max_tokens in _CASES:
            if name in finished:
                continue
            turns.append({
                "range": name, "purpose": f"token_inflation:{name}",
                "attempted": False, "ok": False, "error_kind": "not_attempted",
                "target_input_range": [input_min, input_max],
                "target_output_range": [output_min, output_max],
                "max_tokens": max_tokens, "stream": True,
                "reported_prompt_tokens": None,
                "reported_input_tokens_comparable": None,
                "reported_completion_tokens": None,
                "reported_reasoning_tokens": None,
                "reported_visible_output_tokens": None,
                "reported_cache_read_tokens": None,
                "reported_cache_creation_tokens": None,
                "reported_cached_tokens": None,
                "usage_reported": False,
                "input_comparison": _compare(None, None),
                "output_comparison": _compare(None, None),
            })
            comparisons.extend([
                {"range": name, "kind": "input", **_compare(None, None)},
                {"range": name, "kind": "output", **_compare(None, None)},
            ])
        turns.sort(key=lambda row: next(i for i, case in enumerate(_CASES)
                                        if case[0] == row["range"]))

        over_35 = [row for row in comparisons
                   if row["classification"] == "over_35_percent"]
        moderate_over = [row for row in comparisons
                         if row["classification"] == "over_20_to_35_percent"]
        under = [row for row in comparisons if row["classification"] in
                 {"under_20_to_35_percent", "under_35_percent"}]
        usable = [row for row in comparisons
                  if row["classification"] != "unknown"]
        findings = []
        for row in comparisons:
            classification = row["classification"]
            if classification not in {"over_20_to_35_percent", "over_35_percent"}:
                continue
            high = classification == "over_35_percent"
            percent = row["delta_percent"]
            findings.append(self.finding(
                self.check_id,
                Severity.HIGH if high else Severity.MEDIUM,
                "token",
                "报告用量明显高于本地估算",
                detail=(f"{row['range']} 档 {row['kind']} 用量偏高 {percent:+.1f}%；"
                        "这是估算差异提示，不等同于计费结论。"),
                evidence=row,
                weight=0.7 if high else 0.4,
            ))

        if over_35:
            status = CheckStatus.FAIL
            reference_status = "inflated"
            summary = f"有 {len(over_35)} 项报告用量比本地估算高出 35% 以上。"
        elif moderate_over:
            status = CheckStatus.WARN
            reference_status = "elevated"
            summary = f"观察到 {len(moderate_over)} 项报告用量高于本地估算 20%–35%；低报不单独判异常。"
        elif usable:
            status = CheckStatus.PASS
            reference_status = "normal"
            summary = "未观察到超过阈值的正向 token 膨胀；低报只作为计量差异记录。"
        else:
            reason = ctx.no_evidence_reason(mark)
            if reason:
                metrics_upstream_failure = reason
                return self.result(
                    CheckStatus.ERROR, None, 0.0,
                    f"上游未能返回可用响应，分档对照未完成（{reason}）",
                    {"reference_status": "unavailable", "turns": turns,
                     "comparisons": comparisons, "protocol": protocol.value,
                     "probe_failures": metrics_upstream_failure},
                    findings, started, ctx, error="upstream_unavailable")
            status = CheckStatus.INCONCLUSIVE
            reference_status = "unknown"
            summary = "上游 usage 字段缺失或无法与本地估算对齐，结果未知。"

        metrics: dict[str, Any] = {
            "reference_status": reference_status,
            "turns": turns,
            "comparisons": comparisons,
            "ranges": [{"name": name, "input_tokens": [input_min, input_max],
                        "output_tokens": [output_min, output_max],
                        "max_tokens": max_tokens}
                       for name, input_min, input_max, output_min, output_max, max_tokens in _CASES],
            "thresholds": {"aligned_abs_deviation_percent": 20,
                           "high_abs_deviation_percent": 35},
            "protocol": protocol.value,
            "scored": False,
            "local_estimates_are_heuristic": True,
            "cache_and_reasoning_note": (
                "OpenAI prompt_tokens is compared as a total; Anthropic input_tokens is "
                "combined with cache counters only when both are explicitly reported. "
                "Cached tokens are recorded as a subset, and known reasoning tokens are "
                "removed from completion usage before visible-output comparison."
            ),
            "usable_comparisons": len(usable),
            "unknown_comparisons": len(comparisons) - len(usable),
        }
        confidence = min(0.75, 0.35 + 0.04 * len(usable))
        if not usable:
            confidence = 0.2
        return self.result(status, None, confidence, summary,
                           metrics, findings, started, ctx)
