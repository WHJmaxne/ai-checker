"""Run orchestration: suite selection, check execution, aggregation."""
from __future__ import annotations

import asyncio
import threading
import time
import traceback
from typing import Any, Callable

from ..config import Config
from ..models import (
    CheckResult,
    CheckStatus,
    Protocol,
    RunStatus,
    RunSummary,
    Severity,
    TargetSpec,
)
from ..probes.client import ProbeClient
from ..store import Store

ProgressCb = Callable[[dict[str, Any]], None] | None


class Engine:
    def __init__(self, cfg: Config, store: Store):
        self.cfg = cfg
        self.store = store
        self.tasks: dict[int, asyncio.Task] = {}
        self.futures: dict[int, Any] = {}
        self.progress: dict[int, dict[str, Any]] = {}
        self._bg_loop: asyncio.AbstractEventLoop | None = None
        self._bg_thread: threading.Thread | None = None

    # ------------------------------------------------------------------
    def _ensure_bg_loop(self) -> asyncio.AbstractEventLoop:
        """A dedicated loop thread for runs started outside any event loop."""
        if self._bg_loop is None or self._bg_loop.is_closed():
            self._bg_loop = asyncio.new_event_loop()
            self._bg_thread = threading.Thread(
                target=self._bg_loop.run_forever, daemon=True,
                name="aichecker-engine")
            self._bg_thread.start()
        return self._bg_loop

    def shutdown(self) -> None:
        if self._bg_loop and not self._bg_loop.is_closed():
            self._bg_loop.call_soon_threadsafe(self._bg_loop.stop)

    # ------------------------------------------------------------------
    def start_run(self, target_id: int, suite: list[str] | None = None,
                  config_overrides: dict[str, Any] | None = None,
                  adapter_creds: dict[str, Any] | None = None) -> int:
        """Queue a run and return run_id immediately.

        Works both inside a running event loop (FastAPI / asyncio callers)
        and from plain synchronous code (CLI / tests), where a dedicated
        background loop thread is started on demand.
        """
        target = self.store.get_target(target_id)
        if not target:
            raise ValueError(f"target {target_id} not found")
        suite = suite or _default_suite(self.cfg)
        run_id = self.store.create_run(target_id, suite, {
            "overrides": config_overrides or {},
            "adapter": {"use": bool(adapter_creds), "keys": sorted((adapter_creds or {}).keys())},
        })
        coro = self._run(run_id, target, suite, config_overrides or {}, adapter_creds or {})
        self.progress[run_id] = {"status": "queued", "percent": 0.0, "current": ""}
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None
        if running_loop is not None:
            task = running_loop.create_task(coro)
            self.tasks[run_id] = task
            task.add_done_callback(lambda t: self.tasks.pop(run_id, None))
        else:
            loop = self._ensure_bg_loop()
            future = asyncio.run_coroutine_threadsafe(coro, loop)
            self.futures[run_id] = future
            future.add_done_callback(lambda f: self.futures.pop(run_id, None))
        return run_id

    async def run_and_wait(self, target_id: int, suite: list[str] | None = None,
                           config_overrides: dict[str, Any] | None = None,
                           adapter_creds: dict[str, Any] | None = None,
                           timeout_s: float = 1800.0,
                           poll_s: float = 0.4) -> int:
        """Start a run on the current loop and await its completion."""
        run_id = self.start_run(target_id, suite, config_overrides, adapter_creds)
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            run = self.store.get_run(run_id)
            if run and run.get("status") in ("done", "failed", "canceled"):
                return run_id
            await asyncio.sleep(poll_s)
        raise TimeoutError(f"run {run_id} did not finish within {timeout_s}s")

    def cancel(self, run_id: int) -> bool:
        task = self.tasks.get(run_id)
        if task and not task.done():
            task.cancel()
            return True
        future = self.futures.get(run_id)
        if future is not None and not future.done():
            future.cancel()
            return True
        return False

    def get_progress(self, run_id: int) -> dict[str, Any]:
        return self.progress.get(run_id, {})

    # ------------------------------------------------------------------
    async def _run(self, run_id: int, target: dict[str, Any], suite: list[str],
                   overrides: dict[str, Any], adapter_creds: dict[str, Any]) -> None:
        from .. import checks as checks_pkg
        from ..checks.base import Budget, CheckContext

        started = time.time()
        self.store.update_run(run_id, status="running", started_at=started)
        self._progress(run_id, 0.0, "初始化")

        spec = _spec_from_row(target)
        engine_cfg = self.cfg.section("engine")
        budget = Budget(
            max_requests=int(overrides.get("max_requests")
                             or engine_cfg.get("max_requests_per_run") or 400),
            max_tokens=int(overrides.get("max_tokens")
                           or engine_cfg.get("max_tokens_per_run") or 400_000),
        )

        instance = None
        adapter = None
        if target.get("instance_id"):
            instance = self.store.get_instance(int(target["instance_id"]))
        # The adapter is built whenever an instance is linked — credentials are
        # optional: the credential-free audit paths (panel SQLite `options`
        # table / `logs` with per-entry ratios, sub2api read-only PostgreSQL)
        # need no login at all.
        if instance:
            try:
                from ..adapters import adapter_for
                meta = instance.get("meta") if isinstance(instance.get("meta"), dict) else {}
                adapter = adapter_for(
                    instance.get("kind", "unknown"), instance["base_url"],
                    store=self.store, instance_id=instance["id"],
                    db_path=str(meta.get("db_path") or ""),
                    config_path=str(meta.get("config_path") or ""),
                    admin_key=str(adapter_creds.get("admin_key") or ""),
                    username=str(adapter_creds.get("username") or ""),
                    password=str(adapter_creds.get("password") or ""),
                    access_token=str(adapter_creds.get("access_token") or ""),
                )
                await adapter.__aenter__()
            except Exception:
                adapter = None

        results: list[CheckResult] = []
        error: str | None = None
        try:
            async with ProbeClient(
                spec,
                timeout_s=float(engine_cfg.get("request_timeout_s") or 120),
                stream_timeout_s=float(engine_cfg.get("stream_timeout_s") or 180),
                headers={"User-Agent": str(engine_cfg.get("user_agent") or
                                           "Mozilla/5.0 (compatible; API-Client/1.0)")},
            ) as client:
                total = max(1, len(suite))
                for idx, check_id in enumerate(suite):
                    check_cls = checks_pkg.get_check(check_id)
                    if check_cls is None:
                        continue
                    check = check_cls()
                    check_cfg = self.cfg.get("checks", check_id, default={}) or {}
                    if isinstance(check_cfg, dict) and check_cfg.get("enabled") is False:
                        continue
                    self._progress(run_id, idx / total,
                                   f"正在执行：{check.title}")
                    ctx = CheckContext(
                        spec=spec, client=client, cfg=self.cfg, store=self.store,
                        run_id=run_id, instance=instance, budget=budget,
                        extra={**(overrides.get("extra") or {}), "adapter": adapter},
                    )
                    check_started = time.perf_counter()
                    try:
                        timeout_s = float(overrides.get("check_timeout_s")
                                          or check_cfg.get("timeout_s") or 900)
                        result = await asyncio.wait_for(check.run(ctx), timeout=timeout_s)
                    except asyncio.TimeoutError:
                        result = check.result(
                            CheckStatus.ERROR, None, 0.0,
                            f"检查超时（>{check_cfg.get('timeout_s', 900)}s）",
                            {}, [], check_started, ctx, error="timeout")
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        result = check.result(
                            CheckStatus.ERROR, None, 0.0,
                            f"检查异常：{type(exc).__name__}: {exc}",
                            {"traceback": traceback.format_exc()[-2000:]},
                            [], check_started, ctx, error=str(exc))
                    results.append(result)
                    self._persist_result(run_id, target, instance, result)
                    self._progress(run_id, (idx + 1) / total,
                                   f"完成：{check.title} → {result.status.value}")
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
        finally:
            if adapter is not None:
                try:
                    await adapter.__aexit__(None, None, None)
                except Exception:
                    pass

        summary = _aggregate(run_id, results, self.cfg)
        summary.error = error
        finished = time.time()
        self.store.update_run(
            run_id, status="failed" if error and not results else "done",
            finished_at=finished, summary=summary.model_dump(mode="json"),
            requests_used=summary.requests_used, tokens_used=summary.tokens_used,
            progress=1.0, error=error)
        self._progress(run_id, 1.0, "完成")

    # ------------------------------------------------------------------
    def _persist_result(self, run_id: int, target: dict[str, Any],
                        instance: dict[str, Any] | None, result: CheckResult) -> None:
        metrics = dict(result.metrics or {})
        if result.error:
            metrics["_error"] = result.error
        self.store.add_result(
            run_id, result.check_id, result.title, result.status.value,
            result.score, result.confidence, result.summary, metrics,
            result.duration_ms, result.requests_used, result.tokens_used)
        for finding in result.findings:
            self.store.add_finding(
                run_id, target.get("id"),
                (instance or {}).get("id") or target.get("instance_id"),
                finding.check_id, finding.severity.value, finding.category,
                finding.title, finding.detail, finding.evidence)

    def _progress(self, run_id: int, percent: float, current: str) -> None:
        self.progress[run_id] = {"percent": round(percent, 4), "current": current,
                                 "at": time.time()}
        try:
            self.store.update_run(run_id, progress=percent)
        except Exception:
            pass


# --------------------------------------------------------------------------
def _default_suite(cfg: Config) -> list[str]:
    from .. import checks as checks_pkg
    suite = []
    for check_cls in checks_pkg.all_checks():
        check_cfg = cfg.get("checks", check_cls.check_id, default={}) or {}
        if isinstance(check_cfg, dict) and check_cfg.get("enabled") is False:
            continue
        if check_cls.default_suite:
            suite.append(check_cls.check_id)
    return suite


def _spec_from_row(row: dict[str, Any]) -> TargetSpec:
    protocol = Protocol.OPENAI_CHAT
    try:
        protocol = Protocol(row.get("protocol") or "openai_chat")
    except ValueError:
        pass
    return TargetSpec(
        id=row.get("id"),
        instance_id=row.get("instance_id"),
        channel_id=row.get("channel_id"),
        name=row.get("name") or "",
        protocol=protocol,
        base_url=row.get("base_url") or "",
        api_key=row.get("api_key") or "",
        model=row.get("model") or "",
        headers=row.get("headers") if isinstance(row.get("headers"), dict) else {},
        declared_model=row.get("declared_model") or "",
        declared_family=row.get("declared_family") or "",
        declared_tier=row.get("declared_tier") or "",
        enabled=bool(row.get("enabled", 1)),
        extra=row.get("extra") if isinstance(row.get("extra"), dict) else {},
    )


def _aggregate(run_id: int, results: list[CheckResult], cfg: Config) -> RunSummary:
    weights: dict[str, float] = {}
    for check_id in {r.check_id for r in results}:
        check_cfg = cfg.get("checks", check_id, default={}) or {}
        weights[check_id] = float(check_cfg.get("weight", 1.0)) if isinstance(check_cfg, dict) else 1.0

    determinate = [r for r in results if r.status in
                   (CheckStatus.PASS, CheckStatus.WARN, CheckStatus.FAIL)
                   and r.score is not None]
    total_weight = sum(weights.get(r.check_id, 1.0) for r in determinate)
    overall_score = None
    if total_weight > 0:
        overall_score = round(
            sum((r.score or 0) * weights.get(r.check_id, 1.0) for r in determinate)
            / total_weight, 2)

    fails = [r for r in results if r.status == CheckStatus.FAIL]
    warns = [r for r in results if r.status == CheckStatus.WARN]
    errors = [r for r in results if r.status == CheckStatus.ERROR]
    if fails:
        overall = CheckStatus.FAIL
    elif warns:
        overall = CheckStatus.WARN
    elif determinate:
        overall = CheckStatus.PASS
    elif errors:
        overall = CheckStatus.ERROR
    else:
        overall = CheckStatus.INCONCLUSIVE

    return RunSummary(
        run_id=run_id,
        target_id=0,
        status=RunStatus.DONE,
        overall_status=overall,
        overall_score=overall_score,
        checks=results,
        requests_used=sum(r.requests_used for r in results),
        tokens_used=sum(r.tokens_used for r in results),
    )


def risk_grade(overall: CheckStatus, score: float | None) -> str:
    if overall == CheckStatus.FAIL:
        return "D"
    if overall == CheckStatus.WARN:
        return "C" if (score or 0) < 70 else "B"
    if overall == CheckStatus.PASS:
        return "A" if (score or 0) >= 90 else "B"
    return "?"
