"""What Dom knows, read from where his memory lives now (MEM1, KL1, KL2, KL7). Once layered memory is ready the note
files are frozen copies from the move, so every reader of "what Dom remembers" outside the chat prompt reads the facts
here instead, by audience, the same rule the prompt, recall and search apply (`dom.memory.visibility`):

* `shared`: what every chat may read (facts shown anywhere, not about one person): what `memory/MEMORY.md` was.
  The public journal and the own-work plan read only these, through `shared_memory`, which reads MEMORY.md's shared
  lines while the notes are Dom's memory.
* `on_owner_page`: the facts about the owner: what `private/USER.md` and `private/NOTES.md` were. The private
  journal reads these.
* `private`: what a given chat may not read (None: every fact but the shared ones). The leak check and the guards
  against private text in public output compare against these.
* `by_audience`: every fact with its audience, for a reader with rules of its own (the nightly noticings).

Only facts Dom may be using are read: current or disputed, in Always in mind or Recalled when needed. Each function runs
over an open connection; `Facts`, attached to the Home by `dom.memory.service.start`, reads them from any thread for
the guards, which only have the Home (`Home.facts`, None while the notes are what Dom reads).
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from dom import notes
from dom.home import PrivateAccessError
from dom.memory import db
from dom.memory import visibility as vis

if TYPE_CHECKING:
    from dom.store.store import Store

LIVE = ("current", "disputed")
USED = ("hot", "warm")


def _facts(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    # Audience and text only. Recency belongs to recall, not the privacy gate.
    return db.facts(conn, layers=USED, statuses=LIVE, include_heard_at=False)


def _is_shared(fact: dict[str, Any], owner_chat: str) -> bool:
    return db.audience(fact, owner_chat) == vis.ANY and fact["entity_kind"] not in ("person", "owner")


def shared(conn: sqlite3.Connection, owner_id: int) -> list[str]:
    owner_chat = str(owner_id)
    return [fact["text"] for fact in _facts(conn) if _is_shared(fact, owner_chat)]


def on_owner_page(conn: sqlite3.Connection, owner_id: int) -> list[str]:
    return [fact["text"] for fact in _facts(conn) if fact["entity_kind"] == "owner"]


def by_audience(conn: sqlite3.Connection, owner_id: int) -> list[tuple[str, str]]:
    """(audience, words) of every fact: `owner_dm`, `any` or `chat:<id>`. Always in mind first, then the newest, so a
    reader that keeps only the start of a long list keeps what matters most."""
    owner_chat = str(owner_id)
    facts = sorted(_facts(conn), key=lambda fact: (fact["layer"] != "hot", -fact["id"]))
    return [(db.audience(fact, owner_chat), fact["text"]) for fact in facts]


def _where(conn: sqlite3.Connection, chat_id: str, participants: Iterable[int]) -> vis.Where:
    """The chat as a prompt there sees it: `participants` (the Telegram ids of the people in its window, as the turn
    passes them to the prompt and recall) are present."""
    present = frozenset(db.entities_for_users(conn, participants).values())
    return vis.Where(chat_id, "group" if vis.is_group_chat(chat_id) else "friend_dm", present)


def private(
    conn: sqlite3.Connection, owner_id: int, chat_id: int | str | None = None, participants: Iterable[int] = (),
) -> list[str]:
    """The facts `chat_id` may not read, with `participants` in its window (an Anywhere fact about a person is read
    only while they are); with no chat, every fact that isn't shared with every chat. Recalled when needed first, then
    Always in mind, each oldest first."""
    owner_chat = str(owner_id)
    facts = sorted(_facts(conn), key=lambda fact: (fact["layer"] == "hot", fact["id"]))
    if chat_id is None:
        return [fact["text"] for fact in facts if not _is_shared(fact, owner_chat)]
    if str(chat_id) == owner_chat:
        return []  # the owner's DM reads everything
    seen = {fact["id"] for fact in db.visible_facts(facts, _where(conn, str(chat_id), participants), owner_chat)}
    return [fact["text"] for fact in facts if fact["id"] not in seen]


def place_known_to(conn: sqlite3.Connection, owner_id: int, slug: str, chat_id: int | str) -> bool | None:
    """Whether `chat_id` may read a fact Dom is using on the page of the place `slug` (a merged page answers with the
    page it went into). None when the place has no page: Dom's own place, whose note on his life page decides."""
    page = db.find_entity(conn, "place", slug)
    if page is None:
        return None
    facts = db.facts(conn, entity_ids=[page["id"]], layers=USED, statuses=LIVE, include_heard_at=False)
    return bool(db.visible_facts(facts, _where(conn, str(chat_id), ()), str(owner_id)))


def known_texts(conn: sqlite3.Connection, owner_id: int) -> list[str]:
    """Every fact's words, whatever its layer or status (an import must not repeat what was filed and set aside)."""
    return [fact["text"] for fact in db.facts(conn, layers=db.LAYERS, statuses=db.STATUSES, include_heard_at=False)]


def as_notes(lines: list[str]) -> str:
    """Facts written as a note's bullet lines, for a prompt that read a note."""
    return "\n".join(f"- {line}" for line in lines)


async def read(app: Any, reader: Any, *args: Any) -> list[str] | None:
    """`reader(conn, owner_id, *args)` once layered memory is ready; None while the notes are Dom's memory, which the
    caller reads as before."""
    from dom.memory.service import ready

    if not await ready(app):
        return None
    return await app.store.pac_read(reader, int(app.config.owner_id), *args)


async def shared_memory(app: Any) -> str:
    """What every chat may read, as note lines without tags, for the readers that write where anyone may see (the public
    journal, the own-work plan): the shared facts once layered memory is ready, else MEMORY.md's untagged and `{any}`
    lines (a line tagged to one chat stays in that chat)."""
    if (facts := await read(app, shared)) is not None:
        return as_notes(facts)
    try:
        text = app.home.scoped(allow_private=False).read("memory/MEMORY.md")
    except (PrivateAccessError, ValueError):
        return ""
    return notes.strip_tags(notes.limit_to_chat(text, None))


@dataclass(frozen=True)
class Facts:
    """Layered memory's facts for readers that have only the Home (the guards): set on it once the notes have moved,
    read under the store's lock from whichever thread asks."""

    store: Store
    owner_id: int

    def private(self, chat_id: int | str | None = None, participants: Iterable[int] = ()) -> list[str]:
        with self.store._lock:
            return private(self.store._conn, self.owner_id, chat_id, participants)

    def place_known_to(self, slug: str, chat_id: int | str) -> bool | None:
        with self.store._lock:
            return place_known_to(self.store._conn, self.owner_id, slug, chat_id)
