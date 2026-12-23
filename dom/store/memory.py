"""Memory doctor (dom/memory_doctor.py) and the memory pass. Part of `Store` (dom/store/store.py)."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any, TypeVar

from dom.models import StoredMessage
from dom.store.store import (
    MEMORY_FAILURES,
    _MESSAGE_COLUMNS,
    _PRIVATE_SCOPES_SQL,
    RERANK_POOL,
    _fts_phrase_query,
    _row_to_message,
    recency_weight,
)
from dom.store.store import (
    _now_here as _now,
)


T = TypeVar("T")


class MemoryMixin:
    # ---- memory doctor (dom/memory_doctor.py) ------------------------------
    async def doctor_known(self, keys: list[str]) -> set[str]:
        """Which of these finding keys the doctor has recorded before, whatever became of them."""
        if not keys:
            return set()

        def select() -> set[str]:
            found: set[str] = set()
            for start in range(0, len(keys), 500):
                chunk = keys[start:start + 500]
                marks = ",".join("?" * len(chunk))
                found.update(row[0] for row in self._conn.execute(
                    f"SELECT key FROM doctor_findings WHERE key IN ({marks})", chunk,
                ))
            return found

        return await self._run(select)

    async def add_doctor_finding(self, finding: dict[str, Any]) -> int | None:
        """Record a finding; None when its key is already there (another run recorded it first)."""
        columns = ("key", "kind", "file", "line", "other_file", "other_line", "reason", "status", "proposal_id", "created_at",
                   "settled_at")

        def insert() -> int | None:
            with self._tx() as conn:
                row = conn.execute(
                    f"INSERT OR IGNORE INTO doctor_findings ({', '.join(columns)}) VALUES ({', '.join('?' * len(columns))}) "
                    "RETURNING id",
                    [finding.get(column) for column in columns],
                ).fetchone()
                return row[0] if row else None

        return await self._run(insert)

    async def update_doctor_finding(self, finding_id: int, *, expect: tuple[str, ...] = (), **fields: Any) -> bool:
        """Change one finding's status, proposal, message or times; with `expect`, only while its status is one of
        those (the claim and the change are one statement, so of two taps on one question one wins)."""
        allowed = {"status", "proposal_id", "message_id", "asked_at", "settled_at"}
        if not fields or set(fields) - allowed:
            raise ValueError("unknown doctor finding fields")
        sets = ", ".join(f"{name} = ?" for name in fields)
        where = " AND status IN (" + ",".join("?" * len(expect)) + ")" if expect else ""

        def update() -> bool:
            with self._tx() as conn:
                return conn.execute(
                    f"UPDATE doctor_findings SET {sets} WHERE id = ?{where}", [*fields.values(), finding_id, *expect],
                ).rowcount == 1

        return await self._run(update)

    async def doctor_findings(self, statuses: tuple[str, ...]) -> list[dict[str, Any]]:
        """Findings with one of these statuses, oldest first."""
        marks = ",".join("?" * len(statuses))
        return await self._run(lambda: [
            dict(row) for row in self._conn.execute(
                f"SELECT * FROM doctor_findings WHERE status IN ({marks}) ORDER BY id", statuses,
            )
        ])

    async def doctor_finding(self, finding_id: int) -> dict[str, Any] | None:
        row = await self._run(lambda: self._conn.execute(
            "SELECT * FROM doctor_findings WHERE id = ?", (finding_id,),
        ).fetchone())
        return dict(row) if row else None

    async def doctor_asked_since(self, since: str) -> int:
        """How many owner questions the doctor has sent since this time."""
        return await self._run(lambda: self._conn.execute(
            "SELECT COUNT(*) FROM doctor_findings WHERE asked_at IS NOT NULL AND asked_at >= ?", (since,),
        ).fetchone()[0])

    async def doctor_filed_since(self, since: str) -> int:
        """How many note edits the doctor has proposed since this time."""
        return await self._run(lambda: self._conn.execute(
            "SELECT COUNT(*) FROM doctor_findings WHERE proposal_id IS NOT NULL AND created_at >= ?", (since,),
        ).fetchone()[0])

    async def settle_doctor_findings(self, at: str) -> None:
        """Filed fixes whose proposal the owner decided (or that is gone) take its status and decision time, so their
        text is forgotten on schedule."""
        await self._run(self._conn.execute, """
            UPDATE doctor_findings SET
                status = COALESCE((SELECT p.status FROM proposals p WHERE p.id = doctor_findings.proposal_id), 'gone'),
                settled_at = COALESCE((SELECT p.decided_at FROM proposals p WHERE p.id = doctor_findings.proposal_id), ?)
            WHERE status = 'proposed' AND proposal_id IS NOT NULL AND NOT EXISTS (
                SELECT 1 FROM proposals p WHERE p.id = doctor_findings.proposal_id AND p.status = 'pending')
        """, (at,))

    async def forget_doctor_text(self, before: str) -> None:
        """Blank the note text of findings settled before this time: the key alone keeps a fix from coming back."""
        await self._run(self._conn.execute,
                        "UPDATE doctor_findings SET line = '', other_line = NULL, reason = '' "
                        "WHERE settled_at IS NOT NULL AND settled_at < ? AND line != ''", (before,))

    async def doctor_verdicts(self, keys: list[str]) -> dict[str, str]:
        if not keys:
            return {}

        def select() -> dict[str, str]:
            found: dict[str, str] = {}
            for start in range(0, len(keys), 500):
                chunk = keys[start:start + 500]
                marks = ",".join("?" * len(chunk))
                found.update((row[0], row[1]) for row in self._conn.execute(
                    f"SELECT key, verdict FROM doctor_verdicts WHERE key IN ({marks})", chunk,
                ))
            return found

        return await self._run(select)

    async def save_doctor_verdicts(self, verdicts: dict[str, str]) -> None:
        if not verdicts:
            return
        now = _now()

        def write() -> None:
            with self._tx() as conn:
                conn.executemany(
                    "INSERT INTO doctor_verdicts (key, verdict, at) VALUES (?, ?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET verdict = excluded.verdict, at = excluded.at",
                    [(key, verdict, now) for key, verdict in verdicts.items()],
                )

        await self._run(write)

    # ---- memory pass --------------------------------------------------------

    def _memory_filter(self, chat_id: str) -> str:
        """Rows the memory pass may read: messages past its cursor, never a private row in another chat."""
        hide = "" if self._is_owner_chat(chat_id) else f" AND visibility_scope NOT IN {_PRIVATE_SCOPES_SQL}"
        return (
            "chat_id = ? AND is_deleted = 0 AND is_command = 0 AND role != 'event' AND "
            f"msg_id > (SELECT memory_cursor_msg_id FROM chats WHERE chat_id = ?){hide}"
        )

    async def get_memory_cursor(self, chat_id: int | str) -> int:
        return await self._run(self._get_memory_cursor, str(chat_id))

    def _get_memory_cursor(self, chat_id: str) -> int:
        row = self._conn.execute("SELECT memory_cursor_msg_id FROM chats WHERE chat_id = ?", (chat_id,)).fetchone()
        return row[0] if row is not None else 0

    async def advance_memory_cursor(self, chat_id: int | str, msg_id: int) -> None:
        """Mark messages up to `msg_id` as read by the memory pass. Never moves backwards."""
        await self._run(self._advance_memory_cursor, str(chat_id), msg_id)

    def _advance_memory_cursor(self, chat_id: str, msg_id: int) -> None:
        with self._tx() as conn:
            self._move_memory_cursor(conn, chat_id, msg_id)

    async def settle_memory_batch(
        self, chat_id: int | str, msg_id: int, fn: Callable[..., T], *args: Any,
    ) -> T:
        """Run `fn(conn, *args)` (the batch's memory changes) and move the memory cursor to `msg_id` in one
        transaction, so a restart between the two can never replay a batch whose changes already committed."""
        def run() -> T:
            with self._tx() as conn:
                result = fn(conn, *args)
                self._move_memory_cursor(conn, str(chat_id), msg_id)
                return result

        return await self._run(run)

    def _move_memory_cursor(self, conn: sqlite3.Connection, chat_id: str, msg_id: int) -> None:
        self._ensure_chat(conn, chat_id)
        conn.execute(
            "UPDATE chats SET memory_cursor_msg_id = MAX(memory_cursor_msg_id, ?) WHERE chat_id = ?",
            (msg_id, chat_id),
        )
        conn.execute("DELETE FROM kv WHERE key = ?", (MEMORY_FAILURES + chat_id,))

    async def note_memory_batch_failure(self, chat_id: int | str) -> int:
        """Count one more failed try (an unreadable reply, or a request the provider refused for what it holds) at the
        memory pass's batch past the chat's cursor, and return how many there have been in a row. The count is kept with the cursor it is for, so it survives a restart and starts
        again once the cursor moves."""
        return await self._run(self._note_memory_batch_failure, str(chat_id))

    def _note_memory_batch_failure(self, chat_id: str) -> int:
        key = MEMORY_FAILURES + chat_id
        with self._tx() as conn:
            self._ensure_chat(conn, chat_id)
            cursor = conn.execute("SELECT memory_cursor_msg_id FROM chats WHERE chat_id = ?", (chat_id,)).fetchone()[0]
            row = conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
            at, _, count = (row[0] if row is not None else "").partition(":")
            tries = int(count) + 1 if at == str(cursor) and count.isdecimal() else 1
            self._write_kv(conn, {key: f"{cursor}:{tries}"})
        return tries

    async def count_new_for_memory(self, chat_id: int | str) -> int:
        """Messages (not events) the memory pass has not read yet."""
        return await self._run(self._count_new_for_memory, str(chat_id))

    def _count_new_for_memory(self, chat_id: str) -> int:
        return self._conn.execute(
            f"SELECT COUNT(*) FROM messages WHERE {self._memory_filter(chat_id)}", (chat_id, chat_id)
        ).fetchone()[0]

    async def memory_backlog(self) -> dict[int, datetime]:
        """Each approved chat with messages the memory pass has not read yet, and when the newest of them was said. One
        index seek per chat."""
        return await self._run(self._memory_backlog)

    def _memory_backlog(self) -> dict[int, datetime]:
        owner = str(self.owner_id) if self.owner_id is not None else ""
        rows = self._conn.execute(
            "SELECT c.chat_id, (SELECT MAX(m.created_at) FROM messages m WHERE m.chat_id = c.chat_id "
            "AND m.msg_id > c.memory_cursor_msg_id AND m.is_deleted = 0 AND m.is_command = 0 AND m.role != 'event' "
            f"AND (c.chat_id = ? OR m.visibility_scope NOT IN {_PRIVATE_SCOPES_SQL})) "
            "FROM chats c WHERE c.authorization_status = 'approved'",
            (owner,),
        ).fetchall()
        backlog = {}
        for chat_id, newest in rows:
            if newest is None:
                continue
            try:
                at = datetime.fromisoformat(newest)
            except ValueError:
                continue
            backlog[int(chat_id)] = at if at.tzinfo else at.replace(tzinfo=timezone.utc)
        return backlog

    async def get_memory_batch(self, chat_id: int | str, limit: int) -> list[StoredMessage]:
        """The oldest `limit` messages past the memory cursor, oldest first, so a backlog longer than one batch is read
        in order over several passes and none is skipped. In the owner's DM the events between them come along, so the
        pass sees what the owner did as well as what they said."""
        return await self._run(self._get_memory_batch, str(chat_id), limit)

    def _get_memory_batch(self, chat_id: str, limit: int) -> list[StoredMessage]:
        rows = self._conn.execute(
            f"SELECT {_MESSAGE_COLUMNS} FROM messages WHERE {self._memory_filter(chat_id)} "
            "ORDER BY msg_id LIMIT ?",
            (chat_id, chat_id, max(0, limit)),
        ).fetchall()
        if rows and self._is_owner_chat(chat_id):
            rows += self._conn.execute(
                f"SELECT {_MESSAGE_COLUMNS} FROM messages WHERE chat_id = ? AND role = 'event' AND id > ? AND id < ? "
                "ORDER BY id DESC LIMIT ?",
                (chat_id, rows[0]["id"], max(r["id"] for r in rows), max(0, limit)),
            ).fetchall()
            rows.sort(key=lambda r: r["id"])
        return [_row_to_message(r) for r in rows]

    async def search_chat_history(
        self, query: str, requester_chat_id: str, limit: int = 10,
        keep_days: frozenset[str] = frozenset(), now: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """BM25 hits, re-ranked with a soft recency weight. Messages from a day in `keep_days` (when a core memory
        was pinned) do not fade."""
        return await self._run(self._search_chat_history, query, str(requester_chat_id), limit, keep_days, now)

    def _search_chat_history(
        self, query: str, requester_chat_id: str, limit: int, keep_days: frozenset[str], now: datetime | None,
    ) -> list[dict[str, Any]]:
        match = _fts_phrase_query(query)
        if not match:
            return []
        sql = (
            "SELECT m.id, m.chat_id, m.msg_id, m.sender_handle, m.sender_name, m.role, "
            "m.visibility_scope, m.text, m.created_at, m.media_json, m.pac_seen "
            "FROM messages_fts JOIN messages m ON m.id = messages_fts.rowid "
            "WHERE messages_fts MATCH ? AND m.is_deleted = 0 AND m.is_command = 0 AND m.excluded_from_memory = 0"
        )
        params: list[Any] = [match]
        # PAC §6.5: the filter keys on who asks. A reply composed under a status stays in its own chat's search
        # until that status is withdrawn; the owner's DM (which searches every chat) and global search never see
        # one, and find what those chats heard in the Carried history instead.
        if self._is_owner_chat(requester_chat_id):
            sql += " AND m.pac_seen = 0"
        else:
            aliases = sorted(self._chat_id_aliases(requester_chat_id))
            marks = ",".join("?" * len(aliases))
            sql += f" AND m.chat_id IN ({marks}) AND m.visibility_scope NOT IN {_PRIVATE_SCOPES_SQL} AND m.pac_seen < 2"
            params.extend(aliases)
        limit = max(1, min(limit, 100))
        sql += " ORDER BY messages_fts.rank LIMIT ?"
        params.append(max(limit, RERANK_POOL))
        hits = [dict(r) for r in self._conn.execute(sql, params)]
        current = now or datetime.now(timezone.utc)

        def score(item: tuple[int, dict[str, Any]]) -> float:
            position, hit = item
            if hit["created_at"][:10] in keep_days:
                return 1 / (10 + position)
            try:
                made = datetime.fromisoformat(hit["created_at"])
            except ValueError:
                return 1 / (10 + position)
            age = (current - (made if made.tzinfo else made.replace(tzinfo=timezone.utc))).total_seconds() / 86400
            return recency_weight(age) / (10 + position)

        ranked = sorted(enumerate(hits), key=score, reverse=True)  # stable: equal scores keep BM25 order
        out = []
        for _, hit in ranked[:limit]:
            if hit.pop("pac_seen", 0) == 1:
                hit["under_status"] = "earlier"  # said under an earlier status, not what is true now
            out.append(hit)
        return out
