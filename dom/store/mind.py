"""What Dom has going on across his chats (dom.mind): follow-ups, news, asks, rules. Part of `Store` (dom/store/store.py)."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta
from typing import Any, Callable, Iterable

from dom.models import StoredMessage
from dom.store.started import LIVE as STARTED_LIVE
from dom.store.store import (
    _MESSAGE_COLUMNS,
    _iso,
    _row_to_message,
    bind_effect,
)


class MindMixin:
    # ---- what Dom has going on across his chats (dom.mind) -------------------

    async def add_mind_item(
        self, kind: str, source_chat_id: int, source_scope: str, gist: str, at: datetime, expires_at: datetime,
        *, source_title: str = "", source_msg_id: int | None = None,
    ) -> int | None:
        def insert() -> int | None:
            with self._tx() as conn:
                # Never save the friend's extra words for a later turn, even once the question has settled.
                if kind == "happening" and source_scope == "friend_dm" and self._question_pending(conn, source_chat_id, at):
                    return None
                return self._insert_mind_item(
                    conn, kind, source_chat_id, at, source_scope=source_scope, gist=gist, expires_at=expires_at,
                    source_title=source_title, source_msg_id=source_msg_id,
                )

        return await self._run(insert)

    @staticmethod
    def _insert_mind_item(
        conn: sqlite3.Connection, kind: str, source_chat_id: int, at: datetime, *, source_scope: str, gist: str,
        expires_at: datetime, source_title: str = "", source_msg_id: int | None = None, said_by: int | None = None,
        why: str = "", shadow: bool = False,
    ) -> int:
        return conn.execute(
            "INSERT INTO mind (kind, source_chat_id, source_msg_chat_id, source_scope, source_title, source_msg_id, "
            "said_by, gist, why, shadow, created_at, updated_at, expires_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id",
            (kind, source_chat_id, source_chat_id, source_scope, source_title, source_msg_id, said_by, gist, why,
             int(shadow), _iso(at), _iso(at), _iso(expires_at)),
        ).fetchone()[0]

    async def newest_person_message(self, chat_id: int) -> dict[str, Any] | None:
        """The newest stored message a person (not a bot, not the owner) wrote in this chat: its id and sender."""
        return await self._one(
            "SELECT msg_id, sender_user_id FROM messages WHERE chat_id = ? AND role = 'user' AND is_bot = 0 "
            "AND is_deleted = 0 AND msg_id > 0 AND (? IS NULL OR sender_user_id != ?) ORDER BY id DESC LIMIT 1",
            (str(chat_id), self.owner_id, self.owner_id),
        )

    async def said_recently(
        self, chat_id: int, since: datetime, limit: int = 60, *, until: datetime | None = None, alone: bool = False,
    ) -> list[dict[str, Any]]:
        """The chat's newest messages from people and Dom since `since` (and up to `until`), oldest first, for what was
        asked to be kept back (dom.discretion). A group and the supergroup it became are one conversation under two ids,
        so both are read from either, unless `alone`. `limit` is for each: a busy supergroup never hides what was asked before."""
        def select() -> list[dict[str, Any]]:
            chats = [str(chat_id)] + ([] if alone else [row[0] for row in self._conn.execute(
                "SELECT old_chat_id FROM chat_migrations WHERE new_chat_id = ?1 "
                "UNION SELECT new_chat_id FROM chat_migrations WHERE old_chat_id = ?1", (str(chat_id),),
            )])
            rows = [dict(row) for chat in chats for row in self._conn.execute(  # each on its own, so it stops at its newest
                "SELECT id, role, is_bot, sender_user_id, sender_name, text, media_json, forwarded, created_at "
                "FROM messages WHERE chat_id = ? AND role IN ('user', 'assistant') AND is_deleted = 0 AND is_command = 0 "
                "AND julianday(created_at) >= julianday(?) AND (? IS NULL OR julianday(created_at) <= julianday(?)) "
                "ORDER BY id DESC LIMIT ?",
                (chat, _iso(since), until and _iso(until), until and _iso(until), limit),
            )]
            return sorted(rows, key=lambda row: row["id"])

        return await self._run(select)

    async def owner_heard_from(self, chat_id: int, since: datetime) -> tuple[bool, bool]:
        """Whether a ping or note about this chat since `since` reached the owner, and whether one is at least queued."""
        def select() -> tuple[bool, bool]:
            found = {row[0] for row in self._conn.execute(
                "SELECT status FROM cross_chat WHERE kind IN ('alert', 'owner_note') AND source_chat_id = ? "
                "AND COALESCE(source_message, '') NOT LIKE 'question:%' AND julianday(created_at) >= julianday(?)", (chat_id, _iso(since)),
            )}
            return "sent" in found, bool(found & {"queued", "sending", "sent"})

        return await self._run(select)

    async def mind_item(self, item_id: int) -> dict[str, Any] | None:
        return await self._one("SELECT * FROM mind WHERE id = ?", (item_id,))

    async def asking_messages(
        self, chat_id: int, msg_id: int, *, owner_id: int | None, within: timedelta, limit: int = 3,
    ) -> list[dict[str, Any]]:
        """What people wrote in this chat up to and including one message, oldest first, for the ping's writer: only what
        was said within `within` before it, and never the owner's own words, which are no part of anyone's ask."""
        def select() -> list[dict[str, Any]]:
            rows = [dict(row) for row in self._conn.execute(
                "SELECT msg_id, sender_user_id, sender_name, text, created_at FROM messages WHERE chat_id = ? "
                "AND role = 'user' AND is_bot = 0 AND is_deleted = 0 AND msg_id > 0 AND msg_id <= ? "
                "AND sender_user_id IS NOT ? ORDER BY msg_id DESC LIMIT ?",
                (str(chat_id), msg_id, owner_id, limit),
            )]
            if not rows:
                return []
            since = datetime.fromisoformat(rows[0]["created_at"]) - within
            return [
                {key: row[key] for key in ("msg_id", "sender_user_id", "sender_name", "text")}
                for row in reversed(rows) if datetime.fromisoformat(row["created_at"]) >= since
            ]

        return await self._run(select)

    async def open_ask(self, source_chat_id: int, said_by: int | None, now: datetime, *, shadow: bool) -> dict[str, Any] | None:
        """The newest unfinished, unexpired ask from this chat and person (any person when None), real or shadow."""
        return await self._one(
            "SELECT * FROM mind WHERE kind = 'ask' AND source_chat_id = ? AND (? IS NULL OR said_by = ?) "
            "AND shadow = ? AND state IN ('open', 'acting', 'waiting') AND expires_at > ? ORDER BY id DESC LIMIT 1",
            (source_chat_id, said_by, said_by, int(shadow), _iso(now)),
        )

    async def waiting_asks(self, now: datetime, *, shadow: bool) -> list[dict[str, Any]]:
        """Asks the owner was told about and has not answered, newest first, each with its ping's text and the ids of
        the owner-DM messages that carried it (a reply to one answers that ask)."""
        def select() -> list[dict[str, Any]]:
            rows = [dict(row) for row in self._conn.execute(
                "SELECT m.*, (SELECT title FROM chats WHERE chat_id = CAST(m.source_chat_id AS TEXT)) AS chat_title "
                "FROM mind m WHERE kind = 'ask' AND state = 'waiting' AND shadow = ? AND expires_at > ? "
                "ORDER BY id DESC LIMIT 8", (int(shadow), _iso(now)),
            )]
            for row in rows:
                pings = self._conn.execute(
                    "SELECT text, sent_msg_id FROM cross_chat WHERE mind_id = ? AND kind IN ('alert', 'owner_note') "
                    "AND status = 'sent' ORDER BY id", (row["id"],),
                ).fetchall()
                row["ping_msg_ids"] = [ping["sent_msg_id"] for ping in pings if ping["sent_msg_id"] is not None]
                # A ping that told him of other asks too is no one ask's words: each keeps its own gist instead.
                row["shared_ping"] = self._ping_shared(row["id"])
                row["ping_text"] = pings[-1]["text"] if pings and not row["shared_ping"] else ""
            return rows

        return await self._run(select)

    def _ping_shared(self, mind_id: int) -> bool:
        return self._conn.execute(
            "SELECT 1 FROM cross_chat c JOIN cross_chat o ON o.sent_msg_id = c.sent_msg_id AND o.target_chat_id = c.target_chat_id "
            "WHERE c.mind_id = ? AND c.kind IN ('alert', 'owner_note') AND c.status = 'sent' AND c.sent_msg_id IS NOT NULL "
            "AND o.kind IN ('alert', 'owner_note') AND o.status = 'sent' AND o.mind_id IS NOT ? LIMIT 1",
            (mind_id, mind_id),
        ).fetchone() is not None

    async def passed_to_owner(self, chat_id: int, msg_id: int) -> bool:
        """Whether a member's message was handed to the owner to pass on (a `tell_owner` note, queued or sent)."""
        return await self._run(lambda: self._conn.execute(
            "SELECT 1 FROM cross_chat c JOIN mind m ON m.id = c.mind_id WHERE c.kind = 'owner_note' "
            "AND c.status IN ('queued', 'sending', 'sent') AND m.source_msg_id = ? "
            "AND COALESCE(m.source_msg_chat_id, m.source_chat_id) = ? LIMIT 1",
            (msg_id, chat_id),
        ).fetchone() is not None)

    async def ping_shared(self, mind_id: int) -> bool:
        """Whether the message that told the owner of this ask told him of another ask too (pings sent together)."""
        return await self._run(self._ping_shared, mind_id)

    async def replied_to(self, chat_id: int | None, msg_ids: Iterable[int | None]) -> set[int]:
        """The messages these messages of a chat reply to."""
        ids = [msg_id for msg_id in msg_ids if msg_id is not None]
        if chat_id is None or not ids:
            return set()

        def select() -> set[int]:
            marks = ",".join("?" * len(ids))
            return {row[0] for row in self._conn.execute(
                f"SELECT reply_to_msg_id FROM messages WHERE chat_id = ? AND msg_id IN ({marks}) "
                "AND reply_to_msg_id IS NOT NULL", (str(chat_id), *ids),
            )}

        return await self._run(select)

    async def add_mind_ask(self, source_chat_id: int, at: datetime, ask: dict[str, Any]) -> int | None:
        """Note an ask with no delivery (one only shadow knows of). None when this message already has one."""
        def insert() -> int | None:
            with self._tx() as conn:
                if conn.execute(
                    "SELECT 1 FROM mind WHERE kind = 'ask' AND source_msg_chat_id = ? AND source_msg_id = ?",
                    (source_chat_id, ask["source_msg_id"]),
                ).fetchone():
                    return None
                return self._insert_mind_item(conn, "ask", source_chat_id, at, **ask)

        return await self._run(insert)

    async def note_ask_for_message(
        self, source_chat_id: int, msg_id: int, at: datetime, why: str, *, level: str = "",
    ) -> bool:
        """Add one step to the `why` of the ask that rests on this message, if there is one. `level` (Jev's `asking` or
        `urgent`) is given to its ping while that still waits to go."""
        def note() -> bool:
            with self._tx() as conn:
                row = conn.execute(
                    "UPDATE mind SET why = substr(CASE WHEN why = '' THEN ? ELSE why || '; ' || ? END, 1, 600), "
                    "updated_at = ? WHERE kind = 'ask' AND source_msg_chat_id = ? AND source_msg_id = ? RETURNING id",
                    (why, why, _iso(at), source_chat_id, msg_id),
                ).fetchone()
                if row is not None and level:
                    conn.execute(
                        "UPDATE cross_chat SET reason = ? WHERE mind_id = ? AND kind = 'alert' AND status = 'queued'",
                        (level, row[0]),
                    )
                return row is not None

        return await self._run(note)

    async def drop_mind(self, item_id: int, at: datetime, reason: str) -> None:
        await self._run(
            self._conn.execute,
            "UPDATE mind SET state = 'dropped', drop_reason = ?, updated_at = ? WHERE id = ? AND state IN ('open', 'acting')",
            (reason, _iso(at), item_id),
        )

    async def note_mind(self, item_id: int, at: datetime, why: str) -> None:
        """Add one step to an item's `why`, for the log."""
        await self._run(
            self._conn.execute,
            "UPDATE mind SET why = substr(CASE WHEN why = '' THEN ? ELSE why || '; ' || ? END, 1, 600), updated_at = ? "
            "WHERE id = ?", (why, why, _iso(at), item_id),
        )

    async def close_asks(self, source_chat_id: int, at: datetime, why: str) -> list[int]:
        """Close every unfinished ask from this chat (the owner answered there himself). Returns their ids."""
        def close() -> list[int]:
            with self._tx() as conn:
                return [row[0] for row in conn.execute(
                    "UPDATE mind SET state = 'done', updated_at = ?, "
                    "why = substr(CASE WHEN why = '' THEN ? ELSE why || '; ' || ? END, 1, 600) "
                    "WHERE kind = 'ask' AND source_chat_id = ? AND state IN ('open', 'acting', 'waiting') "
                    "AND expires_at > ? RETURNING id",
                    (_iso(at), why, why, source_chat_id, _iso(at)),
                ).fetchall()]

        return await self._run(close)

    async def mind_log(self, limit: int = 100, before_id: int | None = None) -> list[dict[str, Any]]:
        """The newest items other than `happening` lines (only those before `before_id`, when given), for the Between
        chats log, each with its deliveries."""
        def select() -> list[dict[str, Any]]:
            older = " AND m.id < :before" if before_id is not None else ""
            rows = [dict(row, deliveries=[]) for row in self._conn.execute(
                "SELECT m.*, source.title AS chat_title, target.title AS target_title "
                "FROM mind m LEFT JOIN chats source ON source.chat_id = CAST(m.source_chat_id AS TEXT) "
                "LEFT JOIN chats target ON target.chat_id = CAST(m.target_chat_id AS TEXT) "
                f"WHERE m.kind != 'happening'{older} ORDER BY m.id DESC LIMIT :size",
                {"before": before_id, "size": limit},
            )]
            # The uniqueness index skips dropped deliveries. Include them too, in one pass over the page.
            if rows:
                groups = {row["id"]: row["deliveries"] for row in rows}
                for delivery in self._conn.execute(
                    "SELECT c.mind_id, c.id, c.kind, c.target_chat_id, c.status, c.drop_reason, c.created_at, "
                    "c.updated_at, c.text, c.unsent_at, target.title AS target_title FROM cross_chat c "
                    "LEFT JOIN chats target ON target.chat_id = CAST(c.target_chat_id AS TEXT) "
                    f"WHERE c.mind_id IN ({','.join('?' for _ in groups)}) ORDER BY c.id", tuple(groups),
                ):
                    item = dict(delivery)
                    groups[item.pop("mind_id")].append(item)
            return rows

        return await self._run(select)

    async def live_mind_items(self, now: datetime) -> list[dict[str, Any]]:
        """Unfinished, unexpired items, newest first, with only the newest `happening` line of each chat. An ask whose
        answer Dom passed on (and the owner did not take back) stays until it expires, marked `answered`, so the asking
        chat knows. An ask carries `told_at`, when the owner was last told of it (None until then)."""
        return await self._all(
            "SELECT m.*, EXISTS (SELECT 1 FROM cross_chat c WHERE c.mind_id = m.id AND c.kind = 'message' "
            "AND c.status = 'sent' AND c.unsent_at IS NULL) AS answered, "
            "(SELECT MAX(c.updated_at) FROM cross_chat c WHERE c.mind_id = m.id AND c.status = 'sent' "
            "AND c.kind IN ('alert', 'owner_note')) AS told_at FROM mind m "
            "WHERE (state NOT IN ('done', 'dropped') OR (kind = 'ask' AND state = 'done' AND EXISTS (SELECT 1 FROM "
            "cross_chat c WHERE c.mind_id = m.id AND c.kind = 'message' AND c.status = 'sent' AND c.unsent_at IS NULL))) "
            "AND expires_at > :now AND "
            "(kind != 'happening' OR id = (SELECT MAX(id) FROM mind n WHERE n.kind = 'happening' "
            "AND n.source_chat_id = m.source_chat_id AND n.state NOT IN ('done', 'dropped') "
            "AND n.expires_at > :now)) ORDER BY id DESC",
            {"now": _iso(now)},
        )

    async def add_mind_rule(
        self, at: datetime, *, scope: str, effect: str, kind: str | None = None, chat_id: int | None = None,
        person_id: int | None = None, target_chat_id: int | None = None, description: str = "", source: str = "words",
    ) -> int:
        """Save what the owner told Dom about carrying things between chats (dom.mind). Returns the rule's id; the same
        rule already in force (a second tap, the owner saying it twice) is not saved again and its id is returned."""
        description = " ".join(description.split())[:300]

        def insert() -> int:
            with self._tx() as conn:
                same = conn.execute(
                    "SELECT id FROM mind_rules WHERE revoked_at IS NULL AND kind IS ? AND scope = ? AND chat_id IS ? "
                    "AND person_id IS ? AND target_chat_id IS ? AND effect = ? AND description = ?",
                    (kind, scope, chat_id, person_id, target_chat_id, effect, description),
                ).fetchone()
                rule_id = same[0] if same is not None else conn.execute(
                    "INSERT INTO mind_rules (kind, scope, chat_id, person_id, target_chat_id, effect, description, source, "
                    "created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id",
                    (kind, scope, chat_id, person_id, target_chat_id, effect, description, source, _iso(at)),
                ).fetchone()[0]
                rule = conn.execute("SELECT * FROM mind_rules WHERE id = ?", (rule_id,)).fetchone()
                bind_effect(conn, "between_chats", rule_id, dict(rule))
                return rule_id

        return await self._run(insert)

    async def mind_rules(self, *, revoked: bool = False) -> list[dict[str, Any]]:
        """The rules in force, newest first, with their chats' titles; with `revoked`, the revoked ones too."""
        def select() -> list[dict[str, Any]]:
            where = "" if revoked else "WHERE r.revoked_at IS NULL"
            return [dict(row) for row in self._conn.execute(
                "SELECT r.*, (SELECT title FROM chats WHERE chat_id = CAST(r.chat_id AS TEXT)) AS chat_title, "
                "(SELECT title FROM chats WHERE chat_id = CAST(r.target_chat_id AS TEXT)) AS target_title "
                f"FROM mind_rules r {where} ORDER BY r.id DESC",
            )]

        return await self._run(select)

    async def revoke_mind_rule(self, rule_id: int, at: datetime) -> bool:
        def revoke() -> bool:
            with self._tx() as conn:
                rule = conn.execute(
                    "UPDATE mind_rules SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL RETURNING *",
                    (_iso(at), rule_id),
                ).fetchone()
                if rule is None:
                    return False
                bind_effect(conn, "between_chats", rule_id, dict(rule))
                return True

        return await self._run(revoke)

    async def revoke_chat_switches(self, chat_id: int, kind: str, at: datetime) -> int:
        """Revoke the switches (rules without a description) that say never about this kind in this one chat: the
        chat's own switch turned back on. Rules about every kind, and lessons, stay. Returns how many."""
        def revoke() -> int:
            with self._tx() as conn:
                return conn.execute(
                    "UPDATE mind_rules SET revoked_at = ? WHERE revoked_at IS NULL AND scope = 'chat' AND chat_id = ? "
                    "AND kind = ? AND effect = 'never' AND description = ''", (_iso(at), chat_id, kind),
                ).rowcount

        return await self._run(revoke)

    async def may_pass_on(self, chat_id: int) -> bool:
        """The chat's own switch: may what is said there be carried elsewhere in Dom's words. A group that became a
        supergroup answers with the supergroup's switch; a chat Dom has no row for passes nothing on."""
        def select() -> bool:
            row = self._conn.execute(
                "SELECT may_pass_on FROM chats WHERE chat_id = ?", (self._resolve_chat_id(str(chat_id)),),
            ).fetchone()
            return row is not None and bool(row[0])

        return await self._run(select)

    async def set_may_pass_on(self, chat_id: int, on: bool) -> bool:
        """Set the chat's switch, the supergroup's for a group that became one. False when Dom has no such chat."""
        def update() -> bool:
            with self._tx() as conn:
                return conn.execute(
                    "UPDATE chats SET may_pass_on = ? WHERE chat_id = ?", (int(on), self._resolve_chat_id(str(chat_id))),
                ).rowcount == 1

        return await self._run(update)

    async def find_people(self, query: str) -> list[tuple[int, str]]:
        """People whose name, display name or handle is exactly `query` (case aside): (user ID, name)."""
        wanted = " ".join(query.split()).casefold().removeprefix("@")

        def select() -> list[tuple[int, str]]:
            found = []
            for user_id, preferred, display, handle in self._conn.execute(
                "SELECT telegram_user_id, preferred_name, display_name, current_handle FROM people_identities "
                "WHERE telegram_user_id IS NOT NULL",
            ):
                names = [preferred or "", display or "", (handle or "").lstrip("@")]
                if wanted and any(" ".join(name.split()).casefold() == wanted for name in names if name):
                    found.append((int(user_id), preferred or display or f"@{(handle or '').lstrip('@')}"))
            return found

        return await self._run(select)

    async def add_follow_up(
        self, source_chat_id: int, at: datetime, item: dict[str, Any], *, drop_reason: str | None = None,
        kind: str = "follow_up",
    ) -> int | None:
        """Note a follow-up (dom.follow_ups) or, `kind` news, something to pass on (dom.pass_on): open, or dropped with
        `drop_reason` when it may not go anywhere, so the log says why. None when an item of this kind already rests
        on this message: one message, one follow-up, one piece of news."""
        not_kept = "not followed up" if kind == "follow_up" else "not passed on"

        def insert() -> int | None:
            with self._tx() as conn:
                if conn.execute(
                    "SELECT 1 FROM mind WHERE kind = ? AND source_msg_chat_id = ? AND source_msg_id = ?",
                    (kind, source_chat_id, item["source_msg_id"]),
                ).fetchone():
                    return None
                return conn.execute(
                    "INSERT INTO mind (kind, source_chat_id, source_msg_chat_id, source_scope, source_title, "
                    "source_msg_id, said_by, gist, care, target_chat_id, due_at, state, why, drop_reason, shadow, "
                    "created_at, updated_at, expires_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id",
                    (kind, source_chat_id, source_chat_id, item["source_scope"], item["source_title"], item["source_msg_id"],
                     item["said_by"], item["gist"], item["care"], item["target_chat_id"], _iso(item["due_at"]),
                     "dropped" if drop_reason else "open",
                     item["why"] + (f"; {not_kept}: {drop_reason}" if drop_reason else ""), drop_reason,
                     int(item["shadow"]), _iso(at), _iso(at), _iso(item["expires_at"])),
                ).fetchone()[0]

        return await self._run(insert)

    async def due_follow_ups(self, now: datetime, *, kind: str = "follow_up") -> list[dict[str, Any]]:
        """Follow-ups (or, `kind`, news) whose time has come (open and due, or decided and waiting for a moment),
        soonest first. One past its expiry is dropped here, so the log says it expired."""
        def select() -> list[dict[str, Any]]:
            with self._tx() as conn:
                conn.execute(
                    "UPDATE mind SET state = 'dropped', drop_reason = 'expired', updated_at = :now, "
                    "why = substr(CASE WHEN why = '' THEN 'expired' ELSE why || '; expired' END, 1, 600) "
                    "WHERE kind = :kind AND state IN ('open', 'acting') AND expires_at <= :now",
                    {"now": _iso(now), "kind": kind},
                )
                return [dict(row) for row in conn.execute(
                    "SELECT * FROM mind WHERE kind = ? AND (state = 'acting' OR state = 'open' AND due_at <= ?) "
                    "ORDER BY due_at, id", (kind, _iso(now)),
                )]

        return await self._run(select)

    async def settle_follow_up(
        self, item_id: int, at: datetime, *, state: str, why: str, due_at: datetime | None = None,
        care: str | None = None, drop_reason: str | None = None, expires_at: datetime | None = None,
        target_chat_id: int | None = None, kind: str = "follow_up",
    ) -> bool:
        """Move an unfinished follow-up (or, `kind`, news) on: its state, one more step of its `why`, and, when given,
        its due time (once acted on, when Dom did it), its care level, its expiry and where it goes."""
        def update() -> bool:
            with self._tx() as conn:
                settled = self._settle_follow_up(
                    conn, item_id, at, state=state, why=why, due_at=due_at, care=care, drop_reason=drop_reason,
                    expires_at=expires_at, target_chat_id=target_chat_id, kind=kind,
                )
                if settled:  # a turn's drop is bound to its effect in this same commit (dom.turn_effects)
                    row = conn.execute("SELECT gist, state FROM mind WHERE id = ?", (item_id,)).fetchone()
                    bind_effect(conn, "between_chats", item_id, {"gist": row["gist"], "state": row["state"]})
                return settled

        return await self._run(update)

    async def follow_ups_dropped(self, since: datetime, reason: str) -> list[str]:
        """The gists of follow-ups closed since a time for one reason (the owner calling them off), newest first."""
        def select() -> list[str]:
            rows = self._conn.execute(
                "SELECT gist FROM mind WHERE kind = 'follow_up' AND state = 'dropped' AND drop_reason = ? "
                "AND updated_at >= ? ORDER BY updated_at DESC LIMIT 8", (reason, _iso(since)),
            )
            return [row[0] for row in rows]

        return await self._run(select)

    @staticmethod
    def _settle_follow_up(
        conn: sqlite3.Connection, item_id: int, at: datetime, *, state: str, why: str, due_at: datetime | None = None,
        care: str | None = None, drop_reason: str | None = None, expires_at: datetime | None = None,
        target_chat_id: int | None = None, kind: str = "follow_up",
    ) -> bool:
        return conn.execute(
            "UPDATE mind SET state = ?, updated_at = ?, due_at = COALESCE(?, due_at), care = COALESCE(?, care), "
            "drop_reason = COALESCE(?, drop_reason), expires_at = COALESCE(?, expires_at), "
            "target_chat_id = COALESCE(?, target_chat_id), "
            "why = substr(CASE WHEN why = '' THEN ? ELSE why || '; ' || ? END, 1, 600) "
            "WHERE id = ? AND kind = ? AND state IN ('open', 'acting')",
            (state, _iso(at), _iso(due_at) if due_at else None, care, drop_reason,
             _iso(expires_at) if expires_at else None, target_chat_id, why, why, item_id, kind),
        ).rowcount == 1

    def follow_up_sent(
        self, item_id: int, at: datetime, why: str, pacing: dict[str, str], last_key: str,
    ) -> Callable[[sqlite3.Connection, StoredMessage], None]:
        """For `record_new_message(commit_with=...)`: a follow-up's first recorded bubble settles it done and spends
        `pacing` (the day's budgets) in that same transaction, so a crash right after can't leave it to be sent again;
        every bubble becomes his last message there (`last_key`, no double-texting)."""
        def commit(conn: sqlite3.Connection, msg: StoredMessage) -> None:
            if self._settle_follow_up(conn, item_id, at, state="done", why=why, due_at=at):  # the first bubble only
                self._write_kv(conn, pacing)
            self._write_kv(conn, {last_key: str(msg.msg_id)})

        return commit

    async def follow_up_waited(self, item_id: int, at: datetime) -> None:
        """A decided follow-up waits for its moment: note when, so lateness counts from here (dom.follow_ups)."""
        def update() -> None:
            with self._tx() as conn:
                conn.execute(
                    "UPDATE mind SET waited_at = ? WHERE id = ? AND kind = 'follow_up' AND state = 'acting'",
                    (_iso(at), item_id),
                )

        await self._run(update)

    async def drop_live_follow_ups(self, at: datetime, why: str) -> list[int]:
        """Settle every unfinished follow-up noted to be sent (not in shadow) as not sent, with why: follow-ups are no
        longer on. Not done, so it shows as not checked back and spends no one's cooldown. Returns their ids."""
        def update() -> list[int]:
            with self._tx() as conn:
                return [row[0] for row in conn.execute(
                    "UPDATE mind SET state = 'dropped', drop_reason = :why, updated_at = :at, "
                    "why = substr(CASE WHEN why = '' THEN :why ELSE why || '; ' || :why END, 1, 600) "
                    "WHERE kind = 'follow_up' AND shadow = 0 AND state IN ('open', 'acting') RETURNING id",
                    {"why": why, "at": _iso(at)},
                )]

        return await self._run(update)

    async def follow_ups_done(
        self, since: datetime, *, shadow: bool, chat_id: int | None = None, person: int | None = None,
        outside: int | None = None, kind: str = "follow_up",
    ) -> int:
        """How many follow-ups Dom made (or, `shadow`, would have made) since a time: in one chat, with one person, or
        anywhere but one chat (`outside`, the owner's DM). With `kind` news: how many cards he made (or would have),
        whatever the owner did with them."""
        def count() -> int:
            return self._conn.execute(
                "SELECT COUNT(*) FROM mind WHERE kind = ? AND (state = 'done' OR kind = 'news' AND (state = 'waiting' "
                "OR EXISTS (SELECT 1 FROM cross_chat c WHERE c.mind_id = mind.id))) "
                "AND shadow = ? AND due_at >= ? AND target_chat_id IS NOT NULL "
                "AND (? IS NULL OR target_chat_id = ?) AND (? IS NULL OR said_by = ?) AND (? IS NULL OR target_chat_id != ?)",
                (kind, int(shadow), _iso(since), chat_id, chat_id, person, person, outside, outside),
            ).fetchone()[0]

        return await self._run(count)

    async def person_message_times(self, chat_id: int | str, since: datetime, limit: int = 2000) -> list[str]:
        """When people (not Dom, not bots) wrote in a chat since a time, newest first, at most `limit`."""
        def select() -> list[str]:
            rows = self._conn.execute(
                "SELECT created_at FROM messages WHERE chat_id = ? AND role = 'user' AND is_bot = 0 AND is_deleted = 0 "
                "ORDER BY id DESC LIMIT ?", (str(chat_id), limit),
            )
            return [row[0] for row in rows if datetime.fromisoformat(row[0]) >= since]

        return await self._run(select)

    async def messages_since(self, chat_id: int | str, since: datetime, limit: int) -> list[StoredMessage]:
        """What people and Dom wrote in a chat after a time, oldest first: at most the newest `limit`."""
        def select() -> list[StoredMessage]:
            rows = self._conn.execute(
                f"SELECT {_MESSAGE_COLUMNS} FROM messages WHERE chat_id = ? AND is_deleted = 0 "
                "AND role IN ('user', 'assistant') ORDER BY id DESC LIMIT ?", (str(chat_id), max(0, limit)),
            ).fetchall()
            kept = [_row_to_message(row) for row in reversed(rows)]
            return [message for message in kept if datetime.fromisoformat(message.created_at) > since]

        return await self._run(select)

    async def messages_after(
        self, chat_id: int | str, msg_id: int, limit: int | None, *, nearest: bool = False,
    ) -> list[StoredMessage]:
        """What people and Dom wrote in a chat after one message, oldest first: at most `limit` (None: all of them),
        the newest ones, or with `nearest` the ones said right after it. A group that became a supergroup since goes on
        there: everything said in the supergroup came after it."""
        def select() -> list[StoredMessage]:
            rows = self._conn.execute(
                f"SELECT {_MESSAGE_COLUMNS} FROM messages WHERE (chat_id = :chat AND msg_id > :msg OR chat_id = :later) "
                f"AND is_deleted = 0 AND role IN ('user', 'assistant') ORDER BY id {'ASC' if nearest else 'DESC'} "
                "LIMIT :limit",
                {"chat": str(chat_id), "msg": msg_id, "later": self._later_chat(chat_id),
                 "limit": -1 if limit is None else max(0, limit)},
            ).fetchall()
            return [_row_to_message(row) for row in (rows if nearest else reversed(rows))]

        return await self._run(select)

    async def message_before(self, chat_id: int | str, msg_id: int) -> StoredMessage | None:
        """What a person wrote in a chat just before one message (a lead-in such as "between us:"), or None."""
        def select() -> StoredMessage | None:
            row = self._conn.execute(
                f"SELECT {_MESSAGE_COLUMNS} FROM messages WHERE chat_id = ? AND msg_id < ? AND is_deleted = 0 "
                "AND role = 'user' ORDER BY msg_id DESC LIMIT 1", (str(chat_id), msg_id),
            ).fetchone()
            return _row_to_message(row) if row is not None else None

        return await self._run(select)

    def _later_chat(self, chat_id: int | str) -> str | None:
        """The supergroup a group became, when it did (its messages all came after the group's), else None."""
        current = self._resolve_chat_id(str(chat_id))
        return current if current != str(chat_id) else None

    async def clear_switched_off_news(self, placeholder: str) -> None:
        """Keep no gist of news dropped from a chat whose things are not passed on (its switch is off)."""
        def update() -> None:
            with self._tx() as conn:
                conn.execute(
                    "UPDATE mind SET gist = ? WHERE kind = 'news' AND state = 'dropped' AND gist != ? AND "
                    "CAST(source_chat_id AS TEXT) IN (SELECT chat_id FROM chats WHERE may_pass_on = 0)",
                    (placeholder, placeholder),
                )

        await self._run(update)

    async def speakers_around(self, chat_id: int, msg_id: int) -> dict[int, tuple[bool, bool]]:
        """Who wrote in a chat, for the "was there" check (dom.pass_on): each person (not a bot) with whether they wrote at
        or before one message and whether they wrote at or after it (and so saw it). Writing in the supergroup the group
        became since counts as after it."""
        def select() -> dict[int, tuple[bool, bool]]:
            return {int(row[0]): (bool(row[1]), bool(row[2])) for row in self._conn.execute(
                "SELECT sender_user_id, MAX(chat_id = :chat AND msg_id <= :msg), "
                "MAX(chat_id = :chat AND msg_id >= :msg OR chat_id = :later) FROM messages "
                "WHERE chat_id IN (:chat, :later) AND role = 'user' AND is_bot = 0 AND is_deleted = 0 AND msg_id > 0 "
                "AND sender_user_id IS NOT NULL GROUP BY sender_user_id",
                {"chat": str(chat_id), "msg": msg_id, "later": self._later_chat(chat_id)},
            )}

        return await self._run(select)

    async def delivered_here(self, chat_id: int, msg_id: int) -> bool:
        """Whether a message of Dom's in this chat carried something from another chat (a cross-chat delivery)."""
        def select() -> bool:
            return self._conn.execute(
                "SELECT 1 FROM cross_chat WHERE target_chat_id = ? AND sent_msg_id = ? AND status = 'sent'",
                (chat_id, msg_id),
            ).fetchone() is not None

        return await self._run(select)

    async def prune_mind(self, before: datetime) -> None:
        """Old items go, except a follow-up he sent that can still be rated: its gist is the topic, and what says whose
        message it rests on, should they ask Dom to forget that (dom.started). It goes once that row has."""
        await self._run(
            self._conn.execute, "DELETE FROM mind WHERE created_at < ? AND NOT EXISTS (SELECT 1 FROM started_messages s "
            f"WHERE s.mind_id = mind.id AND {STARTED_LIVE})", (_iso(before),),
        )
