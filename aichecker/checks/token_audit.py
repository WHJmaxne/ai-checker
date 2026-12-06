"""Token & cache audit — verifies that reported usage matches reality.

Why this matters: relays can (a) inflate prompt/completion token counts so
every request bills more, (b) claim cache reads/writes that never happened
(cache tokens often bill at a discount for the relay but at full price for
the buyer, or vice-versa), (c) invisibly add a constant overhead to every
request.

All checks here use *client-verifiable* quantities:

* exact local token counts (tiktoken for OpenAI-family),
* unique per-run random prefixes that provably cannot be cached upstream,
* differential measurements (same request ± a known block) so hidden
  constant overheads and rewritten content both become visible.
"""
from __future__ import annotations

import time
from typing import Any

from ..models import ChatMessage, CheckStatus, ProbeRequest, Protocol, Severity
from ..probes.tokenizers import count_messages, count_or_estimate
from .base import Check, CheckContext, register
from .common import (
    hit_output_cap,
    sample_measurement_words,
    similarity,
    tokenizer_identity_probe,
)


@register
class TokenAuditCheck(Check):
    check_id = "token_audit"
    title = "Token 注入检测"
    category = "token"
    description = "输入/输出 token 虚增、恒定隐藏开销与流式不一致；缓存部分由 cache 检测项负责"

    async def run(self, ctx: CheckContext):  # type: ignore[override]
        started = time.perf_counter()
        mark = ctx.probe_mark()
        cfg = ctx.check_cfg(self.check_id)
        tol = float(ctx.threshold("token_delta_tolerance", 0.12))
        findings = []
        metrics: dict[str, Any] = {}
        signals: dict[str, str] = {}

        # ------------------------------------------------- 1. prompt inflation
        tok = await tokenizer_identity_probe(ctx, text_len_tokens=400,
                                             samples=int(cfg.get("prompt_samples") or 3))
        metrics["prompt_tokens"] = tok
        valid_prompt_samples = [
            row for row in tok.get("samples", [])
            if row.get("ok") is True
            and isinstance(row.get("local_tokens"), (int, float))
            and row["local_tokens"] > 0
            and isinstance(row.get("reported_prompt_tokens"), (int, float))
        ]
        local_total = sum(row["local_tokens"] for row in valid_prompt_samples)
        reported_total = sum(row["reported_prompt_tokens"] for row in valid_prompt_samples)
        if valid_prompt_samples and local_total > 0:
            aggregate_ratio = reported_total / local_total
            tok.update({
                "usable_samples": len(valid_prompt_samples),
                "local_total": local_total,
                "reported_total": reported_total,
                "aggregate_ratio": round(aggregate_ratio, 6),
                "inflation_percent": round((aggregate_ratio - 1) * 100, 2),
                "estimated": any(row.get("local_method") != "exact"
                                  for row in valid_prompt_samples),
                "available": True,
            })
            # Use a token-weighted aggregate, not an unweighted mean of ratios.
            tok["avg_ratio"] = round(aggregate_ratio, 4)
        else:
            tok.update({"usable_samples": 0, "local_total": None,
                        "reported_total": None, "aggregate_ratio": None,
                        "inflation_percent": None, "estimated": False,
                        "available": False, "avg_ratio": None})
        if tok.get("available"):
            ratio = tok.get("aggregate_ratio")
            method = tok["samples"][0].get("local_method")
            estimated = bool(tok.get("estimated"))
            tolerance = max(tol, 0.2) if estimated else tol
            if ratio > 1 + tolerance:
                signals["prompt_inflation"] = "warn" if estimated else "bad"
                severity = Severity.MEDIUM if estimated else Severity.HIGH
                claim = "本地分词为估算，显示计数差异，不据此判定计费虚增" if estimated else "若持续偏高，说明按更高的输入量计费"
                findings.append(self.finding(
                    self.check_id, severity, "token",
                    "输入 token 计数高于本地基线" if estimated else "输入 token 虚增（计费虚高）",
                    detail=(f"上游报告的 prompt_tokens 比本地计数高 {ratio - 1:.1%}"
                            f"（合计 {tok['reported_total']} vs {tok['local_total']} tokens，"
                            f"{tok['usable_samples']} 个样本，本地方法={method}）。{claim}。"),
                    evidence=tok, weight=0.5 if estimated else 1.4,
                ))
            elif ratio < 1 - tolerance:
                if estimated:
                    signals["prompt_inflation"] = "good"
                    tok["interpretation"] = "低于字符估算；未观察到输入计费膨胀，估算差异不作失败判据"
                else:
                    signals["prompt_inflation"] = "warn"
                    findings.append(self.finding(
                        self.check_id, Severity.MEDIUM, "token",
                        "输入 token 计数低于本地精确值",
                        detail=(f"报告 prompt_tokens 低于本地精确计数的 {ratio:.1%}，"
                                "可能是计数截断或消息改写。"),
                        evidence=tok, weight=0.8,
                    ))
            else:
                signals["prompt_inflation"] = "good"
        else:
            signals["prompt_inflation"] = "unknown"

        # ------------------------------------------------- 2. completion audit
        completion_info = await self._completion_audit(ctx)
        metrics["completion_tokens"] = completion_info
        if completion_info.get("usable") and completion_info.get("ratio") is not None:
            ratio = completion_info["ratio"]
            estimated = bool(completion_info.get("estimated"))
            tolerance = max(tol, 0.2) if estimated else tol
            if ratio > 1 + tolerance:
                signals["completion_inflation"] = "warn" if estimated else "bad"
                findings.append(self.finding(
                    self.check_id,
                    Severity.MEDIUM if estimated else Severity.HIGH,
                    "token",
                    "输出 token 计数高于本地基线" if estimated else "输出 token 虚增（计费虚高）",
                    detail=(f"同一段返回文本，报告可见 completion_tokens="
                            f"{completion_info['reported']}，本地计数="
                            f"{completion_info['local']}（比值 {ratio:.2f}，"
                            f"本地方法={completion_info['local_method']}）。"
                            + ("本地分词为估算，计数差异按估算口径呈现。" if estimated else "")),
                    evidence=completion_info, weight=0.5 if estimated else 1.4,
                ))
            elif ratio < 1 - tolerance * 1.5:
                if estimated:
                    signals["completion_inflation"] = "good"
                    completion_info["interpretation"] = (
                        "低于字符估算；未观察到输出计费膨胀，估算差异不作失败判据")
                else:
                    signals["completion_inflation"] = "warn"
                    findings.append(self.finding(
                        self.check_id, Severity.MEDIUM, "token",
                        "输出 token 计数偏低/异常",
                        detail=f"报告 {completion_info['reported']} vs 本地 {completion_info['local']}。",
                        evidence=completion_info, weight=0.6,
                    ))
            else:
                signals["completion_inflation"] = "good"
        else:
            signals["completion_inflation"] = "unknown"


        # ------------------------------------------------- 3. hidden overhead
        overhead = await self._hidden_overhead(ctx)
        metrics["hidden_overhead"] = overhead
        if overhead.get("usable"):
            per_request = overhead["offset_per_request"]
            estimated = bool(overhead.get("estimated"))
            threshold = int(cfg.get("overhead_tokens_threshold") or 80)
            if estimated:
                # Local counting is a calibrated estimate: require a clearly
                # larger excess before calling it hidden billing, and never
                # upgrade it to a HIGH finding.
                threshold = max(threshold * 2, 160)
            metric_note = overhead.get("note", "")
            if per_request is not None and per_request > threshold:
                signals["hidden_overhead"] = "warn" if estimated else "bad"
                findings.append(self.finding(
                    self.check_id, Severity.MEDIUM if estimated else Severity.HIGH,
                    "billing",
                    f"每个请求疑似存在恒定的隐藏 token 开销（约 +{per_request}）",
                    detail=("同一请求在追加已知文本前后的 prompt_tokens 差值超过追加量，"
                            "说明上游可能对每个请求附加了隐藏内容并一并计费。"
                            + ("本地分词为估算，需用精确分词器复核。" if estimated else "")
                            + metric_note),
                    evidence=overhead, weight=0.6 if estimated else 1.3,
                ))
            elif not estimated and per_request is not None and \
                    per_request < -max(20, abs(per_request) * 0.5):
                # Only meaningful with exact local counting: a large negative
                # offset then means the upstream under-reports the appended text.
                # With an estimator it just reflects estimator bias.
                signals["hidden_overhead"] = "warn"
            else:
                signals["hidden_overhead"] = "good"
        else:
            signals["hidden_overhead"] = "unknown"

        # ------------------------------------------------- 4. stream vs non-stream
        stream_info = await self._stream_consistency(ctx)
        metrics["stream_consistency"] = stream_info
        if stream_info.get("usable"):
            ratio = stream_info["prompt_ratio"]
            tolerance = max(tol, 0.15)
            if abs(ratio - 1.0) > tolerance:
                signals["stream_consistency"] = "bad"
                findings.append(self.finding(
                    self.check_id, Severity.HIGH, "token",
                    "流式与非流式输入计费不一致",
                    detail=(f"同一请求：流式 prompt_tokens={stream_info['stream_prompt']}，"
                            f"非流式={stream_info['nonstream_prompt']}（比值 {ratio:.2f}）。"),
                    evidence=stream_info, weight=1.1,
                ))
            elif (stream_info.get("text_presence_mismatch")
                  and not stream_info.get("mismatch_explained_by_output_cap")):
                signals["stream_consistency"] = "warn"
                findings.append(self.finding(
                    self.check_id, Severity.MEDIUM, "protocol",
                    "流式响应正文缺失或非流式返回不一致",
                    detail=(f"相同提示的流式文本长度={stream_info['stream_text_chars']}，"
                            f"非流式={stream_info['nonstream_text_chars']}；"
                            "usage 一致不能替代正文完整性验证。"),
                    evidence=stream_info, weight=0.6,
                ))
            elif stream_info.get("mismatch_explained_by_output_cap"):
                # One side spent its whole output budget on the reasoning trace:
                # the comparison is unusable, not a protocol difference.
                signals["stream_consistency"] = "good"
            elif stream_info.get("completion_ratio") is not None and \
                    abs(stream_info["completion_ratio"] - 1.0) > tolerance:
                basis = ("可见输出（已扣除 reasoning_tokens）"
                         if stream_info.get("completion_ratio_basis") ==
                         "visible_completion_minus_reasoning" else "completion_tokens")
                signals["stream_consistency"] = "warn"
                findings.append(self.finding(
                    self.check_id, Severity.MEDIUM, "token",
                    "流式与非流式输出计量有差异",
                    detail=(f"同一提示下流式 {basis}={stream_info['stream_completion']}，"
                            f"非流式={stream_info['nonstream_completion']}（比值 "
                            f"{stream_info['completion_ratio']:.2f}）。"),
                    evidence=stream_info, weight=0.6,
                ))
            elif stream_info.get("text_similarity", 1.0) < 0.85:
                signals["stream_consistency"] = "warn"
                findings.append(self.finding(
                    self.check_id, Severity.LOW, "protocol",
                    "流式与非流式正文差异较大",
                    detail=(f"相同提示下正文相似度为 {stream_info['text_similarity']:.2f}，"
                            "模型生成存在波动，建议重复验证。"),
                    evidence=stream_info, weight=0.3,
                ))
            else:
                signals["stream_consistency"] = "good"
        else:
            signals["stream_consistency"] = "unknown"

        # ------------------------------------------------- 5. cache probes
        # The dedicated `cache` check owns cache read/write continuity with a
        # stronger run-unique prefix flow. Repeating those probes here only costs
        # requests, so they stay available but off by default.
        if bool(cfg.get("cache_probe")):
            cache_info = await self._cache_audit(ctx)
            metrics["cache"] = cache_info
            for key, verdict, finding in cache_info.get("findings", []):
                signals[key] = verdict
                if finding:
                    findings.append(finding)
        else:
            metrics["cache"] = {"probes": [], "findings": [],
                                "note": "缓存注入由 cache 检测项负责；如需在本项重复探测，"
                                        "可在配置中设置 checks.token_audit.cache_probe=true。"}

        # ------------------------------------------------- verdict
        bad = [k for k, v in signals.items() if v == "bad"]
        warn = [k for k, v in signals.items() if v == "warn"]
        good = [k for k, v in signals.items() if v == "good"]
        known = len(bad) + len(warn) + len(good)
        if known == 0:
            reason = ctx.no_evidence_reason(mark)
            if reason:
                metrics["probe_failures"] = reason
                metrics["signals"] = signals
                return self.result(
                    CheckStatus.ERROR, None, 0.0,
                    f"上游未能返回可用响应，token 审计未完成（{reason}）",
                    metrics, findings, started, ctx, error="upstream_unavailable")
            return self.result(
                CheckStatus.INCONCLUSIVE, None, 0.2,
                "上游有响应但缺少可判定字段（usage / reasoning_tokens / 缓存计数），"
                "无法形成 token 审计结论。",
                metrics, findings, started, ctx)
        score = round(100.0 * (len(good) + 0.5 * len(warn)) / known, 2)
        if bad:
            status = CheckStatus.FAIL
        elif warn:
            status = CheckStatus.WARN
        else:
            status = CheckStatus.PASS
        confidence = min(0.95, 0.4 + 0.1 * known)
        summary = (f"Token 审计得分 {score}；" +
                   "、".join(f"{k}={v}" for k, v in signals.items()))
        metrics["signals"] = signals
        return self.result(status, score, confidence, summary, metrics, findings, started, ctx)

    # ------------------------------------------------------------------
    async def _completion_audit(self, ctx: CheckContext) -> dict[str, Any]:
        """Compare usage with the returned ordinary-language text."""
        words = sample_measurement_words(ctx, 32)
        target = " ".join(words)
        resp = await ctx.chat(ProbeRequest(
            model=ctx.spec.model,
            messages=[ChatMessage(role="user",
                                  content=("Output these ordinary English words exactly, "
                                           "separated by single spaces, nothing else:\\n" + target))],
            temperature=0.0, max_tokens=256, purpose="token_audit:completion",
        ), est_tokens=256)
        if not resp.ok or not resp.usage or resp.usage.completion_tokens is None:
            return {"usable": False, "ok": resp.ok, "error": resp.error}
        returned = (resp.text or "").strip()
        reported_total = int(resp.usage.completion_tokens)
        reasoning_tokens = resp.usage.reasoning_tokens
        if not returned:
            return {
                "usable": False,
                "reported": reported_total,
                "reported_total": reported_total,
                "reasoning_tokens": reasoning_tokens,
                "reasoning_text_chars": len(resp.reasoning_text or ""),
                "words_returned": 0,
                "note": "响应没有可计量的可见文本；不把隐藏推理计入可见输出对比",
            }
        if resp.reasoning_text and reasoning_tokens is None:
            return {
                "usable": False,
                "reported": reported_total,
                "reasoning_text_chars": len(resp.reasoning_text),
                "words_returned": len(returned.split()),
                "note": "上游返回隐藏推理但未给 reasoning_tokens，无法与可见文本直接比较",
            }
        visible_reported = max(0, reported_total - int(reasoning_tokens or 0))
        local, method = count_or_estimate(ctx.spec.model, returned)
        if local <= 0:
            return {"usable": False, "reported": visible_reported,
                    "reported_total": reported_total, "reasoning_tokens": reasoning_tokens,
                    "local": local, "local_method": method,
                    "words_returned": len(returned.split()), "note": "输出文本无法计量"}
        ratio = visible_reported / local
        return {
            "usable": True,
            "reported": visible_reported,
            "reported_total": reported_total,
            "reasoning_tokens": reasoning_tokens,
            "local": local,
            "local_method": method,
            "ratio": round(ratio, 4),
            "inflation_percent": round((ratio - 1) * 100, 2),
            "estimated": method != "exact",
            "words_returned": len(returned.split()),
            "words_expected": len(words),
        }

    async def _hidden_overhead(self, ctx: CheckContext) -> dict[str, Any]:
        """Differential test: append a known block, measure Δprompt_tokens.

        The appended block is ordinary prose padded with unique words, so the
        local count is either exact (tiktoken) or a calibrated estimate. Without
        an exact tokenizer the test still runs, but the caller widens the
        threshold and downgrades the verdict instead of skipping the probe
        entirely — that gap used to leave every non-OpenAI target unmeasured.
        """
        block_words = sample_measurement_words(ctx, 120)
        block_words += [f"w{ctx.rng.randrange(10**8):08d}" for _ in range(40)]
        block = " ".join(block_words)
        base_messages = [{"role": "user", "content": "Reply with the word ok."}]
        base_local, base_method = count_messages(ctx.spec.model, base_messages)
        appended_messages = [{"role": "user",
                              "content": base_messages[0]["content"] + "\n" + block}]
        app_local, app_method = count_messages(ctx.spec.model, appended_messages)
        expected_delta = app_local - base_local
        estimated = base_method != "exact" or app_method != "exact"
        if estimated and expected_delta < 100:
            return {"usable": False, "local_method": app_method, "estimated": True,
                    "note": "无精确分词器且追加文本过小，跳过恒定开销测试"}
        r1 = await ctx.chat(ProbeRequest(
            model=ctx.spec.model,
            messages=[ChatMessage(role="user", content=base_messages[0]["content"])],
            temperature=0.0, max_tokens=4, purpose="token_audit:overhead_base",
        ), est_tokens=32)
        r2 = await ctx.chat(ProbeRequest(
            model=ctx.spec.model,
            messages=[ChatMessage(role="user", content=appended_messages[0]["content"])],
            temperature=0.0, max_tokens=4, purpose="token_audit:overhead_appended",
        ), est_tokens=expected_delta + 32)
        if not (r1.ok and r2.ok) or not r1.usage or not r2.usage:
            return {"usable": False, "errors": [r1.error, r2.error],
                    "estimated": estimated}
        p1 = r1.usage.prompt_tokens or 0
        p2 = r2.usage.prompt_tokens or 0
        observed_delta = p2 - p1
        return {
            "usable": True,
            "estimated": estimated,
            "local_method": app_method,
            "expected_delta": expected_delta,
            "observed_delta": observed_delta,
            "offset_per_request": observed_delta - expected_delta,
            "base_reported": p1,
            "appended_reported": p2,
            "note": ("offset_per_request = 追加文本引起的报告增量 − 本地增量；"
                     "正常应为 0±少量封装误差。"),
        }

    async def _stream_consistency(self, ctx: CheckContext) -> dict[str, Any]:
        prompt = "Reply with exactly: consistency-check-ok"
        # The answer is three tokens, but a reasoning relay bills its trace to
        # completion_tokens; a 24-token budget can be eaten entirely by the
        # trace, which used to look like "stream returned no text".
        budget = 512
        common = dict(model=ctx.spec.model,
                      messages=[ChatMessage(role="user", content=prompt)],
                      temperature=0.0, max_tokens=budget)
        r_stream = await ctx.chat(ProbeRequest(**common, stream=True,
                                               purpose="token_audit:stream"),
                                  est_tokens=64)
        r_plain = await ctx.chat(ProbeRequest(**common, stream=False,
                                              purpose="token_audit:nonstream"),
                                 est_tokens=64)
        if not (r_stream.ok and r_plain.ok):
            return {"usable": False, "errors": [r_stream.error, r_plain.error]}
        sp = r_stream.usage.prompt_tokens if r_stream.usage else None
        np_ = r_plain.usage.prompt_tokens if r_plain.usage else None
        if not sp or not np_:
            return {"usable": False, "stream_usage": bool(r_stream.usage),
                    "nonstream_usage": bool(r_plain.usage),
                    "note": "至少一端未返回 usage"}
        stream_text = (r_stream.text or "").strip()
        plain_text = (r_plain.text or "").strip()
        stream_completion = r_stream.usage.completion_tokens if r_stream.usage else None
        nonstream_completion = r_plain.usage.completion_tokens if r_plain.usage else None

        # Reasoning models report reasoning inside completion_tokens; its length
        # varies run to run, so comparing raw completion counts would flag a
        # difference on every reasoning endpoint. Subtract the reported
        # reasoning counters when both sides expose them, and refuse to compare
        # when reasoning is visible but not counted.
        def _visible(resp: Any) -> tuple[int | None, int | None]:
            usage = resp.usage
            if usage is None or usage.completion_tokens is None:
                return None, None
            reasoning = usage.reasoning_tokens
            if reasoning is None:
                if resp.reasoning_text:
                    return None, None
                return usage.completion_tokens, None
            return max(0, usage.completion_tokens - int(reasoning)), int(reasoning)

        stream_visible, stream_reasoning = _visible(r_stream)
        plain_visible, plain_reasoning = _visible(r_plain)
        completion_ratio = (
            round(stream_visible / plain_visible, 4)
            if stream_visible is not None and plain_visible else None
        )
        # A side that hit the output cap without emitting text was starved by
        # its reasoning trace, not served an incomplete body: do not report a
        # protocol mismatch for an unusable comparison.
        cap_limited = {
            "stream": hit_output_cap(r_stream, budget),
            "nonstream": hit_output_cap(r_plain, budget),
        }
        text_missing = bool(stream_text) != bool(plain_text)
        mismatch_explained = text_missing and (
            (not stream_text and cap_limited["stream"])
            or (not plain_text and cap_limited["nonstream"])
        )
        return {
            "usable": True,
            "output_budget_tokens": budget,
            "stream_prompt": sp,
            "nonstream_prompt": np_,
            "prompt_ratio": round(sp / np_, 4) if np_ else None,
            "stream_completion": stream_completion,
            "nonstream_completion": nonstream_completion,
            "stream_visible_completion": stream_visible,
            "nonstream_visible_completion": plain_visible,
            "stream_reasoning_tokens": stream_reasoning,
            "nonstream_reasoning_tokens": plain_reasoning,
            "completion_ratio": completion_ratio,
            "completion_ratio_basis": ("visible_completion_minus_reasoning"
                                       if completion_ratio is not None
                                       and (stream_reasoning is not None
                                            or plain_reasoning is not None)
                                       else "completion_tokens"),
            "text_similarity": round(similarity(stream_text, plain_text), 3),
            "text_presence_mismatch": text_missing,
            "mismatch_explained_by_output_cap": mismatch_explained,
            "cap_limited": cap_limited,
            "stream_text_chars": len(stream_text),
            "nonstream_text_chars": len(plain_text),
            "stream_chunks": r_stream.stream_chunks,
        }

    async def _cache_audit(self, ctx: CheckContext) -> dict[str, Any]:
        """Cache claims must be impossible on unique random prefixes."""
        out: dict[str, Any] = {"probes": [], "findings": []}
        protocol = ctx.spec.protocol

        # --- probe A: unique prefix, no cache request ------------------
        unique_words = [f"c{ctx.rng.randrange(10**9):09d}" for _ in range(500)]
        unique_prefix = " ".join(unique_words)
        messages = [{"role": "user",
                     "content": f"{unique_prefix}\n\nReply with only: cached?"}]
        local, method = count_messages(ctx.spec.model, messages)
        resp_a = await ctx.chat(ProbeRequest(
            model=ctx.spec.model,
            messages=[ChatMessage(role="user", content=messages[0]["content"])],
            temperature=0.0, max_tokens=8, purpose="token_audit:cache_unique",
        ), est_tokens=local)
        usage_a = resp_a.usage
        entry_a = {
            "probe": "unique_prefix_no_cache_request",
            "local_tokens": local,
            "local_method": method,
            "reported_prompt": usage_a.prompt_tokens if usage_a else None,
            "reported_cached": usage_a.cached_tokens if usage_a else None,
            "reported_cache_read": usage_a.cache_read_tokens if usage_a else None,
            "reported_cache_creation": usage_a.cache_creation_tokens if usage_a else None,
            "ok": resp_a.ok,
        }
        out["probes"].append(entry_a)
        if usage_a is not None and resp_a.ok:
            cached = max(usage_a.cached_tokens or 0, usage_a.cache_read_tokens or 0)
            if cached > 0:
                finding = self.finding(
                    self.check_id, Severity.CRITICAL, "token",
                    "缓存造假：全新随机前缀被报告为缓存命中",
                    detail=(f"本次请求使用了每轮随机生成、从未发送过的 {local} token 前缀，"
                            f"但上游报告 cached/read tokens={cached}。该前缀不可能存在缓存，"
                            "属于虚报缓存命中（通常会以折扣价计费却在账单上做手脚）。"),
                    evidence=entry_a, weight=1.5,
                )
                out["findings"].append(("cache_fake_hit", "bad", finding))
            # cache_read can never exceed prompt tokens
            read = usage_a.cache_read_tokens or 0
            if read and usage_a.prompt_tokens and read > usage_a.prompt_tokens:
                finding = self.finding(
                    self.check_id, Severity.CRITICAL, "token",
                    "缓存读取量为不可能值（cache_read > prompt_tokens）",
                    detail=f"cache_read_input_tokens={read} 大于 prompt_tokens="
                           f"{usage_a.prompt_tokens}，数据自相矛盾。",
                    evidence=entry_a, weight=1.5,
                )
                out["findings"].append(("cache_impossible", "bad", finding))
            if "cache_fake_hit" not in [f[0] for f in out["findings"]] and \
               "cache_impossible" not in [f[0] for f in out["findings"]]:
                out["findings"].append(("cache_unique_prefix", "good", None))

        # --- probe B: anthropic explicit cache_control -----------------
        if protocol == Protocol.ANTHROPIC_MESSAGES:
            big_prefix = " ".join(f"d{ctx.rng.randrange(10**9):09d}" for _ in range(2000))
            body_messages = [{
                "role": "user",
                "content": [
                    {"type": "text", "text": big_prefix,
                     "cache_control": {"type": "ephemeral"}},
                    {"type": "text", "text": "Reply with only: ok"},
                ],
            }]
            r1 = await ctx.chat(ProbeRequest(
                model=ctx.spec.model,
                messages=[ChatMessage(role="user", content=big_prefix)],
                temperature=0.0, max_tokens=8, purpose="token_audit:cache_write",
                extra={"raw_body": {"messages": body_messages}},
            ), est_tokens=2200)
            u1 = r1.usage
            entry_b1 = {
                "probe": "cache_control_first_call",
                "ok": r1.ok,
                "prompt": u1.prompt_tokens if u1 else None,
                "cache_creation": u1.cache_creation_tokens if u1 else None,
                "cache_read": u1.cache_read_tokens if u1 else None,
            }
            body_messages2 = [{
                "role": "user",
                "content": [
                    {"type": "text", "text": big_prefix,
                     "cache_control": {"type": "ephemeral"}},
                    {"type": "text", "text": "Reply with only: ok again"},
                ],
            }]
            r2 = await ctx.chat(ProbeRequest(
                model=ctx.spec.model,
                messages=[ChatMessage(role="user", content=big_prefix)],
                temperature=0.0, max_tokens=8, purpose="token_audit:cache_read",
                extra={"raw_body": {"messages": body_messages2}},
            ), est_tokens=2200)
            u2 = r2.usage
            entry_b2 = {
                "probe": "cache_control_second_call",
                "ok": r2.ok,
                "prompt": u2.prompt_tokens if u2 else None,
                "cache_creation": u2.cache_creation_tokens if u2 else None,
                "cache_read": u2.cache_read_tokens if u2 else None,
            }
            out["probes"].extend([entry_b1, entry_b2])
            if r1.ok and r2.ok and u1 and u2:
                wrote = (u1.cache_creation_tokens or 0)
                read = (u2.cache_read_tokens or 0)
                if wrote == 0 and read == 0:
                    out["findings"].append(("cache_not_supported", "unknown", None))
                    out["note"] = ("上游未报告缓存写入/读取；Anthropic 协议下可能被中转层剥离"
                                   "（无法据此定罪，但计费不可审计）")
                elif wrote > 0 and read == 0:
                    finding = self.finding(
                        self.check_id, Severity.HIGH, "billing",
                        "缓存写入后同前缀第二次请求未命中缓存（缓存计费不一致）",
                        detail=(f"第一次请求报告 cache_creation={wrote}，"
                                f"第二次相同前缀报告 cache_read=0。"
                                "写入的缓存从未可读，可能仅用于收取缓存写入费。"),
                        evidence={"first": entry_b1, "second": entry_b2}, weight=1.2,
                    )
                    out["findings"].append(("cache_write_only", "bad", finding))
                elif wrote == 0 and read > 0:
                    finding = self.finding(
                        self.check_id, Severity.CRITICAL, "token",
                        "未写入即命中缓存（造假）",
                        detail=(f"首次请求 cache_creation=0，第二次却报告 cache_read={read}。"
                                "该前缀是本轮随机生成的，不可能预先存在。"),
                        evidence={"first": entry_b1, "second": entry_b2}, weight=1.5,
                    )
                    out["findings"].append(("cache_no_write_hit", "bad", finding))
                else:
                    out["findings"].append(("cache_flow", "good", None))
                    if wrote and read and read > wrote * 3:
                        out["findings"].append(("cache_read_exceeds_write", "warn", None))

            # --- probe C: below-minimum prefix must not be cached -----
            short_prefix = " ".join(f"e{ctx.rng.randrange(10**6):06d}" for _ in range(60))
            body_short = [{
                "role": "user",
                "content": [
                    {"type": "text", "text": short_prefix,
                     "cache_control": {"type": "ephemeral"}},
                    {"type": "text", "text": "Reply with only: ok"},
                ],
            }]
            r3 = await ctx.chat(ProbeRequest(
                model=ctx.spec.model,
                messages=[ChatMessage(role="user", content=short_prefix)],
                temperature=0.0, max_tokens=8, purpose="token_audit:cache_short",
                extra={"raw_body": {"messages": body_short}},
            ), est_tokens=120)
            u3 = r3.usage
            entry_c = {"probe": "cache_control_short_prefix", "ok": r3.ok,
                       "prompt": u3.prompt_tokens if u3 else None,
                       "cache_creation": u3.cache_creation_tokens if u3 else None}
            out["probes"].append(entry_c)
            if r3.ok and u3 and (u3.cache_creation_tokens or 0) > 0:
                local_short, _ = count_messages(ctx.spec.model,
                                                [{"role": "user", "content": short_prefix}])
                finding = self.finding(
                    self.check_id, Severity.HIGH, "token",
                    "低于缓存最小长度的前缀被收取缓存写入费",
                    detail=(f"前缀仅约 {local_short} token（缓存门槛通常 ≥1024），"
                            f"上游却报告 cache_creation={u3.cache_creation_tokens}。"),
                    evidence={**entry_c, "local_tokens": local_short}, weight=1.1,
                )
                out["findings"].append(("cache_subminimum_write", "bad", finding))
        else:
            out["note"] = "非 Anthropic 协议，跳过显式 cache_control 写入/读取流程测试"

        if not out["findings"]:
            out["findings"].append(("cache_audit", "unknown", None))
        return out
