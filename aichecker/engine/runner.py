"""Run orchestration: suite selection, check execution, aggregation."""
from __future__ import annotations

import asyncio
import threading
import time
import traceback
import uuid
from typing import Any, Callable

from ..config import Config
from ..models import (
    ChatMessage,
    CheckResult,
    CheckStatus,
    Finding,
    Protocol,
    ProbeRequest,
    ProbeResponse,
    RunStatus,
    RunSummary,
    Severity,
    TargetSpec,
)
from ..checks.base import RETIRED_CHECK_IDS, SUITE_ANNOTATIONS
from ..probes.client import ProbeClient
from ..store import Store
from .presets import DEFAULT_MAX_REQUESTS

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
        self._start_lock = threading.Lock()

    def recover_interrupted_runs(self) -> int:
        """Mark queued/running rows left by a previous process as incomplete."""
        try:
            rows = self.store.list_runs(limit=100_000)
        except Exception:
            return 0
        recovered = 0
        for row in rows:
            if row.get("status") in (RunStatus.QUEUED.value, RunStatus.RUNNING.value):
                self._finalize_unfinished(
                    row, RunStatus.FAILED,
                    "服务重启时发现未结束的运行；已保留部分结果，结论不完整。",
                )
                recovered += 1
        return recovered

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

    async def shutdown(self) -> None:
        """Cancel tracked runs, persist their partial reports, and stop the worker loop."""
        current_loop = asyncio.get_running_loop()
        run_ids = set(self.tasks) | set(self.futures)
        current_tasks = [task for task in self.tasks.values()
                         if not task.done() and task.get_loop() is current_loop]
        for run_id in run_ids:
            self.cancel(run_id)
        if current_tasks:
            await asyncio.gather(*current_tasks, return_exceptions=True)

        # Cross-thread futures become canceled before their coroutine finishes;
        # wait for each persisted run state to become terminal before stopping
        # the worker loop.
        deadline = current_loop.time() + 5.0
        while current_loop.time() < deadline:
            active = [row for row in self.store.list_runs(limit=100_000)
                      if row.get("status") in (RunStatus.QUEUED.value,
                                                RunStatus.RUNNING.value)]
            if not active:
                break
            await asyncio.sleep(0.02)
        else:
            active = [row for row in self.store.list_runs(limit=100_000)
                      if row.get("status") in (RunStatus.QUEUED.value,
                                                RunStatus.RUNNING.value)]
            for row in active:
                self._finalize_unfinished(
                    row, RunStatus.CANCELED,
                    "引擎关闭时取消运行；已保留部分结果，结论不完整。",
                )

        worker_loop, worker_thread = self._bg_loop, self._bg_thread
        if worker_loop and not worker_loop.is_closed():
            if worker_loop is current_loop:
                worker_loop.call_soon(worker_loop.stop)
            else:
                worker_loop.call_soon_threadsafe(worker_loop.stop)
                if worker_thread and worker_thread.is_alive():
                    await asyncio.to_thread(worker_thread.join, 5.0)
                if not worker_loop.is_running():
                    worker_loop.close()
                self._bg_loop = None
                self._bg_thread = None

    # ------------------------------------------------------------------
    def start_run(self, target_id: int, suite: list[str] | None = None,
                  config_overrides: dict[str, Any] | None = None,
                  adapter_creds: dict[str, Any] | None = None) -> int:
        """Queue a run and return run_id immediately.

        Works both inside a running event loop (FastAPI / asyncio callers)
        and from plain synchronous code (CLI / tests), where a dedicated
        background loop thread is started on demand. An explicit empty suite
        remains empty and is reported as an incomplete run.
        """
        target = self.store.get_target(target_id)
        if not target:
            raise ValueError(f"target {target_id} not found")
        selected_suite = _default_suite(self.cfg) if suite is None else list(suite)
        # Schedule ownership markers and retired checks are not executable.
        # Keep an explicitly emptied legacy suite empty, without fallback.
        selected_suite = [check_id for check_id in selected_suite
                          if check_id not in SUITE_ANNOTATIONS | RETIRED_CHECK_IDS]
        if config_overrides is not None and not isinstance(config_overrides, dict):
            raise ValueError("config_overrides must be an object")
        overrides = dict(config_overrides or {})
        for key in ("max_requests", "max_tokens"):
            if key in overrides and overrides[key] is not None:
                overrides[key] = _nonnegative_int(overrides[key], key)
        with self._start_lock:
            active = next((run for run in self.store.list_runs(limit=1000, target_id=target_id)
                           if run.get("status") in (RunStatus.QUEUED.value,
                                                      RunStatus.RUNNING.value)), None)
            if active:
                raise ValueError(
                    f"target {target_id} already has active run {active['id']} "
                    f"({active['status']}); wait for it to finish or cancel it first"
                )
            run_id = self.store.create_run(target_id, selected_suite, {
                "overrides": overrides,
                "adapter": {"use": bool(adapter_creds), "keys": sorted((adapter_creds or {}).keys())},
            })
        self.progress[run_id] = {
            "status": RunStatus.QUEUED.value, "percent": 0.0,
            "current": "排队等待", "at": time.time(),
        }
        # The persisted row exposes progress immediately, before the task runs.
        self.store.update_run(run_id, progress=0.0)
        coro = self._run(run_id, target, selected_suite, overrides, adapter_creds or {})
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
            if run and run.get("status") in ("done", "partial", "failed", "canceled"):
                return run_id
            await asyncio.sleep(poll_s)
        self.cancel(run_id)
        cancel_deadline = time.time() + max(1.0, poll_s * 5)
        while time.time() < cancel_deadline:
            run = self.store.get_run(run_id)
            if run and run.get("status") in ("done", "failed", "canceled"):
                break
            await asyncio.sleep(min(poll_s, 0.1))
        raise TimeoutError(f"run {run_id} did not finish within {timeout_s}s; cancellation requested")

    def cancel(self, run_id: int) -> bool:
        task = self.tasks.get(run_id)
        future = self.futures.get(run_id)
        task_active = task is not None and not task.done()
        future_active = future is not None and not future.done()
        if not task_active and not future_active:
            row = self.store.get_run(run_id)
            if row and row.get("status") in (RunStatus.QUEUED.value,
                                              RunStatus.RUNNING.value):
                self._finalize_unfinished(
                    row, RunStatus.CANCELED,
                    "遗留运行已取消；未完成部分已保留，结论不完整。",
                )
                return True
            return False

        # A queued coroutine may be canceled before its first instruction; in
        # that case _run cannot persist its own terminal summary.
        if self.progress.get(run_id, {}).get("status") == RunStatus.QUEUED.value:
            self._finish_queued_cancel(run_id)
        if task_active and task is not None:
            try:
                current_loop = asyncio.get_running_loop()
            except RuntimeError:
                current_loop = None
            task_loop = task.get_loop()
            try:
                if task_loop is current_loop:
                    task.cancel()
                else:
                    task_loop.call_soon_threadsafe(task.cancel)
            except RuntimeError:
                row = self.store.get_run(run_id)
                if row:
                    self._finalize_unfinished(
                        row, RunStatus.CANCELED,
                        "运行循环已关闭；未完成部分已保留，结论不完整。",
                    )
            return True
        if future_active and future is not None:
            return future.cancel()
        return False

    def _finalize_unfinished(self, row: dict[str, Any], run_status: RunStatus,
                             error: str) -> None:
        run_id = int(row.get("id") or row.get("run_id") or 0)
        if not run_id:
            return
        suite = row.get("suite") if isinstance(row.get("suite"), list) else []
        results = _results_from_store(self.store, row)
        now = time.time()
        started = float(row.get("started_at") or row.get("created_at") or now)
        summary = _aggregate(
            run_id, results, self.cfg, suite=suite, run_status=run_status,
            error=error, target_id=int(row.get("target_id") or 0),
            requests_used=sum(result.requests_used for result in results),
            tokens_used=sum(result.tokens_used for result in results),
            started_at=started, finished_at=now,
        )
        percent = float(row.get("progress") or 0.0)
        self.store.update_run(
            run_id, status=run_status.value, started_at=started, finished_at=now,
            summary=summary.model_dump(mode="json"),
            requests_used=summary.requests_used, tokens_used=summary.tokens_used,
            progress=percent, error=error,
        )
        self.progress[run_id] = {
            "status": run_status.value, "percent": round(percent, 4),
            "current": "已取消" if run_status == RunStatus.CANCELED else "运行未完成",
            "at": now,
        }

    def _finish_queued_cancel(self, run_id: int) -> None:
        row = self.store.get_run(run_id)
        if row:
            self._finalize_unfinished(
                row, RunStatus.CANCELED, "运行已取消，尚未开始检测。")

    def get_progress(self, run_id: int) -> dict[str, Any]:
        return self.progress.get(run_id, {})

    # ------------------------------------------------------------------
    async def _run(self, run_id: int, target: dict[str, Any], suite: list[str],
                   overrides: dict[str, Any], adapter_creds: dict[str, Any]) -> None:
        from .. import checks as checks_pkg
        from ..checks.base import Budget, CheckContext, UpstreamHealth

        started = time.time()
        self.store.update_run(run_id, status=RunStatus.RUNNING.value, started_at=started)
        self._progress(run_id, 0.0, "初始化", status=RunStatus.RUNNING.value)

        engine_cfg = self.cfg.section("engine")
        budget = Budget(max_requests=DEFAULT_MAX_REQUESTS, max_tokens=400_000)

        results: list[CheckResult] = []
        # Checks that cancelled themselves for lack of a data source (kept out
        # of results/coverage; reported as a run-level note instead).
        cancelled_checks: list[dict[str, Any]] = []
        shared_results: dict[str, dict[str, Any]] = {}
        error: str | None = None
        cancelled = False
        adapter = None
        active_check = None
        active_ctx = None
        active_started: float | None = None
        spec: TargetSpec | None = None
        instance: dict[str, Any] | None = None
        # One health tracker per run: a dead relay or a rejected key trips it and
        # the remaining checks are reported as not-run instead of "no evidence".
        # Rebuilt from config inside the try so a bad value is reported as a
        # failed run instead of leaving the row stuck in "running".
        health = UpstreamHealth()
        suite = [check_id for check_id in suite
                 if check_id not in RETIRED_CHECK_IDS | SUITE_ANNOTATIONS]
        try:
            if not suite:
                raise ValueError("检测套件为空，未执行任何检测。")
            health = UpstreamHealth(
                abort_after=_cfg_int(
                    engine_cfg.get("abort_after_upstream_failures"), 6,
                    "abort_after_upstream_failures") or 6,
                auth_abort_after=_cfg_int(
                    engine_cfg.get("abort_after_auth_failures"), 3,
                    "abort_after_auth_failures") or 3,
                recovery_attempts=_cfg_int(
                    engine_cfg.get("upstream_recovery_attempts"), 2,
                    "upstream_recovery_attempts"),
                recovery_wait_s=_cfg_float(
                    engine_cfg.get("upstream_recovery_wait_s"), 5.0,
                    "upstream_recovery_wait_s"),
                max_recoveries=_cfg_int(
                    engine_cfg.get("upstream_max_recoveries"), 3,
                    "upstream_max_recoveries"),
            )
            max_requests = _nonnegative_int(
                overrides.get("max_requests", DEFAULT_MAX_REQUESTS), "max_requests")
            raw_max_tokens = overrides.get("max_tokens")
            if raw_max_tokens is None:
                raw_max_tokens = engine_cfg.get("max_tokens_per_run", 400_000)
            if raw_max_tokens is None:
                raw_max_tokens = 400_000
            max_tokens = _nonnegative_int(raw_max_tokens, "max_tokens")
            budget = Budget(max_requests=max_requests, max_tokens=max_tokens)
            spec = _spec_from_row(target)
            if target.get("instance_id"):
                instance = self.store.get_instance(int(target["instance_id"]))
            # Adapters are optional; credential-free read-only paths remain useful.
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

            async with ProbeClient(
                spec,
                timeout_s=float(engine_cfg.get("request_timeout_s") or 120),
                stream_timeout_s=float(engine_cfg.get("stream_timeout_s") or 180),
                headers={"User-Agent": str(engine_cfg.get("user_agent") or
                                           "Mozilla/5.0 (compatible; API-Client/1.0)")},
                allow_direct_fallback=engine_cfg.get("proxy_fallback_direct", True) is not False,
                direct_retry_cooldown_s=_cfg_float(
                    engine_cfg.get("proxy_direct_retry_cooldown_s"), 180.0,
                    "proxy_direct_retry_cooldown_s"),
            ) as client:
                recorder = _probe_recorder(self.store, run_id, spec.id)
                total = max(1, len(suite))
                for idx, check_id in enumerate(suite):
                    self._progress(run_id, idx / total, f"准备检测：{check_id}")
                    check_cls = checks_pkg.get_check(check_id)
                    if check_cls is None:
                        result = CheckResult(
                            check_id=check_id, title=check_id,
                            status=CheckStatus.ERROR,
                            summary="未知检测项，未能执行。",
                            error=f"unknown check: {check_id}",
                        )
                        results.append(result)
                        self._persist_result(run_id, target, instance, result)
                        continue

                    check = check_cls()
                    check_cfg = self.cfg.get("checks", check_id, default={}) or {}
                    if isinstance(check_cfg, dict) and check_cfg.get("enabled") is False:
                        result = CheckResult(
                            check_id=check_id, title=check.title,
                            status=CheckStatus.SKIPPED,
                            summary="此检测项已在配置中禁用。",
                            error="disabled",
                        )
                        results.append(result)
                        self._persist_result(run_id, target, instance, result)
                        continue

                    self._progress(run_id, idx / total, f"正在执行：{check.title}")
                    ctx = CheckContext(
                        spec=spec, client=client, cfg=self.cfg, store=self.store,
                        run_id=run_id, instance=instance, budget=budget,
                        extra={**(overrides.get("extra") or {}), "adapter": adapter,
                               "prior_results": shared_results},
                        health=health,
                    )
                    check_started = time.perf_counter()
                    active_check, active_ctx, active_started = check, ctx, check_started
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
                        result = check.result(
                            CheckStatus.ERROR, None, 0.0,
                            "检查被取消，结果不完整。", {}, [], check_started, ctx,
                            error="cancelled")
                        result = _force_status(result, CheckStatus.ERROR,
                                               "检查被取消，结果不完整。", "cancelled")
                        results.append(result)
                        self._persist_result(run_id, target, instance, result)
                        active_check = active_ctx = active_started = None
                        cancelled = True
                        break
                    except Exception as exc:
                        result = check.result(
                            CheckStatus.ERROR, None, 0.0,
                            f"检查异常：{type(exc).__name__}: {exc}",
                            {"traceback": traceback.format_exc()[-2000:]},
                            [], check_started, ctx, error=str(exc))

                    # Some older checks treated a refused budget response as an
                    # ordinary inconclusive/pass result. An exhausted budget
                    # means this and subsequent checks are incomplete instead.
                    if budget.exhausted:
                        result = _force_status(
                            result, CheckStatus.ERROR,
                            "请求预算已耗尽，本项检测未完成。", "budget exhausted")
                    if _is_not_applicable(result):
                        # The check has no usable data source at all. Drop it
                        # from results/coverage and keep its reason as a note.
                        cancelled_checks.append({
                            "check_id": result.check_id,
                            "title": result.title,
                            "reason": result.summary,
                        })
                        self._progress(run_id, (idx + 1) / total,
                                       f"已取消：{result.title}")
                        active_check = active_ctx = active_started = None
                    else:
                        results.append(result)
                        shared_results[check_id] = {
                            "status": result.status.value,
                            "summary": result.summary,
                            "metrics": dict(result.metrics or {}),
                        }
                        self._persist_result(run_id, target, instance, result)
                        self._progress(run_id, (idx + 1) / total,
                                       f"完成：{check.title} → {result.status.value}")
                        active_check = active_ctx = active_started = None

                    # Upstream went down (or the key was rejected) mid-run: stop
                    # instead of spending the rest of the budget on the same error.
                    # A gateway blip is first re-tested with bounded canaries; a
                    # recovered upstream lets the remaining checks run normally.
                    if health.aborted:
                        self._progress(run_id, (idx + 1) / total,
                                       "上游暂不可用，正在探测恢复")
                        recovered = await health.try_recover(
                            lambda: _upstream_canary(client, spec, budget, recorder))
                        if recovered:
                            self._progress(run_id, (idx + 1) / total,
                                           "上游已恢复，继续执行剩余检测")
                            continue
                        for skipped_id in suite[idx + 1:]:
                            skipped_cls = checks_pkg.get_check(skipped_id)
                            stub = CheckResult(
                                check_id=skipped_id,
                                title=skipped_cls.title if skipped_cls else skipped_id,
                                status=CheckStatus.ERROR,
                                summary="上游不可用，检测提前终止；本项未执行。",
                                error="upstream_unavailable",
                            )
                            results.append(stub)
                            self._persist_result(run_id, target, instance, stub)
                        if not error:
                            error = health.abort_reason
                        self._progress(run_id, (idx + 1) / total,
                                       "上游不可用，检测提前终止")
                        break
        except asyncio.CancelledError:
            cancelled = True
            if active_check is not None and active_ctx is not None:
                partial = active_check.result(
                    CheckStatus.ERROR, None, 0.0,
                    "检查被取消，结果不完整。", {}, [], active_started,
                    active_ctx, error="cancelled")
                results.append(partial)
                self._persist_result(run_id, target, instance, partial)
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
        finally:
            if adapter is not None:
                try:
                    await adapter.__aexit__(None, None, None)
                except Exception:
                    pass

        if budget.exhausted and not error:
            error = "请求预算已耗尽，结果不完整。"
        # A trip that never refused a probe (it fired on the last probe of the
        # run) does not make the run incomplete; only a standing abort that
        # actually blocked probes does.
        if health.aborted and health.abort_effects and not error:
            error = health.abort_reason
        # Cancelled checks (no data source) are not requested checks any more,
        # so they must not count as missing coverage.
        cancelled_ids = {str(item.get("check_id")) for item in cancelled_checks}
        effective_suite = [check_id for check_id in suite
                           if check_id not in cancelled_ids]
        errors = [result.check_id for result in results
                  if result.status == CheckStatus.ERROR]
        skipped = [result.check_id for result in results
                   if result.status == CheckStatus.SKIPPED]
        disabled = [result.check_id for result in results
                    if result.status == CheckStatus.SKIPPED and result.error == "disabled"]
        if disabled and not error:
            error = "检测项被配置禁用：" + "、".join(disabled)
        if errors and not error:
            error = "检测未完整执行：" + "、".join(errors)
        if not effective_suite and not error:
            error = (f"所选检测项均无可用数据源，已取消：" + "、".join(cancelled_ids)
                     if cancelled_ids else "检测套件为空，未执行任何检测。")
        if len(results) < len(effective_suite) and not cancelled and not error:
            error = "部分检测项未执行。"
        if skipped and len(skipped) == len(effective_suite) and not error:
            error = "所选检测项均不适用于当前模型。"

        if cancelled:
            run_status = RunStatus.CANCELED
        elif error:
            run_status = RunStatus.FAILED
        elif skipped:
            run_status = RunStatus.PARTIAL
        else:
            run_status = RunStatus.DONE
        finished = time.time()
        summary = _aggregate(
            run_id, results, self.cfg, suite=effective_suite, run_status=run_status,
            error=error, target_id=int(target.get("id") or 0),
            requests_used=budget.used_requests, tokens_used=budget.used_tokens,
            started_at=started, finished_at=finished,
            upstream_health=health.snapshot(), cancelled=cancelled_checks,
        )
        current_percent = float(self.progress.get(run_id, {}).get("percent", 0.0))
        final_percent = 1.0 if run_status in (RunStatus.DONE, RunStatus.PARTIAL) else current_percent
        self.store.update_run(
            run_id, status=run_status.value, finished_at=finished,
            summary=summary.model_dump(mode="json"),
            requests_used=summary.requests_used, tokens_used=summary.tokens_used,
            progress=final_percent, error=error)
        current = "已取消" if cancelled else ("运行未完成" if error else "完成")
        self._progress(run_id, final_percent, current, status=run_status.value)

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

    def _progress(self, run_id: int, percent: float, current: str,
                  status: str | None = None) -> None:
        previous = self.progress.get(run_id, {})
        self.progress[run_id] = {
            "status": status or previous.get("status") or RunStatus.RUNNING.value,
            "percent": round(percent, 4), "current": current, "at": time.time(),
        }
        try:
            self.store.update_run(run_id, progress=percent)
        except Exception:
            pass


# --------------------------------------------------------------------------
def _is_not_applicable(result: CheckResult) -> bool:
    """True when a check cancelled itself because it has no data source.

    Such results are dropped from the run (they are not a verdict about the
    target) and reported once as a run-level note instead of appearing as an
    unmeasured "未测" card.
    """
    return (result.status == CheckStatus.SKIPPED
            and result.error == "not_applicable")


def _probe_recorder(store: Store, run_id: int,
                    target_id: int | None) -> Callable[[dict[str, Any]], None]:
    """Persist probe payloads emitted outside a check (recovery canaries)."""
    def record(payload: dict[str, Any]) -> None:
        payload = dict(payload)
        payload["run_id"] = run_id
        payload["target_id"] = target_id
        payload["probe_id"] = uuid.uuid4().hex[:12]
        try:
            store.add_probe_record(**payload)
        except Exception:
            pass
    return record


async def _upstream_canary(client: ProbeClient, spec: TargetSpec, budget: Any,
                           recorder: Callable[[dict[str, Any]], None] | None = None
                           ) -> ProbeResponse:
    """One tiny upstream request used to decide whether a trip has cleared."""
    req = ProbeRequest(
        model=spec.model,
        messages=[ChatMessage(role="user", content="ping")],
        max_tokens=1, temperature=0.0, protocol=spec.protocol,
        purpose="health:recovery", extra={"no_retry": True},
    )
    if not budget.can_spend(1):
        return ProbeResponse(ok=False, error="budget exhausted", error_kind="budget")
    budget.reserve_request(1)
    try:
        resp = await client.chat(req, recorder=recorder)
    except BaseException:
        budget.release_reservation(1)
        raise
    tokens = 0
    if resp.usage:
        tokens = int(resp.usage.total_tokens or 0) or int(
            (resp.usage.prompt_tokens or 0) + (resp.usage.completion_tokens or 0))
    budget.settle_request(1, tokens)
    return resp


def _results_from_store(store: Store, run: dict[str, Any]) -> list[CheckResult]:
    run_id = int(run.get("id") or run.get("run_id") or 0)
    if not run_id:
        return []
    finding_map: dict[str, list[Finding]] = {}
    try:
        for row in store.list_findings(run_id=run_id, limit=100_000):
            try:
                finding = Finding.model_validate(row)
                finding_map.setdefault(finding.check_id, []).append(finding)
            except Exception:
                continue
    except Exception:
        pass

    results: list[CheckResult] = []
    try:
        stored_rows = store.list_results(run_id)
    except Exception:
        stored_rows = []
    for row in stored_rows:
        if str(row.get("check_id")) in RETIRED_CHECK_IDS:
            continue
        try:
            status = CheckStatus(str(row.get("status") or "inconclusive"))
        except ValueError:
            status = CheckStatus.ERROR
        metrics = row.get("metrics") if isinstance(row.get("metrics"), dict) else {}
        results.append(CheckResult(
            check_id=str(row.get("check_id") or "unknown"),
            title=str(row.get("title") or row.get("check_id") or "检测项"),
            status=status,
            score=row.get("score"),
            confidence=float(row.get("confidence") or 0.0),
            summary=str(row.get("summary") or ""),
            metrics=metrics,
            findings=finding_map.get(str(row.get("check_id") or ""), []),
            duration_ms=int(row.get("duration_ms") or 0),
            requests_used=int(row.get("requests_used") or 0),
            tokens_used=int(row.get("tokens_used") or 0),
            error=metrics.get("_error"),
        ))
    if results:
        return results

    summary = run.get("summary") if isinstance(run.get("summary"), dict) else {}
    raw_checks = summary.get("checks") if isinstance(summary, dict) else None
    if isinstance(raw_checks, list):
        for raw in raw_checks:
            if isinstance(raw, dict) and str(raw.get("check_id")) in RETIRED_CHECK_IDS:
                continue
            try:
                results.append(CheckResult.model_validate(raw))
            except Exception:
                continue
    return results


def _default_suite(cfg: Config) -> list[str]:
    from .. import checks as checks_pkg
    suite = []
    for check_id in checks_pkg.default_suite():
        check_cfg = cfg.get("checks", check_id, default={}) or {}
        if isinstance(check_cfg, dict) and check_cfg.get("enabled") is False:
            continue
        suite.append(check_id)
    return suite


def _nonnegative_int(value: Any, name: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a non-negative integer")
    if isinstance(value, int):
        parsed = value
    elif isinstance(value, float) and value.is_integer():
        parsed = int(value)
    elif isinstance(value, str) and value.strip().lstrip("+").isdigit():
        parsed = int(value.strip())
    else:
        raise ValueError(f"{name} must be a non-negative integer")
    if parsed < 0:
        raise ValueError(f"{name} must be a non-negative integer")
    return parsed


def _cfg_int(value: Any, default: int, name: str) -> int:
    """Config integer; ``None`` (unset) falls back to the shipped default."""
    return default if value is None else _nonnegative_int(value, name)


def _cfg_float(value: Any, default: float, name: str) -> float:
    if value is None:
        return default
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a non-negative number")
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{name} must be a non-negative number")
    if parsed < 0 or parsed != parsed:  # NaN guard
        raise ValueError(f"{name} must be a non-negative number")
    return parsed


def _force_status(result: CheckResult, status: CheckStatus,
                  summary: str, error: str) -> CheckResult:
    previous = result.error
    return result.model_copy(update={
        "status": status,
        "summary": summary,
        "error": error if not previous else f"{previous}; {error}",
    })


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


def _aggregate(run_id: int, results: list[CheckResult], cfg: Config,
               suite: list[str] | None = None,
               run_status: RunStatus = RunStatus.DONE,
               error: str | None = None, target_id: int = 0,
               requests_used: int | None = None, tokens_used: int | None = None,
               started_at: float = 0.0, finished_at: float = 0.0,
               upstream_health: dict[str, Any] | None = None,
               cancelled: list[dict[str, Any]] | None = None) -> RunSummary:
    del cfg  # We no longer weight or score check outcomes.
    results = [result for result in results if result.check_id not in RETIRED_CHECK_IDS]
    requested = [check_id for check_id in
                 (suite if suite is not None else [r.check_id for r in results])
                 if check_id not in RETIRED_CHECK_IDS | SUITE_ANNOTATIONS]
    check_ids = [r.check_id for r in results]
    missing = max(0, len(requested) - len(check_ids))
    errors = sum(r.status == CheckStatus.ERROR for r in results)
    skipped = sum(r.status == CheckStatus.SKIPPED for r in results)
    completed = sum(r.status not in (CheckStatus.ERROR, CheckStatus.SKIPPED)
                    for r in results)
    coverage = {
        "requested": len(requested),
        "completed": completed,
        "errors": errors,
        "skipped": skipped,
        "missing": missing,
    }
    incomplete = (
        run_status not in (RunStatus.DONE, RunStatus.PARTIAL) or not requested
        or errors > 0 or missing > 0
    )
    fails = [r for r in results if r.status == CheckStatus.FAIL]
    warns = [r for r in results if r.status == CheckStatus.WARN]
    inconclusive = [r for r in results if r.status == CheckStatus.INCONCLUSIVE]
    if incomplete:
        overall = CheckStatus.ERROR
        if run_status == RunStatus.CANCELED:
            conclusion = f"运行已取消，结果不完整（已完成 {completed}/{len(requested)} 项）。"
        else:
            conclusion = (
                f"运行未完成（已完成 {completed}/{len(requested)} 项，"
                f"错误 {errors} 项，跳过 {skipped} 项）。"
            )
    elif fails:
        overall = CheckStatus.FAIL
        conclusion = "检测已完成，发现未通过项。"
    elif skipped:
        overall = CheckStatus.WARN
        conclusion = f"检测完成但部分检查不适用（已跳过 {skipped} 项）；其余结果见各项明细。"
    elif warns:
        overall = CheckStatus.WARN
        conclusion = "检测已完成；存在差异或缺项，具体结果见各项明细。"
    elif inconclusive:
        overall = CheckStatus.INCONCLUSIVE
        conclusion = "检测已完成，但部分结果不足以形成明确结论。"
    else:
        overall = CheckStatus.PASS
        conclusion = "检测已完成，未发现已验证的未通过项。"

    used_requests = (sum(r.requests_used for r in results)
                     if requests_used is None else requests_used)
    used_tokens = (sum(r.tokens_used for r in results)
                   if tokens_used is None else tokens_used)
    health = dict(upstream_health or {})
    recovered = int(health.get("recovered") or 0)
    if recovered > 0 and run_status in (RunStatus.DONE, RunStatus.PARTIAL):
        # The run finished; say that it survived a transient outage instead of
        # hiding it, so a "did the relay blip?" question has an answer.
        conclusion += (
            f"（上游曾短暂不可用，已自动恢复 {recovered} 次并继续完成检测"
            f"，恢复探针 {int(health.get('recovery_canaries') or 0)} 次。）")
    cancelled_items = [item for item in (cancelled or []) if isinstance(item, dict)
                       and str(item.get("check_id")) not in RETIRED_CHECK_IDS]
    if cancelled_items:
        # Cancelled checks are not part of the run any more, but the report must
        # still say which ones were dropped and why.
        detail = "；".join(
            f"{item.get('title') or item.get('check_id')}：{item.get('reason')}"
            for item in cancelled_items)
        conclusion += f"（已取消不适用的检测项 — {detail}）"
    return RunSummary(
        run_id=run_id,
        target_id=target_id,
        status=run_status,
        started_at=started_at,
        finished_at=finished_at,
        overall_status=overall,
        conclusion=conclusion,
        coverage=coverage,
        checks=results,
        requests_used=used_requests,
        tokens_used=used_tokens,
        error=error,
        upstream_health=health,
        cancelled_checks=cancelled_items,
    )


def risk_grade(overall: CheckStatus, score: float | None) -> str:
    """Deprecated compatibility helper; never included in public reports."""
    del score
    if overall == CheckStatus.FAIL:
        return "D"
    if overall == CheckStatus.WARN:
        return "C"
    if overall == CheckStatus.PASS:
        return "B"
    return "?"
