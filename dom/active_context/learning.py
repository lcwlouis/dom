"""Learning by one-tap card (spec §4.3, owner decision 1): Dom notices how the owner talks about themselves in a
turned-on group and asks once; he never changes a level from it. Every loosening is the owner's Allow."""

from __future__ import annotations

import json
import logging
import sqlite3
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from dom.active_context import control, db, picker, reading
from dom.active_context import words as W
from dom.active_context.seeds import SYNONYMS
from dom.public_id import OUT_OF_DATE

if TYPE_CHECKING:
    from dom.active_context.service import ActiveContext

log = logging.getLogger(__name__)
WINDOW = timedelta(days=30)
MAX_OPEN = 3
KEEP_DAYS = 4


def word_check(text: str, entry: dict) -> bool:
    """At least one stemmed content word of the entry's predicate, or of its family's synonym table, must appear in
    the owner's message: "yep" in reply to "are you at Sam's?" never counts (§4.3)."""
    own = {W.stem(word) for word in W.content_words(text)}
    words = set(W.content_words(entry["predicate"]))
    if entry.get("origin") == "seed":
        words |= set(SYNONYMS.get(entry["family"], ()))
    return bool(own & {W.stem(word) for word in words})


class Learning:
    def __init__(self, service: ActiveContext):
        self.ac = service

    @property
    def app(self):
        return self.ac.app

    async def observe(self, payload: dict) -> None:
        """One owner message in a turned-on, approved group: the same `family` and `entry` questions plus `subject`,
        with only that message's text as the state (§4.3)."""
        chat_id = int(payload["chat_id"])
        text = (payload.get("text") or "").strip()
        if not text or db.chat_class(chat_id) != "groups":
            return
        eligible = await self.app.store.pac_read(_eligible_chat, chat_id)
        if not eligible or not await self.ac.count("observe"):
            return
        families = await self.app.store.pac_read(db.families)
        state = reading.PacInput(texts=[reading.OwnerText(0, text[:1000], "")]).state()
        questions = {key: value for key, value in reading.read_questions(families, 0, 0).items()
                     if key in ("subject", "family")}
        answers = await self.ac._decide(state, questions)
        if not answers or not picker.confident(answers.get("subject"), "owner_now"):
            return
        family = picker.choice(answers.get("family"))
        if not family or not family.startswith("f_") or not picker.accepts("family", answers.get("family")):
            return
        name = family[2:]
        general = await self.app.store.pac_read(db.general_of, name)
        entries = await self.app.store.pac_read(db.specifics, name)
        if general is None or not entries:
            return
        second = await self.ac._decide(state, reading.entry_question(general, entries))
        stage2 = picker.stage2((second or {}).get("entry"))
        chosen = next((row for row in entries if row["id"] == stage2.entry), None)
        if chosen is None or not word_check(text, chosen):
            return
        now = self.ac.now()
        day = now.astimezone(self.ac.tz).date().isoformat()
        card = await self.app.store.pac_tx(_record_evidence, chosen["id"], chat_id, day, now)
        if card:
            await self._card(chosen, chat_id)

    async def _card(self, entry: dict, chat_id: int) -> None:
        title_row = await self.app.store.get_chat_auth_status(str(chat_id))
        title = title_row.get("title") or "this group"
        general = await self.app.store.pac_read(db.general_of, entry["family"])
        now_hears = (general or {}).get("predicate", "nothing more")
        snapshot = await self.app.store.pac_read(_snapshot, entry["id"], chat_id)
        body = {"entry_id": entry["id"], "chat_id": chat_id, "snapshot": snapshot, "predicate": entry["predicate"]}
        text = f"Let {title} hear \"{entry['predicate']}\"?"
        proposal_id = await self.app.store.create_proposal("activity_level", text, body,
                                                           f"pac:{entry['id']}:{chat_id}", self.ac.now().isoformat())
        if proposal_id is None:
            return
        await self.app.store.pac_tx(lambda c: c.execute(
            "UPDATE pac_evidence SET proposal_id = ? WHERE entry_id = ? AND chat_id = ?",
            (proposal_id, entry["id"], chat_id)))
        await self.app.store.record_owner_event(f"Proposed #{await self.app.store.public_id('p', proposal_id)}: a learning card")
        owner = self.ac.owner_id
        if owner is None:
            return
        from dom.proposals import CARDS_KEY
        from dom.telegram.executor import send_text

        ref = await self.app.store.public_id("p", proposal_id)
        markup = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="Allow", callback_data=f"pac:card:{ref}:allow"),
            InlineKeyboardButton(text="Not now", callback_data=f"pac:card:{ref}:notnow"),
        ]])
        try:
            sent = await send_text(
                self.app.bot, owner, f"{text}\nYou told them yourself on 2 days. Now they hear \"{now_hears}\".",
                sleep=self.app.sleep, literal=True, reply_markup=markup, disable_notification=True,
            )
        except Exception:
            log.exception("could not send the learning card")
            return
        if isinstance(message_id := getattr(sent, "message_id", None), int):
            await self.app.store.update_proposal_cards(CARDS_KEY, {str(proposal_id): [message_id]})

    async def callback(self, rest: str) -> str:
        raw, _, action = rest.partition(":")
        if action not in ("allow", "notnow"):
            return "Unknown button"
        proposal_id = await self.app.store.resolve("p", raw)
        if proposal_id is None:
            return OUT_OF_DATE
        return await self.decide(proposal_id, action, via="note")

    async def decide(self, proposal_id: int, action: str, *, via: str) -> str:
        """Allow writes (e:<id>, chat:<c>) = specific, origin `card`, compare-and-swapping the card's snapshot inside
        the transaction; it is revealing, so held. Not now snoozes 60 days; a second retires the pair."""
        now = self.ac.now()
        env = self.ac.notes.env()

        def apply(conn: sqlite3.Connection):
            row = conn.execute("SELECT * FROM proposals WHERE id = ? AND kind = 'activity_level'", (proposal_id,)).fetchone()
            if row is None or row["status"] != "pending":
                return "Already handled", None
            body = json.loads(row["body_json"])
            entry_id, chat_id = int(body["entry_id"]), int(body["chat_id"])
            if action == "notnow":
                conn.execute("UPDATE proposals SET status = 'rejected', decided_at = ? WHERE id = ?", (db.iso(now), proposal_id))
                outcome = control.snooze(conn, entry_id, chat_id, now)
                db.event(conn, "card_notnow", now, stage=outcome, entry_id=entry_id, target=f"chat|{chat_id}")
                return ("Not now" if outcome == "snoozed" else "Won't ask again"), None
            if _snapshot(conn, entry_id, chat_id) != body.get("snapshot"):
                return "That's changed since; see the dashboard", None
            event_id = db.set_level(conn, f"e:{entry_id}", f"chat:{chat_id}", "specific", "card", now, action="card_allow")
            conn.execute("UPDATE proposals SET status = 'approved', decided_at = ? WHERE id = ?", (db.iso(now), proposal_id))
            conn.execute("UPDATE pac_evidence SET days = '[]' WHERE entry_id = ? AND chat_id = ?", (entry_id, chat_id))
            ctx = db.Ctx(now, event_id=event_id)
            db.recompute(conn, ctx, mode=env["mode"], owner_id=env["owner_id"], covers_on=env["covers"])
            return "Allowed", (event_id, ctx)

        message, change = await self.app.store.pac_tx(apply)
        await self.app.proposals.settle_cards()
        if change:
            from dom.active_context.plan import Applied

            await self.ac.after_commit(Applied(events=[change[0]], lines=["Allowed from a card"], ctx=change[1]))
        return message

    async def forget(self, entry_id: int, chat_id: int, op: str) -> str:
        """The dashboard's Un-retire and Forget for a pair."""
        def apply(conn: sqlite3.Connection) -> None:
            if op == "unretire":
                conn.execute("UPDATE pac_card_state SET retired = 0, not_nows = 0, snoozed_until = NULL "
                             "WHERE entry_id = ? AND chat_id = ?", (entry_id, chat_id))
            else:
                conn.execute("DELETE FROM pac_card_state WHERE entry_id = ? AND chat_id = ?", (entry_id, chat_id))
                conn.execute("DELETE FROM pac_evidence WHERE entry_id = ? AND chat_id = ?", (entry_id, chat_id))

        await self.app.store.pac_tx(apply)
        return "Saved"

    async def daily(self) -> None:
        """Delete dates older than 30 days; a card that expired unanswered counts as Not now."""
        now = self.ac.now()

        def apply(conn: sqlite3.Connection) -> None:
            cutoff = (now - WINDOW).date().isoformat()
            for row in conn.execute("SELECT entry_id, chat_id, days, proposal_id FROM pac_evidence").fetchall():
                days = [d for d in json.loads(row["days"] or "[]") if d >= cutoff]
                proposal = row["proposal_id"]
                if proposal:
                    status = conn.execute("SELECT status FROM proposals WHERE id = ?", (proposal,)).fetchone()
                    if status and status[0] == "expired":
                        control.snooze(conn, row["entry_id"], row["chat_id"], now)
                        continue
                conn.execute("UPDATE pac_evidence SET days = ? WHERE entry_id = ? AND chat_id = ?",
                             (json.dumps(days), row["entry_id"], row["chat_id"]))
            conn.execute("DELETE FROM pac_evidence WHERE days = '[]' AND proposal_id IS NULL")

        await self.app.store.pac_tx(apply)


def _eligible_chat(conn: sqlite3.Connection, chat_id: int) -> bool:
    row = conn.execute(
        "SELECT pac_on FROM chats WHERE chat_id = ? AND authorization_status = 'approved'", (str(chat_id),),
    ).fetchone()
    st = db.state(conn)
    return bool(row and row["pac_on"]) and not st["paused"] and not st["degraded"]


def allow_now(conn: sqlite3.Connection, entry_id: int, chat_id: int, seen: dict, via: str, now: datetime,
              env: dict) -> control.Result:
    """The dashboard's Allow now for a pair with no open card: writes (e:<id>, chat:<c>) = specific in the commit
    path (held, like any loosening), compare-and-swapping the pair's snapshot the page showed (§4.3, §12)."""
    if _snapshot(conn, entry_id, chat_id) != seen:
        raise db.Refused("stale", "That's changed since; see the dashboard")
    return control.set_level(conn, f"e:{entry_id}", f"chat:{chat_id}", "specific", via, now, env)


def snapshot(conn: sqlite3.Connection, entry_id: int, chat_id: int) -> dict:
    return _snapshot(conn, entry_id, chat_id)


def _snapshot(conn: sqlite3.Connection, entry_id: int, chat_id: int) -> dict:
    """What a card was made from: the entry's rev, the chat's family and entry rows (by event id) and its pac_on."""
    row = db.entry(conn, entry_id) or {}
    family = row.get("family", "")
    fam = db.level_row(conn, f"f:{family}", f"chat:{chat_id}")
    ent = db.level_row(conn, f"e:{entry_id}", f"chat:{chat_id}")
    chat = conn.execute("SELECT pac_on FROM chats WHERE chat_id = ?", (str(chat_id),)).fetchone()
    return {"rev": row.get("rev"), "family_event": (fam or {}).get("event_id"), "entry_event": (ent or {}).get("event_id"),
            "on": bool(chat and chat["pac_on"])}


def _record_evidence(conn: sqlite3.Connection, entry_id: int, chat_id: int, day: str, now: datetime) -> bool:
    """One date per pair per day, counted only while the chat's level for the entry is `general` and its family isn't
    `nothing`. True when a card should be made: 2 different days within 30 days, the pair not snoozed or retired,
    fewer than 3 cards open and none made today, the entry active and the chat still on."""
    entry = db.entry(conn, entry_id)
    if entry is None or entry["status"] != "active" or entry["level"] != "specific":
        return False
    if db.resolve_level(conn, f"f:{entry['family']}", chat_id)[0] == "nothing":
        return False
    if db.resolve_level(conn, f"e:{entry_id}", chat_id)[0] != "general":
        return False
    chat = conn.execute("SELECT pac_on, pac_on_at FROM chats WHERE chat_id = ?", (str(chat_id),)).fetchone()
    if not chat or not chat["pac_on"]:
        return False
    row = conn.execute("SELECT * FROM pac_evidence WHERE entry_id = ? AND chat_id = ?", (entry_id, chat_id)).fetchone()
    days = json.loads(row["days"]) if row else []
    if day not in days:
        days = sorted({*days, day})[-KEEP_DAYS:]
    cutoff = (now - WINDOW).date().isoformat()
    days = [d for d in days if d >= cutoff]
    conn.execute(
        "INSERT INTO pac_evidence (entry_id, chat_id, days) VALUES (?, ?, ?) "
        "ON CONFLICT(entry_id, chat_id) DO UPDATE SET days = excluded.days",
        (entry_id, chat_id, json.dumps(days)),
    )
    if len(set(days)) < 2 or (row and row["proposal_id"]):
        return False
    state = conn.execute("SELECT * FROM pac_card_state WHERE entry_id = ? AND chat_id = ?", (entry_id, chat_id)).fetchone()
    if state and (state["retired"] or (db.parse(state["snoozed_until"]) or now) > now):
        return False
    open_cards = conn.execute(
        "SELECT created_at FROM proposals WHERE kind = 'activity_level' AND status = 'pending'",
    ).fetchall()
    today = now.date().isoformat()
    if len(open_cards) >= MAX_OPEN or any((r["created_at"] or "")[:10] == today for r in open_cards):
        return False
    made_today = conn.execute(
        "SELECT 1 FROM proposals WHERE kind = 'activity_level' AND created_at >= ? LIMIT 1", (today,),
    ).fetchone()
    return made_today is None
