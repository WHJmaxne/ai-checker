"""Sequential cache read/write continuity probe.

The check deliberately reuses one run-unique, 170-sentence system prefix over
six serial turns. It records absent usage fields as unknown instead of treating
them as zero; provider cache behavior is only observable when the response
actually reports cache counters.
"""
from __future__ import annotations

import time
from typing import Any

from ..models import ChatMessage, CheckStatus, ProbeRequest, Protocol, Severity
from ..probes.tokenizers import count_messages
from ..probes.cache_metrics import cache_accounting
from .base import Check, CheckContext, register

_ROUNDS = 6
_PREFIX_SENTENCES = 170


def _shared_prefix(nonce: str) -> str:
    """Construct a fresh prefix with exactly 170 stable sentences per run."""
    return " ".join(
        f"Archive entry {index:03d} preserves marker {nonce} for careful review."
        for index in range(1, _PREFIX_SENTENCES + 1)
    )


def _cache_read(usage: Any) -> int | None:
    """Prefer the protocol-neutral read counter, then OpenAI's cached alias."""
    if usage is None:
        return None
    if usage.cache_read_tokens is not None:
        return usage.cache_read_tokens
    return usage.cached_tokens


def _anthropic_body(system_text: str, messages: list[dict[str, str]]) -> dict[str, Any]:
    """Add ephemeral cache markers without changing shared ProbeRequest models."""
    users = [index for index, message in enumerate(messages)
             if message.get("role") == "user"]
    marker_indexes = set(users[:1] + users[-1:])
    body_messages = []
    for index, message in enumerate(messages):
        content: Any = message.get("content", "")
        if index in marker_indexes:
            content = [{"type": "text", "text": content, "cache_control": {}}]
        body_messages.append({"role": message["role"], "content": content})
    return {
        "system": [{"type": "text", "text": system_text, "cache_control": {}}],
        "messages": body_messages,
    }


@register
class CacheCheck(Check):
    check_id = "cache"
    title = "缓存注入检测"
    category = "token"
    description = "通过六轮共用随机系统前缀的串行对话观察缓存写入与后续读取"

    async def run(self, ctx: CheckContext):  # type: ignore[override]
        started = time.perf_counter()
        mark = ctx.probe_mark()
        protocol = ctx.spec.protocol  # Pin all turns to the target's initial protocol.
        prefix = _shared_prefix(ctx.new_canary("CACHE"))
        system_text = (
            prefix + "\n\nFor each turn, answer only with the requested noted-N marker."
        )
        history: list[dict[str, str]] = []
        rounds: list[dict[str, Any]] = []
        cache_markers = protocol == Protocol.ANTHROPIC_MESSAGES

        for turn in range(1, _ROUNDS + 1):
            current = f"Use note {turn}; reply with exactly noted-{turn}."
            messages = [{"role": "system", "content": system_text}, *history,
                        {"role": "user", "content": current}]
            local_prompt, local_method = count_messages(ctx.spec.model, messages)
            raw_body = (_anthropic_body(system_text, messages[1:])
                        if cache_markers else None)
            request = ProbeRequest(
                model=ctx.spec.model,
                protocol=protocol,
                messages=[ChatMessage(role=row["role"], content=row["content"])
                          for row in messages],
                temperature=0.0,
                max_tokens=64,
                stream=False,
                purpose=f"cache:continuity_{turn}",
                extra={"raw_body": raw_body} if raw_body is not None else {},
                tags={"round": turn, "rounds": _ROUNDS},
            )
            response = await ctx.chat(request, est_tokens=local_prompt + 64)
            usage = response.usage if response.ok else None
            rounds.append({
                "round": turn,
                "purpose": request.purpose,
                "attempted": response.error_kind not in {"budget", "upstream_unavailable"},
                "attempts": response.attempts,
                "retry_cache_ambiguous": response.proxy_fallback,
                "ok": response.ok,
                "error": response.error,
                "error_kind": response.error_kind,
                "local_prompt_tokens": local_prompt,
                "local_method": local_method,
                # Only the short public text before the nonce can preexist.
                # A conservative allowance includes chat framing, not the
                # run-unique 170-sentence block. Retries are handled separately.
                "cold_prefix_upper_tokens": 64,
                "prompt_tokens": usage.prompt_tokens if usage else None,
                "cache_read_tokens": _cache_read(usage),
                "cache_creation_tokens": (usage.cache_creation_tokens if usage else None),
                "usage_reported": usage is not None,
            })
            # Keep the conversation serial; only a bounded first assistant line
            # is retained so the shared prefix, rather than growing history, is
            # the continuity signal.
            history.append({"role": "user", "content": current})
            if response.ok:
                first_line = (response.text or "").splitlines()[0][:80] if response.text else ""
                # Byte length bounds the retained text for byte-based tokenizers;
                # allow framing when the provider also reuses assistant output.
                rounds[-1]["retained_assistant_upper_tokens"] = len(first_line.encode("utf-8")) + 8
                history.append({"role": "assistant", "content": first_line})
            if response.error_kind == "budget":
                break

        # Mark unattempted rounds explicitly rather than inventing empty usage.
        for turn in range(len(rounds) + 1, _ROUNDS + 1):
            rounds.append({"round": turn, "purpose": f"cache:continuity_{turn}",
                           "attempted": False, "ok": False,
                           "prompt_tokens": None, "cache_read_tokens": None,
                           "cache_creation_tokens": None, "usage_reported": False})

        writes = [(row["round"], row["cache_creation_tokens"])
                  for row in rounds if row.get("cache_creation_tokens") is not None]
        reads = [(row["round"], row["cache_read_tokens"])
                 for row in rounds if row.get("cache_read_tokens") is not None]
        positive_writes = [(turn, value) for turn, value in writes if value > 0]
        positive_reads = [(turn, value) for turn, value in reads if value > 0]
        known_fields = len(writes) + len(reads)
        findings = []
        status = CheckStatus.INCONCLUSIVE
        continuity = "unknown"
        issue = None

        accounting = cache_accounting({
            "protocol": protocol.value, "rounds": rounds, "round_count": _ROUNDS,
        })
        excess = [row for row in accounting["rounds"]
                  if (row.get("abnormal_read_tokens") or 0) > 0]
        if excess:
            issue = ("read_on_unseen_prefix" if excess[0]["round"] == 1
                     else "read_exceeds_reusable_prefix")

        comparable_rounds = {row["round"] for row in accounting["rounds"]
                             if row.get("abnormal_read_tokens") is not None}
        broken_after_write = []
        for write_turn, _write_value in positive_writes:
            broken_after_write.extend(
                row["round"] for row in rounds if row.get("round", 0) > write_turn
                and row["round"] in comparable_rounds and row.get("cache_read_tokens") == 0
            )
        if issue:
            continuity = "inconsistent"
            status = CheckStatus.FAIL
            findings.append(self.finding(
                self.check_id, Severity.HIGH, "token",
                "缓存读取计量超出可复用前缀上界",
                detail=(f"观察到 {accounting['abnormal_read_tokens']} 个超额缓存读取 token；"
                        "已排除公共前缀和重试不明的轮次。此为上报计量异常，"
                        "不直接证明实际扣费或服务端缓存造假。"),
                evidence={"rounds": rounds, "cache_accounting": accounting}, weight=1.0,
            ))
        elif positive_writes and positive_reads:
            if broken_after_write:
                continuity = "partial"
                status = CheckStatus.WARN
                findings.append(self.finding(
                    self.check_id, Severity.MEDIUM, "token",
                    "缓存写入后的读取连续性不稳定",
                    detail=(f"已观察到缓存写入；第 {', '.join(map(str, sorted(set(broken_after_write))))} 轮"
                            "明确报告读取量为零。其他轮次仍按实际报告值单独记录。"),
                    evidence={"rounds": rounds}, weight=0.6,
                ))
            elif any(write_turn < read_turn for write_turn, _ in positive_writes
                     for read_turn, _ in positive_reads):
                continuity = "confirmed"
                status = CheckStatus.PASS
            else:
                continuity = "partial"
                status = CheckStatus.INCONCLUSIVE
        elif positive_writes:
            later_read_values = [row.get("cache_read_tokens") for row in rounds
                                 if row.get("round", 0) > positive_writes[0][0]
                                 and row["round"] in comparable_rounds]
            if 0 in later_read_values:
                continuity = "write_without_read"
                status = CheckStatus.WARN
                findings.append(self.finding(
                    self.check_id, Severity.MEDIUM, "token",
                    "缓存已报告写入但后续轮次未读取",
                    detail=("至少一个后续轮次明确报告 cache_read=0；缺失读取字段仍按未知处理。"),
                    evidence={"rounds": rounds}, weight=0.6,
                ))
        elif positive_reads:
            # OpenAI-style protocols report cache reads but never a creation
            # counter. The shared prefix is generated fresh for this run, so a
            # read that appears only after the first round can only come from
            # the request sent in round 1 — that is real continuity (the round-1
            # fake-hit case above is already a FAIL).
            writer_reported = any(row.get("cache_creation_tokens") is not None
                                  for row in rounds)
            first_attempted = min((row["round"] for row in rounds
                                   if row.get("attempted", True)), default=1)
            first_read_round = min(turn for turn, _value in positive_reads)
            if not writer_reported and first_read_round > first_attempted:
                continuity = "confirmed"
                status = CheckStatus.PASS
            else:
                continuity = "read_only_observed"

        if not issue:
            if not accounting["complete"]:
                if status == CheckStatus.PASS:
                    status = CheckStatus.INCONCLUSIVE
                continuity = "partial" if accounting["valid_rounds"] else "unknown"
            elif not positive_writes and not positive_reads:
                continuity = "no_hit_observed"
                status = CheckStatus.PASS
            elif status == CheckStatus.INCONCLUSIVE:
                # A small public-prefix hit in the first turn is not an
                # injection when every read remains within the observed bound.
                continuity = "within_bounds"
                status = CheckStatus.PASS

        metrics: dict[str, Any] = {
            "cache_accounting": accounting,
            "rounds": rounds,
            "round_count": _ROUNDS,
            "attempted_rounds": sum(bool(row.get("attempted", True)) for row in rounds),
            "shared_prefix_sentence_count": _PREFIX_SENTENCES,
            "shared_prefix_chars": len(prefix),
            "protocol": protocol.value,
            "cache_marker_strategy": ("anthropic_raw_body_cache_control" if cache_markers
                                      else "none_for_protocol"),
            "request_serialization_note": (
                "Anthropic cache markers are sent through raw_body; this offline check validates "
                "request intent and reported usage only, not provider-side caching."
            ),
            "reported_read_rounds": len(reads),
            "reported_write_rounds": len(writes),
            "cache_usage_fields_observed": known_fields > 0,
            "continuity": continuity,
            "issue": issue,
            "first_read_round": (min(turn for turn, _value in positive_reads)
                                 if positive_reads else None),
        }
        if issue:
            summary = (f"可核验轮次发现 {accounting['abnormal_read_tokens']} 个超额缓存读取 token；"
                       "上报读取量超出已发送前缀的保守上界。")
            if not accounting["complete"]:
                summary += (f"有效 {accounting['valid_rounds']}/{_ROUNDS} 轮，"
                            "整体缓存注入率仍因证据不足而无法计算。")
        elif not known_fields:
            reason = ctx.no_evidence_reason(mark)
            if reason:
                metrics["probe_failures"] = reason
                return self.result(
                    CheckStatus.ERROR, None, 0.0,
                    f"上游未能返回可用响应，缓存连续性未测（{reason}）",
                    metrics, findings, started, ctx, error="upstream_unavailable")
            summary = "上游没有报告缓存读写计数，缓存连续性未知。"
        elif not accounting["complete"]:
            summary = (f"缓存计量证据不足：有效 {accounting['valid_rounds']}/{_ROUNDS} 轮；"
                       "缺字段、请求失败或重试后命中不能计为零注入。")
        elif continuity == "no_hit_observed":
            summary = "六轮读取计数均为零，未观察到缓存读取或超额缓存计量。"
        elif status == CheckStatus.PASS and not writes:
            summary = (f"随机共享前缀在第 {metrics['first_read_round']} 轮起被报告为缓存命中，"
                       "未观察到超出此前已发送内容的读取；上游未提供写入计数。")
        elif status == CheckStatus.PASS:
            summary = "六轮串行对话中观察到共享前缀写入后被读取。"
        elif status == CheckStatus.WARN:
            summary = "观察到缓存写入，但至少一个后续读取计数明确为零。"
        elif status == CheckStatus.FAIL:
            summary = "缓存读写计数存在与随机共享前缀时序不一致的证据。"
        else:
            summary = "已记录缓存字段，但不足以确认读写连续性。"
        return self.result(status, None, 0.5 if known_fields else 0.2,
                           summary, metrics, findings, started, ctx)
