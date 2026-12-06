from __future__ import annotations

import asyncio
import base64
import random

from aichecker.checks.base import Budget, CheckContext
from aichecker.checks.thinking import ThinkingCheck
from aichecker.checks.vision import VisionCheck, _generate_candles, _render_chart
from aichecker.config import Config
from aichecker.models import ProbeResponse, Protocol, TargetSpec


def _context(client, *, model="claude-sonnet-4-5", protocol=Protocol.ANTHROPIC_MESSAGES,
             seed=2024):
    family = "anthropic" if "claude" in model.lower() or protocol == Protocol.ANTHROPIC_MESSAGES else ""
    spec = TargetSpec(model=model, protocol=protocol, declared_family=family)
    cfg = Config({"checks": {}, "thresholds": {}})
    return CheckContext(spec, client, cfg, store=None, budget=Budget(20, 20_000), seed=seed)


class ThinkingClient:
    def __init__(self, *, initial=None, temperature=None):
        self.calls = []
        self.initial = initial or ProbeResponse(
            ok=True, http_status=200, text="23",
            raw_response={"content": [
                {"type": "thinking", "thinking": "计算同余关系并验证最小正整数。",
                 "signature": "signature-original-value"},
                {"type": "text", "text": "23"},
            ]},
        )
        self.temperature = temperature or ProbeResponse(
            ok=False, http_status=400,
            error="temperature is deprecated for this model",
            error_kind="http_error",
        )

    async def chat(self, req, recorder=None):
        self.calls.append(req)
        if req.purpose == "thinking:summary_signature":
            return self.initial
        if req.purpose == "thinking:signature_original":
            return ProbeResponse(ok=True, http_status=200, text="3")
        if req.purpose == "thinking:signature_modified":
            return ProbeResponse(ok=False, http_status=400,
                                 error="invalid thinking signature", error_kind="http_error")
        if req.purpose == "thinking:temperature_0_1":
            return self.temperature
        raise AssertionError(f"unexpected request purpose: {req.purpose}")


def test_thinking_summary_and_signature_replay_score_five_points():
    client = ThinkingClient()
    result = asyncio.run(ThinkingCheck().run(_context(client)))

    assert result.status.value == "pass"
    assert result.score == 100
    assert result.metrics["score"] == result.metrics["max_score"] == 5
    assert result.metrics["strictness"] == {
        "original_signature_continuation": "accepted",
        "modified_signature_rejection": "rejected",
    }
    assert [req.purpose for req in client.calls] == [
        "thinking:summary_signature", "thinking:signature_original",
        "thinking:signature_modified",
    ]
    initial_body = client.calls[0].extra["raw_body"]
    assert initial_body["thinking"] == {"type": "adaptive", "display": "summarized"}
    assert client.calls[0].temperature is None
    assert client.calls[0].max_tokens == 4096

    original_body = client.calls[1].extra["raw_body"]
    modified_body = client.calls[2].extra["raw_body"]
    assert original_body["thinking"] == modified_body["thinking"] == {
        "type": "adaptive", "display": "summarized",
    }
    original = original_body["messages"][1]["content"][0]["signature"]
    modified = modified_body["messages"][1]["content"][0]["signature"]
    assert original == "signature-original-value"
    assert modified != original and len(modified) == len(original)
    assert client.calls[1].max_tokens == client.calls[2].max_tokens == 2048


def test_thinking_unavailable_is_unknown_not_failed():
    client = ThinkingClient(initial=ProbeResponse(
        ok=False, http_status=400, error="thinking is not supported", error_kind="http_error",
    ))
    result = asyncio.run(ThinkingCheck().run(_context(client)))
    assert result.status.value == "inconclusive"
    assert result.score is None
    assert result.metrics["verdict"] == "unknown"
    assert result.status.value != "fail"


def test_opus_55_uses_raised_score_range_and_temperature_probe():
    client = ThinkingClient()
    result = asyncio.run(ThinkingCheck().run(
        _context(client, model="claude-opus-5-5")))

    assert result.status.value == "pass"
    assert result.metrics["raised_range"] is True
    assert result.metrics["score"] == result.metrics["max_score"] == 12
    temperature = next(req for req in client.calls
                       if req.purpose == "thinking:temperature_0_1")
    assert temperature.temperature == 0.1
    assert temperature.max_tokens == 8
    assert temperature.messages[0].content == "Reply OK"


class VisionClient:
    def __init__(self, response=None):
        self.calls = []
        self.response = response

    async def chat(self, req, recorder=None):
        self.calls.append(req)
        return self.response


def _expected_chart_answer(context_seed: int) -> int:
    context_rng = random.Random(context_seed)
    chart_seed = context_rng.getrandbits(63)
    return sum(close % 10 for _, _, _, close in _generate_candles(chart_seed))


def test_chart_generator_matches_ohlc_continuity_noise_floor_and_png_dimensions():
    candles = _generate_candles(123456)
    assert len(candles) == 40
    assert 96 <= candles[0][0] <= 135
    for index, (opening, high, low, close) in enumerate(candles):
        assert close >= 20
        assert high - max(opening, close) in (1, 2)
        assert min(opening, close) - low in (1, 2)
        if index:
            assert opening == candles[index - 1][3]

    png = _render_chart(candles)
    assert png == _render_chart(_generate_candles(123456))
    assert png.startswith(b"\x89PNG\r\n\x1a\n")
    assert int.from_bytes(png[16:20], "big") == 1360
    assert int.from_bytes(png[20:24], "big") == 1000
    assert sum(close % 10 for _, _, _, close in candles) >= 0


def test_vision_sends_only_streamed_image_and_reports_exact_score_fields():
    seed = 2024
    expected = _expected_chart_answer(seed)
    client = VisionClient(ProbeResponse(ok=True, text=str(expected)))
    result = asyncio.run(VisionCheck().run(
        _context(client, model="gemini-2.5-pro", protocol=Protocol.OPENAI_CHAT, seed=seed)))

    assert result.status.value == "pass"
    assert result.score == 100
    assert result.metrics["score"] == result.metrics["max"] == result.metrics["max_score"] == 100
    assert result.metrics["recognized"] is True
    assert result.metrics["answer"] == str(expected)
    assert result.metrics["answer_value"] == expected
    assert result.metrics["half"] is False
    assert result.metrics["earned"] == 50
    assert result.metrics["candles"] == 40

    request = client.calls[0]
    assert request.stream is True and request.max_tokens == 8192
    assert request.purpose == "vision:ohlc_digit_sum"
    assert request.messages[0].content == ""
    content = request.extra["raw_body"]["messages"][0]["content"]
    assert len(content) == 1 and content[0]["type"] == "image_url"
    image_url = content[0]["image_url"]["url"]
    assert image_url.startswith("data:image/png;base64,")
    image = base64.b64decode(image_url.split(",", 1)[1])
    assert int.from_bytes(image[16:20], "big") == 1360
    assert int.from_bytes(image[20:24], "big") == 1000
    assert "thinking" not in request.extra["raw_body"]


def test_vision_claude_uses_image_only_adaptive_summary_payload():
    seed = 7
    expected = _expected_chart_answer(seed)
    client = VisionClient(ProbeResponse(ok=True, text=str(expected)))
    asyncio.run(VisionCheck().run(_context(client, model="claude-sonnet-4-5", seed=seed)))

    request = client.calls[0]
    body = request.extra["raw_body"]
    assert body["thinking"] == {"type": "adaptive", "display": "summarized"}
    content = body["messages"][0]["content"]
    assert len(content) == 1 and content[0]["type"] == "image"
    assert content[0]["source"]["media_type"] == "image/png"
    assert request.stream is True and request.max_tokens == 8192


def test_vision_within_two_gets_half_credit_and_wrong_answer_gets_recognition_only():
    seed = 44
    expected = _expected_chart_answer(seed)
    near_client = VisionClient(ProbeResponse(ok=True, text=str(expected + 2)))
    near = asyncio.run(VisionCheck().run(
        _context(near_client, model="gpt-4o", protocol=Protocol.OPENAI_CHAT, seed=seed)))
    assert near.status.value == "warn"
    assert near.metrics["score"] == 75
    assert near.metrics["recognized"] is True
    assert near.metrics["half"] is True
    assert near.metrics["earned"] == 25

    wrong_client = VisionClient(ProbeResponse(ok=True, text=str(expected + 9)))
    wrong = asyncio.run(VisionCheck().run(
        _context(wrong_client, model="gpt-4o", protocol=Protocol.OPENAI_CHAT, seed=seed)))
    assert wrong.status.value == "fail"
    assert wrong.metrics["score"] == 50
    assert wrong.metrics["recognized"] is True
    assert wrong.metrics["half"] is False
    assert wrong.metrics["earned"] == 0


def test_vision_unsupported_or_unavailable_is_unknown_not_failed():
    client = VisionClient(ProbeResponse(
        ok=False, http_status=400, error="image input is not supported", error_kind="http_error",
    ))
    result = asyncio.run(VisionCheck().run(
        _context(client, model="legacy-chat", protocol=Protocol.OPENAI_CHAT)))

    assert result.status.value == "inconclusive"
    assert result.score is None
    assert result.metrics["score"] is None
    assert result.metrics["max"] == 100
    assert result.metrics["recognized"] is False
    assert result.metrics["answer"] == ""
    assert result.metrics["half"] is False
    assert result.metrics["earned"] == 0
    assert result.metrics["verdict"] == "unknown"
    assert result.metrics["unsupported_image_input"] is True
