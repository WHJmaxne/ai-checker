"""SSE evidence tests: mocked transports and ephemeral loopback HTTP only."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from aichecker.checks.deepseek_official import DeepSeekOfficialCheck, _usage_observation
from aichecker.engine.chanshui import chanshui_report
from aichecker.models import ChatMessage, ProbeRequest, ProbeResponse, Protocol, TargetSpec
from aichecker.probes import client as transport
from aichecker.probes.client import ProbeClient


CACHE = {"prompt_tokens": 5, "completion_tokens": 1, "total_tokens": 6,
         "prompt_cache_hit_tokens": 2, "prompt_cache_miss_tokens": 3}
FP = "a" * 32


def event(value):
    return "data: " + (value if isinstance(value, str) else json.dumps(value)) + "\n\n"


def frames(*, usage=None, logprobs=True, choices_first=False):
    choice = {"delta": {"content": "OK"}, "finish_reason": None}
    if logprobs:
        choice["logprobs"] = None
    first = {"id": "chunk1", "system_fingerprint": FP, "choices": [choice]}
    last = {"id": "chunk2", "usage": CACHE if usage is None else usage,
            "choices": [{"delta": {}, "finish_reason": "stop"}]}
    if choices_first:
        last = {"choices": last["choices"], "usage": last["usage"]}
    return event(first) + event(last)


async def probe(wire, *, status=200, stream=None, protocol=Protocol.OPENAI_CHAT, recorder=None):
    spec = TargetSpec(model="deepseek-chat", base_url="https://mock.invalid", protocol=protocol)
    req = ProbeRequest(model=spec.model, messages=[ChatMessage(role="user", content="Reply OK")],
                       stream=True, purpose="test:sse")

    def handle(request):
        assert request.url.host == "mock.invalid"
        body = json.loads(request.content)
        assert body["stream"] is True
        return httpx.Response(status, headers={"content-type": "text/event-stream"},
                              **({"stream": stream} if stream is not None else {"content": wire}))

    client = ProbeClient(spec)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle), trust_env=False) as session:
        client._client = session
        return await client.chat(req, recorder=recorder)


async def sse_check(response):
    async def chat(*args, **kwargs):
        return response
    context = SimpleNamespace(spec=TargetSpec(model="deepseek-chat"), chat=chat)
    return await DeepSeekOfficialCheck()._sse_wire(context)


def integrity(*, selected=None, probes=None, results=None):
    return chanshui_report({"suite": selected or []}, results or [], probes or [],
                           {"model": "deepseek-chat", "protocol": "openai_chat"})["verdict"]["integrity"]


def signal(report):
    return next(row for row in report["signals"] if row["key"] == "stream")


@pytest.fixture(autouse=True)
def no_tokenizer_downloads(monkeypatch):
    # Recorder tests must not initialize tokenizers with downloadable assets.
    from aichecker.probes import tokenizers
    monkeypatch.setattr(tokenizers, "count_messages", lambda *args, **kwargs: (1, "mock"))
    monkeypatch.setattr(tokenizers, "count_or_estimate", lambda *args, **kwargs: (1, "mock"))


async def test_complete_sse_preserves_usage_and_fingerprint_on_success_and_in_ledger():
    recorded = []
    response = await probe(frames() + event("[DONE]"), recorder=recorded.append)
    assert response.ok and response.stream_done is True and response.stream_complete is True
    assert response.text == "OK" and response.finish_reason == "stop"
    assert response.stream_chunks == 2 and response.ttft_ms is not None
    assert response.stream_frames[-1]["usage"] == CACHE
    assert response.stream_frames[0]["choices"][0]["logprobs"] is None
    assert response.usage.raw == CACHE
    assert response.raw_response.keys() == {"_stream_buffer_bytes"}
    assert response.stream_parse_errors == 0 and not response.stream_evidence_truncated
    check = await sse_check(response)
    assert check["verdict"] == "official"
    assert check["usage_observation"]["valid_fields"] is True
    assert check["system_fingerprint"] == FP
    assert check["logprobs_key"] is True and check["reordered_final"] is False
    usage_check = DeepSeekOfficialCheck()._usage_cache_fields({}, check)
    assert usage_check["verdict"] == "official"
    assert recorded[0]["payload"]["stream_evidence"]["frames"] == response.stream_frames
    assert recorded[0]["payload"]["stream_evidence"]["done"] is True
    assert "stream_evidence" not in response.request
    # Both live response objects and persisted JSON ledger payloads project.
    assert signal(integrity(probes=[response]))["points"] == 1
    recorded[0]["payload"] = json.dumps(recorded[0]["payload"])
    assert signal(integrity(probes=recorded))["points"] == 1


@pytest.mark.parametrize("done", [True, False])
async def test_loopback_http_completion_is_not_inferred_from_finish_reason(done):
    wire = (frames() + (event("[DONE]") if done else "")).encode()
    requests = []

    async def serve(reader, writer):
        try:
            headers = await reader.readuntil(b"\r\n\r\n")
            size = next(int(line.split(b":", 1)[1]) for line in headers.split(b"\r\n")
                        if line.lower().startswith(b"content-length:"))
            requests.append(json.loads(await reader.readexactly(size)))
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
                         b"Connection: close\r\nContent-Length: " + str(len(wire)).encode() + b"\r\n\r\n")
            for pos in range(0, len(wire), 13):
                writer.write(wire[pos:pos + 13])
                await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    async with server:
        port = server.sockets[0].getsockname()[1]
        spec = TargetSpec(model="deepseek-chat", base_url=f"http://127.0.0.1:{port}")
        client = ProbeClient(spec)
        async with httpx.AsyncClient(trust_env=False) as session:
            client._client = session
            response = await client.chat(ProbeRequest(model=spec.model,
                messages=[ChatMessage(role="user", content="OK")], stream=True))
    assert requests[0]["stream_options"] == {"include_usage": True}
    assert response.ok and response.finish_reason == "stop"
    assert response.stream_done is done
    check = await sse_check(response)
    assert check["verdict"] == ("official" if done else "suspicious")
    result = integrity(results=[{"check_id": "deepseek_official", "metrics": {
        "checks": {"sse_wire": check}}}])
    assert signal(result)["points"] == int(done)


@pytest.mark.parametrize("logprobs,choices_first", [(False, False), (True, True), (False, True)])
async def test_reference_allows_stripped_null_logprobs_and_reordered_final(logprobs, choices_first):
    response = await probe(frames(logprobs=logprobs, choices_first=choices_first) + event("[DONE]"))
    check = await sse_check(response)
    assert check["verdict"] == "official"
    assert check["logprobs_key"] is logprobs
    assert check["reordered_final"] is choices_first


@pytest.mark.parametrize("hit", ["2", True, 2.0, None, {}, []])
async def test_sse_key_presence_does_not_validate_raw_cache_value_types(hit):
    response = await probe(frames(usage={**CACHE, "prompt_cache_hit_tokens": hit}) + event("[DONE]"))
    check = await sse_check(response)
    assert check["verdict"] == "official"  # reference SSE checks key presence
    assert check["usage_observation"]["valid_fields"] is False
    result = DeepSeekOfficialCheck()._usage_cache_fields({}, check)
    assert result["verdict"] == "suspicious"  # usage check must reject coercible strings/bools/floats


async def test_usage_precedence_and_last_nonempty_frame_follow_reference():
    response = await probe(frames(usage={"prompt_tokens": 5}) +
                           event({"usage": CACHE}) + event({"usage": {}}) + event("[DONE]"))
    sse = await sse_check(response)
    assert sse["usage_observation"]["usage"]["prompt_cache_hit_tokens"] == 2
    checker = DeepSeekOfficialCheck()
    assert checker._usage_cache_fields({}, sse)["verdict"] == "official"
    invalid_nonstream = {"usage_observation": _usage_observation(
        ProbeResponse(ok=True), {"prompt_tokens": 5})}
    assert checker._usage_cache_fields(invalid_nonstream, sse)["verdict"] == "suspicious"
    mismatch = await sse_check(await probe(frames(usage={**CACHE, "prompt_tokens": 6}) + event("[DONE]")))
    assert checker._usage_cache_fields({}, mismatch)["verdict"] == "suspicious"


@pytest.mark.parametrize("usage", [{"prompt_tokens": 5}, {"prompt_cache_hit_tokens": 2}, {}])
async def test_observed_complete_stream_missing_cache_fields_is_suspicious(usage):
    check = await sse_check(await probe(frames(usage=usage) + event("[DONE]")))
    assert check["verdict"] == "suspicious" and not check.get("skipped")
    assert check["done_observed"] is True


async def test_multiline_crlf_comments_invalid_json_and_non_objects():
    wire = (": heartbeat\r\nevent: chunk\r\nid: ignored\r\n"
            "data: {\r\ndata: \"choices\": [{\"delta\": {\"content\": \"你\"}}]\r\ndata: }\r\n\r\n"
            "data: malformed\r\n\r\ndata: []\r\n\r\ndata: null\r\n\r\n" +
            event({"usage": CACHE}) + "data:[DONE]")
    response = await probe(wire)
    assert response.ok and response.text == "你"
    assert response.stream_chunks == 2 and response.stream_parse_errors == 3
    assert response.stream_done is True
    assert (await sse_check(response))["verdict"] == "official"
    missing = await probe(event("malformed") + event("[DONE]"))
    assert (await sse_check(missing))["verdict"] == "unknown"


async def test_retention_is_bounded_and_final_usage_survives_long_streams():
    prefix = event({"system_fingerprint": FP, "choices": [{"logprobs": None}]})
    middle = "".join(event({"choices": [{"delta": {"content": "x"}}]}) for _ in range(150))
    response = await probe(prefix + middle + event({"usage": CACHE}) + event("[DONE]"))
    assert response.text == "x" * 150 and response.stream_chunks == 152
    assert len(response.stream_frames) == transport._STREAM_FRAME_LIMIT
    assert response.stream_evidence_truncated is True and response.stream_done is True
    assert response.stream_frames[0]["system_fingerprint"] == FP
    assert response.stream_frames[-1]["usage"] == CACHE
    assert all(len(json.dumps(frame, ensure_ascii=False).encode()) <= transport._STREAM_FRAME_BYTES
               for frame in response.stream_frames)
    assert len(json.dumps(response.stream_frames).encode()) <= 64 * 4096 + 128
    assert (await sse_check(response))["verdict"] == "official"
    missing = await probe(prefix + middle + event("[DONE]"))
    assert (await sse_check(missing))["verdict"] == "unknown"
    incomplete = await probe(prefix + middle)
    assert (await sse_check(incomplete))["verdict"] == "suspicious"


async def test_oversized_events_and_too_many_data_lines_do_not_hide_done():
    oversized = event({"private": "x" * (transport._STREAM_EVENT_BYTES + 1)})
    many_lines = "data: {\n" + "data: \n" * transport._STREAM_EVENT_LINES + "data: }\n\n"
    response = await probe(oversized + many_lines + event("[DONE]"))
    assert response.ok and response.stream_done is True
    assert response.stream_evidence_truncated is True and response.stream_frames == []
    assert (await sse_check(response))["verdict"] == "unknown"
    # The per-frame byte guard is defensive as well as the event/count limits.
    original = transport._STREAM_FRAME_BYTES
    try:
        transport._STREAM_FRAME_BYTES = 100
        response = await probe(frames() + event("[DONE]"))
        assert response.stream_evidence_truncated
        assert any(frame.get("_omitted") for frame in response.stream_frames)
        assert all(len(json.dumps(frame).encode()) <= 100 for frame in response.stream_frames)
    finally:
        transport._STREAM_FRAME_BYTES = original


async def test_safe_projection_drops_secrets_content_and_unrecognized_names():
    secret = "private-canary-api-key"
    usage = {**CACHE, "api_key": secret, secret: secret,
             "prompt_tokens_details": {"cached_tokens": 2, "authorization": secret},
             "completion_tokens_details": {"reasoning_tokens": secret}}
    raw = {secret: secret, "authorization": secret, "metadata": {"cookie": secret},
           "model": secret, "id": secret, "system_fingerprint": secret,
           "usage": usage, "choices": [{"delta": {"content": secret,
               "reasoning_content": secret, "tool_calls": [{"arguments": secret}]},
               "logprobs": {"content": [{"token": secret}]}, "finish_reason": secret}] * 8}
    records = []
    response = await probe(event(raw) + event("[DONE]"), recorder=records.append)
    evidence = json.dumps(response.stream_frames)
    assert secret not in evidence
    assert response.usage is None  # malformed reasoning_tokens is not coercible
    assert response.stream_parse_errors == 1
    usage["completion_tokens_details"]["reasoning_tokens"] = 1
    valid_usage = await probe(event(raw) + event("[DONE]"))
    assert valid_usage.usage is not None and secret not in json.dumps(valid_usage.usage.raw)
    assert secret not in json.dumps(records[0]["payload"]["stream_evidence"])
    assert response.stream_frames[0]["_first_key"] == "<other>"
    assert response.stream_frames[0]["system_fingerprint"] == "<redacted>"
    assert response.stream_frames[0]["usage"]["_other_fields"] is True
    assert len(response.stream_frames[0]["choices"]) == 4
    assert response.stream_evidence_truncated
    # Ordinary response text is unchanged; only the added evidence is sanitized.
    assert response.text == secret


async def test_anthropic_stop_is_completion_but_not_deepseek_done():
    response = await probe(event({"type": "message_start", "message": {
        "usage": {"input_tokens": 5}}}) + event({"type": "message_stop"}),
        protocol=Protocol.ANTHROPIC_MESSAGES)
    assert response.stream_done is False and response.stream_complete is True
    assert response.stream_frames[0]["message"]["usage"] == {"input_tokens": 5}
    assert signal(integrity(probes=[response]))["points"] == 1
    assert (await sse_check(response))["verdict"] == "suspicious"


@pytest.mark.parametrize("status", [400, 429, 503])
async def test_http_error_does_not_claim_observed_completion(status):
    response = await probe("unavailable", status=status)
    assert response.ok is False and response.stream_done is None
    assert response.stream_frames == []
    report = integrity(selected=["stream"], probes=[response])
    assert signal(report)["applicable"] and not signal(report)["known"]


class Interrupted(httpx.AsyncByteStream):
    async def __aiter__(self):
        yield event({"choices": [{"delta": {"content": "partial"}}]}).encode()
        raise httpx.ReadTimeout("mock timeout")


async def test_timeout_keeps_partial_evidence_without_failing_unknown_integrity():
    response = await probe("", stream=Interrupted())
    assert not response.ok and response.error_kind == "timeout"
    assert response.text == "partial" and len(response.stream_frames) == 1
    assert response.stream_done is False
    assert (await sse_check(response))["verdict"] == "unknown"
    assert signal(integrity(selected=["stream"], probes=[response]))["known"] is False


@pytest.mark.parametrize("selected", [["stream"], ["iq"]])
def test_selected_reference_stream_is_applicable_unknown_without_evidence(selected):
    report = integrity(selected=selected)
    assert signal(report)["applicable"] is True and signal(report)["known"] is False
    assert signal(report)["points"] is None
    assert report["applicable_weight"] == 15 and report["available_weight"] == 0
    assert report["score"] is None and report["coverage"] == 0
    legacy = {"ok": True, "request": {"stream": True}, "stream_chunks": 12,
              "finish_reason": "stop", "raw_response": {"_stream_buffer_bytes": 123}}
    assert not signal(integrity(selected=selected, probes=[legacy]))["known"]


def test_unselected_stream_stays_inapplicable_and_unknown_reduces_coverage_only():
    assert signal(integrity())["applicable"] is False
    tools = {"check_id": "tools", "status": "pass", "metrics": {"tool_verdict": "pass"}}
    report = integrity(selected=["tools", "stream"], results=[tools])
    assert report["score"] == 100 and report["status"] == "partial"
    assert report["applicable_weight"] == 35 and report["available_weight"] == 20
    assert report["coverage"] == round(20 / 35 * 100, 2)
    # Do not infer wire completion from a generic pass status or chunk counts.
    unsupported = {"check_id": "stream", "status": "pass", "metrics": {"chunks": 42}}
    assert not signal(integrity(results=[unsupported]))["known"]


def test_integrity_uses_first_actual_nonerror_observation_and_not_truthy_strings():
    rows = [{"ok": False, "stream_complete": False, "error": "timeout"},
            {"ok": True, "stream_complete": False}, {"ok": True, "stream_complete": True}]
    report = integrity(probes=rows)
    assert signal(report)["known"] is True and signal(report)["points"] == 0
    assert report["score"] == 0
    assert not signal(integrity(selected=["stream"], probes=[{
        "ok": True, "payload": {"stream": True, "stream_evidence": {"done": "true"}}}]))["known"]


async def test_legacy_response_defaults_and_nonstream_responses_do_not_invent_sse():
    legacy = ProbeResponse(ok=True, stream_chunks=2,
                           raw_response={"_stream_buffer_bytes": 99})
    assert legacy.stream_done is None and legacy.stream_complete is None
    assert legacy.stream_frames == [] and (await sse_check(legacy))["verdict"] == "unknown"
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(
            200, json={"choices": [{"message": {"content": "OK"}}]}))) as session:
        client = ProbeClient(TargetSpec(model="x", base_url="https://mock.invalid"))
        client._client = session
        response = await client.chat(ProbeRequest(model="x", messages=[]))
    assert response.stream_done is None and response.stream_frames == []
