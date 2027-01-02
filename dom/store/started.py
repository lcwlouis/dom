"""What Dom started on his own, and what the owner made of it (dom.started). Part of `Store` (dom/store/store.py)."""

from __future__ import annotations

import sqlite3
from datetime import datetime
from typing import Any

from dom.memory.engine import FORGOTTEN
from dom.store.store import _PRIVATE_SCOPES_SQL, _iso, _now

# A row's own words, read where they live: nothing for a message deleted, hidden or forgotten since. A sticker or a GIF
# says nothing about a topic.
_SAID = (
    "(SELECT group_concat(text, ' ') FROM (SELECT m.text FROM started_message_parts p JOIN messages m "
    "ON m.id = p.message_id WHERE p.started_id = s.id AND m.is_deleted = 0 AND m.excluded_from_memory = 0 "
    "AND TRIM(m.text) NOT IN ('', '[sticker]', '[gif]') ORDER BY m.id))"
)
# Something of it is still in the chat: unsent, deleted or forgotten, a follow-up's gist is no topic either.
LIVE = (
    "EXISTS (SELECT 1 FROM started_message_parts p JOIN messages m ON m.id = p.message_id WHERE p.started_id = s.id "
    "AND m.is_deleted = 0 AND m.excluded_from_memory = 0)"
)
_GIST = f"CASE WHEN {LIVE} THEN (SELECT NULLIF(TRIM(gist), '') FROM mind WHERE id = s.mind_id) END"
# The message that asked Dom to drop it (`note_asked_off`), while it is still there to read.
ASKED = "started:asked:"
_ASKED = (
    f"(SELECT m.text FROM kv JOIN messages m ON m.id = CAST(kv.value AS INTEGER) WHERE kv.key = '{ASKED}' || s.id "
    "AND m.is_deleted = 0 AND m.excluded_from_memory = 0)"
)
# Openers paused in a chat: "<until> <row id of the message that asked>" (dom.started).
QUIET_KEY = "opener:quiet:"
_SELECT = f"SELECT s.*, {_SAID} AS text, {_GIST} AS gist, {_ASKED} AS asked FROM started_messages s"


class StartedMixin:
    async def add_started(
        self, kind: str, chat_id: int, at: datetime, *, mind_id: int | None = None, goal_id: int | None = None,
    ) -> int | None:
        """The new row, or None for a follow-up on what was forgotten while it was being sent."""
        def insert() -> int | None:
            with self._tx() as conn:
                row = conn.execute(
                    "INSERT INTO started_messages (kind, chat_id, mind_id, goal_id, sent_at) SELECT ?1, ?2, ?3, ?4, ?5 "
                    "WHERE ?3 IS NULL OR EXISTS (SELECT 1 FROM mind WHERE id = ?3 AND gist != ?6) RETURNING id",
                    (kind, chat_id, mind_id, goal_id, _iso(at), FORGOTTEN),
                ).fetchone()
                return row[0] if row is not None else None

        return await self._run(insert)

    async def add_started_part(self, started_id: int, chat_id: int, msg_id: int) -> None:
        """One more message of it, as recorded in `messages`. Nothing once the row itself was forgotten."""
        def insert() -> None:
            with self._tx() as conn:
                conn.execute(
                    "INSERT OR IGNORE INTO started_message_parts (message_id, started_id) "
                    "SELECT m.id, s.id FROM messages m JOIN started_messages s ON s.id = ? "
                    "WHERE m.chat_id = ? AND m.msg_id = ? AND m.role = 'assistant'",
                    (started_id, str(chat_id), msg_id),
                )

        await self._run(insert)

    async def started(self, started_id: int) -> dict[str, Any] | None:
        return await self._one(f"{_SELECT} WHERE s.id = ?", (started_id,))

    async def set_started_buttons(self, started_id: int, msg_id: int) -> None:
        def update() -> None:
            with self._tx() as conn:
                conn.execute("UPDATE started_messages SET buttons_msg_id = ? WHERE id = ?", (msg_id, started_id))

        await self._run(update)

    async def rate_started(self, started_id: int, verdict: str | None, at: datetime) -> tuple[bool, dict[str, Any] | None]:
        """Whether it was kept, and the goal whose check-ins it turned off: a goal's check-ins run on its own rhythm, so
        Not this on one ends that, in the same transaction."""
        def update() -> tuple[bool, dict[str, Any] | None]:
            with self._tx() as conn:
                row = conn.execute(
                    "UPDATE started_messages SET verdict = ?, decided_at = ? WHERE id = ? RETURNING goal_id",
                    (verdict, _iso(at) if verdict else None, started_id),
                ).fetchone()
                if row is None or verdict != "not_this" or row[0] is None:
                    return row is not None, None
                goal = conn.execute(
                    "UPDATE goals SET check_in_rhythm = '', updated_at = ? "
                    "WHERE id = ? AND status = 'active' AND check_in_rhythm != '' RETURNING *", (_iso(at), row[0]),
                ).fetchone()
                if goal is None:
                    return True, None
                self._goal_history(conn, goal["id"], "edited", _iso(at), "owner", goal["text"][:300])
                return True, dict(goal)

        return await self._run(update)

    async def rated_started(
        self, chat_id: int, verdict: str, limit: int, since: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """The newest rated ones in this chat (since a time), newest first, that still have words."""
        return await self._all(
            f"SELECT * FROM ({_SELECT} WHERE s.verdict = ? AND s.chat_id = ? AND s.decided_at >= ?) "
            "WHERE text IS NOT NULL OR gist IS NOT NULL ORDER BY decided_at DESC, id DESC LIMIT ?",
            (verdict, chat_id, "" if since is None else _iso(since), limit),
        )

    async def started_lately(self, chat_id: int, since: datetime, limit: int) -> list[dict[str, Any]]:
        """What Dom started here since a time and nobody turned down, newest first, where it still has words."""
        return await self._all(
            f"SELECT * FROM ({_SELECT} WHERE s.chat_id = ? AND s.sent_at >= ? AND s.verdict IS NOT 'not_this') "
            "WHERE text IS NOT NULL OR gist IS NOT NULL ORDER BY id DESC LIMIT ?", (chat_id, _iso(since), limit),
        )

    async def note_asked_off(self, started_id: int, chat_id: int, msg_id: int) -> bool:
        """Keep which message asked Dom to drop this one, by its row: its words are read where they live."""
        def insert() -> bool:
            with self._tx() as conn:
                return conn.execute(
                    "INSERT OR REPLACE INTO kv (key, value, updated_at) SELECT ?, id, ? FROM messages "
                    "WHERE chat_id = ? AND msg_id = ? AND is_deleted = 0",
                    (f"{ASKED}{started_id}", _now(), str(chat_id), msg_id),
                ).rowcount == 1

        return await self._run(insert)

    async def message_text(self, chat_id: int, msg_id: int) -> str:
        """A message's words as they are now (a voice note's once heard), or nothing if it is gone."""
        def select() -> str:
            row = self._conn.execute(
                "SELECT text FROM messages WHERE chat_id = ? AND msg_id = ? AND is_deleted = 0 AND excluded_from_memory = 0",
                (str(chat_id), msg_id),
            ).fetchone()
            return (row[0] or "").strip() if row is not None else ""

        return await self._run(select)

    async def started_since(self, chat_id: int, since: datetime) -> bool:
        """Whether Dom started anything here since a time, turned down or not."""
        return await self._one(
            "SELECT 1 FROM started_messages WHERE chat_id = ? AND sent_at >= ? LIMIT 1", (chat_id, _iso(since)),
        ) is not None

    async def heard_around(
        self, chat_id: int, msg_id: int, reply_to: int | None, thread_id: int | None, floor: int,
    ) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
        """The message one answers (None when it isn't a reply, or to one never kept) and the two before it in its
        thread, oldest first. Words deleted, forgotten, private to the owner elsewhere or from before a fresh start
        (`floor`, its row id) are not read; who wrote the replied-to one still is."""
        def select() -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
            who = "role, sender_user_id, sender_name, sender_handle"
            hide = "" if self._is_owner_chat(chat_id) else f" AND visibility_scope NOT IN {_PRIVATE_SCOPES_SQL}"
            readable = f"is_deleted = 0 AND excluded_from_memory = 0 AND id >= ?{hide}"
            replied = None if reply_to is None else self._conn.execute(
                f"SELECT {who}, CASE WHEN {readable} THEN text ELSE '' END AS text "
                "FROM messages WHERE chat_id = ? AND msg_id = ?", (floor, str(chat_id), reply_to),
            ).fetchone()
            before = self._conn.execute(
                f"SELECT {who}, text FROM messages WHERE chat_id = ? AND msg_id < ? AND thread_id IS ? "
                f"AND role IN ('user', 'assistant') AND is_command = 0 AND {readable} "
                "ORDER BY msg_id DESC LIMIT 2", (str(chat_id), msg_id, thread_id, floor),
            ).fetchall()
            return (None if replied is None else dict(replied)), [dict(row) for row in reversed(before)]

        return await self._run(select)

    async def pause_openers(self, chat_id: int, until: datetime, msg_id: int) -> None:
        """No openers here until then; said again, the later time replaces it. The words that asked are read where they
        live, by their row."""
        def upsert() -> None:
            with self._tx() as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO kv (key, value, updated_at) VALUES (?, ? || ' ' || "
                    "COALESCE((SELECT id FROM messages WHERE chat_id = ? AND msg_id = ?), 0), ?)",
                    (f"{QUIET_KEY}{chat_id}", _iso(until), str(chat_id), msg_id, _now()),
                )

        await self._run(upsert)

    async def opener_pauses(self) -> list[dict[str, Any]]:
        """Every pause written, over or not, with the words that asked for it while they are still there to read."""
        return await self._all(
            f"SELECT CAST(substr(k.key, {len(QUIET_KEY) + 1}) AS INTEGER) AS chat_id, "
            "substr(k.value, 1, instr(k.value, ' ') - 1) AS until, m.text AS asked FROM kv k LEFT JOIN messages m "
            "ON m.id = CAST(substr(k.value, instr(k.value, ' ') + 1) AS INTEGER) AND m.is_deleted = 0 "
            f"AND m.excluded_from_memory = 0 WHERE k.key GLOB '{QUIET_KEY}*' ORDER BY k.key",
        )

    async def started_log(self, limit: int) -> list[dict[str, Any]]:
        """For the dashboard, newest first: every one the owner rated, however old, and the newest `limit` he didn't."""
        return await self._all(
            f"SELECT r.*, c.title AS chat_title, c.chat_type FROM ({_SELECT}) r "
            "JOIN chats c ON c.chat_id = CAST(r.chat_id AS TEXT) "
            "WHERE (r.text IS NOT NULL OR r.gist IS NOT NULL) AND (r.verdict IS NOT NULL OR r.id IN "
            f"(SELECT id FROM ({_SELECT} WHERE s.verdict IS NULL) WHERE text IS NOT NULL OR gist IS NOT NULL "
            "ORDER BY id DESC LIMIT ?)) ORDER BY r.id DESC", (limit,),
        )

    async def prune_started(self, before: datetime) -> None:
        """Old ones go, except those turned down: their topics stay turned down until the owner says otherwise, or
        until nothing of the message is left."""
        def delete() -> None:
            with self._tx() as conn:
                conn.execute(
                    f"DELETE FROM started_messages AS s WHERE sent_at < ? AND (verdict IS NOT 'not_this' OR NOT {LIVE})",
                    (_iso(before),),
                )
                _drop_asked(conn)

        await self._run(delete)

    @staticmethod
    def forget_started(conn: sqlite3.Connection, chats: list[int]) -> None:
        """In a chat's own forgetting: what Dom started there goes with it."""
        conn.execute(f"DELETE FROM started_messages WHERE chat_id IN ({','.join('?' * len(chats))})", chats)
        conn.executemany("DELETE FROM kv WHERE key = ?", [(f"{QUIET_KEY}{chat}",) for chat in chats])
        _drop_asked(conn)


def _drop_asked(conn: sqlite3.Connection) -> None:
    """The notes of `note_asked_off` whose row is gone."""
    conn.execute(
        f"DELETE FROM kv WHERE key GLOB '{ASKED}*' AND CAST(substr(key, {len(ASKED) + 1}) AS INTEGER) "
        "NOT IN (SELECT id FROM started_messages)"
    )
