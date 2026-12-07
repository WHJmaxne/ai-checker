"""Core domain models shared by engine, adapters and web API."""
from __future__ import annotations

import enum
import time
import uuid
from typing import Any, Literal

from pydantic import BaseModel, Field


# --------------------------------------------------------------------------
# enums
# --------------------------------------------------------------------------
class PanelKind(str, enum.Enum):
    NEW_API = "new-api"
    SUB2API = "sub2api"
    ONE_API = "one-api"
    ONE_HUB = "one-hub"
    VELOERA = "veloera"
    DONE_HUB = "done-hub"
    GENERIC_OPENAI = "openai-compatible"
    GENERIC_ANTHROPIC = "anthropic-compatible"
    UNKNOWN = "unknown"


class CheckStatus(str, enum.Enum):
    PASS = "pass"
    WARN = "warn"
    FAIL = "fail"
    INCONCLUSIVE = "inconclusive"
    ERROR = "error"
    SKIPPED = "skipped"


class Severity(str, enum.Enum):
    INFO = "info"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class Protocol(str, enum.Enum):
    OPENAI_CHAT = "openai_chat"
    ANTHROPIC_MESSAGES = "anthropic_messages"


class RunStatus(str, enum.Enum):
    QUEUED = "queued"
    RUNNING = "running"
    DONE = "done"
    PARTIAL = "partial"
    FAILED = "failed"
    CANCELED = "canceled"


# --------------------------------------------------------------------------
# discovery
# --------------------------------------------------------------------------
class FingerprintEvidence(BaseModel):
    probe: str                      # "GET /api/status"
    status: int | None = None
    matched: bool = False
    detail: str = ""


class InstanceInfo(BaseModel):
    kind: PanelKind = PanelKind.UNKNOWN
    base_url: str
    title: str = ""
    version: str = ""
    source: str = "manual"          # manual | port-scan | db-file | compose | docker
    confidence: float = 0.0
    evidence: list[FingerprintEvidence] = Field(default_factory=list)
    meta: dict[str, Any] = Field(default_factory=dict)


class DiscoveredChannel(BaseModel):
    remote_id: str = ""
    name: str = ""
    kind: str = ""                  # provider type as reported by the panel
    models: list[str] = Field(default_factory=list)
    group_name: str = ""
    status: str = ""
    base_url: str = ""
    credential_masked: str = ""
    credential_ref: dict[str, Any] = Field(default_factory=dict)
    raw: dict[str, Any] = Field(default_factory=dict)


# --------------------------------------------------------------------------
# probing
# --------------------------------------------------------------------------
class ChatMessage(BaseModel):
    role: Literal["system", "user", "assistant"]
    content: str


class ProbeRequest(BaseModel):
    """One upstream call specification, protocol-agnostic."""
    model: str
    messages: list[ChatMessage]
    # None means "inherit the target's protocol" (ProbeClient resolves it).
    protocol: Protocol | None = None
    temperature: float | None = 0.0
    top_p: float | None = None
    max_tokens: int | None = 256
    stream: bool = False
    stop: list[str] | None = None
    seed: int | None = None
    logprobs: bool = False
    top_logprobs: int | None = None
    n: int = 1
    response_format_json: bool = False
    extra: dict[str, Any] = Field(default_factory=dict)
    purpose: str = ""               # which check issued this call
    tags: dict[str, Any] = Field(default_factory=dict)


class Usage(BaseModel):
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    total_tokens: int | None = None
    cached_tokens: int | None = None            # prompt_tokens_details.cached_tokens
    cache_creation_tokens: int | None = None    # anthropic cache_creation_input_tokens
    cache_read_tokens: int | None = None        # anthropic cache_read_input_tokens
    reasoning_tokens: int | None = None
    raw: dict[str, Any] = Field(default_factory=dict)


class ProbeResponse(BaseModel):
    ok: bool
    http_status: int | None = None
    error: str | None = None
    error_kind: str = ""            # http_error | timeout | network | parse | refusal
    text: str = ""
    reasoning_text: str = ""
    finish_reason: str | None = None
    usage: Usage | None = None
    logprobs: list[dict[str, Any]] | None = None
    latency_ms: int = 0
    ttft_ms: int | None = None
    stream_chunks: int = 0
    # Safe structural projections, not replayable wire bodies. ProbeClient keeps
    # at most 64 frames (first 16 + last 48), each <= 4096 UTF-8 JSON bytes.
    stream_frames: list[dict[str, Any]] = Field(default_factory=list)
    stream_evidence_truncated: bool = False
    # Actual SSE payload loss, unlike harmless bounded frame-log truncation.
    stream_payload_omitted: bool = False
    stream_parse_errors: int = 0
    attempts: int = 1               # upstream calls spent on this probe (>= 2 = retried)
    # Which egress route answered: "proxy" (environment proxy), "direct", or
    # "" while unset. proxy_fallback marks the run where a dead proxy was
    # bypassed after it rejected the tunnel.
    route: str = ""
    proxy_fallback: bool = False
    # None = unobserved/legacy/non-stream; False = observed without the marker.
    stream_done: bool | None = None          # literal SSE data: [DONE] only
    stream_complete: bool | None = None      # [DONE] or Anthropic message_stop
    request: dict[str, Any] = Field(default_factory=dict)
    raw_response: dict[str, Any] | None = None
    response_headers: dict[str, str] = Field(default_factory=dict)
    model_reported: str = ""
    channel_hint: str = ""          # x-channel / upstream headers when leaked
    probe_id: str = Field(default_factory=lambda: uuid.uuid4().hex[:12])


# --------------------------------------------------------------------------
# checks
# --------------------------------------------------------------------------
class Finding(BaseModel):
    check_id: str
    severity: Severity
    category: str                   # dilution | injection | billing | token | fingerprint ...
    title: str
    detail: str = ""
    evidence: dict[str, Any] = Field(default_factory=dict)
    weight: float = 1.0


class CheckResult(BaseModel):
    check_id: str
    title: str
    status: CheckStatus = CheckStatus.INCONCLUSIVE
    score: float | None = None      # 0..100, higher = healthier
    confidence: float = 0.0         # 0..1
    summary: str = ""
    metrics: dict[str, Any] = Field(default_factory=dict)
    findings: list[Finding] = Field(default_factory=list)
    duration_ms: int = 0
    requests_used: int = 0
    tokens_used: int = 0
    error: str | None = None


class RunSummary(BaseModel):
    run_id: int
    target_id: int
    status: RunStatus
    started_at: float = 0.0
    finished_at: float = 0.0
    overall_status: CheckStatus = CheckStatus.INCONCLUSIVE
    conclusion: str = ""
    coverage: dict[str, Any] = Field(default_factory=dict)
    checks: list[CheckResult] = Field(default_factory=list)
    requests_used: int = 0
    tokens_used: int = 0
    error: str | None = None
    # Did the upstream answer at all? Populated by the engine's health tracker so
    # an outage is not silently reported as "insufficient evidence".
    upstream_health: dict[str, Any] = Field(default_factory=dict)
    # Checks that cancelled themselves because their data source is absent
    # (e.g. billing with no panel logs). They are excluded from coverage and
    # from the result list; the reason is kept here for the report.
    cancelled_checks: list[dict[str, Any]] = Field(default_factory=list)


# --------------------------------------------------------------------------
# target spec (what we test)
# --------------------------------------------------------------------------
class TargetSpec(BaseModel):
    id: int | None = None
    instance_id: int | None = None
    channel_id: int | None = None
    name: str = ""
    protocol: Protocol = Protocol.OPENAI_CHAT
    base_url: str = ""
    api_key: str = ""
    model: str = ""
    headers: dict[str, str] = Field(default_factory=dict)
    # Declared expectations used for grading; auto-filled from model name when absent.
    declared_model: str = ""
    declared_family: str = ""       # openai | anthropic | google | xai | deepseek | qwen | ...
    declared_tier: str = ""         # frontier | large | mid | small
    enabled: bool = True
    extra: dict[str, Any] = Field(default_factory=dict)


def now_ts() -> float:
    return time.time()
