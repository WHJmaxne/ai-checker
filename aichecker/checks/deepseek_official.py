"""Heuristic protocol checks for claimed DeepSeek OpenAI-compatible endpoints.

The signals below describe observed API behavior; none is cryptographic proof of
vendor identity.  The probes are intentionally small and all use CheckContext
so request and token budgets are honored.
"""
from __future__ import annotations

import json
import re
import time
from typing import Any

from ..models import ChatMessage, CheckStatus, ProbeRequest, ProbeResponse, Severity
from .base import Check, CheckContext, register


@register
class DeepSeekOfficialCheck(Check):
    check_id = "deepseek_official"
    title = "DeepSeek API 行为核验（启发式）"
    category = "provider"
    description = ("检查 DeepSeek API 常见的 logprobs、缓存用量、工具调用、参数边界、"
                   "SSE、指纹与搜索行为；所有结论仅为启发式判断。")

    async def run(self, ctx: CheckContext):  # type: ignore[override]
        started = time.perf_counter()
        if not _is_deepseek(ctx):
            metrics = {"verdict": "unknown", "heuristic": True, "skipped": True,
                       "skip_reason": "Target model and declared family are not DeepSeek."}
            return self.result(CheckStatus.SKIPPED, None, 0.0,
                               "目标未声明或识别为 DeepSeek，跳过厂商特定探针。",
                               metrics, [], started, ctx)
        checks: dict[str, dict[str, Any]] = {}
        findings = []

        checks["logprobs"] = await self._logprobs(ctx)
        checks["sse_wire"] = await self._sse_wire(ctx)
        checks["usage_cache_fields"] = self._usage_cache_fields(
            checks["logprobs"], checks["sse_wire"])
        checks["tool_call_id"] = await self._tool_call_id(ctx)
        checks["param_variants"] = await self._param_variants(ctx)
        checks["system_fingerprint"] = self._system_fingerprint(
            ctx, checks["logprobs"], checks["sse_wire"], checks["tool_call_id"])
        checks["native_search"] = await self._native_search(ctx)

        for name, detail in checks.items():
            if detail["verdict"] == "suspicious":
                findings.append(self.finding(
                    self.check_id, Severity.MEDIUM, "provider",
                    f"DeepSeek 行为探针异常：{name}", detail=detail.get("note", ""),
                    evidence=detail, weight=0.7,
                ))
            elif detail["verdict"] == "unofficial":
                findings.append(self.finding(
                    self.check_id, Severity.HIGH, "provider",
                    f"声明型号与响应身份线索不一致：{name}",
                    detail=detail.get("note", ""), evidence=detail, weight=1.0,
                ))

        hard_checks = [item for item in checks.values()
                       if not item.get("skipped") and not item.get("soft")]
        hard_failures = [item for item in hard_checks
                         if item.get("verdict") not in {"official"}]
        softland_detected = bool(checks["param_variants"].get("softland_detected"))
        if softland_detected or len(hard_failures) >= 2:
            verdict = "unofficial"
        elif len(hard_failures) == 1:
            verdict = "suspicious"
        elif len(hard_checks) >= 3:
            verdict = "official"
        else:
            verdict = "unknown"
        status = {
            "official": CheckStatus.PASS,
            "suspicious": CheckStatus.WARN,
            "unofficial": CheckStatus.FAIL,
            "unknown": CheckStatus.INCONCLUSIVE,
        }[verdict]
        metrics = {
            "verdict": verdict,
            "heuristic": True,
            "softland_detected": softland_detected,
            "hard_passed": len(hard_checks) - len(hard_failures),
            "hard_total": len(hard_checks),
            "limitation": ("API 字段和行为可被兼容层模拟、过滤或重写；official 不是厂商身份的证明。"),
            "checks": checks,
        }
        states = [item["verdict"] for item in checks.values()]
        summary = (f"DeepSeek API 启发式结论：{verdict}；"
                   f"核心通过 {len(hard_checks) - len(hard_failures)}/{len(hard_checks)} 项。")
        return self.result(status, None, _confidence(states), summary, metrics,
                           findings, started, ctx)

    async def _call(self, ctx: CheckContext, purpose: str, body: dict[str, Any],
                    *, messages: list[ChatMessage] | None = None, stream: bool = False,
                    temperature: float = 0.0, max_tokens: int = 32,
                    est_tokens: int = 96) -> ProbeResponse:
        request = ProbeRequest(
            model=ctx.spec.model,
            messages=messages or [ChatMessage(role="user", content="Reply only: OK")],
            temperature=temperature,
            max_tokens=max_tokens,
            stream=stream,
            purpose=f"deepseek_official:{purpose}",
            extra={"raw_body": body},
        )
        return await ctx.chat(request, est_tokens=est_tokens)

    async def _logprobs(self, ctx: CheckContext) -> dict[str, Any]:
        response = await self._safe_call(
            ctx, "logprobs", {"logprobs": True, "top_logprobs": 5},
            messages=[ChatMessage(role="user", content="Complete with one word only: The capital of France is")],
            temperature=0.0, max_tokens=24,
        )
        raw = _raw(response)
        usage_observation = _usage_observation(response, _usage_raw(response))
        fingerprint = raw.get("system_fingerprint")
        if not response.ok:
            result = _missing(response)
            result.update({"usage_observation": usage_observation,
                           "system_fingerprint": fingerprint})
            return result
        content = response.logprobs
        choice = _first_choice(raw)
        lp = choice.get("logprobs") if isinstance(choice, dict) else None
        if not content and isinstance(lp, dict):
            content = lp.get("content") or lp.get("reasoning_content")
        details = {
            "response_ok": True,
            "response_keys": list(raw)[:20],
            "usage_observation": usage_observation,
            "system_fingerprint": fingerprint,
            "logprob_items": len(content) if isinstance(content, list) else 0,
        }
        if isinstance(content, list) and content:
            return _evidence("official", "成功响应包含 token logprobs。", **details)
        return _evidence("suspicious", "HTTP 200 响应没有可见 content/reasoning_content logprobs。",
                         hard_failure=True, **details)

    def _usage_cache_fields(self, logprobs: dict[str, Any],
                            sse: dict[str, Any]) -> dict[str, Any]:
        observations = []
        for name, result in (("logprobs", logprobs), ("sse", sse)):
            observation = result.get("usage_observation")
            if isinstance(observation, dict):
                observations.append({"source": name, **observation})
        # Reference precedence: nonempty non-stream usage wins, even when it
        # is invalid; only absent usage falls back to the final SSE usage map.
        observed = next((row for row in observations if row.get("usage_keys")), None)
        if observed is None:
            return _evidence("unknown", "没有采集到有效 usage 对象。",
                             skipped=True, observations=observations)
        if observed.get("valid_fields"):
            usage = observed.get("usage") or {}
            prompt = usage.get("prompt_tokens")
            hit = usage.get("prompt_cache_hit_tokens")
            miss = usage.get("prompt_cache_miss_tokens")
            if _is_int(prompt) and prompt > 0 and hit + miss != prompt:
                return _evidence("suspicious", "缓存 hit+miss 与 prompt_tokens 总数不一致。",
                                 hard_failure=True, observations=observations)
            return _evidence("official", "用量含官方整数缓存 hit/miss 字段。",
                             observations=observations, hard_failure=False)
        if observed.get("evidence_limited"):
            return _evidence("unknown", "SSE usage 证据受限，不能确认缓存字段缺失。",
                             skipped=True, observations=observations)
        return _evidence("suspicious", "usage 缺少官方缓存 hit/miss 字段或字段类型不正确。",
                         hard_failure=True, observations=observations)

    async def _tool_call_id(self, ctx: CheckContext) -> dict[str, Any]:
        name = "get_weather"
        response = await self._safe_call(ctx, "tool_call_id", {
            "tools": [{"type": "function", "function": {
                "name": name, "description": "Get current weather for a city",
                "parameters": {"type": "object", "properties": {
                    "city": {"type": "string"}}, "required": ["city"]},
            }}],
            "tool_choice": "auto",
        }, messages=[ChatMessage(role="user", content="Call get_weather for Tokyo now.")],
           max_tokens=192)
        if not response.ok:
            return _missing(response)
        calls = _tool_calls(response)
        if not calls:
            return _evidence("unknown", "未触发工具调用，无法检查工具调用 ID。",
                             skipped=True, response_ok=True)
        ids = [str(item.get("id") or "") for item in calls if isinstance(item, dict)]
        valid = [value for value in ids if re.fullmatch(r"call_\d{1,2}_[A-Za-z0-9_-]{8,}", value)]
        metrics = {
            "tool_call_ids": ids,
            "system_fingerprint": _raw(response).get("system_fingerprint"),
        }
        if valid:
            return _evidence("official", "工具调用 ID 符合指定 call_ 格式。", **metrics)
        return _evidence("suspicious", "工具调用 ID 不符合指定形态。", **metrics)

    async def _param_variants(self, ctx: CheckContext) -> dict[str, Any]:
        specs = [
            ("temperature_99", {"temperature": 99}, ("temperature", "[0, 2]", "range")),
            ("top_p_5", {"top_p": 5}, ("top_p", "(0, 1.0]", "range")),
            ("n_2", {"n": 2}, ("only n = 1", "invalid n")),
            ("max_tokens_0", {"max_tokens": 0}, ("max_tokens", "range")),
        ]
        rows = []
        answered = strict_errors = official_hits = bad_200 = server_500 = 0
        softland = False
        for name, body, markers in specs:
            request_body = {"model": ctx.spec.model,
                            "messages": [{"role": "user", "content": "hi"}],
                            **body}
            response = await self._safe_call(
                ctx, f"param:{name}", request_body,
                messages=[ChatMessage(role="user", content="hi")],
                est_tokens=48,
            )
            status = response.http_status
            error_text = response.error or ""
            raw_text = json.dumps(_raw(response), ensure_ascii=False)
            combined = f"{error_text} {raw_text}".casefold()
            transient = (response.error_kind in {"budget", "timeout", "network"}
                         or status in {None, 0, 408, 429, 502, 503, 504})
            row: dict[str, Any] = {
                "variant": name, "http_status": status, "ok": response.ok,
                "error": error_text[:250], "request_body": body,
                "skipped": transient,
            }
            if transient:
                state = "unknown"
            else:
                answered += 1
                if status in (400, 422):
                    strict_errors += 1
                    has_request_id = bool(re.search(r"request[_ -]?id", combined))
                    has_expected_error = any(marker.casefold() in combined for marker in markers)
                    official_message = has_request_id or has_expected_error
                    official_hits += int(official_message)
                    state = "official" if official_message else "suspicious"
                elif response.ok:
                    bad_200 += 1
                    soft_marker = ("_bad_request_softland" in combined or
                                   '"badreq-' in combined)
                    softland = softland or soft_marker
                    state = "unofficial" if soft_marker else "suspicious"
                else:
                    server_500 += int(status == 500)
                    state = "suspicious"
            row["verdict"] = state
            rows.append(row)

        passed = (answered > 0 and strict_errors >= answered - 1 and strict_errors >= 2
                  and official_hits >= 2 and server_500 == 0 and bad_200 == 0)
        if softland or bad_200 >= 2:
            state = "unofficial"
        elif passed:
            state = "official"
        elif answered:
            state = "suspicious"
        else:
            state = "unknown"
        return {
            "verdict": state,
            "skipped": answered == 0,
            "hard_failure": answered > 0 and not passed,
            "softland_detected": softland or bad_200 >= 2,
            "strict_400": strict_errors,
            "official_error_evidence": official_hits,
            "answered_variants": answered,
            "server_500": server_500,
            "note": ("四个非法参数逐项提交；至少两个带官方 request_id/字段口径的 400/422，"
                     "且不出现 HTTP 200/500，才按严格处理。"),
            "variants": rows,
        }

    async def _sse_wire(self, ctx: CheckContext) -> dict[str, Any]:
        response = await self._safe_call(ctx, "sse_wire", {"stream": True},
                                         stream=True, est_tokens=64)
        if not response.ok:
            return _missing(response)
        usage = _usage_raw(response)
        frames = response.stream_frames
        raw = _raw(response)
        done = response.stream_done
        if done is None:
            for key in ("_stream_done", "done"):
                if isinstance(raw.get(key), bool):
                    done = raw[key]
                    break
        cache_names = {"prompt_cache_hit_tokens", "prompt_cache_miss_tokens"}
        # Reference wire check tests key presence, not numeric validity. The
        # separate usage check validates types and hit+miss arithmetic.
        cache_seen = any(isinstance(frame.get("usage"), dict) and
                         cache_names.issubset(frame["usage"]) for frame in frames)
        logprobs_seen = any("logprobs" in choice for frame in frames
                            for choice in frame.get("choices", []) if isinstance(choice, dict))
        reordered = any("usage" in frame and frame.get("_first_key") == "choices"
                        for frame in frames)
        fingerprint = next((frame.get("system_fingerprint") for frame in frames
                            if frame.get("system_fingerprint")), raw.get("system_fingerprint"))
        limited = response.stream_evidence_truncated or response.stream_parse_errors > 0
        details = {
            "response_ok": True,
            "usage_observation": _usage_observation(response, usage),
            "system_fingerprint": fingerprint,
            "stream_chunks": response.stream_chunks,
            "done_observed": done,
            "stream_complete": response.stream_complete if response.stream_complete is not None else done,
            "raw_frames_available": bool(frames),
            "raw_wire_available": False,
            "evidence_scope": "limited_parsed_sse_frames",
            "evidence_truncated": response.stream_evidence_truncated,
            "parse_errors": response.stream_parse_errors,
            "logprobs_key": logprobs_seen,
            "cache_fields": _cache_field_names(usage),
            "cache_keys_observed": cache_seen,
            "reordered_final": reordered,
        }
        if done is False:
            return _evidence("suspicious", "SSE 流未以 [DONE] 正常结束。",
                             hard_failure=True, **details)
        if done is None or not frames and response.stream_done is None:
            return _evidence("unknown", "缺少原始 SSE 帧或终止标记观测，无法确认流式结构。",
                             skipped=True, transport_limited=True, **details)
        if cache_seen:
            note = ("SSE 包含 [DONE]、logprobs 键及缓存 hit/miss 字段，未观察到末块键序重排。"
                    if logprobs_seen and not reordered else
                    "SSE 包含 [DONE] 与缓存字段；参考规则允许空 logprobs 被剥离或末块键序变化。")
            return _evidence("official", note, hard_failure=False, **details)
        if limited:
            return _evidence("unknown", "SSE 帧截断或解析受限，不能断言缓存字段缺失。",
                             skipped=True, transport_limited=True, **details)
        return _evidence("suspicious", "SSE 缺少原生缓存 hit/miss 字段。",
                         hard_failure=True, **details)

    def _system_fingerprint(self, ctx: CheckContext,
                            logprobs: dict[str, Any],
                            sse: dict[str, Any],
                            tool_call: dict[str, Any]) -> dict[str, Any]:
        observations = [logprobs, sse, tool_call]
        fingerprint = next((str(item.get("system_fingerprint")) for item in observations
                            if item.get("system_fingerprint")), "")
        if not fingerprint:
            if all(item.get("skipped") for item in observations):
                return _evidence("unknown", "没有成功响应可用于读取 system_fingerprint。",
                                 skipped=True)
            return _evidence("suspicious", "成功响应中没有 system_fingerprint 字段。")
        if not re.fullmatch(r"[0-9a-f]{32}", fingerprint):
            return _evidence("suspicious", "system_fingerprint 格式不是 32 位小写十六进制。",
                             system_fingerprint=fingerprint[:160])
        baselines = _known_fingerprint_baselines(ctx)
        if fingerprint in baselines:
            return _evidence("official", "system_fingerprint 命中已知基线。",
                             system_fingerprint=fingerprint, evidence_strength="baseline",
                             soft=False, known_baseline_match=True)
        if baselines:
            return _evidence("suspicious", "指纹格式有效但偏离已知快照；该项只作为软佐证。",
                             system_fingerprint=fingerprint, evidence_strength="soft",
                             soft=True, known_baseline_match=False)
        return _evidence("official", "格式有效的 system_fingerprint 是软线索，没有已知基线可比对。",
                         system_fingerprint=fingerprint, evidence_strength="soft",
                         soft=True, known_baseline_match=None)

    async def _native_search(self, ctx: CheckContext) -> dict[str, Any]:
        query = "DeepSeek"
        prior_evidence = _prior_search_evidence(ctx.extra.get("prior_results"))
        response = await self._search_post(ctx, query)
        if not response.ok:
            outcome = _missing(response)
            outcome["soft"] = True
            outcome["prior_search_evidence"] = prior_evidence
            outcome["transport_note"] = "Native search is a separate /tools/search route."
            return outcome
        raw = _raw(response)
        if "results" in raw:
            return _evidence("official", "独立 /tools/search 响应包含 results 字段。",
                             soft=True, endpoint=response.request.get("endpoint"),
                             search_evidence_keys=["results"],
                             prior_search_evidence=prior_evidence)
        return _evidence("suspicious", "搜索端点响应缺少 results 字段。",
                         soft=True, endpoint=response.request.get("endpoint"),
                         response_keys=list(raw)[:25], prior_search_evidence=prior_evidence)

    async def _search_post(self, ctx: CheckContext, query: str) -> ProbeResponse:
        """Use the provider's separate search route while reserving CheckContext budget."""
        base = (ctx.spec.base_url or "").rstrip("/")
        if not base:
            return ProbeResponse(ok=False, error="missing target base URL", error_kind="network")
        endpoint = base + ("/tools/search" if base.endswith("/v1") else "/v1/tools/search")
        estimate = 64
        async with ctx._lock:
            if not ctx.budget.can_spend(estimate):
                return ProbeResponse(ok=False, error="budget exhausted", error_kind="budget")
            ctx.budget.reserve_request(estimate)
            ctx.used_requests += 1
            ctx.probe_count += 1
        try:
            client = getattr(ctx.client, "_client", None)
            if client is None:
                raise RuntimeError("ProbeClient HTTP session is not open")
            response = await client.post(
                endpoint,
                headers=ctx.client.auth_headers(ctx.spec.protocol),
                json={"query": query, "count": 1, "need_content": False},
            )
            try:
                data = response.json()
            except Exception:
                data = None
            status_code = int(response.status_code)
            parsed = data if isinstance(data, dict) else None
            result = ProbeResponse(
                ok=200 <= status_code < 300,
                http_status=status_code,
                raw_response=parsed,
                error=None if 200 <= status_code < 300 else str(
                    (parsed or {}).get("error") or getattr(response, "text", "") or f"HTTP {status_code}"),
                error_kind="" if 200 <= status_code < 300 else "http_error",
                request={"endpoint": endpoint, "method": "POST",
                         "body": {"query": query, "count": 1, "need_content": False}},
            )
            return result
        except Exception as exc:
            return ProbeResponse(ok=False, error=f"{type(exc).__name__}: {exc}",
                                 error_kind="network",
                                 request={"endpoint": endpoint, "method": "POST"})
        finally:
            async with ctx._lock:
                ctx.budget.settle_request(estimate, 0)

    async def _safe_call(self, ctx: CheckContext, purpose: str, body: dict[str, Any],
                         **kwargs: Any) -> ProbeResponse:
        try:
            return await self._call(ctx, purpose, body, **kwargs)
        except Exception as exc:
            return ProbeResponse(ok=False, error=f"{type(exc).__name__}: {exc}",
                                 error_kind="network")


def _raw(response: ProbeResponse) -> dict[str, Any]:
    return response.raw_response if isinstance(response.raw_response, dict) else {}


def _first_choice(raw: dict[str, Any]) -> dict[str, Any]:
    choices = raw.get("choices")
    return choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], dict) else {}


def _tool_calls(response: ProbeResponse) -> list[dict[str, Any]]:
    message = _first_choice(_raw(response)).get("message")
    if not isinstance(message, dict):
        return []
    calls = message.get("tool_calls")
    if not isinstance(calls, list):
        return []
    return [item for item in calls if isinstance(item, dict)]


def _usage_raw(response: ProbeResponse) -> dict[str, Any]:
    for frame in reversed(response.stream_frames):
        usage = frame.get("usage")
        if isinstance(usage, dict) and usage:
            return usage
    raw_usage = _raw(response).get("usage")
    if isinstance(raw_usage, dict) and raw_usage:
        return raw_usage
    return response.usage.raw if response.usage and isinstance(response.usage.raw, dict) else {}


def _cache_field_names(usage: dict[str, Any]) -> list[str]:
    found = []
    for key in ("prompt_cache_hit_tokens", "prompt_cache_miss_tokens"):
        if key in usage:
            found.append(key)
    return found


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _usage_observation(response: ProbeResponse, usage: dict[str, Any]) -> dict[str, Any]:
    fields = ("prompt_cache_hit_tokens", "prompt_cache_miss_tokens")
    relevant = {key: value for key, value in usage.items()
                if key in fields or key == "prompt_tokens"}
    return {
        "ok": response.ok,
        "http_status": response.http_status,
        "usage_keys": sorted(usage)[:30],
        "valid_fields": all(_is_int(usage.get(key)) for key in fields),
        "evidence_limited": response.stream_evidence_truncated or response.stream_parse_errors > 0,
        "usage": relevant,
        "skipped": _missing(response).get("skipped", False) if not response.ok else False,
    }


def _cache_observation(response: ProbeResponse, usage: dict[str, Any], label: str) -> dict[str, Any]:
    fields = ("prompt_cache_hit_tokens", "prompt_cache_miss_tokens")
    valid = all(_is_int(usage.get(key)) for key in fields)
    return {
        "attempt": label,
        "ok": response.ok,
        "usage_keys": sorted(usage)[:30],
        "cache_fields": [key for key in fields if key in usage],
        "valid_fields": valid,
        "cache_values": {key: usage[key] for key in fields if _is_int(usage.get(key))},
        "error": response.error,
    }


def _missing(response: ProbeResponse) -> dict[str, Any]:
    status = response.http_status
    skipped = (response.error_kind in {"budget", "timeout", "network"}
               or status in {None, 0, 408, 429}
               or isinstance(status, int) and status >= 500)
    return {
        "verdict": "unknown" if skipped else "suspicious",
        "skipped": skipped,
        "note": "请求暂不可用，无法形成硬证据。" if skipped else "上游拒绝或响应缺少所需的协议证据。",
        "ok": response.ok, "http_status": status,
        "error_kind": response.error_kind, "error": (response.error or "")[:250],
    }


def _evidence(verdict: str, note: str, **values: Any) -> dict[str, Any]:
    return {"verdict": verdict, "note": note, **values}


def _is_deepseek(ctx: CheckContext) -> bool:
    model = (ctx.spec.model or "").casefold()
    family = (ctx.spec.declared_family or "").casefold().replace("_", "-")
    return "deepseek" in model or family in {"deepseek", "deep-seek"}


def _known_fingerprint_baselines(ctx: CheckContext) -> set[str]:
    model = str(ctx.spec.model or "").strip().lower().rsplit("/", 1)[-1]
    values: set[str] = set()
    if model == "deepseek-flash" or model == "deepseek-v4.1-flash" \
            or model.startswith("deepseek-v4.1-flash-"):
        values.add("bc19ba97cbe016479903222bb1578db6")
    elif model == "deepseek-v4-pro" or model.startswith("deepseek-v4-pro-"):
        values.add("d400d062347a13495558bb956f2a0a0c")
    sources = [ctx.extra if isinstance(ctx.extra, dict) else {},
               ctx.spec.extra if isinstance(ctx.spec.extra, dict) else {}]
    keys = ("deepseek_system_fingerprint_baseline", "system_fingerprint_baseline")
    for source in sources:
        for key in keys:
            raw = source.get(key)
            candidates = raw if isinstance(raw, (list, tuple, set)) else [raw]
            for candidate in candidates:
                if isinstance(candidate, str) and re.fullmatch(r"[0-9a-f]{32}", candidate):
                    values.add(candidate)
    return values


def _prior_search_evidence(prior: Any) -> list[dict[str, Any]]:
    if not isinstance(prior, dict):
        return []
    matches = []
    for check_id, result in prior.items():
        if not isinstance(result, dict):
            continue
        metrics = result.get("metrics") if isinstance(result.get("metrics"), dict) else {}
        candidates = {key: value for key, value in metrics.items()
                      if any(term in key.casefold() for term in ("search", "web", "tool"))}
        if candidates:
            matches.append({"check_id": str(check_id), "status": result.get("status"),
                            "summary": str(result.get("summary") or "")[:180],
                            "evidence_keys": sorted(candidates)[:12]})
    return matches[:10]


def _clearly_foreign_model(model: str) -> bool:
    value = model.casefold()
    return any(marker in value for marker in ("gpt-", "claude", "gemini", "qwen", "kimi", "moonshot"))


def _confidence(states: list[str]) -> float:
    observed = sum(state != "unknown" for state in states)
    return min(0.75, 0.15 + observed * 0.08)
