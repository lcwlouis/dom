"""Tell the owner, once, when the studio has answered but refused every job for a day.

A studio that is off has its own note (dom.studio.profile). One that is on but never has room looks fine from outside:
each refusal costs a cloud backup, or media that never comes, and nothing adds them up. So the two clients that send it
jobs count what came of them, and the maintenance loop keeps the run of refusals in `kv`, across restarts."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

if TYPE_CHECKING:
    from dom.telegram.handlers import App

log = logging.getLogger(__name__)
KEY = "studio:refusing"  # {since, count, reason, told} from the first refusal after the last job done
REFUSING_AFTER = timedelta(hours=24)
MIN_REFUSED = 3  # one bad job yesterday and one today say little
SERVICES_PAGE = "/app/system?section=services"
WHY = {
    "low_memory": ("not enough free memory", "Close something on that computer, or restart Studio there."),
    "worker_failed": ("its model failed", "Restart Studio on that computer, and look at its log if it goes on."),
    "busy": ("its queue was full", "Restart Studio on that computer if nothing else is using it."),
    "timeout": ("it took too long", "Restart Studio on that computer if nothing else is using it."),
    "token": ("it didn't accept Dom's token", "Save the token again under Services."),
    "not_allowed": ("it didn't allow the request", "Check Studio's settings on that computer."),
}
OTHER = ("it gave no clear reason", "Look at Studio's log on that computer.")


class JobRun:
    """What came of the jobs one client sent since the loop last looked."""

    def __init__(self) -> None:
        self._done = False
        self._refused: list[str] = []

    def done(self) -> None:
        self._done = True
        self._refused.clear()

    def refused(self, reason: str) -> None:
        if reason != "invalid_request":  # that one's own fault
            self._refused.append(reason)

    def take(self) -> tuple[bool, list[str]]:
        taken = self._done, self._refused
        self._done, self._refused = False, []
        return taken


def _origin(url: str) -> tuple[str, str]:
    parts = urlsplit(url)
    return parts.scheme, parts.netloc.lower()


def _runs(app: App) -> list[JobRun]:
    """The studio's own jobs, and the voice notes it turns into text when speech-to-text points at it."""
    runs = [app.studio.jobs]
    if app.stt is not None and _origin(app.stt.base_url) == _origin(app.studio.config.base_url):
        runs.append(app.stt.jobs)
    return runs


def _stored(text: str | None) -> dict | None:
    try:
        state = json.loads(text) if text else None
        return {"since": datetime.fromisoformat(state["since"]), "count": int(state["count"]),
                "reason": str(state["reason"]), "told": bool(state["told"])} if state else None
    except (KeyError, TypeError, ValueError):
        return None


async def tell_owner_if_refusing(app: App) -> None:
    if app.studio is None or app.owner_id is None:
        return
    taken = [run.take() for run in _runs(app)]
    done, refused = any(was for was, _ in taken), [reason for _, reasons in taken for reason in reasons]
    if not done and not refused:
        return
    state, now = _stored(await app.store.kv_get(KEY)), app.dispatch.now()
    if done:
        if state is not None and state["told"]:
            await app.store.record_owner_event_once(
                f"studio-working:{state['since'].isoformat()}", "The studio takes jobs again.")
        state = None
    if refused:
        state = state or {"since": now, "count": 0, "told": False}
        state["count"] += len(refused)
        state["reason"] = refused[-1]
        if not state["told"] and state["count"] >= MIN_REFUSED and now - state["since"] >= REFUSING_AFTER:
            state["told"] = await _tell(app, state)
    if state is None:
        await app.store.kv_delete(KEY)
    else:
        await app.store.kv_set(KEY, json.dumps(state | {"since": state["since"].isoformat()}))


async def _tell(app: App, state: dict) -> bool:
    """True once the owner's DM has it; else the next refusal tries again."""
    from dom.notice import send_notice

    since = f"{state['since'].astimezone(app.dispatch.now().tzinfo):%a %d %b, %H:%M}"
    why, remedy = WHY.get(state["reason"], OTHER)
    try:
        await app.store.record_owner_event_once(
            f"studio-refusing:{state['since'].isoformat()}",
            f"The studio is on, but has refused every job since {since} ({state['count']} so far). Last time: {why}.",
        )
        await send_notice(
            app, app.owner_id, "Studio is on, but not taking any jobs",
            [f"It has refused all {state['count']} since {since}. Last time: {why}.", remedy,
             "Until then Dom uses a cloud backup where you set one up, which can cost money."],
            path=SERVICES_PAGE, disable_notification=True,
        )
    except Exception as error:  # the type only: a network error's text can carry the request URL, token included
        log.warning("could not tell the owner the studio refuses every job (%s)", type(error).__name__)
        return False
    return True
