"""Upstream HTTP client used by every check.

Speaks two wire protocols (OpenAI chat-completions and Anthropic messages)
because relays expose either or both, and streams SSE while measuring TTFT.
Every call produces a ProbeResponse; an optional recorder persists a
probe_record row for later billing reconciliation.
"""
from __future__ import annotations

import asyncio
import json
import math
import re
import time
from typing import Any, AsyncIterator, Awaitable, Callable

import httpx

from ..models import ProbeRequest, ProbeResponse, Protocol, TargetSpec, Usage
from .usage import token_count

Recorder = Callable[[dict[str, Any]], None]

# Upstream failures a retry can plausibly fix: rate limiting, gateway hiccups and
# provider-side 5xx. 4xx verdicts (401/403/400/413/...) are never retried because
# the request itself would have to change to succeed.
TRANSIENT_HTTP_STATUSES = frozenset({408, 409, 425, 429, 500, 502, 503, 504,
                                     520, 522, 524, 529})
_AUTH_HTTP_STATUSES = frozenset({401, 403})
# Cap a honored Retry-After so one slow upstream cannot stall a whole run.
RETRY_AFTER_CAP_S = 10.0


def is_transient_failure(resp: "ProbeResponse") -> bool:
    """True when the failure is transport-shaped and worth another attempt."""
    if resp.ok or resp.error_kind == "budget":
        return False
    if resp.error_kind in ("timeout", "network"):
        return True
    if resp.error_kind == "http_error":
        return resp.http_status in TRANSIENT_HTTP_STATUSES
    return False


def is_auth_failure(resp: "ProbeResponse") -> bool:
    """True for credential rejections; retrying cannot help."""
    return (not resp.ok and resp.error_kind == "http_error"
            and resp.http_status in _AUTH_HTTP_STATUSES)


def retry_after_seconds(resp: "ProbeResponse") -> float | None:
    """Parse a bounded Retry-After header (seconds form only)."""
    raw = (resp.response_headers or {}).get("retry-after")
    if not raw:
        return None
    try:
        return min(RETRY_AFTER_CAP_S, max(0.0, float(str(raw).strip())))
    except (TypeError, ValueError):
        return None


def describe_failure(resp: "ProbeResponse") -> str:
    """Short human-readable cause for a failed probe (used in reports)."""
    if resp.ok:
        return "ok"
    if resp.http_status:
        detail = (resp.error or "").strip().splitlines()[0][:120]
        return f"HTTP {resp.http_status}" + (f" {detail}" if detail else "")
    kind = resp.error_kind or "error"
    detail = (resp.error or "").strip().splitlines()[0][:120]
    return f"{kind}" + (f": {detail}" if detail else "")


class PublicPinnedTransport(httpx.AsyncBaseTransport):
    """Connect public-audit requests to the DNS-validated IP, not a second lookup."""

    def __init__(self, base_url: str, addresses: list[str],
                 inner: httpx.AsyncBaseTransport | None = None):
        parsed = httpx.URL(base_url)
        self._hostname = parsed.host.casefold()
        self._netloc = parsed.netloc.decode("ascii") if isinstance(parsed.netloc, bytes) else str(parsed.netloc)
        self._addresses = tuple(addresses)
        self._inner = inner or httpx.AsyncHTTPTransport(retries=0)
        if not self._hostname or not self._addresses:
            raise ValueError("public audit transport requires a hostname and pinned IPs")

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.url.host.casefold() != self._hostname:
            raise httpx.ConnectError("public audit attempted to change gateway host", request=request)
        address = self._addresses[0]
        original = request.url
        request.headers["host"] = self._netloc
        if original.scheme == "https":
            request.extensions["sni_hostname"] = self._hostname.encode("ascii")
        request.url = original.copy_with(host=address)
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self._inner.aclose()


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


def _proxy_env_configured() -> bool:
    """True when httpx would route through an environment proxy."""
    import os
    for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy",
                 "ALL_PROXY", "all_proxy"):
        if (os.environ.get(name) or "").strip():
            return True
    return False


class ProbeClient:
    """Thin async wrapper; one instance per run (owns an httpx client)."""

    def __init__(
        self,
        spec: TargetSpec,
        timeout_s: float = 120.0,
        stream_timeout_s: float = 180.0,
        headers: dict[str, str] | None = None,
        allow_direct_fallback: bool = True,
        direct_retry_cooldown_s: float = 180.0,
    ):
        self.spec = spec
        self.timeout_s = timeout_s
        self.stream_timeout_s = stream_timeout_s
        self._headers = dict(headers or {})
        self._allow_direct_fallback = bool(allow_direct_fallback)
        self._direct_retry_cooldown_s = max(0.0, float(direct_retry_cooldown_s))
        self._client: httpx.AsyncClient | None = None
        # A dead egress proxy rejects every CONNECT with an SSL/connect error
        # while the relay itself is reachable. One bypass attempt is cached for
        # the rest of the run instead of failing every probe the same way.
        self._direct_client: httpx.AsyncClient | None = None
        self._route = "proxy" if _proxy_env_configured() else "direct"
        # Since the proxy sits in front of an already flaky edge, it also emits
        # gateway errors (502/503/504) of its own. One direct attempt is tried
        # for those too; when that also fails the cooldown keeps a real outage
        # from paying a doomed direct connection on every probe.
        self._direct_retry_after = 0.0

    async def __aenter__(self) -> "ProbeClient":
        transport = None
        public_audit = bool(self.spec.extra.get("public_audit"))
        if public_audit:
            transport = PublicPinnedTransport(
                self.spec.base_url,
                list(self.spec.extra.get("public_dns_ips") or []),
            )
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(self.timeout_s, connect=15.0),
            follow_redirects=not bool(self.spec.extra.get("no_redirects") or
                                      self.spec.extra.get("public_audit")),
            limits=httpx.Limits(max_connections=16, max_keepalive_connections=8),
            transport=transport,
        )
        if (self._allow_direct_fallback and not public_audit
                and _proxy_env_configured()):
            # trust_env=False ignores HTTP(S)_PROXY: a plain direct connection.
            self._direct_client = httpx.AsyncClient(
                timeout=httpx.Timeout(self.timeout_s, connect=15.0),
                follow_redirects=not bool(self.spec.extra.get("no_redirects")),
                limits=httpx.Limits(max_connections=16, max_keepalive_connections=8),
                trust_env=False,
            )
        return self

    async def __aexit__(self, *exc: Any) -> None:
        for attr in ("_client", "_direct_client"):
            client = getattr(self, attr)
            if client is not None:
                await client.aclose()
                setattr(self, attr, None)

    def _direct_usable(self) -> bool:
        return self._direct_client is not None and self._route != "direct"

    async def _try_direct(self, endpoint: str, headers: dict, body: dict,
                          started: float, req: ProbeRequest) -> ProbeResponse | None:
        """One bypass attempt after a transport failure; cached when it works."""
        if not self._direct_usable():
            return None
        if req.stream:
            resp = await self._chat_stream(endpoint, headers, body, started,
                                           client=self._direct_client, purpose=req.purpose)
        else:
            resp = await self._chat_once(endpoint, headers, body, started,
                                         client=self._direct_client)
        if resp.ok:
            # The proxy is unusable for this run; keep using the direct route
            # so the remaining probes do not each pay a failed attempt.
            self._route = "direct"
            resp.proxy_fallback = True
            resp.route = "direct"
        else:
            self._direct_retry_after = time.monotonic() + self._direct_retry_cooldown_s
        return resp

    def _should_try_direct(self, resp: "ProbeResponse") -> bool:
        """Whether a failed probe is worth one bypass attempt."""
        if not self._direct_usable():
            return False
        if resp.error_kind in ("network", "timeout"):
            # The proxy tunnel is broken (SSL/connect refused).
            return True
        if resp.error_kind == "http_error":
            # Gateway errors may come from the proxy rather than the relay, but
            # only pay the bypass when the last one was not also futile.
            return (resp.http_status in TRANSIENT_HTTP_STATUSES
                    and time.monotonic() >= self._direct_retry_after)
        return False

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

        resp = await self._send(endpoint, headers, body, started, req)
        # Egress proxy dead (SSL/connect refused) or answering gateway errors
        # while the relay is reachable: retry once without it, then stay direct
        # for the rest of the run.
        if not resp.ok and self._should_try_direct(resp):
            direct = await self._try_direct(endpoint, headers, body, started, req)
            if direct is not None and direct.ok:
                resp = direct
        resp.route = resp.route or self._route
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
    async def _send(self, endpoint: str, headers: dict, body: dict, started: float,
                    req: ProbeRequest,
                    client: httpx.AsyncClient | None = None) -> ProbeResponse:
        http = client
        if http is None:
            # After a successful bypass, stay on the direct route for good.
            http = (self._direct_client
                    if self._route == "direct" and self._direct_client is not None
                    else self._client)
        if req.stream:
            return await self._chat_stream(endpoint, headers, body, started,
                                           client=http, purpose=req.purpose)
        return await self._chat_once(endpoint, headers, body, started, client=http)

    async def _chat_once(self, endpoint: str, headers: dict, body: dict,
                         started: float,
                         client: httpx.AsyncClient | None = None) -> ProbeResponse:
        http = client or self._client
        assert http is not None
        try:
            r = await http.post(endpoint, headers=headers, json=body)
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
                           started: float,
                           client: httpx.AsyncClient | None = None, *,
                           purpose: str = "") -> ProbeResponse:
        http = client or self._client
        assert http is not None
        # Some relays buffer the generated single-file HTML into one event.
        # Only this generation probe needs more room than ordinary SSE probes.
        event_bytes = (_PELICAN_STREAM_EVENT_BYTES if purpose == "pelican:generate"
                       else _STREAM_EVENT_BYTES)
        resp = ProbeResponse(ok=True)
        text_parts: list[str] = []
        reasoning_parts: list[str] = []
        usage: Usage | None = None
        finish_reason = None
        logprobs: list[dict[str, Any]] = []
        chunks = 0
        ttft: int | None = None
        buf_bytes = 0
        try:
            async with http.stream(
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
                resp.stream_done = False
                resp.stream_complete = False
                async for payload, size in _sse_payloads(
                    r.aiter_lines(), resp, max_event_bytes=event_bytes,
                ):
                    buf_bytes += size
                    if payload is None:
                        continue
                    if payload == "[DONE]":
                        resp.stream_done = True
                        resp.stream_complete = True
                        break
                    try:
                        obj = json.loads(payload)
                    except (ValueError, RecursionError):
                        resp.stream_parse_errors += 1
                        continue
                    if not isinstance(obj, dict):
                        resp.stream_parse_errors += 1
                        continue
                    chunks += 1
                    _retain_stream_frame(resp, obj)
                    if obj.get("type") == "message_stop":
                        resp.stream_complete = True
                    try:
                        if ttft is None and _chunk_has_text(obj):
                            ttft = int((time.perf_counter() - started) * 1000)
                        _accumulate_chunk(obj, text_parts, reasoning_parts, logprobs)
                        maybe_usage = _chunk_usage(obj, previous=usage)
                        if maybe_usage is not None:
                            maybe_usage.raw = _stream_usage_evidence(maybe_usage.raw)
                            usage = maybe_usage
                        fr = _chunk_finish(obj)
                        if fr:
                            finish_reason = fr
                    except (TypeError, ValueError, AttributeError, IndexError):
                        # Keep raw field types for provider checks even when a
                        # malformed chunk cannot populate the normalized model.
                        resp.stream_parse_errors += 1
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
        resp.raw_response = {"_stream_buffer_bytes": buf_bytes}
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
            "payload": {**resp.request, **({"stream_evidence": {
                "done": resp.stream_done,
                "complete": resp.stream_complete,
                "frames": resp.stream_frames,
                "truncated": resp.stream_evidence_truncated,
                "payload_omitted": resp.stream_payload_omitted,
                "parse_errors": resp.stream_parse_errors,
            }} if req.stream else {})},
            "response_excerpt": (resp.text or resp.error or "")[:2000],
        }


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------
_SENSITIVE_HEADERS = {"authorization", "x-api-key", "api-key", "cookie"}

# Evidence is deliberately not a wire transcript. Keep a prefix for identity /
# logprobs and a rolling tail for final usage; completion flags never roll out.
_STREAM_FRAME_LIMIT = 64
_STREAM_PREFIX_FRAMES = 16
_STREAM_FRAME_BYTES = 4096
_STREAM_EVENT_BYTES = 256 * 1024
# Includes JSON framing/escaping; saved artifact text is still capped at 1 MiB.
_PELICAN_STREAM_EVENT_BYTES = 2 * 1024 * 1024
_STREAM_EVENT_LINES = 1024
_STREAM_USAGE_KEYS = frozenset({
    "prompt_tokens", "completion_tokens", "total_tokens", "input_tokens", "output_tokens",
    "prompt_cache_hit_tokens", "prompt_cache_miss_tokens", "cache_creation_input_tokens",
    "cache_read_input_tokens", "cached_tokens", "reasoning_tokens",
    "audio_tokens", "accepted_prediction_tokens", "rejected_prediction_tokens",
    "ephemeral_5m_input_tokens", "ephemeral_1h_input_tokens",
})
_STREAM_USAGE_DETAILS = frozenset({
    "prompt_tokens_details", "completion_tokens_details", "cache_creation",
})


async def _sse_payloads(lines: AsyncIterator[str], resp: ProbeResponse, *,
                        max_event_bytes: int | None = None,
                        ) -> AsyncIterator[tuple[str | None, int]]:
    """Join SSE data lines at event boundaries, with bounded pending data.

    HTTPX owns line decoding (including CRLF). The limit applies after a line
    has been decoded, not to HTTPX's internal buffer for a single long line.
    The ordinary 256 KiB limit is unchanged unless explicitly overridden;
    even an override cannot exceed the bounded Pelican allowance.
    """
    event_limit = (_STREAM_EVENT_BYTES if max_event_bytes is None
                   else max(1, min(_PELICAN_STREAM_EVENT_BYTES, max_event_bytes)))
    parts: list[str] = []
    size = 0
    omitted = False
    async for line in lines:
        yield None, len(line.encode("utf-8")) + 1
        if not line:
            if parts and not omitted:
                yield "\n".join(parts).strip(), 0
            parts, size, omitted = [], 0, False
        elif line.startswith("data:") and not omitted:
            data = line[5:]
            if data.startswith(" "):
                data = data[1:]
            size += len(data.encode("utf-8")) + 1
            if size > event_limit or len(parts) >= _STREAM_EVENT_LINES:
                resp.stream_evidence_truncated = True
                resp.stream_payload_omitted = True
                parts = []
                omitted = True
            else:
                parts.append(data)
    if parts and not omitted:
        yield "\n".join(parts).strip(), 0


def _stream_scalar(value: Any) -> Any:
    # Retain JSON scalar types, but never arbitrary strings, nested payloads,
    # nonfinite floats, or giant integers. Invalid billing types stay invalid.
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int) and value.bit_length() <= 63:
        return value
    if isinstance(value, float) and math.isfinite(value):
        return value
    if isinstance(value, dict):
        return {}
    if isinstance(value, list):
        return []
    return "<redacted>"


def _stream_usage_evidence(raw: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key in _STREAM_USAGE_KEYS:
        if key in raw:
            out[key] = _stream_scalar(raw[key])
    for key in _STREAM_USAGE_DETAILS:
        if key in raw:
            detail = raw[key]
            out[key] = ({name: _stream_scalar(detail[name])
                         for name in _STREAM_USAGE_KEYS if name in detail}
                        if isinstance(detail, dict) else _stream_scalar(detail))
    if any(key not in _STREAM_USAGE_KEYS | _STREAM_USAGE_DETAILS for key in raw):
        out["_other_fields"] = True
    return out


def _retain_stream_frame(resp: ProbeResponse, obj: dict[str, Any]) -> None:
    # Fixed allowlist prevents credentials, text/reasoning, tool arguments,
    # URLs, images, or attacker-controlled field names entering this evidence.
    frame: dict[str, Any] = {}
    first_key = next(iter(obj), "")
    frame["_first_key"] = first_key if first_key in {
        "id", "object", "created", "model", "choices", "usage", "type",
        "system_fingerprint",
    } else "<other>"
    if "usage" in obj:
        frame["usage"] = (_stream_usage_evidence(obj["usage"])
                          if isinstance(obj["usage"], dict) else _stream_scalar(obj["usage"]))
    if "system_fingerprint" in obj:
        fp = obj["system_fingerprint"]
        frame["system_fingerprint"] = (fp if isinstance(fp, str) and
                                       re.fullmatch(r"[0-9a-f]{32}", fp) else _stream_scalar(fp))
    if "choices" in obj:
        choices = obj["choices"]
        frame["choices"] = []
        if isinstance(choices, list):
            if len(choices) > 4:
                resp.stream_evidence_truncated = True
            for choice in choices[:4]:
                if not isinstance(choice, dict):
                    continue
                projected: dict[str, Any] = {}
                if "logprobs" in choice:
                    projected["logprobs"] = None if choice["logprobs"] is None else {}
                if "finish_reason" in choice:
                    reason = choice["finish_reason"]
                    projected["finish_reason"] = (reason if isinstance(reason, str) and reason in {
                        "stop", "length", "tool_calls", "content_filter", "function_call",
                    } else _stream_scalar(reason))
                frame["choices"].append(projected)
    etype = obj.get("type")
    if isinstance(etype, str) and etype in {
        "message_start", "message_delta", "message_stop", "content_block_start",
        "content_block_delta", "content_block_stop", "ping", "error",
    }:
        frame["type"] = etype
    message = obj.get("message")
    if etype == "message_start" and isinstance(message, dict) and isinstance(message.get("usage"), dict):
        frame["message"] = {"usage": _stream_usage_evidence(message["usage"])}
    if len(json.dumps(frame, ensure_ascii=False).encode("utf-8")) > _STREAM_FRAME_BYTES:
        frame = {"_first_key": frame["_first_key"], "_omitted": True}
        resp.stream_evidence_truncated = True
    if len(resp.stream_frames) == _STREAM_FRAME_LIMIT:
        del resp.stream_frames[_STREAM_PREFIX_FRAMES]
        resp.stream_evidence_truncated = True
    resp.stream_frames.append(frame)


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
    if cache_read is None and cached is None:
        # DeepSeek reports cache reads at the top level. Preserve the existing
        # OpenAI/Anthropic fields (including explicit zero) when aliases disagree.
        # A miss is not a cache write, and absent/invalid hits stay unknown.
        cache_read = token_count(u.get("prompt_cache_hit_tokens"))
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


def _chunk_usage(obj: dict[str, Any], previous: Usage | None = None) -> Usage | None:
    # Anthropic message_delta counters are cumulative and usually contain only
    # output_tokens. Handle these event types before generic top-level usage,
    # retaining input/cache observations from message_start without summing
    # repeated cumulative output counts.
    etype = obj.get("type")
    if etype in {"message_start", "message_delta"}:
        source = obj.get("message") if etype == "message_start" else obj
        update = source.get("usage") if isinstance(source, dict) else None
        if not isinstance(update, dict):
            return None
        raw = {**(previous.raw if previous is not None else {}), **update}
        prompt = token_count(raw.get("input_tokens"))
        completion = token_count(raw.get("output_tokens"))
        creation = token_count(raw.get("cache_creation_input_tokens"))
        read = token_count(raw.get("cache_read_input_tokens"))
        # Unlike OpenAI prompt_tokens, Anthropic input_tokens excludes cache.
        # Sum observed counters for budget accounting; absent counters remain
        # None rather than being fabricated as zero in the normalized usage.
        total = None
        if prompt is not None and completion is not None:
            total = prompt + completion
            total += sum(value for value in (creation, read) if value is not None)
        return Usage(
            prompt_tokens=prompt, completion_tokens=completion, total_tokens=total,
            cached_tokens=read, cache_creation_tokens=creation, cache_read_tokens=read,
            raw=raw,
        )
    if isinstance(obj.get("usage"), dict):
        return _usage_from_openai(obj["usage"])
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
