"""Proposals, reminders and cross-chat delivery. Part of `Store` (dom/store/store.py)."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from types import EllipsisType
from typing import TYPE_CHECKING, Any, Callable, Iterable

from dom.deletion import stamp_matches
from dom.review import Revision, check_proposal, proposal_revision
from dom.store.store import (
    ANSWER_PASSED,
    AUTO_SENT_SOURCE,
    CARD_AFTER_UNDO_SOURCE,
    FOLLOWED_UP_IN_DM,
    MAX_PENDING_SENDS,
    UNDO_SENT_SOURCE,
    UNSEND_WINDOW,
    CrossChatFull,
    _iso,
    bind_effect,
)
from dom.store.store import (
    _now_here as _now,
)

if TYPE_CHECKING:
    from dom.contextual import Change

# An opener Dom asks the owner about (K2): its proposal's body has an `opener` object. No column tells it apart.
OPENER_BODY = "(CASE WHEN json_valid(body_json) THEN json_extract(body_json, '$.opener') IS NOT NULL ELSE 0 END)"
REMINDER_KEY_PREFIX = "reminder_create:"  # + a client's key: the kv row that makes a repeated creation return the first
REMINDER_KEY_LIFE = timedelta(days=7)


def correction_card(conn: sqlite3.Connection, message: int, key: str) -> tuple[int, str] | None:
    """The one card for this version of a message, including one already decided."""
    row = conn.execute(
        "SELECT id, status FROM proposals WHERE kind = 'memory_edit' AND json_valid(body_json) "
        "AND json_extract(body_json, '$.request.message') = ? AND json_extract(body_json, '$.request.key') = ? "
        "ORDER BY id LIMIT 1", (message, key),
    ).fetchone()
    return (int(row[0]), str(row[1])) if row else None


def _approved_cross_chat_payload(row: sqlite3.Row, text: str | None) -> bool:
    try:
        body = json.loads(row["approved_body"] or "{}")
        return (body.get("text") == row["text"] and body.get("target_chat_id") == row["target_chat_id"]
                and (text is None or text == row["text"]))
    except (ValueError, AttributeError):
        return False


@dataclass(frozen=True)
class OpenerTally:
    """What filing an opener card uses up (K2 §3.4), checked and counted in the card's own transaction: two openers at
    once can't both take the day's last place, and a level switched to Off before the card is written files nothing
    (the Settings write applies the level first, then drops the waiting cards, so a card is either refused here or
    dropped there)."""

    day: str  # the owner's day the counters are for, as `YYYY-MM-DD`
    caps: dict[str, int]  # kv counters (`day/count`) and the most each may reach that day; filing adds one to each
    marks: dict[str, str]  # kv values written as they are (the chat's message key: no new ask until someone writes)
    asking: Callable[[], bool]  # whether openers there are still Ask first, read inside the transaction


class ReminderKeyReused(Exception):
    """A client's creation key was already used for a different reminder."""


class ProposalsMixin:
    # ---- cross-chat delivery -----------------------------------------------

    @staticmethod
    def _rekey_cross_chat(conn: sqlite3.Connection, old: int, new: int, title: str) -> None:
        conn.execute("UPDATE cross_chat SET source_chat_id = ? WHERE source_chat_id = ?", (new, old))
        moved = conn.execute(
            "UPDATE cross_chat SET target_chat_id = ? WHERE target_chat_id = ? RETURNING proposal_id", (new, old),
        ).fetchall()
        for row in moved:
            if row["proposal_id"] is not None:
                conn.execute(
                    "UPDATE proposals SET body_json = json_set(body_json, '$.target_chat_id', ?, '$.target_title', ?), "
                    f"title = CASE WHEN {OPENER_BODY} THEN ? ELSE ? END WHERE id = ?",
                    (new, title[:128], f'Start a conversation in "{title[:128]}"', f'Send a message to "{title[:128]}"',
                     row["proposal_id"]),
                )

    async def rekey_outstanding_cross_chat(self) -> None:
        """Pick up group upgrades made by a previous release that did not know about these rows."""
        def rekey() -> None:
            with self._tx() as conn:
                candidates = conn.execute(
                    "SELECT m.old_chat_id, m.new_chat_id, c.title FROM chat_migrations m JOIN chats c "
                    "ON c.chat_id = m.new_chat_id WHERE EXISTS (SELECT 1 FROM cross_chat x "
                    "WHERE x.status IN ('awaiting_approval', 'queued', 'sending') "
                    "AND (x.target_chat_id = CAST(m.old_chat_id AS INTEGER) "
                    "OR x.source_chat_id = CAST(m.old_chat_id AS INTEGER)))",
                ).fetchall()
                for old, new, title in candidates:
                    self._rekey_cross_chat(conn, int(old), int(new), title or new)

        await self._run(rekey)

    async def people_names(self) -> dict[str, str]:
        """Each known person's name by Telegram user ID, as the dashboard labels their notes file: the name they
        go by, else their display name, else their handle."""
        def select() -> dict[str, str]:
            rows = self._conn.execute(
                "SELECT telegram_user_id, preferred_name, display_name, current_handle FROM people_identities "
                "WHERE telegram_user_id IS NOT NULL",
            ).fetchall()
            names = {}
            for user_id, preferred, display, handle in rows:
                if name := (preferred or display or (f"@{handle}" if handle else "")).strip():
                    names[str(user_id)] = name
            return names

        return await self._run(select)

    async def known_people(self) -> list[tuple[list[str], list[str]]]:
        """Everyone Dom knows, each as the names they go by (preferred and display) and every handle they have used."""
        def select() -> list[tuple[list[str], list[str]]]:
            people = []
            for preferred, display, current, known in self._conn.execute(
                "SELECT preferred_name, display_name, current_handle, known_handles_json FROM people_identities",
            ):
                names, handles = (
                    list(dict.fromkeys(label.strip() for label in labels if label and label.strip()))
                    for labels in ((preferred, display), (current, *json.loads(known or "[]")))
                )
                people.append((names, handles))
            return people

        return await self._run(select)

    async def people_called(self, who: str) -> list[tuple[int, str]]:
        """The known people `who` names, as (Telegram user ID, label): a name they go by, their display name, one word
        of either ("Robin" for "Robin Lee"), or a handle they have used, with or without the @, case ignored."""
        want = " ".join(who.casefold().lstrip("@").split())

        def select() -> list[tuple[int, str]]:
            found = []
            for user_id, preferred, display, handle, handles in self._conn.execute(
                "SELECT telegram_user_id, preferred_name, display_name, current_handle, known_handles_json "
                "FROM people_identities WHERE telegram_user_id IS NOT NULL",
            ).fetchall():
                try:
                    known = json.loads(handles or "[]")
                except ValueError:
                    known = []
                names = {" ".join(str(n).casefold().split()) for n in (preferred, display) if n}
                words = {word for name in names for word in name.split()}
                tags = {str(h).casefold().lstrip("@") for h in (handle, *known) if h}
                if want and (want in names or want in words or want in tags):
                    found.append((int(user_id), (preferred or display or (f"@{handle}" if handle else "")).strip()))
            return found

        return await self._run(select)

    async def set_preferred_name(self, user_id: int, name: str) -> str | None:
        """Save the name this person goes by (what the People list and entity chips show) and return it as saved, or
        None when no one has that Telegram user ID. The profile path and display name stay as they are."""
        def update() -> str | None:
            with self._tx() as conn:
                cur = conn.execute(
                    "UPDATE people_identities SET preferred_name = ?, updated_at = ? WHERE telegram_user_id = ?",
                    (name, _now(), user_id),
                )
                if not cur.rowcount:
                    return None
                return conn.execute(
                    "SELECT preferred_name FROM people_identities WHERE telegram_user_id = ?", (user_id,),
                ).fetchone()[0]

        return await self._run(update)

    async def person_handle(self, user_id: int) -> str:
        def select() -> str:
            row = self._conn.execute(
                "SELECT current_handle FROM people_identities WHERE telegram_user_id = ?", (user_id,),
            ).fetchone()
            return (row[0] or "") if row else ""

        return await self._run(select)

    async def person_labels(self, user_id: int, *, preferred: bool = True) -> list[str]:
        """What one person goes by now: the name they go by, their display name and their handle (with the @), those they
        have. `preferred=False` leaves out the name the owner set for them, which only his DM knows them by."""
        return (await self.person_labels_many([user_id], preferred=preferred)).get(user_id, [])

    async def person_labels_many(self, user_ids: Iterable[int], *, preferred: bool = True) -> dict[int, list[str]]:
        """The same labels, in the same order, for a page of people. Missing identities have no entry."""
        ids = tuple(dict.fromkeys(user_ids))
        if not ids:
            return {}

        def select() -> dict[int, list[str]]:
            found = {}
            for start in range(0, len(ids), 500):
                batch = ids[start:start + 500]
                for user_id, name_set, display, handle in self._conn.execute(
                    "SELECT telegram_user_id, preferred_name, display_name, current_handle FROM people_identities "
                    f"WHERE telegram_user_id IN ({','.join('?' for _ in batch)})", batch,
                ):
                    names = (name_set if preferred else "", display, f"@{handle.lstrip('@')}" if handle else "")
                    found[user_id] = [name for name in names if name]
            return found

        return await self._run(select)

    async def add_owner_delivery(
        self, kind: str, source: int, text: str, reason: str, now: datetime,
        *, sender: int | None = None, msg_id: int | None = None, ask: dict[str, Any] | None = None,
    ) -> bool:
        """File an alert or a note for the owner's DM, within its limits. With `ask` (the fields of an `ask` item, as
        `dom.mind` gives them), the same transaction notes the item and links the delivery to it; a delivery the limits
        refuse still notes it, dropped, for the log."""
        def insert() -> bool:
            with self._tx() as conn:
                # One item per message: an ask already noted for it (a repeated update, or an alert before Dom's own
                # note) is not noted again, but the delivery goes or not by its own limits, as without items.
                noted = ask is not None and ask.get("source_msg_id") is not None and conn.execute(
                    "SELECT 1 FROM mind WHERE kind = 'ask' AND source_msg_chat_id = ? AND source_msg_id = ?",
                    (source, ask["source_msg_id"]),
                ).fetchone() is not None
                filed = self._owner_delivery(conn, kind, source, text, reason, now, sender, msg_id)
                if ask is not None and not noted:
                    item = self._insert_mind_item(conn, "ask", source, now, **ask)
                    if isinstance(filed, str):
                        conn.execute("UPDATE mind SET state = 'dropped', drop_reason = ? WHERE id = ?", (filed, item))
                    else:
                        conn.execute("UPDATE cross_chat SET mind_id = ? WHERE id = ?", (item, filed))
                return not isinstance(filed, str)

        return await self._run(insert)

    def _owner_delivery(
        self, conn: sqlite3.Connection, kind: str, source: int, text: str, reason: str, now: datetime,
        sender: int | None, msg_id: int | None,
    ) -> int | str:
        """The new delivery's id, or, in the owner's words, which limit refused it."""
        hour = (now - timedelta(hours=1)).isoformat()
        minutes = 15 if kind == "alert" else 10
        interval = (now - timedelta(minutes=minutes)).isoformat()
        at = now.isoformat()
        if self.owner_id is None or not self._is_chat_approved(str(source)) or source == self.owner_id:
            return "not sent: the chat is not approved"
        if kind == "alert" and source < 0 and (conn.execute(
            "SELECT 1 FROM messages WHERE chat_id = ? AND sender_user_id = ? AND role = 'user' "
            "AND is_bot = 0 AND julianday(created_at) > julianday(?) LIMIT 1",
            (str(source), self.owner_id, interval),
        ).fetchone()):
            return f"not sent: you wrote in this chat in the last {minutes} minutes"
        recent = conn.execute(
            "SELECT kind, source_chat_id, sender_user_id, created_at FROM cross_chat "
            "WHERE kind IN ('alert', 'owner_note') AND COALESCE(source_message, '') NOT LIKE 'question:%' AND created_at > ?", (hour,),
        ).fetchall()
        if len(recent) >= 6:
            return "not sent: six pings or notes to you in the last hour already"
        same = [row for row in recent if row["source_chat_id"] == source and row["kind"] == kind]
        if any(row["created_at"] > interval for row in same):
            return f"not sent: you were pinged about this chat in the last {minutes} minutes"
        if kind == "alert" and any(row["sender_user_id"] == sender for row in same):
            return "not sent: you were pinged about them in this chat in the last hour"
        row = conn.execute(
            "INSERT INTO cross_chat (kind, source_chat_id, target_chat_id, text, reason, sender_user_id, "
            "source_message, status, created_at, queued_at, updated_at, status_history) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?, ?, json_array(json_object('status', 'queued', 'at', ?))) "
            "ON CONFLICT DO NOTHING RETURNING id",
            (kind, source, self.owner_id, text, reason, sender,
             f"{source}:{msg_id}" if msg_id is not None else None, at, at, at, at),
        ).fetchone()
        return row[0] if row is not None else "not sent: you were already told about this message"

    def _cross_chat_send_count(self, day_start: str) -> int:
        """Messages to other chats sent today, against the day's ten. An opener Dom asked the owner about is left out:
        openers keep their own limits (`openers.max_per_day`, `between_chats.daily_budget`)."""
        return self._conn.execute(
            "SELECT COUNT(*) FROM cross_chat WHERE kind = 'message' AND "
            "((status = 'sent' AND updated_at >= ?) OR "
            "(status = 'dropped' AND drop_reason = 'may not have been sent' AND sending_at >= ?)) "
            f"AND NOT EXISTS (SELECT 1 FROM proposals p WHERE p.id = cross_chat.proposal_id AND {OPENER_BODY})",
            (day_start, day_start),
        ).fetchone()[0]

    def _pending_drafts(self, at: str) -> int:
        """The owner's own drafts for other chats still waiting (opener cards aside)."""
        return self._conn.execute(
            "SELECT COUNT(*) FROM proposals WHERE kind = 'cross_chat' AND status = 'pending' "
            f"AND julianday(created_at) > julianday(?) - 2.0 / 24 AND NOT {OPENER_BODY}", (at,),
        ).fetchone()[0]

    def _card_limit(self, at: str, day_start: str) -> str | None:
        """Why the owner's own drafts for other chats may file no card now. Opener cards are not counted: they have
        their own budget (`_opener_limit`), so they never take the places the owner's drafts need."""
        if self._pending_drafts(at) >= 3:
            return "There are already three messages waiting for the owner's OK."
        if self._cross_chat_send_count(day_start) >= 10:
            return "The daily limit for messages to other chats has been reached."
        return None

    def _opener_limit(self, at: str) -> str | None:
        """Why no opener card may be filed now: one waits already (one at a time, across chats), or the owner's own
        drafts fill their three places, and an opener yields to them."""
        if self._conn.execute(
            "SELECT 1 FROM proposals WHERE kind = 'cross_chat' AND status = 'pending' "
            f"AND julianday(created_at) > julianday(?) - 2.0 / 24 AND {OPENER_BODY}", (at,),
        ).fetchone():
            return "An opener card is already waiting for the owner."
        if self._pending_drafts(at) >= 3:
            return "The owner's own messages fill the waiting places."
        return None

    async def card_limit(self, at: str, day_start: str) -> str | None:
        """Why no card for another chat may be filed now (three waiting, the day's limit), or None."""
        return await self._run(self._card_limit, at, day_start)

    async def create_cross_chat_card(
        self, body: dict, at: str, day_start: str, *, auto_approved: bool = False, undo_seconds: int | None = None,
        mind_id: int | None = None, tally: OpenerTally | None = None,
    ) -> None:
        """File a message for another chat with the owner. `auto_approved` files it already approved and queued, with
        its own source so the Waiting page shows it went out without a card (the owner asked, and the checks were clean).
        `undo_seconds` holds that queued send back for the owner's window to cancel it. The history says "Queued":
        only the delivery worker's `sent` transition says it reached the chat. `mind_id` links it to the `ask` it
        answers (dom.mind), at most once per chat while an earlier answer is pending or sent; or to the `follow_up` it
        carries from a group to that person's own DM (dom.follow_ups), the one thing Dom files from a chat that is not
        the owner's. That item waits on this delivery (`_follow_delivery`). A body with `opener` is an opener Dom
        asks the owner about (K2): it has its own budget (`_opener_limit`), and needs its `tally`, checked and written in
        the same transaction, so a card filed always uses up the opener it is."""
        def create() -> None:
            source, target = body["source_chat_id"], body["target_chat_id"]
            with self._tx() as conn:
                follow_up = conn.execute(
                    "SELECT * FROM mind WHERE id = ? AND kind = 'follow_up'", (mind_id,),
                ).fetchone() if mind_id is not None else None
                if follow_up is not None:
                    if (follow_up["source_chat_id"], follow_up["target_chat_id"]) != (source, target) or source == target:
                        raise ValueError("A follow-up goes only from where it was said to the chat it was decided for.")
                    if follow_up["state"] != "acting":
                        raise ValueError("That follow-up is no longer waiting to be sent.")
                elif not self._is_owner_chat(source):
                    raise ValueError("Only the owner can publish messages to other chats.")
                if self._is_owner_chat(target):
                    raise ValueError("Choose a group or a friend's chat.")
                if self._resolve_chat_id(str(target)) != str(target) or not self._is_chat_approved(str(target)):
                    raise ValueError("That chat is no longer available. Choose it again.")
                opener = "opener" in body
                if opener and (auto_approved or mind_id is not None):
                    raise ValueError("An opener waits for the owner's card.")
                if opener != (tally is not None):
                    raise ValueError("An opener card, and only one, is filed with its tally.")
                counted: dict[str, str] = {}
                if tally is not None:
                    if not tally.asking():
                        raise ValueError("Openers there are no longer Ask first.")
                    for key, cap in tally.caps.items():
                        row = conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
                        day, _, count = (row[0] if row else "").partition("/")
                        sent = int(count) if day == tally.day and count.isdigit() else 0
                        if sent >= cap:
                            raise ValueError("The day's openers are used up.")
                        counted[key] = f"{tally.day}/{sent + 1}"
                if (full := self._opener_limit(at) if opener else self._card_limit(at, day_start)) is not None:
                    raise CrossChatFull(full)
                if undo_seconds is not None and conn.execute(
                    "SELECT COUNT(*) FROM cross_chat WHERE status = 'queued' AND send_after IS NOT NULL",
                ).fetchone()[0] >= MAX_PENDING_SENDS:
                    raise CrossChatFull("There are already three messages about to go out. Wait for them or let the owner cancel one.")
                if mind_id is not None and conn.execute(
                    "SELECT 1 FROM cross_chat WHERE mind_id = ? AND target_chat_id = ? AND status != 'dropped'",
                    (mind_id, target),
                ).fetchone():
                    raise ValueError("You already passed the owner's answer on to that chat.")
                status = "queued" if auto_approved else "awaiting_approval"
                # Until the owner is shown the preview `send_after` only carries the window's length (filing time plus
                # window); `set_cross_chat_preview` makes it the real time the send may go out.
                send_after = (datetime.fromisoformat(at) + timedelta(seconds=undo_seconds)).isoformat() if undo_seconds is not None else None
                body["item_id"] = conn.execute(
                    "INSERT INTO cross_chat (kind, source_chat_id, target_chat_id, text, reason, status, "
                    "created_at, updated_at, send_after, mind_id, status_history) VALUES ('message', ?, ?, ?, ?, ?, ?, ?, "
                    "?, ?, json_array(json_object('status', ?, 'at', ?))) RETURNING id",
                    (source, target, body["text"], body["reason"], status, at, at, send_after, mind_id, status, at),
                ).fetchone()[0]
                kind_label = "video note" if body.get("video_note") else "voice note" if body.get("voice") else "message"
                title = (
                    f'Start a conversation in "{body["target_title"]}"' if opener
                    else f'Send a {kind_label} to "{body["target_title"]}"'
                )
                proposal_source = UNDO_SENT_SOURCE if undo_seconds is not None else AUTO_SENT_SOURCE if auto_approved else "message_chat"
                proposal_row = conn.execute(
                    "INSERT INTO proposals (kind, title, body_json, source, created_at, status, decided_at) "
                    "VALUES ('cross_chat', ?, ?, ?, ?, ?, ?) RETURNING id",
                    (title, json.dumps(body), proposal_source, at,
                     "approved" if auto_approved else "pending", at if auto_approved else None),
                ).fetchone()
                proposal_id = proposal_row[0]
                if asked_question := body.get("question"):
                    self.add_question(conn, body["item_id"], target, asked_question, at)
                # read after the insert: RETURNING shows the row before the AFTER INSERT trigger gave it its public id
                proposal_ref = conn.execute("SELECT public_id FROM proposals WHERE id = ?", (proposal_id,)).fetchone()[0]
                conn.execute("UPDATE cross_chat SET proposal_id = ? WHERE id = ?", (proposal_id, body["item_id"]))
                bind_effect(conn, "message_chat", body["item_id"], {"target_title": body["target_title"]})
                if follow_up is not None:
                    shown = "shown to the owner first, in his DM"
                    conn.execute(
                        "UPDATE mind SET state = 'waiting', updated_at = ?, "
                        "why = substr(CASE WHEN why = '' THEN ? ELSE why || '; ' || ? END, 1, 600) WHERE id = ?",
                        (at, shown, shown, mind_id),
                    )
                # Auto-approved only means queued: the worker's own `sent` transition says when it was delivered.
                if undo_seconds is not None:
                    asked = ", with no card because you asked for it" if body.get("asked_by_owner") else ""
                    event = f"Queued #{proposal_ref} to send in {undo_seconds} s unless you cancel it{asked}: {title}"
                elif auto_approved:
                    event = f"Queued #{proposal_ref} without a card: {title}"
                else:
                    event = f"Proposed #{proposal_ref}: {title}"
                self._insert_owner_event(conn, event, at)
                if tally is not None:
                    self._write_kv(conn, {**tally.marks, **counted})
            self._append_owner_event_transcript(event, at)

        await self._run(create)

    async def drop_waiting_openers(self, scope: str, at: str, why: str) -> int:
        """Drop the opener cards for `scope` (group or friend_dm) still waiting for the owner, and close their cards
        with `why` (an opener switched off). Nothing goes out for them; their approval is refused as not pending."""
        def drop() -> int:
            events = []
            with self._tx() as conn:
                rows = conn.execute(
                    "SELECT c.id, c.proposal_id, c.text, c.target_chat_id, json_extract(p.body_json, '$.target_title') "
                    "AS title FROM cross_chat c JOIN proposals p ON p.id = c.proposal_id "
                    "WHERE c.status = 'awaiting_approval' AND p.status = 'pending' "
                    f"AND {OPENER_BODY} AND json_extract(p.body_json, '$.opener.scope') = ?", (scope,),
                ).fetchall()
                for row in rows:
                    conn.execute(
                        "UPDATE cross_chat SET status = 'dropped', drop_reason = ?, updated_at = ?, "
                        "status_history = json_insert(status_history, '$[#]', json_object('status', 'dropped', 'at', ?)) "
                        "WHERE id = ?", (why, at, at, row["id"]),
                    )
                    conn.execute(
                        "UPDATE proposals SET status = 'expired', decided_at = ?, "
                        "body_json = json_set(body_json, '$.closed', ?) WHERE id = ? AND status = 'pending'",
                        (at, why, row["proposal_id"]),
                    )
                    title = row["title"] or str(row["target_chat_id"])
                    events.append(f'Delivery to "{title}" dropped ({why}): {" ".join(row["text"].split())[:80]}')
                for event in events:
                    self._insert_owner_event(conn, event, at)
            for event in events:
                self._append_owner_event_transcript(event, at)
            return len(rows)

        return await self._run(drop)

    async def pending_cross_chat_sends(self) -> list[dict[str, Any]]:
        """Messages waiting out their undo window, soonest first."""
        return await self._all(
            "SELECT c.*, p.body_json AS proposal_body_json FROM cross_chat c LEFT JOIN proposals p ON c.proposal_id = p.id "
            "WHERE c.status = 'queued' AND c.send_after IS NOT NULL ORDER BY c.send_after, c.id",
        )

    async def cancel_cross_chat_send(self, item_id: int, at: str) -> str:
        """Cancel a send still inside its undo window. Answers what became of it: `cancelled`, or why it was not
        (`cancelled before`, `sent`, `sending`, `card`, `unknown`). The status change is the one atomic step, so a
        cancel and the worker's delivery claim cannot both win."""
        def cancel() -> str:
            with self._tx() as conn:
                row = conn.execute(
                    "SELECT c.*, (SELECT title FROM chats WHERE chat_id = CAST(c.target_chat_id AS TEXT)) AS target_title "
                    "FROM cross_chat c WHERE c.id = ?", (item_id,),
                ).fetchone()
                if row is None or row["kind"] != "message":
                    return "unknown"
                if row["status"] != "queued" or row["send_after"] is None:
                    if row["status"] == "dropped":
                        return "cancelled before" if row["drop_reason"] == "cancelled" else "unknown"
                    return {"sent": "sent", "sending": "sending", "awaiting_approval": "card"}.get(
                        row["status"], "sending" if row["status"] == "queued" else "unknown",
                    )
                conn.execute(
                    "UPDATE cross_chat SET status = 'dropped', drop_reason = 'cancelled', updated_at = ?, "
                    "status_history = json_insert(status_history, '$[#]', json_object('status', 'dropped', 'at', ?)) WHERE id = ?",
                    (at, at, item_id),
                )
                conn.execute(
                    "UPDATE proposals SET status = 'rejected', decided_at = ? WHERE id = ? AND status = 'approved'",
                    (at, row["proposal_id"]),
                )
                self._follow_question(conn, item_id, "queued", "dropped", "cancelled", None, at)
                if row["mind_id"] is not None:  # an ask waits for another try; a follow-up is over
                    self._follow_delivery(conn, row["mind_id"], "message", "dropped", "cancelled", at)
                title = row["target_title"] or str(row["target_chat_id"])
                event = f'Cancelled the send to "{title}": {" ".join(row["text"].split())[:80]}'
                self._insert_owner_event(conn, event, at)
            self._append_owner_event_transcript(event, at)
            return "cancelled"

        return await self._run(cancel)

    async def demote_cross_chat_send(self, item_id: int, at: str, why: str) -> bool:
        """Turn a pending send that must not go out by itself into the usual approval card."""
        def demote() -> bool:
            with self._tx() as conn:
                row = conn.execute(
                    "SELECT c.*, p.body_json AS proposal_body_json FROM cross_chat c LEFT JOIN proposals p ON c.proposal_id = p.id "
                    "WHERE c.id = ? AND c.status = 'queued' AND c.send_after IS NOT NULL", (item_id,),
                ).fetchone()
                if row is None:
                    return False
                conn.execute(
                    "UPDATE cross_chat SET status = 'awaiting_approval', send_after = NULL, card_claimed_at = NULL, "
                    "updated_at = ?, status_history = json_insert(status_history, '$[#]', json_object('status', "
                    "'awaiting_approval', 'at', ?)) WHERE id = ?", (at, at, item_id),
                )
                conn.execute(
                    "UPDATE proposals SET status = 'pending', decided_at = NULL, source = ?, created_at = ? WHERE id = ?",
                    (CARD_AFTER_UNDO_SOURCE, at, row["proposal_id"]),
                )
                title = json.loads(row["proposal_body_json"]).get("target_title") or str(row["target_chat_id"])
                event = f'The send to "{title}" was not sent by itself ({why}), so it waits for your OK as #{self._public_id_in(conn, "p", row["proposal_id"])}'
                self._insert_owner_event(conn, event, at)
            self._append_owner_event_transcript(event, at)
            return True

        return await self._run(demote)

    async def claim_cross_chat_preview(self, item_id: int, at: str) -> dict[str, Any] | None:
        """Take the one chance to show the owner a pending send's preview; None when it was taken or the send is over."""
        def claim() -> dict[str, Any] | None:
            with self._tx() as conn:
                row = conn.execute(
                    "SELECT c.*, p.body_json AS proposal_body_json FROM cross_chat c LEFT JOIN proposals p ON c.proposal_id = p.id "
                    "WHERE c.id = ? AND c.status = 'queued' AND c.send_after IS NOT NULL AND c.card_claimed_at IS NULL",
                    (item_id,),
                ).fetchone()
                if row is None:
                    return None
                conn.execute("UPDATE cross_chat SET card_claimed_at = ? WHERE id = ?", (at, item_id))
                return dict(row)

        return await self._run(claim)

    async def set_cross_chat_preview(self, item_id: int, message_id: int | None, shown_at: str | None = None) -> None:
        """Record the owner's preview message (None clears it once it is settled). Showing it starts the undo window:
        `send_after` becomes `shown_at` plus the window the draft was filed with, so a send is never due before its
        preview reached the owner and the whole window has passed."""
        def record() -> None:
            with self._tx() as conn:
                row = conn.execute(
                    "SELECT created_at, send_after FROM cross_chat WHERE id = ? AND status = 'queued' AND send_after IS NOT NULL",
                    (item_id,),
                ).fetchone()
                send_after = None
                if message_id is not None and shown_at is not None and row is not None:
                    window = datetime.fromisoformat(row["send_after"]) - datetime.fromisoformat(row["created_at"])
                    send_after = (datetime.fromisoformat(shown_at) + window).isoformat()
                conn.execute(
                    "UPDATE cross_chat SET preview_msg_id = ?, send_after = COALESCE(?, send_after) WHERE id = ?",
                    (message_id, send_after, item_id),
                )

        await self._run(record)

    async def finished_cross_chat_previews(self) -> list[dict[str, Any]]:
        """Previews whose send is no longer pending, so their Cancel button must become the outcome."""
        return await self._all(
            "SELECT id, preview_msg_id, status, drop_reason, sent_msg_id FROM cross_chat WHERE preview_msg_id IS NOT NULL "
            "AND status IN ('sent', 'dropped', 'awaiting_approval')",
        )

    async def cross_chat_item(self, item_id: int) -> dict[str, Any] | None:
        """One row of the queue, as `cross_chat_items` gives it, however old."""
        rows = await self.cross_chat_items(item_id=item_id)
        return rows[0] if rows else None

    async def cross_chat_items(self, *, work: bool = False, item_id: int | None = None) -> list[dict[str, Any]]:
        def select() -> list[dict[str, Any]]:
            predicate = "WHERE c.status IN ('awaiting_approval', 'queued', 'sending')" if work else ""
            order = "ORDER BY c.created_at, c.id" if work else "ORDER BY c.created_at DESC, c.id DESC LIMIT 20"
            params: tuple = ()
            if item_id is not None:
                predicate, order, params = "WHERE c.id = ?", "", (item_id,)
            return [dict(row) for row in self._conn.execute(
                "SELECT c.*, json_extract(c.status_history, '$[#-1].retry_at') AS retry_at, "
                "p.status AS approval_status, p.created_at AS card_created_at, p.body_json AS proposal_body_json, "
                "(SELECT title FROM chats WHERE chat_id = CAST(c.target_chat_id AS TEXT)) AS target_title, "
                "(SELECT shadow FROM mind WHERE id = c.mind_id) AS mind_shadow, "
                "(SELECT state FROM mind WHERE id = c.mind_id) AS mind_state, "
                "(SELECT expires_at FROM mind WHERE id = c.mind_id) AS mind_expires_at "
                f"FROM cross_chat c LEFT JOIN proposals p ON c.proposal_id = p.id {predicate} {order}", params,
            )]

        return await self._run(select)

    async def claim_cross_chat_card(self, item_id: int, at: str) -> dict[str, Any] | None:
        def claim() -> dict[str, Any] | None:
            with self._tx() as conn:
                row = conn.execute(
                    "SELECT p.* FROM cross_chat c JOIN proposals p ON c.proposal_id = p.id "
                    "WHERE c.id = ? AND c.status = 'awaiting_approval' AND p.status = 'pending' "
                    "AND c.card_claimed_at IS NULL AND julianday(p.created_at) > julianday(?) - 2.0 / 24",
                    (item_id, at),
                ).fetchone()
                if row is None:
                    return None
                conn.execute("UPDATE cross_chat SET card_claimed_at = ? WHERE id = ?", (at, item_id))
                return dict(row)

        return await self._run(claim)

    async def change_cross_chat(
        self, item_id: int, before: str, after: str, at: str, *, target: int | None = None,
        day_start: str | None = None, reason: str | None = None, sent_msg_id: int | None = None,
        text: str | None = None, quiet: bool = False, note: str | None = None, held: bool = False,
        retry_at: str | None = None,
    ) -> bool:
        """Move one delivery from `before` to `after`. `held` (a drop that is a wait): the follow-up it carries goes back
        to waiting for its moment instead of being dropped with it. `text` replaces what it says (a ping sent in Dom's own words);
        `quiet` adds no note to the owner's DM (it is there already, as Dom's own message); `note` is the note to add
        instead of the row's own (the fixed lines of several pings sent as one message)."""
        def change() -> bool:
            event = None
            with self._tx() as conn:
                row = conn.execute(
                    "SELECT c.*, json_extract(c.status_history, '$[#-1].retry_at') AS retry_at, "
                    "p.status AS approval_status, p.created_at AS card_created_at, "
                    f"COALESCE({OPENER_BODY}, 0) AS opener, p.body_json AS approved_body, "
                    "(SELECT title FROM chats WHERE chat_id = CAST(c.target_chat_id AS TEXT)) AS target_title "
                    "FROM cross_chat c LEFT JOIN proposals p ON c.proposal_id = p.id WHERE c.id = ? AND c.status = ?",
                    (item_id, before),
                ).fetchone()
                if row is None or (target is not None and target != row["target_chat_id"]):
                    return False
                if after == "sending" and row["retry_at"] and datetime.fromisoformat(at) < datetime.fromisoformat(row["retry_at"]):
                    return False  # even a worker holding a stale queue row must respect Telegram's wait
                if after == "sending" and row["send_after"] is not None and (
                    row["preview_msg_id"] is None or datetime.fromisoformat(at) < datetime.fromisoformat(row["send_after"])
                ):
                    return False  # the owner was not shown it yet, or it is still inside his undo window
                status, why = after, reason
                if status == "sending":
                    if not self._is_chat_approved(str(row["target_chat_id"])):
                        status, why = "dropped", "chat gone"
                    elif row["kind"] == "message":
                        if row["approval_status"] != "approved":
                            status, why = "dropped", "refused"
                        # The card's own clock, as its display and approval use (`CrossChat.expired`): a card filed
                        # again after an outage starts a fresh lifetime.
                        elif datetime.fromisoformat(at) - datetime.fromisoformat(
                            row["card_created_at"] or row["created_at"]
                        ) >= timedelta(hours=2):
                            status, why = "dropped", "expired"
                        elif not _approved_cross_chat_payload(row, text):
                            status, why = "dropped", "message changed after approval"
                        elif day_start is not None and not row["opener"] and self._cross_chat_send_count(day_start) >= 10:
                            status, why = "dropped", "daily limit"
                if status == "dropped":
                    title = row["target_title"] or str(row["target_chat_id"])
                    words = " ".join(row["text"].split())[:80]
                    event = f'Delivery to "{title}" dropped ({why}): {words}'
                    if why == "may not have been sent" and row["kind"] == "message":
                        event = f'I can\'t confirm delivery to "{title}" (may not have been sent). I haven\'t resent it: {words}'
                    if why == "expired":
                        conn.execute(
                            "UPDATE proposals SET status = 'expired', decided_at = ? "
                            "WHERE id = ? AND status IN ('pending', 'approved')", (at, row["proposal_id"]),
                        )
                elif status == "sent":
                    if row["kind"] == "alert":
                        event = row["text"]
                    elif row["kind"] == "message":
                        title = row["target_title"] or str(row["target_chat_id"])
                        event = f'Sent to "{title}": {row["text"][:80]}'
                conn.execute(
                    "UPDATE cross_chat SET status = ?, updated_at = ?, drop_reason = ?, sent_msg_id = ?, "
                    "queued_at = CASE WHEN ? = 'queued' THEN COALESCE(queued_at, ?) ELSE queued_at END, "
                    "sending_at = CASE WHEN ? = 'sending' THEN ? ELSE sending_at END, "
                    "send_after = CASE WHEN ? = 'queued' THEN NULL ELSE send_after END, "
                    "status_history = json_insert(status_history, '$[#]', json_object('status', ?, 'at', ?)) WHERE id = ?",
                    (status, at, why, sent_msg_id, status, at, status, at, status, status, at, item_id),
                )
                if retry_at and status == "queued":
                    # Persist the delay on this transition only. send_after is reserved for undo previews.
                    conn.execute(
                        "UPDATE cross_chat SET status_history = json_set(status_history, '$[#-1].retry_at', ?) WHERE id = ?",
                        (retry_at, item_id),
                    )
                if text is not None:
                    conn.execute("UPDATE cross_chat SET text = ? WHERE id = ?", (text, item_id))
                # Never copy an undelivered private note (or a former owner's
                # send) into the current owner's event history or transcript.
                if quiet or (status == "dropped" and row["kind"] == "owner_note") or (
                    row["kind"] == "message" and row["source_chat_id"] != self.owner_id
                    and row["approved_body"] and any(
                        key in row["approved_body"] for key in ('"mail_grant"', '"question"')
                    )
                ):
                    event = None
                elif note is not None and event is not None:
                    event = note
                if event and self.owner_id is not None:
                    self._insert_owner_event(conn, event, at)
                if row["kind"] == "message" and status in ("sent", "dropped"):
                    self._follow_question(conn, item_id, before, status, why, sent_msg_id, at)
                if row["mind_id"] is not None and status in ("sent", "dropped"):
                    self._follow_delivery(conn, row["mind_id"], row["kind"], status, why, at, held=held)
            if event:
                self._append_owner_event_transcript(event, at)
            return status == after

        return await self._run(change)

    @staticmethod
    def _follow_delivery(
        conn: sqlite3.Connection, item_id: int, kind: str, status: str, why: str | None, at: str, *, held: bool = False,
    ) -> None:
        """An item follows the delivery that carries it: a ping that reached the owner waits for his answer; one that
        did not is dropped with the delivery's reason. The owner's answer, once it reached the asking chat, closes the
        ask; one that did not go (cancelled, refused) leaves it waiting for another try."""
        mind = conn.execute("SELECT kind FROM mind WHERE id = ?", (item_id,)).fetchone() if kind == "message" else None
        if mind is not None and mind[0] == "news":
            # news on a card: done once it reached the chat, dropped when the owner said no or it could not go
            done = status == "sent"
            conn.execute(
                "UPDATE mind SET state = ?, drop_reason = CASE WHEN ? THEN drop_reason ELSE ? END, updated_at = ?, "
                "why = substr(CASE WHEN why = '' THEN ? ELSE why || '; ' || ? END, 1, 600) "
                "WHERE id = ? AND state IN ('acting', 'waiting')",
                ("done" if done else "dropped", done, why or "not sent", at, *(["passed on"] * 2 if done else
                 [f"not sent: {why or 'not sent'}"] * 2), item_id),
            )
            return
        if mind is not None and mind[0] == "follow_up":
            # A follow-up carried to someone's own DM ends with its delivery: done once it went out (when, for the
            # once-in-three-days rule), else dropped with why (cancelled, refused on its card, a check at the send).
            if status == "sent":
                conn.execute(
                    "UPDATE mind SET state = 'done', updated_at = ?, due_at = ?, "
                    "why = substr(CASE WHEN why = '' THEN ? ELSE why || '; ' || ? END, 1, 600) "
                    "WHERE id = ? AND state IN ('open', 'acting', 'waiting')",
                    (at, at, FOLLOWED_UP_IN_DM, FOLLOWED_UP_IN_DM, item_id),
                )
            elif held:  # its moment closed during the owner's preview: it waits for the next, like a direct one
                note = why or "held back"
                conn.execute(
                    "UPDATE mind SET state = 'acting', waited_at = ?, "
                    "why = substr(CASE WHEN why = '' THEN ? ELSE why || '; ' || ? END, 1, 600) "
                    "WHERE id = ? AND state = 'waiting'",
                    (at, note, note, item_id),
                )
            else:
                why = f"not sent: {why or 'not sent'}"
                conn.execute(
                    "UPDATE mind SET state = 'dropped', drop_reason = ?, updated_at = ?, "
                    "why = substr(CASE WHEN why = '' THEN ? ELSE why || '; ' || ? END, 1, 600) "
                    "WHERE id = ? AND state IN ('open', 'acting', 'waiting')",
                    (why, at, why, why, item_id),
                )
            return
        if kind == "message":
            if status == "sent":
                conn.execute(
                    "UPDATE mind SET state = 'done', updated_at = ?, "
                    "why = substr(CASE WHEN why = '' THEN ? ELSE why || '; ' || ? END, 1, 600) "
                    "WHERE id = ? AND state IN ('open', 'acting', 'waiting')",
                    (at, ANSWER_PASSED, ANSWER_PASSED, item_id),
                )
            return
        if status == "sent":
            state = "waiting" if kind in ("alert", "owner_note") else "done"
            conn.execute(
                "UPDATE mind SET state = ?, updated_at = ? WHERE id = ? AND state IN ('open', 'acting')", (state, at, item_id),
            )
        else:
            conn.execute(
                "UPDATE mind SET state = 'dropped', drop_reason = ?, updated_at = ? WHERE id = ? "
                "AND state IN ('open', 'acting')", (why or "not sent", at, item_id),
            )

    async def claim_unsend(self, item_id: int, at: datetime) -> tuple[str, dict[str, Any] | None]:
        """Take a sent message back: mark it unsent, once, if Telegram still lets a bot delete it. Answers `claimed`
        with the row, or why not (`unsent before`, `too old`, `not sent`, `unknown`)."""
        def claim() -> tuple[str, dict[str, Any] | None]:
            with self._tx() as conn:
                row = conn.execute(
                    "SELECT c.*, (SELECT title FROM chats WHERE chat_id = CAST(c.target_chat_id AS TEXT)) AS target_title "
                    "FROM cross_chat c WHERE c.id = ? AND c.kind = 'message'", (item_id,),
                ).fetchone()
                if row is None:
                    return "unknown", None
                if row["unsent_at"] is not None:
                    return "unsent before", None
                if row["status"] != "sent" or row["sent_msg_id"] is None:
                    return "not sent", None
                if at - datetime.fromisoformat(row["updated_at"]) >= UNSEND_WINDOW:
                    return "too old", None
                conn.execute("UPDATE cross_chat SET unsent_at = ? WHERE id = ?", (_iso(at), item_id))
                return "claimed", dict(row)

        return await self._run(claim)

    async def finish_unsend(self, item_id: int, at: datetime, *, deleted: bool) -> None:
        """After the delete: tell the owner's DM it was taken back, or give the claim back when Telegram refused."""
        def finish() -> None:
            with self._tx() as conn:
                row = conn.execute(
                    "SELECT c.*, (SELECT title FROM chats WHERE chat_id = CAST(c.target_chat_id AS TEXT)) AS target_title "
                    "FROM cross_chat c WHERE c.id = ?", (item_id,),
                ).fetchone()
                if row is None:
                    return
                if not deleted:
                    conn.execute("UPDATE cross_chat SET unsent_at = NULL WHERE id = ?", (item_id,))
                    return
                conn.execute(
                    "UPDATE cross_chat SET status_history = json_insert(status_history, '$[#]', "
                    "json_object('status', 'unsent', 'at', ?)) WHERE id = ?", (_iso(at), item_id),
                )
                if row["mind_id"] is not None:
                    conn.execute(
                        "UPDATE mind SET updated_at = ?, why = substr(CASE WHEN why = '' THEN ? ELSE why || '; ' || ? END, "
                        "1, 600) WHERE id = ?", (_iso(at), "the owner unsent it", "the owner unsent it",
                                                 row["mind_id"]),
                    )
                conn.execute(  # the question went with its message
                    "UPDATE questions SET state = 'cancelled', updated_at = ? "
                    "WHERE delivery_id = ? AND state IN ('open', 'withheld')", (_iso(at), item_id),
                )
                title = row["target_title"] or str(row["target_chat_id"])
                event = f'Unsent the message to "{title}": {" ".join(row["text"].split())[:80]}'
                if self.owner_id is not None:
                    self._insert_owner_event(conn, event, _iso(at))
            if self.owner_id is not None:
                self._append_owner_event_transcript(event, _iso(at))

        await self._run(finish)

    async def prune_cross_chat(self, before: datetime) -> None:
        """Drop old finished messages to other chats. An undo send's proposal has no other record of how it ended, so
        its outcome (sent, or dropped and why) is copied into the proposal's body first, in the same transaction."""
        cutoff = before.astimezone(timezone.utc).isoformat()

        def prune() -> None:
            with self._tx() as conn:
                for row in conn.execute(
                    "SELECT p.id, p.body_json, c.status, c.drop_reason FROM cross_chat c JOIN proposals p "
                    "ON p.id = c.proposal_id WHERE c.created_at < ? AND c.status IN ('sent', 'dropped') AND p.source = ?",
                    (cutoff, UNDO_SENT_SOURCE),
                ).fetchall():
                    body = json.loads(row["body_json"] or "{}")
                    body["send_outcome"] = {"status": row["status"], "drop_reason": row["drop_reason"]}
                    conn.execute("UPDATE proposals SET body_json = ? WHERE id = ?", (json.dumps(body), row["id"]))
                conn.execute("DELETE FROM cross_chat WHERE created_at < ? AND status IN ('sent', 'dropped')", (cutoff,))
                conn.execute(
                    "DELETE FROM questions WHERE updated_at < ? AND state NOT IN ('filed', 'open', 'withheld')", (cutoff,),
                )

        await self._run(prune)

    async def create_proposal(
        self, kind: str, title: str, body: dict, source: str, at: str, *, since: str | None = None,
        before_insert: Callable[[sqlite3.Connection], None] | None = None,
    ) -> int | None:
        """Save a proposal. Serialize request checks and insertion with other writers, including after a restart."""
        def insert() -> int | None:
            with self._tx() as conn:
                if kind == "memory_edit" and (request := body.get("request")) is not None:
                    if correction_card(conn, request["message"], request["key"]) is not None:
                        return None
                if before_insert is not None:
                    before_insert(conn)
                revision = kind == "desktop_task" and "revision" in body
                if revision:
                    self._revise_desktop(conn, body, reserve=True)
                    body_for_card = body | {"revision": body["revision"] | {"version": body["revision"]["version"] + 1}}
                else:
                    body_for_card = body
                row = conn.execute(
                    "INSERT INTO proposals (kind, title, body_json, source, created_at) "
                    "SELECT ?, ?, ?, ?, ? WHERE ? IS NULL OR NOT EXISTS "
                    "(SELECT 1 FROM proposals WHERE kind = ? AND source = ? AND created_at > ?) RETURNING id",
                    (kind, title, json.dumps(body_for_card), source, at, since, kind, source, since),
                ).fetchone()
                if revision and row:
                    bind_effect(conn, "desktop_revision", row["id"], {"card": True, "ref": body["revision"]["ref"]})
            return row["id"] if row else None

        return await self._run(insert)

    async def update_proposal_cards(self, key: str, changes: dict[str, list[int]], *, remove: bool = False) -> None:
        def update() -> None:
            with self._tx() as conn:
                row = conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
                try:
                    cards = json.loads(row[0] or "{}") if row else {}
                except ValueError:
                    cards = {}
                if not isinstance(cards, dict):
                    cards = {}
                for proposal, ids in changes.items():
                    old = cards.get(proposal, [])
                    current = [mid for mid in old if mid not in ids] if remove else list(dict.fromkeys([*old, *ids]))
                    if current:
                        cards[proposal] = current
                    else:
                        cards.pop(proposal, None)
                self._write_kv(conn, {key: json.dumps(cards)})

        await self._run(update)

    def _reviewable(self, row: sqlite3.Row) -> dict[str, Any]:
        """A proposal row with the revision a decision on it must bring back (dom/review.py)."""
        return {**dict(row), "revision": proposal_revision(self._conn, row)}

    async def pending_proposals(self, kind: str | None = None) -> list[dict[str, Any]]:
        """The waiting proposals, oldest first: every kind, or only `kind`."""
        where, args = ("status = 'pending' AND kind = ?", (kind,)) if kind else ("status = 'pending'", ())
        return await self._run(lambda: [
            self._reviewable(row) for row in self._conn.execute(f"SELECT * FROM proposals WHERE {where} ORDER BY id", args)
        ])

    async def rejected_import_facts(self) -> list[str]:
        """The text of every imported fact the owner rejected (`import:<service>` sources), for the import's skip check."""
        return [fact["text"] for fact in await self.import_facts("rejected")]

    async def import_facts(self, status: str) -> list[dict[str, str]]:
        """Every imported fact (`import:<service>` sources) with this status, oldest first: its text and source."""
        def select() -> list[dict[str, str]]:
            facts = []
            for row in self._conn.execute(
                "SELECT body_json, source FROM proposals WHERE kind = 'memory_fact' AND status = ? "
                "AND source LIKE 'import:%' ORDER BY id",
                (status,),
            ):
                text = json.loads(row["body_json"]).get("text")
                if isinstance(text, str):
                    facts.append({"text": text, "source": row["source"]})
            return facts

        return await self._run(select)

    async def message_media(self, ids: list[int]) -> dict[int, tuple[str, str | None]]:
        """Each message's role and media, by row id: what a dashboard line needs to show media Dom made as its kind."""
        if not ids:
            return {}
        marks = ",".join("?" * len(ids))
        return await self._run(lambda: {
            row["id"]: (row["role"], row["media_json"])
            for row in self._conn.execute(f"SELECT id, role, media_json FROM messages WHERE id IN ({marks})", ids)
        })

    async def proposal_statuses(self, ids: list[int]) -> dict[int, str]:
        if not ids:
            return {}
        marks = ",".join("?" * len(ids))
        return await self._run(lambda: {
            row["id"]: row["status"]
            for row in self._conn.execute(
                # A note edit closed without a decision answers why (`close_proposal`) rather than "expired".
                "SELECT id, CASE WHEN status = 'expired' AND kind = 'memory_edit' AND json_valid(body_json) "
                "THEN COALESCE(json_extract(body_json, '$.closed'), status) "
                # An opener card whose switch was turned off while it waited (`drop_waiting_openers`).
                # A plugin card or a build's start card a newer version replaced (`Proposals._earlier_versions`).
                "WHEN status = 'expired' AND kind IN ('plugin', 'desktop_task') AND json_valid(body_json) "
                "AND json_extract(body_json, '$.closed') = 'superseded' THEN 'superseded' "
                "WHEN status = 'expired' AND kind = 'cross_chat' AND json_valid(body_json) "
                "AND json_extract(body_json, '$.closed') = 'switched off' THEN 'switched_off' "
                # A reminder card turned into a job card was not turned down.
                "WHEN status = 'rejected' AND kind = 'reminder' AND json_valid(body_json) "
                "AND json_extract(body_json, '$.became_job') IS NOT NULL THEN 'became_job' ELSE status END AS status "
                f"FROM proposals WHERE id IN ({marks})", ids,
            )
        })

    async def close_proposal(self, proposal_id: int, closed: str, at: str) -> bool:
        """Settle a pending proposal nobody decided, because it was replaced or can no longer apply: status
        `expired`, with `closed` in its body saying why. False when it isn't pending."""
        return await self._run(lambda: self._conn.execute(
            "UPDATE proposals SET status = 'expired', decided_at = ?, body_json = json_set(body_json, '$.closed', ?) "
            "WHERE id = ? AND status = 'pending' AND json_valid(body_json)", (at, closed, proposal_id),
        ).rowcount == 1)

    async def has_recent_proposal(self, kind: str, source: str, since: str) -> bool:
        return await self._run(lambda: self._conn.execute(
            "SELECT 1 FROM proposals WHERE kind = ? AND source = ? AND created_at > ? LIMIT 1",
            (kind, source, since),
        ).fetchone() is not None)

    async def decide_proposal(
        self, proposal_id: int, status: str, at: str, apply: Callable[[str, dict], None],
        *, kv: tuple[str, Callable[[str | None], str]] | None = None, revision: Revision,
    ) -> bool:
        """Decide a pending proposal. With `kv` (a key and how to change its value), an approval also rewrites that kv
        row in the same transaction, so the two happen together or not at all. `revision` is the version the owner
        reviewed: compared with the proposal inside the claim's transaction, so a proposal that changed since raises
        `ReviewChanged` and nothing is written."""
        def decide() -> bool:
            # The check, the claim and the decision share a transaction. A refused file edit rolls back the claim.
            with self._tx() as conn:
                check_proposal(conn, proposal_id, revision)
                row = conn.execute(
                    "UPDATE proposals SET status = ?, decided_at = ? WHERE id = ? AND status = 'pending' "
                    "RETURNING kind, body_json",
                    (status, at, proposal_id),
                ).fetchone()
                if row and status == "approved":
                    apply(row["kind"], json.loads(row["body_json"]))
                    if kv is not None:
                        key, update = kv
                        self._write_kv(conn, {key: update(self._kv_get(key))})
                event = f"{status.capitalize()} proposal #{self._public_id_in(conn, 'p', proposal_id)}" if row and row["kind"] == "cross_chat" else None
                if event and self.owner_id is not None:
                    self._insert_owner_event(conn, event, at)
            if event:
                self._append_owner_event_transcript(event, at)
            return row is not None

        return await self._run(decide)

    async def expire_proposals(self, before: str, at: str, *, desktop_before: str) -> list[dict[str, Any]]:
        """Expire waiting proposals. Desktop approvals have a shorter lifetime and cross-chat handles its own."""
        return await self._run(lambda: [dict(row) for row in self._conn.execute(
            "UPDATE proposals SET status = 'expired', decided_at = ? WHERE status = 'pending' AND kind != 'cross_chat' "
            "AND (created_at < ? OR (kind = 'desktop_task' AND created_at <= ?)) "
            "RETURNING id, kind, body_json", (at, before, desktop_before),
        )])

    async def get_proposal(self, proposal_id: int) -> dict[str, Any] | None:
        def select() -> dict[str, Any] | None:
            row = self._conn.execute("SELECT * FROM proposals WHERE id = ?", (proposal_id,)).fetchone()
            return self._reviewable(row) if row is not None else None

        return await self._run(select)

    # A settled proposal is one decided and no longer waiting for anything: an undo send still inside its window is
    # approved from the moment it is filed, but it is on the Waiting list until it has gone out or been cancelled.
    # `send_status` and `send_drop_reason` carry how a message to another chat ended.
    _SETTLED = (
        "SELECT p.*, c.status AS send_status, c.drop_reason AS send_drop_reason FROM proposals p "
        "LEFT JOIN cross_chat c ON c.proposal_id = p.id WHERE p.status != 'pending' "
        "AND NOT (p.source = ? AND COALESCE(c.status, '') IN ('queued', 'sending'))"
    )

    async def settled_proposals(self, limit: int = 50) -> list[dict[str, Any]]:
        return await self._run(lambda: [
            dict(row) for row in self._conn.execute(
                self._SETTLED + " ORDER BY COALESCE(p.decided_at, p.created_at) DESC, p.id DESC LIMIT ?",
                (UNDO_SENT_SOURCE, limit),
            )
        ])

    async def get_settled_proposal(self, proposal_id: int) -> dict[str, Any] | None:
        return await self._one(self._SETTLED + " AND p.id = ?", (UNDO_SENT_SOURCE, proposal_id))

    async def delete_settled_proposal(
        self, proposal_id: int, expected_created_at: str, event_text: str, event_at: str, *, cards_key: str = "proposal-cards",
    ) -> str:
        """Verify identity and delete a settled proposal + card reference + record owner event in one tx."""
        def delete() -> str:
            with self._tx() as conn:
                row = conn.execute("SELECT * FROM proposals WHERE id = ?", (proposal_id,)).fetchone()
                if row is None:
                    return "not_found"
                if row["status"] == "pending":
                    return "pending"
                if not stamp_matches(row["created_at"], expected_created_at):
                    return "stale"
                if row["kind"] == "cross_chat" and conn.execute(
                    "SELECT 1 FROM cross_chat WHERE proposal_id = ? AND status IN ('awaiting_approval', 'queued', 'sending')",
                    (proposal_id,),
                ).fetchone():
                    return "in_flight"
                conn.execute("DELETE FROM proposals WHERE id = ?", (proposal_id,))
                raw_cards = conn.execute("SELECT value FROM kv WHERE key = ?", (cards_key,)).fetchone()
                if raw_cards is not None:
                    try:
                        cards = json.loads(raw_cards[0] or "{}")
                    except ValueError:
                        cards = {}
                    if isinstance(cards, dict) and str(proposal_id) in cards:
                        cards.pop(str(proposal_id), None)
                        self._write_kv(conn, {cards_key: json.dumps(cards)})
                self._insert_owner_event(conn, event_text, event_at)
            self._append_owner_event_transcript(event_text, event_at)
            return "deleted"

        return await self._run(delete)

    async def reminder_for_key(self, key: str, digest: str) -> int | None:
        """The id of the reminder a client's creation `key` made, or None when no unexpired key is known. Raises
        ReminderKeyReused when the key was used for a different reminder (`digest` says which)."""
        def select() -> int | None:
            row = self._conn.execute(
                "SELECT value FROM kv WHERE key = ? AND updated_at >= ?",
                (REMINDER_KEY_PREFIX + key, _iso(datetime.now(timezone.utc) - REMINDER_KEY_LIFE)),
            ).fetchone()
            return self._key_owner(row[0], digest) if row is not None else None

        return await self._run(select)

    @staticmethod
    def _key_owner(value: str, digest: str) -> int:
        made = json.loads(value)
        if made["digest"] != digest:
            raise ReminderKeyReused
        return made["id"]

    async def create_reminder(
        self, chat_id: int, text: str, due_at: str, importance: str, repeat: str, at: str, limit: int,
        source: str = "", key: str = "", digest: str = "", *, chat_goal: int | None | EllipsisType = ...,
    ) -> tuple[int | None, bool]:
        """The new reminder's id and True; with a `source`, the id of an active reminder with the same text, time and
        source and False (it is not created twice); or (None, False) when `limit` reminders are already active.
        With a client `key`, the same key always gives the reminder it made first, and False, even after that reminder
        was cancelled or deleted; `digest` says what the key was used for, and a key used for something else raises
        ReminderKeyReused. The key and the insert are one transaction; a key is forgotten after a week.
        Owner chat requests pass chat_goal (None for standalone). Match only the same active schedule and
        goal scope, and link a new check-in in this transaction so a concurrent retry can see its scope."""
        def insert() -> tuple[int | None, bool]:
            with self._tx() as conn:
                if chat_goal is not ...:
                    if source or key or not self._is_owner_chat(chat_id):
                        raise ValueError("only owner chat reminders can use a goal scope")
                    existing = conn.execute(
                        "SELECT r.id FROM reminders r LEFT JOIN goal_reminders gr ON gr.reminder_id = r.id "
                        "WHERE r.chat_id = ? AND r.status = 'active' AND r.source = '' AND r.text = ? "
                        "AND r.due_at = ? AND r.importance = ? AND r.repeat = ? AND r.wall_time IS NULL "
                        "AND gr.goal_id IS ? ORDER BY r.id LIMIT 1",
                        (str(chat_id), text, due_at, importance, repeat, chat_goal),
                    ).fetchone()
                    if existing is not None:
                        self._bind_reminder(conn, existing["id"], already_set=True)
                        return existing["id"], False
                if key:
                    kv_key = REMINDER_KEY_PREFIX + key
                    expired = _iso(datetime.now(timezone.utc) - REMINDER_KEY_LIFE)
                    conn.execute(
                        "DELETE FROM kv WHERE key >= ? AND key < ? AND updated_at < ?",
                        (REMINDER_KEY_PREFIX, REMINDER_KEY_PREFIX + "\uffff", expired),
                    )
                    made = conn.execute("SELECT value FROM kv WHERE key = ?", (kv_key,)).fetchone()
                    if made is not None:
                        return self._key_owner(made[0], digest), False
                same = conn.execute(
                    "SELECT id FROM reminders WHERE chat_id = ? AND status = 'active' AND text = ? AND due_at = ? "
                    "AND source = ? ORDER BY id LIMIT 1",
                    (str(chat_id), text, due_at, source),
                ).fetchone() if source else None
                if same is not None:
                    return same["id"], False
                reminder_id = self._insert_reminder(conn, chat_id, text, due_at, importance, repeat, at, limit, source)
                if reminder_id is not None:  # a turn's reminder set is bound to its effect in this same commit
                    if isinstance(chat_goal, int):
                        if self._link_goal_reminder(conn, chat_id, chat_goal, reminder_id, at, "dom") != "linked":
                            raise ValueError("Goal not found.")
                    self._bind_reminder(conn, reminder_id)
                if key and reminder_id is not None:
                    self._write_kv(conn, {kv_key: json.dumps({"id": reminder_id, "digest": digest})})
                return reminder_id, reminder_id is not None

        return await self._run(insert)

    @staticmethod
    def _bind_reminder(conn: sqlite3.Connection, reminder_id: int, *, already_set: bool = False) -> None:
        """Bind the reminder the turn just changed or confirmed, in the same transaction."""
        row = conn.execute("SELECT * FROM reminders WHERE id = ?", (reminder_id,)).fetchone()
        if row is not None:
            snapshot = {key: row[key] for key in ("text", "due_at", "status", "repeat")}
            if already_set:
                snapshot["already_set"] = True
            bind_effect(conn, "remind", reminder_id, snapshot)

    @staticmethod
    def _insert_reminder(conn: sqlite3.Connection, chat_id: int, text: str, due_at: str, importance: str, repeat: str, at: str,
                         limit: int, source: str) -> int | None:
        row = conn.execute(
            "INSERT INTO reminders (chat_id, text, due_at, importance, repeat, created_at, source) "
            "SELECT ?, ?, ?, ?, ?, ?, ? WHERE "
            "(SELECT COUNT(*) FROM reminders WHERE chat_id = ? AND status = 'active') < ? RETURNING id",
            (str(chat_id), text, due_at, importance, repeat, at, source, str(chat_id), limit),
        ).fetchone()
        return row["id"] if row else None

    @staticmethod
    def _matching_reminder(conn: sqlite3.Connection, chat_id: int, repeat: str, matches: Callable[[sqlite3.Row], bool]) -> str:
        rows = conn.execute(
            "SELECT text, due_at, status FROM reminders WHERE chat_id = ? AND repeat = ? AND "
            "(status = 'active' OR (status = 'cancelled' AND cancelled_by_owner IS NOT 0)) "
            "ORDER BY status DESC",  # cancellation takes precedence over an active duplicate
            (str(chat_id), repeat),
        )
        return next((row["status"] for row in rows if matches(row)), "")

    async def propose_import_reminder(self, chat_id: int, body: dict, source: str, at: str,
                                      matches: Callable[[sqlite3.Row], bool]) -> str:
        """File one card, respecting cancellations and surviving a retry after the card was filed."""
        def insert() -> str:
            with self._tx() as conn:
                status = self._matching_reminder(conn, chat_id, body["repeat"], matches)
                if status == "cancelled":
                    return status
                if status == "active" or conn.execute(
                    "SELECT 1 FROM proposals WHERE kind = 'reminder' AND status = 'pending' "
                    "AND json_extract(body_json, '$.key') = ?",
                    (body["key"],),
                ).fetchone():
                    return "existing"
                conn.execute(
                    "INSERT INTO proposals (kind, title, body_json, source, created_at) VALUES ('reminder', ?, ?, ?, ?)",
                    (body["text"], json.dumps(body), source, at),
                )
                return "proposed"

        return await self._run(insert)

    async def hold_reminder(self, chat_id: int, reminder: dict[str, Any], body: dict, source: str, at: str) -> int | None:
        """Swap an active reminder for a pending review card. None if it changed or ended meanwhile."""
        def hold() -> int | None:
            with self._tx() as conn:
                if conn.execute(
                    "UPDATE reminders SET status = 'cancelled', cancelled_by_owner = 0 "
                    "WHERE chat_id = ? AND id = ? AND status = 'active' AND text = ? AND due_at = ?",
                    (str(chat_id), reminder["id"], reminder["text"], reminder["due_at"]),
                ).rowcount != 1:
                    return None
                return conn.execute(
                    "INSERT INTO proposals (kind, title, body_json, source, created_at) VALUES ('reminder', ?, ?, ?, ?)",
                    (reminder["text"], json.dumps(body), source, at),
                ).lastrowid

        return await self._run(hold)

    async def release_held_reminder(
        self, proposal_id: int, chat_id: int, reminder_id: int, due_at: str, at: str, limit: int,
        *, kv: tuple[str, Callable[[str | None], str]] | None, revision: Revision,
    ) -> bool:
        """Approve a held reminder's card: the same reminder (id and goal link) is active again."""
        def release(kind: str, body: dict) -> None:
            if kind != "reminder" or body["unavailable"]:
                raise ValueError("This reminder proposal can't be approved.")
            count = self._conn.execute(
                "SELECT COUNT(*) FROM reminders WHERE chat_id = ? AND status = 'active'", (str(chat_id),),
            ).fetchone()[0]
            if count >= limit:
                raise ValueError(f"There are already {limit} active reminders.")
            if self._conn.execute(
                "UPDATE reminders SET status = 'active', due_at = ?, wall_time = NULL, undeliverable = 0 "
                "WHERE chat_id = ? AND id = ? AND status = 'cancelled' AND text = ?",
                (due_at, str(chat_id), reminder_id, body["text"]),
            ).rowcount != 1:
                raise ValueError("That reminder is gone. Dismiss this card.")

        return await self.decide_proposal(proposal_id, "approved", at, release, kv=kv, revision=revision)

    async def approve_import_reminder(
        self, proposal_id: int, chat_id: int, due_at: str, at: str, limit: int, matches: Callable[[sqlite3.Row], bool],
        *, kv: tuple[str, Callable[[str | None], str]] | None = None, revision: Revision,
    ) -> bool:
        """Schedule and settle in the same transaction, even when two approvals arrive together."""
        def schedule(kind: str, body: dict) -> None:
            if kind != "reminder" or body["unavailable"]:
                raise ValueError("This reminder proposal can't be approved.")
            status = self._matching_reminder(self._conn, chat_id, body["repeat"], matches)
            if status == "cancelled":
                raise ValueError("A matching reminder was cancelled. You can reject this proposal.")
            if status == "active":
                return
            if self._insert_reminder(self._conn, chat_id, body["text"], due_at, body["importance"], body["repeat"],
                                     at, limit, body["source"]) is None:
                raise ValueError(f"There are already {limit} active reminders.")

        return await self.decide_proposal(proposal_id, "approved", at, schedule, kv=kv, revision=revision)

    async def active_reminders(self, chat_id: int) -> list[dict[str, Any]]:
        return await self._run(lambda: [
            dict(row) for row in self._conn.execute(
                "SELECT * FROM reminders WHERE chat_id = ? AND status = 'active' ORDER BY due_at, id", (str(chat_id),),
            )
        ])

    async def reminder_is_active(self, reminder_id: int) -> bool:
        return await self._run(lambda: self._conn.execute(
            "SELECT 1 FROM reminders WHERE id = ? AND status = 'active'", (reminder_id,),
        ).fetchone() is not None)

    async def cancel_reminder(
        self, chat_id: int | None, reminder_id: int, expected_created_at: str | None = None, *, by_owner: bool = True,
    ) -> bool:
        """Cancel an active reminder. With `expected_created_at`, only the reminder created then: the check and the
        update share one transaction, so a stale selection never cancels a new reminder that reused the id."""
        def cancel() -> bool:
            with self._tx() as conn:
                if expected_created_at is not None:
                    row = conn.execute(
                        "SELECT created_at FROM reminders WHERE chat_id = ? AND id = ?", (str(chat_id), reminder_id),
                    ).fetchone()
                    if row is None or not stamp_matches(row["created_at"], expected_created_at):
                        return False
                cancelled = conn.execute(
                    "UPDATE reminders SET status = 'cancelled', cancelled_by_owner = ? "
                    "WHERE chat_id = ? AND id = ? AND status = 'active'",
                    (int(by_owner), str(chat_id), reminder_id),
                ).rowcount == 1
                if cancelled:
                    self._bind_reminder(conn, reminder_id)
                return cancelled

        return await self._run(cancel)

    async def reinstate_reminder(
        self, chat_id: int, reminder_id: int, expected_created_at: str, due_at: str, limit: int,
        wall_time: str | None = None,
    ) -> str:
        """Make a done or cancelled reminder active again at `due_at`, if it is still the one created at
        `expected_created_at`: "reinstated", or why not ("not_found", "stale", "active", "held" while a review card
        for it is pending, "duplicate" of an active reminder, "full" at `limit` active reminders). One transaction, so the checks cannot go stale."""
        def reinstate() -> str:
            with self._tx() as conn:
                row = conn.execute(
                    "SELECT created_at, status, text, repeat FROM reminders WHERE chat_id = ? AND id = ?",
                    (str(chat_id), reminder_id),
                ).fetchone()
                if row is None:
                    return "not_found"
                if not stamp_matches(row["created_at"], expected_created_at):
                    return "stale"
                if row["status"] == "active":
                    return "active"
                text, repeat = row["text"], row["repeat"]
                if conn.execute(
                    "SELECT 1 FROM proposals WHERE kind = 'reminder' AND status = 'pending' "
                    "AND json_extract(body_json, '$.held_reminder') = ?", (reminder_id,),
                ).fetchone():
                    return "held"
                if conn.execute(
                    "SELECT COUNT(*) FROM reminders WHERE chat_id = ? AND status = 'active'", (str(chat_id),),
                ).fetchone()[0] >= limit:
                    return "full"
                if conn.execute(
                    "SELECT 1 FROM reminders WHERE chat_id = ? AND status = 'active' AND text = ? AND due_at = ? AND repeat = ?",
                    (str(chat_id), text, due_at, repeat),
                ).fetchone():
                    return "duplicate"
                conn.execute(
                    "UPDATE reminders SET status = 'active', due_at = ?, wall_time = ?, undeliverable = 0 "
                    "WHERE chat_id = ? AND id = ?",
                    (due_at, wall_time, str(chat_id), reminder_id),
                )
                return "reinstated"

        return await self._run(reinstate)

    async def update_reminder(
        self, chat_id: int, reminder_id: int, previous: dict[str, Any], *,
        text: str, due_at: str, importance: str, repeat: str, change: Change | None = None,
    ) -> dict[str, Any] | None:
        """Update the same active occurrence, preserving its id, links and delivery history. `change` (dom.contextual)
        checks its target and records itself in this transaction."""
        def update() -> dict[str, Any] | None:
            with self._tx() as conn:
                if change is not None:
                    change.check(conn)
                row = conn.execute(
                    "UPDATE reminders SET text = ?, due_at = ?, importance = ?, repeat = ?, undeliverable = 0, "
                    "wall_time = CASE WHEN due_at = ? THEN wall_time END "  # a new time is the owner's own wall time
                    "WHERE chat_id = ? AND id = ? AND status = 'active' AND created_at = ? "
                    "AND due_at = ? AND text = ? AND importance = ? AND repeat = ? "
                    "AND NOT EXISTS (SELECT 1 FROM reminders other WHERE other.chat_id = reminders.chat_id "
                    "AND other.id != reminders.id AND other.status = 'active' "
                    "AND other.due_at = ? AND other.text = ? AND other.repeat = ?) RETURNING *",
                    (text, due_at, importance, repeat, due_at, str(chat_id), reminder_id, previous["created_at"],
                     previous["due_at"], previous["text"], previous["importance"], previous["repeat"], due_at, text, repeat),
                ).fetchone()
                if row is not None:
                    self._bind_reminder(conn, row["id"])
                    if change is not None:
                        change.done(conn, dict(row))
                return dict(row) if row else None

        return await self._run(update)

    async def finish_reminder(
        self, reminder_id: int, fired_at: str, next_due: str | None, wall_time: str | None = None,
    ) -> None:
        """Mark one occurrence fired; a repeat moves to `next_due`, with the `wall_time` it was resolved from."""
        await self._run(self._conn.execute,
            "UPDATE reminders SET fired_at = ?, status = ?, due_at = COALESCE(?, due_at), undeliverable = 0, "
            "delivery_confirmed = 1, wall_time = CASE WHEN ? IS NULL THEN wall_time ELSE ? END "
            "WHERE id = ? AND status = 'active'",
            (fired_at, "active" if next_due else "done", next_due, next_due, wall_time, reminder_id),
        )

    async def skip_reminder(
        self, reminder_id: int, due_at: str, next_due: str | None, wall_time: str | None = None,
    ) -> bool:
        """Pass over one occurrence without sending it: a one-off ends unconfirmed, a repeat moves to `next_due`."""
        def run() -> bool:
            with self._conn:
                return self._conn.execute(
                    "UPDATE reminders SET status = ?, due_at = COALESCE(?, due_at), "
                    "wall_time = CASE WHEN ? IS NULL THEN wall_time ELSE ? END "
                    "WHERE id = ? AND status = 'active' AND importance = 'casual' AND due_at = ?",
                    ("active" if next_due else "done", next_due, next_due, wall_time, reminder_id, due_at),
                ).rowcount == 1

        return await self._run(run)

    async def set_reminder_undeliverable(self, reminder_id: int, undeliverable: bool = True) -> None:
        await self._run(
            self._conn.execute,
            "UPDATE reminders SET undeliverable = ? WHERE id = ? AND status = 'active'",
            (int(undeliverable), reminder_id),
        )

    async def get_reminder(self, chat_id: int | None, reminder_id: int) -> dict[str, Any] | None:
        if chat_id is None:
            return None

        def select() -> dict[str, Any] | None:
            row = self._conn.execute(
                "SELECT * FROM reminders WHERE chat_id = ? AND id = ?", (str(chat_id), reminder_id),
            ).fetchone()
            return dict(row) if row is not None else None

        return await self._run(select)

    async def list_reminders(self, chat_id: int, limit: int = 50) -> list[dict[str, Any]]:
        return await self._run(lambda: [
            dict(row) for row in self._conn.execute(
                "SELECT * FROM reminders WHERE chat_id = ? "
                "ORDER BY CASE WHEN status = 'active' THEN 0 ELSE 1 END, "
                "CASE WHEN status = 'active' THEN due_at END ASC, id DESC LIMIT ?",
                (str(chat_id), limit),
            )
        ])

    async def count_reminders(self, chat_id: int) -> int:
        return await self._run(
            lambda: self._conn.execute("SELECT COUNT(*) FROM reminders WHERE chat_id = ?", (str(chat_id),)).fetchone()[0],
        )

    async def delete_reminder(
        self,
        chat_id: int | None,
        reminder_id: int,
        expected_created_at: str,
        event_text: str,
        event_at: str,
        *,
        retry_key: str | None = None,
    ) -> str:
        """Verify identity and delete one reminder, its retry KV row, and record owner event in a single transaction."""
        if chat_id is None:
            return "not_found"
        kv_key = retry_key or f"reminder_retry:{reminder_id}"

        def delete() -> str:
            with self._tx() as conn:
                row = conn.execute(
                    "SELECT * FROM reminders WHERE chat_id = ? AND id = ?", (str(chat_id), reminder_id),
                ).fetchone()
                if row is None:
                    return "not_found"
                if not stamp_matches(row["created_at"], expected_created_at):
                    return "stale"
                conn.execute("DELETE FROM reminders WHERE chat_id = ? AND id = ?", (str(chat_id), reminder_id))
                conn.execute("DELETE FROM goal_reminders WHERE reminder_id = ?", (reminder_id,))
                conn.execute("DELETE FROM kv WHERE key = ?", (kv_key,))
                self._insert_owner_event(conn, event_text, event_at)
            self._append_owner_event_transcript(event_text, event_at)
            return "deleted"

        return await self._run(delete)
