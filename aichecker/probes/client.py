"""Upstream HTTP client used by every check.

Speaks two wire protocols (OpenAI chat-completions and Anthropic messages)
because relays expose either or both, and streams SSE while measuring TTFT.
Every call produces a ProbeResponse; an optional recorder persists a
probe_record row for later billing reconciliation.
"""
from __future__ import annotations

import asyncio
import json
import time
from typing import Any, Awaitable, Callable

import httpx

from ..models import ProbeRequest, ProbeResponse, Protocol, TargetSpec, Usage

Recorder = Callable[[dict[str, Any]], None]


def _normalize_base(base_url: str) -> str:
    return (base_url or "").strip().rstrip("/")


def build_endpoint(base_url: str, protocol: Protocol) -> str:
    base = _normalize_base(base_url)
    if protocol == Protocol.ANTHROPIC_MESSAGES:
        if base.endswith("/v1"):
            return base + "/messages"
        if base.endswith("/messages"):
            return base
        return base + "/v1/messages"
    # openai chat
    if base.endswith("/chat/completions"):
        return base
    if base.endswith("/v1"):
        return base + "/chat/completions"
    return base + "/v1/chat/completions"


def _split_system(messages: list[dict[str, str]]) -> tuple[str, list[dict[str, str]]]:
    system_parts: list[str] = []
    rest: list[dict[str, str]] = []
    for msg in messages:
        if msg.get("role") == "system":
            system_parts.append(msg.get("content", ""))
        else:
            rest.append({"role": msg["role"], "content": msg.get("content", "")})
    if not rest:
        rest = [{"role": "user", "content": ""}]
    return "\n\n".join(system_parts), rest


class ProbeClient:
    """Thin async wrapper; one instance per run (owns an httpx client)."""

    def __init__(
        self,
        spec: TargetSpec,
        timeout_s: float = 120.0,
        stream_timeout_s: float = 180.0,
        headers: dict[str, str] | None = None,
    ):
        self.spec = spec
        self.timeout_s = timeout_s
        self.stream_timeout_s = stream_timeout_s
        self._headers = dict(headers or {})
        self._client: httpx.AsyncClient | None = None

    async def __aenter__(self) -> "ProbeClient":
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(self.timeout_s, connect=15.0),
            follow_redirects=True,
            limits=httpx.Limits(max_connections=16, max_keepalive_connections=8),
        )
        return self

    async def __aexit__(self, *exc: Any) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    # ------------------------------------------------------------------
    def auth_headers(self, protocol: Protocol) -> dict[str, str]:
        headers: dict[str, str] = {"Content-Type": "application/json"}
        key = self.spec.api_key or ""
        if protocol == Protocol.ANTHROPIC_MESSAGES:
            headers["anthropic-version"] = "2023-06-01"
            if key:
                headers["x-api-key"] = key
                headers["Authorization"] = f"Bearer {key}"  # relays accept either
        else:
            if key:
                headers["Authorization"] = f"Bearer {key}"
        headers.update(self.spec.headers or {})
        headers.update(self._headers)
        return headers

    def build_body(self, req: ProbeRequest, protocol: Protocol) -> dict[str, Any]:
        messages = [m.model_dump() for m in req.messages]
        if protocol == Protocol.ANTHROPIC_MESSAGES:
            system, rest = _split_system(messages)
            body: dict[str, Any] = {
                "model": req.model,
                "messages": rest,
                "max_tokens": req.max_tokens or 256,
            }
            if system:
                body["system"] = system
            if req.temperature is not None:
                body["temperature"] = req.temperature
            if req.top_p is not None:
                body["top_p"] = req.top_p
            if req.stream:
                body["stream"] = True
            if req.stop:
                body["stop_sequences"] = req.stop
        else:
            body = {
                "model": req.model,
                "messages": messages,
                "max_tokens": req.max_tokens or 256,
            }
            if req.temperature is not None:
                body["temperature"] = req.temperature
            if req.top_p is not None:
                body["top_p"] = req.top_p
            if req.stream:
                body["stream"] = True
                body["stream_options"] = {"include_usage": True}
            if req.stop:
                body["stop"] = req.stop
            if req.seed is not None:
                body["seed"] = req.seed
            if req.n and req.n > 1:
                body["n"] = req.n
            if req.response_format_json:
                body["response_format"] = {"type": "json_object"}
            if req.logprobs:
                body["logprobs"] = True
                body["top_logprobs"] = req.top_logprobs or 5
        # advanced overrides (tools, cache_control, thinking, ...)
        raw = req.extra.get("raw_body")
        if isinstance(raw, dict):
            body.update(raw)
        return body

    # ------------------------------------------------------------------
    async def chat(self, req: ProbeRequest, recorder: Recorder | None = None) -> ProbeResponse:
        protocol = req.protocol or self.spec.protocol
        endpoint = build_endpoint(self.spec.base_url, protocol)
        body = self.build_body(req, protocol)
        headers = self.auth_headers(protocol)
        started = time.perf_counter()

        if req.stream:
            resp = await self._chat_stream(endpoint, headers, body, started)
        else:
            resp = await self._chat_once(endpoint, headers, body, started)

        resp.request = {
            "endpoint": endpoint,
            "protocol": protocol.value,
            "model": req.model,
            "temperature": req.temperature,
            "max_tokens": req.max_tokens,
            "stream": req.stream,
            "purpose": req.purpose,
            "body": _redact(body),
        }
        if recorder is not None:
            try:
                recorder(self._record_payload(req, resp, endpoint))
            except Exception:
                pass
        return resp

    # ------------------------------------------------------------------
    async def _chat_once(self, endpoint: str, headers: dict, body: dict,
                         started: float) -> ProbeResponse:
        assert self._client is not None
        try:
            r = await self._client.post(endpoint, headers=headers, json=body)
        except httpx.TimeoutException as exc:
            return ProbeResponse(ok=False, error=f"timeout: {exc}", error_kind="timeout",
                                 latency_ms=int((time.perf_counter() - started) * 1000))
        except Exception as exc:  # network
            return ProbeResponse(ok=False, error=f"{type(exc).__name__}: {exc}",
                                 error_kind="network",
                                 latency_ms=int((time.perf_counter() - started) * 1000))

        latency = int((time.perf_counter() - started) * 1000)
        text, raw = "", None
        try:
            raw = r.json()
        except Exception:
            raw = None
        resp = ProbeResponse(
            ok=200 <= r.status_code < 300,
            http_status=r.status_code,
            latency_ms=latency,
            response_headers=_pick_headers(r.headers),
            raw_response=raw if isinstance(raw, dict) else None,
        )
        if not resp.ok:
            detail = ""
            if isinstance(raw, dict):
                err = raw.get("error")
                if isinstance(err, dict):
                    detail = str(err.get("message") or err)
                elif err:
                    detail = str(err)
                detail = detail or str(raw.get("message") or "")
            resp.error = detail or (r.text[:500] if r.text else f"HTTP {r.status_code}")
            resp.error_kind = "http_error"
            return resp
        if not isinstance(raw, dict):
            resp.ok = False
            resp.error = "unparseable response body"
            resp.error_kind = "parse"
            resp.text = r.text[:1000]
            return resp

        _extract_openai(raw, resp)
        if not resp.text and not resp.usage:
            _extract_anthropic(raw, resp)
        _detect_refusal(resp)
        return resp

    async def _chat_stream(self, endpoint: str, headers: dict, body: dict,
                           started: float) -> ProbeResponse:
        assert self._client is not None
        resp = ProbeResponse(ok=True)
        text_parts: list[str] = []
        reasoning_parts: list[str] = []
        usage: Usage | None = None
        finish_reason = None
        logprobs: list[dict[str, Any]] = []
        chunks = 0
        ttft: int | None = None
        buf = ""
        try:
            async with self._client.stream(
                "POST", endpoint, headers=headers, json=body,
                timeout=httpx.Timeout(self.stream_timeout_s, connect=15.0),
            ) as r:
                resp.http_status = r.status_code
                resp.response_headers = _pick_headers(r.headers)
                if r.status_code >= 400:
                    raw = (await r.aread()).decode("utf-8", "replace")
                    resp.ok = False
                    resp.error_kind = "http_error"
                    resp.error = raw[:500]
                    resp.latency_ms = int((time.perf_counter() - started) * 1000)
                    return resp
                async for line in r.aiter_lines():
                    if not line:
                        continue
                    buf += line + "\n"
                    if not line.startswith("data:"):
                        if line.startswith("event:"):
                            continue
                        continue
                    payload = line[5:].strip()
                    if payload == "[DONE]":
                        break
                    try:
                        obj = json.loads(payload)
                    except Exception:
                        continue
                    chunks += 1
                    if ttft is None and _chunk_has_text(obj):
                        ttft = int((time.perf_counter() - started) * 1000)
                    _accumulate_chunk(obj, text_parts, reasoning_parts, logprobs)
                    maybe_usage = _chunk_usage(obj)
                    if maybe_usage is not None:
                        usage = maybe_usage
                    fr = _chunk_finish(obj)
                    if fr:
                        finish_reason = fr
        except httpx.TimeoutException as exc:
            resp.ok = False
            resp.error_kind = "timeout"
            resp.error = f"stream timeout: {exc}"
        except Exception as exc:
            resp.ok = False
            resp.error_kind = "network"
            resp.error = f"{type(exc).__name__}: {exc}"

        resp.text = "".join(text_parts)
        resp.reasoning_text = "".join(reasoning_parts)
        resp.usage = usage
        resp.finish_reason = finish_reason
        resp.logprobs = logprobs or None
        resp.latency_ms = int((time.perf_counter() - started) * 1000)
        resp.ttft_ms = ttft
        resp.stream_chunks = chunks
        resp.raw_response = {"_stream_buffer_bytes": len(buf)}
        _detect_refusal(resp)
        return resp

    # ------------------------------------------------------------------
    async def get_json(self, path: str) -> Any:
        """GET a data-plane path (e.g. /v1/models) with the target's auth."""
        assert self._client is not None
        base = _normalize_base(self.spec.base_url)
        if base.endswith("/v1") and path.startswith("/v1/"):
            path = path[3:]
        url = base + path
        headers = self.auth_headers(Protocol.OPENAI_CHAT)
        r = await self._client.get(url, headers=headers)
        r.raise_for_status()
        return r.json()

    # ------------------------------------------------------------------
    def _record_payload(self, req: ProbeRequest, resp: ProbeResponse,
                        endpoint: str) -> dict[str, Any]:
        usage = resp.usage
        # Local token counts make every ledger row self-verifying (exact for
        # OpenAI-family models, calibrated estimate otherwise).
        local_prompt = local_completion = None
        try:
            from .tokenizers import count_messages, count_or_estimate
            messages = [m.model_dump() for m in req.messages]
            local_prompt, _ = count_messages(req.model or self.spec.model, messages)
            if resp.text:
                local_completion, _ = count_or_estimate(req.model or self.spec.model,
                                                        resp.text)
        except Exception:
            pass
        return {
            "local_prompt_tokens": local_prompt,
            "local_completion_tokens": local_completion,
            "protocol": (req.protocol or self.spec.protocol).value,
            "model": req.model,
            "endpoint": endpoint,
            "purpose": req.purpose,
            "http_status": resp.http_status,
            "ok": resp.ok,
            "error": resp.error,
            "reported_prompt": usage.prompt_tokens if usage else None,
            "reported_completion": usage.completion_tokens if usage else None,
            "reported_total": usage.total_tokens if usage else None,
            "reported_cached": usage.cached_tokens if usage else None,
            "reported_cache_creation": usage.cache_creation_tokens if usage else None,
            "reported_cache_read": usage.cache_read_tokens if usage else None,
            "latency_ms": resp.latency_ms,
            "ttft_ms": resp.ttft_ms,
            "payload": resp.request,
            "response_excerpt": (resp.text or resp.error or "")[:2000],
        }


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------
_SENSITIVE_HEADERS = {"authorization", "x-api-key", "api-key", "cookie"}


def _pick_headers(headers: httpx.Headers) -> dict[str, str]:
    out: dict[str, str] = {}
    for key, value in headers.items():
        lk = key.lower()
        if lk in _SENSITIVE_HEADERS:
            continue
        if lk.startswith(("x-", "openai", "anthropic", "server", "date", "cf-", "via")):
            out[lk] = value[:200]
    return out


def _redact(body: dict[str, Any]) -> dict[str, Any]:
    def scrub(obj: Any, depth: int = 0) -> Any:
        if depth > 6:
            return "..."
        if isinstance(obj, dict):
            return {k: ("<redacted>" if k.lower() in {"api_key", "authorization"} else scrub(v, depth + 1))
                    for k, v in obj.items()}
        if isinstance(obj, list):
            return [scrub(v, depth + 1) for v in obj[:50]]
        if isinstance(obj, str) and len(obj) > 4000:
            return obj[:4000] + "...<truncated>"
        return obj
    return scrub(body)


def _extract_openai(raw: dict[str, Any], resp: ProbeResponse) -> None:
    resp.model_reported = str(raw.get("model") or "")
    choices = raw.get("choices") or []
    if choices:
        choice = choices[0] or {}
        msg = choice.get("message") or {}
        resp.text = (msg.get("content") or "") if isinstance(msg.get("content"), str) else ""
        if not resp.text and isinstance(msg.get("content"), list):
            parts = [p.get("text", "") for p in msg["content"] if isinstance(p, dict)]
            resp.text = "".join(parts)
        resp.reasoning_text = str(msg.get("reasoning_content") or msg.get("reasoning") or "")
        resp.finish_reason = choice.get("finish_reason")
        lp = choice.get("logprobs")
        if isinstance(lp, dict):
            content = lp.get("content")
            if isinstance(content, list):
                resp.logprobs = content
        if not resp.text and choice.get("text"):
            resp.text = str(choice.get("text"))
    elif isinstance(raw.get("content"), list):  # anthropic-style
        _extract_anthropic(raw, resp)
        return
    usage_raw = raw.get("usage")
    if isinstance(usage_raw, dict):
        resp.usage = _usage_from_openai(usage_raw)


def _usage_from_openai(u: dict[str, Any]) -> Usage:
    details = u.get("prompt_tokens_details") or {}
    completion_details = u.get("completion_tokens_details") or {}
    cached = details.get("cached_tokens") if isinstance(details, dict) else None
    reasoning = completion_details.get("reasoning_tokens") if isinstance(completion_details, dict) else None
    cache_creation = u.get("cache_creation_input_tokens")
    cache_read = u.get("cache_read_input_tokens")
    return Usage(
        prompt_tokens=u.get("prompt_tokens"),
        completion_tokens=u.get("completion_tokens"),
        total_tokens=u.get("total_tokens"),
        cached_tokens=cached if cached is not None else cache_read,
        cache_creation_tokens=cache_creation,
        cache_read_tokens=cache_read,
        reasoning_tokens=reasoning,
        raw=u,
    )


def _extract_anthropic(raw: dict[str, Any], resp: ProbeResponse) -> None:
    resp.model_reported = str(raw.get("model") or resp.model_reported)
    content = raw.get("content")
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict) and block.get("type") in ("text", "thinking"):
                parts.append(str(block.get("text") or block.get("thinking") or ""))
        resp.text = "".join(parts)
    elif isinstance(content, str):
        resp.text = content
    if raw.get("stop_reason"):
        resp.finish_reason = str(raw.get("stop_reason"))
    u = raw.get("usage")
    if isinstance(u, dict):
        resp.usage = Usage(
            prompt_tokens=u.get("input_tokens"),
            completion_tokens=u.get("output_tokens"),
            total_tokens=(u.get("input_tokens") or 0) + (u.get("output_tokens") or 0),
            cached_tokens=u.get("cache_read_input_tokens"),
            cache_creation_tokens=u.get("cache_creation_input_tokens"),
            cache_read_tokens=u.get("cache_read_input_tokens"),
            raw=u,
        )


def _chunk_has_text(obj: dict[str, Any]) -> bool:
    choices = obj.get("choices") or []
    if choices:
        delta = (choices[0] or {}).get("delta") or {}
        if delta.get("content") or delta.get("reasoning_content"):
            return True
    if obj.get("type") == "content_block_delta":
        return True
    return False


def _accumulate_chunk(obj: dict[str, Any], text_parts: list[str],
                      reasoning_parts: list[str], logprobs: list[dict[str, Any]]) -> None:
    choices = obj.get("choices") or []
    if choices:
        choice = choices[0] or {}
        delta = choice.get("delta") or {}
        if isinstance(delta.get("content"), str):
            text_parts.append(delta["content"])
        if isinstance(delta.get("reasoning_content"), str):
            reasoning_parts.append(delta["reasoning_content"])
        lp = choice.get("logprobs")
        if isinstance(lp, dict) and isinstance(lp.get("content"), list):
            logprobs.extend(lp["content"])
        return
    # anthropic stream
    etype = obj.get("type")
    if etype == "content_block_delta":
        delta = obj.get("delta") or {}
        if delta.get("type") == "text_delta" and isinstance(delta.get("text"), str):
            text_parts.append(delta["text"])
        elif delta.get("type") == "thinking_delta" and isinstance(delta.get("thinking"), str):
            reasoning_parts.append(delta["thinking"])


def _chunk_usage(obj: dict[str, Any]) -> Usage | None:
    if isinstance(obj.get("usage"), dict):
        return _usage_from_openai(obj["usage"])
    if obj.get("type") == "message_delta" and isinstance(obj.get("usage"), dict):
        u = obj["usage"]
        return Usage(
            completion_tokens=u.get("output_tokens"),
            cache_creation_tokens=u.get("cache_creation_input_tokens"),
            cache_read_tokens=u.get("cache_read_input_tokens"),
            raw=u,
        )
    if obj.get("type") == "message_start" and isinstance(obj.get("message"), dict):
        u = obj["message"].get("usage")
        if isinstance(u, dict):
            return Usage(prompt_tokens=u.get("input_tokens"),
                         completion_tokens=u.get("output_tokens"),
                         cache_creation_tokens=u.get("cache_creation_input_tokens"),
                         cache_read_tokens=u.get("cache_read_input_tokens"),
                         raw=u)
    return None


def _chunk_finish(obj: dict[str, Any]) -> str | None:
    choices = obj.get("choices") or []
    if choices and (choices[0] or {}).get("finish_reason"):
        return str(choices[0]["finish_reason"])
    if obj.get("type") == "message_delta" and isinstance(obj.get("delta"), dict):
        return obj["delta"].get("stop_reason")
    return None


_REFUSAL_MARKERS = [
    "i can't help", "i cannot help", "i can't assist", "i cannot assist",
    "i'm unable to", "i am unable to", "i won't", "i will not",
    "抱歉", "无法协助", "不能协助", "我不能", "拒绝",
    "as an ai, i", "i must decline", "cannot fulfill", "can't fulfill",
]


def _detect_refusal(resp: ProbeResponse) -> None:
    if not resp.text:
        return
    lowered = resp.text.lower()
    if any(marker in lowered for marker in _REFUSAL_MARKERS) and len(resp.text) < 1200:
        resp.error_kind = resp.error_kind or "refusal"
