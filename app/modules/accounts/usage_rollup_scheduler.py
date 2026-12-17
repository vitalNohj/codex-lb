from __future__ import annotations

import asyncio
import contextlib
import logging
from dataclasses import dataclass, field

from app.core.scheduling.leader_election_handle import get_leader_election as _get_leader_election
from app.modules.accounts.usage_account_backfill import run_usage_account_backfill_pass
from app.modules.accounts.usage_rollup import run_fold_pass
from app.modules.accounts.usage_time_rollup import (
    run_conversation_fold_pass,
    run_daily_fold_pass,
    run_hourly_fold_pass,
)
from app.modules.reports.rollup import run_report_fold_pass

logger = logging.getLogger(__name__)

FOLD_INTERVAL_SECONDS = 900


@dataclass(slots=True)
class AccountUsageRollupScheduler:
    interval_seconds: int
    _task: asyncio.Task[None] | None = None
    _stop: asyncio.Event = field(default_factory=asyncio.Event)
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    async def start(self) -> None:
        if self._task and not self._task.done():
            return
        self._stop.clear()
        self._task = asyncio.create_task(self._run_loop())

    async def stop(self) -> None:
        if not self._task:
            return
        self._stop.set()
        self._task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._task
        self._task = None

    async def _run_loop(self) -> None:
        while not self._stop.is_set():
            await self._fold_once()
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self.interval_seconds)
            except asyncio.TimeoutError:
                continue

    async def _fold_once(self) -> None:
        await _get_leader_election().run_if_leader(self._fold_as_leader)

    async def _fold_as_leader(self) -> None:
        async with self._lock:
            try:
                await run_fold_pass()
            except Exception:
                logger.exception("Account usage rollup fold pass failed")
            # Separate try-blocks on purpose: a bug in any one fold must not
            # stop the others — retention only ever pauses, because its prune
            # gate takes the MIN of every watermark.
            try:
                await run_hourly_fold_pass()
            except Exception:
                logger.exception("Hourly usage rollup fold pass failed")
            # After the hourly fold: the daily fold's source is the hourly
            # table, so each pass folds the hours the hourly fold just
            # completed into whole days. While an upgrade repair is pending
            # the daily fold pauses itself under the state lock (the repair
            # mirrors its rewrites into the already-folded daily rows), so
            # this call is a cheap no-op then.
            try:
                await run_daily_fold_pass()
            except Exception:
                logger.exception("Daily usage rollup fold pass failed")
            # After the hourly and daily folds: attributes rollup rows folded
            # before the usage-account dimension existed, on its own
            # watermark (a no-op once caught up).
            try:
                await run_usage_account_backfill_pass()
            except Exception:
                logger.exception("Usage-account rollup backfill pass failed")
            try:
                await run_conversation_fold_pass()
            except Exception:
                logger.exception("Conversation rollup fold pass failed")
            try:
                await run_report_fold_pass()
            except Exception:
                logger.exception("Report rollup fold pass failed")


def build_account_usage_rollup_scheduler() -> AccountUsageRollupScheduler:
    return AccountUsageRollupScheduler(interval_seconds=FOLD_INTERVAL_SECONDS)
