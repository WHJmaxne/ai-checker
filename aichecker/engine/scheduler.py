"""Periodic run scheduler (asyncio loop, no external dependency).

Schedules live in SQLite so they survive restarts.  Every tick the loop
fires due schedules through the engine and advances ``next_run_at``.
"""
from __future__ import annotations

import asyncio
import time
from typing import Any

from ..config import Config
from ..store import Store


class Scheduler:
    def __init__(self, cfg: Config, store: Store, engine: Any):
        self.cfg = cfg
        self.store = store
        self.engine = engine
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.get_event_loop().create_task(self._loop())

    async def stop(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except Exception:
                pass

    async def _loop(self) -> None:
        while True:
            try:
                await self._tick()
            except Exception:
                pass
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
                except Exception:
                    continue
            interval = int(schedule.get("interval_minutes") or 60)
            self.store.update_schedule(
                int(schedule["id"]), last_run_at=now,
                next_run_at=now + interval * 60)
