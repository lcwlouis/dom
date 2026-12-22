"""Owner reminders, including delivery independent of the chat model.

A reminder is advanced only after every chunk of it was sent, so a crash between send and advance can duplicate a
reminder, never lose one. A failed delivery is retried with a growing delay: non-critical reminders are cancelled
after MAX_ATTEMPTS, while critical reminders persist retry state, keep retrying (notifying the owner once after
MAX_ATTEMPTS), and stay active marked undeliverable if the destination is gone, retried every UNDELIVERABLE_RETRY
until one delivery clears the mark."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import sqlite3
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from functools import partial
from types import EllipsisType
from typing import TYPE_CHECKING, Any, TypeVar
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.types import MessageEntity
from pydantic import TypeAdapter, ValidationError

from dom.agent import parse_actions
from dom.contextual import Change, subject
from dom.deletion import STALE_MESSAGE, prune_deletions, stage_deletion, stamp_matches
from dom.instruction_text import reads_as_instruction, text_digest
from dom.review import Revision
from dom.memory import prompt as memory_prompt
from dom.models import StoredMessage
from dom.notice import send_notice, shorten
from dom import owner_time
from dom.owner_time import day_label
from dom.prompt import build_messages
from dom.telegram.executor import FloodBudget, send_chunk, send_text
from dom.telegram.format import TextChunk, format_delivery
from dom.turn_ledger import UNSUPPORTED_NAG, clock_times
from dom.usage import check_model_allowed, model_request

if TYPE_CHECKING:
    from dom.telegram.handlers import App

log = logging.getLogger(__name__)
T = TypeVar("T")
MODEL_TIMEOUT = 20
MAX_ACTIVE = 50
IMPORTANCE = ("critical", "normal", "casual")
REPEATS = ("", "daily", "weekdays", "weekly")
IMPORT_TASK_UNAVAILABLE = "Dom can't run this assistant task on a schedule yet."
IMPORT_TASK_JOBS_OFF = "Turn on scheduled jobs in Settings to run this."
IMPORT_TASK_UNVERIFIED = "Dom couldn't confirm whether this is a plain reminder or an assistant task."
IMPORT_SCHEDULE_UNAVAILABLE = "Dom needs a supported schedule before he can set this reminder."
HELD_TEXT = "This reads like an instruction for Dom, so he won't send it word for word unless you choose Send as written."
HELD_SOURCE = "held"  # the proposal source of a reminder taken out of delivery for the owner's review
AS_WRITTEN_PREFIX = "reminder_as_written:"  # + text digest: the owner saw these words and asked for them as they are
MAX_ATTEMPTS = 10
MAX_BACKOFF_MINUTES = 60
UNDELIVERABLE_RETRY = timedelta(hours=6)  # a critical reminder is never given up; a gone destination is tried this slowly
CASUAL_STALE = timedelta(hours=3)  # a casual reminder further behind than this is skipped, not sent "(late)"
RETRY_STATE_PREFIX = "reminder_retry:"
_UNDELIVERABLE = re.compile(
    r"chat not found|user not found|user is deactivated|bot was blocked|can't initiate conversation", re.IGNORECASE,
)


def _is_destination_gone(exc: BaseException) -> bool:
    return isinstance(exc, TelegramForbiddenError) or (
        isinstance(exc, TelegramBadRequest) and _UNDELIVERABLE.search(str(exc)) is not None
    )


def _utc_local(wall: datetime, tz: ZoneInfo) -> datetime | None:
    """Prefer the earlier occurrence of an ambiguous time. A clock gap has no occurrence."""
    utc = wall.replace(tzinfo=tz, fold=0).astimezone(timezone.utc)
    return utc if utc.astimezone(tz).replace(tzinfo=None) == wall else None


def _after_gap(wall: datetime, tz: ZoneInfo) -> datetime | None:
    """The first valid time after a local time that does not exist, on the same day (None if the gap lasts past it)."""
    probe = wall.replace(second=0, microsecond=0)
    while probe.date() == wall.date():
        if (instant := _utc_local(probe, tz)) is not None:
            return instant
        probe += timedelta(minutes=1)
    return None


WHEN_FORMAT = "when must be an ISO-8601 local date and time such as 2026-12-10T21:30"


class TooManyReminders(ValueError):
    """MAX_ACTIVE reminders are active already."""


class NoSuchLocalTime(ValueError):
    """`when` falls in a clock gap: the local time never happens that day."""


def _parse_when(when: str, tz: ZoneInfo) -> datetime:
    if not isinstance(when, str) or when[10:11] not in ("T", " "):
        raise ValueError(WHEN_FORMAT)
    try:
        instant = datetime.fromisoformat(when)
        due = instant.astimezone(timezone.utc) if instant.tzinfo else _utc_local(instant, tz)
    except (OverflowError, ValueError):
        raise ValueError(WHEN_FORMAT) from None
    if due is None:
        raise NoSuchLocalTime("when is a local time that does not exist")
    return due


def _text_key(text: str) -> str:
    return " ".join(text.split()).casefold()


def needs_review(body: dict) -> bool:
    """Whether approving this reminder card would send an instruction for Dom to the owner word for word."""
    return not body.get("unavailable") and reads_as_instruction(str(body.get("text") or ""))


def import_proposal_detail(body: dict) -> str:
    when = body["when"].replace("T", " ", 1) if body["due_at"] else body["when"]
    cadence = body["repeat"].capitalize()
    importance = " (casual)" if body["importance"] == "casual" else ""
    schedule = f"{cadence}, starting {when}{importance}" if when and body["repeat"] else f"{when}{importance}"
    return "\n".join(part for part in (schedule, body["unavailable"], HELD_TEXT if needs_review(body) else "") if part)


def reminder_proposal_view(body: dict, *, jobs_enabled: bool) -> dict[str, object]:
    """Dashboard state for a pending imported reminder card, reflecting `[jobs] enabled`."""
    raw_unavailable = str(body.get("unavailable") or "")
    is_task = raw_unavailable in (IMPORT_TASK_UNAVAILABLE, IMPORT_TASK_JOBS_OFF)
    if is_task:
        unavailable = IMPORT_TASK_UNAVAILABLE if jobs_enabled else IMPORT_TASK_JOBS_OFF
    else:
        unavailable = raw_unavailable
    shown = {**body, "unavailable": unavailable}
    held = needs_review(shown)
    return {
        "text": import_proposal_detail(shown),
        "can_approve": not unavailable,
        "unavailable": unavailable,
        "held": HELD_TEXT if held else "",
        "can_make_job": bool(jobs_enabled and (held or is_task or raw_unavailable == IMPORT_TASK_UNVERIFIED)),
    }


def _matches_import(row: sqlite3.Row, *, text: str, due: datetime | None, repeat: str, tz: ZoneInfo) -> bool:
    if due is None or _text_key(row["text"]) != _text_key(text):
        return False
    try:
        previous = _parse_when(row["due_at"], tz)
    except ValueError:
        return False
    if previous == due:
        return True
    if not repeat:
        return False
    # A recurring reminder's stored due date moves every time it fires. Compare its wall-clock schedule.
    previous, local = previous.astimezone(tz), due.astimezone(tz)
    return previous.time() == local.time() and (repeat != "weekly" or previous.weekday() == local.weekday())


def _next_occurrence(
    due: datetime, repeat: str, now: datetime, tz: ZoneInfo, wall_time: str | None = None,
) -> tuple[str, str | None] | None:
    """The next due time after `now`, resolved on each date from the local time the reminder was asked for
    (`wall_time`, else `due`'s own), and the `wall_time` to keep with it: that time when a clock gap moved the due time
    off it, else None. Resolving from the prior due time instead would make one spring-forward shift every later day."""
    if not repeat:
        return None
    local = due.astimezone(tz)
    asked = time.fromisoformat(wall_time) if wall_time else local.time().replace(tzinfo=None)
    wall = datetime.combine(local.date(), asked)
    step = timedelta(days=7 if repeat == "weekly" else 1)
    while True:
        wall += step
        if repeat == "weekdays" and wall.weekday() >= 5:
            continue
        exact = _utc_local(wall, tz)
        candidate = exact or _after_gap(wall, tz)
        if candidate is not None and candidate > now:
            return candidate.isoformat(), None if exact is not None else asked.isoformat()


def _next_due(due: datetime, repeat: str, now: datetime, tz: ZoneInfo, wall_time: str | None = None) -> str | None:
    occurrence = _next_occurrence(due, repeat, now, tz, wall_time)
    return occurrence[0] if occurrence is not None else None


_LITTLE_WORDS = frozenset({
    "the", "and", "for", "you", "your", "my", "our", "this", "that", "with", "from", "into", "it",
    "a", "an", "to", "at", "on", "in", "of", "is", "be", "me", "do", "by", "or", "so", "as", "if", "up",
})


def _stems(text: str) -> set[str]:
    """The words of a reminder that carry its meaning, each cut to a rough stem: "moving" and "move" both give "mov".
    A word with a digit always counts as it is ("2", "5pm"), and so does a short name ("Al")."""
    stems = set()
    for word in re.findall(r"\w+", text.casefold()):
        if any(char.isdigit() for char in word):
            stems.add(word)
            continue
        if len(word) < 2 or word in _LITTLE_WORDS:
            continue
        for suffix in ("ing", "ed", "es", "s", "e"):
            if word.endswith(suffix) and len(word) - len(suffix) >= 3:
                word = word[: -len(suffix)]
                break
        stems.add(word)
    return stems


def _carry(styled: str | None, text: str) -> str:
    """The model's styled text when it still says what the owner asked to remember (every word that matters, in any
    form or order: "laundry needs moving" carries "Move the laundry"), else it followed by the stored text."""
    plain = f"⏰ {text}"
    if not styled:
        return plain
    folded = " ".join(styled.split()).casefold()
    needed = _stems(text)
    if " ".join(text.split()).casefold() in folded or (needed and needed <= _stems(styled)):
        return styled
    return f"{styled}\n{plain}"


@dataclass
class _Delivery:
    """What one reminder occurrence has done so far: its styled chunks (styling costs a model call, so once), the
    message ids of the chunks already sent (never resent), and the failed attempts / persisted critical retry state."""

    due_at: str = ""
    chunks: list[TextChunk] = field(default_factory=list)
    history: list[str] = field(default_factory=list)
    sent: list[int] = field(default_factory=list)
    failures: int = 0
    retry_at: datetime | None = None
    owner_notified: bool = False
    undeliverable: bool = False


_SAVED_ENTITIES = TypeAdapter(list[list[MessageEntity]])


class PastReminderTime(ValueError):
    """`when` is not in the future. `earlier_day`: it falls on a day before today in the owner's time zone ("yesterday at
    5pm"), not on today at an hour that has gone, so its next occurrence would be a day nobody named."""

    def __init__(self, earlier_day: bool = False):
        super().__init__("when must be in the future")
        self.earlier_day = earlier_day


class Reminders:
    def __init__(self, app: App):
        self.app = app
        self._deliveries: dict[int, _Delivery] = {}
        self._in_flight: set[int] = set()
        self._tick_lock = asyncio.Lock()
        self._delivery_lock = asyncio.Lock()
        self._started_at: datetime | None = None
        self.wake = asyncio.Event()  # something changed since the scheduler last looked, so it looks again now

    @asynccontextmanager
    async def _look_again(self) -> AsyncIterator[None]:
        """Around a write that can make a reminder due sooner, and what tidies up after it. A write whose caller was
        cancelled may still have been saved, so it counts too; a look with nothing to do is cheap."""
        try:
            yield
        finally:
            self.wake.set()

    @staticmethod
    def _retry_key(reminder_id: int) -> str:
        return f"{RETRY_STATE_PREFIX}{reminder_id}"

    async def _load_retry_state(self, reminder_id: int, due_at: str) -> _Delivery | None:
        raw = await self.app.store.kv_get(self._retry_key(reminder_id))
        if not raw:
            return None
        try:
            data = json.loads(raw)
        except ValueError:
            return None
        if not isinstance(data, dict) or data.get("due_at") != due_at:
            return None
        retry_at = None
        if isinstance(data.get("retry_at"), str) and data["retry_at"]:
            try:
                retry_at = datetime.fromisoformat(data["retry_at"])
            except ValueError:
                retry_at = None
        raw_chunks = data.get("chunks")
        texts = [c for c in raw_chunks if isinstance(c, str)] if isinstance(raw_chunks, list) else []
        try:
            entities = _SAVED_ENTITIES.validate_python(data.get("entities"))
        except ValidationError:
            entities = []
        # Older state stored literal chunks. Reuse the boundaries so sent indices keep their meaning.
        chunks = list(zip(texts, entities)) if len(entities) == len(texts) else [(text, []) for text in texts]
        raw_history = data.get("history")
        history = raw_history if isinstance(raw_history, list) and len(raw_history) == len(texts) and all(
            isinstance(text, str) for text in raw_history
        ) else texts
        raw_sent = data.get("sent")
        sent = [m for m in raw_sent if isinstance(m, int)] if isinstance(raw_sent, list) else []
        if not sent or len(sent) > len(chunks):
            # Only restore saved chunks once at least one chunk was sent; otherwise a restart re-evaluates `(late)`.
            chunks, history, sent = [], [], []
        return _Delivery(
            due_at=due_at,
            chunks=chunks,
            history=history,
            sent=sent,
            failures=int(data.get("failures") or 0),
            retry_at=retry_at,
            owner_notified=bool(data.get("owner_notified")),
            undeliverable=bool(data.get("undeliverable")),
        )

    async def _save_retry_state(self, reminder_id: int, due_at: str, delivery: _Delivery) -> None:
        payload = {
            "due_at": due_at,
            "failures": delivery.failures,
            "retry_at": delivery.retry_at.isoformat() if delivery.retry_at else None,
            "owner_notified": delivery.owner_notified,
            "undeliverable": delivery.undeliverable,
            "chunks": [text for text, _ in delivery.chunks] if delivery.sent else [],
            "entities": _SAVED_ENTITIES.dump_python(
                [entities for _, entities in delivery.chunks], mode="json", exclude_none=True,
            ) if delivery.sent else [],
            "history": delivery.history if delivery.sent else [],
            "sent": list(delivery.sent),
        }

        async def persist() -> None:
            try:
                await self.app.store.kv_set(self._retry_key(reminder_id), json.dumps(payload))
            except Exception:
                log.exception("could not persist retry state for reminder %s", reminder_id)

        task = asyncio.create_task(persist())
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            await task
            raise

    async def _clear_retry_state(self, reminder_id: int) -> None:
        try:
            await self.app.store.kv_set(self._retry_key(reminder_id), "")
        except Exception:
            log.exception("could not clear retry state for reminder %s", reminder_id)

    def is_delivering(self, reminder_id: int) -> bool:
        return reminder_id in self._in_flight

    def today(self) -> date:
        """Today's date in the owner's time zone."""
        return self._now().astimezone(self._tz).date()

    def tomorrow(self) -> date:
        """The day the owner's "tomorrow" means now (`owner_time.tomorrow`): today's date until his night is over."""
        return owner_time.tomorrow(self._now().astimezone(self._tz))

    def local_day(self, when: object) -> date | None:
        """The owner's local date a `when` falls on, or None when it doesn't parse."""
        try:
            return _parse_when(when, self._tz).astimezone(self._tz).date()
        except ValueError:
            return None

    async def retime(self, write: Callable[[], Awaitable[T]], moved: Callable[[T], Iterable[int]]) -> T:
        """Run `write`, a store transaction that moves reminders, under the delivery lock, so the scheduler can't claim
        one of them between its read and its write; then drop the moved reminders' delivery and retry state, as `update`
        does."""
        async with self._look_again(), self._delivery_lock:
            result = await write()
            for reminder_id in moved(result):
                self._deliveries.pop(reminder_id, None)
                await self._clear_retry_state(reminder_id)
        return result

    def _now(self) -> datetime:
        return self.app.dispatch.now().astimezone(timezone.utc)

    @property
    def _tz(self) -> ZoneInfo:
        return ZoneInfo(self.app.config.timezone)

    async def create(self, when: str, text: str, importance: str = "normal", repeat: str = "", *, source: str = "") -> int:
        """Schedule a reminder and return its id. With a `source`, an
        active reminder with the same text, time and source is not created again: its id is returned instead."""
        reminder_id, _ = await self.schedule(when, text, importance, repeat, source=source)
        return reminder_id

    def zone(self, name: str = "") -> ZoneInfo:
        """The time zone called `name` (an IANA name), or the owner's when it is empty."""
        if not name or name == self.app.config.timezone:
            return self._tz
        try:
            return ZoneInfo(name)
        except (ValueError, OSError, KeyError):  # ZoneInfoNotFoundError is a KeyError; a path-like name is a ValueError
            raise ValueError(f"{name} is not a time zone Dom knows") from None

    def plan(self, when: str, text: str, importance: str, repeat: str, zone: str = "") -> tuple[str, datetime, ZoneInfo]:
        """Check a reminder as `schedule` does, without saving it: its trimmed text, first due time (UTC) and the time
        zone `when` was read in (`zone`, else the owner's). Raises ValueError, or PastReminderTime for a time that has gone.
        A recurring reminder follows the owner's own zone, since each day's time is worked out there."""
        if self.app.owner_id is None:
            raise ValueError("there is no owner")
        if not isinstance(text, str) or not text.strip():
            raise ValueError("text must be non-empty")
        if importance not in IMPORTANCE or repeat not in REPEATS:
            raise ValueError("invalid importance or repeat")
        tz = self.zone(zone)
        if repeat and tz != self._tz:
            raise ValueError(f"Repeating reminders use your own time zone ({self.app.config.timezone}). "
                             "Clear the time zone or make it a one-off.")
        due = _parse_when(when, tz)
        now = self._now()
        if due <= now:
            raise PastReminderTime(due.astimezone(tz).date() < now.astimezone(tz).date())
        return text.strip(), due, tz

    @staticmethod
    def is_ambiguous(when: str, tz: ZoneInfo) -> bool:
        """Whether a local `when` happens twice because the clocks go back; `schedule` takes the earlier one."""
        try:
            wall = datetime.fromisoformat(when)
        except ValueError:
            return False
        return wall.tzinfo is None and wall.replace(tzinfo=tz, fold=0).utcoffset() != wall.replace(tzinfo=tz, fold=1).utcoffset()

    async def schedule(
        self, when: str, text: str, importance: str, repeat: str, *, source: str = "", zone: str = "", key: str = "",
    ) -> tuple[int, datetime]:
        """Schedule a reminder and return its id and first due time in the configured timezone."""
        reminder_id, due, _ = await self.place(when, text, importance, repeat, source=source, zone=zone, key=key)
        return reminder_id, due

    @staticmethod
    def _key_digest(when: str, text: str, importance: str, repeat: str, zone: str) -> str:
        """What a client key was used for: the same key with another reminder is a mistake, not a retry."""
        return hashlib.sha256(json.dumps([text.strip(), when, zone, repeat, importance]).encode()).hexdigest()

    async def made_with(self, key: str, when: str, text: str, importance: str, repeat: str, zone: str = "") -> int | None:
        """The id of the reminder `key` already made for this same reminder (None if it made none, or it has expired);
        ReminderKeyReused when it made a different one."""
        return await self.app.store.reminder_for_key(key, self._key_digest(when, text, importance, repeat, zone))

    async def place(
        self, when: str, text: str, importance: str, repeat: str, *, source: str = "", zone: str = "", key: str = "",
        chat_goal: int | None | EllipsisType = ...,
    ) -> tuple[int, datetime, bool]:
        """`schedule`, also saying whether this call made the reminder. A client `key` makes a repeated call return
        the first one's reminder and False (see `Store.create_reminder`); a key used for a different reminder raises
        ReminderKeyReused. Only the DM tool supplies chat_goal (None for a standalone request), so it can
        confirm an identical active reminder and link any new check-in atomically."""
        app = self.app
        text, due, tz = self.plan(when, text, importance, repeat, zone)
        async with self._look_again():
            reminder_id, created = await app.store.create_reminder(
                app.owner_id, text, due.isoformat(), importance, repeat, self._now().isoformat(), MAX_ACTIVE, source, key,
                self._key_digest(when, text, importance, repeat, zone), chat_goal=chat_goal,
            )
        if reminder_id is None:
            raise TooManyReminders(f"at most {MAX_ACTIVE} active reminders")
        if not created:
            log.info("reminder #%s already holds this text and time or key; not created again", reminder_id)
        else:
            ref = await app.store.public_id("r", reminder_id)
            await app.store.record_owner_event(f"Scheduled {importance} reminder #{ref} for {due.isoformat()}")
            if isinstance(chat_goal, int):
                await app.store.record_owner_event(f"Linked reminder #{ref} to goal #{await app.store.public_id('g', chat_goal)}")
        return reminder_id, due.astimezone(tz), created

    async def propose_import(self, when: str, text: str, importance: str, repeat: str, *, source: str,
                             assistant_task: bool | None) -> str:
        """Put an imported schedule in Waiting for you. An unverified schedule cannot be approved to run."""
        if self.app.owner_id is None:
            raise ValueError("there is no owner")
        if assistant_task is True and self.app.config.jobs.enabled:
            return await self.app.proposals.propose_import_job(when, text, repeat, source=source)
        now, tz = self._now(), self._tz
        valid_repeat = repeat in REPEATS
        stored_repeat = repeat if valid_repeat else ""
        try:
            due = _parse_when(when, tz)
        except ValueError:
            due = None
        if assistant_task is True:
            unavailable = IMPORT_TASK_JOBS_OFF
        elif not valid_repeat or due is None:
            unavailable = IMPORT_SCHEDULE_UNAVAILABLE
        elif assistant_task is not False:
            unavailable = IMPORT_TASK_UNVERIFIED
        else:
            unavailable = ""
        if due is not None and due <= now:
            if stored_repeat and (next_due := _next_due(due, stored_repeat, now, tz)) is not None:
                due = datetime.fromisoformat(next_due)
                when = due.astimezone(tz).strftime("%Y-%m-%dT%H:%M")
            elif not unavailable:
                raise ValueError("when must be in the future")
        due_at = due.isoformat() if due is not None else ""
        body = {
            "text": text, "when": when, "due_at": due_at, "repeat": stored_repeat, "importance": importance,
            "source": source, "unavailable": unavailable,
            "key": json.dumps((_text_key(text), due_at or when, stored_repeat)),
        }
        return await self.app.store.propose_import_reminder(
            self.app.owner_id, body, source, now.isoformat(),
            partial(_matches_import, text=text, due=due, repeat=stored_repeat, tz=tz),
        )

    async def approve_import(self, proposal_id: int, body: dict, now: datetime, *, revision: Revision) -> bool:
        owner, tz = self.app.owner_id, self._tz
        if owner is None:
            raise ValueError("There is no owner to remind.")
        if body["unavailable"]:
            raise ValueError(body["unavailable"])
        due = _parse_when(body["due_at"], tz)
        repeat = body["repeat"]
        held_id = body.get("held_reminder")
        if due <= now:
            if repeat and (next_due := _next_due(due, repeat, now, tz)) is not None:
                due = datetime.fromisoformat(next_due)
            elif held_id is not None:
                due = now  # held when it came due: "Send as written" sends it at the next check
            else:
                raise ValueError("The proposed time has passed. You can reject this proposal and set a new reminder.")
        # Approving a card that showed the warning is the owner asking for these words; it lands with the approval.
        as_written = (AS_WRITTEN_PREFIX + text_digest(body["text"]), lambda _: "1") if needs_review(body) else None
        async with self._look_again():
            if held_id is not None:
                return await self.app.store.release_held_reminder(
                    proposal_id, owner, held_id, due.isoformat(), now.isoformat(), MAX_ACTIVE, kv=as_written,
                    revision=revision,
                )
            return await self.app.store.approve_import_reminder(
                proposal_id, owner, due.isoformat(), now.isoformat(), MAX_ACTIVE,
                partial(_matches_import, text=body["text"], due=due, repeat=repeat, tz=tz), kv=as_written,
                revision=revision,
            )

    async def holds(self, text: str) -> bool:
        """Whether `text` must not be sent word for word: it reads like an instruction and the owner has not asked
        for those words."""
        return reads_as_instruction(text) and not await self.app.store.kv_get(AS_WRITTEN_PREFIX + text_digest(text))

    async def _hold(self, owner: int, row: dict) -> None:
        """Take a reminder out of delivery and ask the owner what to do with it, in one transaction."""
        app, tz = self.app, self._tz
        async with self._delivery_lock:
            if owner != app.owner_id:
                return
            body = {
                "text": row["text"], "when": datetime.fromisoformat(row["due_at"]).astimezone(tz).strftime("%Y-%m-%dT%H:%M"),
                "due_at": row["due_at"], "repeat": row["repeat"], "importance": row["importance"], "source": row["source"],
                "unavailable": "", "key": json.dumps((_text_key(row["text"]), row["due_at"], row["repeat"])),
                "held_reminder": row["id"],
            }
            proposal_id = await app.store.hold_reminder(owner, row, body, HELD_SOURCE, self._now().isoformat())
            if proposal_id is None:
                return
            self._deliveries.pop(row["id"], None)
            await self._clear_retry_state(row["id"])
        log.info("held reminder %s for review: its text reads like an instruction", row["id"])
        await app.proposals.reminder_held(proposal_id, row, body)

    async def active(self) -> list[dict]:
        owner = self.app.owner_id
        return await self.app.store.active_reminders(owner) if owner is not None else []

    async def list_all(self, limit: int = 50) -> list[dict]:
        owner = self.app.owner_id
        return await self.app.store.list_reminders(owner, limit=limit) if owner is not None else []

    def describe(self, row: dict) -> dict:
        def local(value: str) -> str:
            return datetime.fromisoformat(value).astimezone(self._tz).isoformat()

        return {
            "id": row["public_id"], "text": row["text"], "when": local(row["due_at"]), "day": day_label(local(row["due_at"]), clock=True),
            "status": "delivery unconfirmed" if row["status"] == "done" and not row["delivery_confirmed"] else row["status"],
            "repeat": row["repeat"], "importance": row["importance"],
            "last_fired": local(row["fired_at"]) if row["fired_at"] and row["delivery_confirmed"] else None,
            "undeliverable": bool(row["undeliverable"]),
        }

    async def update(
        self, reminder_id: int, fields: dict, *, expected_created_at: str, change: Change | None = None,
    ) -> dict:
        """`change` is a contextual call's own check and record (dom.contextual). It is checked first here, so a repeat
        is told apart from a new time, and again in the write's transaction."""
        app = self.app
        async with self._look_again(), self._delivery_lock:
            if change is not None:
                await app.store.pac_read(change.check)
            previous = await app.store.get_reminder(app.owner_id, reminder_id)
            if previous is None or previous["status"] != "active" or previous["created_at"] != expected_created_at:
                raise ValueError("that reminder is no longer active")
            if self.is_delivering(reminder_id):
                raise ValueError("that reminder is being delivered already")
            text = fields.get("text", previous["text"])
            importance = fields.get("importance", previous["importance"])
            repeat = fields.get("repeat", previous["repeat"])
            if not isinstance(text, str) or not text.strip() or importance not in IMPORTANCE or repeat not in REPEATS:
                raise ValueError("invalid reminder text, importance or repeat")
            due_at = previous["due_at"]
            if "when" in fields:
                due = _parse_when(fields["when"], self._tz)
                if due <= (now := self._now()):
                    raise PastReminderTime(due.astimezone(self._tz).date() < now.astimezone(self._tz).date())
                due_at = due.isoformat()
            text = text.strip()
            if (text, due_at, importance, repeat) == tuple(previous[key] for key in ("text", "due_at", "importance", "repeat")):
                raise ValueError("that reminder already has those settings")
            row = await app.store.update_reminder(
                app.owner_id, reminder_id, previous, text=text, due_at=due_at, importance=importance, repeat=repeat,
                change=change,
            )
            if row is None:
                raise ValueError("the reminder changed already or another reminder has that schedule; check the list")
            self._deliveries.pop(reminder_id, None)
            await self._clear_retry_state(reminder_id)
        return self.describe(row)

    async def cancel(self, reminder_id: int, expected_created_at: str | None = None) -> bool:
        """Cancel one reminder; with `expected_created_at`, only if it is still the one created then."""
        app = self.app
        async with self._delivery_lock:
            changed = await app.store.cancel_reminder(app.owner_id, reminder_id, expected_created_at)
            if changed or expected_created_at is None:  # a stale stamp leaves another reminder's delivery state alone
                self._deliveries.pop(reminder_id, None)
                await self._clear_retry_state(reminder_id)
        if changed:
            await app.store.record_owner_event(f"Cancelled reminder #{await app.store.public_id('r', reminder_id)}")
        return changed

    async def reinstate(self, reminder_id: int, expected_created_at: str, when: str | None = None) -> tuple[bool, str]:
        """Make a done or cancelled reminder active again, if it is still the one created at `expected_created_at`.
        It keeps its time when that is still ahead and a repeating one moves to its next occurrence; a one-off whose time
        has passed needs a new `when` (a local or offset ISO time in the future). A reminder waiting for the owner's
        review stays with that card."""
        app = self.app
        owner = app.owner_id
        if owner is None:
            return False, "There is no owner."
        if not expected_created_at:
            return False, STALE_MESSAGE
        async with self._look_again(), self._delivery_lock:
            row = await app.store.get_reminder(owner, reminder_id)
            if row is None:
                return False, "Reminder not found."
            if not stamp_matches(row["created_at"], expected_created_at):
                return False, STALE_MESSAGE
            now = self._now()
            if when:
                try:
                    due = _parse_when(when, self._tz)
                except ValueError as error:
                    return False, str(error)
                if due <= now:
                    return False, "The new time must be in the future."
                due_at, wall_time = due.isoformat(), None
            elif datetime.fromisoformat(row["due_at"]) > now:
                due_at, wall_time = row["due_at"], row["wall_time"]
            elif next_occurrence := _next_occurrence(
                datetime.fromisoformat(row["due_at"]), row["repeat"], now, self._tz, row["wall_time"],
            ):
                due_at, wall_time = next_occurrence
            else:
                return False, "That reminder's time has passed. Pick a new time for it."
            if self.is_delivering(reminder_id):  # the old occurrence would finish the new one as done
                return False, "Cannot reinstate this reminder while it is being delivered."
            ref = row["public_id"]
            result = await app.store.reinstate_reminder(
                owner, reminder_id, expected_created_at, due_at, MAX_ACTIVE, wall_time,
            )
            if result != "reinstated":
                return False, {
                    "not_found": "Reminder not found.", "stale": STALE_MESSAGE, "active": "That reminder is already active.",
                    "held": "That reminder is waiting for your review. Decide it under Waiting for you.",
                    "full": f"There are already {MAX_ACTIVE} active reminders.",
                    "duplicate": "An active reminder already has the same text, time and repeat.",
                }[result]
            self._deliveries.pop(reminder_id, None)
            await self._clear_retry_state(reminder_id)
        await app.store.record_owner_event(f"Reinstated reminder #{ref}")
        return True, f"Reinstated reminder #{ref}."

    async def delete(self, reminder_id: int, expected_created_at: str) -> tuple[bool, str]:
        app = self.app
        owner = app.owner_id
        if owner is None:
            return False, "There is no owner."
        if not expected_created_at:
            return False, STALE_MESSAGE
        row = await app.store.get_reminder(owner, reminder_id)
        if row is None:
            return False, "Reminder not found."
        if not stamp_matches(row["created_at"], expected_created_at):
            return False, STALE_MESSAGE
        ref = row["public_id"]
        if self.is_delivering(reminder_id):
            return False, "Cannot delete this reminder while it is being delivered."
        event_at = datetime.now(timezone.utc).isoformat()
        event_text = f"Deleted reminder #{ref}"
        retry_key = self._retry_key(reminder_id)
        retry_value = await app.store.kv_get(retry_key)
        rows: dict[str, object] = {"reminder": row}
        if retry_value:
            rows["kv"] = [{"key": retry_key, "value": retry_value}]
        try:
            archive = await asyncio.to_thread(
                stage_deletion,
                app.home.root,
                "reminder",
                reminder_id,
                event_text=event_text,
                event_at=event_at,
                rows=rows,
            )
        except (OSError, ValueError) as error:
            log.warning("could not archive reminder %s: %s", reminder_id, type(error).__name__)
            return False, "Could not archive reminder before deleting."
        async with self._delivery_lock:
            if self.is_delivering(reminder_id):
                await asyncio.to_thread(archive.rollback)
                return False, "Cannot delete this reminder while it is being delivered."
            latest_row = await app.store.get_reminder(owner, reminder_id)
            if latest_row is None:
                await asyncio.to_thread(archive.rollback)
                return False, "Reminder not found."
            if not stamp_matches(latest_row["created_at"], expected_created_at):
                await asyncio.to_thread(archive.rollback)
                return False, STALE_MESSAGE
            latest_retry = await app.store.kv_get(retry_key)
            updated_rows: dict[str, object] = {"reminder": latest_row}
            if latest_retry:
                updated_rows["kv"] = [{"key": retry_key, "value": latest_retry}]
            if updated_rows != rows:
                try:
                    await asyncio.to_thread(archive.update_rows, updated_rows)
                except (OSError, ValueError) as error:
                    log.warning("could not archive reminder %s: %s", reminder_id, type(error).__name__)
                    await asyncio.to_thread(archive.rollback)
                    return False, "Could not archive reminder before deleting."
            try:
                result = await app.store.delete_reminder(
                    owner, reminder_id, expected_created_at, event_text, event_at, retry_key=retry_key,
                )
            except sqlite3.Error as error:
                log.warning("could not delete reminder %s: %s", reminder_id, type(error).__name__)
                await asyncio.to_thread(archive.rollback)
                return False, "Could not delete reminder."
            if result != "deleted":
                await asyncio.to_thread(archive.rollback)
                return False, STALE_MESSAGE if result == "stale" else "Reminder not found."
            self._deliveries.pop(reminder_id, None)
            await asyncio.to_thread(archive.commit)
        await asyncio.to_thread(prune_deletions, app.home.root)
        return True, f"Deleted reminder #{ref}."

    async def _advance(self, row: dict, now: datetime) -> None:
        due = datetime.fromisoformat(row["due_at"])
        next_due, wall_time = _next_occurrence(due, row["repeat"], now, self._tz, row.get("wall_time")) or (None, None)
        await self.app.store.finish_reminder(row["id"], now.isoformat(), next_due, wall_time)

    async def _skip(self, row: dict, now: datetime) -> None:
        async with self._delivery_lock:
            if row["id"] in self._in_flight:
                return
            next_due, wall_time = _next_occurrence(
                datetime.fromisoformat(row["due_at"]), row["repeat"], now, self._tz, row.get("wall_time"),
            ) or (None, None)
            if not await self.app.store.skip_reminder(row["id"], row["due_at"], next_due, wall_time):
                return
            self._deliveries.pop(row["id"], None)
        self.wake.set()  # a repeating one has a new time
        log.info("skipped casual reminder %s: overdue since %s", row["id"], row["due_at"])
        await self.app.store.record_owner_event(
            f"Casual reminder #{row['public_id']} was skipped, not sent: it was more than "
            f"{int(CASUAL_STALE.total_seconds() // 3600)} hours overdue ({shorten(row['text'], 120)})."
        )

    async def tick(
        self, *, startup: bool = False, spawn: Callable[[Coroutine[Any, Any, None]], object] | None = None,
    ) -> datetime | None:
        """Deliver what is due and return the next time a reminder or a retry falls due (None: none is ahead). One that
        is due but held (quiet hours) or being delivered has no such time: the scheduler's regular look finds the first,
        and the end of a delivery sets `wake`.

        With `spawn` each delivery runs as its own task and the look ends without it, so a slow model call or a Telegram
        flood wait never holds up the next reminder. `_deliver` claims an occurrence, so two looks cannot send it twice."""
        app = self.app
        owner = app.owner_id
        if owner is None:
            return None
        ahead: list[datetime] = []
        async with self._tick_lock:
            now = self._now()
            if startup and self._started_at is None:
                self._started_at = now
            asleep = app.dispatch.presence.peek(
                await app.store.get_presence(owner), app.dispatch._habits(),
            )[0] == "asleep"
            pending = []
            for row in await self.active():
                due = datetime.fromisoformat(row["due_at"])
                if due > now:
                    ahead.append(due)
                    continue
                if row["id"] in self._in_flight:
                    continue
                delivery = self._deliveries.get(row["id"])
                if delivery is not None and delivery.due_at != row["due_at"]:
                    self._deliveries.pop(row["id"], None)
                    delivery = None
                if delivery is None and row["importance"] == "critical":
                    if (saved := await self._load_retry_state(row["id"], row["due_at"])) is not None:
                        # An earlier look's delivery may have claimed this occurrence during the read: its state stands.
                        delivery = self._deliveries.setdefault(row["id"], saved)
                if delivery is not None and delivery.retry_at and delivery.retry_at > now:
                    ahead.append(delivery.retry_at)
                    continue
                missed = self._started_at is not None and due < self._started_at
                if row["importance"] == "casual" and missed and self._started_at - due > CASUAL_STALE:
                    # A casual one that came due while Dom was down (an upgrade's backlog) and is this far behind has had
                    # its moment: pass over it quietly instead of a "(late)" ping, at night or in a burst.
                    await self._skip(row, now)
                    continue
                if row["importance"] != "critical" and asleep and (not missed or row["importance"] == "casual"):
                    continue
                late = missed or now - due > timedelta(minutes=30)
                # Keep inputs only. A later store read may fail or shutdown may cancel a task before it starts.
                pending.append((row, late))
            if spawn is None:
                await asyncio.gather(*(self._deliver(owner, row, late) for row, late in pending))
            else:
                for row, late in pending:
                    spawn(self._logged(owner, row, late))
        return min(ahead, default=None)

    async def _logged(self, owner: int, row: dict, late: bool) -> None:
        """A delivery nobody waits for. One that failed before it claimed its reminder (a store error) is left to the
        next regular look."""
        try:
            await self._deliver(owner, row, late)
        except Exception:
            log.exception("could not check a due reminder")

    async def _in_character(self, owner: int, text: str, due_at: str) -> str | None:
        app = self.app
        due = datetime.fromisoformat(due_at).astimezone(self._tz)
        try:
            async with asyncio.timeout(MODEL_TIMEOUT):
                # Layered memory, or the notes: never both, since reading the notes refills the prompt cache's snapshot
                # every chat's turn shares (and Context reports).
                if (layered := await memory_prompt.owner_context(app)) is not None:
                    mem_text, notes_blocks = layered
                else:
                    prompt_cache = getattr(app.dispatch, "prompt_cache", None)
                    mem_text = await prompt_cache.memory_text(app.home, app.dispatch.now()) if prompt_cache is not None else None
                    notes_blocks = None
                messages = await asyncio.to_thread(
                    build_messages,
                    app.home, "owner_dm", owner, [], "",
                    "Send one short in-character reminder using the reminder text below as content. "
                    "Keep every word that matters in the reminder text (the thing to do, names, numbers), in any order. "
                    "Do not invent a clock time or promise another nudge. "
                    f"This occurrence was scheduled for {due.isoformat()}.\n"
                    f"<reminder>{escape(text)}</reminder>",
                    memory_text=mem_text, notes_blocks=notes_blocks,
                )
                with model_request("chat", owner, partial(app.dispatch.turn_allowed, owner, "owner_dm")):
                    await check_model_allowed()
                    reply = await app.client.complete(messages, [], once=True)
            actions = parse_actions(reply.get("content"))
            if actions and not actions.no_response and actions.bubbles:
                styled = "\n".join(bubble.text for bubble in actions.bubbles)
                if not UNSUPPORTED_NAG.search(styled) and not clock_times(styled) - {(due.hour, due.minute)}:
                    return styled
        except Exception as error:  # the stored reminder still goes out if the model path fails
            log.warning("reminder model unavailable (%s)", type(error).__name__)
        return None

    async def _deliver(self, owner: int, row: dict, late: bool) -> None:
        app = self.app
        reminder_id = row["id"]
        # Claim the same occurrence under the lock, then style and send outside it so flood waits never block cancellation.
        async with self._delivery_lock:
            current = await app.store.get_reminder(owner, reminder_id)
            if (
                reminder_id in self._in_flight
                or owner != app.owner_id
                or current != row
            ):
                return
            delivery = self._deliveries.get(reminder_id)
            if delivery is None or delivery.due_at != row["due_at"]:
                saved = (
                    await self._load_retry_state(reminder_id, row["due_at"])
                    if row["importance"] == "critical" else None
                )
                delivery = saved if saved is not None else _Delivery(due_at=row["due_at"])
                self._deliveries[reminder_id] = delivery
            if delivery.retry_at and delivery.retry_at > self._now():
                return  # another look's delivery failed since this one was started: its backoff stands
            self._in_flight.add(reminder_id)

        try:
            if not delivery.sent and await self.holds(row["text"]):  # every saved row is judged here, old ones too
                await self._hold(owner, row)
                return
            if not delivery.chunks:
                styled = await self._in_character(owner, row["text"], row["due_at"])
                text = _carry(styled, row["text"])
                if late:
                    text += " (late)"
                for chunk, original in format_delivery(text):
                    delivery.chunks.append(chunk)
                    delivery.history.append(original)
            budget = FloodBudget()
            for chunk in delivery.chunks[len(delivery.sent):]:
                if owner != app.owner_id or not await app.store.reminder_is_active(reminder_id):
                    self._deliveries.pop(reminder_id, None)
                    return
                sent = await send_chunk(app.bot, owner, chunk, sleep=app.sleep, budget=budget)
                delivery.sent.append(sent.message_id)
                # A reminder cancelled or deleted while this chunk was in flight must not get its retry state back.
                if row["importance"] == "critical" and await app.store.reminder_is_active(reminder_id):
                    await self._save_retry_state(reminder_id, row["due_at"], delivery)
            async with self._delivery_lock:
                if owner != app.owner_id or not await app.store.reminder_is_active(reminder_id):
                    self._deliveries.pop(reminder_id, None)
                    return
                now = self._now()
                await self._advance(row, now)
                self._deliveries.pop(reminder_id, None)
                if row["importance"] == "critical":
                    await self._clear_retry_state(reminder_id)
        except Exception as exc:
            log.exception("could not deliver reminder %s", reminder_id)
            await self._failed(owner, row, delivery, exc)
            return
        finally:
            self._in_flight.discard(reminder_id)
            self.wake.set()  # a repeat has its next time, a failure its retry

        try:
            for message_id, chunk in zip(delivery.sent, delivery.history):
                await app.store.record_new_message(StoredMessage(
                    chat_id=str(owner), msg_id=message_id, role="assistant", is_bot=True,
                    visibility_scope=app.store.visibility_for(owner), text=chunk, created_at=now.isoformat(),
                    origin=subject("reminder", row["public_id"]),  # a reply to it points at this reminder
                ))
        except Exception:
            log.exception("could not record reminder %s in the chat", reminder_id)

    async def _failed(self, owner: int, row: dict, delivery: _Delivery, exc: Exception) -> None:
        """Back off 1, 2, 4... minutes (at most an hour) before the next attempt; non-critical reminders give up
        after MAX_ATTEMPTS while critical reminders persist retry state per occurrence, mark confirmed blocked/missing
        destinations undeliverable (while staying active), and notify the owner once per occurrence."""
        reminder_id = row["id"]
        if row["importance"] == "critical":
            if _is_destination_gone(exc):
                delivery.undeliverable = True
                delivery.retry_at = self._now() + UNDELIVERABLE_RETRY
                should_notify = not delivery.owner_notified
                delivery.owner_notified = True
                try:
                    await self.app.store.set_reminder_undeliverable(reminder_id, True)
                except Exception:
                    log.exception("could not mark critical reminder %s undeliverable", reminder_id)
                await self._save_retry_state(reminder_id, row["due_at"], delivery)
                if should_notify:
                    log.error("critical reminder %s destination is undeliverable (%s); keeping active", reminder_id, type(exc).__name__)
                    notice = (
                        f"Critical reminder #{row['public_id']} is undeliverable ({type(exc).__name__}: {str(exc)[:120]}); "
                        f"kept active: {row['text'][:200]}"
                    )
                    try:
                        await self.app.store.record_owner_event(notice)
                    except Exception:
                        log.exception("could not record owner event for undeliverable critical reminder %s", reminder_id)
                return

            delivery.failures += 1
            wait = min(2 ** (delivery.failures - 1), MAX_BACKOFF_MINUTES)
            delivery.retry_at = self._now() + timedelta(minutes=wait)
            should_notify = delivery.failures >= MAX_ATTEMPTS and not delivery.owner_notified
            if should_notify:
                delivery.owner_notified = True
            await self._save_retry_state(reminder_id, row["due_at"], delivery)
            if should_notify:
                log.error("critical reminder %s failed %s deliveries; will keep retrying", reminder_id, delivery.failures)
                notice = (
                    f"Critical reminder #{row['public_id']} could not be delivered after {MAX_ATTEMPTS} attempts; "
                    f"still retrying: {row['text'][:200]}"
                )
                try:
                    await self.app.store.record_owner_event(notice)
                except Exception:
                    log.exception("could not record owner event for critical reminder %s", reminder_id)
                try:
                    await send_notice(
                        self.app, owner, f"Reminder #{row['public_id']} not delivered",
                        [f"Failed {MAX_ATTEMPTS} times; still retrying.", row["text"]], path=f"/app/work/reminders?id={row['public_id']}",
                        budget=FloodBudget(),
                    )
                except Exception:
                    log.exception("could not DM owner about critical reminder %s", reminder_id)
            return

        delivery.failures += 1
        if delivery.failures < MAX_ATTEMPTS:
            wait = min(2 ** (delivery.failures - 1), MAX_BACKOFF_MINUTES)
            delivery.retry_at = self._now() + timedelta(minutes=wait)
            return
        log.error("giving up on reminder %s after %s failed deliveries", reminder_id, delivery.failures)
        try:
            await self.app.store.record_owner_event(
                f"Reminder #{row['public_id']} was given up after {MAX_ATTEMPTS} failed deliveries: {row['text'][:200]}"
            )
        except Exception:
            log.exception("could not record the failed reminder %s", reminder_id)
        async with self._delivery_lock:
            self._deliveries.pop(reminder_id, None)
            try:
                await self.app.store.cancel_reminder(owner, reminder_id, by_owner=False)
            except Exception:
                log.exception("could not cancel reminder %s", reminder_id)
