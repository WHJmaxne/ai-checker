"""Offline real-client regression tests for bounded Pelican SSE buffering."""
from __future__ import annotations

import hashlib
import json

import httpx
import pytest

from aichecker.checks.base import CheckContext
from aichecker.checks.pelican import PELICAN_PROMPT, PelicanCheck
from aichecker.config import Config
from aichecker.models import ChatMessage, ProbeRequest, ProbeResponse, Protocol, TargetSpec
from aichecker.probes import client as transport
from aichecker.probes.client import ProbeClient
from aichecker.store import MAX_ARTIFACT_BYTES, Store


@pytest.fixture(autouse=True)
def no_tokenizer_downloads(monkeypatch):
    from aichecker.probes import tokenizers
    monkeypatch.setattr(tokenizers, "count_messages", lambda *args, **kwargs: (1, "offline"))
    monkeypatch.setattr(tokenizers, "count_or_estimate", lambda *args, **kwargs: (1, "offline"))


def _html(size: int) -> str:
    prefix = ('\ufeff<!DOCTYPE html>\r\n<html lang="zh"><body>'
              '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100">'
              '<text>Bearer sk-preserve-original-source: ')
    suffix = '</text></svg></body></html>\r\n'
    remaining = size - len((prefix + suffix).encode("utf-8"))
    assert remaining >= 0
    return prefix + "鹈" * (remaining // 3) + " " * (remaining % 3) + suffix


def _wire(protocol: Protocol, texts: list[str], *, ensure_ascii: bool = False) -> bytes:
    def event(value):
        payload = value if isinstance(value, str) else json.dumps(value, ensure_ascii=ensure_ascii)
        return "data: " + payload + "\n\n"

    if protocol == Protocol.OPENAI_CHAT:
        frames = [event({"choices": [{"delta": {"content": text}}]}) for text in texts]
        frames.extend([
            event({"choices": [{"delta": {}, "finish_reason": "stop"}],
                   "usage": {"prompt_tokens": 100, "completion_tokens": 500, "total_tokens": 600}}),
            event("[DONE]"),
        ])
    else:
        frames = [event({"type": "message_start", "message": {"usage": {"input_tokens": 100}}})]
        frames.extend(event({"type": "content_block_delta", "index": 0,
                             "delta": {"type": "text_delta", "text": text}}) for text in texts)
        frames.extend([
            event({"type": "message_delta", "delta": {"stop_reason": "end_turn"},
                   "usage": {"output_tokens": 500}}),
            event({"type": "message_stop"}),
        ])
    return "".join(frames).encode("utf-8")


class ObservedClient(ProbeClient):
    """Retain the actual client response without replacing its transport logic."""

    async def chat(self, req, recorder=None):
        self.last_response = await super().chat(req, recorder=recorder)
        return self.last_response


@pytest.mark.parametrize("protocol", list(Protocol))
@pytest.mark.parametrize("ensure_ascii", [False, True])
@pytest.mark.parametrize("direct_fallback", [False, True])
async def test_pelican_single_300kib_event_roundtrips_through_real_context_and_store(
    tmp_path, protocol, ensure_ascii, direct_fallback,
):
    source = _html(300 * 1024)
    wire = _wire(protocol, [source], ensure_ascii=ensure_ascii)
    cfg = Config({
        "storage": {"db_path": str(tmp_path / "pelican-stream.db")},
        "engine": {"retries": 0}, "checks": {},
    })
    store = Store(cfg)
    target_id = store.add_target(model="offline-model", protocol=protocol.value,
                                 base_url="https://mock.invalid")
    run_id = store.create_run(target_id, ["pelican"], {})
    spec = TargetSpec(id=target_id, model="offline-model", protocol=protocol,
                      base_url="https://mock.invalid")
    requests = []

    def answer(request):
        requests.append(request)
        body = json.loads(request.content)
        assert body["stream"] is True
        assert body["max_tokens"] == 16384
        assert body["messages"] == [{"role": "user", "content": PELICAN_PROMPT}]
        assert "system" not in body
        expected_path = "/v1/messages" if protocol == Protocol.ANTHROPIC_MESSAGES else "/v1/chat/completions"
        assert request.url.path == expected_path
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=wire)

    def primary_answer(request):
        if direct_fallback:
            return httpx.Response(502, content="offline proxy failure")
        return answer(request)

    client = ObservedClient(spec, allow_direct_fallback=direct_fallback)
    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(primary_answer), trust_env=False) as primary,
        httpx.AsyncClient(transport=httpx.MockTransport(answer), trust_env=False) as direct,
    ):
        client._client = primary
        client._direct_client = direct if direct_fallback else None
        client._route = "proxy" if direct_fallback else "direct"
        ctx = CheckContext(spec, client, cfg, store=store, run_id=run_id)
        result = await PelicanCheck().run(ctx)

    response = client.last_response
    assert response.text == source
    assert response.stream_complete is True
    assert response.stream_evidence_truncated is False
    assert response.stream_parse_errors == 0
    assert response.proxy_fallback is direct_fallback
    assert len(requests) == 1
    assert result.status.value == "pass"
    assert result.score is None
    assert result.requests_used == 1
    assert result.metrics["artifact"]["available"] is True
    assert result.metrics["output_bytes"] == 300 * 1024
    artifact = store.get_artifact(run_id, "pelican", result.metrics["artifact"]["id"])
    assert artifact["content"] == source
    assert artifact["bytes"] == 300 * 1024
    assert artifact["sha256"] == hashlib.sha256(source.encode("utf-8")).hexdigest()
    assert result.metrics["artifact"]["sha256"] == artifact["sha256"]
    assert "sk-preserve-original-source" not in json.dumps(result.metrics)
    records = store.list_probe_records(run_id)
    assert len(records) == 1
    assert records[0]["payload"]["stream_evidence"]["truncated"] is False
    assert all(len(json.dumps(frame).encode()) <= transport._STREAM_FRAME_BYTES
               for frame in response.stream_frames)


async def _probe(protocol, texts, purpose):
    wire = _wire(protocol, texts)
    spec = TargetSpec(model="offline-model", protocol=protocol, base_url="https://mock.invalid")
    req = ProbeRequest(model=spec.model, messages=[ChatMessage(role="user", content="offline")],
                       protocol=protocol, stream=True, purpose=purpose)
    client = ProbeClient(spec, allow_direct_fallback=False)
    async with httpx.AsyncClient(transport=httpx.MockTransport(
        lambda request: httpx.Response(200, headers={"content-type": "text/event-stream"}, content=wire)
    ), trust_env=False) as http:
        client._client = http
        return await client.chat(req)


@pytest.mark.parametrize("protocol", list(Protocol))
@pytest.mark.parametrize("purpose", ["iq:question", "pelican:other", "pelican:generate-extra"])
async def test_non_pelican_generation_purposes_keep_default_256kib_cap(protocol, purpose):
    assert transport._STREAM_EVENT_BYTES == 256 * 1024
    response = await _probe(protocol, [_html(300 * 1024), "after-oversized-event"], purpose)
    assert response.text == "after-oversized-event"
    assert response.stream_evidence_truncated is True
    assert response.stream_complete is True


@pytest.mark.parametrize("protocol", list(Protocol))
async def test_default_cap_is_per_event_not_total_response(protocol):
    source = _html(300 * 1024)
    response = await _probe(protocol, [source[i:i + 30000] for i in range(0, len(source), 30000)],
                            "iq:question")
    assert response.text == source
    assert response.stream_complete is True
    assert response.stream_evidence_truncated is False


@pytest.mark.parametrize("protocol", list(Protocol))
async def test_pelican_event_allowance_remains_bounded_at_2mib(protocol):
    assert transport._PELICAN_STREAM_EVENT_BYTES == 2 * 1024 * 1024
    too_large = "x" * (transport._PELICAN_STREAM_EVENT_BYTES + 1)
    response = await _probe(protocol, [too_large, "after-oversized-event"], "pelican:generate")
    assert response.text == "after-oversized-event"
    assert response.stream_evidence_truncated is True
    assert response.stream_complete is True


@pytest.mark.parametrize("protocol", list(Protocol))
async def test_larger_sse_allowance_does_not_raise_artifact_content_limit(tmp_path, protocol):
    source = '<html><body><svg><text>' + 'x' * MAX_ARTIFACT_BYTES + '</text></svg></body></html>'
    wire = _wire(protocol, [source])
    cfg = Config({"storage": {"db_path": str(tmp_path / "cap.db")}, "engine": {"retries": 0}})
    store = Store(cfg)
    run_id = store.create_run(None, ["pelican"], {})
    spec = TargetSpec(model="offline-model", protocol=protocol, base_url="https://mock.invalid")
    client = ObservedClient(spec, allow_direct_fallback=False)
    async with httpx.AsyncClient(transport=httpx.MockTransport(
        lambda request: httpx.Response(200, headers={"content-type": "text/event-stream"}, content=wire)
    ), trust_env=False) as http:
        client._client = http
        result = await PelicanCheck().run(CheckContext(spec, client, cfg, store=store, run_id=run_id))
    assert client.last_response.text == source
    assert client.last_response.stream_evidence_truncated is False
    assert result.status.value == "error"
    assert result.metrics["issues"] == ["artifact_too_large"]
    assert result.metrics["artifact"]["available"] is False
    assert store.query("SELECT id FROM artifacts") == []


async def test_parser_optional_override_cannot_remove_hard_upper_bound():
    async def lines():
        yield "data: " + "x" * (transport._PELICAN_STREAM_EVENT_BYTES + 1)
        yield ""
        yield "data: [DONE]"
        yield ""

    response = ProbeResponse(ok=True)
    payloads = [payload async for payload, _ in transport._sse_payloads(
        lines(), response, max_event_bytes=100 * 1024 * 1024,
    ) if payload is not None]
    assert payloads == ["[DONE]"]
    assert response.stream_evidence_truncated is True
    assert response.stream_payload_omitted is True


async def _check_wire(tmp_path, protocol, wire):
    cfg = Config({"storage": {"db_path": str(tmp_path / "content-events.db")},
                  "engine": {"retries": 0}})
    store = Store(cfg)
    run_id = store.create_run(None, ["pelican"], {})
    spec = TargetSpec(model="offline-model", protocol=protocol, base_url="https://mock.invalid")
    client = ObservedClient(spec, allow_direct_fallback=False)
    async with httpx.AsyncClient(transport=httpx.MockTransport(
        lambda request: httpx.Response(200, headers={"content-type": "text/event-stream"}, content=wire)
    ), trust_env=False) as http:
        client._client = http
        result = await PelicanCheck().run(CheckContext(spec, client, cfg, store=store, run_id=run_id))
    artifact = store.get_artifact(run_id, "pelican", result.metrics["artifact"]["id"])
    evidence = store.list_probe_records(run_id)[0]["payload"]["stream_evidence"]
    return result, client.last_response, artifact, evidence


@pytest.mark.parametrize("protocol", list(Protocol))
@pytest.mark.parametrize("gap", ["byte_limit", "line_limit", "invalid_json", "malformed_content"])
async def test_complete_html_around_missing_content_event_cannot_pass(tmp_path, protocol, gap):
    prefix, suffix = '<html><body><svg><text>', '</text></svg></body></html>'
    wire = _wire(protocol, [prefix, "GAP", suffix])
    marker = next(frame for frame in wire.split(b"\n\n") if b'"GAP"' in frame)
    if gap == "byte_limit":
        replacement = marker.replace(b'"GAP"', b'"' + b"x" * (transport._PELICAN_STREAM_EVENT_BYTES + 1) + b'"')
    elif gap == "line_limit":
        # A valid JSON text event split across more than the allowed SSE lines.
        payload = marker[len(b"data: "):]
        payload = payload[:1] + b"\n" * (transport._STREAM_EVENT_LINES + 1) + payload[1:]
        replacement = b"data: " + payload.replace(b"\n", b"\ndata: ")
    elif gap == "invalid_json":
        replacement = b'data: {"unfinished": '
    else:
        malformed = ({"choices": [{"delta": ["invalid"]}]} if protocol == Protocol.OPENAI_CHAT
                     else {"type": "content_block_delta", "delta": ["invalid"]})
        replacement = b"data: " + json.dumps(malformed).encode()
    wire = wire.replace(marker, replacement, 1)
    result, response, artifact, evidence = await _check_wire(tmp_path, protocol, wire)

    assert response.ok is True and response.stream_complete is True
    assert response.text == prefix + suffix
    assert artifact["content"] == prefix + suffix
    assert result.metrics["structure"]["complete"] is True
    assert result.metrics["artifact"]["available"] is True
    assert result.status.value == "inconclusive"
    assert result.score is None
    omitted = gap in {"byte_limit", "line_limit"}
    assert response.stream_payload_omitted is omitted
    assert evidence["payload_omitted"] is omitted
    assert result.metrics["stream_payload_omitted"] is omitted
    assert response.stream_parse_errors == (0 if omitted else 1)
    assert result.metrics["stream_parse_errors"] == response.stream_parse_errors
    assert ("stream_payload_omitted" if omitted else "stream_parse_errors") in result.metrics["issues"]


@pytest.mark.parametrize("protocol", list(Protocol))
async def test_harmless_bounded_frame_evidence_truncation_still_passes(tmp_path, protocol):
    source = _html(5000)
    wire = _wire(protocol, [source[i:i + 8] for i in range(0, len(source), 8)])
    result, response, artifact, evidence = await _check_wire(tmp_path, protocol, wire)
    assert response.stream_chunks > transport._STREAM_FRAME_LIMIT
    assert len(response.stream_frames) == transport._STREAM_FRAME_LIMIT
    assert response.stream_evidence_truncated is True
    assert response.stream_payload_omitted is False
    assert response.stream_parse_errors == 0
    assert response.text == source and artifact["content"] == source
    assert evidence["truncated"] is True
    assert evidence["payload_omitted"] is False
    assert result.status.value == "pass"
    assert result.metrics["stream_payload_omitted"] is False
    assert result.metrics["stream_parse_errors"] == 0
    assert result.metrics["issues"] == []


def _anthropic_usage_wire(initial, updates):
    message = {} if initial is None else {"usage": initial}
    events = [
        {"type": "message_start", "message": message},
        {"type": "content_block_delta", "index": 0,
         "delta": {"type": "text_delta", "text": _html(500)}},
    ]
    for update in updates:
        event = {"type": "message_delta", "delta": {"stop_reason": "end_turn"}}
        if update is not None:
            event["usage"] = update
        events.append(event)
    events.append({"type": "message_stop"})
    return "".join("data: " + json.dumps(event) + "\n\n" for event in events).encode()


async def test_anthropic_cumulative_input114_output677_settles_real_context_budget(tmp_path):
    wire = _anthropic_usage_wire({"input_tokens": 114, "output_tokens": 0}, [
        {"output_tokens": 200}, {"output_tokens": 677},
    ])
    result, response, artifact, _ = await _check_wire(tmp_path, Protocol.ANTHROPIC_MESSAGES, wire)
    usage = response.usage
    assert usage.prompt_tokens == 114
    assert usage.completion_tokens == 677
    assert usage.total_tokens == 791
    assert usage.raw == {"input_tokens": 114, "output_tokens": 677}
    assert usage.cached_tokens is None
    assert usage.cache_read_tokens is None and usage.cache_creation_tokens is None
    assert result.tokens_used == 791
    assert result.requests_used == 1
    assert result.status.value == "pass"
    assert artifact["content"] == _html(500)


@pytest.mark.parametrize("final_cache", [None, 0, 512])
async def test_anthropic_cumulative_cache_fields_survive_output_only_delta(tmp_path, final_cache):
    initial = {"input_tokens": 114, "output_tokens": 0,
               "cache_creation_input_tokens": 32, "cache_read_input_tokens": 256}
    final = {"output_tokens": 677}
    if final_cache is not None:
        final["cache_read_input_tokens"] = final_cache
    wire = _anthropic_usage_wire(initial, [{"output_tokens": 100}, final])
    result, response, _, _ = await _check_wire(tmp_path, Protocol.ANTHROPIC_MESSAGES, wire)
    usage = response.usage
    read = 256 if final_cache is None else final_cache
    assert usage.prompt_tokens == 114 and usage.completion_tokens == 677
    assert usage.cached_tokens == read
    assert usage.cache_read_tokens == read and usage.cache_creation_tokens == 32
    assert usage.raw == {**initial, **final}
    # Cache alias is counted only once. Cumulative output replaces, never adds.
    assert usage.total_tokens == result.tokens_used == 114 + 677 + 32 + read


@pytest.mark.parametrize("final_usage", [None, {}])
async def test_anthropic_absent_final_usage_retains_only_observed_counters(tmp_path, final_usage):
    initial = {"input_tokens": 114, "output_tokens": 0, "cache_creation_input_tokens": 0,
               "cache_read_input_tokens": 48}
    result, response, _, _ = await _check_wire(
        tmp_path, Protocol.ANTHROPIC_MESSAGES, _anthropic_usage_wire(initial, [final_usage]),
    )
    assert response.usage.raw == initial
    assert response.usage.prompt_tokens == 114
    assert response.usage.completion_tokens == 0
    assert response.usage.total_tokens == result.tokens_used == 162


@pytest.mark.parametrize("initial,final,expected_input,expected_output,expected_tokens", [
    ({"input_tokens": 114}, None, 114, None, 114),
    (None, {"output_tokens": 677}, None, 677, 677),
])
async def test_anthropic_partial_usage_does_not_fabricate_missing_counters(
    tmp_path, initial, final, expected_input, expected_output, expected_tokens,
):
    result, response, _, _ = await _check_wire(
        tmp_path, Protocol.ANTHROPIC_MESSAGES, _anthropic_usage_wire(initial, [final]),
    )
    assert response.usage.prompt_tokens == expected_input
    assert response.usage.completion_tokens == expected_output
    assert response.usage.total_tokens is None
    assert response.usage.cache_creation_tokens is None and response.usage.cache_read_tokens is None
    assert result.tokens_used == expected_tokens


async def test_anthropic_missing_usage_remains_unobserved(tmp_path):
    result, response, _, _ = await _check_wire(
        tmp_path, Protocol.ANTHROPIC_MESSAGES, _anthropic_usage_wire(None, [None]),
    )
    assert response.usage is None
    assert result.tokens_used == 0


async def test_openai_usage_still_replaces_instead_of_merging_partial_snapshots(tmp_path):
    wire = _wire(Protocol.OPENAI_CHAT, [_html(500)])
    extra_usage = {"usage": {"prompt_tokens": 114, "completion_tokens": 0, "total_tokens": 114,
                             "cache_read_input_tokens": 999}}
    wire = ("data: " + json.dumps(extra_usage) + "\n\n").encode() + wire
    result, response, _, _ = await _check_wire(tmp_path, Protocol.OPENAI_CHAT, wire)
    assert response.usage.raw == {"prompt_tokens": 100, "completion_tokens": 500, "total_tokens": 600}
    assert response.usage.prompt_tokens == 100
    assert response.usage.completion_tokens == 500
    assert response.usage.total_tokens == result.tokens_used == 600
    assert response.usage.cache_read_tokens is None
    assert response.usage.cached_tokens is None
