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

import sqlite3
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

from dom.memory import db
from dom.memory import visibility as vis

ACTORS = ("memory_pass", "import", "auto_demote", "date_age", "owner", "doctor", "migration", "undo")
FORGOTTEN = "Forgotten fact"
KEEP_IN_MIND_REASON = "You moved it back to Always in mind; Dom will ask before moving it down again"
_VOLATILE = frozenset({"updated_at", "last_used_at", "use_count", "_sources", "_links"})
_INVERSE = {"add": "remove", "remove": "add", "demote": "promote", "promote": "demote"}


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
                self._add_sources(same[0], message_ids, import_batch_id, excerpt)
                self.conn.execute(
                    "UPDATE memory_facts SET use_count = use_count + 1, last_used_at = ? WHERE id = ?",
                    (db.now(), same[0]),
                )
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

    def correct(self, fact_id: int, text: str, *, reason: str = "", confirmed: bool | None = None) -> None:
        """New wording for the same fact; History keeps the old."""
        text = _text(text)
        changes: dict[str, Any] = {"text": text, "content_hash": db.content_hash(text)}
        if confirmed is not None:
            changes["confirmed_by_owner"] = int(confirmed)
        self._update(fact_id, "correct", changes, "Corrected: {text}", reason)

    def replace(self, old_id: int, new_id: int, *, reason: str = "") -> None:
        """`old_id` is outdated by `new_id`: kept as Replaced, pointing at the newer fact."""
        _check(old_id != new_id, "same_fact")
        self._fact(new_id)
        self._update(old_id, "replace", {"status": "replaced", "superseded_by_fact_id": new_id},
                     "Replaced: {text}", reason)

    def merge(self, keep_id: int, other_ids: Iterable[int], text: str | None = None, *, reason: str = "") -> None:
        """Several facts that say one thing become `keep_id` (reworded to `text` if given); the others are Replaced by
        it and their sources move over. All or nothing, like every unit."""
        others = [int(o) for o in dict.fromkeys(other_ids) if int(o) != keep_id]
        _check(bool(others), "nothing_to_merge")
        if text is not None:
            self.correct(keep_id, text, reason=reason)
        for other in others:
            self._fact(other)
            self.conn.execute(
                "INSERT INTO memory_fact_sources (fact_id, message_id, import_batch_id, excerpt, noted_at) "
                "SELECT ?, message_id, import_batch_id, excerpt, noted_at FROM memory_fact_sources WHERE fact_id = ?",
                (keep_id, other),
            )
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
        self._update(fact_id, "confirm", {"confirmed_by_owner": 1}, "Confirmed: {text}", reason)

    def set_visibility(self, fact_id: int, override: str | None, *, reason: str = "") -> None:
        """The fact's own audience (None: back to the page's default). Widening is for the owner alone; the caller
        (a dashboard action) checks the text for secrets first."""
        _check(override is None or vis.valid(override), "bad_visibility")
        _check(self.actor in ("owner", "undo", "migration") or override in (None, vis.OWNER_DM), "widen_needs_owner")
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
        self._update(fact_id, "age_out", changes, "Moved to Past plans: {text}", reason)

    def dispute(self, fact_id: int, *, reason: str = "") -> None:
        self._update(fact_id, "dispute", {"status": "disputed"}, "Disputed: {text}", reason)

    def resolve_dispute(self, fact_id: int, status: str = "current", *, reason: str = "") -> None:
        _check(status in db.STATUSES, "bad_status")
        self._update(fact_id, "resolve_dispute", {"status": status}, "Settled: {text}", reason)

    def touch(self, fact_ids: Iterable[int], at: str | None = None) -> None:
        """Recalled or corroborated: counts toward staying in mind. Not an event (no content changes)."""
        stamp = at or db.now()
        for fact_id in fact_ids:
            self.conn.execute(
                "UPDATE memory_facts SET last_used_at = ?, use_count = use_count + 1 WHERE id = ?", (stamp, fact_id),
            )

    # ---- pages ------------------------------------------------------------

    def set_default_visibility(self, entity_id: int, default: str, *, reason: str = "") -> None:
        _check(default in vis.DEFAULTS, "bad_visibility")
        _check(self.actor in ("owner", "undo", "migration"), "widen_needs_owner")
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

    def inbox_resolve(self, inbox_id: int, state: str = "resolved", *, reason: str = "") -> None:
        _check(state in ("resolved", "dismissed"), "bad_state")
        before = db.inbox_row(self.conn, inbox_id)
        _check(before is not None, "no_such_item")
        assert before is not None
        self.conn.execute(
            "UPDATE memory_inbox SET state = ?, resolved_unit_id = ?, updated_at = ? WHERE id = ?",
            (state, self.id, db.now(), inbox_id),
        )
        self.log("inbox_resolve", f"Settled: {before['proposed_text']}"[:300], inbox_id=inbox_id,
                 fact_id=before["target_fact_id"], before=before, after=db.inbox_row(self.conn, inbox_id),
                 reason=reason)

    # ---- helpers ----------------------------------------------------------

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
    ) -> None:
        stamp = db.now()
        existing = {s["message_id"] for s in db.sources(self.conn, fact_id) if s["message_id"] is not None}
        for message_id in message_ids:
            if message_id not in existing:
                self.conn.execute(
                    "INSERT INTO memory_fact_sources (fact_id, message_id, excerpt, noted_at) VALUES (?, ?, '', ?)",
                    (fact_id, message_id, stamp),
                )
        if not message_ids and (import_batch_id or excerpt):
            self.conn.execute(
                "INSERT INTO memory_fact_sources (fact_id, import_batch_id, excerpt, noted_at) VALUES (?, ?, ?, ?)",
                (fact_id, import_batch_id, excerpt[:300], stamp),
            )


def open_unit(conn: sqlite3.Connection, actor: str, label: str, *, chat_id: str | None = None, reason: str = "") -> Unit:
    """A new change unit inside the caller's transaction."""
    if actor not in ACTORS:
        raise ValueError(f"unknown actor {actor!r}")
    cur = conn.execute(
        "INSERT INTO memory_change_units (actor, chat_id, label, reason, created_at) VALUES (?, ?, ?, ?, ?)",
        (actor, chat_id, label[:200], reason[:300], db.now()),
    )
    return Unit(conn, int(cur.lastrowid), actor)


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


def _target(event: dict[str, Any]) -> tuple[str, int] | None:
    """The table and row an event changed."""
    if event["op"] in ("inbox_create", "inbox_resolve"):
        return ("memory_inbox", event["inbox_id"])
    if event["op"] == "set_default_visibility":
        return ("memory_entities", event["entity_id"])
    if event["fact_id"] is not None:
        return ("memory_facts", event["fact_id"])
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


def _clean(conn: sqlite3.Connection, event: dict[str, Any]) -> bool:
    """Whether the row an event changed still stands exactly as the event left it."""
    target = _target(event)
    if target is None or not _reversible(event):
        return False
    return _same(_current(conn, *target), db.loads(event["after_json"]))


def undoable(conn: sqlite3.Connection, unit_id: int) -> bool:
    row = conn.execute("SELECT actor, undone_by_unit_id FROM memory_change_units WHERE id = ?", (unit_id,)).fetchone()
    if row is None or row[0] == "migration" or row[1] is not None:
        return False
    return any(_reversible(e) and e["undone_by_unit_id"] is None for e in _events(conn, "unit_id = ?", (unit_id,)))


def undo_unit(conn: sqlite3.Connection, unit_id: int, *, partial: bool = False, label: str = "") -> int:
    """Reverse a whole unit in one new `undo` unit, newest op first. If any fact changed since (a later edit, or a
    Forget), nothing is undone and `UndoConflict` names those facts, unless `partial`, which undoes the untouched ops
    only. Undoing Dom's move of a fact out of Always in mind also makes Dom ask before moving it again (M3)."""
    unit = conn.execute("SELECT actor, undone_by_unit_id, label FROM memory_change_units WHERE id = ?",
                        (unit_id,)).fetchone()
    if unit is None:
        raise Refused("no_such_unit")
    actor, undone_by, unit_label = unit
    if actor == "migration":
        raise Refused("migration_not_undoable", "The move to layered memory can't be undone from here.")
    if undone_by is not None:
        raise Refused("already_undone")
    events = [e for e in _events(conn, "unit_id = ? AND undone_by_unit_id IS NULL", (unit_id,)) if _reversible(e)]
    if not events:
        raise Refused("nothing_to_undo")
    dirty = _dirty(conn, events)
    if dirty and not partial:
        raise UndoConflict(sorted({e["fact_id"] for e in dirty if e["fact_id"] is not None}))
    undo = open_unit(conn, "undo", label or f"Undid: {unit_label}")
    reversed_all = True
    for event in events:
        if event in dirty:
            reversed_all = False
            continue
        _reverse(undo, event)
        if actor == "auto_demote" and event["op"] == "demote" and event["fact_id"] is not None:
            undo.set_policy(event["fact_id"], "ask", reason=KEEP_IN_MIND_REASON)
    if reversed_all:
        conn.execute("UPDATE memory_change_units SET undone_by_unit_id = ? WHERE id = ?", (undo.id, unit_id))
    return undo.id


def _dirty(conn: sqlite3.Connection, events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Events whose row changed after them. Within the unit, only each row's last event must match the row now; its
    earlier events are checked against the event that came after them."""
    dirty, latest = [], {}
    for event in events:  # newest first
        target = _target(event)
        key = target
        if key is None:
            dirty.append(event)
            continue
        if key not in latest:
            latest[key] = event
            if not _clean(conn, event):
                dirty.append(event)
        elif latest[key] in dirty:
            dirty.append(event)
        else:
            later = latest[key]
            if not _same(db.loads(later["before_json"]), db.loads(event["after_json"])):
                dirty.append(event)
            latest[key] = event
    return dirty


def _reverse(undo: Unit, event: dict[str, Any]) -> None:
    table, row_id = _target(event)  # type: ignore[misc]
    before, after = db.loads(event["before_json"]), db.loads(event["after_json"])
    _restore(undo.conn, table, row_id, before)
    now_row = _current(undo.conn, table, row_id)
    undo.log(
        _INVERSE.get(event["op"], event["op"]), f"Undone: {event['summary']}"[:300],
        fact_id=event["fact_id"], entity_id=event["entity_id"], inbox_id=event["inbox_id"],
        before=after, after=now_row,
    )
    undo.conn.execute("UPDATE memory_events SET undone_by_unit_id = ? WHERE id = ?", (undo.id, event["id"]))


def _restore(conn: sqlite3.Connection, table: str, row_id: int, row: dict[str, Any] | None) -> None:
    if row is None:
        conn.execute(f"DELETE FROM {table} WHERE id = ?", (row_id,))
        return
    plain = {k: v for k, v in row.items() if not k.startswith("_")}
    exists = conn.execute(f"SELECT 1 FROM {table} WHERE id = ?", (row_id,)).fetchone()
    if exists:
        sets = ", ".join(f"{k} = ?" for k in plain if k != "id")
        conn.execute(f"UPDATE {table} SET {sets} WHERE id = ?", (*[v for k, v in plain.items() if k != "id"], row_id))
    else:
        conn.execute(
            f"INSERT INTO {table} ({', '.join(plain)}) VALUES ({', '.join('?' for _ in plain)})", tuple(plain.values()),
        )
    if table == "memory_facts":
        conn.execute("DELETE FROM memory_fact_sources WHERE fact_id = ?", (row_id,))
        for source in row.get("_sources", []):
            conn.execute(
                "INSERT INTO memory_fact_sources (id, fact_id, message_id, import_batch_id, excerpt, noted_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (source["id"], row_id, source["message_id"], source["import_batch_id"], source["excerpt"],
                 source["noted_at"]),
            )
        conn.execute("DELETE FROM memory_fact_links WHERE fact_id = ?", (row_id,))
        for entity_id in row.get("_links", []):
            conn.execute("INSERT OR IGNORE INTO memory_fact_links (fact_id, entity_id) VALUES (?, ?)",
                         (row_id, entity_id))


def undo_demotion(conn: sqlite3.Connection, event_id: int) -> int:
    """"Keep in mind" on one move out of Always in mind: back in, and Dom asks before moving it again (M3)."""
    found = _events(conn, "id = ?", (event_id,))
    if not found or found[0]["op"] != "demote" or found[0]["fact_id"] is None:
        raise Refused("not_a_demotion")
    event = found[0]
    if event["undone_by_unit_id"] is not None:
        raise Refused("already_undone")
    fact = db.fact_row(conn, event["fact_id"])
    after = db.loads(event["after_json"])
    if fact is None or after is None or fact["layer"] != after.get("layer"):
        raise UndoConflict([event["fact_id"]])
    unit = open_unit(conn, "owner", "Kept in mind", reason=KEEP_IN_MIND_REASON)
    unit.set_layer(event["fact_id"], "hot", reason=KEEP_IN_MIND_REASON)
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


def forget_fact(conn: sqlite3.Connection, fact_id: int, *, exclude_messages: bool = False) -> int:
    """Forget (M6): the fact is deleted, and every earlier audit event about it keeps only "Forgotten fact" (no
    wording, no snapshot). One content-free line records that a fact was forgotten. With `exclude_messages`, the
    messages it rested on leave Dom's search too (they stay in the chat). Never automatic; the owner confirms first."""
    fact = db.fact_row(conn, fact_id)
    if fact is None:
        raise Refused("no_such_fact")
    message_ids = [s["message_id"] for s in db.sources(conn, fact_id) if s["message_id"] is not None]
    secure = conn.execute("PRAGMA secure_delete").fetchone()[0]
    conn.execute("PRAGMA secure_delete = ON")  # freed pages are zeroed, so the words are not left in the file
    try:
        unit = open_unit(conn, "owner", "Forgot a fact")
        # Inbox cards about it carry its wording (an ask to demote) or point at it: closed and blanked.
        conn.execute(
            "UPDATE memory_inbox SET proposed_text = ?, payload_json = '{}', state = 'dismissed', updated_at = ? "
            "WHERE target_fact_id = ? AND kind = 'demote_ask'",
            (FORGOTTEN, db.now(), fact_id),
        )
        conn.execute(
            "UPDATE memory_events SET summary = ?, reason = '', before_json = NULL, after_json = NULL "
            "WHERE fact_id = ?",
            (FORGOTTEN, fact_id),
        )
        _drop_from_index(conn, fact_id, fact["content_hash"])
        conn.execute("DELETE FROM memory_facts WHERE id = ?", (fact_id,))
        conn.execute("INSERT INTO memory_facts_fts(memory_facts_fts) VALUES ('optimize')")
        if exclude_messages and message_ids:
            marks = ", ".join("?" for _ in message_ids)
            conn.execute(f"UPDATE messages SET excluded_from_memory = 1 WHERE id IN ({marks})", message_ids)
            conn.execute(f"DELETE FROM knowledge_facts WHERE message_id IN ({marks})", message_ids)
        unit.log("forget", FORGOTTEN, fact_id=fact_id)
    finally:
        conn.execute(f"PRAGMA secure_delete = {int(secure)}")
    return unit.id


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
