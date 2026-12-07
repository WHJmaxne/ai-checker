"""Check framework: context, budget, base class and registry."""
from __future__ import annotations

import asyncio
import json
import random
import time
import uuid
from typing import Any, Awaitable, Callable, ClassVar

from ..config import Config
from ..models import (
    ChatMessage,
    CheckResult,
    CheckStatus,
    Finding,
    ProbeRequest,
    ProbeResponse,
    Severity,
    TargetSpec,
)
from ..probes.client import (
    ProbeClient,
    describe_failure,
    is_auth_failure,
    is_transient_failure,
    retry_after_seconds,
)
from ..store import Store


class UpstreamHealth:
    """Run-wide view of whether the upstream is answering at all.

    A relay that is entirely down (5xx / timeouts) or rejecting credentials
    makes every check report "insufficient evidence" while still burning the
    whole request budget. Once the pattern is unambiguous this tracker trips,
    and the runner stops early with an explicit reason instead of collecting
    minutes of identical failures.

    The streak moves once per *probe*, not once per wire attempt: one probe
    that retried three times counts as one failure, so a short relay hiccup
    cannot burn the watchdog budget by itself. Tripping the tracker is not
    final either — ``try_recover`` sends bounded canary probes and clears the
    abort when the upstream answers again, which keeps a transient gateway
    blip from ending a run as "未执行".
    """

    # One recovery trip is capped so a dead relay cannot stall a run for
    # minutes of canaries; further trips are bounded by ``max_recoveries``.
    RECOVERY_WAIT_CAP_S = 60.0

    def __init__(self, abort_after: int = 6, auth_abort_after: int = 3,
                 recovery_attempts: int = 2, recovery_wait_s: float = 5.0,
                 max_recoveries: int = 3):
        self.abort_after = max(2, int(abort_after))
        self.auth_abort_after = max(2, int(auth_abort_after))
        self.recovery_attempts = max(0, int(recovery_attempts))
        self.recovery_wait_s = max(0.0, float(recovery_wait_s))
        self.max_recoveries = max(0, int(max_recoveries))
        self.abort_reason: str | None = None
        # Rejected credentials never heal by waiting: no canary is attempted.
        self.abort_is_auth = False
        self.probe_total = 0
        self.success_total = 0
        self.failure_total = 0
        self.consecutive_failures = 0
        self.consecutive_auth_failures = 0
        self.last_failure = ""
        # Set when a dead egress proxy was bypassed by a direct connection.
        self.proxy_fallback_used = False
        self.recovery_canaries = 0
        self.recovered_total = 0
        # Bumped whenever a probe is actually refused because the abort stands;
        # a trip that only ends a run's last probe must not mark it incomplete.
        self.abort_effects = 0
        self.max_recovery_canaries = max(1, self.recovery_attempts) * (self.max_recoveries + 1)
        self._recovery_in_progress = False
        # After a trip's canaries all fail, further probes are refused without
        # new canaries until this moment: recovery stays a bounded expense.
        self._recovery_cooldown_until = 0.0

    @property
    def aborted(self) -> bool:
        return self.abort_reason is not None

    def observe(self, resp: ProbeResponse, *, final: bool = True) -> None:
        """Feed one probe outcome; sets abort_reason once the cause is systemic.

        ``final=False`` marks an intermediate attempt of a probe that is about
        to be retried: it only refreshes the last-failure text. The streak and
        the counters move once, when the probe is really over.
        """
        if getattr(resp, "proxy_fallback", False):
            self.proxy_fallback_used = True
        if resp.error_kind == "budget":
            # Nothing left the machine; this is not an upstream verdict.
            return
        if not final:
            if not resp.ok:
                self.last_failure = describe_failure(resp)
            return
        self.probe_total += 1
        if resp.ok:
            self.success_total += 1
            self.consecutive_failures = 0
            self.consecutive_auth_failures = 0
            return
        if is_auth_failure(resp):
            self.consecutive_auth_failures += 1
            self.consecutive_failures += 1
        elif is_transient_failure(resp):
            self.consecutive_failures += 1
        else:
            # A 4xx verdict answers a specific probe; the upstream is alive.
            self.consecutive_failures = 0
            self.consecutive_auth_failures = 0
            return
        self.failure_total += 1
        self.last_failure = describe_failure(resp)
        if self.aborted:
            return
        if self.consecutive_auth_failures >= self.auth_abort_after:
            self.abort_is_auth = True
            self.abort_reason = (
                f"上游连续 {self.consecutive_auth_failures} 次拒绝凭据"
                f"（{self.last_failure}）；请检查 Key、分组或额度后重试。"
            )
        elif self.consecutive_failures >= self.abort_after:
            self.abort_reason = (
                f"上游连续 {self.consecutive_failures} 次不可用"
                f"（{self.last_failure}）；本次检测提前终止，未完成项不代表通过。"
            )

    # -- recovery --------------------------------------------------------
    def _recovery_eligible(self) -> bool:
        return (self.aborted and not self.abort_is_auth
                and self.recovery_attempts > 0
                and self.recovered_total < self.max_recoveries
                and self.recovery_canaries < self.max_recovery_canaries)

    async def try_recover(self, probe: Callable[[], Awaitable[ProbeResponse]]) -> bool:
        """Send bounded canaries after a trip; True once the upstream answers.

        Returns False while the streak stands, so callers keep reporting the
        original abort. A successful canary clears the abort so the run (and
        the check that was interrupted) continues instead of reporting the
        remaining probes as "未执行".
        """
        if not self.aborted:
            return True
        if not self._recovery_eligible():
            return False
        if self._recovery_in_progress:
            # Another probe already asked for recovery: wait for its verdict
            # instead of spending a second canary.
            cap = self._recovery_wait_cap()
            deadline = time.monotonic() + cap
            while self._recovery_in_progress and time.monotonic() < deadline:
                await asyncio.sleep(0.1)
            return not self.aborted
        if time.monotonic() < self._recovery_cooldown_until:
            return False
        self._recovery_in_progress = True
        try:
            attempt = 0
            while attempt < self.recovery_attempts:
                wait = min(self.RECOVERY_WAIT_CAP_S,
                           self.recovery_wait_s * (2 ** attempt))
                attempt += 1
                if wait > 0:
                    await asyncio.sleep(wait)
                self.recovery_canaries += 1
                resp = await probe()
                if resp.ok:
                    self.abort_reason = None
                    self.abort_is_auth = False
                    self.consecutive_failures = 0
                    self.consecutive_auth_failures = 0
                    self.recovered_total += 1
                    self._recovery_cooldown_until = 0.0
                    return True
                if resp.error_kind == "budget":
                    break
                self.last_failure = describe_failure(resp)
            # Every canary failed: refuse further probes without new canaries
            # until the cooldown elapses.
            self._recovery_cooldown_until = time.monotonic() + self._recovery_park_s()
        finally:
            self._recovery_in_progress = False
        return False

    def _recovery_park_s(self) -> float:
        """How long to stop probing after a whole canary round failed."""
        window = sum(min(self.RECOVERY_WAIT_CAP_S, self.recovery_wait_s * (2 ** i))
                     for i in range(max(0, self.recovery_attempts)))
        return max(30.0, min(self.RECOVERY_WAIT_CAP_S, window * 2))

    def _recovery_wait_cap(self) -> float:
        total = sum(min(self.RECOVERY_WAIT_CAP_S, self.recovery_wait_s * (2 ** i))
                    for i in range(max(0, self.recovery_attempts)))
        return max(30.0, total + 30.0)

    def mark_abort_effect(self) -> None:
        """Record that a probe was refused because the abort was standing."""
        self.abort_effects += 1

    def snapshot(self) -> dict[str, Any]:
        return {
            "probes": self.probe_total,
            "ok": self.success_total,
            "failed": self.failure_total,
            "last_failure": self.last_failure,
            "aborted": self.aborted,
            "abort_reason": self.abort_reason,
            "proxy_fallback_used": self.proxy_fallback_used,
            "recovery_canaries": self.recovery_canaries,
            "recovered": self.recovered_total,
            "abort_effects": self.abort_effects,
        }


class Budget:
    """Hard cap on requests/tokens, including concurrent in-flight estimates.

    Each upstream call reserves one request slot and its estimated token cost
    before leaving the context lock. The reservation is replaced with reported
    token usage on response; actual usage over the cap marks the run exhausted.
    """

    def __init__(self, max_requests: int, max_tokens: int):
        self.max_requests = max_requests
        self.max_tokens = max_tokens
        self.used_requests = 0
        self.used_tokens = 0
        self.reserved_tokens = 0
        self.exhausted = False

    def can_spend(self, est_tokens: int = 0) -> bool:
        estimate = max(0, int(est_tokens))
        if self.exhausted:
            return False
        if self.used_requests + 1 > self.max_requests:
            self.exhausted = True
            return False
        if self.used_tokens + self.reserved_tokens + estimate > self.max_tokens:
            self.exhausted = True
            return False
        return True

    def reserve_request(self, est_tokens: int = 0) -> None:
        """Reserve one request and its estimated token cost."""
        self.used_requests += 1
        self.reserved_tokens += max(0, int(est_tokens))

    def release_reservation(self, est_tokens: int = 0) -> None:
        self.reserved_tokens = max(0, self.reserved_tokens - max(0, int(est_tokens)))

    def settle_request(self, est_tokens: int, tokens: int) -> None:
        """Replace one in-flight estimate with the upstream's actual usage."""
        self.release_reservation(est_tokens)
        self.used_tokens += max(0, int(tokens))
        if self.used_tokens + self.reserved_tokens > self.max_tokens:
            self.exhausted = True

    def add_tokens(self, tokens: int) -> None:
        self.used_tokens += max(0, tokens)
        if self.used_tokens + self.reserved_tokens > self.max_tokens:
            self.exhausted = True

    def spend(self, tokens: int = 0, requests: int = 1) -> None:
        self.used_requests += max(0, requests)
        self.add_tokens(tokens)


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
        health: UpstreamHealth | None = None,
    ):
        self.spec = spec
        self.client = client
        self.cfg = cfg
        self.store = store
        self.run_id = run_id
        self.instance = instance or {}
        self.budget = budget or Budget(10_000, 10_000_000)
        self.rng = random.Random(seed if seed is not None else random.SystemRandom().getrandbits(128))
        self.extra = extra or {}
        self.health = health or UpstreamHealth()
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
    def _retry_attempts(self, req: ProbeRequest) -> int:
        """Total attempts for one probe: 1 + engine.retries (per-request override wins)."""
        if req.extra.get("no_retry"):
            return 1
        raw = req.extra.get("retries")
        if raw is None:
            raw = self.cfg.get("engine", "retries", default=1)
        try:
            retries = int(raw)
        except (TypeError, ValueError):
            retries = 1
        return max(1, min(5, retries + 1))

    async def chat(self, req: ProbeRequest, est_tokens: int = 0) -> ProbeResponse:
        """One probe, retried on transient failures, then observed by run health."""
        if self.health.aborted:
            if not await self._try_recover_upstream():
                self.health.mark_abort_effect()
                return ProbeResponse(ok=False, error=self.health.abort_reason,
                                     error_kind="upstream_unavailable")
        attempts = self._retry_attempts(req)
        backoff = float(self.cfg.get("engine", "retry_backoff_s", default=1.5) or 0)
        resp = ProbeResponse(ok=False)
        for attempt in range(1, attempts + 1):
            resp = await self._chat_attempt(req, est_tokens)
            last_attempt = attempt >= attempts
            # Watchdog counters move per probe, not per wire attempt: a probe
            # that retried three times is one failure, not three.
            final = last_attempt or not is_transient_failure(resp) or self.budget.exhausted
            self.health.observe(resp, final=final)
            if (last_attempt or self.budget.exhausted
                    or not is_transient_failure(resp)):
                resp.attempts = attempt
                return resp
            wait = retry_after_seconds(resp)
            if wait is None:
                wait = min(12.0, backoff * (2 ** (attempt - 1)))
            if wait > 0:
                await asyncio.sleep(wait)
        resp.attempts = attempts
        return resp

    async def _try_recover_upstream(self) -> bool:
        """Ask the health tracker to re-test the upstream with a small canary.

        A trip is usually a gateway blip (proxy/edge 502) that clears within
        seconds. Without this, every later probe short-circuits to
        ``upstream_unavailable`` and the whole run ends as "未执行".
        """
        if not self.health.aborted:
            return True

        async def probe() -> ProbeResponse:
            return await self._chat_attempt(
                self._recovery_request(), est_tokens=1, count_probe=False)

        return await self.health.try_recover(probe)

    def _recovery_request(self) -> ProbeRequest:
        return ProbeRequest(
            model=self.spec.model,
            messages=[ChatMessage(role="user", content="ping")],
            max_tokens=1, temperature=0.0, protocol=self.spec.protocol,
            purpose="health:recovery", extra={"no_retry": True},
        )

    async def _chat_attempt(self, req: ProbeRequest, est_tokens: int = 0,
                            count_probe: bool = True) -> ProbeResponse:
        estimate = max(0, int(est_tokens))
        async with self._lock:
            if not self.budget.can_spend(estimate):
                return ProbeResponse(ok=False, error="budget exhausted",
                                     error_kind="budget")
            self.budget.reserve_request(estimate)
            # Account at reservation time so failed/timeout calls still consume
            # one request slot and are reflected in this check's report.
            if count_probe:
                self.used_requests += 1
                self.probe_count += 1
        try:
            if not req.model:
                req = req.model_copy(update={"model": self.spec.model})
            if req.protocol is None:
                req = req.model_copy(update={"protocol": self.spec.protocol})
            resp = await self.client.chat(req, recorder=self._recorder)
        except BaseException:
            async with self._lock:
                self.budget.release_reservation(estimate)
            raise
        tokens = 0
        if resp.usage:
            tokens = int(resp.usage.total_tokens or 0) or int(
                (resp.usage.prompt_tokens or 0) + (resp.usage.completion_tokens or 0)
            )
        async with self._lock:
            self.budget.settle_request(estimate, tokens)
            if count_probe:
                self.used_tokens += tokens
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
    def probe_mark(self) -> tuple[int, int]:
        """(probes, successes) snapshot: separates 'no evidence' from 'no answer'."""
        return (self.health.probe_total, self.health.success_total)

    def no_evidence_reason(self, mark: tuple[int, int]) -> str | None:
        """Set when every probe since `mark` failed at the transport level.

        A check that never received a usable response must report the upstream
        failure (ERROR) instead of "insufficient evidence": the evidence never
        had a chance to exist, and the two are different outcomes for the user.
        """
        probes = self.health.probe_total - mark[0]
        successes = self.health.success_total - mark[1]
        if probes <= 0 or successes > 0:
            return None
        if self.health.aborted:
            return self.health.abort_reason
        if self.health.last_failure:
            return f"{probes} 次请求全部失败（最近：{self.health.last_failure}）"
        return f"{probes} 次请求均未取得可用响应"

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
        # Legacy/extension checks often include weighted scores and confidence
        # percentages in summary text. Keep the status and factual metrics, but
        # make the human-facing conclusion direct and score-free.
        summary_text = str(summary or "").strip()
        score_terms = (
            "综合分", "总分", "得分", "分数", "评分", "风险分", "评级", "置信度",
            "通过率", "准确率", "overall score", "weighted score", "confidence",
            "accuracy", "pass rate", "risk grade",
        )
        if any(term in summary_text.lower() for term in score_terms):
            summary_text = {
                CheckStatus.PASS: "检查通过。",
                CheckStatus.WARN: "检查检测到差异。",
                CheckStatus.FAIL: "检查发现未通过项。",
                CheckStatus.ERROR: "检查未能完成。",
                CheckStatus.SKIPPED: "检查已跳过。",
                CheckStatus.INCONCLUSIVE: "结果不足以形成明确结论。",
            }[status]
        return CheckResult(
            check_id=self.check_id,
            title=self.title,
            status=status,
            score=score,
            confidence=max(0.0, min(1.0, confidence)),
            summary=summary_text,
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
# Suite entries that annotate a schedule instead of naming a check. panel_sync
# writes "panel_sync" into its managed schedule to claim ownership; the engine
# drops such entries so the run is not reported as failed/unknown.
SUITE_ANNOTATIONS = frozenset({"panel_sync"})
# Retired check IDs remain in old saved suites and reports, but are silently
# removed at execution/projection boundaries. An explicit suite that becomes
# empty stays empty; callers must not fall back to the current defaults.
RETIRED_CHECK_IDS = frozenset({"billing"})
# The focused default suite lives in engine.presets; this mirrors it for the
# registry-level default so CLI/engine callers agree on one list.
CHANSHUI_SUITE = (
    "fingerprint", "injection", "token_audit", "cache", "iq",
)
CORE_DEFAULT_SUITE = CHANSHUI_SUITE


def register(cls: type[Check]) -> type[Check]:
    if cls.check_id not in RETIRED_CHECK_IDS:
        REGISTRY[cls.check_id] = cls
    return cls


def get_check(check_id: str) -> type[Check] | None:
    return None if check_id in RETIRED_CHECK_IDS else REGISTRY.get(check_id)


def all_checks() -> list[type[Check]]:
    return [cls for check_id, cls in REGISTRY.items() if check_id not in RETIRED_CHECK_IDS]


def default_suite() -> list[str]:
    """The stable lightweight default, independent of extension registrations."""
    return [check_id for check_id in CORE_DEFAULT_SUITE
            if check_id in REGISTRY and REGISTRY[check_id].default_suite]


def dumps(obj: Any, limit: int = 4000) -> str:
    try:
        text = json.dumps(obj, ensure_ascii=False, default=str)
    except Exception:
        text = str(obj)
    return text[:limit]
