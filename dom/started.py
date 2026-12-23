"""What Dom starts on his own (openers, goal check-ins, follow-ups), and the owner's say on each: Good, or Not this.

Not this drops the one topic, in the one chat it was sent to: Dom doesn't start on it there again, and still talks about it
when someone else brings it up. It changes no limit and no switch. In the owner's DM the two buttons sit under the
message; what went to a group or a friend is rated on the dashboard's Between chats page only, so nobody there sees it.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import TYPE_CHECKING
from xml.sax.saxutils import escape

from aiogram.exceptions import TelegramAPIError
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from dom.telegram import executor

if TYPE_CHECKING:
    from dom.telegram.handlers import App

log = logging.getLogger(__name__)
CALLBACK = "started"  # callback data: started:<verdict>:<id>
VERDICTS = {"good": "Good", "not_this": "Not this"}
SETTLED = {"good": "Good one", "not_this": "Won't start on this again"}
TOPIC_CHARS = 200
MOST_TURNED_DOWN = 30  # topics one note or question carries, newest first
MOST_LIKED = 3
LOG_SIZE = 12
TURNED_DOWN_NOTE = (
    "\nYou were asked not to start on these here again:\n{topics}\nIf you write, make it about something else, not the "
    "same topic in other words; with nothing else to say, choose no_response. Never mention this list."
)
LIKED_NOTE = (
    "\nThese openings of yours went down well here. They show the kind of thing that is welcome; never repeat them:\n"
    "{openings}"
)


def topic(row: dict) -> str:
    """What one was about: a follow-up's gist, else what Dom wrote."""
    words = " ".join((row["gist"] or row["text"] or "").split())
    return words if len(words) <= TOPIC_CHARS else words[: TOPIC_CHARS - 1] + "…"


class Sending:
    """One message Dom starts, as its parts go out: `sent` after each recorded part, `offer` once it is all out. Neither
    raises: a rating that can't be kept never stops a message."""

    def __init__(self, started: Started, kind: str, chat_id: int, mind_id: int | None, goal_id: int | None):
        self._started, self._kind, self._chat = started, kind, chat_id
        self._mind, self._goal = mind_id, goal_id
        self._id: int | None = None
        self._last: int | None = None
        self._offered = False

    async def sent(self, msg_id: int) -> None:
        store = self._started.app.store
        try:
            if self._id is None:
                self._id = await store.add_started(
                    self._kind, self._chat, self._started.now(), mind_id=self._mind, goal_id=self._goal,
                )
            await store.add_started_part(self._id, self._chat, msg_id)
            self._last = msg_id
        except Exception:
            log.exception("could not note what Dom started in chat %s", self._chat)

    def after(self, on_sent: Callable[[int], Awaitable[None]]) -> Callable[[int], Awaitable[None]]:
        """`sent` once `on_sent` has had the part."""
        async def both(msg_id: int) -> None:
            await on_sent(msg_id)
            await self.sent(msg_id)

        return both

    async def offer(self) -> None:
        """Good and Not this under the last part, in the owner's DM only, and only when it has words to be about."""
        if self._offered or self._id is None or self._last is None or self._chat != self._started.app.owner_id:
            return
        try:
            row = await self._started.app.store.started(self._id)
            if row is None or not topic(row):
                return
            self._offered = True
            if await self._started.set_buttons(self._last, self._id, None):
                await self._started.app.store.set_started_buttons(self._id, self._last)
        except Exception:
            log.exception("could not offer the buttons on what Dom started")


class Started:
    def __init__(self, app: App):
        self.app = app

    def now(self) -> datetime:
        return self.app.dispatch.now()

    def sending(self, kind: str, chat_id: int, *, mind_id: int | None = None, goal_id: int | None = None) -> Sending:
        return Sending(self, kind, chat_id, mind_id, goal_id)

    async def turned_down(self, *chats: int | None) -> list[str]:
        """The topics Dom may not start on in these chats, newest first."""
        rows = await self.app.store.rated_started(
            [chat for chat in chats if chat is not None], "not_this", MOST_TURNED_DOWN,
        )
        return [topic(row) for row in rows]

    async def opener_note(self, chat_id: int, turned_down: list[str]) -> str:
        """What an opener's note adds: the topics turned down here, and the openers that went down well."""
        note = ""
        if turned_down:
            note += TURNED_DOWN_NOTE.format(topics="\n".join(f"<topic>{escape(text)}</topic>" for text in turned_down))
        good = await self.app.store.rated_started([chat_id], "good", MOST_TURNED_DOWN)
        if liked := [topic(row) for row in good if row["kind"] == "opener"][:MOST_LIKED]:
            note += LIKED_NOTE.format(openings="\n".join(f"<opening>{escape(text)}</opening>" for text in liked))
        return note

    async def rate(self, started_id: int, verdict: str | None) -> tuple[bool, str]:
        """The owner's say (None takes it back): whether it was kept, and what to tell him."""
        store = self.app.store
        row = await store.started(started_id)
        if row is None or (verdict is not None and not topic(row)):
            return False, "That message is gone, so there is nothing to rate."
        if not await store.rate_started(started_id, verdict, self.now()):
            return False, "That message is gone, so there is nothing to rate."
        if row["buttons_msg_id"] is not None:
            await self.set_buttons(row["buttons_msg_id"], started_id, verdict)
        if verdict is None:
            return True, "Taken back."
        if verdict == "good":
            return True, "Good to know."
        if row["goal_id"] is not None and await self._stop_checkins(row["goal_id"]):
            return True, "I won't check in on this goal again. Its check-ins are off on the Goals page."
        return True, "I won't start on this again. You can take it back on the Between chats page."

    async def _stop_checkins(self, goal_id: int) -> bool:
        """A goal's check-ins run on its own rhythm: Not this on one turns that off, where the owner can see it."""
        goal = await self.app.store.get_goal(goal_id)
        if goal is None or goal["status"] != "active" or not goal["check_in_rhythm"]:
            return False
        await self.app.goals.update(goal_id, check_in_rhythm="")
        return True

    async def set_buttons(self, msg_id: int, started_id: int, verdict: str | None) -> bool:
        if verdict is None:
            row = [InlineKeyboardButton(text=label, callback_data=f"{CALLBACK}:{key}:{started_id}")
                   for key, label in VERDICTS.items()]
        else:
            row = [InlineKeyboardButton(text=SETTLED[verdict], callback_data="noop")]
        try:
            await executor.retry_telegram(
                lambda: self.app.bot.edit_message_reply_markup(
                    chat_id=self.app.owner_id, message_id=msg_id,
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[row]),
                ),
                sleep=self.app.sleep,
            )
        except TelegramAPIError:
            log.info("could not change the buttons of message %s", msg_id)
            return False
        return True
