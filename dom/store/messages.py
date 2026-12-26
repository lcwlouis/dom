"""Storing, editing and removing messages. Part of `Store` (dom/store/store.py)."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable

from dom.models import VISIBILITY_OWNER_PRIVATE, StoredMessage
from dom.store.store import (
    MESSAGE_REVISION,
    _ALL_ROWS,
    _MESSAGE_COLUMNS,
    ERA_SUSPECT,
    OWNER_EVENT_EFFECT,
    PENDING_ERA,
    TURN_EFFECT,
    _read_media_json,
    _row_to_message,
    _topic_key,
    _when,
    begin_eras,
    bot_numbered,
    forget_old_bot_cards,
    judge_eras,
    log,
)
from dom.store.store import (
    _now_here as _now,
)


RecordHook = Callable[[sqlite3.Connection, StoredMessage], None]  # see `MessagesMixin.record_new_message`


class MessagesMixin:
    # ---- messages ---------------------------------------------------------

    async def record_new_message(self, msg: StoredMessage, *, commit_with: RecordHook | None = None) -> int:
        """Store one message. `commit_with(conn, msg)` makes more writes in the same transaction (`marks_read`,
        `follow_up_sent`): what a delivered message settles can't disagree with its record after a restart."""
        return await self._run(self._record_new_message, msg, commit_with)

    def marks_read(self, chat_id: int | str, up_to_msg_id: int, thread_id: int | None = None) -> RecordHook:
        """For `commit_with`: the chat and topic are read through `up_to_msg_id`, as `mark_chat_read` does."""
        return lambda conn, _msg: self._advance_read(conn, str(chat_id), up_to_msg_id, thread_id, _now())

    def _record_new_message(self, msg: StoredMessage, commit_with: RecordHook | None = None) -> int:
        with self._tx() as conn:
            if msg.msg_id is not None:
                key = PENDING_ERA + msg.chat_id
                if conn.execute("SELECT 1 FROM kv WHERE key = ?", (key,)).fetchone() is not None:
                    # The first message from the bot this chat changed to: the rows saved so far are the old bot's.
                    begin_eras(conn, {msg.chat_id: (_ALL_ROWS, _now())}, _now())
                    conn.execute("DELETE FROM kv WHERE key = ?", (key,))
                existing = conn.execute(
                    "SELECT id FROM messages WHERE chat_id = ? AND msg_id = ?", (msg.chat_id, msg.msg_id)
                ).fetchone()
                if existing is not None:
                    if commit_with is not None:
                        commit_with(conn, msg)
                    return existing["id"]
            if not msg.is_command:
                self._ensure_chat(conn, msg.chat_id, msg.visibility_scope)
            row_id = self._insert_message(conn, msg)
            if msg.role == "user" and not msg.is_bot and not msg.is_command:
                conn.execute("UPDATE chats SET bot_depth = 0 WHERE chat_id = ?", (msg.chat_id,))
            if commit_with is not None:
                commit_with(conn, msg)
        self._append_transcript(
            msg.chat_id,
            "message_created",
            visibility_scope=msg.visibility_scope,
            sender_name=msg.sender_name,
            sender_handle=msg.sender_handle,
            sender_user_id=msg.sender_user_id,
            msg_id=msg.msg_id,
            reply_to_msg_id=msg.reply_to_msg_id,
            thread_id=msg.thread_id,
            role=msg.role,
            is_bot=msg.is_bot,
            text=msg.text,
            media_json=msg.media_json,
            message_created_at=msg.created_at,
            **({"origin": msg.origin} if msg.origin else {}),
        )
        return row_id

    async def promote_command_to_message(self, row_id: int, *, media_json: str | None = None) -> None:
        """Turn a pre-recorded command row into a normal authored message when its command no longer applies."""
        def update() -> None:
            with self._tx() as conn:
                row = conn.execute(
                    "SELECT chat_id, visibility_scope FROM messages WHERE id = ?", (row_id,),
                ).fetchone()
                if row is None:
                    return
                self._ensure_chat(conn, row["chat_id"], row["visibility_scope"])
                if media_json is not None:
                    conn.execute(
                        "UPDATE messages SET is_command = 0, authored = 1, media_json = ? WHERE id = ?",
                        (media_json, row_id),
                    )
                else:
                    conn.execute("UPDATE messages SET is_command = 0, authored = 1 WHERE id = ?", (row_id,))

        await self._run(update)

    def _insert_message(self, conn: sqlite3.Connection, msg: StoredMessage) -> int:
        cur = conn.execute(
            """
            INSERT INTO messages (
                chat_id, msg_id, reply_to_msg_id, thread_id, sender_user_id, sender_handle, sender_name,
                is_bot, role, visibility_scope, text, media_json, is_edited,
                original_seen_before_edit, previous_seen_text, is_deleted, created_at, updated_at, origin,
                authored, pac_seen, is_command, forwarded
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                msg.chat_id, msg.msg_id, msg.reply_to_msg_id, msg.thread_id, msg.sender_user_id,
                msg.sender_handle, msg.sender_name, int(msg.is_bot), msg.role,
                msg.visibility_scope, msg.text, msg.media_json, int(msg.is_edited),
                int(msg.original_seen_before_edit), msg.previous_seen_text,
                msg.created_at, msg.updated_at, msg.origin, int(msg.authored), self._pac_seen_at_insert(conn, msg),
                int(msg.is_command), int(msg.forwarded),
            ),
        )
        row_id = int(cur.lastrowid)
        if msg.pac_heard and msg.role == "assistant":
            conn.executemany(
                "INSERT OR IGNORE INTO pac_reply_heard (message_id, heard_id) VALUES (?, ?)",
                [(row_id, heard) for heard in dict.fromkeys(msg.pac_heard)],
            )
        return row_id

    @staticmethod
    def _pac_seen_at_insert(conn: sqlite3.Connection, msg: StoredMessage) -> int:
        """A recipient reply composed under status lines is stored at 1 with links to those heard rows, in the same
        transaction; if one of them was withdrawn by then it goes in at 2 (PAC §6.5)."""
        if not msg.pac_heard or msg.role != "assistant":
            return 0
        marks = ",".join("?" * len(msg.pac_heard))
        withdrawn = conn.execute(
            f"SELECT 1 FROM pac_heard WHERE id IN ({marks}) AND ended = 'withdrawn' LIMIT 1", tuple(msg.pac_heard),
        ).fetchone()
        return 2 if withdrawn is not None else 1

    async def record_t3(
        self, chat_id: int, tool: str, machine: str, target: str, summary: str, outcome: str, error: str,
    ) -> int:
        def insert() -> int:
            cursor = self._conn.execute(
                """INSERT INTO t3_audit (at, chat_id, tool, machine, target, summary, outcome, error)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (_now(), str(chat_id), tool, machine[:200], target[:200], summary, outcome, error[:200]),
            )
            return int(cursor.lastrowid)

        return await self._run(insert)

    async def finish_t3(self, audit_id: int, outcome: str, error: str) -> None:
        await self._run(self._conn.execute, "UPDATE t3_audit SET outcome = ?, error = ? WHERE id = ?",
                        (outcome, error[:200], audit_id))

    async def t3_history(self, chat_id: int) -> list[dict[str, Any]]:
        def select() -> list[dict[str, Any]]:
            rows = self._conn.execute(
                "SELECT * FROM t3_audit WHERE chat_id = ? ORDER BY id DESC LIMIT 15", (str(chat_id),),
            )
            return [dict(row) for row in rows]

        return await self._run(select)

    async def prune_t3(self) -> None:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=180)).isoformat()
        await self._run(self._conn.execute, "DELETE FROM t3_audit WHERE at < ?", (cutoff,))

    async def record_owner_event(self, text: str) -> None:
        """A one-line note in the owner's private DM history. An approved background write's outcome also settles
        its journal in the same commit."""
        if self.owner_id is None:
            raise ValueError("there is no owner to record an event for")
        settle = OWNER_EVENT_EFFECT.get()
        effect = settle[0] if settle is not None and text.startswith(settle[1]) else None
        await self.record_new_message(StoredMessage(
            chat_id=str(self.owner_id), role="event", visibility_scope=VISIBILITY_OWNER_PRIVATE,
            text=text, created_at=_now(),
        ), commit_with=self.effects_told([effect]) if effect is not None else None)
        if effect is not None:
            OWNER_EVENT_EFFECT.set(None)

    def _insert_owner_event(self, conn: sqlite3.Connection, text: str, created_at: str, *, origin: str | None = None) -> None:
        if self.owner_id is None:
            raise ValueError("there is no owner to record an event for")
        chat_id = str(self.owner_id)
        self._ensure_chat(conn, chat_id, VISIBILITY_OWNER_PRIVATE)
        self._insert_message(conn, StoredMessage(
            chat_id=chat_id, role="event", visibility_scope=VISIBILITY_OWNER_PRIVATE,
            text=text, created_at=created_at, origin=origin,
        ))

    def _append_owner_event_transcript(self, text: str, created_at: str) -> None:
        if self.owner_id is None:
            return
        self._append_event_transcript(str(self.owner_id), VISIBILITY_OWNER_PRIVATE, text, created_at)

    def _append_event_transcript(
        self, chat_id: str, visibility_scope: str, text: str, created_at: str, **thread: int | None,
    ) -> None:
        """The transcript line of an event row; `thread_id`, when passed (even as None), is written too."""
        self._append_transcript(
            chat_id, "message_created", visibility_scope=visibility_scope, sender_name="", sender_handle="",
            sender_user_id=None, msg_id=None, reply_to_msg_id=None, **thread, role="event", is_bot=False, text=text,
            media_json=None, message_created_at=created_at,
        )

    async def has_owner_event(self, text: str, created_at: str) -> bool:
        """Whether an exact owner event row was committed (used by deletion startup recovery)."""
        def exists() -> bool:
            if self.owner_id is None:
                return False
            return self._conn.execute(
                "SELECT 1 FROM messages WHERE chat_id = ? AND role = 'event' AND text = ? AND created_at = ? LIMIT 1",
                (str(self.owner_id), text, created_at),
            ).fetchone() is not None

        return await self._run(exists)

    async def commit_skill_delete(
        self, event_text: str, event_at: str, prepare: Callable[[], None], rollback: Callable[[], None],
    ) -> None:
        """Run `prepare` (re-check hash + move files under SKILL_LOCK) and record the owner event in one DB tx.
        Rolls back both DB and moved files if either step fails."""
        def commit() -> None:
            moved = False
            try:
                with self._tx() as conn:
                    prepare()
                    moved = True
                    self._insert_owner_event(conn, event_text, event_at)
            except BaseException:
                if moved:
                    rollback()
                raise
            self._append_owner_event_transcript(event_text, event_at)

        await self._run(commit)

    async def record_chat_event(
        self, chat_id: int | str, text: str, *, thread_id: int | None = None, commit_with: RecordHook | None = None,
    ) -> int:
        """A one-line note for Dom in one chat's history (no msg_id, never unread). Only the main model sees it.
        `commit_with` as in `record_new_message`. Returns its row id."""
        return await self.record_new_message(StoredMessage(
            chat_id=str(chat_id), role="event", visibility_scope=self.visibility_for(chat_id), text=text,
            thread_id=thread_id, created_at=_now(),
        ), commit_with=commit_with)

    async def record_chat_event_limited(
        self, chat_id: int | str, category: str, text: str, *, thread_id: int | None = None,
        interval: timedelta = timedelta(minutes=30), now: datetime | None = None,
    ) -> bool:
        """Record the existing chat-event note at most once per category and interval, including across restarts."""
        stamp = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        return await self._run(
            self._record_chat_event_limited, str(chat_id), category, text, thread_id, interval, stamp,
        )

    def _record_chat_event_limited(
        self, chat_id: str, category: str, text: str, thread_id: int | None,
        interval: timedelta, now: datetime,
    ) -> bool:
        key = f"chat-event:{chat_id}:{thread_id or 0}:{category[:100]}"
        created_at = now.isoformat()
        with self._tx() as conn:
            row = conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
            if row is not None:
                try:
                    if now - datetime.fromisoformat(row["value"]) < interval:
                        return False
                except (TypeError, ValueError):
                    pass
            self._ensure_chat(conn, chat_id, self.visibility_for(chat_id))
            self._insert_message(conn, StoredMessage(
                chat_id=chat_id, role="event", visibility_scope=self.visibility_for(chat_id), text=text,
                thread_id=thread_id, created_at=created_at,
            ))
            self._write_kv(conn, {key: created_at})
        self._append_event_transcript(chat_id, self.visibility_for(chat_id), text, created_at, thread_id=thread_id)
        return True

    async def record_owner_event_once(self, key: str, text: str, *, origin: str | None = None) -> bool:
        """Atomically record one owner event for an external outcome that may be reported again after restart."""
        if self.owner_id is None:
            raise ValueError("there is no owner to record an event for")
        return await self._run(self._record_owner_event_once, key, text, _now(), origin)

    def _record_owner_event_once(self, key: str, text: str, created_at: str, origin: str | None) -> bool:
        marker = f"owner-event-once:{key[:160]}"
        with self._tx() as conn:
            if conn.execute("SELECT 1 FROM kv WHERE key = ?", (marker,)).fetchone() is not None:
                return False
            self._insert_owner_event(conn, text, created_at, origin=origin)
            self._write_kv(conn, {marker: created_at})
        self._append_owner_event_transcript(text, created_at)
        return True

    async def has_message(self, chat_id: int | str, msg_id: int) -> bool:
        return await self._run(self._has_message, str(chat_id), msg_id)

    async def get_message(self, chat_id: int | str, msg_id: int) -> StoredMessage | None:
        row = await self._run(self._get_message, str(chat_id), msg_id)
        return _row_to_message(row) if row is not None else None

    def _has_message(self, chat_id: str, msg_id: int) -> bool:
        return self._conn.execute(
            "SELECT 1 FROM messages WHERE chat_id = ? AND msg_id = ? AND is_command = 0",
            (chat_id, msg_id),
        ).fetchone() is not None

    async def holds_media(
        self, chat_id: int | str, msg_id: int, media: dict[str, Any], *, undescribed: bool = False,
    ) -> bool:
        """Whether a message still holds this very attachment (and, with `undescribed`, no description of it yet), so
        work on it is worth starting: see `_still_holds`."""
        def read() -> bool:
            row = self._get_message(str(chat_id), msg_id)
            current = _read_media_json(row["media_json"]) if row is not None else {}
            return self._still_holds(str(chat_id), current, media) and not (
                undescribed and current.get("description") is not None
            )

        return await self._run(read)

    def _still_holds(self, chat_id: str, current: dict[str, Any], media: dict[str, Any]) -> bool:
        """Whether `current`, a live message's stored media, is the file `media` names. Not once an edit replaced it
        (another file_id), the message was deleted (nothing is stored) or its group became a supergroup, whose old
        messages are history nothing changes any more."""
        return bool(current) and current.get("file_id") == media.get("file_id") and self._conn.execute(
            "SELECT 1 FROM chat_migrations WHERE old_chat_id = ?", (chat_id,),
        ).fetchone() is None

    async def set_media_description(
        self, chat_id: int | str, msg_id: int, description: str | None, *, media: dict[str, Any] | None = None,
    ) -> None:
        """Record what a message's attachment shows. `media` is the attachment it was made from: a description can
        take a while, and one for a file the message no longer holds, or that has been described since, is dropped."""
        await self._run(self._set_media_description, str(chat_id), msg_id, description, media)

    def _set_media_description(
        self, chat_id: str, msg_id: int, description: str | None, made_from: dict[str, Any] | None = None,
    ) -> None:
        with self._tx() as conn:
            row = self._get_message(chat_id, msg_id)
            media = _read_media_json(row["media_json"]) if row is not None else {}
            if not media or ("description" in media and media["description"] == description):
                return
            if made_from is not None and (
                media.get("description") is not None or not self._still_holds(chat_id, media, made_from)
            ):
                return
            media["description"] = description
            conn.execute(
                "UPDATE messages SET media_json = ?, updated_at = ? WHERE id = ?",
                (json.dumps(media, ensure_ascii=False), _now(), row["id"]),
            )
        self._append_transcript(
            chat_id, "media_described", msg_id=msg_id,
            description=description, visibility_scope=row["visibility_scope"],
        )

    async def update_media(
        self, chat_id: int | str, msg_id: int, updates: dict[str, Any], *, remove: tuple[str, ...] = (),
        media: dict[str, Any] | None = None, expected: dict[str, Any] | None = None,
    ) -> bool:
        """Merge `updates` into a message's media_json and drop the keys in `remove`. False when it has no media, or
        when `media` (the attachment the updates were made from) has changed, or a field in `expected` no longer matches."""
        return await self._run(self._update_media, str(chat_id), msg_id, updates, remove, media, expected)

    def _update_media(
        self, chat_id: str, msg_id: int, updates: dict[str, Any], remove: tuple[str, ...],
        made_from: dict[str, Any] | None = None, expected: dict[str, Any] | None = None,
    ) -> bool:
        with self._tx() as conn:
            row = self._get_message(chat_id, msg_id)
            media = _read_media_json(row["media_json"]) if row is not None else {}
            if not media or (made_from is not None and not self._still_holds(chat_id, media, made_from)):
                return False
            if expected and any(media.get(key) != value for key, value in expected.items()):
                return False
            for key in remove:
                media.pop(key, None)
            media.update(updates)
            conn.execute(
                "UPDATE messages SET media_json = ?, updated_at = ? WHERE id = ?",
                (json.dumps(media, ensure_ascii=False), _now(), row["id"]),
            )
        return True

    async def media_library(
        self, *, chat_id: int | str | None = None, limit: int = 50, before: tuple[str, int] | None = None,
    ) -> list[dict[str, Any]]:
        """Dom's own sent photos, voice notes and video notes that Dom has a file or a Telegram file_id for, newest
        first, as {id, chat_id, msg_id, created_at, media}."""
        return await self._run(self._media_library, None if chat_id is None else str(chat_id), limit, before)

    def _media_library(self, chat_id: str | None, limit: int, before: tuple[str, int] | None) -> list[dict[str, Any]]:
        where = [  # media whose status was withdrawn is hidden here too, as its file is (PAC §6.5)
            "media_json IS NOT NULL", "role = 'assistant'", "is_deleted = 0", "pac_seen < 2", "json_valid(media_json)",
            "(json_extract(media_json, '$.file') IS NOT NULL OR json_extract(media_json, '$.file_id') IS NOT NULL)",
        ]
        args: list[Any] = []
        if chat_id is not None:
            where.append("chat_id = ?")
            args.append(chat_id)
        if before is not None:
            where.append("(created_at, id) < (?, ?)")
            args += list(before)
        rows = self._conn.execute(
            f"SELECT id, chat_id, msg_id, created_at, media_json FROM messages WHERE {' AND '.join(where)} "
            "ORDER BY created_at DESC, id DESC LIMIT ?", (*args, limit),
        ).fetchall()
        return [
            {"id": row["id"], "chat_id": row["chat_id"], "msg_id": row["msg_id"], "created_at": row["created_at"],
             "media": _read_media_json(row["media_json"])}
            for row in rows
        ]

    async def kept_media(
        self, *, chat_id: int | str | None = None, oldest_first: bool = False,
    ) -> list[dict[str, Any]]:
        """Messages whose file (a generated one, or the frame strips of a clip someone sent) is still on disk, as
        {chat_id, msg_id, created_at, media}."""
        return await self._run(self._kept_media, None if chat_id is None else str(chat_id), oldest_first)

    def _kept_media(self, chat_id: str | None, oldest_first: bool) -> list[dict[str, Any]]:
        where = [
            "media_json IS NOT NULL", "json_valid(media_json)",
            "(json_extract(media_json, '$.file') IS NOT NULL OR json_extract(media_json, '$.strips') IS NOT NULL)",
        ]
        args: list[Any] = []
        if chat_id is not None:
            where.append("chat_id = ?")
            args.append(chat_id)
        order = "ASC" if oldest_first else "DESC"
        rows = self._conn.execute(
            f"SELECT id, chat_id, msg_id, created_at, media_json FROM messages WHERE {' AND '.join(where)} "
            f"ORDER BY created_at {order}, id {order}",
            args,
        ).fetchall()
        return [
            {"id": row["id"], "chat_id": row["chat_id"], "msg_id": row["msg_id"], "created_at": row["created_at"],
             "media": _read_media_json(row["media_json"])}
            for row in rows
        ]

    async def record_message_edit(
        self,
        chat_id: str,
        msg_id: int,
        new_text: str,
        dom_was_online_and_read: bool | None = None,
        media: dict[str, Any] | None = None,
    ) -> StoredMessage | None:
        """Record an edit. `media` is the edited message's attachment: a different file replaces the stored one, and its
        description is cleared for the new file to be described."""
        return await self._run(self._record_message_edit, str(chat_id), msg_id, new_text, dom_was_online_and_read, media)

    def _record_message_edit(
        self, chat_id: str, msg_id: int, new_text: str, dom_was_online_and_read: bool | None,
        media: dict[str, Any] | None = None,
    ) -> StoredMessage | None:
        with self._tx() as conn:
            row = self._get_message(chat_id, msg_id)
            if row is None:
                return None
            media_json = row["media_json"]
            if media is not None and (_read_media_json(media_json) or {}).get("file_id") != media.get("file_id"):
                media_json = json.dumps({"description": None, **media}, ensure_ascii=False)
            if row["text"] == new_text and media_json == row["media_json"]:
                return _row_to_message(row)  # e.g. reaction/entity-only edit events: nothing changed

            chat = conn.execute(
                "SELECT is_offline, is_sleeping, last_read_msg_id FROM chats WHERE chat_id = ?", (chat_id,)
            ).fetchone()
            dom_saw_original = dom_was_online_and_read is True
            if chat is not None:
                topic_last_read = self._topic_last_read(conn, chat_id, row["thread_id"])
                dom_saw_original = (
                    dom_saw_original
                    or (
                        dom_was_online_and_read is None and not chat["is_offline"] and not chat["is_sleeping"]
                    )
                    or (topic_last_read is not None and msg_id <= topic_last_read)
                )

            seen_before = bool(row["original_seen_before_edit"])
            previous = row["previous_seen_text"]
            if dom_saw_original:
                seen_before, previous = True, row["text"]
            # else: Dom hasn't read it. Keep any earlier "seen" record (he did read an older
            # version); a first-time offline edit stays seen=0 / previous=None.

            conn.execute(
                """
                UPDATE messages
                SET text = ?, media_json = ?, is_edited = 1, original_seen_before_edit = ?, previous_seen_text = ?,
                    updated_at = ?
                WHERE id = ? AND is_deleted = 0
                """,
                (new_text, media_json, int(seen_before), previous, _now(), row["id"]),
            )
            # Only an owner's own DM can supply the request stamp for an approval.
            if self._is_owner_chat(chat_id) and row["role"] == "user" and row["sender_user_id"] == self.owner_id:
                conn.execute(
                    "INSERT INTO kv (key, value, updated_at) VALUES (?, '1', ?) ON CONFLICT(key) DO UPDATE SET "
                    "value = CAST(value AS INTEGER) + 1, updated_at = excluded.updated_at",
                    (f"{MESSAGE_REVISION}{row['id']}", _now()),
                )
            self.drop_knowledge_messages(conn, "id = ?", (row["id"],), redo=True)
            updated = conn.execute(
                f"SELECT {_MESSAGE_COLUMNS} FROM messages WHERE id = ?", (row["id"],)
            ).fetchone()
        self._append_transcript(
            chat_id,
            "message_edited",
            msg_id=msg_id,
            old_text=row["text"],
            new_text=new_text,
            original_seen_before_edit=seen_before,
        )
        return _row_to_message(updated)

    async def record_message_delete(self, chat_id: str, msg_ids: list[int]) -> int:
        return await self._run(self._record_message_delete, str(chat_id), list(msg_ids))

    def _record_message_delete(self, chat_id: str, msg_ids: list[int]) -> int:
        if not msg_ids:
            return 0
        marks = ",".join("?" * len(msg_ids))
        with self._tx() as conn:
            hit = [
                r[0]
                for r in conn.execute(
                    f"SELECT DISTINCT msg_id FROM messages WHERE chat_id = ? AND is_deleted = 0 AND msg_id IN ({marks})",
                    (chat_id, *msg_ids),
                )
            ]
            if not hit:
                return 0
            now = _now()
            hit_marks = ",".join("?" * len(hit))
            self.drop_knowledge_messages(
                conn, f"chat_id = ? AND is_deleted = 0 AND msg_id IN ({hit_marks})", (chat_id, *hit),
            )
            cur = conn.execute(
                f"UPDATE messages SET is_deleted = 1, deleted_at = ?, updated_at = ? "
                f"WHERE chat_id = ? AND is_deleted = 0 AND msg_id IN ({hit_marks})",
                (now, now, chat_id, *hit),
            )
            count = cur.rowcount
        self._append_transcript(chat_id, "message_deleted", msg_ids=sorted(hit), deleted_at=now)
        return count

    def _seed_topic_reads(self, conn: sqlite3.Connection, chat_id: str, now: str) -> None:
        if conn.execute("SELECT 1 FROM chat_topic_reads WHERE chat_id = ? LIMIT 1", (chat_id,)).fetchone() is not None:
            return
        row = conn.execute("SELECT last_read_msg_id FROM chats WHERE chat_id = ?", (chat_id,)).fetchone()
        if row is None or row["last_read_msg_id"] is None:
            return
        last_read = row["last_read_msg_id"]
        conn.execute(
            "INSERT OR IGNORE INTO chat_topic_reads (chat_id, thread_id, last_read_msg_id, updated_at) "
            "VALUES (?, 0, ?, ?)",
            (chat_id, last_read, now),
        )
        conn.execute(
            "INSERT OR IGNORE INTO chat_topic_reads (chat_id, thread_id, last_read_msg_id, updated_at) "
            "SELECT DISTINCT chat_id, thread_id, ?, ? FROM messages WHERE chat_id = ? AND thread_id IS NOT NULL",
            (last_read, now, chat_id),
        )

    def _topic_last_read(self, conn: sqlite3.Connection, chat_id: str, thread_id: int | None) -> int | None:
        if conn.execute("SELECT 1 FROM chat_topic_reads WHERE chat_id = ? LIMIT 1", (chat_id,)).fetchone() is not None:
            row = conn.execute(
                "SELECT last_read_msg_id FROM chat_topic_reads WHERE chat_id = ? AND thread_id = ?",
                (chat_id, _topic_key(thread_id)),
            ).fetchone()
            return row[0] if row is not None else 0
        row = conn.execute("SELECT last_read_msg_id FROM chats WHERE chat_id = ?", (chat_id,)).fetchone()
        return row[0] if row is not None else None

    # ---- replies on their way (pending_sends; see dom.dispatch._reconcile_sends) -------------------------------

    async def begin_send(
        self, chat_id: int | str, thread_id: int | None, trigger_msg_id: int, reply_json: str, *, at: datetime,
    ) -> dict[str, Any] | None:
        """Note a reply about to go to Telegram, before its first send. One per chat and topic: a dispatch settles the
        one before (`Dispatch._reconcile_sends`) before it answers anything, so one still there is returned as it was
        replaced, for the owner to hear about rather than lose silently."""
        return await self._run(self._begin_send, str(chat_id), _topic_key(thread_id), trigger_msg_id, reply_json, at)

    def _begin_send(
        self, chat_id: str, topic: int, trigger_msg_id: int, reply_json: str, at: datetime,
    ) -> dict[str, Any] | None:
        with self._tx() as conn:
            old = conn.execute(
                "SELECT * FROM pending_sends WHERE chat_id = ? AND topic = ?", (chat_id, topic),
            ).fetchone()
            conn.execute(
                "INSERT OR REPLACE INTO pending_sends (chat_id, topic, trigger_msg_id, reply_json, started_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (chat_id, topic, trigger_msg_id, reply_json, at.isoformat()),
            )
        return None if old is None else {**dict(old), "thread_id": old["topic"] or None}

    async def mark_resent(self, chat_id: int | str, thread_id: int | None, resent: bool = True) -> None:
        """The pending reply's unsent rest is being sent again: if that is cut off too, it is given up on. Unmarked
        when the resend certainly never reached Telegram, so a short outage doesn't use it up."""
        await self._run(lambda: self._conn.execute(
            "UPDATE pending_sends SET resent = ? WHERE chat_id = ? AND topic = ?",
            (int(resent), str(chat_id), _topic_key(thread_id)),
        ))

    async def hold_send(self, chat_id: int | str, thread_id: int | None, until: datetime) -> None:
        """The pending reply waits until `until` (Dom's wake), and its resend cutoff counts from then."""
        await self._run(lambda: self._conn.execute(
            "UPDATE pending_sends SET held_until = ? WHERE chat_id = ? AND topic = ?",
            (until.isoformat(), str(chat_id), _topic_key(thread_id)),
        ))

    def send_progress(self, chat_id: int | str, thread_id: int | None) -> RecordHook:
        """For `commit_with`: one more message of the pending reply is confirmed, in the transaction recording it."""
        key = (str(chat_id), _topic_key(thread_id))

        def advance(conn: sqlite3.Connection, msg: StoredMessage) -> None:
            kind = json.loads(msg.media_json).get("kind") if msg.media_json else None
            column = {"sticker": "sticker_sent = 1", "gif": "gif_sent = 1"}.get(kind, "sent = sent + 1")
            conn.execute(f"UPDATE pending_sends SET {column} WHERE chat_id = ? AND topic = ?", key)

        return advance

    async def pending_sends(self, chat_id: int | str) -> list[dict[str, Any]]:
        """The chat's replies whose send never settled: `thread_id` (None for General), `trigger_msg_id`,
        `reply_json`, `sent`, `sticker_sent`, `gif_sent`, `resent`, `started_at` and `held_until`."""
        rows = await self._run(lambda: self._conn.execute(
            "SELECT * FROM pending_sends WHERE chat_id = ? ORDER BY topic", (str(chat_id),),
        ).fetchall())
        return [{**dict(row), "thread_id": row["topic"] or None} for row in rows]

    async def end_send(
        self, chat_id: int | str, thread_id: int | None, *, read_through: int | None = None,
        told_through: int | None = None,
    ) -> None:
        """The reply's send settled: forget it, and with `read_through`, mark the topic read through that message in
        the same transaction (a reply settled after a cut-off still answered its messages). With `told_through`, every
        word of it went out, so the confirmed changes its turn made (`turn_effects`, for messages through that one) are
        told, and forgotten in that transaction too."""
        await self._run(self._end_send, str(chat_id), thread_id, read_through, told_through)

    def _end_send(
        self, chat_id: str, thread_id: int | None, read_through: int | None, told_through: int | None = None,
    ) -> None:
        with self._tx() as conn:
            conn.execute("DELETE FROM pending_sends WHERE chat_id = ? AND topic = ?", (chat_id, _topic_key(thread_id)))
            if read_through is not None:
                self._advance_read(conn, chat_id, read_through, thread_id, _now())
            if told_through is not None:
                self._forget_effects(conn, chat_id, thread_id, told_through)

    # ---- confirmed changes on their way to a reply (turn_effects; see dom.turn_effects) ------------------------------

    async def begin_effect(
        self, chat_id: int | str, thread_id: int | None, trigger_msg_id: int, tool: str, action: str, arguments: str,
        before: dict[str, Any], *, at: datetime,
    ) -> int:
        """Note a confirmed change a turn's tool is about to make, with what its object looked like just before."""
        return await self._run(lambda: self._conn.execute(
            "INSERT INTO turn_effects (chat_id, topic, trigger_msg_id, tool, action, arguments, before_json, started_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (str(chat_id), _topic_key(thread_id), trigger_msg_id, tool, action, arguments,
             json.dumps(before, ensure_ascii=False), at.isoformat()),
        ).lastrowid)

    async def checkpoint_effect(self, tool: str, snapshot: dict[str, Any]) -> None:
        """Record the write boundary or its answer for a tool whose data lives outside SQLite."""
        effect = TURN_EFFECT.get()
        if effect is not None:
            await self._run(self._conn.execute,
                            "UPDATE turn_effects SET object_json = ? WHERE id = ? AND tool = ?",
                            (json.dumps(snapshot, ensure_ascii=False), effect, tool))

    async def finish_effect(self, effect_id: int, result: str, *, at: datetime) -> None:
        """The tool answered: its result, done or refused, is what the change came to."""
        await self._run(lambda: self._conn.execute(
            "UPDATE turn_effects SET result = ?, finished_at = ? WHERE id = ?", (result, at.isoformat(), effect_id),
        ))

    async def turn_effects(self, chat_id: int | str) -> list[dict[str, Any]]:
        """The chat's changes whose turn never settled, oldest first, with `thread_id` (None for General) and `before`."""
        rows = await self._run(lambda: self._conn.execute(
            "SELECT * FROM turn_effects WHERE chat_id = ? ORDER BY id", (str(chat_id),),
        ).fetchall())
        return [{**dict(row), "thread_id": row["topic"] or None, "before": json.loads(row["before_json"]),
                 "object": json.loads(row["object_json"]) if row["object_json"] else None}
                for row in rows]

    async def try_telling_effects(self, ids: Iterable[int], *, step: int = 1) -> int:
        """One more message is about to tell these changes (`step` -1: that try never left, so it doesn't count): how
        many tries that makes (the most of any of them)."""
        ids = [(effect_id,) for effect_id in ids]

        def count() -> int:
            with self._tx() as conn:
                conn.executemany("UPDATE turn_effects SET tell_attempts = MAX(0, tell_attempts + ?) WHERE id = ?",
                                 [(step, effect_id) for (effect_id,) in ids])
                marks = ",".join("?" * len(ids))
                return conn.execute(
                    f"SELECT COALESCE(MAX(tell_attempts), 0) FROM turn_effects WHERE id IN ({marks})",
                    [effect_id for (effect_id,) in ids],
                ).fetchone()[0]

        return await self._run(count)

    async def give_up_effects(
        self, chat_id: int | str, thread_id: int | None, ids: Iterable[int], read_through: int, event: str,
        *, clear_send: bool = False,
    ) -> None:
        """Changes that can't be told in the chat (its message keeps failing, or they are too old to be news): the owner
        hears them among his events, the messages that asked for them are read, and they are forgotten, in one
        transaction, so the chat is never held up and a restart neither tells nor makes them again. With `clear_send`,
        any pending send row in the same topic is removed in that same transaction."""
        ids = [(effect_id,) for effect_id in ids]

        def give_up() -> None:
            at = _now()
            with self._tx() as conn:
                conn.executemany("DELETE FROM turn_effects WHERE id = ?", ids)
                if clear_send:
                    conn.execute(
                        "DELETE FROM pending_sends WHERE chat_id = ? AND topic = ?",
                        (str(chat_id), _topic_key(thread_id)),
                    )
                self._advance_read(conn, str(chat_id), read_through, thread_id, at)
                self._insert_owner_event(conn, event, at)
            self._append_owner_event_transcript(event, at)

        await self._run(give_up)

    async def forget_effects(self, chat_id: int | str, thread_id: int | None, through: int | None = None) -> None:
        """The turn settled without a reply to finish (it said nothing, or what it said all went out): its changes need
        no telling. `through` keeps a newer message's changes."""
        await self._run(lambda: self._forget_effects(self._conn, str(chat_id), thread_id, through))

    @staticmethod
    def _forget_effects(conn: sqlite3.Connection, chat_id: str, thread_id: int | None, through: int | None) -> None:
        conn.execute(
            "DELETE FROM turn_effects WHERE chat_id = ? AND topic = ? AND trigger_msg_id != 0 "
            "AND (? IS NULL OR trigger_msg_id <= ?)",
            (chat_id, _topic_key(thread_id), through, through),
        )

    async def drop_effects(self, ids: Iterable[int]) -> None:
        """Changes that came to nothing (the tool refused, or never got to make them): nothing to tell, and the turn
        that asked for them is answered again as usual."""
        ids = [(effect_id,) for effect_id in ids]
        await self._run(lambda: self._conn.executemany("DELETE FROM turn_effects WHERE id = ?", ids))

    def effects_told(self, ids: Iterable[int]) -> RecordHook:
        """For `commit_with`: the message telling (or asking) the owner about cut-off changes is recorded, and in that
        same transaction they are forgotten, so a restart neither tells nor makes them again."""
        ids = [(effect_id,) for effect_id in ids]

        def forget(conn: sqlite3.Connection, _msg: StoredMessage) -> None:
            conn.executemany("DELETE FROM turn_effects WHERE id = ?", ids)

        return forget

    async def mark_chat_read(
        self, chat_id: int | str, up_to_msg_id: int, *, thread_id: int | None = None,
    ) -> None:
        await self._run(self._mark_chat_read, str(chat_id), up_to_msg_id, thread_id)

    def _mark_chat_read(self, chat_id: str, up_to_msg_id: int, thread_id: int | None = None) -> None:
        with self._tx() as conn:
            self._advance_read(conn, chat_id, up_to_msg_id, thread_id, _now())

    def _advance_read(
        self, conn: sqlite3.Connection, chat_id: str, up_to_msg_id: int, thread_id: int | None, now: str,
    ) -> None:
        topic = _topic_key(thread_id)
        self._ensure_chat(conn, chat_id)
        self._seed_topic_reads(conn, chat_id, now)
        conn.execute(
            "INSERT INTO chat_topic_reads (chat_id, thread_id, last_read_msg_id, catch_up_pending, updated_at) "
            "VALUES (?, ?, ?, 0, ?) "
            "ON CONFLICT(chat_id, thread_id) DO UPDATE SET "
            "last_read_msg_id = MAX(chat_topic_reads.last_read_msg_id, excluded.last_read_msg_id), "
            # Only a cursor that moves ends a pending catch-up: a late record for an older turn (its studio media,
            # say) re-marks what is already read and must not turn a newer backlog into a fresh online message.
            "catch_up_pending = CASE WHEN excluded.last_read_msg_id > chat_topic_reads.last_read_msg_id "
            "THEN 0 ELSE chat_topic_reads.catch_up_pending END, updated_at = excluded.updated_at",
            (chat_id, topic, up_to_msg_id, now),
        )
        conn.execute(
            "UPDATE chats SET last_read_msg_id = MAX(COALESCE(last_read_msg_id, 0), ?), updated_at = ? "
            "WHERE chat_id = ?",
            (up_to_msg_id, now, chat_id),
        )

    async def adopt_bot(self, bot_id: int) -> int:
        """Remember which bot this database talks to and handle a bot change; returns how many chats were set aside now.

        A new bot token restarts Telegram's message ids in every private chat and basic group (a supergroup keeps one
        numbering for every bot, so it is never moved). The old rows would meet the new ones in the
        (chat_id, msg_id) index, which would drop a new message numbered like an old one, and read markers and the
        memory cursor, which only move up, would sit above every new id. So the old bot's rows move to negative ids
        (see `begin_eras`), but only for a real change:

        - the stored bot id differs: every chat the bot numbers with rows is marked, and each moves when its first message from the new
          bot arrives (nothing has yet; the old rows stay readable until then). The old bot's cards and requests
          expire now, since their ids may already name a new message;
        - none is stored yet (an instance that switched before this existed): chats whose history clearly shows a
          switch (see `judge_eras`) move now, and the id is stored. A chat that only looks switched, with too little
          to prove it, is kept as a suspect and looked at again at every start until it is proven or ends. Once one
          chat proves the change, a suspect whose run fits the new bot's counter is taken as switched too, and every
          other chat holding an id above that counter is marked like a recorded change (see `_old_bot_only`);
        - the same id: only those suspects are looked at again. A late edit or an odd message with a lower id never
          moves anything.

        The change is noted in the owner's DM history."""
        return await self._run(self._adopt_bot, bot_id, _now())

    @staticmethod
    def _new_bot_ceiling(conn: sqlite3.Connection, found: dict[str, tuple[int, str]], suspects: Iterable[str]) -> int:
        """The highest message id the new bot has reached: private chats and basic groups share the bot's one counter,
        and every row made since the first proven new-bot row (`found`) is the new bot's, since the old one no longer
        receives anything. A chat begun with the new bot earlier and quiet since holds only lower ids. The suspects are
        left out: their own late rows are what the ceiling is there to judge."""
        began = min((when for _, at in found.values() if (when := _when(at)) is not None), default=None)
        if began is None:
            return 0
        rows = conn.execute(
            "SELECT chat_id, msg_id, created_at FROM messages WHERE msg_id > 0 AND created_at >= ?",
            (began.date().isoformat(),),
        )
        left_out = set(suspects)
        return max((msg_id for chat_id, msg_id, at in rows
                    if chat_id not in left_out and bot_numbered(chat_id) and (when := _when(at)) is not None
                    and when >= began), default=0)

    @staticmethod
    def _old_bot_only(conn: sqlite3.Connection, ceiling: int, skip: Iterable[str]) -> list[str]:
        """Once history proves the bot changed, the other chats it numbers that hold an id above anything the new bot
        has reached (`ceiling`), so they hold the old bot's rows, and nothing set aside yet: like a recorded change,
        each moves when the new bot first writes there. A chat whose ids are all under the ceiling may have begun with
        the new bot, and its old ids, if any, sit below every id the new bot will use from now on, so nothing collides."""
        skipped = set(skip)
        return [
            chat_id for chat_id, top, moved in conn.execute(
                "SELECT chat_id, MAX(msg_id), SUM(msg_id < 0) FROM messages GROUP BY chat_id"
            )
            if chat_id not in skipped and bot_numbered(chat_id) and not moved and top is not None and top > ceiling
        ]

    def _adopt_bot(self, bot_id: int, now: str) -> int:
        event, repaired, still_open = None, [], []
        with self._tx() as conn:
            row = conn.execute("SELECT value FROM kv WHERE key = 'bot_id'").fetchone()
            owner = str(self.owner_id) if self.owner_id is not None else None
            suspects = self._era_suspects(conn)
            if row is not None and row[0] != str(bot_id):
                self._clear_era_suspects(conn, suspects)  # every chat is marked below, whatever was suspected
                chats = [r[0] for r in conn.execute("SELECT DISTINCT chat_id FROM messages WHERE msg_id > 0") if bot_numbered(r[0])]
                self._write_kv(conn, {PENDING_ERA + chat_id: now for chat_id in chats})
                forget_old_bot_cards(conn, [*chats, *([owner] if owner and owner not in chats else [])], now, owner)
                repaired = chats
                if chats:
                    event = (
                        f"Dom's Telegram bot changed; the old bot's messages in {len(chats)} chat{'s' if len(chats) != 1 else ''} "
                        "are set aside, and each chat's read markers and memory cursor reset, when the new bot first writes there."
                    )
            elif row is None or suspects:
                found, still_open = judge_eras(conn, None if row is None else set(suspects))
                ceiling = self._new_bot_ceiling(conn, found, still_open) if found else 0
                if found and still_open:  # the change is proven: a chat that only looked switched did switch
                    found.update(judge_eras(conn, set(still_open), proven=True, ceiling=ceiling)[0])
                    still_open = [chat_id for chat_id in still_open if chat_id not in found]
                waiting = self._old_bot_only(conn, ceiling, [*found, *still_open]) if found else []
                repaired = begin_eras(conn, found, now)
                forget_old_bot_cards(conn, [*repaired, *waiting], now, owner)
                self._write_kv(conn, {PENDING_ERA + chat_id: now for chat_id in waiting})
                self._clear_era_suspects(conn, suspects)
                self._write_kv(conn, {ERA_SUSPECT + chat_id: now for chat_id in still_open})
                if repaired:
                    event = "Dom's Telegram bot had changed without his noticing; set aside the old bot's messages in " + (
                        ", ".join(self._chat_label(conn, chat_id) for chat_id in repaired)
                    ) + " and reset their read markers and memory cursors for the new bot." + (
                        f" {len(waiting)} other chat{'s' if len(waiting) != 1 else ''} the new bot has not written in yet "
                        "will be set aside the same way when it first does." if waiting else ""
                    )
            else:
                return 0
            self._write_kv(conn, {"bot_id": str(bot_id)})
            if event is not None and self.owner_id is not None:
                self._insert_owner_event(conn, event, now)
            else:
                event = None
        for chat_id in still_open:
            log.warning(
                "chat %s may have switched bots, but there are not yet enough new messages to be sure; "
                "its old message numbers stay as they are and are checked again at the next start", chat_id,
            )
        if event is not None:
            self._append_owner_event_transcript(event, now)
        return len(repaired)

    @staticmethod
    def _era_suspects(conn: sqlite3.Connection) -> list[str]:
        return [key[len(ERA_SUSPECT):] for (key,) in conn.execute(
            "SELECT key FROM kv WHERE key GLOB ? ORDER BY key", (ERA_SUSPECT + "*",),
        )]

    @staticmethod
    def _clear_era_suspects(conn: sqlite3.Connection, chats: Iterable[str]) -> None:
        conn.executemany("DELETE FROM kv WHERE key = ?", [(ERA_SUSPECT + chat_id,) for chat_id in chats])

    async def open_era_suspects(self) -> list[str]:
        """Chats that look as if the bot changed under them but have too little new history to prove it yet."""
        return await self._run(lambda: self._era_suspects(self._conn))

    @staticmethod
    def _chat_label(conn: sqlite3.Connection, chat_id: str) -> str:
        row = conn.execute("SELECT title FROM chats WHERE chat_id = ?", (chat_id,)).fetchone()
        return (row[0] if row is not None and row[0] else "") or f"chat {chat_id}"

    async def set_catch_up_pending(
        self, chat_id: int | str, thread_id: int | None, pending: bool,
    ) -> None:
        await self._run(self._set_catch_up_pending, str(chat_id), thread_id, pending)

    def _set_catch_up_pending(self, chat_id: str, thread_id: int | None, pending: bool) -> None:
        now = _now()
        topic = _topic_key(thread_id)
        with self._tx() as conn:
            self._ensure_chat(conn, chat_id)
            if pending:
                self._seed_topic_reads(conn, chat_id, now)
                conn.execute(
                    "INSERT INTO chat_topic_reads (chat_id, thread_id, last_read_msg_id, catch_up_pending, updated_at) "
                    "VALUES (?, ?, 0, 1, ?) "
                    "ON CONFLICT(chat_id, thread_id) DO UPDATE SET catch_up_pending = 1, updated_at = excluded.updated_at",
                    (chat_id, topic, now),
                )
            else:
                conn.execute(
                    "UPDATE chat_topic_reads SET catch_up_pending = 0, updated_at = ? "
                    "WHERE chat_id = ? AND thread_id = ?",
                    (now, chat_id, topic),
                )

    async def clear_chat_catch_up_pending(self, chat_id: int | str) -> None:
        await self._run(self._clear_chat_catch_up_pending, str(chat_id))

    def _clear_chat_catch_up_pending(self, chat_id: str) -> None:
        with self._tx() as conn:
            conn.execute(
                "UPDATE chat_topic_reads SET catch_up_pending = 0, updated_at = ? WHERE chat_id = ?",
                (_now(), chat_id),
            )

    async def is_catch_up_pending(self, chat_id: int | str, thread_id: int | None = None) -> bool:
        return await self._run(self._is_catch_up_pending, str(chat_id), thread_id)

    def _is_catch_up_pending(self, chat_id: str, thread_id: int | None) -> bool:
        row = self._conn.execute(
            "SELECT catch_up_pending FROM chat_topic_reads WHERE chat_id = ? AND thread_id = ?",
            (chat_id, _topic_key(thread_id)),
        ).fetchone()
        return bool(row[0]) if row is not None else False

    async def get_group_no_answer_at(self, chat_id: int | str) -> datetime | None:
        return await self._run(self._get_group_no_answer_at, str(chat_id))

    def _get_group_no_answer_at(self, chat_id: str) -> datetime | None:
        row = self._conn.execute("SELECT group_no_answer_at FROM chats WHERE chat_id = ?", (chat_id,)).fetchone()
        if row is None or not row[0]:
            return None
        try:
            instant = datetime.fromisoformat(row[0])
        except ValueError:
            return None
        return instant if instant.tzinfo else instant.replace(tzinfo=timezone.utc)

    async def set_group_no_answer_at(self, chat_id: int | str, at: datetime) -> None:
        await self._run(self._set_group_no_answer_at, str(chat_id), at.astimezone(timezone.utc).isoformat())

    def _set_group_no_answer_at(self, chat_id: str, at: str) -> None:
        with self._tx() as conn:
            self._ensure_chat(conn, chat_id)
            conn.execute(
                "UPDATE chats SET group_no_answer_at = ?, updated_at = ? WHERE chat_id = ?",
                (at, _now(), chat_id),
            )
