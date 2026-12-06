"""Periodic run scheduler (asyncio loop, no external dependency).

Schedules live in SQLite so they survive restarts.  Every tick the loop
fires due schedules through the engine and advances ``next_run_at``.

诊断：轮询异常与单目标启动失败一律打印到 stderr（含时间戳与异常摘要），
不再静默吞掉；单目标失败只跳过它自己，同轮其它目标照常启动、schedule
照常推进。
"""
from __future__ import annotations

import asyncio
import sys
import time
from typing import Any

from ..config import Config
from ..store import Store


def _now_text() -> str:
    """stderr 诊断行用的本地时间戳（不引入 logging 配置）。"""
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _warn(message: str) -> None:
    print(f"[scheduler] {_now_text()} {message}", file=sys.stderr, flush=True)


class Scheduler:
    def __init__(self, cfg: Config, store: Store, engine: Any):
        self.cfg = cfg
        self.store = store
        self.engine = engine
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            # 无运行中的事件循环：回退到 get_event_loop()（保持旧行为可用），
            # 但明确警告 —— 在该循环真正跑起来之前，巡检不会被触发。
            try:
                loop = asyncio.get_event_loop()
            except RuntimeError:
                _warn("警告：当前线程没有可用的事件循环，调度器未启动"
                      "（请在事件循环内调用 start()）")
                return
            _warn("警告：当前线程没有正在运行的事件循环，已回退到 "
                  "get_event_loop() 创建调度任务；若该循环不会运行，定时巡检不会触发")
        self._task = loop.create_task(self._loop())

    async def stop(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            finally:
                self._task = None

    async def _loop(self) -> None:
        while True:
            try:
                await self._tick()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                _warn(f"轮询异常（本轮跳过，继续下一轮）："
                      f"{type(exc).__name__}: {exc}")
            await asyncio.sleep(30)

    async def _tick(self) -> None:
        now = time.time()
        for schedule in self.store.list_schedules():
            if not schedule.get("enabled"):
                continue
            next_run = schedule.get("next_run_at") or 0
            if next_run > now:
                continue
            target_ids = schedule.get("target_ids") or []
            suite = schedule.get("suite") or None
            if not isinstance(target_ids, list):
                continue
            for target_id in target_ids:
                try:
                    target = self.store.get_target(int(target_id))
                    if not target or not target.get("enabled"):
                        continue
                    self.engine.start_run(int(target_id), suite)
                except Exception as exc:
                    # 单目标失败只影响它自己：打印原因后继续其它目标。
                    _warn(f"target #{target_id} 启动失败（跳过该目标，继续其它目标）："
                          f"{type(exc).__name__}: {exc}")
                    continue
            interval = int(schedule.get("interval_minutes") or 60)
            self.store.update_schedule(
                int(schedule["id"]), last_run_at=now,
                next_run_at=now + interval * 60)
