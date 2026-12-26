"""One question to an approved friend, and only their chosen answer back.

The owner asks in his DM (`message_chat` with `reply_by`). The message goes to the friend's DM by the same card, preview
and checks as any other, with buttons under it, and the wait starts once Telegram confirms the send (dom.store.questions).
Code alone brings the answer back: a tap by that friend on that message, or their reply to it that is exactly one of the
labels. The owner gets the label and his own question, never anything the friend typed, or one "no confirmed answer" at
the deadline. While a question waits, `Store.question_pending` keeps their words from reaching him by any automatic way.
No model call reads or writes an answer."""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone, tzinfo
from typing import TYPE_CHECKING

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

if TYPE_CHECKING:
    from aiogram.types import CallbackQuery

    from dom.cross_chat import CrossChat
    from dom.models import IncomingMessage, StoredMessage

log = logging.getLogger(__name__)

CALLBACK = "q"  # callback data: q:<question id>:<choice index, or PRIVATE>
PRIVATE = "x"
PRIVATE_LABEL = "Don't pass anything on"
REPORT_PREFIX = "question:"  # a report's `cross_chat.source_message`, one per question
CHOICES = ("Yes", "No", "Maybe")
MAX_TIMES, MAX_LABEL = 3, 24
SOONEST, LATEST = timedelta(minutes=5), timedelta(days=14)
# A reply that asks to hold off or pass nothing on. Read only to offer nothing: it is fine for it to match too much.
_STOP = re.compile(
    r"\b(?:wait|hold on|hang on|not yet|stop|never ?mind|scratch that|keep (?:it|this|that) (?:to yourself|between us))\b"
    r"|\b(?:do not|don't|dont|never)(?: \w+)? (?:answer|reply|respond|send|pass|forward|share|report)\b"
    r"|\b(?:do not|don't|dont|never)(?: \w+)? (?:tell (?:him|her|them)\b(?! (?:about|why|that|what))|let \w+ know\b)"
)
# What may follow the answer a longer reply opens with: punctuation, or a turn of the sentence.
_THEN = re.compile(r"(?:\s*[,.;:!\u2013\u2014]|\s+-\s|\s+(?:but|and|though|although)\b)")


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


# Recognise only a new, closed question with a separate, explicit reply deadline. A time in the
# question itself, a choice between alternatives or an earlier request must not switch the tool.
_BY = re.compile(
    r"(?:(?:please|pls|can you|could you|would you) )*ask (?P<who>[\w@'’-]+(?: [\w'’-]+){0,2}?)"
    r"(?P<link> (?:if|whether) |: )(?P<body>[^,.;?!\n]{1,320}?)[,.?! ]+"
    r"(?:i (?:need|want) (?:to know|an answer|a reply|a response)|let me know) (?:by|before) "
    r"(?:(?P<day>today|tomorrow) (?:at )?)?(?:noon|(?P<hour>\d{1,2})(?::(?P<minute>\d\d))?(?: ?(?P<half>[ap]m))?)"
    r"(?: (?P<after>today|tomorrow|tonight))?[.?!]?", re.I,
)
_OPEN_OR_MORE = re.compile(
    r"\b(?:what|when|where|why|how|which|who|or|and|either|also|then|instead|voice|video|group|tell|send|give|share|"
    r"cancel|stop|never mind|don['’]?t|do not)\b", re.I,
)


def reply_deadline(words: tuple[str, ...], tz: tzinfo, now: datetime) -> tuple[str, datetime] | None:
    """Return a name and UTC cutoff only when a Yes/No/Maybe reply will work."""
    if not words or any(re.search(
        r"[?:!]|\b(?:ask|tell|text|message|send|please|cancel|stop|don['’]?t|do not|never mind)\b", line, re.I,
    ) for line in words[:-1]):
        return None
    match = _BY.fullmatch(" ".join(words[-1].split()))
    if not match or _OPEN_OR_MORE.search(match["body"]) or (match["day"] and match["after"]):
        return None
    if match["link"] == ": " and not re.match(
        r"(?:can|could|do|does|did|is|are|will|would|have|has|should|shall|may)\b|"
        r"(?:dinner|lunch|breakfast|coffee) (?:on|at)\b",
        match["body"], re.I,
    ):
        return None
    hour = int(match["hour"] or 12)  # noon
    if half := match["half"]:
        if not 1 <= hour <= 12:
            return None
        hour = hour % 12 + (12 if half.lower() == "pm" else 0)
    elif match["hour"] and not match["minute"]:
        return None  # "by 6" has no unambiguous half of the day
    day = (match["day"] or match["after"] or "today").lower()
    local = now.astimezone(tz)
    if day == "tomorrow":
        local += timedelta(days=1)
    try:
        closing = local.replace(hour=hour, minute=int(match["minute"] or 0), second=0, microsecond=0)
        if closing.replace(fold=0).utcoffset() != closing.replace(fold=1).utcoffset():
            return None  # ambiguous or missing wall time
        closes, _ = spec(closing, None, tz, now)
    except ValueError:
        return None
    # At the exact minimum even one second spent drafting would make the required call impossible.
    return (match["who"], closes) if closes - now > SOONEST else None


def when(closes: datetime, tz: tzinfo) -> str:
    local = closes.astimezone(tz)
    return f"{local:%a} {local.day} {local:%b}, {local:%H:%M %Z}"


def message_text(question: str, choices: list[str], owner: str, closes: datetime, tz: tzinfo) -> str:
    """Exactly what the friend reads, and what the owner's card and preview show."""
    return (
        f"{question}\n\nTap an answer by {when(closes, tz)}: only that goes back to {owner}. You can also reply to "
        f"this message with just the answer ({', '.join(choices)}). Nothing else you type is passed on."
    )


def keyboard(question_id: int, choices: list[str], offered: int | None = None) -> InlineKeyboardMarkup:
    def button(label: str, key: object) -> InlineKeyboardButton:
        return InlineKeyboardButton(text=label, callback_data=f"{CALLBACK}:{question_id}:{key}")

    buttons = [button(label, index) for index, label in enumerate(choices)]
    rows = [buttons[:len(CHOICES)], buttons[len(CHOICES):], [button(PRIVATE_LABEL, PRIVATE)]]
    if offered is not None:  # the same press as that answer's own button
        rows.insert(0, [button(f"Send only “{choices[offered]}”", offered)])
    return InlineKeyboardMarkup(inline_keyboard=[row for row in rows if row])


def _buttons(question: dict) -> InlineKeyboardMarkup:
    """The buttons a sent question should show now."""
    if question["state"] == "open":
        return keyboard(question["id"], question["choices"], question["offered"])
    label = {"answered": f"Answered: {question['answer']}", "withheld": "Nothing passed on"}.get(question["state"], "Closed")
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=label, callback_data="noop")]])


def _plain(text: str) -> str:
    return " ".join(text.casefold().replace("\u2019", "'").split()).rstrip(".!")


def asks_to_hold(text: str) -> bool:
    return _STOP.search(_plain(text)) is not None


def opening_choice(text: str, choices: list[str]) -> int | None:
    """The one answer a longer reply plainly opens with ("Yes, but..."), or None: no other answer is named in the rest
    and nothing asks to hold off."""
    plain = _plain(text)
    if asks_to_hold(plain):
        return None
    for index, label in enumerate(choices):
        lead = _plain(label)
        if plain.startswith(lead) and (then := _THEN.match(plain, len(lead))):
            rest = plain[then.end():]
            if not any(re.search(rf"(?<!\w){re.escape(_plain(other))}(?!\w)", rest) for other in choices):
                return index
    return None


def typed_choice(text: str, choices: list[str]) -> int | None:
    """The label a typed reply is, when it is nothing but that label. Anything more is never read as an answer."""
    wanted = _plain(text)
    return next((index for index, label in enumerate(choices) if _plain(label) == wanted), None)


def answer_report(friend: str, question: str, answer: str) -> str:
    return f"{friend} answered: {answer}\nYour question: {question}"


def changed_report(friend: str, question: str) -> str:
    """The owner edited or removed the message they asked it in."""
    return f"I stopped waiting on {friend}: the message you asked me in changed. Ask again if you still want to know.\nYour question: {question}"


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

    async def typed(self, msg: IncomingMessage) -> bool:
        """A friend's own reply to the question message that is exactly one label counts as that tap; True when their
        message was only that. A longer one that opens with a label gets a button for that label alone. Nothing else is
        read as an answer: not an unlinked, quoted or forwarded one. Runs under the chat's ingest lock, so it only
        writes; the worker draws the buttons."""
        if msg.chat_type != "private" or msg.sender_id != msg.chat_id or msg.is_bot:
            return False
        waiting = [q for q in await self.store.live_questions(msg.chat_id) if q["state"] == "open"]
        if not waiting:
            return False
        if asks_to_hold(msg.text) and await self.store.drop_offers(msg.chat_id):
            self.cross_chat.wake()
        question = next((q for q in waiting if q["message_id"] == msg.reply_to), None)
        if question is None:
            return False
        own = not (msg.forwarded or msg.quoted or msg.media is not None)
        if own and (index := typed_choice(msg.text, question["choices"])) is not None:
            outcome, _ = await self.store.answer_question(
                question["id"], msg.chat_id, msg.sender_id, msg.reply_to, index, self.cross_chat.now(),
            )
            self.cross_chat.wake()
            return outcome == "answered"
        offered = opening_choice(msg.text, question["choices"]) if own else None
        if await self.store.offer_answer(question["id"], msg.reply_to, offered):
            self.cross_chat.wake()
        return False

    async def _answer(self, question_id: int, chat_id: int, user_id: int, message_id: int, choice: int | None) -> str:
        outcome, question = await self.store.answer_question(
            question_id, chat_id, user_id, message_id, choice, self.cross_chat.now(),
        )
        self.cross_chat.wake()
        if outcome == "answered":
            return f"Got it. Only “{question['answer']}” goes back."
        if outcome == "withheld":
            return "Okay, nothing goes back."
        return {"early": "One moment, then tap again.", "closed": "This question is closed."}.get(outcome, "not allowed")

    async def redraw(self) -> None:
        """Bring the buttons on sent questions up to what each has become."""
        for question in await self.store.stale_question_buttons():
            try:
                await self.app.bot.edit_message_reply_markup(
                    chat_id=question["chat_id"], message_id=question["message_id"], reply_markup=_buttons(question),
                )
            except Exception:  # a tap on a button left behind is refused anyway, and the worker must go on
                log.info("could not redraw the buttons of question %s", question["id"])
            await self.store.question_buttons_drawn(question["id"], question["buttons_due"])

    async def expire(self) -> bool:
        """Close what is past its deadline; True when something changed."""
        now = self.cross_chat.now()
        changed, unsent = await self.store.expire_questions(now)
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
        self.cross_chat.wake()
        return f"Stopped waiting on {title}. Their buttons are closed; a message already delivered stays there."

    async def waiting_lines(self) -> list[str]:
        tz = self.app.dispatch.presence.tz
        return [
            f'Waiting on {question["friend"]} until {when(datetime.fromisoformat(question["closes_at"]), tz)}: '
            f'"{question["question"]}"'
            for question in await self.store.live_questions()
        ]

    async def closed_note(self, chat_id: int, window: list[StoredMessage]) -> str:
        ids = [m.msg_id for m in window if m.chat_id == str(chat_id) and m.role == "assistant"
               and m.msg_id is not None and not m.is_deleted and not m.prompt_hidden]
        closed = await self.store.closed_question_messages(chat_id, ids)
        if not closed:
            return ""
        return (f"Questions in messages {', '.join(map(str, closed))} are already closed. "
                "Don't ask again or infer an answer from silence.")

    async def note(self, chat_id: int) -> str:
        """The friend's turn's note while a question waits on them."""
        now = self.cross_chat.now()
        if not await self.store.question_pending(chat_id, now):
            return ""
        active = [q for q in await self.store.live_questions(chat_id)
                  if q["state"] == "open" and datetime.fromisoformat(q["closes_at"]) > now]
        if not active:
            return (
                "<waiting_question>\nTreat earlier questions as closed. Don't ask again, suggest a tap, or infer "
                "an answer. Keep what they write here private. Don't tell the owner or promise to.\n</waiting_question>"
            )
        offered = [q["choices"][q["offered"]] for q in active if q["offered"] is not None]
        button = (
            f"A button to send only “{offered[0]}” is now under the question. If that is what they mean, say once that "
            "tapping it sends just that and nothing else they wrote.\n"
        ) if offered else ""
        return (
            "<waiting_question>\nThe message here with answer buttons is a question from your owner to them. "
            "Only a button tap, or their reply to that message with exactly one of its answers, goes back, and code "
            "handles that. Don't ask again or claim it was delivered. Nothing else they say goes to the owner: "
            "don't tell him anything, and don't promise to. If "
            "they seem to be answering in their own words, say once that the buttons send it. If they say wait, or not "
            "to share, just say okay.\n" + button + "</waiting_question>"
        )
