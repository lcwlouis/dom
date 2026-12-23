"""The owner's voice notes that were not text yet when Dom answered them. His reply says he can't hear one yet; once its
words are in (or can't be had), he gets one more turn to answer them, also after a restart.

What waits is a small ledger in `kv`: each entry goes in before the reply is written and leaves in the transaction that
records the first message answering it, so nothing is answered twice or forgotten. Nothing here keeps the words: they
live in the message, as every description does."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Iterable
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from dom.llm import ChatBudgetExhausted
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


def voice(row: StoredMessage) -> dict[str, Any] | None:
    """A person's voice note as stored, or None for any other message."""
    media = json.loads(row.media_json or "{}") if row.role == "user" and not row.is_bot else {}
    return media if media.get("kind") == "voice" else None


def _ids(rows: Iterable[StoredMessage]) -> str:
    return ", ".join(str(row.msg_id) for row in rows)


def _note(rows: list[StoredMessage]) -> str:
    """What a turn is told of the late ones it can answer now."""
    heard = [row for row in rows if (voice(row) or {}).get("description") is not None]
    unheard = [row for row in rows if row not in heard]
    return "\n".join(note.format(ids=_ids(some)) for note, some in ((HEARD_NOTE, heard), (UNHEARD_NOTE, unheard)) if some)


class LateVoices:
    def __init__(self, dispatch: Dispatcher):
        self.dispatch = dispatch
        self.app = dispatch.app

    async def _entries(self) -> dict[str, dict]:
        return json.loads(await self.app.store.kv_get(KEY) or "{}")

    async def _change(self, change: Callable[[dict[str, dict]], None]) -> None:
        def changed(values: dict[str, str | None]) -> dict[str, str]:
            entries = json.loads(values.get(KEY) or "{}")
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

    def answered(self, row_ids: Iterable[int]) -> Callable[[Any, StoredMessage], None] | None:
        """For `commit_with`: these are answered once the reply's first message is recorded."""
        gone = [str(row_id) for row_id in row_ids]
        if not gone:
            return None

        def run(conn: Any, _msg: StoredMessage) -> None:
            for row_id in gone:
                conn.execute("UPDATE kv SET value = json_remove(value, ?) WHERE key = ?", (f'$."{row_id}"', KEY))

        return run

    async def for_turn(self, scope: Scope, window: list[StoredMessage], attempt: TurnAttempt) -> None:
        """Before a reply in the owner's DM is written: note which of the voice notes it answers have no words yet, and
        which earlier ones it can answer now."""
        attempt.late_voices, attempt.voice_note = [], None
        if scope != "owner_dm":
            return
        said = [row for row in window if row.role == "user" and row.id is not None]
        new = [] if attempt.late_note else said[-attempt.unread:] if attempt.unread > 0 else []
        missed = [row for row in new if await self._unheard(row)]
        if missed:
            at = self.dispatch.now().isoformat()
            await self._change(lambda entries: [
                entries.setdefault(str(row.id), {"msg": row.msg_id, "at": at, "asks": 0, "turns": 0}) for row in missed
            ] and None)
        entries = await self._entries()
        ready = [row for row in said if str(row.id) in entries and row not in missed and self._ready(row, entries[str(row.id)])]
        attempt.late_voices = [row.id for row in ready]
        if attempt.late_note:  # its own, should the window have been trimmed past it
            attempt.late_voices += [int(key) for key, entry in entries.items()
                                    if entry["msg"] == attempt.msg_id and int(key) not in attempt.late_voices]
        notes = [WAITING_NOTE.format(ids=_ids(missed))] if missed else []
        # one of this turn's own that landed after all needs no word: it reads as any voice note does
        if not attempt.late_note and (earlier := [row for row in ready if row not in new]):
            notes.append(_note(earlier))
        attempt.voice_note = "\n".join(notes) or None

    async def _unheard(self, row: StoredMessage) -> bool:
        media = voice(row)
        return (media is not None and media.get("description") is None and self.app.media_describer is not None
                and not await self.dispatch.native.takes(media))

    @staticmethod
    def _ready(row: StoredMessage, entry: dict) -> bool:
        media = voice(row)
        return media is not None and (media.get("description") is not None or bool(entry.get("failed")))

    def landed(self, chat_id: int, media: dict) -> None:
        """A voice note's words were just stored."""
        if chat_id == self.app.owner_id and media.get("kind") == "voice" and not self.dispatch._closing:
            self.dispatch._spawn(self.answer())

    async def tick(self) -> None:
        """Every minute: try again for words that never came, and for a turn that didn't get through."""
        owner = self.app.owner_id
        if owner is None or not (entries := await self._entries()):
            return
        now, due = self.dispatch.now(), False
        for key, entry in entries.items():
            row = await self.app.store.get_message(owner, entry["msg"])
            media = voice(row) if row is not None and str(row.id) == key else None
            if media is None or now - datetime.fromisoformat(entry["at"]) > EXPIRES or entry["turns"] >= MAX_TURNS:
                await self.clear([int(key)])
            elif self._ready(row, entry):
                due = due or self._due(entry, "turn_at", now)
            elif self.dispatch.native.describing(owner, entry["msg"], media) is None and self._due(entry, "ask_at", now):
                if entry["asks"] >= MAX_ASKS:
                    log.info("a voice note in the owner's DM could not be turned into text")
                    await self._set(int(key), failed=True)
                    due = True
                else:
                    await self._set(int(key), asks=entry["asks"] + 1, ask_at=(now + AGAIN).isoformat())
                    self.dispatch._spawn(self.dispatch._describe(owner, entry["msg"], media))
        if due:
            self.dispatch._spawn(self.answer())

    @staticmethod
    def _due(entry: dict, when: str, now: datetime) -> bool:
        return entry.get(when) is None or datetime.fromisoformat(entry[when]) <= now

    async def answer(self) -> None:
        """One turn on the voice notes whose words came after Dom's reply, once whatever runs in the chat is done. A
        newer message of the owner's has its own turn, which is told of them (`for_turn`)."""
        dispatch, store, owner = self.dispatch, self.app.store, self.app.owner_id
        if owner is None or not await self._entries():
            return
        try:
            async with dispatch._dispatch_slot(owner, wait_media=False, interruptible=True) as waits:
                if dispatch._closing or not await dispatch._approved(owner) or (await store.get_unread(owner))[0]:
                    return
                now, ready = dispatch.now(), []
                for entry in (await self._entries()).values():
                    row = await store.get_message(owner, entry["msg"])
                    if row is not None and self._ready(row, entry) and self._due(entry, "turn_at", now):
                        ready.append((row, entry))
                if not ready:
                    return  # a turn that ran while this waited had them
                newest = ready[-1][0]
                ready = [(row, entry) for row, entry in ready if row.thread_id == newest.thread_id]
                habits = await dispatch._load_habits()
                state, until = await dispatch.presence.state(owner, habits)
                if state == "asleep" or await dispatch._reconcile_sends(owner):
                    return  # the next tick looks again
                for row, entry in ready:
                    await self._set(row.id, turns=entry["turns"] + 1, turn_at=(now + AGAIN).isoformat())
                if state != "online" or until is None:
                    until = await dispatch.presence.go_online(owner, habits)
                await dispatch._dispatch(
                    owner, habits, waits, "online", until, newest.thread_id, 1, newest, total_unread=1,
                    late_note=_note([row for row, _ in ready]),
                )
        except (ModelCallSkipped, ChatBudgetExhausted):
            pass
        except Exception as error:
            log.warning("could not answer a late voice note (%s)", type(error).__name__)
