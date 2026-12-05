"""Check framework: context, budget, base class and registry."""
from __future__ import annotations

import asyncio
import json
import random
import time
import uuid
from typing import Any, ClassVar

from ..config import Config
from ..models import (
    CheckResult,
    CheckStatus,
    Finding,
    ProbeRequest,
    ProbeResponse,
    Severity,
    TargetSpec,
)
from ..probes.client import ProbeClient
from ..store import Store


class Budget:
    """Hard cap on requests/tokens so a run can never explode in cost.

    Accounting contract: every upstream call *reserves* exactly one request
    slot (``reserve_request``) and later adds the tokens it actually used
    (``add_tokens``).  ``spend`` remains as a convenience for callers that
    have both numbers at once.
    """

    def __init__(self, max_requests: int, max_tokens: int):
        self.max_requests = max_requests
        self.max_tokens = max_tokens
        self.used_requests = 0
        self.used_tokens = 0
        self.exhausted = False

    def can_spend(self, est_tokens: int = 0) -> bool:
        if self.exhausted:
            return False
        if self.used_requests + 1 > self.max_requests:
            self.exhausted = True
            return False
        if self.used_tokens + est_tokens > self.max_tokens:
            self.exhausted = True
            return False
        return True

    def reserve_request(self) -> None:
        """Count one request slot (call once per upstream call)."""
        self.used_requests += 1

    def add_tokens(self, tokens: int) -> None:
        self.used_tokens += max(0, tokens)

    def spend(self, tokens: int = 0, requests: int = 1) -> None:
        self.used_requests += max(0, requests)
        self.used_tokens += max(0, tokens)


class CheckContext:
    """Everything a check needs; also the only place upstream calls happen."""

    def __init__(
        self,
        spec: TargetSpec,
        client: ProbeClient,
        cfg: Config,
        store: Store,
        run_id: int | None = None,
        instance: dict[str, Any] | None = None,
        budget: Budget | None = None,
        seed: int | None = None,
        extra: dict[str, Any] | None = None,
    ):
        self.spec = spec
        self.client = client
        self.cfg = cfg
        self.store = store
        self.run_id = run_id
        self.instance = instance or {}
        self.budget = budget or Budget(10_000, 10_000_000)
        self.rng = random.Random(seed if seed is not None else 0xC0FFEE)
        self.extra = extra or {}
        self.used_requests = 0
        self.used_tokens = 0
        self.probe_count = 0
        self._lock = asyncio.Lock()

    # -- config access ---------------------------------------------------
    def threshold(self, key: str, default: Any = None) -> Any:
        return self.cfg.get("thresholds", key, default=default)

    def check_cfg(self, check_id: str) -> dict[str, Any]:
        value = self.cfg.get("checks", check_id, default={})
        return value if isinstance(value, dict) else {}

    # -- upstream call ---------------------------------------------------
    async def chat(self, req: ProbeRequest, est_tokens: int = 0) -> ProbeResponse:
        async with self._lock:
            if not self.budget.can_spend(est_tokens):
                return ProbeResponse(ok=False, error="budget exhausted",
                                     error_kind="budget")
            self.budget.reserve_request()
        if not req.model:
            req = req.model_copy(update={"model": self.spec.model})
        if req.protocol is None:
            req = req.model_copy(update={"protocol": self.spec.protocol})
        resp = await self.client.chat(req, recorder=self._recorder)
        tokens = 0
        if resp.usage:
            tokens = int(resp.usage.total_tokens or 0) or int(
                (resp.usage.prompt_tokens or 0) + (resp.usage.completion_tokens or 0)
            )
        async with self._lock:
            self.budget.add_tokens(tokens)
            self.used_requests += 1
            self.used_tokens += tokens
            self.probe_count += 1
        return resp

    def _recorder(self, payload: dict[str, Any]) -> None:
        if self.store is None:
            return
        payload = dict(payload)
        payload["run_id"] = self.run_id
        payload["target_id"] = self.spec.id
        payload["probe_id"] = uuid.uuid4().hex[:12]
        try:
            self.store.add_probe_record(**payload)
        except Exception:
            pass

    # -- helpers ---------------------------------------------------------
    def new_canary(self, prefix: str = "CG") -> str:
        return f"{prefix}_{uuid.uuid4().hex[:16].upper()}"

    def random_seed(self) -> int:
        return self.rng.randint(1, 2**31 - 1)


class Check:
    """Base class for all checks."""

    check_id: ClassVar[str] = "base"
    title: ClassVar[str] = "Base"
    category: ClassVar[str] = "general"
    description: ClassVar[str] = ""
    # default suite membership
    default_suite: ClassVar[bool] = True

    async def run(self, ctx: CheckContext) -> CheckResult:  # pragma: no cover
        raise NotImplementedError

    # -- result helpers --------------------------------------------------
    def result(
        self,
        status: CheckStatus,
        score: float | None,
        confidence: float,
        summary: str,
        metrics: dict[str, Any] | None = None,
        findings: list[Finding] | None = None,
        started: float | None = None,
        ctx: CheckContext | None = None,
        error: str | None = None,
    ) -> CheckResult:
        duration = int((time.perf_counter() - started) * 1000) if started else 0
        return CheckResult(
            check_id=self.check_id,
            title=self.title,
            status=status,
            score=score,
            confidence=max(0.0, min(1.0, confidence)),
            summary=summary,
            metrics=metrics or {},
            findings=findings or [],
            duration_ms=duration,
            requests_used=ctx.used_requests if ctx else 0,
            tokens_used=ctx.used_tokens if ctx else 0,
            error=error,
        )

    @staticmethod
    def finding(check_id: str, severity: Severity, category: str, title: str,
                detail: str = "", evidence: dict[str, Any] | None = None,
                weight: float = 1.0) -> Finding:
        return Finding(
            check_id=check_id, severity=severity, category=category, title=title,
            detail=detail, evidence=evidence or {}, weight=weight,
        )


REGISTRY: dict[str, type[Check]] = {}


def register(cls: type[Check]) -> type[Check]:
    REGISTRY[cls.check_id] = cls
    return cls


def get_check(check_id: str) -> type[Check] | None:
    return REGISTRY.get(check_id)


def all_checks() -> list[type[Check]]:
    return list(REGISTRY.values())


def default_suite() -> list[str]:
    return [c.check_id for c in all_checks() if c.default_suite]


def dumps(obj: Any, limit: int = 4000) -> str:
    try:
        text = json.dumps(obj, ensure_ascii=False, default=str)
    except Exception:
        text = str(obj)
    return text[:limit]
