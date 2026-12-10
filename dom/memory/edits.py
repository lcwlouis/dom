"""Memory-edit cards on structured facts (spec §5.3): with layered memory on, Dom's `propose_memory_edit` and the memory
doctor's fixes name a fact by its id, and the owner's Approve changes that fact through the engine, as one change unit
in Recent changes that Undo takes back. The prompt, recall and search read the facts, so an approved fix is what Dom
uses from his next turn on, and no start-up catch-up from the old note files can bring a removed line back.

A card is still a `memory_edit` proposal (one approval flow, one review queue on the dashboard and in Telegram), with
a body that says which fact and what happens to it:

    {"page": 3, "fact": 12, "op": "retire", "file": "Your page", "old": "Likes tea", "new": "",
     "version": <hash of "Likes tea">, "reason": "...", "diff": "..."}

`op` is one of OPS: `add` (a new fact on `page`, the owner's own words, so only his DM sees it until he widens it),
`correct` (new words, History keeps the old), `retire` (no longer true: out of the prompt and search, kept in
Archive only), `age_out` (a plan whose day has passed) or `merge` (a copy, merged `into` the fact that says it).
`old` and `new` are the fact's words before and after, so the card's diff, one card per fact and the dashboard's
grouping by `file` (the page's name) work as they do for a note.

The old note files are frozen copies once the notes have moved: a note edit waiting from before the move is closed as
"moved" (`moved_note`), and the doctor files fresh cards on the facts. Dom's journals stay notes.
"""

from __future__ import annotations

import sqlite3
from datetime import date
from difflib import unified_diff
from pathlib import Path
from typing import Any

from dom import notes
from dom.memory import db, engine, migrate, screen
from dom.memory import visibility as vis
from dom.style import scrub_dashes

OPS = ("add", "correct", "retire", "age_out", "merge")
LIVE = ("current", "disputed")  # a fact Dom may be using, so one a card may change
USED = ("hot", "warm")  # the layers Dom reads (Always in mind, Recalled when needed): Archive only is out of his sight
PRIVATE_PHRASE = 12  # an owner-only fact this long, copied into a shared fact's new words, is refused

# What the propose_memory_edit tool asks for, as the stored op.
_REQUESTS = {"add": "add", "replace": "correct", "remove": "retire", "age_out": "age_out", "merge": "merge"}


def is_fact_edit(body: dict) -> bool:
    """Whether a memory-edit body changes a structured fact (rather than a note file)."""
    return isinstance(body.get("page"), int) and body.get("op") in OPS


def moved_note(home: Path, rel: object) -> bool:
    """Whether a note's lines moved to layered memory: a waiting edit to it can't reach what Dom reads any more. Dom's
    journals never move, nor do his own place notes (they stay on his life page)."""
    if not isinstance(rel, str):
        return False
    live = notes.live_rel(rel)
    if live in ("private/USER.md", "private/NOTES.md", "memory/MEMORY.md"):
        return True
    parts = live.split("/")
    if len(parts) != 3 or parts[0] != "memory" or parts[1] not in ("people", "chats", "places", "projects", "goals"):
        return False
    return not migrate._dom_place_note(live, migrate.dom_places(home))


def page_name(entity: dict[str, Any]) -> str:
    """How a card names a page: "Your page", "Fran's page", "Garden page"."""
    if entity["kind"] == "owner":
        return "Your page"
    if entity["kind"] == "person":
        return f"{entity['label']}'s page"
    return f"{entity['label']} page"


def _same(text: str) -> str:
    """A fact's words as Dom quotes them: the prompt shows them without dashes (P1)."""
    return scrub_dashes(text)


def _live_fact(conn: sqlite3.Connection, fact_id: object) -> dict[str, Any]:
    if isinstance(fact_id, bool) or not isinstance(fact_id, int):
        raise ValueError("`fact` must be a fact id")
    row = db.fact_row(conn, fact_id)
    if row is None or row["status"] not in LIVE or row["layer"] not in USED:
        raise ValueError(f"fact {fact_id} is not in memory now")
    return row


def _note_page(conn: sqlite3.Connection, owner_id: int, rel: str) -> int:
    """The page a note's lines moved to: where an `add` naming that note goes."""
    page = migrate._page_for(rel, owner_id, migrate._labels(conn))
    if page is None:
        raise ValueError(f"{rel} has no page in layered memory")
    kind, key, label = page
    if kind == "owner":
        return db.owner_entity(conn, owner_id)
    found = db.find_entity(conn, kind, key)
    if found is not None:
        return int(found["id"])
    return db.ensure_entity(
        conn, kind, key, label, str(owner_id),
        telegram_user_id=int(key) if kind == "person" and key.isdigit() else None,
        telegram_chat_id=key if kind in ("group", "person") and key.lstrip("-").isdigit() else None,
    )


def _find(conn: sqlite3.Connection, owner_id: int, rel: str | None, words: str) -> dict[str, Any]:
    """The one fact Dom means by `words` (a few words of it, as the prompt showed them): on the page of the note he
    named first, then anywhere. Raises ValueError when none or several hold them."""
    wanted = _same(words)
    found = [f for f in db.facts(conn, layers=USED, statuses=LIVE) if wanted in _same(f["text"])]
    if rel is not None and len(found) > 1 and (page := migrate._page_for(rel, owner_id, {})) is not None:
        here = db.find_entity(conn, page[0], page[1])
        found = [f for f in found if here is not None and f["about_entity_id"] == here["id"]] or found
    if len(found) != 1:
        hint = "; quote more of the one you mean, or give its `fact` id from memory_checkup" if found else ""
        raise ValueError(f"`old` must be in exactly one fact in memory, found {len(found)}{hint}")
    return found[0]


def _private_copy(conn: sqlite3.Connection, owner_id: int, fact: dict[str, Any], old: str, new: str, config: Any) -> None:
    """Refuse new words for a fact other chats may read when they copy a password or key, or one of the owner's
    DM-only facts, into it (the notes' rule against moving private lines into public ones)."""
    full = db.facts(conn, ids=[fact["id"]], layers=db.LAYERS, statuses=db.STATUSES)[0]
    if db.audience(full, str(owner_id)) == vis.OWNER_DM:
        return
    if screen.looks_secret(new, config):
        raise ValueError("Cannot move credentials into a fact other chats read.")
    folded, before = new.casefold(), old.casefold()
    for other in db.facts(conn, statuses=LIVE):
        text = other["text"].casefold()
        if (other["id"] != fact["id"] and len(text) >= PRIVATE_PHRASE and text in folded and text not in before
                and db.audience(other, str(owner_id)) == vis.OWNER_DM):
            raise ValueError("Cannot move a fact only your DM sees into one other chats read.")


def prepare(conn: sqlite3.Connection, owner_id: int, request: dict, config: Any = None) -> tuple[str, dict]:
    """Validate a memory-edit request on the facts and build its card's title and body. `request` holds `reason` and
    `op` (add, replace, remove, age_out, merge), and for the rest either `fact` (an id) or `old` (a few words of one
    fact, with `in_line` when they are in several places of it); replace takes `text`, the new words for `old`; add
    takes `text` and `file` (the note whose page it goes on); merge takes `into`, the fact that already says it all.
    Raises ValueError with what to do instead."""
    from dom.memory_edit import clean_reason, resolve_note_path

    reason = clean_reason(request.get("reason"))
    asked = request.get("op")
    if asked == "set":
        raise ValueError("With layered memory there is no whole note to rewrite: change one fact at a time.")
    op = _REQUESTS.get(asked) if isinstance(asked, str) else None
    if op is None:
        raise ValueError(f"op must be one of {', '.join(_REQUESTS)}")
    rel = resolve_note_path(request["file"]) if request.get("file") not in (None, "") else None
    text = request.get("text", "")
    body: dict[str, Any] = {"op": op, "reason": reason}
    if op == "add":
        if not isinstance(text, str) or not text.strip():
            raise ValueError("add needs non-empty `text`")
        if rel is None:
            raise ValueError("add needs `file`: the note whose page the fact goes on")
        try:
            words = db.normalise_text(text)
        except ValueError as error:
            raise ValueError(f"add needs one line of up to {db.MAX_TEXT} characters ({error})") from None
        page = _note_page(conn, owner_id, rel)
        body |= {"page": page, "fact": None, "old": "", "new": words, "version": ""}
    else:
        old_words = request.get("old")
        if request.get("fact") is not None:
            fact = _live_fact(conn, request.get("fact"))
        elif isinstance(old_words, str) and old_words.strip():
            within = request.get("in_line")
            fact = _find(conn, owner_id, rel, within if isinstance(within, str) and within.strip() else old_words)
        else:
            raise ValueError(f"{asked} needs `old` (a few words of the fact) or its `fact` id")
        if db.disputed(conn, fact["id"]):  # one question per change (R3-1): the memory pass already asked this one
            raise ValueError("a change to that fact already waits for the owner in their Inbox: propose nothing; "
                             "say it waits for them")
        body |= {"page": fact["about_entity_id"], "fact": fact["id"], "old": fact["text"],
                 "version": fact["content_hash"]}
        if op == "correct":
            if not isinstance(text, str):
                raise ValueError("replace needs `text`")
            if not isinstance(old_words, str) or not old_words:
                old_words = fact["text"]
            current = _same(fact["text"]) if old_words not in fact["text"] else fact["text"]
            if (count := current.count(old_words)) != 1:
                raise ValueError(f"`old` must match exactly once in that fact, found {count}")
            try:
                new = db.normalise_text(current.replace(old_words, text, 1))
            except ValueError as error:
                raise ValueError(f"the new words must be one line of up to {db.MAX_TEXT} characters ({error})") from None
            if new == fact["text"]:
                raise ValueError("That edit makes no change.")
            _private_copy(conn, owner_id, fact, fact["text"], new, config)
            body["new"] = new
        elif op == "merge":
            into = _live_fact(conn, request.get("into"))
            if into["id"] == fact["id"]:
                raise ValueError("a fact can't be merged into itself")
            body |= {"new": "", "into": into["id"]}
        else:
            body["new"] = ""
    entity = db.entity_row(conn, body["page"])
    assert entity is not None
    body["file"] = page_name(entity)
    body["diff"] = "\n".join(unified_diff(
        body["old"].splitlines(), body["new"].splitlines(), fromfile=f"a/{body['file']}", tofile=f"b/{body['file']}",
        lineterm="",
    ))
    return f"{body['file']}: {reason}", body


def overtaken(conn: sqlite3.Connection, body: dict) -> str | None:
    """Why a waiting card on a fact can no longer be approved: "done" when the fact already is as the card leaves it,
    "superseded" when it changed since (or is gone). None while it can still be approved."""
    if body["op"] == "add":
        if (page := _page(conn, body["page"])) is None:
            return "superseded"
        same = conn.execute(
            "SELECT 1 FROM memory_facts WHERE about_entity_id = ? AND content_hash = ? AND status IN ('current', 'disputed')",
            (page, db.content_hash(body["new"])),
        ).fetchone()
        return "done" if same else None
    row = db.fact_row(conn, body["fact"])
    if row is None:
        return "superseded"
    if row["status"] not in LIVE or row["layer"] not in USED:  # out of Dom's sight since: as good as taken out
        return "done" if body["op"] in ("retire", "age_out", "merge") else "superseded"
    if row["content_hash"] != body.get("version"):
        return "done" if body["op"] == "correct" and row["text"] == body["new"] else "superseded"
    if body["op"] == "merge":
        into = db.fact_row(conn, body.get("into"))
        if into is None or into["status"] not in LIVE or into["layer"] not in USED:
            return "superseded"
    return None


class Stale(ValueError):
    """The fact changed since the card was filed, or is gone: the card is closed, never applied."""


def _page(conn: sqlite3.Connection, entity_id: object) -> int | None:
    """The page an `add` goes on now: a page merged since answers with the page it went into."""
    entity = db.entity_row(conn, entity_id) if isinstance(entity_id, int) else None
    found = db.find_entity(conn, entity["kind"], entity["entity_key"]) if entity is not None else None
    return int(found["id"]) if found is not None else None


def apply(conn: sqlite3.Connection, owner_id: int, body: dict, today: date, config: Any = None) -> None:
    """The owner approved the card: change the fact, as one change unit of his, inside the caller's transaction (the
    proposal's own decision, so the two happen together or not at all). Raises Stale when the card no longer fits the
    fact, ValueError when a check refuses it."""
    if (why := overtaken(conn, body)) == "done":
        return
    if why is not None:
        raise Stale("That fact changed since this card was made.")
    unit = engine.open_unit(conn, "owner", "Approved a memory edit", reason=body.get("reason", ""))
    reason = f"You approved: {body.get('reason', '')}"[:300]
    try:
        if body["op"] == "add":
            page = _page(conn, body["page"])
            assert page is not None
            words, valid_from, valid_until, kind, status = migrate._dates(body["new"], today)
            unit.add(page, words, voice="said", source_kind="owner", confirmed=True, kind=kind,
                     status=status, valid_from=valid_from, valid_until=valid_until, reason=reason)
        elif body["op"] == "correct":
            fact = db.fact_row(conn, body["fact"])
            assert fact is not None
            _private_copy(conn, owner_id, fact, body["old"], body["new"], config)
            unit.correct(body["fact"], body["new"], reason=reason, confirmed=True)
        elif body["op"] == "retire":
            unit.retire(body["fact"], reason=reason)
        elif body["op"] == "age_out":
            unit.age_out(body["fact"], reason=reason)
        else:
            unit.merge(body["into"], [body["fact"]], reason=reason)
    except engine.Refused as refused:
        raise ValueError(f"Couldn't change that fact ({refused.code}).") from None
    engine.drop_if_empty(unit)

