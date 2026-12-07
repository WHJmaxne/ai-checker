"""Offline generation/structure contract for the Pelican check."""
from __future__ import annotations

import asyncio
import hashlib
import json
from types import SimpleNamespace

import pytest

from aichecker.checks.base import Budget, CheckContext, REGISTRY
from aichecker.checks.pelican import PELICAN_PROMPT, PelicanCheck
from aichecker.config import Config
from aichecker.models import ProbeResponse, Protocol, TargetSpec, Usage
from aichecker.store import MAX_ARTIFACT_BYTES


HTML = '''<!DOCTYPE html>
<html lang="zh"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>svg { width: 100%; max-width: 960px; }
@keyframes pedal { to { transform: rotate(360deg); } }
.wheel { animation: pedal 2s linear infinite; }</style></head>
<body><svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 960 540">
<defs><linearGradient id="paint"><stop offset="0" stop-color="gold"/></linearGradient></defs>
<g fill="url(#paint)"><circle class="wheel" cx="300" cy="350" r="60"/>
<path d="M300 350L400 220L500 350Z"/>
<animateTransform attributeName="transform" type="rotate" from="0" to="360" dur="2s" repeatCount="indefinite"/>
</g></svg><script>function step() { requestAnimationFrame(step); } step();</script></body></html>'''


class FakeClient:
    def __init__(self, response):
        self.response = response
        self.calls = []

    async def chat(self, req, recorder=None):
        self.calls.append(req)
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


class FakeStore:
    def __init__(self):
        self.saved = []

    def add_artifact(self, run_id, check_id, content):
        self.saved.append((run_id, check_id, content))
        return len(self.saved)


def _run(text=HTML, *, store=None, protocol=Protocol.OPENAI_CHAT,
         options=None, response=None, run_id=12):
    response = response if response is not None else ProbeResponse(
        ok=True, text=text, finish_reason="stop", stream_complete=True,
        usage=Usage(prompt_tokens=160, completion_tokens=1200, total_tokens=1360),
    )
    client = FakeClient(response)
    cfg = Config({"checks": {"pelican": options or {}}, "engine": {"retries": 0}})
    ctx = CheckContext(TargetSpec(model="offline-model", protocol=protocol), client,
                       cfg, store=store, run_id=run_id, budget=Budget(3, 100_000))
    result = asyncio.run(PelicanCheck().run(ctx))
    return result, client


@pytest.mark.parametrize("protocol", list(Protocol))
def test_pelican_exact_prompt_and_protocol_neutral_streaming(protocol):
    store = FakeStore()
    result, client = _run(store=store, protocol=protocol)
    assert len(client.calls) == 1
    req = client.calls[0]
    expected = "请生成可直接运行的单文件HTML，使用内联SVG绘制鹈鹕骑自行车的二维循环动画。画面以鹈鹕和自行车为主体，展示清晰的身体结构、踩踏动作和车轮转动，配合协调的背景、配色与层次。动画应流畅自然、衔接连续，并适配不同屏幕尺寸。禁止依赖外部资源，只输出完整HTML，不要代码围栏或解释文字。"
    assert PELICAN_PROMPT == expected
    assert [message.model_dump() for message in req.messages] == [{"role": "user", "content": expected}]
    assert req.protocol == protocol
    assert req.stream is True
    assert req.max_tokens == 16384
    assert req.extra == {}
    assert req.stop is None and req.seed is None
    assert req.model == "offline-model"
    assert result.requests_used == 1
    assert result.tokens_used == 1360
    assert result.status.value == "pass"
    assert result.score is None
    assert result.metrics["manual_visual_review"] is True
    assert "人工" in result.summary
    assert "未验证运行时网络行为" in result.metrics["inspection_note"]
    assert store.saved == [(12, "pelican", HTML)]
    assert result.metrics["artifact"] == {
        "id": 1, "bytes": len(HTML.encode()), "sha256": hashlib.sha256(HTML.encode()).hexdigest(),
        "available": True,
    }
    assert result.metrics["output_bytes"] == len(HTML.encode())
    assert result.metrics["structure"] == {
        "html": True, "svg": True, "no_code_fences": True,
        "no_external_resources": True, "complete": True,
    }
    assert result.metrics["animations"] == {"css": True, "svg": True, "javascript": True}
    assert result.metrics["responsive"] == {"viewport": True, "svg_viewbox": True, "css": True}
    assert result.metrics["requires_scripts"] is True
    assert not result.findings
    assert "<!DOCTYPE" not in json.dumps(result.metrics)


def test_pelican_registration_and_no_artistic_grading():
    assert REGISTRY["pelican"] is PelicanCheck
    assert PelicanCheck.title == "鹈鹕骑自行车"
    assert PelicanCheck.category == "capability"
    assert PelicanCheck.default_suite is False
    # Even a static empty drawing passes only the structural contract. It must
    # not be reported as artistically correct or as proven animation quality.
    result, _ = _run("<!doctype html><html><body><svg></svg></body></html>")
    assert result.status.value == "pass"
    assert result.score is None
    assert not any(result.metrics["animations"].values())
    assert not any(result.metrics["responsive"].values())
    assert result.metrics["manual_visual_review"] is True
    assert result.metrics["artifact"]["available"] is False
    assert result.metrics["artifact_unavailable_reason"] == "no_store"
    assert "未持久化" in result.summary


@pytest.mark.parametrize("value, expected", [
    (8192, 8192), (1, 1024), (9999999, 32768), ("24576", 24576),
    (None, 16384), ("invalid", 16384), (True, 16384), (float("inf"), 16384),
])
def test_pelican_max_tokens_is_configurable_and_bounded(value, expected):
    result, client = _run(options={"max_tokens": value})
    assert client.calls[0].max_tokens == expected
    assert result.metrics["max_tokens"] == expected


@pytest.mark.parametrize("text, issue", [
    ("", "empty_response"), (" \n\t ", "empty_response"),
    ("I cannot generate this animation.", "missing_html_document"),
    ("<svg><circle/></svg>", "missing_html_document"),
    ("<html><body><p>No drawing</p></body></html>", "missing_inline_svg"),
    ("<html><body><svg><g></svg></body></html>", "incomplete_document"),
    ("<html><body><svg></svg>", "incomplete_document"),
    ("<html><body><svg></svg></body></html>And here is an explanation.", "incomplete_document"),
    ("```html\n" + HTML + "\n```", "code_fences"),
    ("~~~html\n" + HTML + "\n~~~", "code_fences"),
    ("<html><body><svg></svg><div/></body></html>", "incomplete_document"),
    ("<html><body><!-- <svg></svg> --></body></html>", "missing_inline_svg"),
])
def test_pelican_invalid_content_is_preserved_not_rewritten(text, issue):
    store = FakeStore()
    result, _ = _run(text, store=store)
    assert result.status.value == "fail"
    assert issue in result.metrics["issues"]
    assert result.score is None
    assert store.saved == ([(12, "pelican", text)] if text else [])
    assert result.metrics["artifact"]["available"] is bool(text)
    assert result.metrics["generated"] is bool(text.strip())


@pytest.mark.parametrize("reason", ["length", "max_tokens", "max_output_tokens"])
def test_pelican_output_cap_is_not_success_even_if_tags_are_closed(reason):
    store = FakeStore()
    result, _ = _run(store=store, response=ProbeResponse(
        ok=True, text=HTML, finish_reason=reason, stream_complete=True,
    ))
    assert result.status.value == "inconclusive"
    assert "output_token_limit" in result.metrics["issues"]
    assert result.metrics["structure"]["complete"] is True
    assert store.saved[0][2] == HTML


def test_pelican_incomplete_stream_and_unknown_legacy_termination():
    result, _ = _run(response=ProbeResponse(ok=True, text=HTML, stream_complete=False))
    assert result.status.value == "inconclusive"
    assert "stream_incomplete" in result.metrics["issues"]
    result, _ = _run(response=ProbeResponse(ok=True, text=HTML))
    assert result.status.value == "pass"
    assert result.metrics["stream_complete"] is None


@pytest.mark.parametrize("ok", [False, True])
def test_pelican_upstream_error_preserves_partial_output_without_success(ok):
    text = '<html><body><svg><text>Bearer sk-original-generated-output</text>'
    store = FakeStore()
    result, _ = _run(store=store, response=ProbeResponse(
        ok=ok, text=text, error="upstream interrupted", stream_complete=False,
    ))
    assert result.status.value == "error"
    assert result.score is None
    assert store.saved == [(12, "pelican", text)]
    assert result.metrics["artifact"]["available"] is True
    assert "request_error" in result.metrics["issues"]
    assert "sk-original-generated-output" not in json.dumps(result.metrics)


def test_pelican_request_exception_is_explicit_and_spends_one_request():
    result, client = _run(response=RuntimeError("no upstream"))
    assert result.status.value == "error"
    assert result.requests_used == 1
    assert len(client.calls) == 1
    assert result.metrics["issues"] == ["request_error"]
    assert result.metrics["artifact"]["available"] is False


@pytest.mark.parametrize("tag", [
    '<script src="https://cdn.example/animation.js"></script>',
    '<script src="//cdn.example/animation.js"></script>',
    '<script src="local.js"></script>',
    '<link rel="stylesheet" href="/styles/main.css">',
    '<img src="pelican.png">',
    '<img srcset="data:image/png;base64,aGVsbG8= 1x, /large.png 2x">',
    '<source srcset="a.png 1x, b.png 2x">',
    '<iframe src="https://example.test/frame"></iframe>',
    '<object data="/drawing.svg"></object>',
    '<div style="background: url(../clouds.png)"></div>',
    '<style>@import "theme.css";</style>',
    '<style>@import url(https://fonts.example/font.css);</style>',
    '<style>@font-face {font-family: x; src: url("/font.woff2")}</style>',
    '<svg><use href="shapes.svg#pelican"/></svg>',
    '<svg><image xlink:href="//example.test/pelican.png"/></svg>',
    '<svg><path fill="url(/drawing.svg#gradient)"/></svg>',
    '<script>fetch("https://example.test/assets");</script>',
    '<script>fetch("/assets");</script>',
    '<script>fetch(dynamicUrl);</script>',
    '<script>import("./animation.js");</script>',
    '<script type="module">import "./animation.js";</script>',
    '<script type="module">import x from "./animation.js";</script>',
    '<script type="module">export {x} from "./animation.js";</script>',
    '<script>new Worker("worker.js");</script>',
    '<script>new WebSocket("wss://example.test");</script>',
    '<script>new EventSource("/events");</script>',
    '<script>navigator.sendBeacon("/log", "x");</script>',
    '<script>const req = new XMLHttpRequest();</script>',
    '<script>const img = new Image(); img.src = "bird.png";</script>',
    '<script>node.setAttribute("src", "/image.png");</script>',
    '<svg onload="fetch(\'/external\')"></svg>',
    '<meta http-equiv="refresh" content="0; url=https://example.test">',
])
def test_pelican_detects_external_asset_and_network_dependencies(tag):
    text = HTML.replace("</body>", tag + "</body>")
    result, _ = _run(text)
    assert result.status.value == "fail"
    assert result.metrics["structure"]["no_external_resources"] is False
    assert "external_resources" in result.metrics["issues"]
    assert result.metrics["external_resource_types"]
    assert result.score is None


def test_pelican_internal_resources_and_namespace_urls_are_not_external():
    text = HTML.replace("</body>", '''
<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink">
<use href="#shape"/><use xlink:href="#shape"/></svg>
<img src="data:image/png;base64,aGVsbG8=">
<img srcset="data:image/png;base64,aGVsbG8= 1x, data:image/png;base64,aGVsbG8= 2x">
<style>.a { background: url("data:image/png;base64,aGVsbG8="); }</style>
<script>// fetch('https://example.test');
const documentation = "fetch('https://example.test')";
/* import './example.js'; */
</script><script type="module">
import "data:text/javascript,export default 1";
import answer from "data:text/javascript,export default 1";
</script></body>''')
    result, _ = _run(text)
    assert result.status.value == "pass"
    assert result.metrics["structure"]["no_external_resources"] is True


@pytest.mark.parametrize("return_value", [None, 0, True])
def test_pelican_missing_store_identifier_is_a_persistence_failure(return_value):
    store = SimpleNamespace(add_artifact=lambda *args: return_value)
    result, _ = _run(store=store)
    assert result.status.value == "error"
    assert result.metrics["structure"]["complete"] is True
    assert result.metrics["artifact"]["available"] is False
    assert "artifact_persistence_failed" in result.metrics["issues"]


def test_pelican_store_error_is_not_swallowed_or_reported_as_success():
    def fail(*args):
        raise OSError("disk full")
    result, _ = _run(store=SimpleNamespace(add_artifact=fail))
    assert result.status.value == "error"
    assert result.error == "artifact_persistence_failed"
    assert result.metrics["persistence_error_kind"] == "OSError"
    assert result.metrics["structure"]["svg"] is True
    assert result.metrics["artifact"]["available"] is False


def test_pelican_without_run_id_keeps_structural_outcome_and_explicit_unavailability():
    store = FakeStore()
    result, _ = _run(store=store, run_id=None)
    assert result.status.value == "pass"
    assert not store.saved
    assert result.metrics["artifact_unavailable_reason"] == "no_run_id"
    assert result.metrics["artifact"]["available"] is False


def test_pelican_direct_context_mock_can_omit_store_and_run_id():
    async def chat(req, est_tokens=0):
        return ProbeResponse(ok=True, text=HTML, stream_complete=True)

    ctx = SimpleNamespace(
        spec=TargetSpec(model="fake-model"), chat=chat, check_cfg=lambda _: {},
        used_requests=1, used_tokens=0,
    )
    result = asyncio.run(PelicanCheck().run(ctx))
    assert result.status.value == "pass"
    assert result.metrics["artifact"]["available"] is False
    assert result.metrics["artifact_unavailable_reason"] == "no_store"
    assert result.metrics["structure"]["complete"] is True


def test_pelican_oversize_output_is_not_saved_or_truncated():
    store = FakeStore()
    text = HTML + "鹈" * (MAX_ARTIFACT_BYTES // 3)
    result, _ = _run(text, store=store)
    assert result.status.value == "error"
    assert result.metrics["issues"] == ["artifact_too_large"]
    assert result.metrics["artifact"]["available"] is False
    assert result.metrics["output_bytes"] == len(text.encode()) > MAX_ARTIFACT_BYTES
    assert result.metrics["artifact"]["sha256"] == hashlib.sha256(text.encode()).hexdigest()
    assert not store.saved


def test_pelican_limits_parser_nesting_on_untrusted_output():
    text = "<html><body><svg></svg>" + "<div>" * 1000 + "</div>" * 1000 + "</body></html>"
    result, _ = _run(text)
    assert result.status.value == "fail"
    assert "html_parse_error" in result.metrics["structure_errors"]
