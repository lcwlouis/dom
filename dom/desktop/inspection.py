"""Bind inspector observations to the desktop task currently doing the work."""

from __future__ import annotations

import asyncio
import logging
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import wraps
from typing import TYPE_CHECKING

from dom.desktop import inspect_events

if TYPE_CHECKING:
    from dom.store.store import Store

log = logging.getLogger(__name__)


@dataclass
class Task:
    store: Store
    chat_id: int
    task_id: int
    attempt: int | None

    @classmethod
    def from_row(cls, store: Store, row: dict) -> Task:
        return cls(store, row["chat_id"], row["id"], row.get("attempt", 1))

    async def record(self, kind: str, phase: str, outcome: str, artifact_kind: str | None = None,
                     reason: str | None = None) -> None:
        if self.attempt is None:
            return
        try:
            async with asyncio.timeout(1):
                await inspect_events.record(
                    self.store, chat_id=self.chat_id, task_id=self.task_id, attempt=self.attempt,
                    kind=kind, phase=phase, outcome=outcome, artifact_kind=artifact_kind, reason=reason,
                )
        except Exception:
            log.warning("Could not record desktop inspection observation")

    async def retry(self, phase: str, reason: str) -> None:
        try:
            async with asyncio.timeout(1):
                self.attempt = await self.store.bump_desktop_task_attempt(self.task_id, self.chat_id)
        except Exception:
            self.attempt = None  # An uncertain increment must not put the new observations in the old attempt.
            log.warning("Could not advance desktop inspection attempt")
        await self.record("retry", phase, "ok", reason=reason)


_current: ContextVar[Task | None] = ContextVar("desktop_inspection", default=None)


@contextmanager
def task(store: Store, row: dict):
    current = Task.from_row(store, row)
    token = _current.set(current)
    try:
        yield current
    finally:
        _current.reset(token)


async def record(kind: str, phase: str, outcome: str, artifact_kind: str | None = None,
                 reason: str | None = None) -> None:
    if (current := _current.get()) is not None:
        await current.record(kind, phase, outcome, artifact_kind, reason)


async def retry(phase: str, reason: str) -> None:
    if (current := _current.get()) is not None:
        await current.retry(phase, reason)


def reason_key(value: object, fallback: str | None = None) -> str | None:
    return value if isinstance(value, str) and value in inspect_events.REASONS else fallback


def test_result(found: dict) -> tuple[str, str | None]:
    if found.get("timed_out"):
        return "failed", "timeout"
    if found.get("error"):
        return "unknown", reason_key(found["error"], "tests")
    code = found.get("exit")
    if type(code) is not int:
        return "unknown", "tests"
    return ("ok", None) if code == 0 else ("failed", "tests")


def check(kind: str, phase: str, artifact: str, verdict):
    """Record a check's measured result after its container and resources are settled."""
    def decorate(operation):
        @wraps(operation)
        async def measured(*args, **kwargs):
            try:
                result = await operation(*args, **kwargs)
            except Exception as error:
                await record(kind, phase, "failed", artifact, reason_key(getattr(error, "key", None), "checks"))
                raise
            try:
                outcome, reason = verdict(result)
                await record(kind, phase, outcome, artifact, reason)
            except Exception:
                log.warning("Could not classify desktop check observation")
            return result
        return measured
    return decorate
