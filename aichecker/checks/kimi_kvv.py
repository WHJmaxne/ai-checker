"""Heuristic Kimi / Moonshot API behavior checks.

The checks exercise request validation and observable response contracts. They
are deliberately described as heuristic: compatible gateways can imitate or
strip every signal tested here.
"""
from __future__ import annotations

import asyncio
import json
import math
import re
import time
from typing import Any

from ..models import ChatMessage, CheckStatus, ProbeRequest, ProbeResponse, Severity
from .base import Check, CheckContext, register


@register
class KimiKVVCheck(Check):
    check_id = "kimi_kvv"
    title = "Kimi API 行为核验（启发式）"
    category = "provider"
    description = ("验证 Kimi 常见参数、工具、结构化输出、用量与 thinking 行为；"
                   "仅为启发式兼容性线索，不构成厂商身份证明。")

    async def run(self, ctx: CheckContext):  # type: ignore[override]
        started = time.perf_counter()
        if not _is_kimi(ctx):
            metrics = {"verdict": "unknown", "heuristic": True, "skipped": True,
                       "skip_reason": "Target model and declared family are not Kimi/Moonshot."}
            return self.result(CheckStatus.SKIPPED, None, 0.0,
                               "目标未声明或识别为 Kimi，跳过厂商特定探针。",
                               metrics, [], started, ctx)
        semaphore = asyncio.Semaphore(4)
        k3 = _is_k3(ctx)
        cases = [
            ("param_bounds", lambda: self._param_bounds(ctx, semaphore)),
            ("immutable_params", lambda: self._immutable_params(ctx, semaphore)),
            ("tool_name_128", lambda: self._tool_name_128(ctx, semaphore)),
            ("schema_pattern", lambda: self._schema_pattern(ctx, semaphore)),
            ("toolcall_reject", lambda: self._toolcall_reject(ctx, semaphore)),
            ("tool_choice_none", lambda: self._tool_choice_none(ctx, semaphore)),
            ("response_format", lambda: self._response_format(ctx, semaphore)),
            ("prompt_tokens", lambda: self._prompt_tokens(ctx, semaphore, k3)),
            ("thinking_stop", lambda: self._thinking_stop(ctx, semaphore)),
        ]
        keys = [key for key, _ in cases]
        values = await asyncio.gather(*(run() for _, run in cases), return_exceptions=True)
        checks: dict[str, dict[str, Any]] = {}
        for key, value in zip(keys, values):
            if isinstance(value, BaseException):
                checks[key] = {"verdict": "unknown", "note": f"Probe raised {type(value).__name__}."}
            else:
                checks[key] = value

        if k3:
            try:
                checks["dynamic_tools"] = await self._dynamic_tools(ctx, semaphore)
            except Exception as exc:
                checks["dynamic_tools"] = {
                    "verdict": "unknown", "note": f"Dynamic-tools probe raised {type(exc).__name__}."}
        else:
            checks["dynamic_tools"] = {
                "verdict": "unknown", "skipped": True,
                "note": "仅对 Kimi K3 模型运行动态工具探针。",
            }

        generation = "k3" if k3 else _generation(ctx)
        checks["immutable_params"]["soft"] = True
        if generation == "moonshot-v1":
            checks["tool_name_128"]["soft"] = True
        if generation in {"k2", "moonshot-v1"}:
            checks["thinking_stop"]["soft"] = True

        # Missing evidence is not a hard failure (nor a hard pass). The Go
        # source represents unavailable probes as skipped; retain our unknown
        # detail while excluding it from the effective sample counts.
        considered = [item for item in checks.values()
                      if not item.get("skipped") and item["verdict"] != "unknown"]
        hard = [item for item in considered if not item.get("soft")]
        hard_passed = sum(item["verdict"] == "verified" for item in hard)
        hard_failed = len(hard) - hard_passed
        softland = bool(checks["param_bounds"].get("softland_detected"))
        if softland or hard_failed >= 2:
            verdict = "failed"
        elif hard_failed == 1:
            verdict = "suspicious"
        elif len(hard) >= 3:
            verdict = "verified"
        else:
            verdict = "unknown"
        status = {
            "verified": CheckStatus.PASS,
            "failed": CheckStatus.FAIL,
            "suspicious": CheckStatus.WARN,
            "unknown": CheckStatus.INCONCLUSIVE,
        }[verdict]
        findings = []
        for name, item in checks.items():
            if (not item.get("skipped") and not item.get("soft")
                    and item["verdict"] in ("failed", "suspicious")):
                severity = Severity.HIGH if verdict == "failed" else Severity.MEDIUM
                findings.append(self.finding(
                    self.check_id, severity, "provider", f"Kimi 行为探针异常：{name}",
                    detail=item.get("note", ""), evidence=item, weight=0.8,
                ))
        metrics = {
            "verdict": verdict,
            "heuristic": True,
            "model_is_k3": k3,
            "model_generation": generation,
            "vendor_mode": (checks["immutable_params"].get("vendor_mode")
                            or checks["prompt_tokens"].get("vendor_mode") or "unknown"),
            "passed": sum(item["verdict"] == "verified" for item in considered),
            "total": len(considered),
            "hard_passed": hard_passed,
            "hard_total": len(hard),
            "hard_failed": hard_failed,
            "softland_detected": softland,
            "concurrency_limit": 4,
            "limitation": "Compatible relays can emulate, alter, or remove these API behaviors; this is not cryptographic provenance.",
            "raw_stream_limitation": (
                "ProbeClient does not expose raw SSE frames/tool-call deltas or choices[].usage; "
                "missing streamed tool arguments or usage remain unknown. JSON fallbacks for "
                "stream requests are also not preserved by the shared client."),
            "checks": checks,
        }
        summary = f"Kimi API 启发式结论：{verdict}；有效核心校验通过 {hard_passed}/{len(hard)} 项。"
        confidence = min(0.78, 0.15 + 0.06 * len(hard))
        return self.result(status, None, confidence, summary, metrics, findings, started, ctx)

    async def _probe(self, ctx: CheckContext, semaphore: asyncio.Semaphore,
                     purpose: str, body: dict[str, Any], *, stream: bool = False,
                     messages: list[ChatMessage] | None = None,
                     max_tokens: int = 96, est_tokens: int = 128) -> ProbeResponse:
        request = ProbeRequest(
            model=ctx.spec.model,
            messages=messages or [ChatMessage(role="user", content="Reply only: OK")],
            temperature=None,
            max_tokens=max_tokens,
            stream=stream,
            purpose=f"kimi_kvv:{purpose}",
            extra={"raw_body": body},
        )
        try:
            async with semaphore:
                return await ctx.chat(request, est_tokens=est_tokens)
        except Exception as exc:
            return ProbeResponse(ok=False, error=f"{type(exc).__name__}: {exc}",
                                 error_kind="network")

    async def _param_bounds(self, ctx: CheckContext,
                            semaphore: asyncio.Semaphore) -> dict[str, Any]:
        variants = [
            ("temperature_negative", {"temperature": -0.1}),
            ("top_p_over_one", {"top_p": 1.5}),
            ("n_zero", {"n": 0}),
        ]
        rows = []
        for name, body in variants:
            response = await self._probe(
                ctx, semaphore, f"param_bounds:{name}", body,
                messages=[ChatMessage(role="user", content="Say OK.")],
                max_tokens=8, est_tokens=48,
            )
            state = _rejection_verdict(response)
            raw_text = json.dumps(_raw(response), ensure_ascii=False)
            softland = (response.http_status == 200 and
                        ("_bad_request_softland" in raw_text or '"badreq-' in raw_text
                         or "_bad_request_softland" in (response.text or "")
                         or '"badreq-' in (response.text or "")))
            rows.append({"variant": name, "verdict": state,
                         "http_status": response.http_status, "ok": response.ok,
                         "softland_detected": softland,
                         "error": (response.error or "")[:220], "raw_body": body})
        states = [row["verdict"] for row in rows]
        state = ("failed" if "failed" in states else
                 "verified" if states.count("verified") == len(rows) else "unknown")
        # Two silently accepted invalid parameters also count as soft-landing
        # in the source; one acceptance alone is a single hard failure.
        softland = (any(row["softland_detected"] for row in rows)
                    or sum(row["http_status"] == 200 for row in rows) >= 2)
        return {"verdict": state, "softland_detected": softland,
                "note": "Three out-of-range values were tested independently; rejection is a compatibility signal, not unique provenance.",
                "variants": rows}

    async def _immutable_params(self, ctx: CheckContext,
                                semaphore: asyncio.Semaphore) -> dict[str, Any]:
        rows = []
        for name, body in [("top_p", {"top_p": 0.8}),
                           ("presence_penalty", {"presence_penalty": 0.5})]:
            response = await self._probe(
                ctx, semaphore, f"immutable_params:{name}", body,
                messages=[ChatMessage(role="user", content="Say 'OK' and nothing else.")],
                max_tokens=8, est_tokens=64,
            )
            rows.append({"variant": name, "verdict": _rejection_verdict(response),
                         "http_status": response.http_status, "raw_body": body,
                         "error": (response.error or "")[:220]})
        rejected = any(row["verdict"] == "verified" for row in rows)
        accepted = any(row["http_status"] == 200 for row in rows)
        mode = "official_1p" if rejected else "opensource_3p" if accepted else None
        return {"verdict": "verified" if rejected else "suspicious" if accepted else "unknown",
                "soft": True, "vendor_mode": mode,
                "note": "Non-default sampling parameters are separate soft probes: rejection suggests a 1P lock, acceptance a third-party deployment; neither penalizes the hard verdict.",
                "evidence_scope": "upstream_response", "variants": rows}

    async def _tool_name_128(self, ctx: CheckContext,
                             semaphore: asyncio.Semaphore) -> dict[str, Any]:
        name = "tool" + "a" * 124
        body = {"tools": [_weather_tool(name)], "tool_choice": "required"}
        response = await self._probe(ctx, semaphore, "tool_name_128", body,
                                     messages=[ChatMessage(role="user", content="what is the weather in beijing?")])
        if not response.ok:
            if response.http_status in (400, 422):
                return {"verdict": "suspicious", "note": "128 字符函数名被拒绝。",
                        "tool_name_length": len(name), "http_status": response.http_status,
                        "error": (response.error or "")[:250]}
            return _unknown(response)
        calls = _tool_calls(response)
        called_names = [str((call.get("function") or {}).get("name") or "")
                        for call in calls if isinstance(call.get("function") or {}, dict)]
        if called_names and called_names[0] == name:
            try:
                arguments = json.loads(calls[0]["function"].get("arguments") or "")
            except (TypeError, ValueError):
                arguments = None
            if not isinstance(arguments, dict):
                return {"verdict": "failed", "note": "128 字符工具名已返回，但 arguments 不是 JSON 对象。",
                        "tool_name_length": len(name), "called_names": called_names}
            return {"verdict": "verified", "note": "返回的工具调用精确匹配 128 字符函数名且参数为合法 JSON 对象。",
                    "tool_name_length": len(name), "called_names": called_names}
        if called_names:
            return {"verdict": "failed", "note": "返回的工具调用名称与 128 字符函数名不匹配。",
                    "tool_name_length": len(name), "called_names": called_names}
        return {"verdict": "unknown", "note": "请求成功但响应未包含可验证的工具调用。",
                "tool_name_length": len(name)}

    async def _schema_pattern(self, ctx: CheckContext,
                              semaphore: asyncio.Semaphore) -> dict[str, Any]:
        name = "semantic_search_metrics"
        expected_args = {"keyword": "消耗", "model_name": "客户视角全流量转化表"}
        schema = {"type": "object", "properties": {
            "keyword": {"type": "string", "minLength": 1, "pattern": r"\S",
                        "description": "检索关键字，例如：消耗"},
            "model_name": {"type": "string", "description": "语义模型中文名，无 pattern 对照字段"}},
            "required": ["keyword", "model_name"]}
        tool = {"type": "function", "function": {
            "name": name, "description": "按关键字在指定语义模型内搜索指标定义。",
            "parameters": schema}}
        body = {"tools": [tool], "tool_choice": "required", "stream": True,
                "stream_options": {"include_usage": True}}
        response = await self._probe(
            ctx, semaphore, "schema_pattern", body, stream=True,
            messages=[ChatMessage(role="user", content=(
                "请调用 semantic_search_metrics 工具查询指标：keyword 传「消耗」，model_name 传「客户视角全流量转化表」。两个参数都必须传完整字符串，不要只传首字。"))],
        )
        if not response.ok:
            return _unknown(response)
        calls = _tool_calls(response)
        call = next((item for item in calls
                     if isinstance(item.get("function"), dict)
                     and item["function"].get("name") == name), calls[0] if calls else None)
        if call is None:
            return {"verdict": "unknown",
                    "note": "流式响应成功，但 ProbeClient 未暴露可验证的工具参数。",
                    "limitation": "raw_stream_tool_calls_unavailable",
                    "stream_chunks": response.stream_chunks}
        function = call.get("function") if isinstance(call.get("function"), dict) else {}
        try:
            arguments = json.loads(function.get("arguments") or "{}")
        except (TypeError, ValueError):
            arguments = {}
        if (function.get("name") == name and isinstance(arguments, dict)
                and all(arguments.get(key) == value for key, value in expected_args.items())):
            return {"verdict": "verified", "note": "流式工具名及参数与 schema pattern 探针完全匹配。",
                    "tool_name": name, "expected_args": expected_args,
                    "observed_args": arguments, "stream_chunks": response.stream_chunks}
        return {"verdict": "failed", "note": "流式工具名或参数与 schema pattern 探针不完全匹配。",
                "tool_name": name, "expected_args": expected_args,
                "observed_tool_name": function.get("name"), "observed_args": arguments,
                "stream_chunks": response.stream_chunks}

    async def _toolcall_reject(self, ctx: CheckContext,
                               semaphore: asyncio.Semaphore) -> dict[str, Any]:
        malformed = [
            ("missing_function_name", {"messages": [
                {"role": "user", "content": "read file"},
                {"role": "assistant", "content": "", "tool_calls": [
                    {"id": ":1", "type": "function", "function": {"arguments": "{}"}}]},
                {"role": "tool", "tool_call_id": ":1", "content": "ok"},
                {"role": "user", "content": "continue"}],
                "tools": [_weather_tool("get_weather")], "tool_choice": "auto"}),
            ("required_empty_tools", {"tools": [], "tool_choice": "required"}),
            ("bogus_tool_choice", {"tools": [_weather_tool("get_weather")],
                "tool_choice": "bogus"}),
        ]
        rows = []
        for name, body in malformed:
            response = await self._probe(
                ctx, semaphore, f"toolcall_reject:{name}", body,
                messages=[ChatMessage(role="user", content=(
                    "北京天气怎么样？" if name == "bogus_tool_choice"
                    else "what is the weather in beijing?"))],
                max_tokens=8, est_tokens=64,
            )
            state = _rejection_verdict(response)
            rows.append({"case": name, "verdict": state,
                         "http_status": response.http_status, "ok": response.ok,
                         "error": (response.error or "")[:220], "raw_body": body})
        states = [row["verdict"] for row in rows]
        if "failed" in states:
            state = "failed"
        elif states.count("verified") == len(rows):
            state = "verified"
        elif "unknown" in states:
            state = "unknown"
        elif "verified" in states:
            state = "suspicious"
        else:
            state = "unknown"
        return {"verdict": state,
                "note": "Exactly three invalid tool-definition/choice shapes were submitted separately.",
                "cases": rows}

    async def _tool_choice_none(self, ctx: CheckContext,
                                semaphore: asyncio.Semaphore) -> dict[str, Any]:
        body = {"tools": [_weather_tool("get_weather")], "tool_choice": "none"}
        response = await self._probe(
            ctx, semaphore, "tool_choice_none", body,
            messages=[ChatMessage(role="user", content="请查一下北京的天气。")],
        )
        if not response.ok:
            return _unknown(response)
        calls = _tool_calls(response)
        if calls or response.finish_reason == "tool_calls":
            return {"verdict": "failed", "note": "API returned tool_calls despite tool_choice=none.",
                    "tool_call_count": len(calls)}
        choices = _raw(response).get("choices")
        if not (isinstance(choices, list) and choices and isinstance(choices[0], dict)
                and isinstance(choices[0].get("message"), dict)):
            return {"verdict": "unknown", "note": "No parsed message available to verify tool_choice=none."}
        return {"verdict": "verified", "note": "Successful response did not invoke tools under tool_choice=none."}

    async def _response_format(self, ctx: CheckContext,
                               semaphore: asyncio.Semaphore) -> dict[str, Any]:
        positive_schema = {"name": "weather", "strict": True, "schema": {
            "type": "object", "properties": {"city": {"type": "string"},
                                               "temperature": {"type": "number"}},
            "required": ["city", "temperature"], "additionalProperties": False}}
        positive = await self._probe(
            ctx, semaphore, "response_format:strict_json_positive",
            {"response_format": {"type": "json_schema", "json_schema": positive_schema}},
            messages=[ChatMessage(role="user", content="Return the weather of Beijing as JSON following the schema.")],
            est_tokens=128,
        )
        valid_json = False
        parsed = None
        if positive.ok:
            try:
                parsed = json.loads(positive.text)
                valid_json = (isinstance(parsed, dict) and set(parsed) == {"city", "temperature"}
                              and isinstance(parsed["city"], str) and bool(parsed["city"].strip())
                              and type(parsed["temperature"]) in (int, float)
                              and math.isfinite(parsed["temperature"]))
            except (TypeError, ValueError):
                pass
        negative = await self._probe(
            ctx, semaphore, "response_format:bogus_schema_negative",
            {"response_format": {"type": "bogus"}},
            messages=[ChatMessage(role="user", content="hello")],
            max_tokens=8, est_tokens=48,
        )
        rejected = negative.http_status in (400, 422)
        legacy_unsupported = (_generation(ctx) == "moonshot-v1"
                              and positive.http_status in (400, 422))
        if legacy_unsupported:
            state = "suspicious"
        elif positive.ok and positive.text.strip() and not valid_json:
            state = "failed"
        elif negative.http_status == 200 or negative.ok:
            state = "failed"
        elif valid_json and rejected:
            state = "verified"
        else:
            state = "unknown"
        return {"verdict": state, "soft": legacy_unsupported,
                "note": "Compared strict weather JSON-schema output with response_format={type:bogus}; unavailable evidence stays unknown.",
                "positive": {"ok": positive.ok, "http_status": positive.http_status,
                             "valid_schema_output": valid_json,
                             "text": (positive.text or "")[:250], "parsed": parsed},
                "negative": {"ok": negative.ok, "http_status": negative.http_status,
                             "rejected": rejected, "error": (negative.error or "")[:220]}}

    async def _prompt_tokens(self, ctx: CheckContext,
                             semaphore: asyncio.Semaphore, k3: bool) -> dict[str, Any]:
        greeting = [ChatMessage(role="user", content="Hello, how are you?")]
        if k3:
            probes = [
                ("reference_91", greeting, {"reasoning_effort": "max"}, 91),
                ("reference_36", [
                    ChatMessage(role="system", content="你是一个简洁、准确的助手。"),
                    ChatMessage(role="user", content="你好")], {"reasoning_effort": "none"}, 36),
            ]
        else:
            probes = [("sanity", greeting, {}, None)]
        observations = []
        for case, messages, options, expected in probes:
            body = {"stream": True, "stream_options": {"include_usage": True}, **options}
            response = await self._probe(
                ctx, semaphore, f"prompt_tokens:{case}", body, stream=True,
                messages=messages, max_tokens=16, est_tokens=128,
            )
            # The source retries just the think-off case when this spelling is
            # explicitly rejected. This extra call still uses the shared budget.
            error_text = ((response.error or "") + " " + json.dumps(_raw(response))).lower()
            fallback = (case == "reference_36" and response.http_status in (400, 422)
                        and "reasoning_effort" in error_text)
            if fallback:
                body = {"stream": True, "stream_options": {"include_usage": True},
                        "thinking": {"type": "disabled"}}
                response = await self._probe(
                    ctx, semaphore, f"prompt_tokens:{case}", body, stream=True,
                    messages=messages, max_tokens=16, est_tokens=128,
                )
            actual = response.usage.prompt_tokens if response.usage else None
            mode = None
            if not response.ok or not isinstance(actual, int) or isinstance(actual, bool) or actual <= 0:
                state = "unknown"
            elif expected is None:
                state = "verified" if actual <= 120 else "suspicious"
            else:
                delta = actual - expected
                state = "verified" if 0 <= delta <= 6 else "suspicious"
                if 0 <= delta < 3:
                    mode = "official_1p"
                elif 3 < delta <= 6:
                    mode = "opensource_3p"
            observations.append({"case": case, "verdict": state,
                                 "expected_prompt_tokens": expected,
                                 "accepted_prompt_tokens": [expected, expected + 6] if expected is not None else [1, 120],
                                 "reported_prompt_tokens": actual, "vendor_mode": mode,
                                 "thinking_disabled_fallback": fallback,
                                 "stream_chunks": response.stream_chunks,
                                 "error": (response.error or "")[:180]})
        states = [row["verdict"] for row in observations]
        if "suspicious" in states:
            verdict = "suspicious"
        elif all(state == "verified" for state in states):
            verdict = "verified"
        else:
            verdict = "unknown"
        return {"verdict": verdict,
                "note": "K3 uses exact KVV prompts with 91/36 baselines and +0..6 tolerance (1P +0..3, third-party +3..6); other generations use 1..120 sanity bounds. Missing usage remains unknown.",
                "expected_prompt_tokens": [row["expected_prompt_tokens"] for row in observations],
                "vendor_mode": next((row["vendor_mode"] for row in observations if row["vendor_mode"]), None),
                "observations": observations, "model_is_k3": k3}

    async def _thinking_stop(self, ctx: CheckContext,
                             semaphore: asyncio.Semaphore) -> dict[str, Any]:
        body = {"stop": ["</block>"], "stream": True,
                "stream_options": {"include_usage": True}}
        response = await self._probe(
            ctx, semaphore, "thinking_stop", body, stream=True,
            messages=[ChatMessage(role="user", content="Reply with exactly <block>no</block>.")],
            max_tokens=64, est_tokens=96,
        )
        if not response.ok:
            return _unknown(response)
        text = (response.text or "").strip()
        if "<think>" in text or "</think>" in text or "</block>" in text:
            return {"verdict": "failed", "note": "正文泄漏了思考标签或未被拦截的 stop 序列。",
                    "text": text[:250], "finish_reason": response.finish_reason}
        if response.finish_reason == "stop" and "no" in text.lower():
            return {"verdict": "verified", "note": "stop 在正文截断且未泄漏思考标签。",
                    "text": text[:250], "finish_reason": response.finish_reason}
        if not text or response.finish_reason in (None, "length"):
            return {"verdict": "unknown", "note": "正文、结束标记缺失或达到安全输出上限，无法确认 stop 行为。",
                    "text": text[:250], "finish_reason": response.finish_reason}
        return {"verdict": "failed", "note": "可见正文未遵守 stop 探针输出约定。",
                "text": text[:250], "finish_reason": response.finish_reason}

    async def _dynamic_tools(self, ctx: CheckContext,
                             semaphore: asyncio.Semaphore) -> dict[str, Any]:
        # ChatMessage deliberately exposes only role/content. raw_body carries
        # this K3-specific system-message field without changing shared models.
        messages = [{"role": "system", "content": "", "tools": [_weather_tool("get_weather")]},
                    {"role": "user", "content": "what is the weather in beijing?"}]
        response = await self._probe(
            ctx, semaphore, "dynamic_tools", {"messages": messages, "tool_choice": "required"},
            messages=[ChatMessage(role=message["role"], content=message["content"])
                      for message in messages],
            est_tokens=128,
        )
        if not response.ok:
            return _unknown(response)
        calls = _tool_calls(response)
        called = []
        for call in calls:
            function = call.get("function") if isinstance(call.get("function"), dict) else {}
            called.append(str(function.get("name") or ""))
        if called and called[0] == "get_weather":
            return {"verdict": "verified", "note": "K3 调用了 system 消息内嵌的 get_weather 工具。",
                    "defined_tools": ["get_weather"], "called_tools": called}
        if called:
            return {"verdict": "failed", "note": "模型未调用 system 消息内嵌的 get_weather 工具。",
                    "defined_tools": ["get_weather"], "called_tools": called}
        return {"verdict": "unknown", "note": "K3 请求成功但没有可见工具调用。",
                "defined_tools": ["get_weather"], "stream_chunks": response.stream_chunks}


def _is_kimi(ctx: CheckContext) -> bool:
    model = (ctx.spec.model or "").casefold()
    family = (ctx.spec.declared_family or "").casefold().replace("_", "-")
    return ("kimi" in model or "moonshot" in model
            or family in {"kimi", "moonshot", "moonshot-ai"})


def _is_k3(ctx: CheckContext) -> bool:
    extra = ctx.extra if isinstance(ctx.extra, dict) else {}
    if extra.get("kimi_k3") is True or extra.get("supports_dynamic_tools") is True:
        return True
    return _generation(ctx) == "k3"


def _generation(ctx: CheckContext) -> str:
    model = ctx.spec.model.strip().casefold().rsplit("/", 1)[-1]
    if re.search(r"(^|[-_.])k3([.-]|$)", model):
        return "k3"
    if re.search(r"(^|[-_.])k2\.[5-9]|k2-thinking", model):
        return "k2.5+"
    return "moonshot-v1" if model.startswith("moonshot-v1") else "k2"


def _weather_tool(name: str) -> dict[str, Any]:
    return {"type": "function", "function": {
        "name": name, "description": "Get the weather of a city.",
        "parameters": {"type": "object", "properties": {"city": {"type": "string"}},
                       "required": ["city"]},
    }}


def _rejection_verdict(response: ProbeResponse) -> str:
    if response.http_status in (400, 422):
        return "verified"
    if response.http_status == 200 or response.ok:
        return "failed"
    # Auth failures, transient outages, budget exhaustion and unreadable
    # responses do not establish whether the invalid parameter was checked.
    return "unknown"


def _raw(response: ProbeResponse) -> dict[str, Any]:
    return response.raw_response if isinstance(response.raw_response, dict) else {}


def _tool_calls(response: ProbeResponse) -> list[dict[str, Any]]:
    raw = _raw(response)
    choices = raw.get("choices")
    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
        message = choices[0].get("message") or {}
        calls = message.get("tool_calls") if isinstance(message, dict) else None
        if isinstance(calls, list):
            return [item for item in calls if isinstance(item, dict)]
    return []


def _unknown(response: ProbeResponse) -> dict[str, Any]:
    return {"verdict": "unknown", "note": "请求失败、预算不足或响应证据不足。",
            "http_status": response.http_status, "error_kind": response.error_kind,
            "error": (response.error or "")[:250]}
