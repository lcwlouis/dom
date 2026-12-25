"""New activity sentences: the drafter, its code checks, the owner's Approve, Edit wording and Reject, and list
hygiene (spec §3.3, §3.4). A draft never moves the pick (S2): until the owner approves it, the pick stays where the
picker put it, and only a confirmed duplicate or a V5 refusal (which says less) can move it.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import sqlite3
from datetime import datetime, timedelta
from functools import partial
from typing import TYPE_CHECKING

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from dom.active_context import checks, db, picker, reading
from dom.active_context import words as W
from dom.active_context.seeds import BUSY, MAX_FAMILIES, MAX_SPECIFICS
from dom.usage import ModelCallSkipped, check_model_allowed, model_request

if TYPE_CHECKING:
    from dom.active_context.service import ActiveContext

log = logging.getLogger(__name__)
MAX_PENDING = 5
SAME_WINDOW = timedelta(minutes=15)
EXPIRED_BLOCK = timedelta(days=30)
PROMPT_ENTRIES = 144
PROMPT_REJECTED = 30
INSTRUCTION = (
    "Write one short predicate that describes what the owner is doing, at the level a friend would say it. "
    "Generalise. No names, places, times, days, numbers, reasons, health, money, relationships, religion, politics, "
    "legal matters, job changes or bereavement. Use the given family, or, if none is given, pick one or propose a new "
    "one with a general predicate.\n"
    'Answer with JSON only: {"family": "<id>" | "new", "predicate": "is at a concert", "general": null | "...", '
    '"slot": "part" | "until" | null}, or {"duplicate": "<entry id>"} when a listed entry already says it, or '
    '{"sensitive": true}.'
)


def _entries(conn: sqlite3.Connection) -> list[checks.Entry]:
    return [checks.Entry(r["id"], r["family"], r["level"], r["predicate"], r["status"], r["parent_id"], r["merged_into"])
            for r in conn.execute("SELECT * FROM pac_entries")]


class Drafts:
    def __init__(self, service: ActiveContext):
        self.ac = service

    @property
    def app(self):
        return self.ac.app

    # ---- the code checks with the pinned V5 question --------------------------------------------------------------

    async def check_inputs(self, sources: list[str], *, self_id: int | None = None) -> checks.CheckInputs:
        names: frozenset[str] | None
        try:
            names = frozenset(await self.app.store.pac_read(_known_names))
        except sqlite3.Error:
            names = None
        from dom import guard

        try:
            private = await asyncio.to_thread(guard.private_term_set, self.app.home)
        except Exception:
            private = (frozenset(), False)
        entries = await self.app.store.pac_read(_entries)
        config = self.app.config

        def clean(text: str) -> bool:
            from dom.secret_patterns import API_KEY, BASIC_AUTH, BEARER_TOKEN, TELEGRAM_BOT_TOKEN
            from dom.secrets import redact_secrets

            if any(p.search(text) for p in (API_KEY, BEARER_TOKEN, TELEGRAM_BOT_TOKEN, BASIC_AUTH)):
                return False
            return redact_secrets(text, config) == text

        return checks.CheckInputs(sources=sources, names=names, private=private, common=W.common_words(),
                                  entries=entries, secret_check=clean, self_id=self_id)

    async def check(self, predicate: str, sources: list[str], *, family: str | None, new_general: str | None = None,
                    self_id: int | None = None, skip_v8: bool = False) -> checks.Refusal | None:
        """V1-V9 in code, then V5's pinned-Jev question on the predicate alone (fails closed)."""
        inputs = await self.check_inputs(sources, self_id=self_id)
        if skip_v8:
            inputs.skip = frozenset({"V8"})
        refusal = checks.code_checks(predicate, inputs)
        if refusal is None and family is not None:
            refusal = checks.family_check(family, list(inputs.entries), new_general=new_general)
        if refusal is None and new_general:
            refusal = checks.code_checks(new_general, inputs)
        if refusal is not None:
            return refusal
        for text in filter(None, (predicate, new_general)):
            answers = await self.ac._decide(f"<sentence>The owner {text}.</sentence>", reading.SENSITIVE_QUESTION)
            if not picker.confident((answers or {}).get("sensitive"), "none"):
                return checks.Refusal("V5")
        return None

    # ---- the drafter --------------------------------------------------------------------------------------------

    async def run(self, payload: dict) -> None:
        now = self.ac.now()
        family = payload.get("family")
        ok = await self.app.store.pac_read(_may_draft, family, payload["source_ids"], now)
        if not ok:
            await self._event("draft_skipped", "limits")
            return
        if not await self.ac.count("draft"):
            return
        prompt = await self.app.store.pac_read(_prompt, family)
        texts = payload.get("texts") or []
        user = {
            "owner_messages": texts, "family": family, "families": prompt["families"],
            "entries": prompt["entries"], "not_again": prompt["rejected"],
        }
        reply = await self._ask([
            {"role": "system", "content": INSTRUCTION},
            {"role": "user", "content": json.dumps(user, ensure_ascii=False)},
        ])
        result = _parse(reply)
        if result is None:
            await self._event("draft_refused", "parse")
            return
        if result.get("sensitive"):
            await self._sensitive(payload)
            return
        if "duplicate" in result:
            await self._duplicate(payload, str(result["duplicate"]))
            return
        predicate = str(result.get("predicate") or "").strip()
        target = family or str(result.get("family") or "")
        general = str(result.get("general") or "").strip() or None if target == "new" else None
        slot = result.get("slot") if result.get("slot") in ("part", "until") else None
        refusal = await self.check(predicate, texts, family=target or "new", new_general=general)
        if refusal is not None:
            if refusal.stage == "V5":
                await self._sensitive(payload)
            elif refusal.stage == "V8" and refusal.duplicate is not None:
                await self._duplicate(payload, str(refusal.duplicate))
            else:
                await self._event("draft_refused", refusal.stage)
            return
        await self._propose(predicate, target, general, slot, payload)

    async def _ask(self, messages: list[dict]) -> str | None:
        owner = self.ac.owner_id
        if owner is None:
            return None
        try:
            with model_request("guard", owner, partial(self.app.dispatch.model_allowed, owner)):
                await check_model_allowed()
                message = await self.app.client.complete(messages, [])
        except ModelCallSkipped:
            return None
        except Exception:
            log.warning("activity sharing: the drafter call failed", exc_info=True)
            return None
        return message.get("content") or ""

    async def _event(self, action: str, stage: str) -> None:
        await self.app.store.pac_tx(lambda conn: db.event(conn, action, self.ac.now(), stage=stage))

    async def _sensitive(self, payload: dict) -> None:
        """A V5 refusal counts as sensitive: the pick becomes `busy` (it can only say less)."""
        now = self.ac.now()
        env = self.ac.notes.env()

        def apply(conn: sqlite3.Connection):
            db.event(conn, "draft_refused", now, stage="V5")
            pick = db.pick(conn)
            busy = db.busy_entry(conn)
            if pick is None or busy is None or pick["event_id"] != payload.get("pick_event"):
                return None
            event_id = db.write_pick(conn, now, entry_id=busy["id"], cover=None, until=db.pick_until(conn, BUSY, now, None),
                                     source_ids=payload["source_ids"], seq=pick["seq"], action="pick", stage="V5",
                                     check_seq=False)
            ctx = db.Ctx(now, event_id=event_id)
            db.recompute(conn, ctx, mode=env["mode"], owner_id=env["owner_id"], covers_on=env["covers"])
            return event_id, ctx

        result = await self.app.store.pac_tx(apply)
        if result:
            from dom.active_context.plan import Applied

            await self.ac.after_commit(Applied(events=[result[0]], ctx=result[1]))

    async def _duplicate(self, payload: dict, raw: str) -> None:
        """A duplicate moves the pick only when a second `entry` question over its family confirms it at >= 0.8."""
        dup_id = int(raw.lstrip("e")) if raw.lstrip("e").isdigit() else None
        dup = await self.app.store.pac_read(db.entry, dup_id)
        if dup is not None and dup["status"] == "archived" and dup["merged_into"]:
            dup = await self.app.store.pac_read(db.entry, dup["merged_into"])
        if dup is None or dup["status"] != "active" or dup["level"] != "specific" or dup["family"] == BUSY:
            await self._event("draft_duplicate", "unconfirmed")
            return
        if not await self.ac.count("read"):
            return
        pac_input = await self.ac.build_input(payload["row_id"])
        general = await self.app.store.pac_read(db.general_of, dup["family"])
        entries = await self.app.store.pac_read(db.specifics, dup["family"])
        if pac_input is None or general is None:
            return
        answers = await self.ac._decide(pac_input.state(), reading.entry_question(general, entries))
        stage2 = picker.stage2((answers or {}).get("entry"))
        if stage2.entry != dup["id"]:
            await self._event("draft_duplicate", "unconfirmed")
            return
        now = self.ac.now()
        env = self.ac.notes.env()

        def move(conn: sqlite3.Connection):
            pick = db.pick(conn)
            if pick is None or pick["event_id"] != payload.get("pick_event") or db.live_pick(conn, now) is None:
                return None
            event_id = db.write_pick(conn, now, entry_id=dup["id"], cover=None, until=db.parse(pick["until"]),
                                     source_ids=payload["source_ids"], seq=pick["seq"], action="pick", stage="duplicate",
                                     check_seq=False)
            ctx = db.Ctx(now, event_id=event_id)
            db.recompute(conn, ctx, mode=env["mode"], owner_id=env["owner_id"], covers_on=env["covers"])
            return event_id, ctx

        result = await self.app.store.pac_tx(move)
        if result:
            from dom.active_context.plan import Applied

            await self.ac.after_commit(Applied(events=[result[0]], ctx=result[1]))

    async def _propose(self, predicate: str, family: str, general: str | None, slot: str | None, payload: dict) -> None:
        now = self.ac.now()

        def insert(conn: sqlite3.Connection) -> tuple[int, int, str]:
            sources = json.dumps({"ids": payload["source_ids"], "pick_event": payload.get("pick_event")})
            if family == "new":
                fam = _new_family_id(conn, general or predicate)
                cur = conn.execute(
                    "INSERT INTO pac_entries (family, level, predicate, slot, lifetime_minutes, status, origin, "
                    "source_msg_ids, created_at) VALUES (?, 'general', ?, ?, NULL, 'pending', 'drafted', ?, ?)",
                    (fam, general or predicate, slot, sources, db.iso(now)),
                )
                head = int(cur.lastrowid)
                if general and general != predicate:
                    conn.execute(
                        "INSERT INTO pac_entries (family, level, parent_id, predicate, slot, status, origin, "
                        "source_msg_ids, created_at) VALUES (?, 'specific', ?, ?, ?, 'pending', 'drafted', ?, ?)",
                        (fam, head, predicate, slot, sources, db.iso(now)),
                    )
                db.event(conn, "draft", now, stage="new_family", entry_id=head)
                return head, 0, fam
            parent = db.general_of(conn, family)
            cur = conn.execute(
                "INSERT INTO pac_entries (family, level, parent_id, predicate, slot, status, origin, source_msg_ids, "
                "created_at) VALUES (?, 'specific', ?, ?, ?, 'pending', 'drafted', ?, ?)",
                (family, parent["id"] if parent else None, predicate, slot, sources, db.iso(now)),
            )
            entry_id = int(cur.lastrowid)
            db.event(conn, "draft", now, stage="specific", entry_id=entry_id)
            return entry_id, 0, family

        entry_id, rev, fam = await self.app.store.pac_tx(insert)
        await self._card(entry_id, rev, fam, predicate, new_family=family == "new", general=general)

    async def _card(self, entry_id: int, rev: int, family: str, predicate: str, *, new_family: bool,
                    general: str | None) -> None:
        if new_family:
            heard = await self.ac.notes.summary_lines(would=True, pending=False)
            who = "chats you've turned on" if heard else "no chat yet"
            second = f"If approved, {who} would hear 'is {_bare(general or predicate)}'."
            title = _draft_title(predicate)
        else:
            parent = await self.app.store.pac_read(db.general_of, family)
            parent_text = _bare(parent["predicate"]) if parent else family
            second = f"No chat hears this until you allow it per chat; meanwhile they hear \"{parent_text}\"."
            title = _draft_title(predicate, parent_text)
        body = {"entry_id": entry_id, "rev": rev, "family": family, "predicate": predicate, "new_family": new_family}
        proposal_id = await self.app.store.create_proposal("activity_draft", title, body, f"pac:{entry_id}",
                                                           self.ac.now().isoformat())
        if proposal_id is None:
            return

        def link(conn: sqlite3.Connection) -> None:
            conn.execute("UPDATE pac_entries SET proposal_id = ? WHERE id = ?", (proposal_id, entry_id))
            sync_pending_cards(conn)

        await self.app.store.pac_tx(link)
        await self.app.store.record_owner_event(f"Proposed #{await self.app.store.public_id('p', proposal_id)}: a new activity sentence")
        await self.send_card(proposal_id, title, second, entry_id, rev)

    async def send_card(self, proposal_id: int, title: str, second: str, entry_id: int, rev: int) -> None:
        from dom.proposals import CARDS_KEY
        from dom.telegram.executor import send_text

        owner = self.ac.owner_id
        if owner is None:
            return
        markup = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="Approve", callback_data=f"pac:draft:{entry_id}:{rev}:approve"),
            InlineKeyboardButton(text="Edit wording", callback_data=f"pac:draft:{entry_id}:{rev}:edit"),
            InlineKeyboardButton(text="Reject", callback_data=f"pac:draft:{entry_id}:{rev}:reject"),
        ]])
        try:
            sent = await send_text(self.app.bot, owner, f"{title}\n{second}", sleep=self.app.sleep, literal=True,
                                   reply_markup=markup, disable_notification=True)
        except Exception:
            log.exception("could not send the activity draft card")
            return
        if isinstance(message_id := getattr(sent, "message_id", None), int):
            await self.app.store.update_proposal_cards(CARDS_KEY, {str(proposal_id): [message_id]})

    # ---- decisions ----------------------------------------------------------------------------------------------

    async def callback(self, verb: str, rest: str) -> str:
        raw_id, _, tail = rest.partition(":")
        raw_rev, _, action = tail.partition(":")
        if not (raw_id.isdigit() and raw_rev.isdigit()):
            return "Unknown button"
        if action == "edit":
            await self._ask_wording(int(raw_id), int(raw_rev))
            return "See below"
        result = await self.decide(int(raw_id), int(raw_rev), action, via="note")
        return result

    async def decide(self, entry_id: int, rev: int, action: str, *, via: str) -> str:
        if action not in ("approve", "reject"):
            return "Unknown action"
        now = self.ac.now()
        env = self.ac.notes.env()

        def apply(conn: sqlite3.Connection):
            row = db.entry(conn, entry_id)
            if row is None or row["status"] != "pending":
                return "Already handled", None
            if row["rev"] != rev:
                return "That draft changed; see the dashboard", None
            members = [dict(r) for r in conn.execute(
                "SELECT * FROM pac_entries WHERE status = 'pending' AND (id = ? OR (parent_id = ? AND origin = 'drafted'))",
                (entry_id, entry_id),
            )]
            status = "active" if action == "approve" else "rejected"
            for member in members:
                conn.execute(
                    "UPDATE pac_entries SET status = ?, rev = rev + 1, decided_at = ?, source_msg_ids = NULL, "
                    "proposal_id = NULL WHERE id = ?",
                    (status, db.iso(now), member["id"]),
                )
                if member["level"] == "general" and status == "active":
                    conn.execute("UPDATE pac_entries SET lifetime_minutes = COALESCE(lifetime_minutes, 240) WHERE id = ?",
                                 (member["id"],))
            if row["proposal_id"]:
                conn.execute("UPDATE proposals SET status = ?, decided_at = ? WHERE id = ? AND status = 'pending'",
                             ("approved" if status == "active" else "rejected", db.iso(now), row["proposal_id"]))
            event_id = db.event(conn, f"draft_{action}", now, stage=via, entry_id=entry_id)
            ctx = None
            if status == "active":
                # The live pick moves to the new entry only if the draft's sources are still the pick's (CAS).
                source = json.loads(row["source_msg_ids"] or "{}")
                pick = db.live_pick(conn, now)
                if pick is not None and pick["event_id"] == source.get("pick_event"):
                    target = next((m for m in members if m["level"] == "specific"), members[0])
                    move = db.write_pick(conn, now, entry_id=target["id"], cover=None, until=db.parse(pick["until"]),
                                         source_ids=source.get("ids", []), seq=pick["seq"], action="pick",
                                         stage="approved", check_seq=False)
                    ctx = db.Ctx(now, event_id=move)
                    db.recompute(conn, ctx, mode=env["mode"], owner_id=env["owner_id"], covers_on=env["covers"])
                    return "Approved", (move, ctx)
            return ("Approved" if status == "active" else "Rejected"), (event_id, ctx)

        message, change = await self.app.store.pac_tx(apply)
        await self.app.proposals.settle_cards()
        if change and change[1] is not None:
            from dom.active_context.plan import Applied

            await self.ac.after_commit(Applied(events=[change[0]], ctx=change[1]))
        return message

    async def _ask_wording(self, entry_id: int, rev: int) -> None:
        """Edit wording in the DM: a forced reply; the owner's reply is the new predicate (§3.3)."""
        from aiogram.types import ForceReply

        from dom.telegram.executor import send_text

        owner = self.ac.owner_id
        if owner is None:
            return
        sent = await send_text(self.app.bot, owner, "What should it say? Start with \"is\" or \"has\".",
                               sleep=self.app.sleep, literal=True, reply_markup=ForceReply())
        if isinstance(message_id := getattr(sent, "message_id", None), int):
            def remember(conn: sqlite3.Connection) -> None:
                st = db.state(conn)
                st["notices"]["edit_prompt"] = {"msg": message_id, "entry": entry_id, "rev": rev}
                db.set_notices(conn, st["notices"])

            await self.app.store.pac_tx(remember)

    async def edit_prompt(self, reply_to: int | None) -> dict | None:
        if reply_to is None:
            return None
        prompt = await self.app.store.pac_read(lambda c: db.state(c)["notices"].get("edit_prompt"))
        return prompt if prompt and prompt.get("msg") == reply_to else None

    async def edit(self, entry_id: int, rev: int, predicate: str, *, via: str) -> tuple[bool, str]:
        """Edit an entry's wording (a pending draft or an active entry): V1-V9 again. V3 re-reads the draft's sources
        by their ids; if they are gone it runs against nothing. An active entry's new wording is held if visible."""
        predicate = " ".join(predicate.strip().casefold().split())
        row = await self.app.store.pac_read(db.entry, entry_id)
        if row is None or row["rev"] != rev:
            return False, "That changed since; see the dashboard"
        sources = await self.app.store.pac_read(_source_texts, row)
        refusal = await self.check(predicate, sources, family=None, self_id=entry_id)
        if refusal is not None:
            return False, refusal.reason
        now = self.ac.now()
        env = self.ac.notes.env()

        def apply(conn: sqlite3.Connection):
            current = db.entry(conn, entry_id)
            if current is None or current["rev"] != rev:
                raise db.Refused("stale", "That changed since; see the dashboard")
            conn.execute("UPDATE pac_entries SET predicate = ?, rev = rev + 1 WHERE id = ?", (predicate, entry_id))
            if current["status"] == "pending":
                sync_pending_cards(conn)
            event_id = db.event(conn, "entry_edit", now, stage=via, entry_id=entry_id,
                                target=f"entry|{entry_id}", prior={"predicate": current["predicate"], "rev": rev})
            ctx = db.Ctx(now, event_id=event_id)
            db.recompute(conn, ctx, mode=env["mode"], owner_id=env["owner_id"], covers_on=env["covers"])
            st = db.state(conn)
            st["notices"].pop("edit_prompt", None)
            db.set_notices(conn, st["notices"])
            return event_id, ctx, current["status"], current["proposal_id"]

        try:
            event_id, ctx, status, proposal_id = await self.app.store.pac_tx(apply)
        except db.Refused as refused:
            return False, refused.message
        from dom.active_context.plan import Applied

        await self.ac.after_commit(Applied(events=[event_id], ctx=ctx))
        if status == "pending" and proposal_id and via == "words":
            await self.send_card(proposal_id, f"New activity: \"The owner {predicate}\"", "Edited. Approve it?",
                                 entry_id, rev + 1)
        return True, "Saved"

    # ---- hygiene (§3.4) ------------------------------------------------------------------------------------------

    async def add(self, family: str, predicate: str, slot: str | None) -> tuple[bool, str]:
        predicate = " ".join(predicate.strip().casefold().split())
        refusal = await self.check(predicate, [], family=family)
        if refusal is not None:
            return False, refusal.reason
        now = self.ac.now()

        def insert(conn: sqlite3.Connection) -> int:
            parent = db.general_of(conn, family)
            cur = conn.execute(
                "INSERT INTO pac_entries (family, level, parent_id, predicate, slot, status, origin, created_at) "
                "VALUES (?, 'specific', ?, ?, ?, 'active', 'owner', ?)",
                (family, parent["id"] if parent else None, predicate, slot, db.iso(now)),
            )
            db.event(conn, "entry_add", now, entry_id=int(cur.lastrowid))
            return int(cur.lastrowid)

        await self.app.store.pac_tx(insert)
        return True, "Added"

    async def hygiene(self, op: str, entry_id: int, rev: int, *, into: int | None = None,
                      family: str | None = None) -> tuple[bool, str]:
        """Merge A into B, archive, re-parent, restore and delete; each through the commit path."""
        now = self.ac.now()
        env = self.ac.notes.env()
        if op == "restore":
            row = await self.app.store.pac_read(db.entry, entry_id)
            if row is None or row["rev"] != rev:
                return False, "That changed since; see the dashboard"
            refusal = await self.check(row["predicate"], [], family=None, self_id=entry_id)
            if refusal is not None:
                return False, refusal.reason

        def apply(conn: sqlite3.Connection):
            row = db.entry(conn, entry_id)
            if row is None or row["rev"] != rev:
                raise db.Refused("stale", "That changed since; see the dashboard")
            pick = db.pick(conn)
            seq = pick["seq"] if pick else db.latest_owner_seq(conn, env["owner_id"])
            if op == "merge":
                target = db.entry(conn, into)
                if target is None or target["status"] != "active" or target["id"] == entry_id or row["level"] != "specific":
                    raise db.Refused("bad", "Merge needs another active entry")
                conn.execute("UPDATE pac_entries SET status = 'archived', merged_into = ?, rev = rev + 1 WHERE id = ?",
                             (into, entry_id))
                conn.execute("UPDATE pac_entries SET uses = uses + ? WHERE id = ?", (row["uses"], into))
                _drop_entry_rows(conn, entry_id, now)
                if pick and pick["entry_id"] == entry_id and db.live_pick(conn, now):
                    db.write_pick(conn, now, entry_id=into, cover=None, until=db.parse(pick["until"]),
                                  source_ids=json.loads(pick["source_msg_ids"] or "{}").get("ids", []), seq=seq,
                                  action="pick", stage="merge", check_seq=False)
            elif op == "archive":
                if row["family"] == BUSY and row["level"] == "general":
                    raise db.Refused("bad", "'busy' is the fallback and stays")
                conn.execute("UPDATE pac_entries SET status = 'archived', rev = rev + 1 WHERE id = ?", (entry_id,))
                _drop_entry_rows(conn, entry_id, now)
                if pick and pick["entry_id"] == entry_id and db.live_pick(conn, now):
                    parent = db.general_of(conn, row["family"]) if row["level"] == "specific" else db.busy_entry(conn)
                    db.write_pick(conn, now, entry_id=parent["id"] if parent else None, cover=None,
                                  until=db.parse(pick["until"]) if parent else None, source_ids=[], seq=seq,
                                  action="pick", stage="archive", check_seq=False)
            elif op == "reparent":
                parent = db.general_of(conn, family or "")
                if parent is None or row["level"] != "specific" or family == BUSY:
                    raise db.Refused("bad", "Pick a family to move it to")
                count = len(db.specifics(conn, family))
                if count >= MAX_SPECIFICS:
                    raise db.Refused("full", f"12 of 12 in '{family}': archive or merge one to add more")
                conn.execute("UPDATE pac_entries SET family = ?, parent_id = ?, rev = rev + 1 WHERE id = ?",
                             (family, parent["id"], entry_id))
                _drop_entry_rows(conn, entry_id, now)
            elif op == "restore":
                if row["status"] not in ("rejected", "expired", "archived"):
                    raise db.Refused("bad", "Only a rejected, expired or archived entry is restored")
                if row["level"] == "specific" and len(db.specifics(conn, row["family"])) >= MAX_SPECIFICS:
                    raise db.Refused(
                        "full", f"{MAX_SPECIFICS} of {MAX_SPECIFICS} in '{row['family']}': archive or merge one to add more",
                    )
                conn.execute("UPDATE pac_entries SET status = 'active', merged_into = NULL, rev = rev + 1 WHERE id = ?",
                             (entry_id,))
            elif op == "delete":
                if row["status"] == "active" or row["origin"] == "seed" and row["level"] == "general":
                    raise db.Refused("bad", "Archive it first")
                conn.execute("DELETE FROM pac_card_state WHERE entry_id = ?", (entry_id,))
                conn.execute("DELETE FROM pac_evidence WHERE entry_id = ?", (entry_id,))
                conn.execute("UPDATE pac_entries SET merged_into = NULL WHERE merged_into = ?", (entry_id,))
                conn.execute("UPDATE pac_entries SET parent_id = NULL WHERE parent_id = ?", (entry_id,))
                if pick and pick["entry_id"] == entry_id:
                    conn.execute("UPDATE pac_pick SET entry_id = NULL, until = NULL WHERE id = 1")
                conn.execute("DELETE FROM pac_entries WHERE id = ?", (entry_id,))
            else:
                raise db.Refused("bad", "Unknown action")
            event_id = db.event(conn, f"entry_{op}", now, entry_id=entry_id)
            ctx = db.Ctx(now, event_id=event_id)
            db.recompute(conn, ctx, mode=env["mode"], owner_id=env["owner_id"], covers_on=env["covers"])
            return event_id, ctx

        try:
            event_id, ctx = await self.app.store.pac_tx(apply)
        except db.Refused as refused:
            return False, refused.message
        from dom.active_context.plan import Applied

        await self.ac.after_commit(Applied(events=[event_id], ctx=ctx))
        return True, "Saved"

    async def reset_list(self) -> None:
        await self.app.store.pac_tx(lambda conn: db.ensure_seeds(conn, self.ac.now(), reset=True))

    async def expire(self) -> None:
        """Drafts left 14 days become expired (the proposal expiry); V8 blocks an expired predicate for 30 days, then
        it is deleted."""
        now = self.ac.now()

        def apply(conn: sqlite3.Connection) -> None:
            for row in conn.execute(
                "SELECT e.id FROM pac_entries e LEFT JOIN proposals p ON p.id = e.proposal_id WHERE e.status = 'pending' "
                "AND (p.status = 'expired' OR e.created_at < ?)", (db.iso(now - timedelta(days=14)),),
            ).fetchall():
                conn.execute("UPDATE pac_entries SET status = 'expired', decided_at = ?, source_msg_ids = NULL, "
                             "proposal_id = NULL, rev = rev + 1 WHERE id = ?", (db.iso(now), row[0]))
            conn.execute("DELETE FROM pac_entries WHERE status = 'expired' AND decided_at < ?",
                         (db.iso(now - EXPIRED_BLOCK),))

        await self.app.store.pac_tx(apply)


def _drop_entry_rows(conn: sqlite3.Connection, entry_id: int, now: datetime) -> None:
    """A merge, archive or re-parent drops the entry's level rows (never copied: a merge grants nothing) and its
    learning cards."""
    conn.execute("DELETE FROM pac_levels WHERE subject = ?", (f"e:{entry_id}",))
    for row in conn.execute("SELECT proposal_id FROM pac_evidence WHERE entry_id = ? AND proposal_id IS NOT NULL",
                            (entry_id,)).fetchall():
        conn.execute("UPDATE proposals SET status = 'rejected', decided_at = ? WHERE id = ? AND status = 'pending'",
                     (db.iso(now), row[0]))
    conn.execute("DELETE FROM pac_evidence WHERE entry_id = ?", (entry_id,))


def _known_names(conn: sqlite3.Connection) -> list[str]:
    names: list[str] = []
    for row in conn.execute("SELECT preferred_name, display_name, current_handle FROM people_identities"):
        names.extend(value.lstrip("@") for value in row if value)
    for row in conn.execute("SELECT label FROM knowledge_entities WHERE kind IN ('person', 'place', 'project', 'goal')"):
        names.append(row[0])
    return [name for name in names if name and name.strip()]


def _may_draft(conn: sqlite3.Connection, family: str | None, source_ids: list[int], now: datetime) -> bool:
    pending = conn.execute(
        "SELECT source_msg_ids, created_at FROM pac_entries WHERE status = 'pending' AND origin = 'drafted'",
    ).fetchall()
    if len(pending) >= MAX_PENDING:
        return False
    for row in pending:
        at = db.parse(row["created_at"])
        if at is not None and now - at < SAME_WINDOW:
            return False
    if family:
        if len(db.specifics(conn, family)) >= MAX_SPECIFICS:
            return False
    elif len(db.families(conn)) >= MAX_FAMILIES:
        return False
    return True


def _prompt(conn: sqlite3.Connection, family: str | None) -> dict:
    families = [{"id": row["family"], "general": row["predicate"]} for row in db.families(conn) if row["family"] != BUSY]
    if family:
        entries = [r["predicate"] for r in conn.execute(
            "SELECT predicate FROM pac_entries WHERE family = ? AND status IN ('active', 'pending') ORDER BY id",
            (family,))]
    else:
        entries = [r["predicate"] for r in conn.execute(
            "SELECT predicate FROM pac_entries WHERE status = 'active' ORDER BY id LIMIT ?", (PROMPT_ENTRIES,))]
    rejected = [r["predicate"] for r in conn.execute(
        "SELECT predicate FROM pac_entries WHERE status IN ('rejected', 'expired', 'archived') "
        "ORDER BY COALESCE(decided_at, created_at) DESC LIMIT ?", (PROMPT_REJECTED,))]
    return {"families": families, "entries": entries[:PROMPT_ENTRIES], "rejected": rejected}


def _source_texts(conn: sqlite3.Connection, row: dict) -> list[str]:
    source = json.loads(row.get("source_msg_ids") or "{}") if row.get("source_msg_ids") else {}
    ids = [int(i) for i in source.get("ids", []) if isinstance(i, int)]
    if not ids:
        return []
    marks = ",".join("?" * len(ids))
    return [r[0] for r in conn.execute(f"SELECT text FROM messages WHERE id IN ({marks}) AND is_deleted = 0", ids)]


def _new_family_id(conn: sqlite3.Connection, predicate: str) -> str:
    base = "_".join(W.content_words(predicate)[:2]) or "drafted"
    base = re.sub(r"[^a-z_]", "", base)[:20] or "drafted"
    candidate, n = base, 2
    while conn.execute("SELECT 1 FROM pac_entries WHERE family = ?", (candidate,)).fetchone():
        candidate, n = f"{base}_{n}", n + 1
    return candidate


def _parse(reply: str | None) -> dict | None:
    if not reply:
        return None
    match = re.search(r"\{.*\}", reply, re.DOTALL)
    if not match:
        return None
    try:
        data = json.loads(match.group(0))
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def sync_pending_cards(conn: sqlite3.Connection) -> None:
    """Keep Waiting's wording and review revision tied to the entry, including edits from older versions."""
    for row in conn.execute(
        "SELECT p.id, p.body_json, e.family, e.predicate, e.rev FROM proposals p "
        "JOIN pac_entries e ON e.proposal_id = p.id "
        "WHERE p.kind = 'activity_draft' AND p.status = 'pending' AND e.status = 'pending' AND json_valid(p.body_json)",
    ).fetchall():
        body = json.loads(row["body_json"])
        if not isinstance(body, dict) or body.get("rev", 0) == row["rev"]:
            continue
        parent_text = None
        if not body.get("new_family"):
            parent = db.general_of(conn, row["family"])
            parent_text = _bare(parent["predicate"]) if parent else row["family"]
        body.update(predicate=row["predicate"], rev=row["rev"], family=row["family"])
        conn.execute("UPDATE proposals SET title = ?, body_json = ? WHERE id = ?",
                     (_draft_title(row["predicate"], parent_text), json.dumps(body, ensure_ascii=False), row["id"]))


def _draft_title(predicate: str, parent_text: str | None = None) -> str:
    kind = "a new kind" if parent_text is None else f'under "{parent_text}"'
    return f'New activity: "The owner {predicate}" ({kind})'


def _bare(predicate: str) -> str:
    return predicate[3:] if predicate.startswith("is ") else predicate
