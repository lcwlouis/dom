"""What Dom started on his own, and what the owner made of it (dom.started). Part of `Store` (dom/store/store.py)."""

from __future__ import annotations

import sqlite3
from datetime import datetime
from typing import Any, Iterable

from dom.store.store import _iso

# A row's own words, read where they live: nothing for a message deleted, hidden or forgotten since. A sticker or a GIF
# says nothing about a topic.
_SAID = (
    "(SELECT group_concat(text, ' ') FROM (SELECT m.text FROM started_message_parts p JOIN messages m "
    "ON m.id = p.message_id WHERE p.started_id = s.id AND m.is_deleted = 0 AND m.excluded_from_memory = 0 "
    "AND TRIM(m.text) NOT IN ('', '[sticker]', '[gif]') ORDER BY m.id))"
)
_GIST = "(SELECT NULLIF(TRIM(gist), '') FROM mind WHERE id = s.mind_id)"
_SELECT = f"SELECT s.*, {_SAID} AS text, {_GIST} AS gist FROM started_messages s"


class StartedMixin:
    async def add_started(
        self, kind: str, chat_id: int, at: datetime, *, mind_id: int | None = None, goal_id: int | None = None,
    ) -> int:
        def insert() -> int:
            with self._tx() as conn:
                return conn.execute(
                    "INSERT INTO started_messages (kind, chat_id, mind_id, goal_id, sent_at) VALUES (?, ?, ?, ?, ?) "
                    "RETURNING id", (kind, chat_id, mind_id, goal_id, _iso(at)),
                ).fetchone()[0]

        return await self._run(insert)

    async def add_started_part(self, started_id: int, chat_id: int, msg_id: int) -> None:
        """One more message of it, as recorded in `messages`."""
        def insert() -> None:
            with self._tx() as conn:
                conn.execute(
                    "INSERT OR IGNORE INTO started_message_parts (message_id, started_id) "
                    "SELECT id, ? FROM messages WHERE chat_id = ? AND msg_id = ? AND role = 'assistant'",
                    (started_id, str(chat_id), msg_id),
                )

        await self._run(insert)

    async def started(self, started_id: int) -> dict[str, Any] | None:
        def select() -> dict[str, Any] | None:
            row = self._conn.execute(f"{_SELECT} WHERE s.id = ?", (started_id,)).fetchone()
            return dict(row) if row is not None else None

        return await self._run(select)

    async def set_started_buttons(self, started_id: int, msg_id: int) -> None:
        def update() -> None:
            with self._tx() as conn:
                conn.execute("UPDATE started_messages SET buttons_msg_id = ? WHERE id = ?", (msg_id, started_id))

        await self._run(update)

    async def rate_started(self, started_id: int, verdict: str | None, at: datetime) -> bool:
        def update() -> bool:
            with self._tx() as conn:
                return conn.execute(
                    "UPDATE started_messages SET verdict = ?, decided_at = ? WHERE id = ?",
                    (verdict, _iso(at) if verdict else None, started_id),
                ).rowcount == 1

        return await self._run(update)

    async def rated_started(self, chats: Iterable[int], verdict: str, limit: int) -> list[dict[str, Any]]:
        """The newest rated ones in these chats, newest first, that still have words."""
        ids = sorted(set(chats))

        def select() -> list[dict[str, Any]]:
            return [dict(row) for row in self._conn.execute(
                f"SELECT * FROM ({_SELECT} WHERE s.verdict = ? AND s.chat_id IN ({','.join('?' * len(ids))})) "
                "WHERE text IS NOT NULL OR gist IS NOT NULL ORDER BY decided_at DESC, id DESC LIMIT ?",
                (verdict, *ids, limit),
            )]

        return await self._run(select) if ids else []

    async def turned_down_since(self, chats: Iterable[int], since: datetime) -> bool:
        ids = sorted(set(chats))
        return bool(ids) and await self._run(lambda: self._conn.execute(
            f"SELECT 1 FROM started_messages WHERE verdict = 'not_this' AND decided_at > ? "
            f"AND chat_id IN ({','.join('?' * len(ids))}) LIMIT 1", (_iso(since), *ids),
        ).fetchone()) is not None

    async def started_log(self, limit: int) -> list[dict[str, Any]]:
        """For the dashboard, newest first: the newest `limit`, and every one turned down however old."""
        def select() -> list[dict[str, Any]]:
            return [dict(row) for row in self._conn.execute(
                f"SELECT r.*, c.title AS chat_title, c.chat_type FROM ({_SELECT}) r "
                "JOIN chats c ON c.chat_id = CAST(r.chat_id AS TEXT) "
                "WHERE (r.text IS NOT NULL OR r.gist IS NOT NULL) AND (r.verdict = 'not_this' OR r.id IN "
                "(SELECT id FROM started_messages ORDER BY id DESC LIMIT ?)) ORDER BY r.id DESC", (limit,),
            )]

        return await self._run(select)

    async def prune_started(self, before: datetime) -> None:
        """Old ones go, except those turned down: their topics stay turned down until the owner says otherwise."""
        def delete() -> None:
            with self._tx() as conn:
                conn.execute(
                    "DELETE FROM started_messages WHERE sent_at < ? AND verdict IS NOT 'not_this'", (_iso(before),),
                )

        await self._run(delete)

    @staticmethod
    def forget_started(conn: sqlite3.Connection, chats: list[int]) -> None:
        """In a chat's own forgetting: what Dom started there goes with it."""
        conn.execute(f"DELETE FROM started_messages WHERE chat_id IN ({','.join('?' * len(chats))})", chats)
