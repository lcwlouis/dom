"""Serial daily background jobs, scheduled in the instance's timezone."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from dom.presence import Habits, read_habits

if TYPE_CHECKING:
    from dom.telegram.handlers import App

log = logging.getLogger(__name__)
MAX_ATTEMPTS = 4  # first attempt plus three retries
# A failed job waits this long before its next try, so a home model that is down for a few minutes doesn't use all the
# tries at once: the four tries span 45 minutes, inside the hour the nightly jobs are due in (`reflection.due`).
RETRY_AFTER = timedelta(minutes=15)


class Unfinished(Exception):
    """Raised by a job that could not do its work for now (a model call held back by the spend cap or a lost approval)
    and has nothing wrong to report: the day is not done, and the job is tried again after RETRY_AFTER."""


class Deferred(Unfinished):
    """The job must wait for a quieter moment (the owner is talking, a task is running) and nothing failed: it is tried
    again after RETRY_AFTER without using up one of its attempts, for as long as it stays due."""


class DailyJobs:
    def __init__(self, app: App, now: Callable[[], datetime]):
        self.app, self.now = app, now
        self._jobs: dict[str, tuple[Callable[[datetime, Habits], bool], Callable[[], Awaitable[None]]]] = {}
        self._lock = asyncio.Lock()

    def register(
        self, name: str, due: Callable[[datetime, Habits], bool], run: Callable[[], Awaitable[None]],
    ) -> None:
        self._jobs[name] = due, run

    async def tick(self, then: Callable[[], Awaitable[None]] | None = None) -> None:
        """Run what is due, one job at a time in the order registered, then `then`: work that must never run beside a
        daily job. The scheduler calls this every minute and doesn't wait for it, so a call made while a pass is still
        going leaves at once: nothing queues up behind a slow job, and the first call after it does what is due then."""
        if self._lock.locked():
            return
        async with self._lock:
            store = self.app.store
            for name, (due, run) in self._jobs.items():
                local = self.now().astimezone(ZoneInfo(self.app.config.timezone))
                day = local.date().isoformat()
                key = f"job:{name}"
                try:
                    if await store.kv_get(f"{key}:last") == day:
                        continue
                    if not due(local, read_habits(self.app.home)):
                        continue
                    attempt_day, _, rest = (await store.kv_get(f"{key}:attempts") or "").partition("/")
                    count, _, tried_at = rest.partition("/")
                    attempts = int(count) if attempt_day == day else 0
                    if attempts >= MAX_ATTEMPTS:
                        continue
                    now = self.now()
                    if attempt_day == day and tried_at and now - datetime.fromisoformat(tried_at) < RETRY_AFTER:
                        continue
                    await store.kv_set(f"{key}:attempts", f"{day}/{attempts + 1}/{now.isoformat()}")
                    await run()
                    await store.kv_set(f"{key}:last", day)
                except Deferred as deferred:
                    log.info("daily job %s waits: %s", name, deferred)
                    await store.kv_set(f"{key}:attempts", f"{day}/{attempts}/{self.now().isoformat()}")
                except Unfinished as unfinished:
                    log.info("daily job %s not done yet: %s", name, unfinished)
                except Exception:
                    log.exception("daily job %s failed", name)
            if then is not None:
                await then()
