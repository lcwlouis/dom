"""The owner's voice notes that were not text yet when Dom answered them. His reply says he can't hear one yet; once its
words are in (or can't be had), he gets one more turn to answer them, also after a restart.

What waits is a small ledger in `kv`: each entry goes in before the reply is written and leaves in the transaction that
records the first message answering it. A reply settles only the ones its own prompt named, and an entry with no more turn
to get (`_live`) is dropped wherever it is met. Nothing here keeps the words: they live in the message, as every
description does."""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable, Iterable, Sequence
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from dom.llm import ChatBudgetExhausted
from dom.media import NO_SPEECH
from dom.models import Scope, StoredMessage
from dom.usage import ModelCallSkipped

if TYPE_CHECKING:
    from dom.dispatch import Dispatcher, TurnAttempt

log = logging.getLogger(__name__)
KEY = "late_voices"  # {messages.id: entry}
EXPIRES = timedelta(hours=6)  # an answer later than this no longer belongs to anything
AGAIN = timedelta(minutes=5)  # between two tries at the words, or at the turn
MAX_ASKS = 2  # more tries at the words, after the one the message itself got
MAX_TURNS = 3
SENDING = timedelta(minutes=20)  # what a voice message or clip that is the whole answer gets to be made and sent
WAITING_NOTE = (
    "You have not heard the voice note in message {ids} yet: it is still being turned into text, so you don't know what "
    "it says. Never guess. If you write, say briefly that you can't listen to it just yet. You get a turn to answer it "
    "once the words are there."
)
HEARD_NOTE = (
    "The voice note in message {ids} could not be heard when you answered it. What it says is in the chat now: answer "
    "that. What you already said is in the chat too: add to it without repeating it. If it was dealt with since, choose "
    "no_response."
)
UNHEARD_NOTE = (
    "The voice note in message {ids} could not be turned into text, after more than one try, so you will not hear what it "
    "says. Never guess. Tell them once that you couldn't listen to it, and ask them to type it or send it again. If it "
    "was dealt with since, choose no_response."
)

SILENT_NOTE = (
    "The voice note in message {ids} could not be heard when you answered it. It has been listened to since, and there are "
    "no words on it. Never guess what was meant. Tell them once that you heard nothing on it, and ask them to type it or "
    "send it again. If it was dealt with since, choose no_response."
)
_TIMES = ("ask_at", "turn_at", "sending")


def voice(row: StoredMessage) -> dict[str, Any] | None:
    """A person's voice note as stored, or None for any other message."""
    media = json.loads(row.media_json or "{}") if row.role == "user" and not row.is_bot else {}
    return media if media.get("kind") == "voice" else None


def _ids(rows: Iterable[StoredMessage]) -> str:
    return ", ".join(str(row.msg_id) for row in rows)


def _note(rows: list[StoredMessage]) -> str:
    """What a turn is told of the late ones it can answer now."""
    found: dict[str, list[StoredMessage]] = {HEARD_NOTE: [], SILENT_NOTE: [], UNHEARD_NOTE: []}
    for row in rows:
        words = (voice(row) or {}).get("description")
        found[UNHEARD_NOTE if words is None else SILENT_NOTE if words == NO_SPEECH else HEARD_NOTE].append(row)
    return "\n".join(note.format(ids=_ids(some)) for note, some in found.items() if some)


def _time(value: str) -> str:
    if datetime.fromisoformat(value).tzinfo is None:
        raise ValueError("a time without its zone")
    return value


def _parse(text: str | None) -> dict[str, dict]:
    """The ledger as stored, less whatever can't be read in it: a damaged entry never costs a reply."""
    try:
        stored = json.loads(text or "{}")
    except ValueError:
        return {}
    entries = {}
    for key, entry in stored.items() if isinstance(stored, dict) else ():
        try:
            entries[str(int(key))] = {
                "msg": int(entry["msg"]), "at": _time(entry["at"]), "asks": int(entry["asks"]), "turns": int(entry["turns"]),
                **{when: _time(entry[when]) for when in _TIMES if when in entry},
                **({"failed": True} if entry.get("failed") else {}),
            }
        except (AttributeError, KeyError, TypeError, ValueError):
            continue
    return entries


def _due(entry: dict, when: str, now: datetime) -> bool:
    return when not in entry or datetime.fromisoformat(entry[when]) <= now


def _deadline(entry: dict) -> datetime:
    return datetime.fromisoformat(entry["at"]) + EXPIRES


def _ready(row: StoredMessage, entry: dict, now: datetime) -> bool:
    """There is something to answer: its words, or that they can't be had. Not while a clip answering it is on its way."""
    return ((voice(row) or {}).get("description") is not None or "failed" in entry) and _due(entry, "sending", now)


class LateVoices:
    def __init__(self, dispatch: Dispatcher):
        self.dispatch = dispatch
        self.app = dispatch.app
        self._making: dict[int, str] = {}  # by row: the one answer in voice or video that may still go out for it

    async def _live(self) -> list[tuple[StoredMessage, dict]]:
        """Each voice note still owed an answer, with its entry. One that is gone, too old or out of tries is dropped."""
        now, live, gone = self.dispatch.now(), [], []
        for key, entry in _parse(await self.app.store.kv_get(KEY)).items():
            row = await self.app.store.get_message(self.app.owner_id, entry["msg"])
            # out of tries, but not while the last one may still be running or its clip being made
            spent = entry["turns"] >= MAX_TURNS and _due(entry, "turn_at", now) and _due(entry, "sending", now)
            if row is None or str(row.id) != key or voice(row) is None or spent or now > _deadline(entry):
                gone.append(int(key))
            else:
                live.append((row, entry))
        await self.clear(gone)
        return live

    async def _change(self, change: Callable[[dict[str, dict]], None]) -> None:
        def changed(values: dict[str, str | None]) -> dict[str, str]:
            entries = _parse(values.get(KEY))
            change(entries)
            return {KEY: json.dumps(entries)}

        await self.app.store.kv_update([KEY], changed)

    async def _set(self, row_id: int, **fields: Any) -> None:
        def update(entries: dict[str, dict]) -> None:
            if str(row_id) in entries:
                entries[str(row_id)].update(fields)

        await self._change(update)

    async def clear(self, row_ids: Iterable[int]) -> None:
        if gone := {str(row_id) for row_id in row_ids}:
            await self._change(lambda entries: [entries.pop(row_id, None) for row_id in gone] and None)

    async def still_due(self, turn: Sequence[dict]) -> bool:
        """Whether what a turn of its own answers (`TurnAttempt.late_turn`) is still there, and not too old by now."""
        now = self.dispatch.now()
        for item in turn:
            row = await self.app.store.get_message(self.app.owner_id, item["msg"])
            if row is not None and row.id == item["id"] and now <= datetime.fromisoformat(item["until"]):
                return True
        return False

    async def sending(self, row_ids: Sequence[int], turn: Sequence[dict]) -> Callable[[], Awaitable[bool]]:
        """A voice message or clip is the whole answer and still has to be made. `answered` settles these when it is
        sent; if that takes too long they get another turn, and this one is not sent any more. Returns whether it may
        still go, asked up to the send. An answer to nothing else (`turn`) also needs Dom awake, his calls allowed and
        the voice note still there."""
        job, until = uuid4().hex, (self.dispatch.now() + SENDING).isoformat()
        for row_id in row_ids:
            self._making[row_id] = job
            await self._set(row_id, sending=until)

        async def wanted() -> bool:
            if not any(self._making.get(row_id) == job for row_id in row_ids):
                return False
            if not turn:
                return True
            dispatch, owner = self.dispatch, self.app.owner_id
            state, _ = await dispatch.presence.state(owner, await dispatch._load_habits())
            return state != "asleep" and await dispatch.model_allowed(owner) and await self.still_due(turn)

        return wanted

    def answered(self, row_ids: Iterable[int]) -> Callable[[Any, StoredMessage], None] | None:
        """For `commit_with`: these are answered once the reply's first message is recorded."""
        gone = [str(row_id) for row_id in row_ids]
        if not gone:
            return None

        def run(conn: Any, _msg: StoredMessage) -> None:
            for row_id in gone:
                conn.execute(
                    "UPDATE kv SET value = json_remove(value, ?) WHERE key = ? AND json_valid(value)", (f'$."{row_id}"', KEY),
                )

        return run

    async def for_turn(self, scope: Scope, window: list[StoredMessage], attempt: TurnAttempt) -> bool:
        """Before a reply in the owner's DM is written: note which of the voice notes it answers have no words yet, and
        which earlier ones it can answer now. The reply settles those only once they are in its prompt, so one sent
        without the model (a saved draft's confirmation, say) leaves them waiting. Never fails the reply. False only for
        a turn of their own with nothing left to answer: it has no reason to run."""
        attempt.late_voices, attempt.voices_ready, attempt.voice_note, attempt.late_turn = [], [], None, []
        if scope != "owner_dm":
            return True
        try:
            await self._for_turn([row for row in window if row.role == "user" and not row.prompt_hidden], attempt)
        except Exception:
            log.exception("could not look for late voice notes")
        for row_id in attempt.voices_ready:
            self._making.pop(row_id, None)  # this turn answers it now, not the clip that never came
        return not attempt.late_rows or bool(attempt.voices_ready)

    async def _for_turn(self, said: list[StoredMessage], attempt: TurnAttempt) -> None:
        if attempt.late_note:  # a turn of its own names its rows; a late document's answers no voice note
            wanted, now = {row.id for row in attempt.late_rows}, self.dispatch.now()
            owed = {row.id: entry for row, entry in await self._live() if row.id in wanted}
            rows = [row for row in said if row.id in owed and _ready(row, owed[row.id], now)]
            if rows:  # said again of what is left: one may have been deleted since the turn was decided
                attempt.late_note = _note(rows)
            attempt.voices_ready = [row.id for row in rows]
            attempt.late_turn = [
                {"id": row.id, "msg": row.msg_id, "until": _deadline(owed[row.id]).isoformat()} for row in rows
            ]
            return
        new = said[-attempt.unread:] if attempt.unread > 0 else []
        missed = [row for row in new if await self._unheard(row)]
        if missed:
            at = self.dispatch.now().isoformat()
            await self._change(lambda entries: [
                entries.setdefault(str(row.id), {"msg": row.msg_id, "at": at, "asks": 0, "turns": 0}) for row in missed
            ] and None)
        now, owed = self.dispatch.now(), {row.id: entry for row, entry in await self._live()}
        # by the rows this prompt shows: words may have landed in the store since it was read
        ready = [row for row in said if row.id in owed and row not in missed and _ready(row, owed[row.id], now)]
        notes = [WAITING_NOTE.format(ids=_ids(missed))] if missed else []
        # one of this turn's own that landed after all needs no word: it reads as any voice note does
        if earlier := [row for row in ready if row not in new]:
            notes.append(_note(earlier))
        attempt.voices_ready, attempt.voice_note = [row.id for row in ready], "\n".join(notes) or None

    async def _unheard(self, row: StoredMessage) -> bool:
        media = voice(row)
        return (media is not None and media.get("description") is None and self.app.media_describer is not None
                and not await self.dispatch.native.takes(media))

    def landed(self, chat_id: int, media: dict) -> None:
        """A voice note's words were just stored."""
        if chat_id == self.app.owner_id and media.get("kind") == "voice" and not self.dispatch._closing:
            self.dispatch._spawn(self.answer())

    async def tick(self) -> None:
        """Every minute: try again for words that never came, and for a turn that didn't get through."""
        owner = self.app.owner_id
        if owner is None:
            return
        now, due = self.dispatch.now(), False
        for row, entry in await self._live():
            if _ready(row, entry, now):
                due = due or _due(entry, "turn_at", now)
            elif ("failed" not in entry and self.dispatch.native.describing(owner, row.msg_id, voice(row)) is None
                    and _due(entry, "ask_at", now)):
                if entry["asks"] >= MAX_ASKS:
                    log.info("a voice note in the owner's DM could not be turned into text")
                    await self._set(row.id, failed=True)
                    due = True
                elif await self.dispatch.model_allowed(owner):  # while spending is paused nothing is tried, or counted
                    await self._set(row.id, ask_at=(now + AGAIN).isoformat())
                    self.dispatch._spawn(self._ask(row, entry["asks"] + 1))
        if due:
            self.dispatch._spawn(self.answer())

    async def _ask(self, row: StoredMessage, asks: int) -> None:
        """One more try at the words. It counts only if it was made: a limit may have refused it."""
        if await self.dispatch._describe(self.app.owner_id, row.msg_id, voice(row)):
            await self._set(row.id, asks=asks)

    async def answer(self) -> None:
        """One turn on the voice notes whose words came after Dom's reply, once whatever runs in the chat is done. A
        newer message of the owner's has its own turn, which is told of them (`for_turn`)."""
        dispatch, store, owner = self.dispatch, self.app.store, self.app.owner_id
        try:
            if owner is None or not await self._live():
                return
            async with dispatch._dispatch_slot(owner, wait_media=False, interruptible=True) as waits:
                if dispatch._closing or not await dispatch.model_allowed(owner):
                    return  # the next tick looks again, here and below
                habits = await dispatch._load_habits()
                state, until = await dispatch.presence.state(owner, habits)
                # A cut-off answer goes out first: it may be the answer to one of these, so they are read after it.
                if state == "asleep" or await dispatch._reconcile_sends(owner) or (await store.get_unread(owner))[0]:
                    return
                now = dispatch.now()
                ready = [(row, entry) for row, entry in await self._live()
                         if _ready(row, entry, now) and _due(entry, "turn_at", now)]
                if not ready:
                    return  # a turn that ran while this waited had them
                newest = ready[-1][0]
                ready = [(row, entry) for row, entry in ready if row.thread_id == newest.thread_id]
                rows = [row for row, _ in ready]
                for row, entry in ready:
                    await self._set(row.id, turns=entry["turns"] + 1, turn_at=(now + AGAIN).isoformat())
                if state != "online" or until is None:
                    until = await dispatch.presence.go_online(owner, habits)
                try:
                    await dispatch._dispatch(
                        owner, habits, waits, "online", until, newest.thread_id, 1, newest, total_unread=1,
                        late_note=_note(rows), late_rows=rows,
                    )
                except (ModelCallSkipped, ChatBudgetExhausted):  # refused, not tried: it waits, and doesn't count
                    for row, entry in ready:
                        await self._set(row.id, turns=entry["turns"])
        except Exception as error:
            log.warning("could not answer a late voice note (%s)", type(error).__name__)
