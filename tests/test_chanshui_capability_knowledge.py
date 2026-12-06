from __future__ import annotations

import asyncio
import json
import re
from typing import Any

from aichecker.checks import knowledge, tools, web
from aichecker.checks.base import Budget, CheckContext
from aichecker.config import Config
from aichecker.models import CheckStatus, ProbeResponse, Protocol, TargetSpec


class MockClient:
    def __init__(self, handler):
        self.handler = handler
        self.calls: list[Any] = []

    async def chat(self, req, recorder=None):
        self.calls.append(req)
        return self.handler(req, len(self.calls))


def _context(client: MockClient, protocol: Protocol = Protocol.OPENAI_CHAT,
             *, seed: int = 123, checks: dict | None = None) -> CheckContext:
    cfg = Config({"checks": checks or {}, "thresholds": {}})
    spec = TargetSpec(model="mock-model", protocol=protocol)
    return CheckContext(spec, client, cfg, store=None,
                        budget=Budget(20, 20_000), seed=seed)


def _openai_tool_call(req, *, extra_args: str | None = None):
    prompt = req.messages[0].content
    nonce = re.search(r"nonce='([^']+)'", prompt).group(1)
    args = extra_args or json.dumps({"nonce": nonce, "sum": 42})
    return {
        "choices": [{"message": {"tool_calls": [{
            "id": "call_mock_1", "type": "function",
            "function": {"name": "audit_echo", "arguments": args},
        }]}}],
    }


def _confirmation_from_followup(req) -> str:
    messages = req.extra["raw_body"]["messages"]
    tool_result = next(message for message in messages if message.get("role") == "tool")
    return tool_result["content"]


def test_tools_check_validates_call_then_returns_synthetic_confirmation_only():
    def handler(req, call_number):
        if call_number == 1:
            return ProbeResponse(ok=True, raw_response=_openai_tool_call(req))
        token = _confirmation_from_followup(req)
        return ProbeResponse(ok=True, text=token,
                             raw_response={"choices": [{"message": {"content": token}}]})

    client = MockClient(handler)
    result = asyncio.run(tools.ToolsCheck().run(_context(client)))

    assert result.status == CheckStatus.PASS
    assert result.score is None
    assert result.requests_used == 2
    assert len(client.calls) == 2  # only model requests; no external tool is run
    first_body = client.calls[0].extra["raw_body"]
    second_body = client.calls[1].extra["raw_body"]
    assert first_body["tool_choice"]["function"]["name"] == "audit_echo"
    assert "tool_choice" not in second_body or second_body["tool_choice"] == "auto"
    assert second_body["messages"][-2]["role"] == "tool"
    assert second_body["messages"][-1]["role"] == "user"
    assert result.metrics["arguments_valid"] is True
    assert result.metrics["confirmation_exact"] is True
    assert result.metrics["second_tool_call_count"] == 0


def test_tool_confirmation_accepts_harmless_surrounding_whitespace():
    def handler(req, call_number):
        if call_number == 1:
            return ProbeResponse(ok=True, raw_response=_openai_tool_call(req))
        token = _confirmation_from_followup(req)
        return ProbeResponse(ok=True, text=f" \t{token}\n ",
                             raw_response={"choices": [{"message": {"content": token}}]})

    result = asyncio.run(tools.ToolsCheck().run(_context(MockClient(handler))))

    assert result.status == CheckStatus.PASS
    assert result.metrics["confirmation_exact"] is True


def test_tools_check_supports_native_anthropic_tool_use_blocks():
    def handler(req, call_number):
        if call_number == 1:
            nonce = re.search(r"nonce='([^']+)'", req.messages[0].content).group(1)
            return ProbeResponse(ok=True, raw_response={"content": [{
                "type": "tool_use", "id": "toolu_mock_1", "name": "audit_echo",
                "input": {"nonce": nonce, "sum": 42},
            }]})
        body = req.extra["raw_body"]
        result_block = body["messages"][2]["content"][0]
        token = result_block["content"]
        return ProbeResponse(ok=True, text=token,
                             raw_response={"content": [{"type": "text", "text": token}]})

    client = MockClient(handler)
    result = asyncio.run(tools.ToolsCheck().run(
        _context(client, Protocol.ANTHROPIC_MESSAGES)))

    assert result.status == CheckStatus.PASS
    assert "tool_choice" not in client.calls[1].extra["raw_body"]
    assert client.calls[1].extra["raw_body"]["messages"][2]["content"][0]["type"] == "tool_result"


def test_tools_check_rejects_extra_or_malformed_arguments_without_followup():
    def handler(req, call_number):
        args = _openai_tool_call(req, extra_args='{"nonce":"wrong","sum":42,"extra":1} trailing')
        return ProbeResponse(ok=True, raw_response=args)

    client = MockClient(handler)
    result = asyncio.run(tools.ToolsCheck().run(_context(client)))

    assert result.status == CheckStatus.WARN
    assert result.metrics["arguments_valid"] is False
    assert result.requests_used == 1
    assert len(client.calls) == 1


def test_tools_check_flags_a_second_structured_tool_call():
    def handler(req, call_number):
        if call_number == 1:
            return ProbeResponse(ok=True, raw_response=_openai_tool_call(req))
        return ProbeResponse(ok=True, text="not the token", finish_reason="tool_calls",
                             raw_response={"choices": [{"message": {"content": "not the token",
                                 "tool_calls": [{"id": "again", "function": {
                                     "name": "audit_echo", "arguments": "{}"}}]}}]})

    result = asyncio.run(tools.ToolsCheck().run(_context(MockClient(handler))))

    assert result.status == CheckStatus.WARN
    assert result.metrics["second_tool_call_count"] == 1
    assert result.metrics["confirmation_exact"] is False


def test_web_check_returns_unknown_for_chat_without_sending_a_request():
    client = MockClient(lambda req, n: ProbeResponse(ok=True, text="I searched"))
    result = asyncio.run(web.WebCheck().run(_context(client, Protocol.OPENAI_CHAT)))

    assert result.status == CheckStatus.INCONCLUSIVE
    assert result.metrics["availability"] == "unknown_no_standardized_browsing_interface"
    assert result.requests_used == 0
    assert client.calls == []


def test_web_check_requires_explicit_completion_and_source_urls():
    def handler(req, call_number):
        assert req.extra["raw_body"]["tools"][0]["type"] == "web_search_20250305"
        return ProbeResponse(ok=True, text="The latest is Go 1.26, released on 2026-02-10.",
                             raw_response={"WebSearchCompleted": True,
                                           "SearchURLs": ["https://go.dev/doc/devel/release"]})

    client = MockClient(handler)
    result = asyncio.run(web.WebCheck().run(
        _context(client, Protocol.ANTHROPIC_MESSAGES)))

    assert result.status == CheckStatus.PASS
    assert result.metrics["web_search_completed"] is True
    assert result.metrics["search_urls"] == ["https://go.dev/doc/devel/release"]
    assert result.metrics["release_version"] == "1.26"


def test_web_check_does_not_accept_a_self_report_as_search_evidence():
    client = MockClient(lambda req, n: ProbeResponse(
        ok=True, text="I searched the web and Go 1.26 is latest.", raw_response={}))
    result = asyncio.run(web.WebCheck().run(
        _context(client, Protocol.ANTHROPIC_MESSAGES)))

    assert result.status == CheckStatus.INCONCLUSIVE
    assert result.metrics["evidence_state"] == "missing_execution_or_sources"
    assert result.requests_used == 1


def test_knowledge_check_starts_at_mamdani_and_adapts_serial_date_bounds():
    cutoff = "2025-11-04"

    def handler(req, call_number):
        assert req.messages[0].content.startswith("以下哪个日期")
        event_id = req.purpose.split(":", 1)[1]
        event = knowledge._EVENTS[knowledge._EVENT_BY_ID[event_id]]
        lines = req.messages[0].content.splitlines()
        options = {line[0]: line[3:].strip() for line in lines
                   if re.match(r"^[A-D]\) ", line)}
        correct = next(letter for letter, day in options.items() if day == event["date"])
        if event["date"] <= cutoff:
            answer = correct
        else:
            answer = next(letter for letter in options if letter != correct)
        return ProbeResponse(ok=True, text=json.dumps({"choice": answer}))

    client = MockClient(handler)
    result = asyncio.run(knowledge.KnowledgeCheck().run(_context(client, seed=5)))

    event_ids = [req.purpose.split(":", 1)[1] for req in client.calls]
    assert event_ids[0] == "mamdani"
    assert event_ids == ["mamdani", "olympics", "bulgaria"]
    assert result.status == CheckStatus.INCONCLUSIVE
    assert result.score is None
    assert result.metrics["scored"] is False
    assert result.metrics["questions_asked"] <= 10
    assert result.metrics["lower_bound"] == "2025-11-04"
    assert result.metrics["upper_bound"] == "2026-01-01"
    assert result.metrics["events_known"] == ["mamdani"]
    assert result.metrics["events_not_recalled"] == ["olympics", "bulgaria"]
    assert all(call.purpose.startswith("knowledge:") for call in client.calls)
    assert len(knowledge._EVENTS) == 16
    assert {event["id"] for event in knowledge._EVENTS} == {
        "mamdani", "olympics", "worldcup", "us250", "bulgaria", "leo",
        "japan", "lee", "kirk", "takaichi_ldp", "takaichi_pm", "germany",
        "trump", "yoon", "carney", "francis",
    }


def test_knowledge_choice_parser_rejects_non_strict_json():
    assert knowledge._parse_choice('{"choice":"A"}') == "A"
    assert knowledge._parse_choice('{"choice":"A"} trailing') is None
    assert knowledge._parse_choice('{"choice":"A","other":1}') is None
    assert knowledge._parse_choice('{"choice":"A","choice":"B"}') is None
