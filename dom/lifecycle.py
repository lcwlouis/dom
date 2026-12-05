"""The owner's plain notices when Dom stops and when he comes back (`lifecycle_notices`).

Code writes them, never a model, and they go only to the owner's private chat, each with an event in his history.
Nothing here raises into start or shutdown, and a send gets at most SEND_TIMEOUT seconds.

Two kv rows tell the next start what happened. RUNNING_KEY is set while Dom runs and removed by a stop that was asked
for, so finding it at start means the last run ended some other way (a crash, a kill, a power cut). VERSION_KEY is the
version that ran last.
"""

from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path
from typing import TYPE_CHECKING

from dom import release
from dom._version import VERSION

if TYPE_CHECKING:
    from dom.telegram.handlers import App

log = logging.getLogger("dom.lifecycle")

SEND_TIMEOUT = 3.0
# `dom deploy` writes its pending state just before it stops the service; an older one was left by a deploy that died.
UPDATE_STOP_WINDOW = 300.0
RUNNING_KEY = "lifecycle:running"
VERSION_KEY = "lifecycle:version"
EVENT = "System notice for the owner: {notice}. Background only; there is no need to bring it up."


def _update_target(home: Path) -> str | None:
    """The tag a deploy is stopping this run for, if one is."""
    try:
        if time.time() - (home / release.STATE).stat().st_mtime > UPDATE_STOP_WINDOW:
            return None
    except OSError:
        return None
    state = release.read_state(home) or {}
    tag = state.get("tag")
    if state.get("status") != "pending" or not isinstance(tag, str) or not release.TAG.fullmatch(tag):
        return None
    return None if tag == VERSION else tag  # already on that tag: the deploy is stopping it again, to roll back


def shutdown_reason(app: App) -> str:
    """Why Dom is stopping, as far as he can tell: a service manager's stop and its restart send the same signal."""
    if app.restart_requested:
        return "restarting"
    tag = _update_target(app.home.root)
    return f"updating to {tag}" if tag else "stopped"


async def _tell(app: App, notice: str) -> None:
    if not app.config.lifecycle_notices or app.owner_id is None:
        return
    try:
        await app.store.record_owner_event(EVENT.format(notice=notice))
    except Exception:
        log.warning("could not record a lifecycle notice", exc_info=True)
    await app.bot.send_message(app.owner_id, f"⏻ {notice}")


async def announce(app: App, notice: str) -> None:
    """Send one notice to the owner and note it in his history. Never raises."""
    try:
        async with asyncio.timeout(SEND_TIMEOUT):
            await _tell(app, notice)
    except Exception as exc:  # the type only: a network error's text can carry the request URL, token included
        log.warning("could not send a lifecycle notice (%s)", type(exc).__name__)


async def mark_started(app: App, version: str = VERSION) -> str | None:
    """Mark Dom as running and return the notice this start owes the owner, if any: the last run was not stopped on
    request, or another version ran it. Never raises."""
    try:
        unexpected = await app.store.kv_get(RUNNING_KEY) is not None
        previous = await app.store.kv_get(VERSION_KEY)
        values = {RUNNING_KEY: "1"}
        if version != "unknown":
            values[VERSION_KEY] = version
        await app.store.kv_set_many(values)
    except Exception:
        log.warning("could not mark Dom as running", exc_info=True)
        return None
    changed = version != "unknown" and previous not in (None, version)
    if unexpected:
        return f"Dom is back on {version} after an unexpected stop" if changed else "Dom is back after an unexpected stop"
    return f"Dom is back on {version}" if changed else None


async def stopping(app: App) -> None:
    """A stop that was asked for: clear the running mark and tell the owner why, once per process. Never raises."""
    if app.shutdown_announced:
        return
    app.shutdown_announced = True
    try:  # first, so a kill during the rest of the shutdown does not read as an unexpected stop
        async with asyncio.timeout(SEND_TIMEOUT):
            await app.store.kv_delete(RUNNING_KEY)
    except Exception:
        log.warning("could not clear the running mark", exc_info=True)
    try:
        reason = shutdown_reason(app)
    except Exception:
        log.warning("could not tell why Dom is stopping", exc_info=True)
        reason = "stopped"
    await announce(app, f"Dom is shutting down ({reason})")
