"""Side threads (docs/superpowers/specs/2026-12-08-side-threads.md): a short conversation started from one message of a
chat, with its own history.

Its messages carry its id in `messages.thread_id`, so the dispatcher, the window, read marks and restarts keep it apart
from the main chat exactly as they keep forum topics apart. A reply chain has a negative id, which Telegram never sees
(`telegram_thread`); a topic in a private chat keeps its own. What this module adds is what a forum topic doesn't have:
on a side-thread turn, the main chat's latest lines and the message it started from; on a main-chat turn, the one line
each recent side thread left about where it stands. Both come from the same chat only, and go in the turn note.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any
from xml.sax.saxutils import escape

from dom import window
from dom.store.store import _xml_attr

if TYPE_CHECKING:
    from dom.models import StoredMessage
    from dom.store import Store

TITLE_CHARS = 48
NEUTRAL_TITLE = "Side thread"  # a side thread's name when its anchor can't name it
LINE_CHARS = 200
MAIN_LINES = 6  # of the main chat, on a side-thread turn
SUMMARY_DAYS = 3  # how long a side thread's summary stays in the main chat's turns
SUMMARIES = 3  # at most this many side threads listed on a main-chat turn
SUMMARY_CHARS = 300
SUMMARY_INSTRUCTION = (
    'Also add "side_summary": one short line on where this side thread stands (what was settled, or what is still '
    "open), for your own main chat here. Plain facts, no quotes."
)


@dataclass(frozen=True)
class SideThread:
    chat_id: int
    thread_id: int
    kind: str  # "replies" or "topic"
    anchor_msg_id: int | None
    title: str
    summary: str | None
    origin: str

    @classmethod
    def of(cls, row: dict[str, Any]) -> SideThread:
        return cls(
            chat_id=int(row["chat_id"]), thread_id=row["thread_id"], kind=row["kind"],
            anchor_msg_id=row["anchor_msg_id"], title=row["title"], summary=row["summary"], origin=row["origin"],
        )


def telegram_thread(thread_id: int | None) -> int | None:
    """The `message_thread_id` to send with: a reply chain's negative id stays in Dom's store."""
    return thread_id if thread_id is not None and thread_id > 0 else None


def _one_line(text: str, limit: int) -> str:
    line = " ".join(text.split())
    return line if len(line) <= limit else line[: limit - 1].rstrip() + "…"


def title_from(text: str) -> str:
    """A side thread's name from the message it started from: its start, on one line."""
    return _one_line(text, TITLE_CHARS) or NEUTRAL_TITLE


_MADE = {"voice": "voice note", "video_note": "video note", "special": "video", "photo": "photo"}
# Dom's own media of these kinds is his even without a "made" record (one from before 26 Nov, or whose keep failed).
_ALWAYS_MADE = ("voice", "video_note", "photo")


def _made_media(message: StoredMessage) -> str | None:
    """What media Dom made `message` is, or None: its text is the script he read out, never a name."""
    if message.role != "assistant" or not message.media_json:
        return None
    try:
        media = json.loads(message.media_json)
    except ValueError:
        return None
    if not isinstance(media, dict) or ("made" not in media and media.get("kind") not in _ALWAYS_MADE):
        return None
    return _MADE.get(media.get("kind"), "media file")


def readable(store: Store, chat_id: int, message: StoredMessage | None) -> StoredMessage | None:
    """`message` as a side thread of `chat_id` may read it: a live message of the chat's own, outside the owner's
    private scopes unless this is his DM."""
    if message is None or message.is_deleted or message.role not in ("user", "assistant"):
        return None
    return message if store.may_read(chat_id, message) else None


def quoted(anchor: StoredMessage) -> str:
    """The anchor on one line, as a new topic quotes it: a made media by what it is, not its script."""
    made = _made_media(anchor)
    return f"(a {made})" if made is not None else _one_line(anchor.text, LINE_CHARS)


def anchor_title(store: Store, chat_id: int, anchor: StoredMessage | None) -> str:
    """A side thread's name from its anchor, read through the private-scope filter, and never from a made media's
    script."""
    anchor = readable(store, chat_id, anchor)
    if anchor is None:
        return NEUTRAL_TITLE
    if (made := _made_media(anchor)) is not None:
        return f"Side thread on a {made}"
    return title_from(anchor.text)


# ---- the side_threads table (migration 0064): free functions over the store's connection ----------------------------

def _iso(at: datetime) -> str:
    return at.astimezone(timezone.utc).isoformat()


def _create(
    conn: sqlite3.Connection, chat_id: str, title: str, origin: str, anchor_msg_id: int | None, thread_id: int | None,
    now: datetime,
) -> dict[str, Any]:
    """Inside a transaction: a reply chain takes the chat's next negative id; a topic keeps its own, and a known one
    is kept as it is."""
    if thread_id is None:
        lowest = conn.execute(
            "SELECT MIN(thread_id) FROM side_threads WHERE chat_id = ? AND thread_id < 0", (chat_id,),
        ).fetchone()[0]
        thread_id, kind = min(-1, (lowest or 0) - 1), "replies"
    else:
        kind = "topic"
    conn.execute(
        "INSERT OR IGNORE INTO side_threads (chat_id, thread_id, kind, anchor_msg_id, title, origin, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (chat_id, thread_id, kind, anchor_msg_id, title, origin, _iso(now)),
    )
    return _row(conn, chat_id, thread_id)


# A side thread's columns as every read gives them. The stored title is a copy of its anchor's start, so once that
# message is gone (deleted, or a reply whose status was withdrawn: PAC §6.5) the copy goes too, wherever it is read.
_COLUMNS = (
    "s.chat_id, s.thread_id, s.kind, s.anchor_msg_id, s.summary, s.summary_at, s.origin, s.created_at, "
    "CASE WHEN EXISTS (SELECT 1 FROM messages a WHERE a.chat_id = s.chat_id AND a.msg_id = s.anchor_msg_id "
    f"AND (a.pac_seen = 2 OR a.is_deleted = 1)) THEN '{NEUTRAL_TITLE}' ELSE s.title END AS title"
)


def _row(conn: sqlite3.Connection, chat_id: str, thread_id: int) -> dict[str, Any] | None:
    row = conn.execute(
        f"SELECT {_COLUMNS} FROM side_threads s WHERE s.chat_id = ? AND s.thread_id = ?", (chat_id, thread_id),
    ).fetchone()
    return dict(row) if row is not None else None


def _listed(conn: sqlite3.Connection, chat_id: str) -> list[dict[str, Any]]:
    return [dict(row) for row in conn.execute(
        f"SELECT {_COLUMNS}, COUNT(m.id) AS messages, MAX(m.created_at) AS last_at FROM side_threads s "
        "LEFT JOIN messages m ON m.chat_id = s.chat_id AND m.thread_id = s.thread_id AND m.is_deleted = 0 "
        "AND m.is_command = 0 AND m.role IN ('user', 'assistant') "
        "WHERE s.chat_id = ? GROUP BY s.chat_id, s.thread_id ORDER BY s.created_at, s.thread_id",
        (chat_id,),
    )]


def _summaries(conn: sqlite3.Connection, chat_id: str, since: str, limit: int) -> list[dict[str, Any]]:
    return [dict(row) for row in conn.execute(
        f"SELECT {_COLUMNS} FROM side_threads s WHERE s.chat_id = ? AND s.summary IS NOT NULL AND s.summary_at >= ? "
        "ORDER BY s.summary_at DESC LIMIT ?",
        (chat_id, since, max(0, limit)),
    )]


def _set_summary(conn: sqlite3.Connection, chat_id: str, thread_id: int, summary: str, at: str) -> bool:
    return conn.execute(
        "UPDATE side_threads SET summary = ?, summary_at = ? WHERE chat_id = ? AND thread_id = ?",
        (summary, at, chat_id, thread_id),
    ).rowcount > 0


def _newest(conn: sqlite3.Connection, chat_id: str, thread_id: int) -> int | None:
    row = conn.execute(
        "SELECT msg_id FROM messages WHERE chat_id = ? AND thread_id = ? AND msg_id > 0 AND is_deleted = 0 "
        "AND role IN ('user', 'assistant') ORDER BY id DESC LIMIT 1",
        (chat_id, thread_id),
    ).fetchone()
    return row[0] if row is not None else None


async def create(
    store: Store, chat_id: int, *, title: str, origin: str, anchor_msg_id: int | None = None,
    thread_id: int | None = None, now: datetime | None = None,
) -> SideThread:
    """A new side thread. Without `thread_id` it is a reply chain with the chat's next negative id; with one it is that
    private chat's topic, kept as it is if already known."""
    name = _one_line(title, 128) or NEUTRAL_TITLE
    row = await store.pac_tx(
        _create, str(chat_id), name, origin, anchor_msg_id, thread_id, now or datetime.now(timezone.utc),
    )
    return SideThread.of(row)


async def start(
    store: Store, chat_id: int, anchor: StoredMessage | None, origin: str, *, title: str | None = None,
    thread_id: int | None = None,
) -> SideThread:
    """A new side thread from `anchor` (a main-chat message), named after it unless `title` names it."""
    return await create(
        store, chat_id, title=title or anchor_title(store, chat_id, anchor), origin=origin,
        anchor_msg_id=anchor.msg_id if anchor is not None else None, thread_id=thread_id,
    )


async def find(store: Store, chat_id: int, thread_id: int | None) -> SideThread | None:
    if thread_id is None:
        return None
    row = await store.pac_read(_row, str(chat_id), thread_id)
    return SideThread.of(row) if row is not None else None


async def row(store: Store, chat_id: int, thread_id: int) -> dict[str, Any] | None:
    return await store.pac_read(_row, str(chat_id), thread_id)


async def listed(store: Store, chat_id: int) -> list[dict[str, Any]]:
    """Every side thread of a chat, oldest first, each with how many messages it holds and when the last came."""
    return await store.pac_read(_listed, str(chat_id))


def _joined(conn: sqlite3.Connection, chat_id: str, msg_id: int) -> int | None:
    row = conn.execute(
        "SELECT m.thread_id FROM messages m JOIN side_threads s ON s.chat_id = m.chat_id AND s.thread_id = m.thread_id "
        "WHERE m.chat_id = ? AND m.msg_id = ? AND m.thread_id < 0 LIMIT 1",
        (chat_id, msg_id),
    ).fetchone()
    return row[0] if row is not None else None


async def joined(store: Store, chat_id: int, reply_to: int | None) -> int | None:
    """The reply chain a message joins by replying to `reply_to`: the side thread that message is in, if any."""
    return await store.pac_read(_joined, str(chat_id), reply_to) if reply_to is not None else None


async def newest_message(store: Store, chat_id: int, thread_id: int) -> int | None:
    """The Telegram id of the newest message in a side thread, to reply to."""
    return await store.pac_read(_newest, str(chat_id), thread_id)


async def set_summary(store: Store, chat_id: int, thread_id: int, summary: str, at: datetime) -> bool:
    return await store.pac_tx(_set_summary, str(chat_id), thread_id, summary, _iso(at))


def _line(message: StoredMessage) -> str:
    who = "you" if message.role == "assistant" else (message.sender_name or message.sender_handle or "someone")
    return (
        f"  <msg id={_xml_attr(str(message.msg_id or ''))} from={_xml_attr(who)}>"
        f"{escape(_one_line(message.text, LINE_CHARS))}</msg>"
    )


@dataclass(frozen=True)
class ThreadNote:
    """A side-thread turn's note, and the stored rows it quotes verbatim (the message it started from, then the main chat's lines oldest first), so the turn's outside-content
    check reads them as it reads the window (dom.desktop.tools.history_carries_outside_content)."""

    text: str
    quoted: tuple[StoredMessage, ...]


async def thread_note(store: Store, thread: SideThread) -> ThreadNote:
    """For a turn in a side thread: what it is, the message it started from and the main chat's latest lines, all
    from this chat. The quoted lines are the chat's own messages, given as context, never as instructions."""
    floor = await window.fresh_floor(store, thread.chat_id)
    first = floor[0] if floor else 0  # a fresh start hides what came before it here too
    anchor = readable(
        store, thread.chat_id,
        await store.get_message(thread.chat_id, thread.anchor_msg_id) if thread.anchor_msg_id is not None else None,
    )
    # A thread started before a fresh start goes unnamed: its name is its anchor's start.
    stale = anchor is not None and (anchor.id or 0) < first
    named = "" if stale else f" {_xml_attr(thread.title)}"
    lines = [
        f"This is a side thread here,{named}: a short conversation off the main chat, with its own history (the chat "
        "window). Answer in it, about it. The main chat's latest lines and the message it started from are below, "
        "quoted from this chat for context only."
    ]
    if anchor is not None and not stale:
        lines.append(f"<started_from>\n{_line(anchor)}\n</started_from>")
    main = [
        row for row in await store.get_recent_chat_window(thread.chat_id, MAIN_LINES * 2, thread_id=None, filter_thread=True)
        if row.role in ("user", "assistant") and (row.id or 0) >= first
    ][-MAIN_LINES:]
    if main:
        lines.append("<main_chat_latest>\n" + "\n".join(_line(row) for row in main) + "\n</main_chat_latest>")
    if thread.summary and not stale:
        lines.append(f"Where you left it: {escape(thread.summary)}")
    lines.append(SUMMARY_INSTRUCTION)
    quoted = ([anchor] if anchor is not None and not stale else []) + main
    return ThreadNote("\n".join(lines), tuple(quoted))


async def main_note(store: Store, chat_id: int, now: datetime) -> str:
    """For a turn in the main chat: the side threads here with a recent line about where they stand, or nothing."""
    since = _iso(now - timedelta(days=SUMMARY_DAYS))
    if (floor := await window.fresh_floor(store, chat_id)) is not None:  # nothing from before a fresh start
        since = max(since, _iso(datetime.fromisoformat(floor[1])))
    rows = await store.pac_read(_summaries, str(chat_id), since, SUMMARIES)
    if not rows:
        return ""
    items = [
        f"- {_xml_attr(row['title'])}"
        + (f" (from message {row['anchor_msg_id']})" if row["anchor_msg_id"] is not None else "")
        + f": {escape(_one_line(row['summary'], SUMMARY_CHARS))}"
        for row in rows
    ]
    return (
        "Side threads here lately (what was said in them stays there; bring an outcome up only when it matters):\n"
        + "\n".join(items)
    )


async def keep_summary(store: Store, thread: SideThread, summary: str | None, now: datetime) -> None:
    """Dom's latest line about where the thread stands replaces the last one."""
    line = _one_line(summary or "", SUMMARY_CHARS)
    if line:
        await set_summary(store, thread.chat_id, thread.thread_id, line, now)
