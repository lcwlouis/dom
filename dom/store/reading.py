"""Reading messages back: unread text, windows, search. Part of `Store` (dom/store/store.py)."""

from __future__ import annotations

import json
import re
import sqlite3
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone, tzinfo
from typing import Any, Callable, Iterable
from xml.sax.saxutils import escape, quoteattr

from dom.models import StoredMessage
from dom.store.store import (
    _MESSAGE_COLUMNS,
    _MESSAGE_COLUMNS_M,
    _PRIVATE_SCOPES_SQL,
    _UNREAD_SQL,
    ANSWERED_MOST,
    REMOVED_REPLY,
    RenderedWindow,
    UnreadText,
    _read_media_json,
    _roles,
    _row_to_message,
    _topic_key,
    format_chat_window_xml,
    render_chat_window,
    style_lines,
)
from dom.store.store import (
    _now_here as _now,
)
from dom.style import BASELINE, TURN_GAP, Line, RoomStyle, measure_room


# ---- the unread rule, as bounds on the (chat_id, msg_id) index ---------------------------------------------------------
# A message is unread when its id is past its topic's cursor (`chat_topic_reads`, the topic being COALESCE(thread_id, 0)).
# A topic without a row has cursor 0, but a chat with no rows at all has one cursor, `chats.last_read_msg_id` (0 when
# missing). Every piece below reads the cursors inside the statement that uses it, so a read is one snapshot. An id that
# is zero or negative (a retired bot's) is never past a cursor of 0 or more, so it is never unread.
_CHAT_CURSOR = "COALESCE((SELECT c0.last_read_msg_id FROM chats c0 WHERE c0.chat_id = :chat), 0)"
_DEFAULT_CURSOR = (  # a topic without a row of its own
    f"(CASE WHEN EXISTS (SELECT 1 FROM chat_topic_reads r0 WHERE r0.chat_id = :chat) THEN 0 ELSE {_CHAT_CURSOR} END)"
)
_TOPIC_CURSOR = (  # the cursor of topic `:key`
    "COALESCE((SELECT t.last_read_msg_id FROM chat_topic_reads t WHERE t.chat_id = :chat AND t.thread_id = :key), "
    f"{_DEFAULT_CURSOR})"
)
_ROW_CURSOR = (  # the cursor of the topic the row `m` is in
    "COALESCE((SELECT t.last_read_msg_id FROM chat_topic_reads t WHERE t.chat_id = :chat "
    f"AND t.thread_id = COALESCE(m.thread_id, 0)), {_DEFAULT_CURSOR})"
)
# For every topic at once, the one bound that excludes only read rows: the lowest topic cursor, or lower where a topic
# without a row has unread messages under it (they are unread from id 1, and only a scan can tell). That scan stops at
# the first such message, counts only rows a read could count, and is skipped when no cursor is above 0. It is also skipped
# when every topic has a row, as in nearly every chat, where it would find nothing and so read the whole history.
_LOWEST = "(SELECT MIN(t.last_read_msg_id) FROM chat_topic_reads t WHERE t.chat_id = :chat)"
_TOPICS_WITH_ROW = "(SELECT t.thread_id FROM chat_topic_reads t WHERE t.chat_id = :chat)"
# The topics come one index step each, however many messages they hold. General is not all in that index (its thread is
# NULL as a rule), so it counts as there.
_ROWLESS_TOPIC = (
    f"(0 NOT IN {_TOPICS_WITH_ROW} OR EXISTS (WITH RECURSIVE topic(id) AS ("
    "SELECT MIN(a.thread_id) FROM messages a INDEXED BY idx_messages_thread WHERE a.chat_id = :chat AND a.thread_id IS NOT NULL "
    "UNION ALL SELECT (SELECT MIN(b.thread_id) FROM messages b INDEXED BY idx_messages_thread "
    "WHERE b.chat_id = :chat AND b.thread_id > topic.id) FROM topic WHERE topic.id IS NOT NULL) "
    f"SELECT 1 FROM topic WHERE topic.id IS NOT NULL AND topic.id NOT IN {_TOPICS_WITH_ROW}))"
)
_FIRST_ROWLESS = (
    f"(CASE WHEN {_ROWLESS_TOPIC} THEN (SELECT u.msg_id FROM messages u WHERE u.chat_id = :chat AND u.msg_id > 0 "
    f"AND u.msg_id <= {_LOWEST} AND COALESCE(u.thread_id, 0) NOT IN {_TOPICS_WITH_ROW} "
    "AND u.is_deleted = 0 AND u.is_command = 0 AND u.role = 'user' "
    "ORDER BY u.msg_id LIMIT 1) END)"
)
_FLOOR = (
    f"(CASE WHEN {_LOWEST} IS NULL THEN {_CHAT_CURSOR} "
    f"ELSE MIN({_LOWEST}, COALESCE({_FIRST_ROWLESS} - 1, {_LOWEST})) END)"
)
# A row at or under the lowest cursor can only be unread if its topic has no row: a cheap test that spares most of the
# rows the floor could not exclude (those under it, when it was lowered) their lookup of their own cursor.
_MAYBE_UNREAD = (
    f"(m.msg_id > {_LOWEST} OR COALESCE(m.thread_id, 0) NOT IN "
    "(SELECT t.thread_id FROM chat_topic_reads t WHERE t.chat_id = :chat))"
)
_UNREAD_ROW = "m.chat_id = :chat AND m.is_deleted = 0 AND m.is_command = 0 AND m.role = 'user'"
PREVIEW_BATCH = 8  # rooms per statement of chat_previews; few, as an unread count can scan a long history under the lock


@dataclass
class TopicRows:
    """Request-local row IDs for Context. Keep shared events once, even with many side threads."""

    chat_id: str
    changes: tuple[int, int]
    floor: int | None
    limit: int
    by_topic: dict[int, list[int]]
    events: list[int]


class ReadingMixin:
    # ---- reading ----------------------------------------------------------

    @staticmethod
    def _unread_clause(thread_id: int | None, filter_thread: bool) -> tuple[str, dict[str, Any]]:
        """`AND ...` for the rows of chat `:chat` (alias `m`) that are unread, in the topic asked for or in every one.
        The same rule as `_UNREAD_SQL` (dom/store/store.py), which stays the reference it is tested against, but
        with the cursor taken once as a bound on `(chat_id, msg_id)` instead of once per row."""
        if filter_thread:
            # One topic: its cursor is one value, so every row it can return lies past it.
            clause = f" AND m.msg_id > {_TOPIC_CURSOR}"
            if thread_id is None:
                return clause + " AND m.thread_id IS NULL", {"key": 0}
            return clause + " AND m.thread_id = :thread", {"key": _topic_key(thread_id), "thread": thread_id}
        return f" AND m.msg_id > {_FLOOR} AND {_MAYBE_UNREAD} AND m.msg_id > {_ROW_CURSOR}", {}

    async def get_unread(
        self, chat_id: int | str, *, thread_id: int | None = None, filter_thread: bool = False,
    ) -> tuple[int, StoredMessage | None]:
        return await self._run(self._get_unread, str(chat_id), thread_id, filter_thread)

    def _get_unread(
        self, chat_id: str, thread_id: int | None = None, filter_thread: bool = False,
    ) -> tuple[int, StoredMessage | None]:
        hide = "" if self._is_owner_chat(chat_id) else f" AND m.visibility_scope NOT IN {_PRIVATE_SCOPES_SQL}"
        unread, args = self._unread_clause(thread_id, filter_thread)
        # Count ids first. A window over the full message rows would buffer the entire unread backlog.
        row = self._conn.execute(
            "WITH summary AS (SELECT COUNT(*) AS unread_count, MAX(m.msg_id) AS newest "
            f"FROM messages m WHERE {_UNREAD_ROW}{unread}{hide}) "
            f"SELECT {_MESSAGE_COLUMNS_M}, s.unread_count FROM summary s JOIN messages m "
            "ON m.chat_id = :chat AND m.msg_id = s.newest",
            {"chat": chat_id, **args},
        ).fetchone()
        return (row["unread_count"], _row_to_message(row)) if row is not None else (0, None)

    async def unread_human_turn(self, chat_id: int | str, through_msg_id: int, thread_id: int | None) -> list[UnreadText]:
        """What a turn answers, oldest first: the newest unread human message in one topic (None for General or a chat
        without topics) up to `through_msg_id`, with the unread ones its sender sent just before it (no one else's in
        between, none more than TURN_GAP apart, at most ANSWERED_MOST). A catch-up turn after Dom was away answers the
        latest burst, never the whole backlog. Each item carries whether it is the owner's own words and its msg_id. A
        chat other than the owner's DM never sees his private scopes here."""
        return await self._run(self._unread_human_turn, str(chat_id), through_msg_id, thread_id)

    def _unread_human_turn(self, chat_id: str, through_msg_id: int, thread_id: int | None) -> list[UnreadText]:
        hide = "" if self._is_owner_chat(chat_id) else f" AND m.visibility_scope NOT IN {_PRIVATE_SCOPES_SQL}"
        unread, args = self._unread_clause(thread_id, True)
        rows = self._conn.execute(
            f"SELECT m.text, m.sender_user_id, m.created_at, m.authored, m.msg_id, "
            # The media's kind; 'unknown' for media whose kind can't be read, so it counts as outside (dom.desktop.tools).
            "CASE WHEN m.media_json IS NULL THEN NULL WHEN NOT json_valid(m.media_json) THEN 'unknown' "
            "ELSE COALESCE(NULLIF(json_extract(m.media_json, '$.kind'), ''), "
            "NULLIF(json_extract(m.media_json, '$.type'), ''), 'unknown') END, m.reply_to_msg_id "
            f"FROM messages m WHERE {_UNREAD_ROW} AND m.is_bot = 0 AND m.msg_id <= :through{unread}{hide} "
            "ORDER BY m.msg_id DESC LIMIT :most",
            {"chat": chat_id, "through": through_msg_id, "most": ANSWERED_MOST, **args},
        ).fetchall()
        run: list[UnreadText] = []
        sender, later = None, None
        for text, who, at, authored, msg_id, media_kind, reply_to in rows:
            try:
                when = datetime.fromisoformat(at)
            except (TypeError, ValueError):
                break
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
            if run and (who != sender or later is None or later - when > TURN_GAP):
                break
            sender, later = who, when
            if text:
                run.append(UnreadText(text, bool(authored), msg_id, who, media_kind, reply_to, at))
        run.reverse()
        return run

    async def get_unread_topics(self, chat_id: int | str) -> list[tuple[int | None, int, StoredMessage]]:
        """Unread messages grouped by forum topic (`None` for General/non-forum), ordered by earliest unread msg_id."""
        return await self._run(self._get_unread_topics, str(chat_id))

    def _get_unread_topics(self, chat_id: str) -> list[tuple[int | None, int, StoredMessage]]:
        hide = "" if self._is_owner_chat(chat_id) else f" AND m.visibility_scope NOT IN {_PRIVATE_SCOPES_SQL}"
        unread, _ = self._unread_clause(None, False)
        # One row per topic: its newest unread message joined back by the unique (chat_id, msg_id).
        rows = self._conn.execute(
            "WITH topics AS ("
            "SELECT m.thread_id, MIN(m.msg_id) AS first_id, MAX(m.msg_id) AS last_id, COUNT(*) AS unread_count "
            f"FROM messages m WHERE {_UNREAD_ROW}{unread}{hide} "
            "GROUP BY m.thread_id) "
            f"SELECT {_MESSAGE_COLUMNS_M}, t.unread_count FROM topics t "
            "JOIN messages m ON m.chat_id = :chat AND m.msg_id = t.last_id ORDER BY t.first_id ASC",
            {"chat": chat_id},
        ).fetchall()
        return [(row["thread_id"], row["unread_count"], _row_to_message(row)) for row in rows]

    async def has_unread_human(
        self, chat_id: int | str, *, thread_id: int | None = None, filter_thread: bool = False,
    ) -> bool:
        return await self._run(self._has_unread_human, str(chat_id), thread_id, filter_thread)

    def _has_unread_human(self, chat_id: str, thread_id: int | None = None, filter_thread: bool = False) -> bool:
        unread, args = self._unread_clause(thread_id, filter_thread)
        return self._conn.execute(
            f"SELECT 1 FROM messages m WHERE {_UNREAD_ROW} AND m.is_bot = 0{unread} LIMIT 1",
            {"chat": chat_id, **args},
        ).fetchone() is not None

    async def get_unread_media_to_describe(
        self, chat_id: int | str, limit: int, *, thread_id: int | None = None, filter_thread: bool = False,
        include_bots: bool = False,
    ) -> list[tuple[int, dict]]:
        """(msg_id, media) of undescribed attachments among the last `limit` unread messages."""
        return await self._run(
            self._get_unread_media_to_describe, str(chat_id), limit, thread_id, filter_thread, include_bots,
        )

    def _get_unread_media_to_describe(
        self, chat_id: str, limit: int, thread_id: int | None = None, filter_thread: bool = False,
        include_bots: bool = False,
    ) -> list[tuple[int, dict]]:
        hide = "" if self._is_owner_chat(chat_id) else f" AND m.visibility_scope NOT IN {_PRIVATE_SCOPES_SQL}"
        unread, args = self._unread_clause(thread_id, filter_thread)
        rows = self._conn.execute(
            "SELECT m.msg_id, m.media_json, m.is_bot FROM messages m "
            f"WHERE {_UNREAD_ROW}{unread}{hide} ORDER BY m.msg_id DESC LIMIT :limit",
            {"chat": chat_id, "limit": limit, **args},
        ).fetchall()
        found = []
        for row in reversed(rows):
            media = _read_media_json(row["media_json"])
            if not media or media.get("description") is not None:
                continue
            if row["is_bot"] and (not include_bots or media.get("kind") == "document"):
                continue
            found.append((row["msg_id"], media))
        return found

    async def last_answer_id(self, chat_id: int | str, thread_id: int | None = None) -> int | None:
        """The row of Dom's newest message in this topic: he has seen what people wrote before it."""
        return await self._run(lambda: self._conn.execute(
            "SELECT MAX(id) FROM messages WHERE chat_id = ? AND role = 'assistant' AND thread_id IS ?",
            (str(chat_id), thread_id),
        ).fetchone()[0])

    async def latest_chat_message(self, chat_id: int | str) -> tuple[int, str] | None:
        """Latest visible Telegram message id and timestamp, excluding owner events."""
        return await self._run(self._latest_chat_message, str(chat_id))

    def _latest_chat_message(self, chat_id: str) -> tuple[int, str] | None:
        hide = "" if self._is_owner_chat(chat_id) else f" AND visibility_scope NOT IN {_PRIVATE_SCOPES_SQL}"
        row = self._conn.execute(
            "SELECT msg_id, created_at FROM messages WHERE chat_id = ? AND msg_id IS NOT NULL "
            f"AND is_deleted = 0 AND is_command = 0 AND role IN ('user', 'assistant'){hide} ORDER BY msg_id DESC LIMIT 1",
            (chat_id,),
        ).fetchone()
        return (row["msg_id"], row["created_at"]) if row is not None else None

    async def group_activity(
        self, chat_id: int, since: datetime, day_ago: datetime, offset_minutes: int, hours: list[int],
    ) -> tuple[int, int, int]:
        """What people (not bots, commands or deleted rows) wrote in a chat: messages since `since`, those since
        `day_ago`, and those since `since` written in one of the three `hours` of a clock `offset_minutes` from UTC. Today's
        offset is used for every day, so a clock change moves the older ones by an hour."""
        def select() -> tuple[int, int, int]:
            row = self._conn.execute(
                "SELECT COUNT(*), TOTAL(created_at >= ?), "
                "TOTAL(CAST(strftime('%H', created_at, ?) AS INTEGER) IN (?, ?, ?)) "
                "FROM messages WHERE chat_id = ? AND created_at >= ? AND role = 'user' AND is_bot = 0 "
                "AND is_deleted = 0 AND is_command = 0",
                (day_ago.astimezone(timezone.utc).isoformat(), f"{offset_minutes:+d} minutes", *hours, str(chat_id),
                 since.astimezone(timezone.utc).isoformat()),
            ).fetchone()
            return int(row[0]), int(row[1]), int(row[2])

        return await self._run(select)

    async def recent_replies(self, limit: int = 3) -> list[dict[str, Any]]:
        """Dom's latest sent reply in each approved chat, newest first, for the dashboard's Home. A reply whose status
        was withdrawn shows as the window shows it (PAC §6.5)."""
        return await self._run(lambda: [
            dict(row) for row in self._conn.execute(
                f"SELECT m.chat_id, CASE WHEN m.pac_seen = 2 THEN '{REMOVED_REPLY}' ELSE m.text END AS text, "
                "m.created_at, m.role, CASE WHEN m.pac_seen = 2 THEN NULL ELSE m.media_json END AS media_json "
                # Seek backwards on (chat_id, id) until the first qualifying reply. Arrival order selects
                # each chat's row even if an older Telegram message was recorded late.
                "FROM chats c JOIN messages m ON m.id = ("
                "SELECT id FROM messages WHERE chat_id = c.chat_id AND role = 'assistant' AND is_deleted = 0 "
                "AND is_command = 0 AND msg_id IS NOT NULL ORDER BY id DESC LIMIT 1) "
                "WHERE c.authorization_status = 'approved' ORDER BY m.created_at DESC, m.id DESC LIMIT ?",
                (max(1, min(limit, 20)),),
            )
        ])

    async def today_timeline(self, owner_id: int, start: datetime, now: datetime) -> list[dict[str, Any]]:
        """Home's local day in one read. Only the owner's own DM can contribute message text or playable media."""
        bounds = {"owner": str(owner_id), "start": start.astimezone(timezone.utc).isoformat(),
                  "now": now.astimezone(timezone.utc).isoformat()}
        # Start at each visible chat and seek its (chat_id, created_at) range, including on a fresh database
        # where SQLite has no statistics and otherwise walks every message from every previous day.
        return await self._run(lambda: [dict(row) for row in self._conn.execute("""
            WITH sent AS (
                SELECT m.id, m.created_at AS at, m.chat_id, m.msg_id,
                       CASE WHEN m.chat_id = :owner THEN m.text ELSE '' END AS text,
                       CASE WHEN json_valid(m.media_json) THEN m.media_json END AS media
                FROM chats c CROSS JOIN messages m ON m.chat_id = c.chat_id
                WHERE c.authorization_status = 'approved' AND c.reachable = 1 AND c.hidden = 0 AND m.role = 'assistant'
                  AND m.is_deleted = 0 AND m.pac_seen < 2 AND m.msg_id IS NOT NULL
                  AND m.created_at BETWEEN :start AND :now
            ), messages_today AS (
                SELECT id, at, chat_id, msg_id, text,
                       CASE json_extract(media, '$.kind')
                           WHEN 'photo' THEN 'photo' WHEN 'special' THEN 'photo'
                           WHEN 'voice' THEN 'voice' WHEN 'video_note' THEN 'video_note'
                           ELSE 'reply' END AS kind,
                       CASE WHEN chat_id = :owner THEN json_extract(media, '$.file') IS NOT NULL ELSE 0 END AS kept,
                       CASE WHEN chat_id = :owner THEN json_extract(media, '$.still_file') IS NOT NULL ELSE 0 END AS still,
                       0 AS quiet_count
                FROM sent
            ), events AS (
                SELECT * FROM messages_today
                UNION ALL
                SELECT id, fired_at, chat_id, NULL, text, 'reminder', 0, 0, 0 FROM reminders
                WHERE chat_id = :owner AND fired_at BETWEEN :start AND :now
                UNION ALL
                SELECT id, created_at, chat_id, NULL, text, 'import', 0, 0, 0 FROM messages
                WHERE chat_id = :owner AND role = 'event' AND is_deleted = 0
                  AND created_at BETWEEN :start AND :now AND text GLOB 'Filed [0-9]* imported fact*'
                UNION ALL
                SELECT h.id, h.created_at, :owner, NULL, g.text, 'checkin', 0, 0, 0
                FROM goal_history h JOIN goals g ON h.goal_id = g.id
                WHERE h.kind = 'checkin' AND h.created_at BETWEEN :start AND :now
                UNION ALL
                SELECT MAX(t.id), MAX(t.at), t.chat_id, NULL, '', 'quiet', 0, 0, COUNT(*)
                FROM turns t JOIN chats c ON t.chat_id = c.chat_id
                WHERE c.authorization_status = 'approved' AND c.reachable = 1 AND c.hidden = 0 AND t.at BETWEEN :start AND :now
                  AND t.outcome = 'Stayed quiet'
                GROUP BY t.chat_id
            ), ranked AS (
                SELECT *, COUNT(*) FILTER (WHERE kind <> 'quiet') OVER () AS day_count,
                       kind IN ('photo', 'voice', 'video_note') AS is_media,
                       COUNT(*) OVER (PARTITION BY kind IN ('photo', 'voice', 'video_note')) AS kind_count,
                       ROW_NUMBER() OVER (PARTITION BY kind IN ('photo', 'voice', 'video_note')
                                          ORDER BY at DESC, id DESC) AS kind_rank,
                       ROW_NUMBER() OVER (ORDER BY at DESC, id DESC, kind) AS day_rank
                FROM events
            )
            SELECT * FROM ranked WHERE day_rank <= 96 OR (is_media AND kind_rank <= 3) ORDER BY day_rank
            """, bounds)])

    async def room_lines(self, chat_id: int | str | None, *, private: bool, limit: int = 400) -> list[Line]:
        """The newest messages in one chat (or, with None, in every chat) for its RoomStyle, oldest first. `private`
        False leaves the owner's private scopes out, for a turn anywhere but the owner's DM."""
        chat = None if chat_id is None else str(chat_id)
        return await self._run(lambda: style_lines(self._conn, chat_id=chat, limit=limit, private=private))

    async def group_style_lines(self, chat_id: int | str | None, since: str) -> list[Line]:
        """A group's messages since `since` (with None, every group's), oldest first, bare media included, for its
        room-style profile (dom.room_style). The owner's private scopes are never read."""
        chat = None if chat_id is None else str(chat_id)
        lines = await self._run(lambda: style_lines(self._conn, chat_id=chat, since=since, private=False, media=True))
        return lines if chat is not None else [line for line in lines if line.chat.startswith("-")]

    async def room_style(self, chat_id: int | str, *, private: bool) -> RoomStyle:
        """How this chat texts (dom.style.measure_room), else all chats, else the measured baseline. All chats are read
        only when this one has too few messages to measure."""
        return (
            measure_room(await self.room_lines(chat_id, private=private))
            or measure_room(await self.room_lines(None, private=private))
            or BASELINE
        )

    async def recent_dom_bubbles(self, limit: int = 100, *, private: bool) -> tuple[str, ...]:
        """Dom's newest `limit` bubbles across chats, newest first, for the repeat gate. Their text never reaches a
        prompt; `private` False leaves out the owner's private scopes all the same, and a reply composed under an
        activity status (PAC §6.5: it stays in the chat that heard it) is never read here."""
        hide = "" if private else f" AND visibility_scope NOT IN {_PRIVATE_SCOPES_SQL}"
        return await self._run(lambda: tuple(row[0] for row in self._conn.execute(
            "SELECT text FROM messages WHERE role = 'assistant' AND is_deleted = 0 AND is_command = 0 AND pac_seen = 0 AND text != '' "
            f"AND NOT (media_json IS NOT NULL AND text LIKE '[%'){hide} ORDER BY id DESC LIMIT ?", (limit,),
        )))

    async def dom_said(
        self, chat_id: int | str, match: str, *, thread_id: int | None, since: tuple[int, str], shortest: int,
        limit: int,
    ) -> list[tuple[int, str, str]]:
        """Dom's own messages in one chat (and one side thread, or the main chat) that match an FTS query, best first,
        as (row id, when, text): none before `since` (first row id, after this time), never a deleted one, one Dom was
        told to forget, a code-written notice, media or a reply composed under an activity status (dom.companion)."""
        return await self._run(lambda: [tuple(row) for row in self._conn.execute(
            "SELECT m.id, m.created_at, m.text FROM messages_fts JOIN messages m ON m.id = messages_fts.rowid "
            "WHERE messages_fts MATCH ? AND m.chat_id = ? AND m.role = 'assistant' AND m.thread_id IS ? "
            "AND m.id >= ? AND m.created_at > ? "
            "AND m.is_deleted = 0 AND m.is_command = 0 AND m.excluded_from_memory = 0 AND m.pac_seen = 0 "
            "AND m.media_json IS NULL AND m.origin IS NULL AND length(m.text) >= ? "
            "ORDER BY messages_fts.rank LIMIT ?",
            (match, str(chat_id), thread_id, *since, shortest, limit),
        )])

    async def chat_said(
        self, chat_id: int | str, *, thread_id: int | None, since: tuple[int, str], limit: int, mine: bool = False,
    ) -> list[StoredMessage]:
        """The newest `limit` messages from people and from Dom in one chat and side thread (or the main chat) that may
        still be quoted back, oldest first (dom.companion): the same ones left out as `dom_said`, and outside the
        owner's DM his private scopes. `mine`: only what Dom and the owner said themselves (dom.guard), never what he
        forwarded, and of Dom's media only voice and round video notes, whose text is spoken: a picture's is the prompt
        it was made from, which nobody in the chat read."""
        hide = "" if self._is_owner_chat(str(chat_id)) else f" AND visibility_scope NOT IN {_PRIVATE_SCOPES_SQL}"
        mine_args: tuple = ()
        if mine:
            hide += (
                " AND (role = 'assistant' AND (media_json IS NULL OR CASE WHEN json_valid(media_json) "
                "THEN json_extract(media_json, '$.kind') END IN ('voice', 'video_note')) "
                "OR role = 'user' AND sender_user_id = ? AND authored = 1)"
                # Where the time starts, found by time: without it the scan by id below would walk the chat's whole
                # history when few rows match. MIN(+id) keeps SQLite on the (chat_id, created_at) index.
                " AND id >= (SELECT COALESCE(MIN(+id), 9223372036854775807) FROM messages "
                "WHERE chat_id = ? AND created_at > ?)"
            )
            mine_args = (self.owner_id, str(chat_id), since[1])
        return await self._run(lambda: [_row_to_message(row) for row in reversed(self._conn.execute(
            f"SELECT {_MESSAGE_COLUMNS} FROM messages WHERE chat_id = ? AND thread_id IS ? "
            "AND role IN ('user', 'assistant') AND id >= ? AND created_at > ? "
            "AND is_deleted = 0 AND is_command = 0 AND excluded_from_memory = 0 AND pac_seen = 0 "
            f"AND text != ''{hide} ORDER BY id DESC LIMIT ?",
            (str(chat_id), thread_id, *since, *mine_args, limit),
        ).fetchall())])

    async def forgotten_at(self, chat_id: int | str) -> str | None:
        """When something was last forgotten: the latest Forget of a fact anywhere, or the newest message of this chat
        that was told to be left out of memory."""
        return await self._run(lambda: self._conn.execute(
            "SELECT MAX(at) FROM (SELECT MAX(created_at) AS at FROM memory_events WHERE op = 'forget' UNION ALL "
            "SELECT MAX(created_at) FROM messages WHERE chat_id = ? AND excluded_from_memory = 1)", (str(chat_id),),
        ).fetchone()[0])

    async def get_recent_chat_window(
        self, chat_id: int | str, limit: int = 35, *, through_id: int | None = None,
        thread_id: int | None = None, filter_thread: bool = False,
    ) -> list[StoredMessage]:
        return await self._run(self._get_recent_chat_window, str(chat_id), limit, through_id, thread_id, filter_thread)

    @staticmethod
    def _thread_view(thread: int | str) -> tuple[str, tuple[Any, ...]]:
        """`thread` for a dashboard read: "all" (every message), "main" (none from a side thread) or one side thread's id."""
        if thread == "all":
            return "", ()
        if thread == "main":
            return " AND (thread_id IS NULL OR thread_id NOT IN (SELECT thread_id FROM side_threads s WHERE s.chat_id = messages.chat_id))", ()
        return " AND thread_id = ?", (int(thread),)

    async def get_recent_chat_messages(
        self, chat_id: int | str, limit: int = 20, *, before_id: int | None = None, include_events: bool = False,
        include_reports: bool = False, thread: int | str = "all",
    ) -> tuple[list[StoredMessage], int | None]:
        """Visible user/assistant messages in a chat, newest first, with a cursor (the oldest returned row id)
        when more older messages exist. `include_events` adds the chat's event notes (what Dom reads beside them);
        `thread` narrows them to the main chat or one side thread (`_thread_view`)."""
        return await self._run(
            self._get_recent_chat_messages, str(chat_id), limit, before_id, include_events, include_reports, thread,
        )

    def _get_recent_chat_messages(
        self, chat_id: str, limit: int, before_id: int | None, include_events: bool = False, include_reports: bool = False,
        thread: int | str = "all",
    ) -> tuple[list[StoredMessage], int | None]:
        limit = max(1, min(limit, 100))
        hide = "" if self._is_owner_chat(chat_id) else f" AND visibility_scope NOT IN {_PRIVATE_SCOPES_SQL}"
        reports = " OR (role = 'event' AND origin = 'task-report')" if include_reports else ""
        narrow, narrow_args = self._thread_view(thread)
        where = f"chat_id = ? AND is_deleted = 0 AND (role IN {_roles(include_events)}{reports}){hide}{narrow}"
        args: list[Any] = [chat_id, *narrow_args]
        if before_id is not None:
            where += " AND id < ?"
            args.append(before_id)
        rows = self._conn.execute(
            f"SELECT {_MESSAGE_COLUMNS} FROM messages WHERE {where} ORDER BY id DESC LIMIT ?",
            (*args, limit + 1),
        ).fetchall()
        has_more = len(rows) > limit
        page = [_row_to_message(r) for r in rows[:limit]]
        next_before = page[-1].id if has_more and page else None
        return page, next_before

    async def get_chat_messages_after(
        self, chat_id: int | str, after_id: int, limit: int = 100, *, include_events: bool = False,
        include_reports: bool = False, thread: int | str = "all",
    ) -> list[StoredMessage]:
        """Visible user/assistant messages newer than a row id, oldest first: the dashboard Talk page's poll.
        `include_events` adds the chat's event notes; `thread` as in `get_recent_chat_messages`."""
        return await self._run(
            self._get_chat_messages_after, str(chat_id), after_id, limit, include_events, include_reports, thread,
        )

    def _get_chat_messages_after(
        self, chat_id: str, after_id: int, limit: int, include_events: bool = False, include_reports: bool = False,
        thread: int | str = "all",
    ) -> list[StoredMessage]:
        limit = max(1, min(limit, 200))
        hide = "" if self._is_owner_chat(chat_id) else f" AND visibility_scope NOT IN {_PRIVATE_SCOPES_SQL}"
        reports = " OR (role = 'event' AND origin = 'task-report')" if include_reports else ""
        narrow, narrow_args = self._thread_view(thread)
        rows = self._conn.execute(
            f"SELECT {_MESSAGE_COLUMNS} FROM messages WHERE chat_id = ? AND id > ? AND is_deleted = 0 "
            f"AND (role IN {_roles(include_events)}{reports}){hide}{narrow} ORDER BY id LIMIT ?",
            (chat_id, after_id, *narrow_args, limit),
        ).fetchall()
        return [_row_to_message(r) for r in rows]

    async def chat_previews(self, chat_ids: Iterable[int | str]) -> dict[str, tuple[int, StoredMessage | None]]:
        """What the chat list shows of each room: its unread count, as `get_unread` counts it (always 0 for the owner's
        DM, whose messages are his own), and its newest visible message, as `get_recent_chat_messages` finds it. Each
        statement reads PREVIEW_BATCH rooms, and the store's lock is free between them."""
        rooms = [str(chat_id) for chat_id in chat_ids]
        found: dict[str, tuple[int, StoredMessage | None]] = {}
        for start in range(0, len(rooms), PREVIEW_BATCH):
            found.update(await self._run(self._chat_previews, rooms[start:start + PREVIEW_BATCH]))
        return found

    def _chat_previews(self, rooms: list[str]) -> dict[str, tuple[int, StoredMessage | None]]:
        # Each room is an arm of its own with its own parameter, so the unread rule stays as it is and SQLite still reads
        # a room's cursors once. Taking the room from an outer row instead would look them up again for every message.
        unread, _ = self._unread_clause(None, False)
        arms = []
        for place, room in enumerate(rooms):
            own = self._is_owner_chat(room)
            hide = "" if own else f" AND m.visibility_scope NOT IN {_PRIVATE_SCOPES_SQL}"
            count = "0" if own else f"(SELECT COUNT(*) FROM messages m WHERE {_UNREAD_ROW}{unread}{hide})"
            arms.append((
                f"SELECT :chat AS room, {count} AS unread_count, {_MESSAGE_COLUMNS_M} "
                "FROM (SELECT 1) LEFT JOIN messages m ON m.id = (SELECT m.id FROM messages m WHERE m.chat_id = :chat "
                f"AND m.is_deleted = 0 AND m.role IN {_roles(False)}{hide} ORDER BY m.id DESC LIMIT 1)"
            ).replace(":chat", f":chat{place}"))
        rows = self._conn.execute(
            " UNION ALL ".join(arms), {f"chat{place}": room for place, room in enumerate(rooms)},
        ).fetchall()
        return {
            row["room"]: (row["unread_count"], _row_to_message(row) if row["id"] is not None else None) for row in rows
        }

    async def chat_participant_names(self, chat_id: int | str, *, but: int | None = None) -> list[list[str]]:
        """For each person who has written in this chat (`but` one of them), the names and Telegram handles they go by
        there: what they wrote under, plus their current Telegram name and handle, which the chat sees too."""
        return await self._run(self._chat_participant_names, str(chat_id), but)

    def _chat_participant_names(self, chat_id: str, but: int | None = None) -> list[list[str]]:
        aliases = sorted(self._chat_id_aliases(chat_id))
        hide = "" if self._is_owner_chat(chat_id) else f" AND visibility_scope NOT IN {_PRIVATE_SCOPES_SQL}"
        # One row per distinct sender label before the join, so a large chat probes people_identities once a person.
        rows = self._conn.execute(
            "SELECT m.sender_user_id, m.sender_name, m.sender_handle, p.display_name, p.current_handle FROM ("
            "SELECT DISTINCT sender_user_id, sender_name, sender_handle FROM messages "
            f"WHERE chat_id IN ({', '.join('?' * len(aliases))}) AND role = 'user' AND is_bot = 0 AND is_deleted = 0"
            f"{hide}) m LEFT JOIN people_identities p ON p.telegram_user_id = m.sender_user_id",
            aliases,
        ).fetchall()
        people: dict[object, dict[str, None]] = {}
        for user_id, *names in rows:
            if but is not None and user_id == but:
                continue
            # A legacy row without a user ID is one person per name and handle, so two nameless senders never merge.
            person = people.setdefault(user_id if user_id is not None else (names[0], names[1]), {})
            person.update((name, None) for name in names if name)
        return [list(names) for names in people.values() if names]

    def _window_where(
        self, chat_id: str, through_id: int | None,
        *, thread_id: int | None = None, filter_thread: bool = False,
    ) -> tuple[str, tuple]:
        # Rows labelled private (e.g. from a legacy import) never enter another chat's window.
        hide = "" if self._is_owner_chat(chat_id) else f" AND visibility_scope NOT IN {_PRIVATE_SCOPES_SQL}"
        where = f"chat_id = ? AND is_deleted = 0 AND is_command = 0{hide} AND (? IS NULL OR role != 'user' OR id <= ?)"
        args: tuple[Any, ...] = (chat_id, through_id, through_id)
        if filter_thread:
            if thread_id is None:
                where += " AND thread_id IS NULL"
            else:
                where += " AND (thread_id = ? OR (role = 'event' AND thread_id IS NULL))"
                args += (thread_id,)
        return where, args

    def _get_recent_chat_window(
        self, chat_id: str, limit: int, through_id: int | None,
        thread_id: int | None = None, filter_thread: bool = False,
    ) -> list[StoredMessage]:
        where, args = self._window_where(chat_id, through_id, thread_id=thread_id, filter_thread=filter_thread)
        rows = self._conn.execute(
            f"SELECT {_MESSAGE_COLUMNS} FROM messages WHERE {where} ORDER BY id DESC LIMIT ?",
            (*args, max(0, limit)),
        ).fetchall()
        return [_row_to_message(r) for r in reversed(rows)]

    def _window_version(self) -> tuple[int, int]:
        # total_changes covers writes through this store, data_version covers other connections.
        return self._conn.total_changes, self._conn.execute("PRAGMA data_version").fetchone()[0]

    async def topic_rows(
        self, chat_id: int, topics: list[int], limit: int, floor: tuple[int, str] | None,
    ) -> TopicRows:
        """Find the newest eligible IDs for all topic windows in one backwards pass. A window's start can only
        remove older rows. The newest `limit` shared events and `limit` topic rows therefore suffice for any start."""
        lower = floor[0] if floor else None
        version = await self._run(self._window_version)
        snapshot = TopicRows(str(chat_id), version, lower, limit, {t: [] for t in topics}, [])
        batch = 2048  # release the shared lock between batches in long histories

        def read(before: int | None) -> list[sqlite3.Row]:
            if version != self._window_version():
                return []  # a write invalidates the hint, so each preview will use its usual read
            where, args = self._window_where(str(chat_id), None)
            if lower is not None:
                where += " AND id >= ?"
                args += (lower,)
            if before is not None:
                where += " AND id < ?"
                args += (before,)
            return self._conn.execute(
                f"SELECT id, thread_id FROM messages WHERE {where} AND (thread_id IS NOT NULL OR role = 'event') "
                "ORDER BY id DESC LIMIT ?", (*args, batch),
            ).fetchall()

        remaining = len(topics)
        before = None
        while rows := await self._run(read, before):
            for row_id, thread in rows:
                ids = snapshot.events if thread is None else snapshot.by_topic.get(thread)
                if ids is not None and len(ids) < limit:
                    ids.append(row_id)
                    if thread is not None and len(ids) == limit:
                        remaining -= 1
                        if not remaining:
                            return snapshot  # older shared events can't displace any of those rows
            if len(rows) < batch:
                break
            before = rows[-1]["id"]
        return snapshot

    async def get_window_from(
        self, chat_id: int | str, start: tuple[int, str] | None, limit: int, *, through_id: int | None = None,
        thread_id: int | None = None, filter_thread: bool = False, topic_rows: TopicRows | None = None,
    ) -> list[StoredMessage]:
        """The model's chat window in arrival order, anchored by row ID even if that row was edited or deleted."""
        return await self._run(self._get_window_from, str(chat_id), start, limit, through_id, thread_id, filter_thread, topic_rows)

    def _get_window_from(
        self, chat_id: str, start: tuple[int, str] | None, limit: int, through_id: int | None,
        thread_id: int | None = None, filter_thread: bool = False, topic_rows: TopicRows | None = None,
    ) -> list[StoredMessage]:
        where, args = self._window_where(chat_id, through_id, thread_id=thread_id, filter_thread=filter_thread)
        if start is not None:
            where += " AND id >= ?"
            args += (start[0],)
        # A write while Context was rendering can change the newest rows. Fall back to the ordinary read
        # then. Even with the hint, always apply the window's current visibility and topic conditions.
        source = "messages"
        if (topic_rows is not None and topic_rows.chat_id == chat_id and filter_thread and through_id is None
                and thread_id in topic_rows.by_topic and topic_rows.limit >= limit
                and (topic_rows.floor is None or (start is not None and start[0] >= topic_rows.floor))
                and topic_rows.changes == self._window_version()):
            # Seek by the integer primary key. The secondary (chat_id, id) index would require a second
            # lookup for each ID and a temporary sort of the full message bodies.
            source = "messages NOT INDEXED"
            where += " AND id IN (SELECT value FROM json_each(?))"
            args += (json.dumps(topic_rows.by_topic[thread_id] + topic_rows.events),)
        rows = self._conn.execute(
            f"SELECT {_MESSAGE_COLUMNS} FROM {source} WHERE {where} ORDER BY id DESC LIMIT ?",
            (*args, max(0, limit)),
        ).fetchall()
        if source != "messages" and topic_rows is not None and topic_rows.changes != self._window_version():
            # Another connection can commit between checking the hint and reading the rows.
            return self._get_window_from(chat_id, start, limit, through_id, thread_id, filter_thread)
        return [_row_to_message(r) for r in reversed(rows)]

    def format_chat_window_xml(
        self, chat_id: int | str, messages: list[StoredMessage], tz: tzinfo | None = None,
        media_notes: dict[int, str] | None = None, mask: Callable[[str], str] | None = None,
    ) -> str:
        """Every message given, the ones the prompt hides included."""
        return format_chat_window_xml(
            str(chat_id), messages, tz, owner_id=self._window_owner(chat_id), media_notes=media_notes, mask=mask,
        )

    def render_chat_window(
        self, chat_id: int | str, messages: list[StoredMessage], tz: tzinfo | None = None,
        media_notes: dict[int, str] | None = None, mask: Callable[[str], str] | None = None,
    ) -> RenderedWindow:
        return render_chat_window(
            str(chat_id), messages, tz, owner_id=self._window_owner(chat_id), media_notes=media_notes, mask=mask,
        )

    def _window_owner(self, chat_id: int | str) -> int | None:
        return None if self._is_owner_chat(chat_id) else self.owner_id  # in his DM every message is his

    async def reflection_messages(self, start: datetime, end: datetime, *, private: bool, events: bool = True) -> str:
        """The chat messages of the window, newest first and escaped, each in a `<message>` tag. `private` reads the
        owner's DM, with its event notes unless `events` is False; otherwise the approved groups."""
        return await self._run(self._reflection_messages, start.isoformat(), end.isoformat(), private, events)

    async def reflection_activity(self, start: datetime, end: datetime) -> tuple[int, int, bool]:
        """Counts for the public journal: how many approved groups had messages Dom read in the window, how many of those
        messages there were, and whether the owner wrote in one. The same chats and scopes as the public reflection, nothing else."""
        return await self._run(self._reflection_activity, start.isoformat(), end.isoformat())

    def _reflection_activity(self, start: str, end: str) -> tuple[int, int, bool]:
        chats, read, spoke = self._conn.execute(
            "SELECT COUNT(DISTINCT m.chat_id), COUNT(*), COALESCE(MAX(m.sender_user_id = ?), 0) "
            "FROM messages m JOIN chats c ON c.chat_id = m.chat_id "
            "WHERE m.is_deleted = 0 AND m.is_command = 0 AND julianday(m.created_at) > julianday(?) AND julianday(m.created_at) <= julianday(?) "
            "AND CAST(m.chat_id AS INTEGER) < 0 AND c.authorization_status = 'approved' AND m.role = 'user' "
            f"AND m.visibility_scope NOT IN {_PRIVATE_SCOPES_SQL} AND NOT ({_UNREAD_SQL})",
            (self.owner_id, start, end),
        ).fetchone()
        return chats, read, bool(spoke)

    def _reflection_messages(self, start: str, end: str, private: bool, events: bool = True) -> str:
        owner = str(self.owner_id)
        bounds = (  # a reply composed under a status never reaches reflection, in either scope (PAC §6.5)
            "m.is_deleted = 0 AND m.is_command = 0 AND m.pac_seen = 0 AND m.excluded_from_memory = 0 "
            "AND julianday(m.created_at) > julianday(?) AND julianday(m.created_at) <= julianday(?)"
        )
        if private:
            if self.owner_id is None or self._conn.execute(
                f"SELECT 1 FROM messages m WHERE {bounds} AND m.chat_id = ? "
                "AND m.role IN ('user', 'assistant') LIMIT 1",
                (start, end, owner),
            ).fetchone() is None:
                return ""
            scope = f"m.chat_id = ? AND m.role IN {_roles(events)}"
        else:
            scope = (
                "CAST(m.chat_id AS INTEGER) < 0 AND c.authorization_status = 'approved' "
                "AND m.role IN ('user', 'assistant') "
                f"AND m.visibility_scope NOT IN {_PRIVATE_SCOPES_SQL}"
            )
        rows = self._conn.execute(
            "SELECT m.role, m.text, COALESCE(NULLIF(c.title, ''), m.chat_id), m.chat_id, m.sender_user_id, m.media_json "
            f"FROM messages m JOIN chats c ON c.chat_id = m.chat_id WHERE {bounds} AND {scope} "
            "ORDER BY julianday(m.created_at) DESC, m.id DESC",
            (start, end, owner) if private else (start, end),
        ).fetchall()
        if not private:
            from dom.discretion import holds, words_of  # here: it reads the store's own module

            # The diary is read in the owner's DM: a chat where someone asked for something to be kept back that day is
            # left out of it (dom.discretion), since what was meant cannot be told apart reliably enough for a summary.
            kept = {
                row["chat_id"] for row in rows
                if row["role"] == "user" and row["sender_user_id"] != self.owner_id and holds(words_of(row))
            }
            rows = [row for row in rows if row["chat_id"] not in kept]
        parts = []
        remaining = 12000
        for role, text, title, *_ in rows:
            header = f"<message chat={quoteattr(title[:256])} role={quoteattr(role)}>"
            footer = "</message>"
            room = remaining - len(header) - len(footer)
            if room <= 0:
                break
            body = escape(text[:room])[:room]
            body = re.sub(r"&[^;]*$", "", body)  # keep any final XML entity whole
            parts.append(header + body + footer)
            remaining -= len(parts[-1]) + 1  # newline between messages
        return "\n".join(parts)

    async def hourly_message_counts(
        self, days: int = 14, tz: tzinfo = timezone.utc, *, now: datetime | None = None,
    ) -> list[int]:
        """Count approved chats' active (sender, local date, local hour) buckets by local hour, reading timestamps only.

        A burst of messages is one bucket, and with fewer than two distinct senders every count is zero."""
        end = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        start = end - timedelta(days=days)
        return await self._run(self._hourly_message_counts, start.isoformat(), end.isoformat(), tz)

    def _hourly_message_counts(self, start: str, end: str, tz: tzinfo) -> list[int]:
        # Seek an inclusive range of calendar dates for each chat first. A legacy timestamp with an offset
        # can be on an adjacent date. Keep the exact Julian bounds and the local-time grouping below.
        rows = self._conn.execute(
            "SELECT m.created_at, COALESCE(m.sender_user_id, m.chat_id) FROM chats c "
            "CROSS JOIN messages m ON m.chat_id = c.chat_id "
            "WHERE c.authorization_status = 'approved' AND m.role = 'user' "
            "AND m.is_bot = 0 AND m.is_deleted = 0 AND m.is_command = 0 "
            "AND m.created_at >= date(:start, '-1 day') AND m.created_at < coalesce(date(:end, '+2 days'), '9999-12-31Z') "
            "AND julianday(m.created_at) >= julianday(:start) AND julianday(m.created_at) <= julianday(:end)",
            {"start": start, "end": end},
        )
        buckets, senders = set(), set()
        for at, sender in rows:
            time = datetime.fromisoformat(at)
            if time.tzinfo is None:
                time = time.replace(tzinfo=timezone.utc)
            local = time.astimezone(tz)
            buckets.add((sender, local.date(), local.hour))
            senders.add(sender)
        counts = [0] * 24
        if len(senders) >= 2:  # one person alone cannot say when everyone sleeps
            for _, _, hour in buckets:
                counts[hour] += 1
        return counts

    async def studio_usage(self, chat_id: int, now: datetime) -> tuple[int, list[tuple[str, datetime]]]:
        """Return the global daily tally and a chat's rolling week of delivered media."""
        day = (now - timedelta(days=1)).isoformat()
        week = (now - timedelta(days=7)).isoformat()

        def read() -> tuple[int, list[tuple[str, datetime]]]:
            kinds = """role = 'assistant' AND json_valid(media_json)
                       AND json_extract(media_json, '$.kind') IN ('voice', 'video_note', 'photo')"""
            # A video note's fresh still also cost the studio an image, delivered note or not: stills count on their own.
            total = self._conn.execute(
                f"SELECT (SELECT count(*) FROM messages WHERE created_at > ? AND {kinds}) "
                "+ (SELECT count(*) FROM studio_stills WHERE created_at > ?)", (day, day),
            ).fetchone()[0]
            rows = self._conn.execute(
                f"SELECT media_json, created_at FROM messages WHERE chat_id = ? AND created_at > ? AND {kinds}",
                (str(chat_id), week),
            )
            result = []
            for row in rows:
                media = json.loads(row["media_json"])
                kind = "special" if media["kind"] == "video_note" and media.get("special") is True else media["kind"]
                result.append((kind, datetime.fromisoformat(row["created_at"])))
            return total, result

        return await self._run(read)

    async def record_still(self, chat_id: int, now: datetime) -> None:
        """A fresh still was made for a video note; it counts toward the daily total whether or not the note is sent."""
        def write() -> None:
            with self._tx() as conn:
                conn.execute("INSERT INTO studio_stills (chat_id, created_at) VALUES (?, ?)", (str(chat_id), now.isoformat()))

        await self._run(write)

    async def declare_event_day(
        self, day: str, title: str, multiplier: float, now: datetime, per_week: int,
    ) -> tuple[int | None, str]:
        """Record an event day unless the weekly allowance is used up or the day is already one; returns (id, reason).
        `day` is an ISO date in the owner's time zone. A cancelled day doesn't count toward the allowance."""
        def write() -> tuple[int | None, str]:
            with self._tx() as conn:
                first = date.fromisoformat(day)
                near = conn.execute(
                    "SELECT day FROM event_days WHERE cancelled_at IS NULL AND day > ? AND day < ?",
                    ((first - timedelta(days=7)).isoformat(), (first + timedelta(days=7)).isoformat()),
                ).fetchall()
                if any(row["day"] == day for row in near):
                    return None, "that day is already an event day"
                if len(near) >= per_week:
                    return None, "the weekly allowance of event days is used up"
                cursor = conn.execute(
                    "INSERT INTO event_days (day, title, multiplier, declared_at) VALUES (?, ?, ?, ?)",
                    (day, title, multiplier, now.isoformat()),
                )
                return cursor.lastrowid, ""

        return await self._run(write)

    async def event_days(self, since: str, *, cancelled: bool = True) -> list[dict[str, Any]]:
        """Event days from the ISO date `since` on, soonest first."""
        return await self._all(
            "SELECT id, day, title, multiplier, declared_at, cancelled_at FROM event_days WHERE day >= ? "
            + ("" if cancelled else "AND cancelled_at IS NULL ") + "ORDER BY day, id", (since,),
        )

    async def cancel_event_day(self, event_id: int, now: datetime) -> bool:
        def write() -> bool:
            with self._tx() as conn:
                return conn.execute(
                    "UPDATE event_days SET cancelled_at = ? WHERE id = ? AND cancelled_at IS NULL",
                    (now.isoformat(), event_id),
                ).rowcount == 1

        return await self._run(write)

    async def authored_from(self) -> int:
        """The first messages.id whose `authored` says whether it is the owner's own words (migration 0072): an older
        row's 0 is the column's default, not a forward."""
        value = await self.kv_get("authored_from")
        try:
            return int(value) if value else 0
        except ValueError:
            return 0  # strict: every row's `authored` counts

    async def kv_get(self, key: str) -> str | None:
        return await self._run(self._kv_get, key)

    def _kv_get(self, key: str) -> str | None:
        row = self._conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
        return row[0] if row is not None else None

    async def kv_get_many(self, keys: Iterable[str]) -> dict[str, str]:
        """The requested keys that still exist, in one visit to the store."""
        wanted = tuple(dict.fromkeys(keys))

        def select() -> dict[str, str]:
            found = {}
            for start in range(0, len(wanted), 500):
                chunk = wanted[start:start + 500]
                marks = ", ".join("?" for _ in chunk)
                found.update(self._conn.execute(f"SELECT key, value FROM kv WHERE key IN ({marks})", chunk))
            return found

        return await self._run(select) if wanted else {}

    async def kv_set(self, key: str, value: str) -> None:
        await self.kv_set_many({key: value})

    async def kv_claim(self, key: str, value: str) -> bool:
        """Create `key` only if it does not exist yet; True when this call created it. The check and the write are one
        statement, so of two callers at once exactly one wins."""
        def claim() -> bool:
            with self._tx() as conn:
                return conn.execute(
                    "INSERT OR IGNORE INTO kv (key, value, updated_at) VALUES (?, ?, ?)", (key, value, _now()),
                ).rowcount == 1

        return await self._run(claim)

    async def kv_swap(self, key: str, expected: str, value: str) -> bool:
        """Set `key` to `value` only while it still holds `expected`; True when it did."""
        def swap() -> bool:
            with self._tx() as conn:
                return conn.execute(
                    "UPDATE kv SET value = ?, updated_at = ? WHERE key = ? AND value = ?", (value, _now(), key, expected),
                ).rowcount == 1

        return await self._run(swap)

    async def kv_delete(self, key: str) -> None:
        await self._run(self._conn.execute, "DELETE FROM kv WHERE key = ?", (key,))

    async def kv_prefix(self, prefix: str) -> list[tuple[str, str]]:
        """Every (key, value) pair whose key starts with `prefix`."""
        return await self._run(self._kv_prefix, prefix)

    def _kv_prefix(self, prefix: str) -> list[tuple[str, str]]:
        rows = self._conn.execute(
            "SELECT key, value FROM kv WHERE key >= ? AND key < ? ORDER BY key",
            (prefix, prefix + "\uffff"),
        ).fetchall()
        return [(row[0], row[1]) for row in rows]

    async def kv_set_many(self, values: dict[str, str]) -> None:
        await self._run(self._kv_set_many, values)

    def _kv_set_many(self, values: dict[str, str]) -> None:
        with self._tx() as conn:
            self._write_kv(conn, values)

    async def kv_update(
        self, keys: Iterable[str], change: Callable[[dict[str, str | None]], dict[str, str]],
        *, under: AbstractContextManager[Any] | None = None,
    ) -> None:
        """Rewrite kv rows in one transaction: `change` gets the current value of each of `keys` (None when missing) and
        returns the values to write. `under` (a lock, say) is held from before the read until after the commit, so what
        `change` checks under it stays true until the rows it decides are written."""
        def update() -> None:
            with under or nullcontext(), self._tx() as conn:
                self._write_kv(conn, change({key: self._kv_get(key) for key in keys}))

        await self._run(update)

    def _write_kv(self, conn: sqlite3.Connection, values: dict[str, str]) -> None:
        now = _now()
        conn.executemany(
            "INSERT INTO kv (key, value, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
            [(key, value, now) for key, value in values.items()],
        )
