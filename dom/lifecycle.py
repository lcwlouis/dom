"""The owner's plain notices when Dom stops and when he comes back (`lifecycle_notices`).

Code writes them, never a model, and they go only to the owner's private chat, each with an event in his history.
Nothing here raises into start or shutdown, and a send gets at most SEND_TIMEOUT seconds.

Two kv rows tell the next start what happened. RUNNING_KEY is set while Dom runs and removed by a stop that was asked
for, so finding it at start means the last run ended some other way (a crash, a kill, a power cut). VERSION_KEY is the
version that ran last. ASK_FIRST_RAN is the version that last ran knowing Ask first (`reset_ask_first`).
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from dom import access, release
from dom._version import VERSION

if TYPE_CHECKING:
    from dom.telegram.handlers import App

log = logging.getLogger("dom.lifecycle")

SEND_TIMEOUT = 3.0
# `dom deploy` writes its pending state just before it stops the service; an older one was left by a deploy that died.
UPDATE_STOP_WINDOW = 300.0
RUNNING_KEY = "lifecycle:running"
VERSION_KEY = "lifecycle:version"
ASK_FIRST_RAN = "ask_first:ran"
PENDING = "pending:"  # + what Ask first's reset is removing: ASK_FIRST_RAN while it is not settled
ASK_FIRST_LABELS = {"openers_groups": "Start conversations in groups", "openers_friends": "Start conversations in friends’ DMs"}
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


def restart_refusal(app: App) -> str | None:
    """Why stopping now (the dashboard's Restart or /update) would lose something the owner is in the middle of, or
    None. In-memory state only: a desktop task, its log-in handoff or step budget card, an approval card, and the model
    switch and T3 send cards are all lost on exit; waiting proposals live in the database and survive."""
    fleet = app.desktop_worker
    for lane in list(getattr(fleet, "lanes", {}).values()) if fleet is not None else []:
        worker = lane.worker
        if worker.in_handoff():
            return "A desktop task is waiting for you to log in. Finish or cancel it first."
        if getattr(worker, "_budget_ask", None) is not None:
            return "A desktop task is asking for more steps. Answer its card first."
        if worker.busy():
            return "A desktop task is running. Wait for it to finish or cancel it first."
    perms = getattr(app, "desktop_permissions", None)
    if perms is not None and perms.has_pending():
        return "An approval card is waiting for your answer. Answer it first."
    if app.dispatch.escalation.pending:
        return "A model switch card is waiting for your answer. Answer it first."
    bridge = getattr(app, "t3", None)
    if bridge is not None and getattr(bridge, "pending", None):
        return "A T3 Code message is waiting for you to confirm it. Confirm or cancel it first."
    return None


async def close_for_stop(app: App) -> str | None:
    """Decide a stop the owner asked for (the dashboard's Restart, /update). Admission closes first
    (`restart_requested`), then any desktop task part-way through being admitted (each holds its worker's `control`
    while it starts) is waited out, so the check sees everything that will run. Returns the refusal with admission
    open again, or None with it closed. The caller holds `app.restart_gate`."""
    app.restart_requested = True
    try:
        fleet = app.desktop_worker
        for lane in list(getattr(fleet, "lanes", {}).values()) if fleet is not None else []:
            if (control := getattr(lane.worker, "control", None)) is not None:
                async with control:
                    pass
        reason = restart_refusal(app)
    except BaseException:
        app.restart_requested = False
        raise
    if reason is not None:
        app.restart_requested = False
    return reason


def shutdown_reason(app: App) -> str:
    """Why Dom is stopping, as far as he can tell: a service manager's stop and its restart send the same signal."""
    if app.restart_requested:
        return "restarting"
    tag = _update_target(app.home.root)
    return f"updating to {tag}" if tag else "stopped"


async def _tell(app: App, notice: str, always: bool) -> None:
    if (not always and not app.config.lifecycle_notices) or app.owner_id is None:
        return
    try:
        await app.store.record_owner_event(EVENT.format(notice=notice))
    except Exception:
        log.warning("could not record a lifecycle notice", exc_info=True)
    await app.bot.send_message(app.owner_id, f"⏻ {notice}")


async def announce(app: App, notice: str, *, always: bool = False) -> None:
    """Send one notice to the owner and note it in his history; `always` even with `lifecycle_notices` off, for one
    that changed what Dom may do. Never raises."""
    try:
        async with asyncio.timeout(SEND_TIMEOUT):
            await _tell(app, notice, always)
    except Exception as exc:  # the type only: a network error's text can carry the request URL, token included
        log.warning("could not send a lifecycle notice (%s)", type(exc).__name__)


@dataclass(frozen=True)
class AskFirstReset:
    """What `reset_ask_first` did: the notice it owes the owner, and whether it is settled, so `mark_started` may
    record this version as the one that last ran knowing Ask first (not while keys are still to be removed)."""

    notice: str | None = None
    settled: bool = True


async def reset_ask_first(app: App, version: str = VERSION) -> AskFirstReset:
    """Ask first does not survive a release that could not see it (K2 design §7.2, "Rolling forward again").

    ASK_FIRST_RAN is the version that last ran knowing Ask first, VERSION_KEY the one that ran last of all; both are
    written together by `mark_started`, so a stop between them can't leave them apart. When they differ, another
    release ran in between: an older one, where turning a switch on and off again leaves `[ask_first]` to revive a
    level the owner had left. Its keys are removed then, so what they named reads its own switch (fail closed: Off,
    or Allow if the owner turned the switch on there), and the notice says which. Called at start before anything reads
    a level, and before `mark_started` moves VERSION_KEY on.

    Before the keys are removed ASK_FIRST_RAN becomes PENDING (no version is spelled so) with what they named, and only
    `mark_started` moves it on once the reset is settled: a write that failed, or a stop before `mark_started`, is
    tried again at the next start, and the notice is still owed. It also resets after a downgrade that changed nothing,
    and it misses a hand edit made while Dom was stopped; both are accepted. Never raises."""
    from dom.web.model_settings import _snapshot, save_values

    try:
        ran, previous = await app.store.kv_get(ASK_FIRST_RAN), await app.store.kv_get(VERSION_KEY)
        pending = ran is not None and ran.startswith(PENDING)
        if not pending and (ran is None or previous is None or ran == previous):
            return AskFirstReset()
        owed = ran.removeprefix(PENDING).split(",") if pending else []
        asked = access.named(app.config)
        cleared = tuple(capability for capability in access.ASK_FIRST if capability in owed or capability in asked)
        if asked:
            await app.store.kv_set(ASK_FIRST_RAN, PENDING + ",".join(cleared))  # first: a failed write is tried again
            app.config = access.without_asks(app.config)  # its own switch at once, whatever happens to the write
            snapshot = await asyncio.to_thread(_snapshot, app.config.home)
            await save_values(
                app, snapshot.revision, {("ask_first", capability): None for capability in asked},
                lambda saved: {}, "config.toml could not be changed",
            )
        if pending and version == "unknown":  # mark_started records no unknown version: nothing is owed after this
            await app.store.kv_delete(ASK_FIRST_RAN)
    except Exception:
        log.warning("could not reset Ask first after another release ran", exc_info=True)
        return AskFirstReset(settled=False)
    if not cleared:
        return AskFirstReset()
    now = "; ".join(
        f"“{ASK_FIRST_LABELS[capability]}” is now {'Allow' if access.level(app.config, capability) == 'allow' else 'Off'}"
        for capability in cleared
    )
    return AskFirstReset(
        f"Another Dom release ran since this one last did, so Ask first was cleared: {now}. Set it again in Settings"
    )


async def mark_started(app: App, version: str = VERSION, *, ask_first_settled: bool = True) -> str | None:
    """Mark Dom as running and return the notice this start owes the owner, if any: the last run was not stopped on
    request, or another version ran it. The version is recorded as the one that ran last and, unless Ask first's
    reset is still pending (`reset_ask_first`), as the one that last ran knowing Ask first, in one write. Never
    raises."""
    try:
        unexpected = await app.store.kv_get(RUNNING_KEY) is not None
        previous = await app.store.kv_get(VERSION_KEY)
        values = {RUNNING_KEY: "1"}
        if version != "unknown":
            values[VERSION_KEY] = version
            if ask_first_settled:
                values[ASK_FIRST_RAN] = version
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
