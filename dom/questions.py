"""One question to an approved friend, and only their chosen answer back.

The owner asks in his DM (`message_chat` with `reply_by`). The message goes to the friend's DM by the same card, preview
and checks as any other, with buttons under it, and the wait starts once Telegram confirms the send (dom.store.questions).
Code alone brings the answer back: a tap by that friend on that message, or their reply to it that is exactly one of the
labels. The owner gets the label and his own question, never anything the friend typed, or one "no confirmed answer" at
the deadline. While a question waits, `Store.question_pending` keeps their words from reaching him by any automatic way.
No model call reads or writes an answer."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone, tzinfo
from typing import TYPE_CHECKING

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

if TYPE_CHECKING:
    from aiogram.types import CallbackQuery

    from dom.cross_chat import CrossChat
    from dom.models import IncomingMessage

log = logging.getLogger(__name__)

CALLBACK = "q"  # callback data: q:<question id>:<choice index, or PRIVATE>
PRIVATE = "x"
PRIVATE_LABEL = "Don't pass anything on"
REPORT_PREFIX = "question:"  # a report's `cross_chat.source_message`, one per question
CHOICES = ("Yes", "No", "Maybe")
MAX_TIMES, MAX_LABEL = 3, 24
SOONEST, LATEST = timedelta(minutes=5), timedelta(days=14)


def spec(reply_by: object, times: object, tz: tzinfo, now: datetime) -> tuple[datetime, list[str]]:
    """The deadline (UTC) and the labels for a question, or ValueError in words for the model."""
    try:
        closes = datetime.fromisoformat(str(reply_by).strip())
    except ValueError:
        raise ValueError("Give reply_by as YYYY-MM-DD HH:MM, in the owner's time.") from None
    closes = (closes if closes.tzinfo else closes.replace(tzinfo=tz)).astimezone(timezone.utc)
    if not SOONEST <= closes - now <= LATEST:
        raise ValueError("reply_by must be between 5 minutes and 14 days from now.")
    if times is None:
        times = []
    if not isinstance(times, list) or len(times) > MAX_TIMES:
        raise ValueError(f"Give at most {MAX_TIMES} other times.")
    choices = list(CHOICES)
    for time in times:
        label = " ".join(time.split()) if isinstance(time, str) else ""
        if not 0 < len(label) <= MAX_LABEL or _plain(label) in map(_plain, [*choices, PRIVATE_LABEL]):
            raise ValueError(f"Each other time is a short distinct label of up to {MAX_LABEL} characters, like '8 pm'.")
        choices.append(label)
    return closes, choices


def when(closes: datetime, tz: tzinfo) -> str:
    local = closes.astimezone(tz)
    return f"{local:%a} {local.day} {local:%b}, {local:%H:%M %Z}"


def message_text(question: str, choices: list[str], owner: str, closes: datetime, tz: tzinfo) -> str:
    """Exactly what the friend reads, and what the owner's card and preview show."""
    return (
        f"{question}\n\nTap an answer by {when(closes, tz)}: only that goes back to {owner}. You can also reply to "
        f"this message with just the answer ({', '.join(choices)}). Nothing else you type is passed on."
    )


def keyboard(question_id: int, choices: list[str]) -> InlineKeyboardMarkup:
    def button(label: str, key: object) -> InlineKeyboardButton:
        return InlineKeyboardButton(text=label, callback_data=f"{CALLBACK}:{question_id}:{key}")

    buttons = [button(label, index) for index, label in enumerate(choices)]
    rows = [buttons[:len(CHOICES)], buttons[len(CHOICES):], [button(PRIVATE_LABEL, PRIVATE)]]
    return InlineKeyboardMarkup(inline_keyboard=[row for row in rows if row])


def _plain(text: str) -> str:
    return " ".join(text.casefold().split()).rstrip(".!")


def typed_choice(text: str, choices: list[str]) -> int | None:
    """The label a typed reply is, when it is nothing but that label. Anything more is never read as an answer."""
    wanted = _plain(text)
    return next((index for index, label in enumerate(choices) if _plain(label) == wanted), None)


def answer_report(friend: str, question: str, answer: str) -> str:
    return f"{friend} answered: {answer}\nYour question: {question}"


def no_answer_report(friend: str, question: str) -> str:
    """The same words for no reply and for a friend who chose not to pass anything on."""
    return f"No confirmed answer from {friend}.\nYour question: {question}"


def failed_report(friend: str, question: str, why: str | None) -> str:
    if why == "may not have been sent":
        lead = f"I couldn't confirm your question reached {friend}, so I'm not waiting for an answer."
    else:
        lead = f"Your question to {friend} didn't go out ({why or 'not sent'})."
    return f"{lead}\nYour question: {question}"


class Questions:
    """The running side: taps, typed replies, deadlines and the owner's cancel. Held by `CrossChat`."""

    def __init__(self, cross_chat: CrossChat):
        self.cross_chat = cross_chat
        self.app = cross_chat.app
        self.store = cross_chat.store

    async def tap(self, query: CallbackQuery, payload: str) -> str:
        """A button under a question, from whoever pressed it. The store checks it is that friend, in their DM, on the
        very message sent. Returns the toast."""
        number, _, key = payload.partition(":")
        message, user = query.message, query.from_user
        if message is None or message.chat.type != "private" or user.is_bot or not number.isdigit() or not (
            key == PRIVATE or key.isdigit()
        ):
            return "not allowed"
        return await self._answer(
            int(number), message.chat.id, user.id, message.message_id, None if key == PRIVATE else int(key),
        )

    async def typed(self, msg: IncomingMessage) -> None:
        """A friend's reply to the question message that is exactly one label counts as that tap. Anything else they
        write, a mixed or unlinked answer included, is never read as one."""
        if msg.chat_type != "private" or msg.sender_id != msg.chat_id or msg.is_bot or msg.forwarded \
                or msg.media is not None or msg.reply_to is None:
            return
        for question in await self.store.live_questions(msg.chat_id):
            if question["message_id"] == msg.reply_to and question["state"] == "open":
                if (index := typed_choice(msg.text, question["choices"])) is not None:
                    await self._answer(question["id"], msg.chat_id, msg.sender_id, msg.reply_to, index)
                return

    async def _answer(self, question_id: int, chat_id: int, user_id: int, message_id: int, choice: int | None) -> str:
        outcome, question = await self.store.answer_question(
            question_id, chat_id, user_id, message_id, choice, self.cross_chat.now(),
        )
        if outcome == "answered":
            self.cross_chat.wake()
            await self._close_buttons(question, f"Answered: {question['answer']}")
            return f"Got it. Only “{question['answer']}” goes back."
        if outcome == "withheld":
            await self._close_buttons(question, "Nothing passed on")
            return "Okay, nothing goes back."
        return {"early": "One moment, then tap again.", "closed": "This question is closed."}.get(outcome, "not allowed")

    async def _close_buttons(self, question: dict, label: str) -> None:
        if question["message_id"] is None:
            return
        try:
            await self.app.bot.edit_message_reply_markup(
                chat_id=question["chat_id"], message_id=question["message_id"],
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=label, callback_data="noop")]]),
            )
        except Exception:  # a tap on a button left behind is refused anyway, and the worker must go on
            log.info("could not close the buttons of question %s", question["id"])

    async def expire(self) -> bool:
        """Close what is past its deadline; True when something changed."""
        now = self.cross_chat.now()
        sent, unsent = await self.store.expire_questions(now)
        for question in sent:
            await self._close_buttons(question, "Closed")
        changed = bool(sent)
        for question in unsent:
            row = await self.store.cross_chat_item(question["delivery_id"])
            if row is None or row["status"] in ("sent", "dropped"):
                await self.store.close_unsent_question(question["id"], now)
                changed = True
            elif row["status"] != "sending":  # one going out now opens, then closes on the next pass
                changed |= await self.store.change_cross_chat(
                    row["id"], row["status"], "dropped", now.isoformat(),
                    reason="expired" if row["status"] == "awaiting_approval" else "the deadline passed",
                )
                await self.app.proposals.settle_cards()
        return changed

    async def next_close(self) -> datetime | None:
        """The soonest deadline still ahead, so the worker wakes for it."""
        now = self.cross_chat.now()
        for question in await self.store.live_questions():
            if (closes := datetime.fromisoformat(question["closes_at"])) > now:
                return closes
        return None

    async def cancel(self, chat: object) -> str:
        """The owner stops waiting on one friend (`between_chats` `cancel_question`)."""
        target, title = await self.cross_chat.resolve_chat(chat)
        cancelled = await self.store.cancel_questions(target, self.cross_chat.now())
        if not cancelled:
            raise ValueError(f"No question is waiting on {title}.")
        for question in cancelled:
            await self.cross_chat.withdraw(question["delivery_id"])
            await self._close_buttons(question, "Closed")
        return f"Stopped waiting on {title}. Their buttons are closed; a message already delivered stays there."

    async def waiting_lines(self) -> list[str]:
        tz = self.app.dispatch.presence.tz
        return [
            f'Waiting on {question["friend"]} until {when(datetime.fromisoformat(question["closes_at"]), tz)}: '
            f'"{question["question"]}"'
            for question in await self.store.live_questions()
        ]

    async def note(self, chat_id: int) -> str:
        """The friend's turn's note while a question waits on them."""
        if not await self.store.question_pending(chat_id, self.cross_chat.now()):
            return ""
        return (
            "<waiting_question>\nThe message here with answer buttons is a question from your owner to them. "
            "Only a button tap, or their reply to that message with exactly one of its answers, goes back, and code "
            "does that. Nothing else they say goes to the owner: don't tell him anything, and don't promise to. If "
            "they seem to be answering in their own words, say once that the buttons send it. If they say wait, or not "
            "to share, just say okay.\n</waiting_question>"
        )
