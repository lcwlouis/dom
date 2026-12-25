"""Goals, noticings and plugin pitches (owner-only). Part of `Store` (dom/store/store.py)."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from datetime import datetime, timezone
from types import EllipsisType
from typing import TYPE_CHECKING, Any

from dom.deletion import stamp_matches
from dom.review import noticing_revision, require
from dom.store.store import (
    _PRIVATE_SCOPES_SQL,
    bind_effect,
)
from dom.store.store import (
    _now_here as _now,
)

if TYPE_CHECKING:
    from dom.contextual import Change


class GoalsMixin:
    # ---- goals (R6, owner-only) -------------------------------------------

    def _hydrate_goal(self, conn: sqlite3.Connection, row: sqlite3.Row, *, history_limit: int = 20) -> dict[str, Any]:
        goal = dict(row)
        gid = goal["id"]
        goal["history"] = [
            dict(h) for h in conn.execute(
                "SELECT * FROM goal_history WHERE goal_id = ? ORDER BY id DESC LIMIT ?",
                (gid, history_limit),
            )
        ]
        owner = str(self.owner_id) if self.owner_id is not None else ""
        goal["reminders"] = [
            dict(r) for r in conn.execute(
                "SELECT r.id, r.public_id, r.text, r.due_at, r.importance, r.repeat, r.status, gr.created_at AS linked_at "
                "FROM goal_reminders gr JOIN reminders r ON r.id = gr.reminder_id "
                "WHERE gr.goal_id = ? AND r.chat_id = ? ORDER BY r.due_at ASC, r.id ASC",
                (gid, owner),
            )
        ]
        return goal

    def _bind_goal(self, conn: sqlite3.Connection, row: sqlite3.Row) -> None:
        bind_effect(conn, "goals", row["id"], {
            key: row[key] for key in ("public_id", "text", "status", "target_date")
        })

    async def create_goal(
        self,
        text: str,
        category: str,
        target_date: str | None,
        check_in_rhythm: str,
        at: str,
        limit: int,
        *,
        source: str = "owner",
        progress_note: str = "",
    ) -> dict[str, Any] | None:
        """A new active goal, with its first progress note when one is given, in one transaction; None at the limit."""
        def insert() -> dict[str, Any] | None:
            with self._tx() as conn:
                active = conn.execute("SELECT COUNT(*) FROM goals WHERE status = 'active'").fetchone()[0]
                if active >= limit:
                    return None
                cur = conn.execute(
                    "INSERT INTO goals (text, category, target_date, check_in_rhythm, status, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, 'active', ?, ?)",
                    (text, category, target_date, check_in_rhythm, at, at),
                )
                gid = cur.lastrowid
                conn.execute(
                    "INSERT INTO goal_history (goal_id, kind, to_status, note, source, created_at) "
                    "VALUES (?, 'created', 'active', ?, ?, ?)",
                    (gid, text[:300], source, at),
                )
                if progress_note:
                    conn.execute("UPDATE goals SET progress_note = ? WHERE id = ?", (progress_note, gid))
                    conn.execute(
                        "INSERT INTO goal_history (goal_id, kind, note, source, created_at) "
                        "VALUES (?, 'progress', ?, ?, ?)",
                        (gid, progress_note, source, at),
                    )
                row = conn.execute("SELECT * FROM goals WHERE id = ?", (gid,)).fetchone()
                self._bind_goal(conn, row)
                return self._hydrate_goal(conn, row)

        return await self._run(insert)

    async def get_goal(self, goal_id: int) -> dict[str, Any] | None:
        def select() -> dict[str, Any] | None:
            row = self._conn.execute("SELECT * FROM goals WHERE id = ?", (goal_id,)).fetchone()
            return self._hydrate_goal(self._conn, row, history_limit=50) if row is not None else None

        return await self._run(select)

    async def list_goals(self, *, status: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        def select() -> list[dict[str, Any]]:
            if status is not None:
                rows = self._conn.execute(
                    "SELECT * FROM goals WHERE status = ? ORDER BY updated_at DESC, id DESC LIMIT ?",
                    (status, limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM goals "
                    "ORDER BY CASE status WHEN 'active' THEN 0 WHEN 'paused' THEN 1 ELSE 2 END, "
                    "updated_at DESC, id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            return [self._hydrate_goal(self._conn, row, history_limit=10) for row in rows]

        return await self._run(select)

    async def active_goals(self, limit: int = 50) -> list[dict[str, Any]]:
        return await self.list_goals(status="active", limit=limit)

    async def update_goal(
        self,
        goal_id: int,
        *,
        text: str | None = None,
        category: str | None = None,
        target_date: str | None | EllipsisType = ...,
        check_in_rhythm: str | None = None,
        at: str,
        source: str = "owner",
        retime: Callable[[str | None, dict[str, Any]], tuple[str | None, str]] | None = None,
        change: Change | None = None,
    ) -> dict[str, Any] | None:
        """Update a goal. A field left out (None, or ... for `target_date`, where None clears it) keeps the value this
        transaction reads, so an edit never writes back a value another one changed meanwhile. With `retime`, its
        linked active one-off reminders move in the same transaction: for each, `retime(the goal's target date as read
        here, the reminder row)` gives the new due_at, or None and why it stays (an empty reason: it has nothing to
        move for). The goal comes back with `reminder_moves`, one {id, public_id, text, moved, reason} per reminder
        that moved or could not. `change` (dom.contextual) checks its target and records itself in this transaction."""
        def update() -> dict[str, Any] | None:
            with self._tx() as conn:
                if change is not None:
                    change.check(conn)
                old = conn.execute("SELECT * FROM goals WHERE id = ?", (goal_id,)).fetchone()
                if old is None:
                    return None
                new_text = old["text"] if text is None else text
                conn.execute(
                    "UPDATE goals SET text = ?, category = ?, target_date = ?, check_in_rhythm = ?, updated_at = ? "
                    "WHERE id = ?",
                    (
                        new_text,
                        old["category"] if category is None else category,
                        old["target_date"] if target_date is ... else target_date,
                        old["check_in_rhythm"] if check_in_rhythm is None else check_in_rhythm,
                        at, goal_id,
                    ),
                )
                conn.execute(
                    "INSERT INTO goal_history (goal_id, kind, note, source, created_at) "
                    "VALUES (?, 'edited', ?, ?, ?)",
                    (goal_id, new_text[:300], source, at),
                )
                moves = self._retime_goal_reminders(
                    conn, goal_id, old["target_date"], retime,
                    later=bool(old["target_date"] and isinstance(target_date, str) and target_date > old["target_date"]),
                ) if retime else []
                row = conn.execute("SELECT * FROM goals WHERE id = ?", (goal_id,)).fetchone()
                self._bind_goal(conn, row)
                goal = {**self._hydrate_goal(conn, row), "reminder_moves": moves}
                if change is not None:
                    change.done(conn, goal)
                return goal

        return await self._run(update)

    def _retime_goal_reminders(
        self, conn: sqlite3.Connection, goal_id: int, old_target: str | None,
        retime: Callable[[str | None, dict[str, Any]], tuple[str | None, str]],
        *, later: bool,
    ) -> list[dict[str, Any]]:
        moves = []
        rows = conn.execute(
            "SELECT r.* FROM goal_reminders gr JOIN reminders r ON r.id = gr.reminder_id "
            "WHERE gr.goal_id = ? AND r.chat_id = ? AND r.status = 'active' AND r.repeat = '' ORDER BY r.due_at, r.id",
            (goal_id, str(self.owner_id) if self.owner_id is not None else ""),
        ).fetchall()
        # All of these move by the same number of local days. Vacate the leading end first, so a
        # check-in can take a sibling's old slot only if that sibling really moved.
        for linked in reversed(rows) if later else rows:
            reminder = dict(linked)
            due_at, reason = retime(old_target, reminder)
            if due_at is not None and conn.execute(
                "SELECT 1 FROM reminders WHERE chat_id = ? AND id != ? AND status = 'active' AND due_at = ? AND text = ? "
                "AND repeat = ''", (reminder["chat_id"], reminder["id"], due_at, reminder["text"]),
            ).fetchone():
                due_at, reason = None, "another reminder with the same text is already set for that time"
            if due_at is not None:
                # a new time is the owner's own wall time, as `update_reminder` keeps it
                conn.execute(
                    "UPDATE reminders SET due_at = ?, undeliverable = 0, wall_time = NULL WHERE id = ? AND status = 'active'",
                    (due_at, reminder["id"]),
                )
            elif not reason:
                continue
            moves.append({"id": reminder["id"], "public_id": reminder["public_id"], "text": reminder["text"],
                          "moved": due_at is not None, "reason": reason})
        return moves

    async def set_goal_status(
        self,
        goal_id: int,
        status: str,
        note: str,
        at: str,
        limit: int,
        *,
        source: str = "owner",
    ) -> dict[str, Any] | str:
        def update() -> dict[str, Any] | str:
            with self._tx() as conn:
                old = conn.execute("SELECT * FROM goals WHERE id = ?", (goal_id,)).fetchone()
                if old is None:
                    return "not_found"
                if status == "active" and old["status"] != "active":
                    active = conn.execute("SELECT COUNT(*) FROM goals WHERE status = 'active'").fetchone()[0]
                    if active >= limit:
                        return "limit"
                closed_at = at if status in ("done", "dropped") else None
                conn.execute(
                    "UPDATE goals SET status = ?, updated_at = ?, closed_at = ? WHERE id = ?",
                    (status, at, closed_at, goal_id),
                )
                conn.execute(
                    "INSERT INTO goal_history (goal_id, kind, from_status, to_status, note, source, created_at) "
                    "VALUES (?, 'status', ?, ?, ?, ?, ?)",
                    (goal_id, old["status"], status, note, source, at),
                )
                row = conn.execute("SELECT * FROM goals WHERE id = ?", (goal_id,)).fetchone()
                self._bind_goal(conn, row)
                return self._hydrate_goal(conn, row)

        return await self._run(update)

    async def add_goal_progress(
        self, goal_id: int, note: str, at: str, *, source: str = "owner",
    ) -> dict[str, Any] | None:
        def update() -> dict[str, Any] | None:
            with self._tx() as conn:
                old = conn.execute("SELECT * FROM goals WHERE id = ?", (goal_id,)).fetchone()
                if old is None:
                    return None
                conn.execute(
                    "UPDATE goals SET progress_note = ?, updated_at = ? WHERE id = ?",
                    (note, at, goal_id),
                )
                conn.execute(
                    "INSERT INTO goal_history (goal_id, kind, note, source, created_at) "
                    "VALUES (?, 'progress', ?, ?, ?)",
                    (goal_id, note, source, at),
                )
                row = conn.execute("SELECT * FROM goals WHERE id = ?", (goal_id,)).fetchone()
                self._bind_goal(conn, row)
                return self._hydrate_goal(conn, row)

        return await self._run(update)

    async def mark_goal_checkin(self, goal_id: int, at: str, note: str = "") -> bool:
        def update() -> bool:
            with self._tx() as conn:
                cur = conn.execute(
                    "UPDATE goals SET last_checkin_at = ?, updated_at = ? WHERE id = ? AND status = 'active'",
                    (at, at, goal_id),
                )
                if cur.rowcount != 1:
                    return False
                conn.execute(
                    "INSERT INTO goal_history (goal_id, kind, note, source, created_at) "
                    "VALUES (?, 'checkin', ?, 'opener', ?)",
                    (goal_id, note, at),
                )
                return True

        return await self._run(update)

    async def reminder_goal(self, reminder_id: int) -> int | None:
        """The goal a reminder is a check-in for, if any."""
        row = await self._run(lambda: self._conn.execute(
            "SELECT goal_id FROM goal_reminders WHERE reminder_id = ? ORDER BY goal_id LIMIT 1", (reminder_id,),
        ).fetchone())
        return row[0] if row is not None else None

    async def link_goal_reminder(
        self, owner_id: int, goal_id: int, reminder_id: int, at: str, *, source: str = "owner",
    ) -> str:
        def link() -> str:
            with self._tx() as conn:
                return self._link_goal_reminder(conn, owner_id, goal_id, reminder_id, at, source)

        return await self._run(link)

    def _link_goal_reminder(
        self, conn: sqlite3.Connection, owner_id: int, goal_id: int, reminder_id: int, at: str, source: str,
    ) -> str:
        if conn.execute("SELECT 1 FROM goals WHERE id = ?", (goal_id,)).fetchone() is None:
            return "goal_not_found"
        if conn.execute(
            "SELECT 1 FROM reminders WHERE id = ? AND chat_id = ?", (reminder_id, str(owner_id)),
        ).fetchone() is None:
            return "reminder_not_found"
        cur = conn.execute(
            "INSERT OR IGNORE INTO goal_reminders (goal_id, reminder_id, created_at) VALUES (?, ?, ?)",
            (goal_id, reminder_id, at),
        )
        if cur.rowcount == 1:
            conn.execute("UPDATE goals SET updated_at = ? WHERE id = ?", (at, goal_id))
            conn.execute(
                "INSERT INTO goal_history (goal_id, kind, note, source, created_at) "
                "VALUES (?, 'reminder_linked', ?, ?, ?)",
                (goal_id, f"reminder #{self._public_id_in(conn, 'r', reminder_id)}", source, at),
            )
        self._bind_goal(conn, conn.execute("SELECT * FROM goals WHERE id = ?", (goal_id,)).fetchone())
        return "linked"

    async def unlink_goal_reminder(
        self, goal_id: int, reminder_id: int, at: str, *, source: str = "owner",
    ) -> bool:
        def unlink() -> bool:
            with self._tx() as conn:
                cur = conn.execute(
                    "DELETE FROM goal_reminders WHERE goal_id = ? AND reminder_id = ?", (goal_id, reminder_id),
                )
                if cur.rowcount != 1:
                    return False
                conn.execute("UPDATE goals SET updated_at = ? WHERE id = ?", (at, goal_id))
                conn.execute(
                    "INSERT INTO goal_history (goal_id, kind, note, source, created_at) "
                    "VALUES (?, 'reminder_unlinked', ?, ?, ?)",
                    (goal_id, f"reminder #{self._public_id_in(conn, 'r', reminder_id)}", source, at),
                )
                self._bind_goal(conn, conn.execute("SELECT * FROM goals WHERE id = ?", (goal_id,)).fetchone())
                return True

        return await self._run(unlink)

    async def delete_goal(
        self, goal_id: int, expected_created_at: str, event_text: str, event_at: str,
    ) -> str:
        def delete() -> str:
            with self._tx() as conn:
                row = conn.execute("SELECT * FROM goals WHERE id = ?", (goal_id,)).fetchone()
                if row is None:
                    return "not_found"
                if not stamp_matches(row["created_at"], expected_created_at):
                    return "stale"
                conn.execute("DELETE FROM goal_reminders WHERE goal_id = ?", (goal_id,))
                conn.execute("DELETE FROM goal_history WHERE goal_id = ?", (goal_id,))
                conn.execute("DELETE FROM goals WHERE id = ?", (goal_id,))
                self._insert_owner_event(conn, event_text, event_at)
            self._append_owner_event_transcript(event_text, event_at)
            return "deleted"

        return await self._run(delete)

    # ---- noticings (R7, owner-only) ---------------------------------------

    async def noticing_messages_since(
        self, start: datetime, end: datetime,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Return (owner_dm_messages, approved_group_messages) in (start, end]. Friends' DMs are never read."""
        def select() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
            if self.owner_id is None:
                return [], []
            owner = str(self.owner_id)
            start_s, end_s = start.isoformat(), end.isoformat()
            bounds = (  # like reflection, never a reply composed under a status (PAC §6.5)
                "m.is_deleted = 0 AND m.is_command = 0 AND m.pac_seen = 0 AND m.excluded_from_memory = 0 "
                "AND julianday(m.created_at) > julianday(?) AND julianday(m.created_at) <= julianday(?)"
            )
            owner_rows = [
                dict(r) for r in self._conn.execute(
                    "SELECT m.id, m.chat_id, m.msg_id, m.role, m.text, m.created_at "
                    f"FROM messages m WHERE {bounds} AND m.chat_id = ? "
                    "AND m.role IN ('user', 'assistant') "
                    "ORDER BY julianday(m.created_at) DESC, m.id DESC LIMIT 40",
                    (start_s, end_s, owner),
                )
            ]
            group_rows = [
                dict(r) for r in self._conn.execute(
                    "SELECT m.id, m.chat_id, m.msg_id, m.role, m.sender_user_id, m.text, m.created_at, "
                    "COALESCE(NULLIF(c.title, ''), m.chat_id) AS title "
                    f"FROM messages m JOIN chats c ON c.chat_id = m.chat_id WHERE {bounds} "
                    "AND CAST(m.chat_id AS INTEGER) < 0 AND c.authorization_status = 'approved' "
                    "AND m.role IN ('user', 'assistant') "
                    f"AND m.visibility_scope NOT IN {_PRIVATE_SCOPES_SQL} "
                    "ORDER BY julianday(m.created_at) DESC, m.id DESC LIMIT 30",
                    (start_s, end_s),
                )
            ]
            return owner_rows, group_rows

        return await self._run(select)

    async def create_noticings(
        self, day: str, items: list[dict[str, Any]], at: str, *, daily_cap: int | None = 3,
    ) -> list[dict[str, Any]]:
        """Insert up to `daily_cap` noticings for `day` atomically (`None`: outside the cap, for Dom's weekly interest
        card, which never costs the night one of its own)."""
        def insert() -> list[dict[str, Any]]:
            if not items or (daily_cap is not None and daily_cap <= 0):
                return []
            created: list[dict[str, Any]] = []
            with self._tx() as conn:
                room = len(items)
                if daily_cap is not None:
                    existing = conn.execute("SELECT COUNT(*) FROM noticings WHERE day = ?", (day,)).fetchone()[0]
                    room = max(0, daily_cap - existing)
                for item in items[:room]:
                    cur = conn.execute(
                        "INSERT INTO noticings ("
                        "day, kind, title, body, action_kind, action_payload_json, "
                        "source_kind, source_chat_id, source_msg_id, source_label, status, created_at"
                        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)",
                        (
                            day, item["kind"], item["title"], item["body"],
                            item["action_kind"], item["action_payload_json"],
                            item["source_kind"], item["source_chat_id"], item["source_msg_id"],
                            item["source_label"], at,
                        ),
                    )
                    row = conn.execute("SELECT * FROM noticings WHERE id = ?", (cur.lastrowid,)).fetchone()
                    created.append(dict(row))
            return created

        return await self._run(insert)

    async def get_noticing(self, noticing_id: int) -> dict[str, Any] | None:
        def select() -> dict[str, Any] | None:
            row = self._conn.execute("SELECT * FROM noticings WHERE id = ?", (noticing_id,)).fetchone()
            return dict(row) if row is not None else None

        return await self._run(select)

    async def list_noticings(
        self, *, status: str | None = None, kind: str | None = None, limit: int | None = 50,
    ) -> list[dict[str, Any]]:
        """Noticings, pending first, newest first; `limit` None for all of them."""
        def select() -> list[dict[str, Any]]:
            clauses: list[str] = []
            params: list[Any] = []
            if status is not None:
                clauses.append("status = ?")
                params.append(status)
            if kind is not None:
                clauses.append("kind = ?")
                params.append(kind)
            where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
            params.append(-1 if limit is None else limit)  # SQLite: a negative LIMIT is none
            return [
                dict(row) for row in self._conn.execute(
                    f"SELECT * FROM noticings {where} "
                    "ORDER BY CASE WHEN status = 'pending' THEN 0 ELSE 1 END, id DESC LIMIT ?",
                    params,
                )
            ]

        return await self._run(select)

    async def pending_noticings(self, limit: int | None = 20) -> list[dict[str, Any]]:
        return await self.list_noticings(status="pending", limit=limit)

    async def dismissed_noticings(self, limit: int = 15) -> list[dict[str, Any]]:
        return await self._run(lambda: [
            dict(row) for row in self._conn.execute(
                "SELECT * FROM noticings WHERE status = 'dismissed' AND outcome NOT LIKE 'Expired%' "  # over is not a no
                "ORDER BY decided_at DESC, id DESC LIMIT ?",
                (limit,),
            )
        ])

    async def labelled_noticings(self, label: str) -> list[dict[str, Any]]:
        """Every memory noticing with this source label, newest first (Dom's interest cards: one a week at most); a
        group noticing whose label is a chat title never counts."""
        return await self._run(lambda: [
            dict(row) for row in self._conn.execute(
                "SELECT * FROM noticings WHERE source_label = ? AND source_kind = 'memory' ORDER BY id DESC", (label,),
            )
        ])

    async def next_unsent_noticing(
        self, since_day: str, *, plugin: bool = True, only_plugin: bool = False,
    ) -> dict[str, Any] | None:
        """The newest pending noticing not yet sent, from `since_day` on; a plugin pitch only when `plugin`, and
        nothing else when `only_plugin`."""
        def select() -> dict[str, Any] | None:
            row = self._conn.execute(
                "SELECT * FROM noticings WHERE status = 'pending' AND sent_as_opener_at IS NULL "
                "AND day >= ? AND (? OR kind != 'plugin') AND (? = 0 OR kind = 'plugin') ORDER BY id DESC LIMIT 1",
                (since_day, int(plugin), int(only_plugin)),
            ).fetchone()
            return dict(row) if row is not None else None

        return await self._run(select)

    async def noticing_opener_sent_on(self, start_iso: str, end_iso: str) -> bool:
        return await self._run(lambda: self._conn.execute(
            "SELECT 1 FROM noticings WHERE sent_as_opener_at IS NOT NULL "
            "AND julianday(sent_as_opener_at) >= julianday(?) AND julianday(sent_as_opener_at) < julianday(?) "
            "LIMIT 1",
            (start_iso, end_iso),
        ).fetchone() is not None)

    async def mark_noticing_opener_sent(self, noticing_id: int, sent_at: str, msg_id: int) -> bool:
        def update() -> bool:
            with self._tx() as conn:
                cur = conn.execute(
                    "UPDATE noticings SET sent_as_opener_at = ?, opener_msg_id = ? "
                    "WHERE id = ? AND status = 'pending' AND sent_as_opener_at IS NULL",
                    (sent_at, msg_id, noticing_id),
                )
                return cur.rowcount == 1

        return await self._run(update)

    async def decide_noticing(
        self, noticing_id: int, status: str, outcome: str, decided_at: str, *, revision: str | None = None,
    ) -> dict[str, Any] | None:
        """Settle a pending noticing. `revision`, when the decision brings one, must still be the noticing's
        (`ReviewChanged` otherwise, with nothing written); without one, its id names it, since what it says is never
        rewritten once filed (dom/review.py)."""
        def update() -> dict[str, Any] | None:
            with self._tx() as conn:
                if revision is not None and (
                    current := conn.execute("SELECT * FROM noticings WHERE id = ? AND status = 'pending'", (noticing_id,)).fetchone()
                ) is not None:
                    require(revision, noticing_revision(current))
                cur = conn.execute(
                    "UPDATE noticings SET status = ?, outcome = ?, decided_at = ? "
                    "WHERE id = ? AND status = 'pending'",
                    (status, outcome, decided_at, noticing_id),
                )
                if cur.rowcount != 1:
                    return None
                row = conn.execute("SELECT * FROM noticings WHERE id = ?", (noticing_id,)).fetchone()
                return dict(row) if row is not None else None

        return await self._run(update)

    async def update_noticing_outcome(self, noticing_id: int, outcome: str) -> None:
        await self._run(
            self._conn.execute,
            "UPDATE noticings SET outcome = ? WHERE id = ?",
            (outcome, noticing_id),
        )

    # ---- plugin pitches (plugins-as-builds spec §6): noticings of kind 'plugin' -------------------------------------

    async def owner_dm_evidence(self, start: datetime, end: datetime, limit: int) -> list[dict[str, Any]]:
        """The owner DM's messages in (start, end], newest first, at most `limit`: what the owner wrote himself (never
        forwarded) and Dom's replies. Only the owner's DM is read; never a group or a friend's DM."""
        def select() -> list[dict[str, Any]]:
            if self.owner_id is None:
                return []
            return [dict(row) for row in self._conn.execute(
                "SELECT msg_id, role, authored, text, created_at FROM messages "
                "WHERE chat_id = ? AND is_deleted = 0 AND is_command = 0 AND pac_seen = 0 "
                "AND excluded_from_memory = 0 AND msg_id IS NOT NULL "
                "AND julianday(created_at) > julianday(?) AND julianday(created_at) <= julianday(?) "
                "AND ((role = 'user' AND authored = 1) OR role = 'assistant') AND COALESCE(text, '') != '' "
                "ORDER BY julianday(created_at) DESC, id DESC LIMIT ?",
                (str(self.owner_id), start.isoformat(), end.isoformat(), limit),
            )]

        return await self._run(select)

    async def refused_tool_counts(self, chat_id: int | str, since: datetime) -> dict[str, int]:
        """How many of a chat's turns since `since` had each tool refused (a `<tool> refused` step): names and counts
        only, never the arguments."""
        def count() -> dict[str, int]:
            counts: dict[str, int] = {}
            for (trace,) in self._conn.execute(
                "SELECT trace FROM turns WHERE chat_id = ? AND at >= ? AND trace LIKE '% refused\"%'",
                (str(chat_id), since.astimezone(timezone.utc).isoformat()),
            ):
                try:
                    steps = json.loads(trace)
                except ValueError:
                    continue
                names = {step[:-len(" refused")] for step in steps if isinstance(step, str) and step.endswith(" refused")}
                for name in names:
                    if name and " " not in name and name != "media":  # media: an image the model could not read
                        counts[name] = counts.get(name, 0) + 1
            return counts

        return await self._run(count)

    async def plugin_pitches_since(self, since: str) -> list[dict[str, Any]]:
        """Plugin pitches made or decided since `since` (an ISO time), newest first, any status."""
        return await self._run(lambda: [dict(row) for row in self._conn.execute(
            "SELECT * FROM noticings WHERE kind = 'plugin' AND (julianday(created_at) >= julianday(?) "
            "OR julianday(COALESCE(decided_at, created_at)) >= julianday(?)) ORDER BY id DESC",
            (since, since),
        )])

    async def expire_noticings(self, before: str, at: str) -> int:
        """Noticings still waiting that were made before `before` are over: put off, as a "Not now" would. A plugin
        pitch that never reached the owner is settled as never sent instead, which stops no like pitch."""
        unsent = "kind = 'plugin' AND sent_as_opener_at IS NULL"
        return await self._run(lambda: self._conn.execute(
            f"UPDATE noticings SET status = CASE WHEN {unsent} THEN 'shadow' ELSE 'dismissed' END, "
            f"outcome = CASE WHEN {unsent} THEN 'Never sent' ELSE 'Expired' END, decided_at = ? "
            "WHERE status = 'pending' AND julianday(created_at) < julianday(?)",
            (at, before),
        ).rowcount)

    async def reopen_noticing(self, noticing_id: int, outcome: str) -> None:
        """Give back a claimed noticing whose action did not start: pending again, to tap later."""
        await self._run(lambda: self._conn.execute(
            "UPDATE noticings SET status = 'pending', outcome = ?, decided_at = NULL WHERE id = ? AND status = 'accepted'",
            (outcome, noticing_id),
        ))

    async def plugin_pitches_open(self) -> list[dict[str, Any]]:
        """Plugin pitches waiting for the owner."""
        return await self._run(lambda: [dict(row) for row in self._conn.execute(
            "SELECT * FROM noticings WHERE kind = 'plugin' AND status = 'pending' ORDER BY id DESC",
        )])

    async def create_plugin_share(
        self, share_id: str, plugin: str, chat_id: int | str, scope: str, posted_by: str, at: str, expires_at: str,
        *, live_limit: int,
    ) -> tuple[str, bool] | None:
        """The id of the plugin's live share in this chat, its expiry moved to `expires_at`, or else of a new one, and
        whether it is new; None when the chat already has `live_limit` live shares (unrevoked and unexpired)."""
        def create() -> tuple[str, bool] | None:
            with self._tx() as conn:
                live = "chat_id = ? AND revoked_at IS NULL AND julianday(expires_at) > julianday(?)"
                found = conn.execute(
                    f"SELECT id FROM plugin_shares WHERE {live} AND plugin = ? AND scope = ? "
                    "ORDER BY created_at DESC LIMIT 1", (str(chat_id), at, plugin, scope),
                ).fetchone()
                if found is not None:  # shared again: the same button, for another week, its room pin undone (see
                    # pin_share_chat_instance: an open from the wrong room first would otherwise lock the right one out)
                    conn.execute("UPDATE plugin_shares SET expires_at = ?, chat_instance = NULL WHERE id = ?",
                                 (expires_at, found[0]))
                    return found[0], False
                if conn.execute(f"SELECT COUNT(*) FROM plugin_shares WHERE {live}", (str(chat_id), at)).fetchone()[0] \
                        >= live_limit:
                    return None
                conn.execute(
                    "INSERT INTO plugin_shares (id, plugin, chat_id, scope, posted_by, created_at, expires_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)", (share_id, plugin, str(chat_id), scope, posted_by, at, expires_at),
                )
                return share_id, True

        return await self._run(create)

    async def plugin_share(self, share_id: str) -> dict[str, Any] | None:
        row = await self._run(lambda: self._conn.execute(
            "SELECT * FROM plugin_shares WHERE id = ?", (share_id,)).fetchone())
        return dict(row) if row else None

    async def pin_share_chat_instance(self, share_id: str, chat_instance: str) -> bool:
        """Pin the share to the chat it was first opened from; True when `chat_instance` is (now) that chat."""
        def pin() -> bool:
            with self._tx() as conn:
                conn.execute("UPDATE plugin_shares SET chat_instance = ? WHERE id = ? AND chat_instance IS NULL",
                             (chat_instance, share_id))
                row = conn.execute("SELECT chat_instance FROM plugin_shares WHERE id = ?", (share_id,)).fetchone()
                return row is not None and row[0] == chat_instance

        return await self._run(pin)

    async def live_plugin_shares(self, at: str) -> list[dict[str, Any]]:
        return await self._run(lambda: [dict(row) for row in self._conn.execute(
            "SELECT s.*, c.title AS chat_title FROM plugin_shares s LEFT JOIN chats c ON c.chat_id = s.chat_id "
            "WHERE s.revoked_at IS NULL AND julianday(s.expires_at) > julianday(?) ORDER BY s.created_at DESC",
            (at,))])

    async def add_plugin_upload(self, row: dict[str, Any], quota: int) -> bool:
        """Record an upload unless its plugin's uploads in that chat would pass `quota` bytes; one transaction."""
        def add() -> bool:
            with self._tx() as conn:
                used = conn.execute(
                    "SELECT COALESCE(SUM(size), 0) FROM plugin_uploads WHERE plugin = ? AND chat_id = ?",
                    (row["plugin"], str(row["chat_id"])),
                ).fetchone()[0]
                if used + row["size"] > quota:
                    return False
                conn.execute(
                    "INSERT INTO plugin_uploads (id, plugin, chat_id, viewer, kind, size, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (row["id"], row["plugin"], str(row["chat_id"]), row["viewer"], row["kind"], row["size"],
                     row["created_at"]),
                )
                return True

        return await self._run(add)

    async def plugin_uploads(self, plugin: str, chat_id: int | str) -> list[dict[str, Any]]:
        return await self._run(lambda: [dict(row) for row in self._conn.execute(
            "SELECT * FROM plugin_uploads WHERE plugin = ? AND chat_id = ? ORDER BY created_at, id",
            (plugin, str(chat_id)))])

    async def plugin_upload(self, upload_id: str) -> dict[str, Any] | None:
        row = await self._run(lambda: self._conn.execute(
            "SELECT * FROM plugin_uploads WHERE id = ?", (upload_id,)).fetchone())
        return dict(row) if row else None

    async def delete_plugin_uploads(self, *, upload_id: str | None = None, plugin: str | None = None,
                                    before: str | None = None) -> list[dict[str, Any]]:
        """Delete one upload, every upload of a plugin, or every upload made before `before`; the rows deleted."""
        where, value = (("id = ?", upload_id) if upload_id is not None else ("plugin = ?", plugin)
                        if plugin is not None else ("julianday(created_at) < julianday(?)", before))
        assert value is not None
        return await self._run(lambda: [dict(row) for row in self._conn.execute(
            f"DELETE FROM plugin_uploads WHERE {where} RETURNING *", (value,))])

    async def plugin_upload_ids(self) -> set[str]:
        return await self._run(lambda: {row[0] for row in self._conn.execute("SELECT id FROM plugin_uploads")})

    async def plugin_upload_bytes(self) -> dict[str, int]:
        return await self._run(lambda: {row[0]: row[1] for row in self._conn.execute(
            "SELECT plugin, SUM(size) FROM plugin_uploads GROUP BY plugin")})

    async def stop_plugin_share(self, share_id: str) -> bool:
        """Stop one share; True when it was live (not already stopped)."""
        return await self._run(lambda: self._conn.execute(
            "UPDATE plugin_shares SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL", (_now(), share_id),
        ).rowcount == 1)

    @staticmethod
    def _stop_plugin_shares(conn: sqlite3.Connection, name: str) -> None:
        """Every share of a plugin that is retired, rejected or deleted stops for good (approving it again or a new
        version doesn't bring a share back)."""
        conn.execute("UPDATE plugin_shares SET revoked_at = ? WHERE plugin = ? AND revoked_at IS NULL", (_now(), name))

    async def create_plugin_pitch(self, day: str, item: dict[str, Any], at: str, status: str, week_start: str) -> dict[str, Any] | None:
        """Insert one plugin pitch, or None when the pace forbids it: one pitch at a time (none pending), and none made
        since `week_start`, shadow ones included. Checked and written in one transaction."""
        assert status in ("pending", "shadow")

        def insert() -> dict[str, Any] | None:
            with self._tx() as conn:
                if conn.execute(
                    "SELECT 1 FROM noticings WHERE kind = 'plugin' AND (status = 'pending' "
                    "OR (status != 'pending' AND julianday(created_at) >= julianday(?))) LIMIT 1",
                    (week_start,),
                ).fetchone() is not None:
                    return None
                cur = conn.execute(
                    "INSERT INTO noticings (day, kind, title, body, action_kind, action_payload_json, source_kind, "
                    "source_chat_id, source_msg_id, source_label, status, created_at) "
                    "VALUES (?, 'plugin', ?, ?, 'plugin_build', ?, 'owner_dm', ?, ?, 'Your DM', ?, ?)",
                    (day, item["title"], item["body"], item["action_payload_json"], item["source_chat_id"],
                     item["source_msg_id"], status, at),
                )
                return dict(conn.execute("SELECT * FROM noticings WHERE id = ?", (cur.lastrowid,)).fetchone())

        return await self._run(insert)

    async def delete_noticing(
        self, noticing_id: int, expected_created_at: str, event_text: str, event_at: str,
    ) -> str:
        def delete() -> str:
            with self._tx() as conn:
                row = conn.execute("SELECT * FROM noticings WHERE id = ?", (noticing_id,)).fetchone()
                if row is None:
                    return "not_found"
                if not stamp_matches(row["created_at"], expected_created_at):
                    return "stale"
                conn.execute("DELETE FROM noticings WHERE id = ?", (noticing_id,))
                self._insert_owner_event(conn, event_text, event_at)
            self._append_owner_event_transcript(event_text, event_at)
            return "deleted"

        return await self._run(delete)
