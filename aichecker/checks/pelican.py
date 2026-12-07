"""Generate an inspectable HTML/SVG artifact; never grade visual quality."""
from __future__ import annotations

import hashlib
import re
import time
from html.parser import HTMLParser
from typing import Any

from ..models import ChatMessage, CheckStatus, ProbeRequest
from ..store import MAX_ARTIFACT_BYTES
from .base import Check, CheckContext, register

PELICAN_PROMPT = "请生成可直接运行的单文件HTML，使用内联SVG绘制鹈鹕骑自行车的二维循环动画。画面以鹈鹕和自行车为主体，展示清晰的身体结构、踩踏动作和车轮转动，配合协调的背景、配色与层次。动画应流畅自然、衔接连续，并适配不同屏幕尺寸。禁止依赖外部资源，只输出完整HTML，不要代码围栏或解释文字。"
DEFAULT_MAX_TOKENS = 16384
_MANUAL_REVIEW = "画面与动画效果需人工查看，不作自动视觉评价。"
_INSPECTION_NOTE = (
    "仅静态检查生成内容的 HTML/SVG、格式及外部依赖线索；未执行代码，"
    "未验证运行时网络行为，不保证无动态外部依赖。动画与响应式标记仅为观察，"
    "不代表动画有效、画面质量或跨屏幕适配效果，均需人工视觉复核。"
)
_VOID_TAGS = frozenset({
    "area", "base", "br", "col", "embed", "hr", "img", "input", "link",
    "meta", "param", "source", "track", "wbr",
})
_CSS_URL = re.compile(r"\burl\(\s*(['\"]?)(.*?)\1\s*\)", re.I | re.S)
_CSS_IMPORT = re.compile(r"@import\s+(?:url\(\s*)?(['\"])(.*?)\1", re.I | re.S)
_JS_TOKENS = re.compile(
    r'''"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|`(?:\\.|[^`\\])*`|/\*.*?\*/|//[^\r\n]*''',
    re.S,
)
_JS_NETWORK = re.compile(
    r"\b(?:fetch|import|importScripts|Worker|SharedWorker|WebSocket|EventSource|sendBeacon)\s*\(",
)
_JS_LITERAL = re.compile(r'''(['"`])((?:\\.|(?!\1).)*)\1''', re.S)


def _inline_reference(value: str) -> bool:
    value = value.strip().strip("\"'").strip()
    return not value or value.startswith("#") or value.lower().startswith("data:")


def _css_external(css: str) -> bool:
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    return any(not _inline_reference(match.group(2))
               for pattern in (_CSS_URL, _CSS_IMPORT)
               for match in pattern.finditer(css))


def _js_external(script: str) -> bool:
    # Mask comments and strings without shifting offsets. Inspect call arguments
    # in the original text, but do not mistake a comment/string for executable code.
    syntax = _JS_TOKENS.sub(lambda match: " " * len(match.group()), script)

    def external_argument(offset: int) -> bool:
        match = _JS_LITERAL.match(script[offset:].lstrip())
        if match is None or "${" in match.group(2) or "\\" in match.group(2):
            return True  # Dynamic/escaped references cannot establish self-containment.
        return not _inline_reference(match.group(2))

    for match in _JS_NETWORK.finditer(syntax):
        if external_argument(match.end()):
            return True
    if re.search(r"\bXMLHttpRequest\b", syntax):
        return True
    for match in re.finditer(r"\.\s*(?:src|href)\s*=\s*", syntax):
        # Do not consume masked whitespace belonging to the original literal.
        equals = syntax.index("=", match.start())
        if external_argument(equals + 1):
            return True
    # Static module imports/exports (dynamic import() is covered above).
    for match in re.finditer(r"\b(?:import|export)\b[^;\r\n]*?\bfrom\b", syntax):
        if external_argument(match.end()):
            return True
    for match in re.finditer(r"\bimport\b(?!\s*[.(])", syntax):
        if _JS_LITERAL.match(script[match.end():].lstrip()) and external_argument(match.end()):
            return True
    for match in re.finditer(r"\.\s*setAttribute\s*\(", syntax):
        args = script[match.end():]
        attr = re.match(r'''\s*(['"])(src|href)\1\s*,''', args, re.I)
        if attr and external_argument(match.end() + attr.end()):
            return True
    return False


def _srcset_external(value: str) -> bool:
    # URLs in srcset may themselves contain commas (notably data: URLs).
    remaining = value
    while remaining:
        remaining = remaining.lstrip(" \t\r\n\f,")
        if not remaining:
            break
        parts = remaining.split(None, 1)
        url = parts[0]
        if not _inline_reference(url.rstrip(",")):
            return True
        remaining = parts[1] if len(parts) == 2 else ""
        if not url.endswith(","):
            _, separator, remaining = remaining.partition(",")
            if not separator:
                break
    return False


class _DocumentStructure(HTMLParser):
    """Bounded structural inspection, not HTML execution or a sanitizer."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.stack: list[str] = []
        self.counts = {"html": 0, "body": 0}
        self.closed: set[str] = set()
        self.errors: set[str] = set()
        self.external: set[str] = set()
        self.svg = False
        self.svg_depth = 0
        self.requires_scripts = False
        self.animations = {"css": False, "svg": False, "javascript": False}
        self.responsive = {"viewport": False, "svg_viewbox": False, "css": False}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._start(tag, attrs, False)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._start(tag, attrs, True)

    def _start(self, tag: str, attrs: list[tuple[str, str | None]], closed: bool) -> None:
        if len(self.stack) >= 256:
            raise ValueError("HTML nesting limit exceeded")
        values = {key: value or "" for key, value in attrs}
        if not self.stack and tag != "html":
            self.errors.add("outside_html")
        if tag in self.counts:
            self.counts[tag] += 1
            if self.counts[tag] != 1:
                self.errors.add("duplicate_document_element")
        if tag == "html" and self.stack:
            self.errors.add("nested_html")
        if tag in {"head", "body"} and self.stack != ["html"]:
            self.errors.add("misplaced_document_element")
        if tag == "svg":
            self.svg = self.svg or "body" in self.stack
            self.responsive["svg_viewbox"] |= bool(values.get("viewbox"))
        if self.svg_depth and tag in {"animate", "animatetransform", "animatemotion", "set"}:
            self.animations["svg"] = True
        if tag == "meta" and values.get("name", "").lower() == "viewport":
            self.responsive["viewport"] = "width=device-width" in re.sub(
                r"\s+", "", values.get("content", "").lower(),
            )
        executable_script = tag == "script" and values.get("type", "").lower() not in {
            "application/json", "application/ld+json", "importmap", "speculationrules",
        }
        self.requires_scripts |= executable_script
        for key, value in attrs:
            value = value or ""
            if key in {"src", "href", "xlink:href", "poster", "background", "action", "formaction", "manifest"}:
                if not _inline_reference(value):
                    self.external.add(f"html:{key}")
            if tag == "object" and key == "data" and not _inline_reference(value):
                self.external.add("html:data")
            if key in {"srcset", "imagesrcset"} and _srcset_external(value):
                self.external.add("html:srcset")
            if _css_external(value):
                self.external.add("css:resource")
            if key == "style":
                self._css(value)
            if key.startswith("on") or value.lstrip().lower().startswith("javascript:"):
                self.requires_scripts = True
                self._javascript(value)
        if tag == "meta" and values.get("http-equiv", "").lower() == "refresh":
            match = re.search(r"\burl\s*=\s*(.*)", values.get("content", ""), re.I)
            if match and not _inline_reference(match.group(1)):
                self.external.add("html:refresh")
        if closed and not self.svg_depth and tag not in _VOID_TAGS and tag != "svg":
            self.errors.add("self_closed_html_element")
        if not closed and (self.svg_depth or tag not in _VOID_TAGS):
            self.stack.append(tag)
            if tag == "svg":
                self.svg_depth += 1

    def handle_endtag(self, tag: str) -> None:
        if not self.stack or self.stack[-1] != tag:
            self.errors.add("mismatched_tags")
            return
        self.stack.pop()
        if tag == "svg":
            self.svg_depth -= 1
        if tag in self.counts:
            self.closed.add(tag)

    def handle_data(self, data: str) -> None:
        if not self.stack and data.strip("\ufeff \t\r\n\f"):
            self.errors.add("outside_html_text")
        if self.stack and self.stack[-1] == "style":
            self._css(data)
        if self.stack and self.stack[-1] == "script":
            self._javascript(data)

    def handle_decl(self, decl: str) -> None:
        if not re.fullmatch(r"doctype\s+html", decl.strip(), re.I) or self.stack or self.counts["html"]:
            self.errors.add("invalid_declaration")

    def unknown_decl(self, data: str) -> None:
        self.errors.add("unknown_declaration")

    def handle_pi(self, data: str) -> None:
        self.errors.add("processing_instruction")

    def _css(self, css: str) -> None:
        if _css_external(css):
            self.external.add("css:resource")
        self.animations["css"] |= bool(re.search(r"@(?:-\w+-)?keyframes\b|\banimation(?:-\w+)?\s*:", css, re.I))
        self.responsive["css"] |= bool(re.search(
            r"@media\b|\b(?:width|max-width|min-width|height)\s*:[^;}]*?(?:%|vw|vh|vmin|vmax|clamp\(|min\(|max\()",
            css, re.I,
        ))

    def _javascript(self, script: str) -> None:
        if _js_external(script):
            self.external.add("javascript:resource")
        syntax = _JS_TOKENS.sub(lambda match: " " * len(match.group()), script)
        self.animations["javascript"] |= bool(re.search(
            r"\b(?:requestAnimationFrame|setInterval)\s*\(|\.\s*animate\s*\(", syntax,
        ))


def _inspect(text: str) -> dict[str, Any]:
    parser = _DocumentStructure()
    try:
        parser.feed(text)
        parser.close()
    except (ValueError, AssertionError):
        parser.errors.add("html_parse_error")
    html = parser.counts == {"html": 1, "body": 1}
    return {
        "structure": {
            "html": html,
            "svg": parser.svg,
            "no_code_fences": not bool(re.search(r"(?:^|\n)[ \t]*(?:`{3,}|~{3,})", text)),
            "no_external_resources": not parser.external,
            "complete": html and parser.closed == {"html", "body"} and not parser.stack and not parser.errors,
        },
        "animations": parser.animations,
        "responsive": parser.responsive,
        "requires_scripts": parser.requires_scripts,
        "structure_errors": sorted(parser.errors),
        "external_resource_types": sorted(parser.external),
    }


def _max_tokens(ctx: CheckContext) -> int:
    raw = ctx.check_cfg("pelican").get("max_tokens", DEFAULT_MAX_TOKENS)
    try:
        value = int(raw) if not isinstance(raw, bool) else DEFAULT_MAX_TOKENS
    except (TypeError, ValueError, OverflowError):
        value = DEFAULT_MAX_TOKENS
    return max(1024, min(32768, value))


@register
class PelicanCheck(Check):
    check_id = "pelican"
    title = "鹈鹕骑自行车"
    category = "capability"
    description = "生成单文件 HTML 与内联 SVG 动画，保存原始产物供人工视觉复核；仅检查静态结构"
    default_suite = False

    async def run(self, ctx: CheckContext):  # type: ignore[override]
        started = time.perf_counter()
        max_tokens = _max_tokens(ctx)
        metrics: dict[str, Any] = {
            **_inspect(""),
            "artifact": {"id": None, "bytes": 0, "sha256": None, "available": False},
            "finish_reason": None,
            "stream_complete": None,
            "stream_payload_omitted": False,
            "stream_parse_errors": 0,
            "output_bytes": 0,
            "generated": False,
            "manual_visual_review": True,
            "inspection_note": _INSPECTION_NOTE,
            "max_tokens": max_tokens,
            "request_ok": False,
            "issues": [],
        }

        def result(status: CheckStatus, summary: str, error: str | None = None):
            return self.result(status, None, 0.0, summary + _MANUAL_REVIEW,
                               metrics, started=started, ctx=ctx, error=error)

        req = ProbeRequest(
            model=ctx.spec.model, protocol=ctx.spec.protocol,
            messages=[ChatMessage(role="user", content=PELICAN_PROMPT)],
            temperature=None, max_tokens=max_tokens, stream=True,
            purpose="pelican:generate",
        )
        try:
            response = await ctx.chat(req, est_tokens=max_tokens + 256)
        except Exception as exc:
            metrics["issues"] = ["request_error"]
            metrics["error_kind"] = type(exc).__name__
            return result(CheckStatus.ERROR, "生成请求未能完成。", "request_error")

        text = response.text or ""
        metrics.update({
            "finish_reason": response.finish_reason,
            "stream_complete": response.stream_complete,
            "stream_payload_omitted": getattr(response, "stream_payload_omitted", False),
            "stream_parse_errors": getattr(response, "stream_parse_errors", 0),
            "request_ok": response.ok and not response.error,
            "http_status": response.http_status,
            "generated": bool(text.strip()),
        })
        try:
            encoded = text.encode("utf-8")
        except UnicodeEncodeError:
            metrics["issues"] = ["invalid_utf8"]
            return result(CheckStatus.ERROR, "响应无法无损保存为 UTF-8 文本。", "invalid_utf8")
        size = len(encoded)
        metrics["output_bytes"] = size
        metrics["artifact"].update({
            "bytes": size,
            "sha256": hashlib.sha256(encoded).hexdigest() if size else None,
        })
        issues: list[str] = metrics["issues"]
        if size > MAX_ARTIFACT_BYTES:
            issues.append("artifact_too_large")
            return result(CheckStatus.ERROR, "响应超过 1 MiB 存储上限，未保存或截取原始内容。", "artifact_too_large")

        # Persist every nonempty response before judging its content or transport,
        # including whitespace, fenced code, partial HTML, and failed responses.
        if size:
            store = getattr(ctx, "store", None)
            run_id = getattr(ctx, "run_id", None)
            if store is None or run_id is None:
                metrics["artifact_unavailable_reason"] = "no_store" if store is None else "no_run_id"
            else:
                try:
                    artifact_id = store.add_artifact(run_id, self.check_id, text)
                    if not isinstance(artifact_id, int) or isinstance(artifact_id, bool) or artifact_id <= 0:
                        raise ValueError("artifact store returned no identifier")
                    metrics["artifact"].update({"id": artifact_id, "available": True})
                except Exception as exc:
                    issues.append("artifact_persistence_failed")
                    metrics["artifact_unavailable_reason"] = "persistence_failed"
                    metrics["persistence_error_kind"] = type(exc).__name__
        else:
            metrics["artifact_unavailable_reason"] = "empty_response"
        metrics.update(_inspect(text))
        if not metrics["generated"]:
            issues.append("empty_response")
        for key, issue in (
            ("html", "missing_html_document"), ("svg", "missing_inline_svg"),
            ("no_code_fences", "code_fences"), ("no_external_resources", "external_resources"),
            ("complete", "incomplete_document"),
        ):
            if not metrics["structure"][key]:
                issues.append(issue)
        finish = (response.finish_reason or "").lower()
        if finish in {"length", "max_tokens", "max_output_tokens", "token_limit", "model_length"}:
            issues.append("output_token_limit")
        if response.stream_complete is False:
            issues.append("stream_incomplete")
        if metrics["stream_payload_omitted"]:
            issues.append("stream_payload_omitted")
        if metrics["stream_parse_errors"]:
            issues.append("stream_parse_errors")
        if not metrics["request_ok"]:
            issues.append("request_error")
        if finish in {"content_filter", "safety", "refusal", "error"}:
            issues.append("generation_stopped")

        if "artifact_persistence_failed" in issues:
            return result(CheckStatus.ERROR, "原始响应保存失败，本次生成不能作为已完成结果。", "artifact_persistence_failed")
        if "request_error" in issues:
            note = "可用原始响应已保存供复核。" if metrics["artifact"]["available"] else ""
            return result(CheckStatus.ERROR, "生成请求失败。" + note, "request_error")
        if "stream_payload_omitted" in issues or "stream_parse_errors" in issues:
            return result(CheckStatus.INCONCLUSIVE, "流式内容存在被省略或无法解析的事件，现有文本不能确认为完整原始输出。")
        if "output_token_limit" in issues or "stream_incomplete" in issues:
            return result(CheckStatus.INCONCLUSIVE, "生成触及输出上限或未观察到流结束，不能确认完整。")
        if issues:
            return result(CheckStatus.FAIL, "返回内容存在 HTML/SVG、输出格式或外部依赖方面的结构问题。")
        note = "" if metrics["artifact"]["available"] else "当前无可用存储或运行编号，原始内容未持久化。"
        return result(CheckStatus.PASS, "已生成 HTML 与内联 SVG，静态结构检查通过。" + note)
