"""Bind inspector observations to the desktop task currently doing the work."""

from __future__ import annotations

import asyncio
import base64
import logging
import secrets
import weakref
from contextlib import contextmanager
from contextvars import Context, ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import wraps
from typing import TYPE_CHECKING

from dom.desktop import inspect_events
from dom.desktop.client import url_host
from dom.desktop.permissions import normalize_site

if TYPE_CHECKING:
    from dom.store.store import Store

log = logging.getLogger(__name__)
SCREEN_TTL = 60


@dataclass
class Task:
    store: Store
    chat_id: int
    task_id: int
    attempt: int | None
    screen: Screen | None = None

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
        except Exception as exc:
            # Never log the arguments or the exception text. Either might contain page data.
            log.warning("Could not record desktop inspection observation (%s)", type(exc).__name__)

    async def recover_queued(self) -> None:
        if self.attempt is None:
            return
        try:
            async with asyncio.timeout(1):
                previous = await inspect_events.recent(
                    self.store, self.task_id, self.attempt, limit=1, chat_id=self.chat_id,
                )
        except Exception:
            log.warning("Could not read desktop inspection attempt for recovery")
            return
        if previous:
            await self.retry("prepare", "recovered")

    async def retry(self, phase: str, reason: str) -> None:
        self.screen = None
        previous = self.attempt
        try:
            async with asyncio.timeout(1):
                self.attempt = await self.store.bump_desktop_task_attempt(self.task_id, self.chat_id)
        except TimeoutError:
            # SQLite can commit after the caller times out. Never write the retry to the old attempt.
            self.attempt = None
            try:
                async with asyncio.timeout(1):
                    row = await self.store.get_desktop_task(self.chat_id, self.task_id)
            except Exception:
                row = None
            current = row.get("attempt") if row is not None else None
            if type(current) is int and previous is not None and current > previous:
                self.attempt = current
            else:
                log.warning("Could not confirm desktop inspection attempt after timeout")
        except Exception:
            self.attempt = None
            log.warning("Could not advance desktop inspection attempt")
        await self.record("retry", phase, "ok", reason=reason)


@dataclass(frozen=True, repr=False)
class Screen:
    host: str
    site: str
    at: datetime
    png: bytes
    # This identifies one observation, not its contents. Equal images or timestamps
    # in a later worker must still invalidate the viewer's copy.
    key: str = field(default_factory=lambda: secrets.token_hex(16))


# One transient slot per live worker context. No event, file or durable cache.
_live: dict[tuple[int, int, int], Task] = {}


def clear_screen() -> None:
    if (current := _current.get()) is not None:
        current.screen = None


def permitted_screen(run, client, url: str, data: bytes, redact) -> None:
    """Observe only the worker's already verified owner capture. Never request a screenshot."""
    current = _current.get()
    if current is None:
        return
    try:
        if (current.task_id != run.task_id or current.chat_id != run.chat_id or current.attempt is None
                or run.guest or run.is_own or run.secret_pages is not None or run.typed_secret or run.redactions
                or not callable(getattr(client, "document_identity", None))
                or len(data) > 2 * 1024 * 1024 or not data.startswith(b"\x89PNG\r\n\x1a\n")):
            return
        host = url_host(url)
        site = normalize_site(host) if host else None
        if host and site and site in run.sites and redact(client, host, run) == host:
            shot = Screen(host, site, datetime.now(timezone.utc), data)
            # Neither the callback nor its context should keep a replaced capture or worker alive.
            owner, captured = weakref.ref(current), weakref.ref(shot)

            def expire() -> None:
                if (worker := owner()) is not None and worker.screen is captured():
                    worker.screen = None

            asyncio.get_running_loop().call_later(SCREEN_TTL, expire, context=Context())
            current.screen = shot
    except Exception:
        log.warning("Could not prepare inspector screen")


def _encode_png(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


async def read_screen(app, task_id: int, attempt: int, *, public_id: str, seen: str | None = None) -> dict | None:
    """Return a fresh permitted observation or revalidate the viewer's existing one."""
    key = (id(app.store), app.owner_id, task_id)
    current = _live.get(key)
    if not current or current.attempt != attempt or current.screen is None:
        return None
    shot = current.screen

    def valid(denied: bool) -> bool:
        if _live.get(key) is not current or current.screen is not shot or current.attempt != attempt:
            return False
        if denied or not 0 <= (datetime.now(timezone.utc) - shot.at).total_seconds() < SCREEN_TTL:
            current.screen = None
            return False
        return True

    result = {"host": shot.host, "at": shot.at.isoformat(), "key": shot.key}
    if seen == shot.key:
        result["unchanged"] = True
    else:
        if not valid(await app.desktop_permissions.resolve("visit_site", shot.site) == "never"):
            return None
        result["png"] = await asyncio.to_thread(_encode_png, shot.png)

    # A task can stop, change attempt or lose permission during encoding. A matching
    # key is only a bandwidth hint and never bypasses any of these checks.
    row = await app.store.get_desktop_task(app.owner_id, task_id)
    if (not row or row["public_id"] != public_id or row["status"] != "running"
            or row["attempt"] != attempt or row.get("guest_chat_id") is not None):
        return None
    if not valid(await app.desktop_permissions.resolve("visit_site", shot.site) == "never"):
        return None
    return result


_current: ContextVar[Task | None] = ContextVar("desktop_inspection", default=None)


@contextmanager
def task(store: Store, row: dict):
    current = Task.from_row(store, row)
    key = (id(store), current.chat_id, current.task_id)
    _live[key] = current
    token = _current.set(current)
    try:
        yield current
    finally:
        if _live.get(key) is current:
            del _live[key]
        current.screen = None
        _current.reset(token)


async def record(kind: str, phase: str, outcome: str, artifact_kind: str | None = None,
                 reason: str | None = None) -> None:
    if (current := _current.get()) is not None:
        await current.record(kind, phase, outcome, artifact_kind, reason)


async def revised() -> None:
    clear_screen()
    await record("revision", "act", "changed")


async def retry(phase: str, reason: str) -> int | None:
    if (current := _current.get()) is not None:
        await current.retry(phase, reason)
        return current.attempt
    return None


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
