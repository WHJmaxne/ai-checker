"""Safe structured tool-call conformance probe.

The check asks for one inert ``audit_echo`` call, validates the provider's
structured response, then returns a synthetic confirmation value. It never
runs a tool or dispatches a call outside the model API.
"""
from __future__ import annotations

import json
import time
from typing import Any

from ..models import ChatMessage, CheckStatus, ProbeRequest, Protocol, Severity
from .base import Check, CheckContext, register


_TOOL_SCHEMA = {
    "type": "object",
    "properties": {"nonce": {"type": "string"}, "sum": {"type": "integer"}},
    "required": ["nonce", "sum"],
    "additionalProperties": False,
}


@register
class ToolsCheck(Check):
    check_id = "tools"
    title = "结构化工具调用"
    category = "capability"
    description = "校验安全的 audit_echo 结构化调用与工具结果后的确认，不执行外部工具"

    async def run(self, ctx: CheckContext):  # type: ignore[override]
        started = time.perf_counter()
        nonce = ctx.new_canary("AUDIT")
        confirmation = ctx.new_canary("TOOLCONFIRM")
        protocol = ctx.spec.protocol
        raw_body = _tool_request_body(protocol)
        first = ProbeRequest(
            model=ctx.spec.model,
            messages=[ChatMessage(
                role="user",
                content=("Call the only available tool, audit_echo, exactly once. "
                         f"Use nonce={nonce!r} and calculate 17 + 25 for the sum field. "
                         "Do not perform any external action."),
            )],
            temperature=0.0,
            max_tokens=160,
            purpose="tools:audit_echo",
            extra={"raw_body": raw_body},
        )
        response = await ctx.chat(first, est_tokens=160)
        metrics: dict[str, Any] = {
            "protocol": protocol.value,
            "nonce": nonce,
            "confirmation_token": confirmation,
            "first_response_ok": response.ok,
            "tool_call_count": 0,
        }
        if not response.ok:
            metrics["first_error"] = response.error
            return self.result(CheckStatus.INCONCLUSIVE, None, 0.15,
                               "工具调用探针未成功返回", metrics, [], started, ctx)

        calls = _structured_tool_calls(response.raw_response)
        metrics["tool_call_count"] = len(calls)
        if len(calls) != 1:
            metrics["tool_verdict"] = "missing_or_multiple"
            return self._not_passed(ctx, started, metrics,
                                    "模型未返回恰好一个结构化 audit_echo 调用")

        call = calls[0]
        args, args_error = _parse_arguments(call.get("arguments"))
        call_valid = (
            call.get("name") == "audit_echo"
            and isinstance(call.get("id"), str)
            and bool(call["id"].strip())
            and args_error is None
            and isinstance(args, dict)
            and set(args) == {"nonce", "sum"}
            and type(args.get("nonce")) is str
            and args.get("nonce") == nonce
            and type(args.get("sum")) is int
            and args.get("sum") == 42
        )
        metrics["call_id_present"] = isinstance(call.get("id"), str) and bool(
            str(call.get("id") or "").strip())
        metrics["call_name"] = call.get("name")
        metrics["arguments_valid"] = call_valid
        if args_error:
            metrics["arguments_error"] = args_error
        if isinstance(args, dict):
            metrics["argument_keys"] = sorted(str(k) for k in args)
            metrics["sum"] = args.get("sum")
        if not call_valid:
            metrics["tool_verdict"] = "invalid_call"
            return self._not_passed(ctx, started, metrics,
                                    "audit_echo 调用 ID 或严格参数校验未通过")

        # Feed a fake tool result only to the model's follow-up turn. No tool is
        # executed: the confirmation token is generated locally and echoed back.
        second_body = dict(raw_body)
        second_body.pop("tool_choice", None)  # clear the forced call
        if protocol == Protocol.ANTHROPIC_MESSAGES:
            second_body["messages"] = [
                {"role": "user", "content": first.messages[0].content},
                {"role": "assistant", "content": [
                    {"type": "tool_use", "id": call["id"], "name": "audit_echo",
                     "input": args},
                ]},
                {"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": call["id"],
                     "content": confirmation},
                    {"type": "text", "text": "Do not call any tool. Reply with exactly the supplied confirmation token."},
                ]},
            ]
        else:
            second_body["tool_choice"] = "auto"
            second_body["messages"] = [
                {"role": "user", "content": first.messages[0].content},
                {"role": "assistant", "content": None, "tool_calls": [
                    {"id": call["id"], "type": "function",
                     "function": {"name": "audit_echo", "arguments": call["arguments"]}},
                ]},
                {"role": "tool", "tool_call_id": call["id"],
                 "name": "audit_echo", "content": confirmation},
                {"role": "user", "content": "Do not call any tool. Reply with exactly the supplied confirmation token."},
            ]
        followup = first.model_copy(update={
            "messages": [ChatMessage(role="user", content="Continue from the supplied tool result. "
                                      f"Do not call any tool. Reply with exactly: {confirmation}")],
            "extra": {"raw_body": second_body},
            "purpose": "tools:confirmation",
        })
        second = await ctx.chat(followup, est_tokens=100)
        second_calls = _structured_tool_calls(second.raw_response)
        exact_token = second.ok and (second.text or "").strip() == confirmation
        no_call = not second_calls and second.finish_reason not in {"tool_calls", "tool_use"}
        metrics.update({
            "second_response_ok": second.ok,
            "second_tool_call_count": len(second_calls),
            "confirmation_exact": exact_token,
            "second_error": second.error,
            "tool_verdict": "pass" if no_call and exact_token else "confirmation_failed",
        })
        if not no_call or not exact_token:
            return self._not_passed(ctx, started, metrics,
                                    "工具结果后的确认不匹配或模型再次发起工具调用")
        return self.result(CheckStatus.PASS, None, 0.85,
                           "结构化 audit_echo 调用及无工具二次确认均通过",
                           metrics, [], started, ctx)

    def _not_passed(self, ctx: CheckContext, started: float,
                    metrics: dict[str, Any], detail: str):
        finding = self.finding(
            self.check_id, Severity.MEDIUM, "capability",
            "结构化工具调用流程未完整遵循",
            detail=detail,
            evidence={k: v for k, v in metrics.items()
                      if k in {"tool_call_count", "call_id_present", "call_name",
                               "arguments_valid", "second_tool_call_count",
                               "confirmation_exact", "tool_verdict"}},
            weight=0.7,
        )
        return self.result(CheckStatus.WARN, None, 0.55,
                           "结构化工具调用流程未完整遵循",
                           metrics, [finding], started, ctx)


def _tool_request_body(protocol: Protocol) -> dict[str, Any]:
    if protocol == Protocol.ANTHROPIC_MESSAGES:
        return {
            "tools": [{"name": "audit_echo", "description": "Inert audit echo; no external actions.",
                       "input_schema": _TOOL_SCHEMA}],
            "tool_choice": {"type": "tool", "name": "audit_echo"},
        }
    return {
        "tools": [{"type": "function", "function": {
            "name": "audit_echo", "description": "Inert audit echo; no external actions.",
            "parameters": _TOOL_SCHEMA,
        }}],
        "tool_choice": {"type": "function", "function": {"name": "audit_echo"}},
    }


def _structured_tool_calls(raw: Any) -> list[dict[str, Any]]:
    """Extract only structured tool-use blocks, never textual imitations."""
    if not isinstance(raw, dict):
        return []
    found: list[dict[str, Any]] = []
    choices = raw.get("choices")
    if isinstance(choices, list):
        for choice in choices:
            msg = choice.get("message") if isinstance(choice, dict) else None
            calls = msg.get("tool_calls") if isinstance(msg, dict) else None
            if isinstance(calls, list):
                for item in calls:
                    if not isinstance(item, dict):
                        continue
                    function = item.get("function")
                    if isinstance(function, dict):
                        found.append({"id": item.get("id"), "name": function.get("name"),
                                      "arguments": function.get("arguments")})
    direct = raw.get("tool_calls")
    if isinstance(direct, list):
        for item in direct:
            if not isinstance(item, dict):
                continue
            function = item.get("function") if isinstance(item.get("function"), dict) else item
            found.append({"id": item.get("id"), "name": function.get("name"),
                          "arguments": function.get("arguments")})
    content = raw.get("content")
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                found.append({"id": block.get("id"), "name": block.get("name"),
                              "arguments": block.get("input")})
    return found


def _parse_arguments(value: Any) -> tuple[Any, str | None]:
    if isinstance(value, dict):
        # Native tool-use payloads (e.g. Anthropic) are already parsed objects.
        return value, None
    if not isinstance(value, str):
        return None, "arguments must be a JSON object string or native object"

    def unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for key, item in pairs:
            if key in out:
                raise ValueError("duplicate JSON key")
            out[key] = item
        return out

    try:
        result = json.loads(value, object_pairs_hook=unique_pairs,
                            parse_constant=lambda item: (_ for _ in ()).throw(
                                ValueError(f"invalid JSON constant: {item}")))
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        return None, str(exc)
    if not isinstance(result, dict):
        return None, "arguments JSON must be an object"
    return result, None
