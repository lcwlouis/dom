"""What the owner's messages already saved when their turn was cut off before the reply.

A chat save is stored under an operation ID made from its message row, so one message saves at most once
(dom.artifact_tool). After an interruption that record is the only proof of which version a message made. It is never
inferred from the latest version, the chat or a card. Nothing here returns a title or a body, so notes, results and
traces can't carry private text."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Literal

from dom.artifacts import _owner
from dom.models import StoredMessage
from dom.store import Store
from dom.turn_ledger import _receipt_line, receipt

# Telegram dates a message by its own clock, which may differ from this machine's.
CLOCK_SKEW = timedelta(minutes=1)
# An edit this close before the save may have come after the turn read the message.
COMPOSING = timedelta(minutes=5)
KEEP = 128  # messages whose save began in this process, remembered until newer ones push them out
WRITES = ("create", "revise")
LEAD = (
    "These private draft saves finished before you were cut off. Each is confirmed to the owner separately, so don't "
    "repeat it, save it again or ask the owner to select a version for it. Answer everything else in the unread "
    "messages. If nothing else needs an answer, set no_response."
)


def write_action(name: str, arguments: str) -> tuple[str, dict] | None:
    """The action and arguments of an `artifact` call that would save, or None for any other call."""
    if name != "artifact":
        return None
    try:
        args = json.loads(arguments)
    except (TypeError, ValueError, RecursionError):
        return None
    return (args["action"], args) if isinstance(args, dict) and args.get("action") in WRITES else None


def saved_version(result: str) -> tuple[str, int] | None:
    """The draft and version a tool result says it saved."""
    made = receipt({"name": "artifact", "arguments": '{"action":"revise"}'}, result)
    return (made.facts["id"], made.facts["version"]) if made.outcome == "done" else None


def remember(saves: dict[int, tuple[str, int] | None], row_id: int, made: tuple[str, int] | None = None) -> None:
    """Note that a save for this message began, then what it made. A later refusal never erases a finished save."""
    while row_id not in saves and len(saves) >= KEEP:
        saves.pop(next(iter(saves)))
    saves[row_id] = made or saves.get(row_id)


@dataclass(frozen=True)
class SavedRequest:
    """The version one message made, as the store has it now."""

    row_id: int
    msg_id: int
    action: Literal["create", "revise"] = "revise"
    id: str = ""  # empty when only the record of a deleted creation is left
    version: int = 0
    current_version: int = 0  # 0: the draft has been deleted
    card: Literal["confirmed", "unconfirmed", "none"] = "none"  # Telegram's receipt, an attempt without one, no attempt
    edited: bool = False  # the owner changed the message near or after the save, so the version may not match its words

    @property
    def deleted(self) -> bool:
        return not self.current_version

    @property
    def function(self) -> dict:
        return {"name": "artifact", "arguments": json.dumps({"action": self.action})}

    def result(self) -> str:
        """The tool result for a call that would save this again."""
        if self.deleted:
            return "error: this message's draft was saved and has been deleted since. Nothing was saved now. Don't recreate it."
        return json.dumps({
            "saved": True, "id": self.id, "version": self.version, "current_version": self.current_version,
            "card_confirmed": self.card == "confirmed", "location": "Library → Artifacts",
            "note": "This was saved before you were cut off. This call saved nothing new.",
        }, ensure_ascii=False)

    def refusal(self) -> str:
        """The tool result when the message was edited after its one save."""
        return (f"error: this message already saved v{self.version}, and one message saves once. It was edited around then. "
                "Nothing was saved now. Ask the owner to send what is still missing as a new message.")

    def note(self) -> str:
        """The turn note's line. Card and version facts are stated only as the store has them."""
        if self.deleted:
            return f"Message {self.msg_id}: its draft was saved and has been deleted since. Don't recreate it."
        made = "created a draft as" if self.action == "create" else "saved its change as"
        parts = [f"Message {self.msg_id}: {made} v{self.version} in Library → Artifacts.", {
            "confirmed": "Telegram confirmed its card.",
            "unconfirmed": "Telegram did not confirm its card, so never say a card was sent.",
            "none": "No card is on record, so never say a card was sent.",
        }[self.card]]
        if self.current_version != self.version:
            parts.append(f"The draft has changed since. v{self.current_version} is the latest, not v{self.version}.")
        if self.edited:
            parts.append(f"The owner edited this message around then, so v{self.version} may follow its earlier wording.")
        return " ".join(parts)

    def line(self) -> str:
        """What the owner is told. Code writes it from the checked receipt, never the model."""
        if self.deleted:
            return "the draft i saved for you has been deleted since."
        line = _receipt_line(receipt(self.function, self.result()))
        if self.current_version != self.version:
            line += f" the latest is v{self.current_version}."
        if self.edited:
            line += " you edited that message around then, so send anything still missing as a new one."
        return line


def note(found: Iterable[SavedRequest]) -> str:
    return "\n".join([LEAD, *(item.note() for item in found)])


def _own(store: Store, owner: int, row: StoredMessage) -> bool:
    return bool(row.id and row.msg_id and row.role == "user" and row.authored and not row.is_deleted
                and row.sender_user_id == owner and row.chat_id == str(owner) and _owner(store, owner))


def _at(stamp: str | None) -> datetime | None:
    try:
        at = datetime.fromisoformat(stamp or "")
    except ValueError:
        return None
    return at if at.tzinfo is not None else at.replace(tzinfo=UTC)


def sent_before(row: StoredMessage, started: datetime) -> bool:
    """Whether an earlier process may have worked on this message. An unreadable time may be any time."""
    at = _at(row.created_at)
    return at is None or at <= started + CLOCK_SKEW


def _edited(row: StoredMessage, saved_at: str) -> bool:
    edited, saved = _at(row.updated_at), _at(saved_at)
    return row.is_edited and (edited is None or saved is None or edited > saved - COMPOSING)


def _now(conn: sqlite3.Connection, owner: int, item: SavedRequest) -> SavedRequest:
    """The item with its draft's latest version and its card as they stand."""
    row = conn.execute(
        "SELECT a.current_version, c.version AS claimed, c.message_id FROM artifacts a LEFT JOIN artifact_cards c "
        "ON c.owner_id=a.owner_id AND c.id=a.id AND c.version=? WHERE a.owner_id=? AND a.id=?",
        (item.version, owner, item.id),
    ).fetchone()
    if row is None:
        return replace(item, current_version=0, card="none")
    card = "confirmed" if row["message_id"] else "unconfirmed" if row["claimed"] else "none"
    return replace(item, current_version=row["current_version"], card=card)


def _saved(conn: sqlite3.Connection, owner: int, row: StoredMessage, known: tuple[str, int] | None) -> SavedRequest | None:
    operation = hashlib.sha256(f"chat-{row.id}".encode()).hexdigest()  # as dom.artifact_tool names it
    found = conn.execute(
        "SELECT v.id, v.version, v.parent, v.author, v.created_at, a.thread_id FROM artifact_versions v "
        "JOIN artifacts a USING (owner_id, id) WHERE v.owner_id=? AND v.operation_hash=?", (owner, operation),
    ).fetchone()
    if found is None:
        deleted = known or conn.execute(
            "SELECT 1 FROM artifact_deleted_creates WHERE owner_id=? AND operation_hash=?", (owner, operation),
        ).fetchone()
        key, version = known or ("", 0)
        return SavedRequest(row.id, row.msg_id, id=key, version=version) if deleted else None
    if found["author"] != "dom" or found["thread_id"] != row.thread_id:
        return None
    return _now(conn, owner, SavedRequest(
        row.id, row.msg_id, "create" if found["parent"] is None else "revise", found["id"], found["version"],
        edited=_edited(row, found["created_at"]),
    ))


async def find(
    store: Store, owner_id: int, rows: Iterable[StoredMessage], saves: Mapping[int, tuple[str, int] | None],
) -> list[SavedRequest]:
    """What these messages saved, oldest first. `saves` is what this process saw saved: a revision leaves no trace once
    its draft is deleted, so only that tells a deleted one from a message that never saved."""
    def read(conn):
        return [item for row in rows if _own(store, owner_id, row)
                and (item := _saved(conn, owner_id, row, saves.get(row.id)))]

    return await store.pac_read(read)


def _same_change(conn: sqlite3.Connection, owner: int, item: SavedRequest, action: str, args: dict) -> bool:
    """Whether a call would make the change that `item` already is. A revision counts only while that version is the
    latest: after another edit, the same text can be a deliberate return to it."""
    if item.deleted or action != item.action:
        return False
    made = conn.execute(
        "SELECT v.body, v.parent, a.title, a.kind FROM artifact_versions v "
        "JOIN artifacts a USING (owner_id, id) WHERE v.owner_id=? AND v.id=? AND v.version=?",
        (owner, item.id, item.version),
    ).fetchone()
    if made is None:
        return False
    if action == "create":
        title = args.get("title")
        return (args.get("body") == made["body"] and args.get("kind") == made["kind"]
                and isinstance(title, str) and title.strip() == made["title"])
    if args.get("id") not in (None, item.id) or item.current_version != item.version:
        return False
    if "body" in args:
        return args["body"] == made["body"]
    old, new = args.get("old_text"), args.get("new_text")
    if not isinstance(old, str) or not old or not isinstance(new, str):
        return False
    parent = conn.execute(
        "SELECT body FROM artifact_versions WHERE owner_id=? AND id=? AND version=?", (owner, item.id, made["parent"]),
    ).fetchone()
    return parent is not None and parent["body"].count(old) == 1 and parent["body"].replace(old, new) == made["body"]


async def repeated(
    store: Store, owner_id: int, found: Iterable[SavedRequest], msg_id: int, action: str, args: dict,
) -> str | None:
    """The result for a call that would save again what a cut-off attempt saved, or None when it is a new change.
    The message being answered has used its one save whatever the call says. An earlier message's save is recognised by
    its content, since the newer message may ask for a change of its own."""
    def read(conn):
        if not _owner(store, owner_id):
            return None
        current = [_now(conn, owner_id, item) for item in found]  # it may have changed since the turn was composed
        own = next((item for item in current if item.msg_id == msg_id), None)
        return own or next((item for item in current if _same_change(conn, owner_id, item, action, args)), None)

    item = await store.pac_read(read)
    if item is None:
        return None
    return item.refusal() if item.edited and item.msg_id == msg_id and not item.deleted else item.result()
