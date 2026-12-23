"""Chat migrations, chat authorization and pending turns. Part of `Store` (dom/store/store.py)."""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from dom.active_context import control
from dom.memory import engine
from dom.models import StoredMessage
from dom.plugins import uploads
from dom.store.store import (
    _CHAT_AUTH_COLUMNS,
    _CHAT_AUTH_STATUSES,
    _PRESENCE_COLUMNS,
)
from dom.store.store import (
    _now_here as _now,
)

log = logging.getLogger("dom.store")
_LISTED_CHAT = "c.authorization_status = 'approved' AND c.reachable = 1 AND c.hidden = 0"


@dataclass(frozen=True)
class _Move:
    """A column a group -> supergroup upgrade re-keys to the new id."""

    where: str = ""  # only rows matching this condition move (`:now` is bound)
    key: bool = False  # the column holds `chat:<id>`, not the bare id


_SPECIAL = "moved by its own code in _migrate_chat"
_LOG = "a record of what happened there: stays with the old id"
_HISTORY = "the old chat's messages and cursors stay on the old id (read through chat_id_aliases)"
_DERIVED = "a derived index, rebuilt from its sources; searches read it through chat_id_aliases"
_NOT_A_CHAT = "not a chat id"

# Every column that holds a chat id or a `chat:<id>` key, and what a group -> supergroup upgrade does with it: a
# `_Move` re-keys it in the migration's transaction (and at start-up, for upgrades an older release recorded); a string
# says why it stays or what moves it. A row the supergroup already has under the same key wins: the old group's stays
# on the old id, logged. tests/test_chat_migration.py fails when the schema gains a column missing here. A chat id
# inside JSON or a kv key is invisible to that check: list it in CHAT_KEYS_ELSEWHERE by hand.
CHAT_COLUMNS: dict[tuple[str, str], _Move | str] = {
    # What belongs to the group from now on.
    ("booking_offers", "chat_id"): _Move(),
    ("memory_facts", "source_chat_id"): _Move(),  # "where it was said" bounds who may see a fact
    ("memory_facts", "visibility_override"): _Move(key=True),
    ("mind", "source_chat_id"): _Move(),
    ("mind", "target_chat_id"): _Move(),
    ("mind_rules", "chat_id"): _Move(),
    ("mind_rules", "target_chat_id"): _Move(),
    ("online_sessions", "chat_id"): _Move(where="ends_at > :now"),  # the open session ends from the new id
    ("plugin_chat_storage", "chat_id"): _Move(),
    ("plugin_shares", "chat_id"): _Move(),
    ("plugin_uploads", "chat_id"): _Move(),  # and the files' folder (uploads.move_chat)
    ("reminders", "chat_id"): _Move(where="status = 'active'"),  # what already fired stays with its history
    ("scheduled_jobs", "target_chat_id"): _Move(),
    ("scheduled_jobs", "visibility_scope"): _Move(key=True),
    ("started_messages", "chat_id"): _Move(),  # what may not be started on there holds for the group it became
    ("video_fetches", "chat_id"): _Move(),  # today's limit follows the group
    ("video_watched", "chat_id"): _Move(),
    # Re-keyed by dedicated code.
    ("chat_migrations", "old_chat_id"): _SPECIAL,
    ("chat_migrations", "new_chat_id"): _SPECIAL,
    ("chats", "chat_id"): "the supergroup gets its own row; the old one is marked left",
    ("chats", "visibility_scope"): "the supergroup gets its own row; the old one is marked left",
    ("cross_chat", "source_chat_id"): "moved by _rekey_cross_chat (with its approval card)",
    ("cross_chat", "target_chat_id"): "moved by _rekey_cross_chat (with its approval card)",
    ("memory_entities", "entity_key"): "the group's page moves in _move_group_page",
    ("memory_entities", "telegram_chat_id"): "the group's page moves in _move_group_page",
    ("pac_card_state", "chat_id"): "moved by _migrate_pac",
    ("pac_evidence", "chat_id"): "moved by _migrate_pac",
    ("pac_heard", "chat_id"): "moved by _migrate_pac",
    ("pac_levels", "audience"): "moved by _migrate_pac",
    ("pac_slots", "target"): "moved by _migrate_pac",
    ("pac_views", "chat_id"): "moved by _migrate_pac",
    # What stays with the old id.
    ("chat_topic_reads", "chat_id"): _HISTORY,
    ("desktop_tasks", "chat_id"): "a task answers where it was asked; its runner finds the row by (id, chat_id)",
    ("desktop_tasks", "guest_chat_id"): "a task answers where it was asked; its runner finds the row by (id, chat_id)",
    ("inspect_events", "chat_id"): _LOG + ", like the desktop task it observes",
    ("knowledge_entities", "entity_key"): _DERIVED,
    ("knowledge_facts", "source_chat"): _DERIVED,
    ("memory_change_units", "chat_id"): _LOG,
    ("menu_cards", "chat_id"): "Telegram message ids in the old chat",
    ("messages", "chat_id"): _HISTORY,
    ("messages", "visibility_scope"): _HISTORY,
    ("messages_fts", "chat_id"): _HISTORY,
    ("messages_fts", "visibility_scope"): _HISTORY,
    ("mind", "source_msg_chat_id"): "where the message it rests on lives (source_msg_id): stays on the old id",
    ("noticings", "source_chat_id"): "points at a message (source_msg_id), which stays on the old id",
    ("pac_events", "target"): _LOG,
    ("pending_sends", "chat_id"): "a reply cut off in the old chat stays with it: the old id takes no messages",
    ("pending_turns", "chat_id"): _HISTORY,
    ("turn_effects", "chat_id"): "a change cut off in the old chat is told there: the old id takes no messages",
    ("side_threads", "chat_id"): _HISTORY,
    ("studio_stills", "chat_id"): _LOG,
    ("t3_audit", "chat_id"): _LOG,
    ("turns", "chat_id"): _LOG,
    ("usage", "chat_id"): _LOG,
    # Named like a chat key, but never one.
    ("allowances", "target"): _NOT_A_CHAT,
    ("secret_requests", "target"): _NOT_A_CHAT,
    ("t3_audit", "target"): _NOT_A_CHAT,
}


UPGRADE_LEFT = "left_before_upgrade:"  # kv key prefix: the status a group had when it was marked left, and when

# Chat ids no schema shows (inside JSON, or in kv keys), and what an upgrade does with them. Listed by hand.
CHAT_KEYS_ELSEWHERE: dict[str, str] = {
    "memory_inbox.payload_json $.chat_id": "moved by _move_chat_rows (where an Inbox card's fact was said)",
    "proposals.body_json $.target_chat_id": "moved by _rekey_cross_chat (a cross-chat card's target)",
    "kv pending_era:<chat>": _HISTORY + ": it sets aside that chat's own old-bot rows",
    "kv era_suspect:<chat>": _HISTORY + ": it judges that chat's own message numbers",
    f"kv {UPGRADE_LEFT}<chat>": "read and cleared by _migrate_chat",
}
_LEFT_GRACE_SECONDS = 600  # a group marked left this recently, then upgraded, was only being upgraded


class ChatsMixin:
    # ---- chat migrations --------------------------------------------------

    def _resolve_chat_id(self, chat_id: str) -> str:
        """Follow any supergroup migration mapping from `chat_id` to the current chat id."""
        current = str(chat_id)
        seen = {current}
        while True:
            row = self._conn.execute(
                "SELECT new_chat_id FROM chat_migrations WHERE old_chat_id = ?", (current,),
            ).fetchone()
            if row is None:
                return current
            nxt = row[0]
            if nxt in seen:
                return current
            seen.add(nxt)
            current = nxt

    async def chat_id_aliases(self, chat_id: int | str) -> set[str]:
        """A chat's id and every older id that migrated to it (a group that became a supergroup)."""
        return await self._run(self._chat_id_aliases, str(chat_id))

    def _chat_id_aliases(self, chat_id: str) -> set[str]:
        """Return `chat_id` plus any old chat ids that migrated to it (for read-only history search)."""
        canonical = self._resolve_chat_id(chat_id)
        rows = self._conn.execute(
            "SELECT old_chat_id FROM chat_migrations WHERE new_chat_id = ?", (canonical,),
        ).fetchall()
        return {str(chat_id), canonical, *(row[0] for row in rows)}

    async def chat_ids_merged_into(self, chat_id: int | str) -> set[str]:
        """What forgetting `chat_id` reaches: the id and every older id that migrated into it."""
        return await self._run(self._chat_ids_merged_into, str(chat_id))

    def _chat_ids_merged_into(self, chat_id: str) -> set[str]:
        """`chat_id` plus every id that migrated into it, never the id it migrated to: forgetting an upgraded group's
        old row must not reach the supergroup it became."""
        found, frontier = {chat_id}, [chat_id]
        while frontier:
            marks = ",".join("?" * len(frontier))
            rows = self._conn.execute(
                f"SELECT old_chat_id FROM chat_migrations WHERE new_chat_id IN ({marks})", frontier,
            ).fetchall()
            frontier = [row[0] for row in rows if row[0] not in found]
            found.update(frontier)
        return found

    async def resolve_chat_id(self, chat_id: int | str) -> str:
        """Return the current chat id for `chat_id`, following any recorded supergroup migration."""
        return await self._run(self._resolve_chat_id, str(chat_id))

    async def migrate_chat(
        self, old_chat_id: int | str, new_chat_id: int | str, *, title: str = "",
    ) -> tuple[str, str]:
        """Record a group -> supergroup alias and carry the group to `new_chat_id` in one transaction: approval,
        settings and presence, and every row `CHAT_COLUMNS` moves. The destination must be new, or hold only what
        arrived before the upgrade could run (a pending row and its first messages). Never rewrites message history or
        cursors.

        Returns `(outcome, title)` where outcome is `'migrated'`, `'conflict'`, `'already'`, or `'unknown'`."""
        return await self._run(self._migrate_chat, str(old_chat_id), str(new_chat_id), title)

    def _migrate_chat(self, old_id: str, new_id: str, title: str) -> tuple[str, str]:
        if old_id == new_id:
            return "already", ""
        now = _now()
        with self._tx() as conn:
            existing_map = conn.execute(
                "SELECT new_chat_id FROM chat_migrations WHERE old_chat_id = ?", (old_id,),
            ).fetchone()
            if existing_map is not None:
                return "already", ""

            old_row = conn.execute("SELECT * FROM chats WHERE chat_id = ?", (old_id,)).fetchone()
            if old_row is None:
                return "unknown", ""

            effective_title = title or old_row["title"] or new_id
            new_row = conn.execute("SELECT authorization_status FROM chats WHERE chat_id = ?", (new_id,)).fetchone()
            if new_row is not None and new_row["authorization_status"] != "pending_approval":
                # The owner already decided about the destination (or Dom left it): leave both intact. A pending row
                # is only the supergroup's first message or Dom's own membership update arriving before the upgrade.
                return "conflict", effective_title

            # Record the alias old -> new (and flatten any chain X -> old to X -> new).
            conn.execute(
                "INSERT INTO chat_migrations (old_chat_id, new_chat_id, migrated_at) VALUES (?, ?, ?)",
                (old_id, new_id, now),
            )
            conn.execute(
                "UPDATE chat_migrations SET new_chat_id = ?, migrated_at = ? WHERE new_chat_id = ? AND old_chat_id != ?",
                (new_id, now, old_id, new_id),
            )

            # The supergroup's row carries approval, settings, and presence, with a fresh window and cursors; a pending
            # row keeps its own cursors over the messages it already holds.
            new_scope = self.visibility_for(new_id)
            carried = (
                "chat_type", "visibility_scope", "is_sleeping", "sleep_until", "is_offline", "offline_until",
                "online_until", "updated_at", "authorization_status", "title", "invited_by_handle",
                "approval_prompt_sent", "traits_json", "preset", "group_no_answer_at", "pac_on", "pac_on_at",
                "pac_members", "may_pass_on",
            )
            values = {
                **{column: old_row[column] for column in carried},
                "chat_type": "supergroup", "visibility_scope": new_scope, "updated_at": now, "title": effective_title,
                "authorization_status": self._status_before_upgrade(conn, old_id, old_row["authorization_status"], now),
            }
            conn.execute(
                f"INSERT INTO chats (chat_id, {', '.join(carried)}) VALUES (?, {', '.join('?' * len(carried))}) "
                f"ON CONFLICT(chat_id) DO UPDATE SET {', '.join(f'{c} = excluded.{c}' for c in carried)}",
                (new_id, *(values[column] for column in carried)),
            )
            self._migrate_pac(conn, old_id, new_id, now)
            # Mark the old group row left so background polling and approved chat lists follow the supergroup,
            # while leaving old messages, cursors, and in-flight work on the old id completely untouched.
            conn.execute(
                "UPDATE chats SET authorization_status = 'left', updated_at = ? WHERE chat_id = ?",
                (now, old_id),
            )
            self._rekey_cross_chat(conn, int(old_id), int(new_id), effective_title)
            self._move_chat_rows(conn, old_id, new_id, now)
            # Seed the new supergroup history with one event line noting the upgrade.
            self._insert_message(
                conn,
                StoredMessage(
                    chat_id=new_id,
                    role="event",
                    visibility_scope=new_scope,
                    text=f"This group was upgraded to a supergroup (previous chat ID {old_id}).",
                    created_at=now,
                ),
            )

        uploads.move_chat(self.home, old_id, new_id)
        self._append_transcript(new_id, "chat_migrated", old_chat_id=old_id, new_chat_id=new_id)
        return "migrated", effective_title

    def _move_migrated_rows(self) -> None:
        """At start-up, move what an older release left on the old id of an upgrade it recorded (it re-keyed fewer
        columns). Re-keying is idempotent, so this finds nothing once every upgrade has moved. A supergroup the owner
        has since forgotten is skipped, so nothing comes back; a failure is logged and never keeps Dom from starting."""
        try:
            moves = self._conn.execute(
                "SELECT m.old_chat_id, m.new_chat_id FROM chat_migrations m JOIN chats c ON c.chat_id = m.new_chat_id",
            ).fetchall()
        except sqlite3.Error:
            log.exception("could not list recorded group upgrades")
            return
        for old_id, new_id in moves:
            try:
                with self._tx() as conn:
                    self._move_chat_rows(conn, old_id, new_id, _now())
                uploads.move_chat(self.home, old_id, new_id)
            except Exception:
                log.exception("could not finish moving group %s to its supergroup %s", old_id, new_id)

    @staticmethod
    def _move_chat_rows(conn: sqlite3.Connection, old_id: str, new_id: str, now: str) -> None:
        """Re-key every `CHAT_COLUMNS` move, and the group's memory page, from the old chat id to the new one."""
        for (table, column), how in CHAT_COLUMNS.items():
            if not isinstance(how, _Move):
                continue
            old, new = (f"chat:{old_id}", f"chat:{new_id}") if how.key else (old_id, new_id)
            match = f"{column} = :old" + (f" AND {how.where}" if how.where else "")
            args = {"new": new, "old": old, "now": now}
            conn.execute(f"UPDATE OR IGNORE {table} SET {column} = :new WHERE {match}", args)
            if left := conn.execute(f"SELECT COUNT(*) FROM {table} WHERE {match}", args).fetchone()[0]:
                log.warning("group upgrade %s -> %s: the supergroup already had %d of the group's %s rows; kept its own "
                            "and left the old group's on the old id", old_id, new_id, left, table)
        conn.execute(
            "UPDATE memory_inbox SET payload_json = json_set(payload_json, '$.chat_id', ?) "
            "WHERE json_valid(payload_json) AND json_extract(payload_json, '$.chat_id') = ?", (new_id, old_id),
        )
        ChatsMixin._move_group_page(conn, old_id, new_id)

    def _status_before_upgrade(self, conn: sqlite3.Connection, old_id: str, status: str, now: str) -> str:
        """The status the supergroup takes. Telegram can report Dom leaving the old group just before the upgrade's
        own message: a group marked left moments ago keeps the status it had before."""
        row = conn.execute("SELECT value FROM kv WHERE key = ?", (UPGRADE_LEFT + old_id,)).fetchone()
        conn.execute("DELETE FROM kv WHERE key = ?", (UPGRADE_LEFT + old_id,))
        if status != "left" or row is None:
            return status
        try:
            before = json.loads(row[0])
            age = (datetime.fromisoformat(now) - datetime.fromisoformat(before["at"])).total_seconds()
        except (ValueError, KeyError, TypeError):
            return status
        return before.get("status", status) if 0 <= age <= _LEFT_GRACE_SECONDS else status

    @staticmethod
    def _move_group_page(conn: sqlite3.Connection, old_id: str, new_id: str) -> None:
        """The group's memory page answers to the new id: its chat (what "This group" means) and its key (how the chat
        finds its page). A page the supergroup already had is merged into it, through the memory engine so the move
        shows in its History."""
        page = conn.execute(
            "SELECT id FROM memory_entities WHERE kind = 'group' AND entity_key = ? AND merged_into_id IS NULL "
            "AND telegram_chat_id = ?", (old_id, old_id),
        ).fetchone()
        if page is None:
            return
        conn.execute("UPDATE memory_entities SET telegram_chat_id = ? WHERE id = ?", (new_id, page[0]))
        other = conn.execute(
            "SELECT id, merged_into_id FROM memory_entities WHERE kind = 'group' AND entity_key = ? AND id != ?",
            (new_id, page[0]),
        ).fetchone()
        if other is None:
            conn.execute("UPDATE memory_entities SET entity_key = ? WHERE id = ?", (new_id, page[0]))
            return
        if other["merged_into_id"] is not None:
            return
        unit = engine.open_unit(conn, "migration", "Group upgraded to a supergroup", chat_id=new_id)
        unit.merge_page(other[0], page[0], reason="The group became a supergroup with a new chat ID.")
        engine.drop_if_empty(unit)

    @staticmethod
    def _migrate_pac(conn: sqlite3.Connection, old_id: str, new_id: str, now: str) -> None:
        """Retarget activity sharing's rows from the old chat id to the supergroup's, in the migration's transaction
        (PAC §8). Reply links key on messages.id, which a migration doesn't change; the old id's open learning cards
        are dismissed."""
        old_key, new_key = f"chat:{old_id}", f"chat:{new_id}"
        conn.execute("UPDATE chats SET pac_on = 0 WHERE chat_id = ?", (old_id,))
        conn.execute("UPDATE OR REPLACE pac_slots SET target = ? WHERE target = ?", (new_key, old_key))
        conn.execute("UPDATE OR REPLACE pac_levels SET audience = ? WHERE audience = ?", (new_key, old_key))
        for row in conn.execute(
            "SELECT proposal_id FROM pac_evidence WHERE chat_id = ? AND proposal_id IS NOT NULL", (int(old_id),),
        ).fetchall():
            conn.execute("UPDATE proposals SET status = 'rejected', decided_at = ? WHERE id = ? AND status = 'pending'",
                         (now, row[0]))
        conn.execute("UPDATE OR REPLACE pac_evidence SET chat_id = ?, proposal_id = NULL WHERE chat_id = ?",
                     (int(new_id), int(old_id)))
        conn.execute("UPDATE OR REPLACE pac_card_state SET chat_id = ? WHERE chat_id = ?", (int(new_id), int(old_id)))
        conn.execute("UPDATE OR REPLACE pac_views SET chat_id = ? WHERE chat_id = ?", (int(new_id), int(old_id)))
        conn.execute("UPDATE pac_heard SET chat_id = ? WHERE chat_id = ?", (int(new_id), int(old_id)))

    # ---- chat authorization and pending turns ----------------------------

    async def is_chat_approved(self, chat_id: int | str) -> bool:
        """Read-only: unlike get_chat_auth_status, never creates a row for an unknown chat."""
        return await self._run(self._is_chat_approved, str(chat_id))

    def _is_chat_approved(self, chat_id: str) -> bool:
        row = self._conn.execute("SELECT authorization_status FROM chats WHERE chat_id = ?", (chat_id,)).fetchone()
        return self._is_owner_chat(chat_id) if row is None else row["authorization_status"] == "approved"

    async def get_chat_auth_status(self, chat_id: str) -> dict[str, Any]:
        return await self._run(self._get_chat_auth_status, str(chat_id))

    def _get_chat_auth_status(self, chat_id: str) -> dict[str, Any]:
        with self._tx() as conn:
            self._ensure_chat(conn, chat_id)
            return self._read_chat_auth(conn, chat_id)

    def _read_chat_auth(self, conn: sqlite3.Connection, chat_id: str) -> dict[str, Any]:
        row = dict(conn.execute(
            f"SELECT {_CHAT_AUTH_COLUMNS} FROM chats WHERE chat_id = ?", (chat_id,)
        ).fetchone())
        row["approval_prompt_sent"] = bool(row["approval_prompt_sent"])
        return row

    async def set_chat_auth_status(
        self,
        chat_id: str,
        status: str,
        *,
        title: str | None = None,
        invited_by_handle: str | None = None,
        approval_prompt_sent: bool | None = None,
    ) -> dict[str, Any]:
        if status not in _CHAT_AUTH_STATUSES:
            raise ValueError(f"Unknown chat authorization status: {status!r}")
        return await self._run(
            self._set_chat_auth_status, str(chat_id), status, title, invited_by_handle, approval_prompt_sent
        )

    def _set_chat_auth_status(
        self, chat_id: str, status: str, title: str | None, invited_by_handle: str | None,
        approval_prompt_sent: bool | None,
    ) -> dict[str, Any]:
        with self._tx() as conn:
            self._ensure_chat(conn, chat_id)
            before = conn.execute("SELECT authorization_status FROM chats WHERE chat_id = ?", (chat_id,)).fetchone()[0]
            conn.execute(
                """
                UPDATE chats SET authorization_status = ?, title = COALESCE(?, title),
                    invited_by_handle = COALESCE(?, invited_by_handle),
                    approval_prompt_sent = COALESCE(?, approval_prompt_sent), updated_at = ?
                WHERE chat_id = ?
                """,
                (status, title, invited_by_handle, approval_prompt_sent, now := _now(), chat_id),
            )
            if status != "approved":
                # Unapproving, leaving, blocking or returning a chat to pending turns its activity sharing off in the
                # same transaction, as a withdrawal like the owner's own turning off (PAC §2; owner decision Q1).
                control.chat_off(conn, int(chat_id), "unapproved", datetime.fromisoformat(now), None)
            if status == "left" and chat_id.startswith("-") and before != "left":
                # An upgrade to a supergroup arriving just after keeps what the group was (_status_before_upgrade).
                self._write_kv(conn, {UPGRADE_LEFT + chat_id: json.dumps({"status": before, "at": now})})
            return self._read_chat_auth(conn, chat_id)

    async def set_chat_title(self, chat_id: int | str, title: str) -> None:
        """Keep a known chat's title current (titles change, and imported chats arrive without one).
        Never creates a row."""
        if title:
            await self._run(self._set_chat_title, str(chat_id), title)

    def _set_chat_title(self, chat_id: str, title: str) -> None:
        with self._tx() as conn:
            conn.execute(
                "UPDATE chats SET title = ? WHERE chat_id = ? AND title IS NOT ?", (title, chat_id, title)
            )

    async def adopt_chat_title(self, chat_id: str, title: str, key: str, entry: str) -> None:
        """Keep a title looked up from Telegram, but never over one that is already there: a live message may have
        written the chat's real title while the lookup was out. A chat with a row gets it only while its title is empty;
        one with no row gets `entry` under the kv `key`, unless that already holds a title."""
        await self._run(self._adopt_chat_title, str(chat_id), title, key, entry)

    def _adopt_chat_title(self, chat_id: str, title: str, key: str, entry: str) -> None:
        with self._tx() as conn:
            if conn.execute("SELECT 1 FROM chats WHERE chat_id = ?", (chat_id,)).fetchone() is not None:
                conn.execute(
                    "UPDATE chats SET title = ? WHERE chat_id = ? AND (title IS NULL OR TRIM(title) = '')", (title, chat_id),
                )
                return
            row = conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
            try:
                held = json.loads(row[0]) if row is not None else {}
            except ValueError:
                held = {}
            if not (isinstance(held, dict) and held.get("title")):
                self._write_kv(conn, {key: entry})

    async def note_pending_chat(self, chat_id: str, title: str, invited_by: str) -> None:
        """Remember who asked and what the chat is called. Never touches the authorization status."""
        await self._run(self._note_pending_chat, str(chat_id), title, invited_by)

    def _note_pending_chat(self, chat_id: str, title: str, invited_by: str) -> None:
        with self._tx() as conn:
            self._ensure_chat(conn, chat_id)
            conn.execute(
                "UPDATE chats SET title = ?, invited_by_handle = ?, updated_at = ? "
                "WHERE chat_id = ? AND authorization_status = 'pending_approval'",
                (title, invited_by, _now(), chat_id),
            )

    async def list_pending_chats(self) -> list[dict[str, Any]]:
        return await self._run(self._list_pending_chats)

    def _list_pending_chats(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self._conn.execute(
            "SELECT c.chat_id, c.title, c.invited_by_handle, (SELECT m.text FROM messages m WHERE m.chat_id = c.chat_id "
            "AND m.role = 'user' AND m.text IS NOT NULL AND m.text != '' ORDER BY m.id LIMIT 1) AS first_text FROM chats c "
            "WHERE c.authorization_status = 'pending_approval' AND c.reachable = 1 AND c.hidden = 0 ORDER BY c.chat_id"
        )]

    async def release_approval_prompt(self, chat_id: int | str) -> None:
        """Allow the owner prompt to be sent again after a definite delivery failure."""
        await self._run(self._release_approval_prompt, str(chat_id))

    def _release_approval_prompt(self, chat_id: str) -> None:
        self._conn.execute(
            "UPDATE chats SET approval_prompt_sent = 0 WHERE chat_id = ? AND authorization_status = 'pending_approval'",
            (chat_id,),
        )

    async def resolve_pending_chat(self, chat_id: str, status: str) -> dict[str, Any] | None:
        """Decide a chat only if it is still pending_approval. None means it was already decided."""
        if status not in _CHAT_AUTH_STATUSES:
            raise ValueError(f"Unknown chat authorization status: {status!r}")
        return await self._run(self._resolve_pending_chat, str(chat_id), status)

    def _resolve_pending_chat(self, chat_id: str, status: str) -> dict[str, Any] | None:
        with self._tx() as conn:
            cur = conn.execute(
                "UPDATE chats SET authorization_status = ?, updated_at = ? "
                "WHERE chat_id = ? AND authorization_status = 'pending_approval'",
                (status, _now(), chat_id),
            )
            return self._read_chat_auth(conn, chat_id) if cur.rowcount == 1 else None

    async def claim_approval_prompt(self, chat_id: int | str) -> bool:
        """Atomically mark the owner prompt as sent. True for exactly one caller per pending chat."""
        return await self._run(self._claim_approval_prompt, str(chat_id))

    def _claim_approval_prompt(self, chat_id: str) -> bool:
        with self._tx() as conn:
            self._ensure_chat(conn, chat_id)
            cur = conn.execute(
                "UPDATE chats SET approval_prompt_sent = 1, updated_at = ? WHERE chat_id = ? "
                "AND approval_prompt_sent = 0 AND authorization_status = 'pending_approval'",
                (_now(), chat_id),
            )
            return cur.rowcount == 1

    async def list_chats(self, status: str | None = None) -> list[dict[str, Any]]:
        return await self._run(self._list_chats, status)

    def _list_chats(self, status: str | None) -> list[dict[str, Any]]:
        sql = (
            "SELECT chat_id, chat_type, authorization_status, title, preset, is_sleeping, is_offline, last_read_msg_id, "
            "reachable, unreachable_reason, unreachable_at, hidden, updated_at "
            "FROM chats"
        )
        params = ()
        if status is not None:
            sql += " WHERE authorization_status = ?"
            params = (status,)
        chats = [dict(row) for row in self._conn.execute(sql + " ORDER BY chat_id", params)]
        for chat in chats:
            chat["is_sleeping"] = bool(chat["is_sleeping"])
            chat["is_offline"] = bool(chat["is_offline"])
            chat["reachable"] = bool(chat["reachable"])
            chat["hidden"] = bool(chat["hidden"])
        return chats

    async def list_reachability_targets(self) -> list[dict[str, Any]]:
        """Every chat Dom lists as current (approved, pending_approval, ignored) that has not been hidden."""
        return await self._run(self._list_reachability_targets)

    def _list_reachability_targets(self) -> list[dict[str, Any]]:
        rows = [dict(row) for row in self._conn.execute(
            "SELECT chat_id, chat_type, authorization_status, title, reachable FROM chats "
            "WHERE authorization_status IN ('approved', 'pending_approval', 'ignored') AND hidden = 0 "
            "ORDER BY chat_id"
        )]
        for row in rows:
            row["reachable"] = bool(row["reachable"])
        return rows

    async def set_chat_reachable(self, chat_id: int | str, reachable: bool, reason: str = "") -> bool:
        """Mark a known chat reachable or not, keeping its prior authorization_status for restore."""
        return await self._run(self._set_chat_reachable, str(chat_id), reachable, reason)

    def _set_chat_reachable(self, chat_id: str, reachable: bool, reason: str) -> bool:
        now = _now()
        with self._tx() as conn:
            if reachable:
                cur = conn.execute(
                    "UPDATE chats SET reachable = 1, unreachable_reason = '', unreachable_at = NULL, "
                    "hidden = 0, updated_at = ? WHERE chat_id = ? AND (reachable = 0 OR hidden = 1)",
                    (now, chat_id),
                )
            else:
                cur = conn.execute(
                    "UPDATE chats SET reachable = 0, unreachable_reason = ?, "
                    "unreachable_at = COALESCE(unreachable_at, ?), updated_at = ? WHERE chat_id = ?",
                    (reason[:160], now, now, chat_id),
                )
            return cur.rowcount == 1

    async def list_unreachable_chats(self, *, include_hidden: bool = False) -> list[dict[str, Any]]:
        """Chats the current bot can no longer reach, with their prior status and last activity."""
        return await self._run(self._list_unreachable_chats, include_hidden)

    def _list_unreachable_chats(self, include_hidden: bool) -> list[dict[str, Any]]:
        where = "c.reachable = 0" + ("" if include_hidden else " AND c.hidden = 0")
        rows = [dict(row) for row in self._conn.execute(
            "SELECT c.chat_id, c.chat_type, c.authorization_status, c.title, c.unreachable_reason, "
            "c.unreachable_at, c.hidden, "
            "COALESCE((SELECT MAX(created_at) FROM messages m WHERE m.chat_id = c.chat_id), c.updated_at) "
            "AS last_activity, "
            "COALESCE((SELECT sender_name FROM messages m WHERE m.chat_id = c.chat_id AND m.is_bot = 0 "
            "AND m.sender_name != '' ORDER BY m.id DESC LIMIT 1), "
            # a DM they never wrote in yet (or whose messages are gone) is still theirs: never called by its number
            "(SELECT NULLIF(p.display_name, '') FROM people_identities p "
            "WHERE CAST(c.chat_id AS INTEGER) > 0 AND p.telegram_user_id = CAST(c.chat_id AS INTEGER))) AS peer_name "
            f"FROM chats c WHERE {where}"
        )]
        for row in rows:
            row["hidden"] = bool(row["hidden"])
        rows.sort(key=lambda chat: chat["last_activity"] or "", reverse=True)
        return rows

    async def hide_chat(self, chat_id: int | str, hidden: bool = True) -> bool:
        """Hide (or unhide) a non-owner chat from dashboard and Telegram lists while keeping its history."""
        return await self._run(self._hide_chat, str(chat_id), hidden)

    def _hide_chat(self, chat_id: str, hidden: bool) -> bool:
        if self._is_owner_chat(chat_id):
            return False
        with self._tx() as conn:
            # Only chats the bot can no longer reach (or has left) may be hidden; restoring is always allowed.
            cur = conn.execute(
                "UPDATE chats SET hidden = ?, updated_at = ? WHERE chat_id = ?"
                + (" AND (reachable = 0 OR authorization_status = 'left')" if hidden else ""),
                (int(hidden), _now(), chat_id),
            )
            return cur.rowcount == 1

    async def forget_chat(self, chat_id: int | str, *, delete_history: bool = False) -> bool:
        """Remove a non-owner chat from Dom's chat lists. Keeps message history searchable by the owner
        unless `delete_history` is True."""
        return await self._run(self._forget_chat, str(chat_id), delete_history)

    def _forget_chat(self, chat_id: str, delete_history: bool) -> bool:
        if self._is_owner_chat(chat_id):
            return False
        with self._tx() as conn:
            aliases = sorted(self._chat_ids_merged_into(chat_id))
            # Its online times point at its row, so they go first (or the delete below is refused).
            conn.execute(
                "DELETE FROM online_sessions WHERE chat_id = ? AND EXISTS (SELECT 1 FROM chats c WHERE "
                "c.chat_id = online_sessions.chat_id AND (c.reachable = 0 OR c.authorization_status = 'left'))", (chat_id,),
            )
            cur = conn.execute(
                "DELETE FROM chats WHERE chat_id = ? AND (reachable = 0 OR authorization_status = 'left')", (chat_id,),
            )
            if cur.rowcount == 0:
                return False
            conn.execute("DELETE FROM pending_turns WHERE chat_id = ?", (chat_id,))
            conn.execute("DELETE FROM pending_sends WHERE chat_id = ?", (chat_id,))
            conn.execute("DELETE FROM turn_effects WHERE chat_id = ?", (chat_id,))
            conn.execute("DELETE FROM chat_topic_reads WHERE chat_id = ?", (chat_id,))
            conn.execute("DELETE FROM booking_offers WHERE chat_id = ?", (chat_id,))
            conn.execute("DELETE FROM video_watched WHERE chat_id = ?", (chat_id,))
            # Plugin pages: the chat's storage partitions and shares go with it, under every id it had (never under the
            # id it migrated to: that chat lives on).
            chats = ",".join("?" * len(aliases))
            conn.execute(f"DELETE FROM plugin_chat_storage WHERE chat_id IN ({chats})", aliases)
            conn.execute(f"DELETE FROM plugin_shares WHERE chat_id IN ({chats})", aliases)
            conn.execute(f"DELETE FROM plugin_uploads WHERE chat_id IN ({chats})", aliases)  # files: uploads.sweep
            # Activity sharing: the chat's heard rows and their reply links go; masked replies stay masked (PAC §8).
            ids = [int(a) for a in aliases if re.fullmatch(r"-?\d+", a)]
            if ids:
                marks = ",".join("?" * len(ids))
                conn.execute(
                    f"DELETE FROM pac_reply_heard WHERE heard_id IN (SELECT id FROM pac_heard WHERE chat_id IN ({marks}))",
                    ids,
                )
                conn.execute(f"DELETE FROM pac_heard WHERE chat_id IN ({marks})", ids)
                conn.execute(  # what Dom noted about the chat, or meant to carry into it, goes with it
                    f"DELETE FROM mind WHERE source_chat_id IN ({marks}) OR target_chat_id IN ({marks})", (*ids, *ids),
                )
                self.forget_started(conn, ids)
                conn.execute(f"DELETE FROM pac_views WHERE chat_id IN ({marks})", ids)
                conn.execute(f"DELETE FROM pac_evidence WHERE chat_id IN ({marks})", ids)
                conn.execute(f"DELETE FROM pac_card_state WHERE chat_id IN ({marks})", ids)
                conn.execute(
                    f"DELETE FROM pac_levels WHERE audience IN ({','.join('?' * len(ids))})", [f"chat:{i}" for i in ids],
                )
                conn.execute(
                    "DELETE FROM pac_history WHERE ended_at IS NOT NULL AND NOT EXISTS "
                    "(SELECT 1 FROM pac_heard h WHERE h.history_id = pac_history.id)",
                )
            if delete_history:
                marks = ",".join("?" * len(aliases))
                self.drop_knowledge_messages(conn, f"chat_id IN ({marks})", tuple(aliases))
                conn.execute(f"DELETE FROM messages WHERE chat_id IN ({marks})", aliases)
                conn.execute(f"DELETE FROM side_threads WHERE chat_id IN ({marks})", aliases)
                if ids:  # what Dom carried from the chat or into it, with its text; an undo card keeps how it ended
                    self._forget_cross_chat(conn, ids)
                # Its upgrades go, but an old group's record of the supergroup it became stays while that supergroup
                # does: a late update or owner command on the old id still resolves through it.
                conn.execute(
                    f"DELETE FROM chat_migrations WHERE new_chat_id IN ({marks}) OR (old_chat_id IN ({marks}) "
                    "AND NOT EXISTS (SELECT 1 FROM chats WHERE chat_id = chat_migrations.new_chat_id))",  # not NOT IN: a NULL id would keep it
                    (*aliases, *aliases),
                )
        if delete_history:
            for alias in aliases:
                if re.fullmatch(r"-?\d+", alias):
                    (self.home / "transcripts" / f"{alias}.jsonl").unlink(missing_ok=True)
        return True

    @staticmethod
    def _forget_cross_chat(conn, ids: list[int]) -> None:
        from dom.store.store import UNDO_SENT_SOURCE

        marks = ",".join("?" * len(ids))
        where = f"(c.source_chat_id IN ({marks}) OR c.target_chat_id IN ({marks}))"
        # One still on its way ends as dropped, without its words, so whatever is sending it finds it over.
        unfinished = [row[0] for row in conn.execute(
            f"SELECT id FROM cross_chat c WHERE {where} AND status IN ('awaiting_approval', 'queued', 'sending')",
            (*ids, *ids),
        )]
        now = datetime.now(timezone.utc).isoformat()
        conn.executemany(
            "UPDATE cross_chat SET status = 'dropped', drop_reason = 'chat forgotten', text = '', reason = '', "
            "send_after = NULL, updated_at = ?, status_history = json_insert(status_history, '$[#]', "
            "json_object('status', 'dropped', 'at', ?)) WHERE id = ?", [(now, now, item) for item in unfinished],
        )
        for row in conn.execute(
            f"SELECT p.id, p.body_json, c.status, c.drop_reason FROM cross_chat c JOIN proposals p ON p.id = c.proposal_id "
            f"WHERE {where} AND p.source = ?", (*ids, *ids, UNDO_SENT_SOURCE),
        ).fetchall():
            body = json.loads(row["body_json"] or "{}")
            body["send_outcome"] = {"status": row["status"], "drop_reason": row["drop_reason"]}
            conn.execute("UPDATE proposals SET body_json = ? WHERE id = ?", (json.dumps(body), row["id"]))
        kept = ",".join("?" * len(unfinished))  # `unfinished` holds integer primary keys, never NULL, so NOT IN is safe
        conn.execute(
            f"DELETE FROM cross_chat WHERE {where.replace('c.', '')} AND id NOT IN ({kept})", (*ids, *ids, *unfinished),
        )

    async def get_chat_personality(self, chat_id: int | str) -> tuple[str, str]:
        return await self._run(self._get_chat_personality, str(chat_id))

    def _get_chat_personality(self, chat_id: str) -> tuple[str, str]:
        row = self._conn.execute("SELECT preset, traits_json FROM chats WHERE chat_id = ?", (chat_id,)).fetchone()
        return (row["preset"], row["traits_json"]) if row is not None else ("", "{}")

    async def set_chat_preset(self, chat_id: int | str, preset: str) -> bool:
        return await self._run(self._set_chat_preset, str(chat_id), preset)

    def _set_chat_preset(self, chat_id: str, preset: str) -> bool:
        return self._conn.execute(
            "UPDATE chats SET preset = ?, updated_at = ? WHERE chat_id = ? AND authorization_status = 'approved'",
            (preset, _now(), chat_id),
        ).rowcount == 1

    async def set_chat_traits(self, chat_id: int | str, traits: dict[str, float]) -> bool:
        return await self._run(self._set_chat_traits, str(chat_id), traits)

    def _set_chat_traits(self, chat_id: str, traits: dict[str, float]) -> bool:
        return self._conn.execute(
            "UPDATE chats SET traits_json = ?, updated_at = ? WHERE chat_id = ? AND authorization_status = 'approved'",
            (json.dumps(traits), _now(), chat_id),
        ).rowcount == 1

    async def opener_candidates(
        self, owner_id: int, after: str, limit: int, *, groups: bool, friends: bool,
    ) -> list[dict[str, Any]]:
        """A page of approved non-owner chats in stable chat-id order."""
        return await self._run(self._opener_candidates, str(owner_id), after, limit, groups, friends)

    def _opener_candidates(self, owner: str, after: str, limit: int, groups: bool, friends: bool) -> list[dict[str, Any]]:
        return [dict(row) for row in self._conn.execute(
            "SELECT chat_id, chat_type FROM chats WHERE chat_id > ? AND chat_id != ? "
            "AND authorization_status = 'approved' AND reachable = 1 AND hidden = 0 "
            "AND ((? AND chat_type IN ('group', 'supergroup')) OR (? AND chat_type = 'private')) "
            "ORDER BY chat_id LIMIT ?",
            (after, owner, groups, friends, limit),
        )]

    async def is_listed_chat(self, chat_id: int) -> bool:
        """Whether list_approved_chats would list this chat, without loading every room to find out."""
        return await self._run(self._is_listed_chat, str(chat_id))

    def _is_listed_chat(self, chat_id: str) -> bool:
        row = self._conn.execute(f"SELECT {_LISTED_CHAT} FROM chats c WHERE c.chat_id = ?", (chat_id,)).fetchone()
        return bool(row[0]) if row is not None else self._is_owner_chat(chat_id)  # the owner's DM needs no row yet

    async def list_approved_chats(self) -> list[dict[str, Any]]:
        """Read-only (never creates a row): every approved, reachable chat with its presence columns, when it last
        saw a message and, for private chats, the other person's name. The owner's DM always comes first."""
        return await self._run(self._list_approved_chats)

    def _list_approved_chats(self) -> list[dict[str, Any]]:
        columns = ", ".join(f"c.{name}" for name in _PRESENCE_COLUMNS)
        chats = [dict(row) for row in self._conn.execute(
            f"SELECT c.chat_id, c.title, c.chat_type, c.may_pass_on, {columns}, "
            "COALESCE((SELECT MAX(created_at) FROM messages m WHERE m.chat_id = c.chat_id), c.updated_at) "
            "AS last_activity, "
            "COALESCE((SELECT sender_name FROM messages m WHERE m.chat_id = c.chat_id AND m.is_bot = 0 "
            "AND m.sender_name != '' ORDER BY m.id DESC LIMIT 1), "
            # a DM they never wrote in yet (or whose messages are gone) is still theirs: never called by its number
            "(SELECT NULLIF(p.display_name, '') FROM people_identities p "
            "WHERE CAST(c.chat_id AS INTEGER) > 0 AND p.telegram_user_id = CAST(c.chat_id AS INTEGER))) AS peer_name "
            f"FROM chats c WHERE {_LISTED_CHAT}"
        )]
        chats.sort(key=lambda chat: chat["last_activity"] or "", reverse=True)
        chats.sort(key=lambda chat: not self._is_owner_chat(chat["chat_id"]))
        if self.owner_id is not None and not any(self._is_owner_chat(c["chat_id"]) for c in chats):
            owner_row = self._conn.execute("SELECT 1 FROM chats WHERE chat_id = ?", (str(self.owner_id),)).fetchone()
            if owner_row is None:
                chats.insert(0, {  # approved by definition, but they have not written yet
                    "chat_id": str(self.owner_id), "title": "", "is_sleeping": 0, "sleep_until": None,
                    "is_offline": 0, "offline_until": None, "online_until": None, "last_activity": None, "peer_name": None,
                })
        return chats

    async def get_presence(self, chat_id: int | str) -> dict[str, Any]:
        return await self._run(self._get_presence, str(chat_id))

    def _get_presence(self, chat_id: str) -> dict[str, Any]:
        self._ensure_chat(self._conn, chat_id)
        columns = ", ".join(_PRESENCE_COLUMNS)
        return dict(self._conn.execute(f"SELECT {columns} FROM chats WHERE chat_id = ?", (chat_id,)).fetchone())

    async def set_presence(
        self, chat_id: int | str, *, observed_at: datetime | None = None, start_session: bool = False, **cols: Any,
    ) -> None:
        if cols.keys() - set(_PRESENCE_COLUMNS):
            raise ValueError("unknown presence column")
        if cols:
            await self._run(self._set_presence, str(chat_id), cols, observed_at, start_session)

    def _set_presence(
        self, chat_id: str, cols: dict[str, Any], observed_at: datetime | None, start_session: bool,
    ) -> None:
        with self._tx() as conn:
            self._ensure_chat(conn, chat_id)
            if observed_at is not None and "online_until" in cols:
                self._record_online_session(conn, chat_id, observed_at, cols["online_until"], start_session)
            assignments = ", ".join(f"{col} = ?" for col in cols)
            conn.execute(
                f"UPDATE chats SET {assignments}, updated_at = ? WHERE chat_id = ?",
                (*cols.values(), _now(), chat_id),
            )

    @staticmethod
    def _record_online_session(
        conn: sqlite3.Connection, chat_id: str, observed_at: datetime, deadline: str | None, start_session: bool,
    ) -> None:
        at = observed_at.astimezone(timezone.utc).isoformat()
        ends = datetime.fromisoformat(deadline).astimezone(timezone.utc).isoformat() if deadline else None
        previous = conn.execute("SELECT online_until FROM chats WHERE chat_id = ?", (chat_id,)).fetchone()[0]
        try:
            previous = datetime.fromisoformat(previous) if previous else None
        except ValueError:
            previous = None  # some older stores have no usable presence deadline
        if previous is not None:
            if previous.tzinfo is None:
                previous = previous.replace(tzinfo=timezone.utc)
            previous = previous.astimezone(timezone.utc).isoformat()
            if ends is not None and not start_session:
                new_end = ends
            else:
                new_end = min(previous, at)
            conn.execute(
                "UPDATE online_sessions SET ends_at = MAX(started_at, ?) WHERE id = "
                "(SELECT id FROM online_sessions WHERE chat_id = ? AND ends_at = ? ORDER BY id DESC LIMIT 1)",
                (new_end, chat_id, previous),
            )
        if start_session and ends is not None and ends > at:
            conn.execute(
                "INSERT INTO online_sessions (chat_id, started_at, ends_at) VALUES (?, ?, ?)",
                (chat_id, at, ends),
            )

    async def online_sessions(
        self, start: datetime, end: datetime, *, chat_id: int | None = None,
    ) -> list[tuple[datetime, datetime]]:
        bounds = (start.astimezone(timezone.utc).isoformat(), end.astimezone(timezone.utc).isoformat())
        scope = " AND chat_id = ?" if chat_id is not None else ""
        rows = await self._run(lambda: self._conn.execute(
            "SELECT started_at, ends_at FROM online_sessions WHERE ends_at > ? AND started_at < ?"
            f"{scope} ORDER BY started_at",
            (*bounds, str(chat_id)) if chat_id is not None else bounds,
        ).fetchall())
        return [(datetime.fromisoformat(row[0]), datetime.fromisoformat(row[1])) for row in rows]

    async def enqueue_pending_turn(self, chat_id: str, msg_id: int | None) -> None:
        await self._run(self._enqueue_pending_turn, str(chat_id), msg_id)

    def _enqueue_pending_turn(self, chat_id: str, msg_id: int | None) -> None:
        self._conn.execute(
            """
            INSERT INTO pending_turns (chat_id, first_queued_msg_id, last_queued_msg_id, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(chat_id) DO UPDATE SET
                first_queued_msg_id = COALESCE(
                    MIN(pending_turns.first_queued_msg_id, excluded.first_queued_msg_id),
                    pending_turns.first_queued_msg_id, excluded.first_queued_msg_id
                ),
                last_queued_msg_id = COALESCE(
                    MAX(pending_turns.last_queued_msg_id, excluded.last_queued_msg_id),
                    pending_turns.last_queued_msg_id, excluded.last_queued_msg_id
                ),
                updated_at = excluded.updated_at
            """,
            (chat_id, msg_id, msg_id, _now()),
        )

    async def complete_pending_turn(self, chat_id: str) -> None:
        await self._run(self._complete_pending_turn, str(chat_id))

    def _complete_pending_turn(self, chat_id: str) -> None:
        self._conn.execute("DELETE FROM pending_turns WHERE chat_id = ?", (chat_id,))

    async def record_turn_failure(self, chat_id: str, error: str) -> int:
        """Record a failed attempt. A missing or already completed turn returns zero."""
        return await self._run(self._record_turn_failure, str(chat_id), error)

    def _record_turn_failure(self, chat_id: str, error: str) -> int:
        row = self._conn.execute(
            "UPDATE pending_turns SET attempt_count = attempt_count + 1, last_error = ?, updated_at = ? "
            "WHERE chat_id = ? RETURNING attempt_count",
            (error, _now(), chat_id),
        ).fetchone()
        return row[0] if row is not None else 0

    async def list_pending_turns(self, max_attempts: int = 5) -> list[dict[str, Any]]:
        return await self._run(self._list_pending_turns, max_attempts)

    def _list_pending_turns(self, max_attempts: int) -> list[dict[str, Any]]:
        return [
            dict(row) for row in self._conn.execute(
                "SELECT * FROM pending_turns WHERE attempt_count < ? ORDER BY updated_at, chat_id",
                (max_attempts,),
            )
        ]

    async def get_bot_depth(self, chat_id: int | str) -> int:
        return await self._run(self._get_bot_depth, str(chat_id))

    def _get_bot_depth(self, chat_id: str) -> int:
        row = self._conn.execute("SELECT bot_depth FROM chats WHERE chat_id = ?", (chat_id,)).fetchone()
        return row["bot_depth"] if row is not None else 0

    async def advance_bot_depth(self, chat_id: int | str, row_id: int, previous_depth: int) -> bool:
        return await self._run(self._advance_bot_depth, str(chat_id), row_id, previous_depth)

    def _advance_bot_depth(self, chat_id: str, row_id: int, previous_depth: int) -> bool:
        # A human may have reset the depth during triage, even if the numeric value was zero.
        cur = self._conn.execute(
            "UPDATE chats SET bot_depth = bot_depth + 1 WHERE chat_id = ? "
            "AND authorization_status = 'approved' AND bot_depth = ? "
            "AND NOT EXISTS (SELECT 1 FROM messages WHERE chat_id = ? AND id > ? AND role = 'user' AND is_bot = 0)",
            (chat_id, previous_depth, chat_id, row_id),
        )
        return cur.rowcount == 1

    async def has_recent_bot_duplicate(self, msg: StoredMessage, since: datetime) -> bool:
        return await self._run(self._has_recent_bot_duplicate, msg, since.isoformat())

    def _has_recent_bot_duplicate(self, msg: StoredMessage, since: str) -> bool:
        return self._conn.execute(
            "SELECT 1 FROM messages JOIN chats USING (chat_id) "
            "WHERE messages.chat_id = ? AND messages.id < ? AND sender_user_id = ? AND text = ? AND role = 'user' "
            "AND is_bot = 1 AND is_deleted = 0 AND authorization_status = 'approved' "
            "AND julianday(messages.created_at) > julianday(?) AND julianday(messages.created_at) <= julianday(?) LIMIT 1",
            (msg.chat_id, msg.id, msg.sender_user_id, msg.text, since, msg.created_at),
        ).fetchone() is not None
