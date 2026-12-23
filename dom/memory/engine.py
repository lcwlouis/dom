"""The one commit path for structured memory (spec §2.1, §6): every change is an op inside a change unit, logged with
the row before and after, so a whole unit, or one demotion, can be undone exactly.

A unit lives inside one transaction (`Store.pac_tx`): if any op is refused, the whole unit rolls back and nothing is
half applied. Undo checks that each fact still stands as the unit left it, and refuses to overwrite a later change.
Forget is the one hard delete: the fact goes, and its earlier audit events keep only "Forgotten fact".

    def save(conn):
        unit = open_unit(conn, "owner", "Added on the dashboard")
        return unit.add(entity_id, "Allergic to peanuts", voice="said", source_kind="owner", layer="hot")

    fact_id = await store.pac_tx(save)
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from dom import fact_match
from dom.memory import db
from dom.memory import visibility as vis

ACTORS = ("memory_pass", "import", "auto_demote", "date_age", "owner", "doctor", "migration", "undo")
FORGOTTEN = "Forgotten fact"
KEEP_IN_MIND_REASON = "You moved it back to Always in mind; Dom will ask before moving it down again"
LEAVE_OUT_REASON = "You took it back out of Always in mind; Dom won't move it up on his own"
_VOLATILE = frozenset({"updated_at", "last_used_at", "use_count", "_sources", "_links", "_uses"})
_OWNERISH = ("owner", "undo", "migration")  # actors that may widen who sees a fact past where it was said
# The excerpt of a source that is the owner saying, in their own words, that a fact still holds (`heard_again`): while
# one remains, the fact stays confirmed, whichever confirmation Undo takes back.
STILL_HOLDS = "The owner said it still holds"
_INVERSE = {"add": "remove", "remove": "add", "demote": "promote", "promote": "demote", "link": "unlink", "unlink": "link"}


class Refused(Exception):
    """An op the engine will not apply; the unit it was in rolls back."""

    def __init__(self, code: str, message: str = ""):
        super().__init__(message or code)
        self.code = code


class UndoConflict(Exception):
    """Undo found facts changed since the unit (by a later unit, or forgotten): it changed nothing."""

    def __init__(self, fact_ids: Sequence[int]):
        super().__init__(f"changed since: {list(fact_ids)}")
        self.fact_ids = tuple(fact_ids)


@dataclass
class Unit:
    conn: sqlite3.Connection
    id: int
    actor: str
    seq: int = 0
    corroborated: list[int] = field(default_factory=list)
    owner_chat: str = ""

    # ---- logging ----------------------------------------------------------

    def log(
        self,
        op: str,
        summary: str,
        *,
        fact_id: int | None = None,
        entity_id: int | None = None,
        inbox_id: int | None = None,
        before: dict[str, Any] | None = None,
        after: dict[str, Any] | None = None,
        reason: str = "",
    ) -> int:
        self.seq += 1
        cur = self.conn.execute(
            "INSERT INTO memory_events (unit_id, seq, fact_id, entity_id, inbox_id, op, summary, reason, before_json, "
            "after_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (self.id, self.seq, fact_id, entity_id, inbox_id, op, summary[:300], reason[:300], db.dumps(before),
             db.dumps(after), db.now()),
        )
        return int(cur.lastrowid)

    # ---- facts ------------------------------------------------------------

    def add(
        self,
        entity_id: int,
        text: str,
        *,
        voice: str,
        source_kind: str,
        said_by: int | None = None,
        source_chat_id: str | None = None,
        kind: str = "fact",
        layer: str = "warm",
        status: str = "current",
        policy: str = "auto",
        override: str | None = None,
        confirmed: bool = False,
        valid_from: str | None = None,
        valid_until: str | None = None,
        event_date: str | None = None,
        message_ids: Iterable[int] = (),
        import_batch_id: str | None = None,
        excerpt: str = "",
        links: Iterable[int] = (),
        reason: str = "",
        created_at: str | None = None,
        last_used_at: str | None = None,
        dedupe: bool = True,
    ) -> int:
        """A new fact on page `entity_id`. A fact someone "said" in a chat must rest on a message a person wrote
        (`db.human_message`): Dom's own replies and journal can never become facts about anyone. A fact already on the
        page word for word is corroborated (a new source) rather than written twice."""
        text = _text(text)
        entity = self._live_entity(entity_id)
        _check(voice in ("said", "inferred"), "bad_voice")
        _check(source_kind in ("chat", "import", "owner", "migration"), "bad_source_kind")
        _check(kind in db.FACT_KINDS and status in db.STATUSES and layer in db.LAYERS, "bad_field")
        _check(policy in db.POLICIES, "bad_policy")
        _check(override is None or vis.valid(override), "bad_visibility")
        self._may_set(override, {"source_kind": source_kind, "source_chat_id": source_chat_id})
        message_ids = tuple(dict.fromkeys(int(m) for m in message_ids))
        if source_kind == "chat":
            _check(source_chat_id is not None, "chat_fact_needs_chat")
            if voice == "said":
                _check(bool(message_ids), "said_needs_message")
            for message_id in message_ids:
                _check(db.human_message(self.conn, message_id), "not_a_human_message")
        digest = db.content_hash(text)
        if dedupe:
            same = self.conn.execute(
                "SELECT id FROM memory_facts WHERE about_entity_id = ? AND content_hash = ? "
                "AND status IN ('current', 'disputed') ORDER BY id LIMIT 1",
                (entity["id"], digest),
            ).fetchone()
            if same is not None:
                new = self._add_sources(same[0], message_ids, import_batch_id, excerpt)
                # A use once per message that backs it anew, and never a forward: one message (or someone else's
                # words passed on) can't make a fact look much used.
                if not message_ids or any(not db.forwarded(self.conn, m) for m in new):
                    db.used(self.conn, [int(same[0])])
                self.corroborated.append(int(same[0]))
                return int(same[0])
        stamp = db.now()
        cur = self.conn.execute(
            "INSERT INTO memory_facts (about_entity_id, text, voice, said_by_entity_id, source_chat_id, source_kind, "
            "kind, status, layer, demote_policy, visibility_override, confirmed_by_owner, valid_from, valid_until, "
            "event_date, last_used_at, content_hash, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (entity["id"], text, voice, said_by, None if source_chat_id is None else str(source_chat_id), source_kind,
             kind, status, layer, policy, override, int(confirmed), valid_from, valid_until, event_date,
             last_used_at or created_at or stamp, digest, created_at or stamp, stamp),
        )
        fact_id = int(cur.lastrowid)
        self._add_sources(fact_id, message_ids, import_batch_id, excerpt)
        for linked in dict.fromkeys(int(e) for e in links):
            if linked != entity["id"] and db.entity_row(self.conn, linked) is not None:
                self.conn.execute(
                    "INSERT OR IGNORE INTO memory_fact_links (fact_id, entity_id) VALUES (?, ?)", (fact_id, linked),
                )
        self.log("add", f"Added: {text}", fact_id=fact_id, after=db.fact_state(self.conn, fact_id), reason=reason)
        return fact_id

    def add_source(
        self, fact_id: int, *, message_ids: Iterable[int] = (), import_batch_id: str | None = None, excerpt: str = "",
    ) -> None:
        """Another message backing a fact: corroboration, not a change to what Dom knows, so it is not an event."""
        self._fact(fact_id)
        message_ids = tuple(int(m) for m in message_ids)
        for message_id in message_ids:
            _check(db.human_message(self.conn, message_id), "not_a_human_message")
        self._add_sources(fact_id, message_ids, import_batch_id, excerpt)

    def heard_again(self, fact_id: int, message_ids: Iterable[int], *, confirm: bool = False, reason: str = "") -> None:
        """Someone says a known fact still holds: the message becomes a source, so Dom has heard it lately
        (`db.HEARD_AT`), and the owner's word confirms it. One `confirm` event, so Undo takes the source back with the
        confirmation and the fact is no fresher than before."""
        before = self._fact_state(fact_id)
        message_ids = tuple(int(m) for m in message_ids)
        for message_id in message_ids:
            _check(db.human_message(self.conn, message_id), "not_a_human_message")
        self._add_sources(fact_id, message_ids, None, STILL_HOLDS if confirm else "")
        confirming = confirm and not before["confirmed_by_owner"]
        if confirming:  # confirming is using it: upkeep won't move it tonight
            stamp = db.now()
            self.conn.execute("UPDATE memory_facts SET confirmed_by_owner = 1, last_used_at = ?, updated_at = ? "
                              "WHERE id = ?", (stamp, stamp, fact_id))
        after = self._fact_state(fact_id)
        if confirming or after["_sources"] != before["_sources"]:
            self.log("confirm", f"{'Confirmed' if confirming else 'Heard again'}: {after['text']}", fact_id=fact_id,
                     before=before, after=after, reason=reason)

    def correct(self, fact_id: int, text: str, *, reason: str = "", confirmed: bool | None = None) -> None:
        """New wording for the same fact; History keeps the old. A day it moves moves its end with it (`moved_day`)."""
        text = _text(text)
        old = self._fact_state(fact_id)
        changes: dict[str, Any] = {
            "text": text, "content_hash": db.content_hash(text),
            "valid_until": moved_day(old["valid_until"], old["text"], text),
            "event_date": moved_day(old["event_date"], old["text"], text),
        }
        if confirmed is not None:
            changes["confirmed_by_owner"] = int(confirmed)
        self._update(fact_id, "correct", changes, "Corrected: {text}", reason)
        if old["content_hash"] != changes["content_hash"]:
            # Retire the question alongside its old wording. Undo restores both in the same unit.
            for (card,) in self.conn.execute(
                "SELECT id FROM memory_inbox WHERE kind='disputed' AND target_fact_id=? "
                "AND state IN ('needs_owner','waiting','refused')", (fact_id,),
            ).fetchall():
                self.inbox_resolve(card, "dismissed", reason="The fact was corrected")

    def replace(self, old_id: int, new_id: int, *, reason: str = "") -> None:
        """`old_id` is outdated by `new_id`: kept as Replaced, pointing at the newer fact."""
        _check(old_id != new_id, "same_fact")
        self._fact(new_id)
        self._update(old_id, "replace", {"status": "replaced", "superseded_by_fact_id": new_id},
                     "Replaced: {text}", reason)

    def merge(self, keep_id: int, other_ids: Iterable[int], text: str | None = None, *, reason: str = "") -> None:
        """Several facts that say one thing become `keep_id` (reworded to `text` if given); the others are Replaced by
        it and their sources move over, logged so Undo takes them back. Every id is checked before anything changes."""
        others = [int(o) for o in dict.fromkeys(other_ids) if int(o) != keep_id]
        _check(bool(others), "nothing_to_merge")
        self._fact(keep_id)
        for other in others:
            self._fact(other)
        if text is not None:
            _text(text)
            self.correct(keep_id, text, reason=reason)
        before = self._fact_state(keep_id)
        for other in others:
            self.conn.execute(
                "INSERT INTO memory_fact_sources (fact_id, message_id, import_batch_id, excerpt, noted_at) "
                "SELECT ?, message_id, import_batch_id, excerpt, noted_at FROM memory_fact_sources WHERE fact_id = ?",
                (keep_id, other),
            )
        after = db.fact_state(self.conn, keep_id)
        if after is not None and after["_sources"] != before["_sources"]:
            self.log("merge", f"Took in the sources of merged facts: {after['text']}", fact_id=keep_id,
                     before=before, after=after, reason=reason)
        for other in others:
            self._update(other, "merge", {"status": "replaced", "superseded_by_fact_id": keep_id},
                         "Merged into another fact: {text}", reason)

    def set_layer(self, fact_id: int, layer: str, *, reason: str = "") -> None:
        """Move a fact between Always in mind, Recalled when needed and Archive only. Never rewords it."""
        _check(layer in db.LAYERS, "bad_layer")
        before = self._fact(fact_id)
        if before["layer"] == layer:
            return
        order = {"hot": 0, "warm": 1, "cold": 2}
        op = "demote" if order[layer] > order[before["layer"]] else "promote"
        self._update(fact_id, op, {"layer": layer}, f"Moved to {db.LAYER_LABELS[layer]}: {{text}}", reason)

    def move_entity(self, fact_id: int, entity_id: int, *, reason: str = "") -> None:
        """File a fact on another page (a misfiled fact)."""
        entity = self._live_entity(entity_id)
        self._update(fact_id, "move_entity", {"about_entity_id": entity["id"]},
                     f"Moved to {entity['label']}'s page: {{text}}", reason)

    def confirm(self, fact_id: int, *, reason: str = "") -> None:
        self._update(fact_id, "confirm", {"confirmed_by_owner": 1, "last_used_at": db.now()}, "Confirmed: {text}",
                     reason)  # confirming is using it: upkeep won't move it tonight

    def set_visibility(self, fact_id: int, override: str | None, *, reason: str = "") -> None:
        """The fact's own audience (None: back to the page's default). Widening is for the owner alone; the caller
        (a dashboard action) checks the text for secrets first."""
        _check(override is None or vis.valid(override), "bad_visibility")
        self._may_set(override, self._fact(fact_id))
        self._update(fact_id, "set_visibility", {"visibility_override": override}, "Changed who can see: {text}",
                     reason)

    def set_policy(self, fact_id: int, policy: str, *, reason: str = "", snoozed_until: str | None = None) -> None:
        _check(policy in db.POLICIES, "bad_policy")
        self._update(fact_id, "set_policy", {"demote_policy": policy, "demote_ask_snoozed_until": snoozed_until},
                     "Changed how Dom may move: {text}", reason)

    def age_out(self, fact_id: int, *, reason: str = "") -> None:
        """A dated plan whose day has passed: Past, and out of Always in mind."""
        fact = self._fact(fact_id)
        changes: dict[str, Any] = {"status": "past"}
        if fact["layer"] == "hot":
            changes["layer"] = "warm"
        self._update(fact_id, "age_out", changes, "Moved to In the past: {text}", reason)

    def retire(self, fact_id: int, *, reason: str = "") -> None:
        """No longer true: Past, and Archive only. Kept, never deleted (Forget is the owner's alone)."""
        self._update(fact_id, "remove", {"status": "past", "layer": "cold"}, "No longer true: {text}", reason)

    def dispute(self, fact_id: int, *, reason: str = "") -> None:
        self._update(fact_id, "dispute", {"status": "disputed"}, "Disputed: {text}", reason)

    def resolve_dispute(self, fact_id: int, status: str = "current", *, reason: str = "") -> None:
        _check(status in db.STATUSES, "bad_status")
        self._update(fact_id, "resolve_dispute", {"status": status}, "Settled: {text}", reason)

    def drop(self, fact_id: int, *, summary: str, reason: str = "") -> None:
        """Take a fact off the owner's pages without forgetting it: for words that live on elsewhere (a line of Dom's
        own place note, which stays on his life page). The whole row, sources and links, stays in the event, so Undo
        puts it back under its own id. Never the owner's Forget (`forget_fact`), which keeps no words."""
        before = self._fact_state(fact_id)
        before["_uses"] = [row[0] for row in self.conn.execute(  # the table's cascade would lose them for Undo
            "SELECT used_at FROM memory_fact_uses WHERE fact_id = ? ORDER BY used_at", (fact_id,))]
        self.conn.execute("DELETE FROM memory_facts WHERE id = ?", (fact_id,))
        _drop_from_index(self.conn, fact_id, before["content_hash"])
        self.log("remove", summary.format(text=before["text"]), fact_id=fact_id, before=before, reason=reason)

    def touch(self, fact_ids: Iterable[int], at: str | None = None) -> None:
        """Recalled or corroborated: counts toward staying in mind. Not an event (no content changes)."""
        db.used(self.conn, fact_ids, at)

    # ---- pages ------------------------------------------------------------

    def set_default_visibility(self, entity_id: int, default: str, *, reason: str = "") -> None:
        _check(default in vis.DEFAULTS, "bad_visibility")
        _check(self.actor in _OWNERISH, "widen_needs_owner")
        before = self._live_entity(entity_id)
        if before["default_visibility"] == default:
            return
        self.conn.execute(
            "UPDATE memory_entities SET default_visibility = ?, updated_at = ? WHERE id = ?",
            (default, db.now(), entity_id),
        )
        self.log(
            "set_default_visibility", f"{before['label']}'s page: {vis.DEFAULT_LABELS[default]}",
            entity_id=entity_id, before=before, after=db.entity_row(self.conn, entity_id), reason=reason,
        )

    def link(self, fact_id: int, entity_id: int) -> None:
        before = self._fact_state(fact_id)
        self._live_entity(entity_id)
        if entity_id == before["about_entity_id"] or entity_id in before["_links"]:
            return
        self.conn.execute("INSERT INTO memory_fact_links (fact_id, entity_id) VALUES (?, ?)", (fact_id, entity_id))
        self.log("link", f"Linked: {before['text']}", fact_id=fact_id, entity_id=entity_id, before=before,
                 after=db.fact_state(self.conn, fact_id))

    def unlink(self, fact_id: int, entity_id: int, *, reason: str = "") -> None:
        before = self._fact_state(fact_id)
        if entity_id not in before["_links"]:
            return
        self.conn.execute("DELETE FROM memory_fact_links WHERE fact_id = ? AND entity_id = ?", (fact_id, entity_id))
        self.log("unlink", f"Unlinked: {before['text']}", fact_id=fact_id, entity_id=entity_id, before=before,
                 after=db.fact_state(self.conn, fact_id), reason=reason)

    def merge_page(self, other_id: int, keep_id: int, *, reason: str = "") -> None:
        """Two pages about one thing become one (`keep_id`): every fact on `other_id` moves over with its History, keeping
        exactly who can see it (never more); links and "said by" follow; `other_id` stays, merged, so old links and writers find
        `keep_id` (`db.find_entity`). Undo takes it all back."""
        _check(other_id != keep_id, "same_page")
        keep, other = self._live_entity(keep_id), self._live_entity(other_id)
        _check(keep["kind"] == other["kind"], "different_kinds")
        owner_chat = self.owner_chat
        moving = db.facts(self.conn, entity_ids=[other_id], layers=db.LAYERS, statuses=db.STATUSES)
        for fact in moving:
            audience = db.audience(fact, owner_chat)
            if vis.presence(audience, other["kind"], other_id) is not None:
                # An override on the surviving page cannot require the old person's presence.
                audience = vis.OWNER_DM
            self.unlink(fact["id"], keep_id, reason=reason)  # it lives there now: not "linked from" its own page
            self.move_entity(fact["id"], keep_id, reason=reason)
            moved = db.facts(self.conn, ids=[fact["id"]], layers=db.LAYERS, statuses=db.STATUSES)[0]
            if db.audience(moved, owner_chat) != audience:  # the new page's default would change who sees it
                self.set_visibility(fact["id"], audience, reason=reason)
        for (fact_id,) in self.conn.execute(
            "SELECT fact_id FROM memory_fact_links WHERE entity_id = ? ORDER BY fact_id", (other_id,),
        ).fetchall():
            self.unlink(fact_id, other_id, reason=reason)
            if db.fact_row(self.conn, fact_id)["about_entity_id"] != keep_id:  # type: ignore[index]
                self.link(fact_id, keep_id)
        for (fact_id,) in self.conn.execute(
            "SELECT id FROM memory_facts WHERE said_by_entity_id = ? ORDER BY id", (other_id,),
        ).fetchall():
            self._update(fact_id, "merge", {"said_by_entity_id": keep_id}, f"Said by {keep['label']}: {{text}}", reason)
        self.conn.execute(
            "UPDATE memory_entities SET merged_into_id = ?, updated_at = ? WHERE id = ?", (keep_id, db.now(), other_id),
        )
        self.log("merge", f"Merged {other['label']} into {keep['label']}", entity_id=other_id, before=other,
                 after=db.entity_row(self.conn, other_id), reason=reason)

    def drop_page(self, entity_id: int, *, summary: str, reason: str = "") -> None:
        """Remove an empty page: nothing lives on it, links to it, was merged into it or waits on it in the Inbox.
        The row stays in the event, so Undo puts it back."""
        before = self._live_entity(entity_id)
        _check(not page_in_use(self.conn, entity_id), "page_in_use")
        self.conn.execute("DELETE FROM memory_entities WHERE id = ?", (entity_id,))
        self.log("remove", summary.format(label=before["label"]), entity_id=entity_id, before=before, reason=reason)

    # ---- inbox ------------------------------------------------------------

    def inbox_create(
        self,
        kind: str,
        proposed_text: str,
        reason: str,
        *,
        state: str = "needs_owner",
        target_fact_id: int | None = None,
        candidate_entity_id: int | None = None,
        payload: str = "{}",
        import_batch_id: str | None = None,
        attempts: int = 0,
        errors: int = 0,
        retry_at: str | None = None,
    ) -> int:
        if kind == "disputed" and target_fact_id is not None:
            target = self._fact(target_fact_id)
            payload = db.dumps({**(db.loads(payload) or {}), "version": target["content_hash"]})
        stamp = db.now()
        cur = self.conn.execute(
            "INSERT INTO memory_inbox (kind, state, import_batch_id, target_fact_id, candidate_entity_id, "
            "proposed_text, payload_json, reason, attempts, errors, retry_at, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (kind, state, import_batch_id, target_fact_id, candidate_entity_id, proposed_text, payload, reason,
             attempts, errors, retry_at, stamp, stamp),
        )
        inbox_id = int(cur.lastrowid)
        self.log("inbox_create", f"For you to look at: {proposed_text}"[:300], inbox_id=inbox_id,
                 fact_id=target_fact_id, after=db.inbox_row(self.conn, inbox_id), reason=reason)
        return inbox_id

    def inbox_resolve(
        self, inbox_id: int, state: str = "resolved", *, reason: str = "", fact_id: int | None = None,
    ) -> None:
        """Close a card. `fact_id`: the fact it became, recorded on the card so a Forget of that fact blanks it too."""
        _check(state in ("resolved", "dismissed"), "bad_state")
        before = db.inbox_row(self.conn, inbox_id)
        _check(before is not None, "no_such_item")
        assert before is not None
        self.conn.execute(
            "UPDATE memory_inbox SET state = ?, resolved_unit_id = ?, updated_at = ?, "
            "target_fact_id = COALESCE(target_fact_id, ?) WHERE id = ?",
            (state, self.id, db.now(), fact_id, inbox_id),
        )
        self.log("inbox_resolve", f"Settled: {before['proposed_text']}"[:300], inbox_id=inbox_id,
                 fact_id=before["target_fact_id"], before=before, after=db.inbox_row(self.conn, inbox_id),
                 reason=reason)

    # ---- helpers ----------------------------------------------------------

    def _may_set(self, override: str | None, fact: dict[str, Any]) -> None:
        """Only the owner widens: any other writer may set an override no wider than where the fact was said."""
        if override is None or self.actor in _OWNERISH:
            return
        floor = vis.ceiling(fact, self.owner_chat)
        _check(vis.narrowest(override, floor) == override, "widen_needs_owner")

    def _fact(self, fact_id: int) -> dict[str, Any]:
        row = db.fact_row(self.conn, fact_id)
        _check(row is not None, "no_such_fact")
        assert row is not None
        return row

    def _fact_state(self, fact_id: int) -> dict[str, Any]:
        row = db.fact_state(self.conn, fact_id)
        _check(row is not None, "no_such_fact")
        assert row is not None
        return row

    def _live_entity(self, entity_id: int) -> dict[str, Any]:
        entity = db.entity_row(self.conn, entity_id)
        _check(entity is not None, "no_such_page")
        assert entity is not None
        _check(entity["merged_into_id"] is None, "page_merged")
        return entity

    def _update(self, fact_id: int, op: str, changes: dict[str, Any], summary: str, reason: str) -> None:
        before = self._fact_state(fact_id)
        if all(before.get(key) == value for key, value in changes.items()):
            return
        sets = ", ".join(f"{key} = ?" for key in changes)
        self.conn.execute(
            f"UPDATE memory_facts SET {sets}, updated_at = ? WHERE id = ?", (*changes.values(), db.now(), fact_id),
        )
        after = db.fact_state(self.conn, fact_id)
        assert after is not None
        self.log(op, summary.format(text=after["text"]), fact_id=fact_id, before=before, after=after, reason=reason)

    def _add_sources(
        self, fact_id: int, message_ids: Sequence[int], import_batch_id: str | None, excerpt: str,
    ) -> list[int]:
        """The messages (and the batch or excerpt) as sources of the fact. Returns the messages that were new."""
        stamp = db.now()
        existing = {s["message_id"] for s in db.sources(self.conn, fact_id) if s["message_id"] is not None}
        new = []
        for message_id in message_ids:
            if message_id not in existing:
                new.append(message_id)
                existing.add(message_id)
                self.conn.execute(
                    "INSERT INTO memory_fact_sources (fact_id, message_id, excerpt, noted_at) VALUES (?, ?, ?, ?)",
                    (fact_id, message_id, excerpt[:300], stamp),
                )
        if not message_ids and (import_batch_id or excerpt):
            self.conn.execute(
                "INSERT INTO memory_fact_sources (fact_id, import_batch_id, excerpt, noted_at) VALUES (?, ?, ?, ?)",
                (fact_id, import_batch_id, excerpt[:300], stamp),
            )
        return new


def page_in_use(conn: sqlite3.Connection, entity_id: int) -> bool:
    """Whether anything holds a page: a fact on it, said by it or linked to it, a page merged into it, an open Inbox
    card naming it, or one of Dom's feelings about it."""
    return bool(conn.execute(
        "SELECT EXISTS (SELECT 1 FROM memory_facts WHERE about_entity_id = ?1 OR said_by_entity_id = ?1) "
        "OR EXISTS (SELECT 1 FROM memory_fact_links WHERE entity_id = ?1) "
        "OR EXISTS (SELECT 1 FROM memory_entities WHERE merged_into_id = ?1) "
        "OR EXISTS (SELECT 1 FROM memory_inbox WHERE candidate_entity_id = ?1 "
        "AND state IN ('needs_owner', 'waiting', 'refused')) "
        "OR EXISTS (SELECT 1 FROM dom_reflections WHERE about_entity_id = ?1)",
        (entity_id,),
    ).fetchone()[0])


def open_unit(conn: sqlite3.Connection, actor: str, label: str, *, chat_id: str | None = None, reason: str = "") -> Unit:
    """A new change unit inside the caller's transaction."""
    if actor not in ACTORS:
        raise ValueError(f"unknown actor {actor!r}")
    assert conn.in_transaction, "a change unit runs inside one transaction (Store.pac_tx)"
    cur = conn.execute(
        "INSERT INTO memory_change_units (actor, chat_id, label, reason, created_at) VALUES (?, ?, ?, ?, ?)",
        (actor, chat_id, label[:200], reason[:300], db.now()),
    )
    owner = conn.execute(
        "SELECT telegram_user_id FROM memory_entities WHERE kind = 'owner' AND entity_key = 'owner'",
    ).fetchone()
    return Unit(conn, int(cur.lastrowid), actor, owner_chat=str(owner[0]) if owner and owner[0] is not None else "")


def drop_if_empty(unit: Unit) -> None:
    """A unit that logged nothing (every op was a no-op) leaves no row in Recent changes."""
    if unit.seq == 0:
        unit.conn.execute("DELETE FROM memory_change_units WHERE id = ?", (unit.id,))


# ---- undo ---------------------------------------------------------------------


def _events(conn: sqlite3.Connection, where: str, args: Sequence[Any]) -> list[dict[str, Any]]:
    cols = ("id", "unit_id", "seq", "fact_id", "entity_id", "inbox_id", "op", "summary", "before_json", "after_json",
            "undone_by_unit_id")
    return [dict(zip(cols, row)) for row in conn.execute(
        f"SELECT {', '.join(cols)} FROM memory_events WHERE {where} ORDER BY seq DESC", args,
    )]


_TABLES = {"memory_facts": db.FACT_COLUMNS, "memory_entities": db.ENTITY_COLUMNS, "memory_inbox": db.INBOX_COLUMNS}


def _target(event: dict[str, Any]) -> tuple[str, int] | None:
    """The table and row an event changed."""
    if event["op"] in ("inbox_create", "inbox_resolve"):
        return ("memory_inbox", event["inbox_id"])
    if event["op"] == "set_default_visibility":
        return ("memory_entities", event["entity_id"])
    if event["fact_id"] is not None:
        return ("memory_facts", event["fact_id"])
    if event["entity_id"] is not None:  # a page itself (`Unit.merge_page`, `Unit.drop_page`)
        return ("memory_entities", event["entity_id"])
    return None


def _current(conn: sqlite3.Connection, table: str, row_id: int) -> dict[str, Any] | None:
    if table == "memory_facts":
        return db.fact_state(conn, row_id)
    if table == "memory_entities":
        return db.entity_row(conn, row_id)
    return db.inbox_row(conn, row_id)


def _same(a: dict[str, Any] | None, b: dict[str, Any] | None) -> bool:
    if a is None or b is None:
        return a is None and b is None
    keys = (set(a) | set(b)) - _VOLATILE
    return all(a.get(key) == b.get(key) for key in keys)


def _reversible(event: dict[str, Any]) -> bool:
    return event["op"] != "forget" and (event["before_json"] is not None or event["after_json"] is not None)


@dataclass(frozen=True)
class _Change:
    """What one event changed on its row: the columns, and the links and sources it added or removed."""

    fields: tuple[str, ...]
    links_added: frozenset[int]
    links_removed: frozenset[int]
    sources_added: tuple[dict[str, Any], ...]
    sources_removed: tuple[dict[str, Any], ...]


def _change(before: dict[str, Any], after: dict[str, Any]) -> _Change:
    keys = (set(before) | set(after)) - _VOLATILE
    before_links, after_links = set(before.get("_links", [])), set(after.get("_links", []))
    before_sources = {s["id"]: s for s in before.get("_sources", [])}
    after_sources = {s["id"]: s for s in after.get("_sources", [])}
    return _Change(
        tuple(sorted(k for k in keys if before.get(k) != after.get(k))),
        frozenset(after_links - before_links), frozenset(before_links - after_links),
        tuple(s for i, s in after_sources.items() if i not in before_sources),
        tuple(s for i, s in before_sources.items() if i not in after_sources),
    )


def _clean(conn: sqlite3.Connection, event: dict[str, Any], undone_with: frozenset[int] = frozenset()) -> bool:
    """Whether what the event changed still stands as the event left it. A change made later to other columns of the
    same fact does not block it; a later change to the same columns, or a later Forget, does."""
    target = _target(event)
    if target is None or not _reversible(event):
        return False
    before, after = db.loads(event["before_json"]), db.loads(event["after_json"])
    current = _current(conn, *target)
    if after is None:  # the event deleted the row
        return current is None
    if current is None:
        return False
    if before is None:  # the event made the row: undoing deletes it, so it must be untouched and nothing may point at it
        pointing = {row[0] for row in conn.execute(
            "SELECT id FROM memory_facts WHERE superseded_by_fact_id = ? AND id != ?", (target[1], target[1]),
        )} if target[0] == "memory_facts" else set()
        if pointing - undone_with:  # a fact outside this undo was replaced by this one
            return False
        return _same(current, after)
    change = _change(before, after)
    if target[0] == "memory_facts" and "text" in change.fields:
        # Fact snapshots omit inherited defaults. The first subsequent page
        # change records the default in force when the old wording was edited.
        page = db.entity_row(conn, before["about_entity_id"])
        now = db.entity_row(conn, current["about_entity_id"])
        if not page or not now:
            return False
        later = conn.execute(
            "SELECT before_json FROM memory_events WHERE entity_id = ? AND op = 'set_default_visibility' "
            "AND id > ? ORDER BY id LIMIT 1", (page["id"], event["id"]),
        ).fetchone()
        if later:
            page = db.loads(later[0])
            if not page:
                return False
        owner = conn.execute("SELECT telegram_user_id FROM memory_entities WHERE kind = 'owner'").fetchone()
        owner_chat = str(owner[0]) if owner else ""
        old = vis.effective(before, page, owner_chat)
        new = vis.effective(current, now, owner_chat)
        if vis.wider(old, new, required=vis.presence(old, page["kind"], page["id"]),
                     resulting=vis.presence(new, now["kind"], now["id"])):
            return False
    if {"visibility_override", "about_entity_id"}.intersection(change.fields):
        if not _same(current, after):
            return False  # restoring an audience must never publish a later edit
        if before.get("visibility_override") is None and conn.execute(
            "SELECT 1 FROM memory_events WHERE entity_id = ? AND op = 'set_default_visibility' "
            "AND id > ? AND unit_id != ? AND undone_by_unit_id IS NULL LIMIT 1",
            (before["about_entity_id"], event["id"], event["unit_id"]),
        ).fetchone():
            return False  # the default that undo would inherit has changed
    if "default_visibility" in change.fields:
        # Page events carry no snapshots of inheriting facts. Refuse if an
        # inheriting fact was added, moved or edited after the page change.
        if conn.execute(
            "SELECT 1 FROM memory_facts f JOIN memory_events e ON e.fact_id = f.id "
            "WHERE f.about_entity_id = ? AND f.visibility_override IS NULL AND e.id > ? "
            "AND e.unit_id != ? LIMIT 1", (target[1], event["id"], event["unit_id"]),
        ).fetchone():
            return False
    if "layer" in change.fields and current.get("superseded_by_fact_id") != after.get("superseded_by_fact_id"):
        return False  # reworded since: its successor took the layer, so moving only the old row back undoes nothing
    links = set(current.get("_links", []))
    sources = {s["id"] for s in current.get("_sources", [])}
    return (all(current.get(k) == after.get(k) for k in change.fields)
            and change.links_added <= links and not (change.links_removed & links)
            and all(s["id"] in sources for s in change.sources_added))


def undo_events(conn: sqlite3.Connection, unit_id: int) -> list[dict[str, Any]]:
    """The exact outstanding events in reversal order, shared by preview and execution."""
    return [e for e in _events(conn, "unit_id = ? AND undone_by_unit_id IS NULL", (unit_id,)) if _reversible(e)]


def undoable(conn: sqlite3.Connection, unit_id: int) -> bool:
    row = conn.execute("SELECT actor, undone_by_unit_id FROM memory_change_units WHERE id = ?", (unit_id,)).fetchone()
    if row is None or row[0] == "migration" or row[1] is not None:
        return False
    return bool(undo_events(conn, unit_id))


def undo_unit(conn: sqlite3.Connection, unit_id: int, *, partial: bool = False, label: str = "") -> int:
    """Reverse a whole unit in one new `undo` unit, newest op first. If any fact changed since in a way the unit's
    ops touched (a later edit of the same field, or a Forget), nothing is undone and `UndoConflict` names those facts,
    unless `partial`, which undoes the untouched ops only. Undoing Dom's move of a fact out of (or into) Always in mind
    also makes Dom ask before moving it again (M3)."""
    unit = conn.execute("SELECT actor, undone_by_unit_id, label FROM memory_change_units WHERE id = ?",
                        (unit_id,)).fetchone()
    if unit is None:
        raise Refused("no_such_unit")
    actor, undone_by, unit_label = unit
    if actor == "migration":
        raise Refused("migration_not_undoable", "The move to layered memory can't be undone from here.")
    if undone_by is not None:
        raise Refused("already_undone")
    events = undo_events(conn, unit_id)
    if not events:
        raise Refused("nothing_to_undo")
    dirty = _dirty(conn, events)
    conflict = sorted({e["fact_id"] for e in events if e["id"] in dirty and e["fact_id"] is not None})
    if dirty and (not partial or len(dirty) == len(events)):
        raise UndoConflict(conflict)
    undo = open_unit(conn, "undo", label or f"Undid: {unit_label}")
    for event in events:
        if event["id"] in dirty:
            continue
        _reverse(undo, event)
        if event["op"] in ("demote", "promote") and actor not in ("owner", "undo") and event["fact_id"] is not None:
            fact = db.fact_row(conn, event["fact_id"])
            if fact is not None and fact["demote_policy"] != "locked":  # never lower a lock
                undo.set_policy(event["fact_id"], "ask",
                                reason=KEEP_IN_MIND_REASON if event["op"] == "demote" else LEAVE_OUT_REASON)
    if not dirty:
        conn.execute("UPDATE memory_change_units SET undone_by_unit_id = ? WHERE id = ?", (undo.id, unit_id))
    return undo.id


def _dirty(conn: sqlite3.Connection, events: list[dict[str, Any]]) -> set[int]:
    """Ids of events whose change no longer stands. A row's events in one unit stand or fall together: each must
    still hold as the unit finally left the row, so a later change to any column one of them touched blocks them all.
    Facts the unit took off a page it then deleted fall with that delete: Undo would put them back onto the page's
    id, which another page may hold by now (page ids can be reused)."""
    dirty: set[int] = set()
    rows: dict[tuple[str, int], list[dict[str, Any]]] = {}
    for event in events:  # newest first
        target = _target(event)
        if target is None:
            dirty.add(event["id"])
        else:
            rows.setdefault(target, []).append(event)
    ok: dict[tuple[str, int], bool] = {}
    for target, row in rows.items():
        # facts this same undo reverses, whose pointers at a fact the unit made go back with them
        undone_with = frozenset(t[1] for t, good in ok.items() if good and t[0] == "memory_facts")
        final = row[0]["after_json"]
        ok[target] = all(_clean(conn, {**event, "after_json": final}, undone_with) for event in row)
    lost = {t[1] for t, good in ok.items()
            if not good and t[0] == "memory_entities" and rows[t][0]["after_json"] is None}
    for target, row in rows.items():
        if lost and target[0] == "memory_facts" and any(
            event["entity_id"] in lost or (db.loads(event["before_json"]) or {}).get("about_entity_id") in lost
            for event in row
        ):
            ok[target] = False
        if not ok[target]:
            dirty.update(event["id"] for event in row)
    return dirty


def _reverse(undo: Unit, event: dict[str, Any]) -> None:
    table, row_id = _target(event)  # type: ignore[misc]
    before, after = db.loads(event["before_json"]), db.loads(event["after_json"])
    conn = undo.conn
    was = _current(conn, table, row_id)
    if before is None:
        conn.execute(f"DELETE FROM {table} WHERE id = ?", (row_id,))
    elif after is None:
        _insert(conn, table, before)
    else:
        change = _change(before, after)
        fields = [k for k in change.fields if k in _TABLES[table] and k != "id"]
        if fields:
            conn.execute(
                f"UPDATE {table} SET {', '.join(f'{k} = ?' for k in fields)} WHERE id = ?",
                (*[before.get(k) for k in fields], row_id),
            )
        if table == "memory_facts":
            for entity_id in change.links_added:
                conn.execute("DELETE FROM memory_fact_links WHERE fact_id = ? AND entity_id = ?", (row_id, entity_id))
            for entity_id in change.links_removed:
                conn.execute("INSERT OR IGNORE INTO memory_fact_links (fact_id, entity_id) VALUES (?, ?)",
                             (row_id, entity_id))
            for source in change.sources_added:
                conn.execute("DELETE FROM memory_fact_sources WHERE id = ?", (source["id"],))
            for source in change.sources_removed:
                _insert_source(conn, row_id, source)
            if "confirmed_by_owner" in fields or any(s.get("excerpt") == STILL_HOLDS for s in change.sources_added):
                # What confirms the fact now: a time the owner said it still holds that stands, or another
                # confirmation (its add, the dashboard) that wasn't undone.
                conn.execute("UPDATE memory_facts SET confirmed_by_owner = ? WHERE id = ?",
                             (int(_still_confirmed(conn, row_id, event["id"])), row_id))
    undo.log(
        _INVERSE.get(event["op"], event["op"]), f"Undone: {event['summary']}"[:300],
        fact_id=event["fact_id"], entity_id=event["entity_id"], inbox_id=event["inbox_id"],
        before=was, after=_current(conn, table, row_id),
    )
    conn.execute("UPDATE memory_events SET undone_by_unit_id = ? WHERE id = ?", (undo.id, event["id"]))


def _still_confirmed(conn: sqlite3.Connection, fact_id: int, undoing: int) -> bool:
    """Whether a fact stays confirmed once event `undoing` is undone: a source of the owner saying it still holds
    remains, or a live event other than a `still` (its add, a confirm on the dashboard) confirmed it."""
    if conn.execute("SELECT 1 FROM memory_fact_sources WHERE fact_id = ? AND excerpt = ?",
                    (fact_id, STILL_HOLDS)).fetchone():
        return True
    for event in _events(conn, "fact_id = ? AND undone_by_unit_id IS NULL AND id != ?", (fact_id, undoing)):
        before, after = db.loads(event["before_json"]), db.loads(event["after_json"])
        if after is None or not after.get("confirmed_by_owner") or (before or {}).get("confirmed_by_owner"):
            continue
        if before is None or not any(s.get("excerpt") == STILL_HOLDS for s in _change(before, after).sources_added):
            return True
    return False


def _insert(conn: sqlite3.Connection, table: str, row: dict[str, Any]) -> None:
    """Put back a row an event deleted, with its own id. Facts never reuse an id (AUTOINCREMENT); a page id can be
    reused, which `_dirty` catches before this runs (the page's delete event is then not clean)."""
    plain = {k: row.get(k) for k in _TABLES[table] if k in row}
    conn.execute(
        f"INSERT INTO {table} ({', '.join(plain)}) VALUES ({', '.join('?' for _ in plain)})", tuple(plain.values()),
    )
    if table == "memory_facts":
        for source in row.get("_sources", []):
            _insert_source(conn, row["id"], source)
        conn.executemany("INSERT INTO memory_fact_uses (fact_id, used_at) VALUES (?, ?)",
                         [(row["id"], at) for at in row.get("_uses", [])])
        for entity_id in row.get("_links", []):
            if db.entity_row(conn, entity_id) is not None:
                conn.execute("INSERT OR IGNORE INTO memory_fact_links (fact_id, entity_id) VALUES (?, ?)",
                             (row["id"], entity_id))


def _insert_source(conn: sqlite3.Connection, fact_id: int, source: dict[str, Any]) -> None:
    taken = conn.execute("SELECT 1 FROM memory_fact_sources WHERE id = ?", (source["id"],)).fetchone()
    conn.execute(
        "INSERT INTO memory_fact_sources (id, fact_id, message_id, import_batch_id, excerpt, noted_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (None if taken else source["id"], fact_id, source.get("message_id"), source.get("import_batch_id"),
         source.get("excerpt") or "", source.get("noted_at") or db.now()),
    )


def undo_demotion(conn: sqlite3.Connection, event_id: int) -> int:
    """"Keep in mind" on one move down: back to the layer it came from, and Dom asks before moving it again (M3)."""
    found = _events(conn, "id = ?", (event_id,))
    if not found or found[0]["op"] != "demote" or found[0]["fact_id"] is None:
        raise Refused("not_a_demotion")
    event = found[0]
    if event["undone_by_unit_id"] is not None:
        raise Refused("already_undone")
    fact = db.fact_row(conn, event["fact_id"])
    before, after = db.loads(event["before_json"]), db.loads(event["after_json"])
    if fact is None or before is None or after is None or fact["layer"] != after.get("layer"):
        raise UndoConflict([event["fact_id"]])
    unit = open_unit(conn, "owner", "Kept in mind", reason=KEEP_IN_MIND_REASON)
    unit.set_layer(event["fact_id"], before["layer"], reason=KEEP_IN_MIND_REASON)
    if fact["demote_policy"] != "locked":  # never lower a lock
        unit.set_policy(event["fact_id"], "ask", reason=KEEP_IN_MIND_REASON)
    conn.execute("UPDATE memory_events SET undone_by_unit_id = ? WHERE id = ?", (unit.id, event_id))
    if not conn.execute(
        "SELECT 1 FROM memory_events WHERE unit_id = ? AND undone_by_unit_id IS NULL AND op != 'set_policy'",
        (event["unit_id"],),
    ).fetchone():
        conn.execute("UPDATE memory_change_units SET undone_by_unit_id = ? WHERE id = ? AND undone_by_unit_id IS NULL",
                     (unit.id, event["unit_id"]))
    return unit.id


# ---- forget -------------------------------------------------------------------


@dataclass(frozen=True)
class ForgetPreview:
    text: str
    history: int
    pages: tuple[str, ...]
    always_in_mind: bool
    messages: int


def forget_preview(conn: sqlite3.Connection, fact_id: int) -> ForgetPreview:
    """What the Forget dialog lists: the wording, how many History entries go, and every page it leaves."""
    fact = db.fact_row(conn, fact_id)
    if fact is None:
        raise Refused("no_such_fact")
    pages = [row[0] for row in conn.execute(
        "SELECT label FROM memory_entities WHERE id = ? UNION ALL SELECT e.label FROM memory_fact_links l "
        "JOIN memory_entities e ON e.id = l.entity_id WHERE l.fact_id = ?",
        (fact["about_entity_id"], fact_id),
    )]
    history = conn.execute("SELECT COUNT(*) FROM memory_events WHERE fact_id = ?", (fact_id,)).fetchone()[0]
    messages = conn.execute(
        "SELECT COUNT(*) FROM memory_fact_sources WHERE fact_id = ? AND message_id IS NOT NULL", (fact_id,),
    ).fetchone()[0]
    return ForgetPreview(fact["text"], history, tuple(pages), fact["layer"] == "hot", messages)


def wordings(conn: sqlite3.Connection, fact: dict[str, Any]) -> set[str]:
    """Every wording the fact has had: now, and in its History."""
    found = {fact["text"]}
    for before, after in conn.execute(
        "SELECT before_json, after_json FROM memory_events WHERE fact_id = ?", (fact["id"],),
    ):
        for snap in (db.loads(before), db.loads(after)):
            if snap and isinstance(snap.get("text"), str):
                found.add(snap["text"])
    return found


def forget_fact(
    conn: sqlite3.Connection, fact_id: int, *, exclude_messages: bool = False, actor: str = "owner",
    label: str = "Forgot a fact", chat_id: str | None = None,
) -> int:
    """Forget (M6): the fact is deleted, and every earlier audit event about it, and every Inbox card it came from or
    is named on, keeps only "Forgotten fact" (no wording, no snapshot). One content-free line records that a fact was
    forgotten. With `exclude_messages`, the messages it rested on leave Dom's search too (they stay in the chat).
    The owner confirms first, but for what a person said themselves and asked Dom to forget (`dom.memory.forget_request`,
    whose `label` never holds the wording)."""
    fact = db.fact_row(conn, fact_id)
    if fact is None:
        raise Refused("no_such_fact")
    message_ids = [s["message_id"] for s in db.sources(conn, fact_id) if s["message_id"] is not None]
    texts = wordings(conn, fact)
    secure = conn.execute("PRAGMA secure_delete").fetchone()[0]
    conn.execute("PRAGMA secure_delete = ON")  # freed pages are zeroed, so the words are not left in the file
    try:
        unit = open_unit(conn, actor, label, chat_id=chat_id)
        cards = {row[0] for row in conn.execute("SELECT id FROM memory_inbox WHERE target_fact_id = ?", (fact_id,))}
        # The same words on a card about another fact, or another page, are not this fact's: they stay as they are.
        for text in texts:
            cards.update(row[0] for row in conn.execute(
                "SELECT id FROM memory_inbox WHERE proposed_text = ? AND (target_fact_id IN "
                "(SELECT id FROM memory_facts WHERE superseded_by_fact_id = ?) OR (target_fact_id IS NULL "
                "AND (candidate_entity_id IS NULL OR candidate_entity_id = ?)))",
                (text, fact_id, fact["about_entity_id"])))
        for card in cards:
            conn.execute(
                "UPDATE memory_inbox SET proposed_text = ?, payload_json = '{}', reason = ?, updated_at = ?, "
                "state = CASE WHEN state IN ('needs_owner', 'waiting') AND (kind = 'demote_ask' OR target_fact_id = ?) "
                "THEN 'dismissed' ELSE state END WHERE id = ?",
                (FORGOTTEN, FORGOTTEN, db.now(), fact_id, card),
            )
        marks = ", ".join("?" for _ in cards)
        conn.execute(
            "UPDATE memory_events SET summary = ?, reason = '', before_json = NULL, after_json = NULL "
            f"WHERE fact_id = ?{f' OR inbox_id IN ({marks})' if cards else ''}",
            (FORGOTTEN, fact_id, *cards),
        )
        _blank_edits(conn, fact_id)
        _drop_from_index(conn, fact_id, fact["content_hash"])
        conn.execute("DELETE FROM memory_facts WHERE id = ?", (fact_id,))
        conn.execute("INSERT INTO memory_facts_fts(memory_facts_fts) VALUES ('optimize')")
        if exclude_messages:
            hide_messages(conn, message_ids)
        unit.log("forget", FORGOTTEN, fact_id=fact_id)
    finally:
        conn.execute(f"PRAGMA secure_delete = {int(secure)}")
    return unit.id


def _blank_edits(conn: sqlite3.Connection, fact_id: int) -> None:
    """Take the wording out of every memory-edit card on this fact. One still waiting can't be approved any more (the
    fact is gone), so `Proposals.close_stale` closes it."""
    for row_id, title, raw in conn.execute(
        "SELECT id, title, body_json FROM proposals WHERE kind = 'memory_edit' AND json_valid(body_json) "
        "AND (json_extract(body_json, '$.fact') = ?1 OR json_extract(body_json, '$.into') = ?1)", (fact_id,),
    ).fetchall():
        body = json.loads(raw)
        kept = {key: body[key] for key in ("op", "page", "fact", "into", "version", "file", "closed") if key in body}
        conn.execute(
            "UPDATE proposals SET title = ?, body_json = ? WHERE id = ?",
            (f"{body.get('file') or 'Memory'}: {FORGOTTEN}",
             json.dumps(kept | {"old": FORGOTTEN, "new": FORGOTTEN, "diff": "", "reason": FORGOTTEN}), row_id),
        )


def hide_messages(conn: sqlite3.Connection, message_ids: Sequence[int]) -> None:
    """Keep these messages out of Dom's search. They stay in the chat and in the table."""
    if message_ids:
        marks = ", ".join("?" for _ in message_ids)
        conn.execute(f"UPDATE messages SET excluded_from_memory = 1 WHERE id IN ({marks})", tuple(message_ids))
        conn.execute(f"DELETE FROM knowledge_facts WHERE message_id IN ({marks})", tuple(message_ids))


def _drop_from_index(conn: sqlite3.Connection, fact_id: int, digest: str) -> None:
    conn.execute("DELETE FROM knowledge_facts WHERE memory_fact_id = ?", (fact_id,))
    try:
        conn.execute(
            "DELETE FROM knowledge_vectors WHERE content_hash = ? AND NOT EXISTS "
            "(SELECT 1 FROM knowledge_facts WHERE content_hash = ?)",
            (digest, digest),
        )
    except sqlite3.OperationalError:  # no vector table in this database
        pass


# ---- helpers ------------------------------------------------------------------


def _text(text: str) -> str:
    try:
        return db.normalise_text(text)
    except ValueError as exc:
        raise Refused("bad_text", str(exc)) from exc


def _check(ok: bool, code: str) -> None:
    if not ok:
        raise Refused(code)


_ISO_DAY = re.compile(r"\d{4}-\d{2}-\d{2}")


# The memory writer's note on a change it made, a bracket that opens with the change: "(corrected 11 Dec 2026 from Thu
# 7 Jan)", "(moved from Wed 13 Jan)", "(was Sat 16 Jan)".
_CHANGE_NOTE = re.compile(
    r"\s*\(\s*(?:corrected|moved|changed|updated|rescheduled|was)\b[^()]*\)", re.IGNORECASE,
)


def moved_day(day: str | None, old: str, new: str) -> str | None:
    """A dated fact's `valid_until` (or `event_date`) once its wording goes from `old` to `new` (R4-2: the vinyl swap
    moved to Sun 24 Jan 2027 and still ran "until 2027-01-23"): moved as far as the fact's date moved, from one full
    date to another ("Sat 23 Jan 2027" to "Sun 24 Jan 2027", "23 Jan 2027" to "24 Jan 2028"; the old day named again
    without its year, "moved from Wed 13 Jan", is not a new one).

    The writer's own note on a change ("(corrected 11 Dec 2026 from Thu 7 Jan)", "(moved from …)") names no date of
    the fact and is left out of both wordings (F-5). When the new wording still names the filed day, adding or
    changing a second date leaves the fact's own where it was, unless it explicitly moved from the filed day.

    It fails safe by staying as it was, the end the fact was filed with, whenever the move is not one sure pair: the old
    wording names more than one date and none is `day`, the new one more than one other, or either date has no year (a
    year can't be worked out the way the memory pass worked it out on filing, from the message dates, so none is
    guessed)."""
    if not day or not _ISO_DAY.fullmatch(day):
        return day
    old, new = _CHANGE_NOTE.sub("", old), _CHANGE_NOTE.sub("", new)
    before = set(fact_match.named_dates(old))
    after = fact_match.named_dates(new)
    filed = date.fromisoformat(day)
    if (filed.month, filed.day, filed.year) in before:
        kept_day = next((d for d in after if d[:2] == (filed.month, filed.day) and d[2] in (None, filed.year)), None)
        if kept_day:
            # "Moved from 22 Dec to 24 Dec" and "24 Dec, moved from 22 Dec" both name the old day as history.
            move = re.search(r"\b(?:moved|changed|rescheduled|postponed)\s+from\s+", new, re.IGNORECASE)
            if len(after) != 2 or not move:
                return day
            # The origin itself must name the old date. A venue move can also have two dates.
            origin = re.split(r"\b(?:to|until)\b", new[move.end():], maxsplit=1, flags=re.IGNORECASE)[0]
            if fact_match.named_dates(origin) != [kept_day]:
                return day
        before = {(filed.month, filed.day, filed.year)}
    if len(before) != 1:
        return day
    was = next(iter(before))
    kept = set(fact_match.named_dates(old))  # a date the old wording named too is no new one
    came = {named for named in after
            if named not in kept and not (named[:2] == was[:2] and named[2] in (None, was[2]))}
    if len(came) != 1:
        return day
    now = next(iter(came))
    if was[2] is None or now[2] is None:
        return day
    try:
        return (date.fromisoformat(day) + (date(now[2], now[0], now[1]) - date(was[2], was[0], was[1]))).isoformat()
    except (ValueError, OverflowError):
        return day
