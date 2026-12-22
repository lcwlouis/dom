"""What Dom's prompt sees of layered memory (spec §5.1), rendered the same way every time for prefix caching.

* `<always_in_mind scope="shared">` in the system prefix: facts in Always in mind that may be read anywhere and are
  not about one person. The same text in every chat, ordered by fact id.
* `<always_in_mind scope="chat">` at the head of the chat's message: the rest of Always in mind this chat may read.
* `<page about="…">` blocks after it: the facts Dom recalls when needed for this chat's own page and the people in it,
  a capped number each, most-trusted and most-recent first, then shown in id order.

Every fact passes `dom.memory.visibility` in code first; nothing relies on the model to keep a fact in its chat. Dom's
own feelings (`dom_reflections`) are never read here.
`dom.prompt.PromptCache` holds these blocks steady between refreshes, as it does the Markdown notes: a new fact goes
into the turn note, and a fact gone or narrowed reloads the prompt at once.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any
from xml.sax.saxutils import quoteattr

from dom.memory import db
from dom.memory import visibility as vis
from dom.style import scrub_dashes
from dom.word_diff import word_runs

if TYPE_CHECKING:
    from dom.telegram.handlers import App

SHARED_OPEN = '<always_in_mind scope="shared">'
CHAT_KEY = "always_in_mind"
PAGE_PREFIX = "page:"
CHAT_PAGE_CAP = 25
PERSON_PAGE_CAP = 15


@dataclass(frozen=True)
class Views:
    """One chat's structured memory, as `PromptCache` holds it: `shared` (the whole system-prefix block) and
    `notes` (key -> lines, rendered by `dom.prompt._format_file`)."""

    shared: str
    notes: dict[str, str]
    loaded: frozenset[int]
    versions: tuple[tuple[int, str], ...] = ()


def prompt_version(fact: dict, waiting: dict[int, str]) -> str:
    """Bind a saved reply to the fact and any proposed wording actually offered to the owner."""
    return db.content_hash(db.revision(fact) + repr(waiting.get(fact["id"])))


OLD = timedelta(days=182)
VERY_OLD = timedelta(days=365)


def heard(fact: dict[str, Any]) -> datetime | None:
    """When Dom last heard the fact was so (`db.HEARD_AT`), as an aware time; None when it can't be read."""
    try:
        at = datetime.fromisoformat(fact.get("heard_at") or fact["created_at"])
    except (TypeError, ValueError):
        return None
    return at if at.tzinfo is not None else at.replace(tzinfo=timezone.utc)


def doubts(fact: dict[str, Any], speakers: dict[int, str], now: datetime) -> list[str]:
    """Why Dom can't be sure of a fact (approved idea #100): imported or second-hand and never confirmed by the owner,
    or last heard long ago. Coarse on purpose, so a line changes rarely and the cached prompt holds. Dom's own
    inferences say so in their `[Dom inferred]` mark already."""
    out = []
    if not fact["confirmed_by_owner"]:
        said_by = fact.get("said_by_entity_id")
        if fact["source_kind"] == "import":
            out.append("imported")
        elif (said_by and said_by != fact["about_entity_id"] and speakers.get(said_by) != "You"
              and fact.get("entity_kind") in ("person", "owner")):
            out.append("second-hand")
    at = heard(fact)
    if at is not None and now - at >= VERY_OLD:
        out.append("last heard over a year ago")
    elif at is not None and now - at >= OLD:
        out.append("last heard over 6 months ago")
    return out


def fact_line(
    fact: dict[str, Any], speakers: dict[int, str], waiting: dict[int, str] | None = None,
    now: datetime | None = None,
) -> str:
    """`- [You] Vegetarian (until 2027-04-30)` or `- [Dom inferred] Prefers short replies before 9am`. `waiting`: the
    changes waiting for the owner's OK (`db.waiting_changes`), shown on their fact's line so recall never states the
    old words as settled (R3-1); only the owner's DM is given them. A fact Dom can't be sure of ends in
    `(not sure: …)` (`doubts`)."""
    if fact["voice"] == "inferred":
        who = "Dom inferred"
    elif fact.get("said_by_entity_id") and fact["said_by_entity_id"] in speakers:
        who = speakers[fact["said_by_entity_id"]]
    else:
        who = ""
    text = fact["text"]
    if waiting and fact["id"] in waiting:
        text = pending_change(text, waiting[fact["id"]])
    if fact.get("valid_until"):
        text += f" (until {fact['valid_until']})"
    if why := doubts(fact, speakers, now or datetime.now(timezone.utc)):
        text += f" (not sure: {'; '.join(why)})"
    return scrub_dashes(f"- [{who}] {text}" if who else f"- {text}")


def pending_change(old: str, new: str) -> str:
    """A fact with a change waiting for the owner's OK, the change written where the old words stand (R4-1: after
    /fresh, Dom gave "Sat 30 Jan" as settled past a note at the end of the line): "…walk on (pending the owner's OK:
    Sat 30 → Sun 31) Jan 2027". `new` "" takes the fact out."""
    if not new:
        return f"(pending the owner's OK to drop this: {old})"
    runs = word_runs(old, new)
    if runs is None:
        return f"(pending the owner's OK: {old} → {new})"
    out, dropped, written = [], "", ""
    for op, words in [*runs, ("=", "")]:
        if op == "-":
            dropped += words
        elif op == "+":
            written += words
        else:
            if dropped or written:
                change = (f"{dropped.strip()} → {written.strip()}" if dropped.strip() and written.strip()
                          else f"adds {written.strip()}" if written.strip() else f"drops {dropped.strip()}")
                space = " " if out and out[-1] and not out[-1][-1].isspace() else ""
                out.append(f"{space}(pending the owner's OK: {change})")
                dropped = written = ""
            out.append(words)
    return "".join(out)


def _speakers(conn: sqlite3.Connection, facts: list[dict[str, Any]]) -> dict[int, str]:
    ids = sorted({f["said_by_entity_id"] for f in facts if f.get("said_by_entity_id")})
    if not ids:
        return {}
    rows = conn.execute(
        f"SELECT id, kind, label FROM memory_entities WHERE id IN ({', '.join('?' for _ in ids)})", ids,
    ).fetchall()
    return {int(r[0]): ("You" if r[1] == "owner" else str(r[2])) for r in rows}


def shared_fact(fact: dict[str, Any], owner_chat: str) -> bool:
    """A fact of the shared block: may be read anywhere, and not about one person."""
    return db.audience(fact, owner_chat) == vis.ANY and fact["entity_kind"] not in ("person", "owner")


def waiting_for_chat(conn: sqlite3.Connection, owner_id: int, scope: str, chat_id: int | str) -> dict[int, str]:
    """A proposed change may quote a different chat, even when the underlying fact is shared."""
    return db.waiting_changes(conn) if scope == "owner_dm" and str(chat_id) == str(owner_id) else {}


def render(
    conn: sqlite3.Connection, owner_id: int, scope: str, chat_id: int | str, participant_ids: list[int],
) -> Views:
    owner_chat = str(owner_id)
    present = db.entities_for_users(conn, participant_ids)
    where = vis.Where(str(chat_id), scope, frozenset(present.values()))
    hot = db.facts(conn, layers=("hot",))
    shared = [f for f in hot if shared_fact(f, owner_chat)]
    shared_ids = {f["id"] for f in shared}
    chat_hot = [f for f in db.visible_facts(hot, where, owner_chat) if f["id"] not in shared_ids]
    pages = _pages(conn, owner_id, scope, chat_id, present)
    warm = db.visible_facts(db.facts(conn, entity_ids=[p for p, _, _ in pages], layers=("warm",)), where, owner_chat)
    speakers = _speakers(conn, [*shared, *chat_hot, *warm])
    # The waiting words can come from any chat, so only the owner's DM reads them. The shared block stays the same in
    # every chat, so a shared fact with a change waiting is repeated, marked, in the DM's own Always in mind block.
    waiting = waiting_for_chat(conn, owner_id, scope, chat_id)
    chat_lines = [*chat_hot, *(f for f in shared if f["id"] in waiting)]
    notes: dict[str, str] = {}
    if chat_lines:
        notes[CHAT_KEY] = "\n".join(fact_line(f, speakers, waiting) for f in chat_lines)
    loaded = set(shared_ids) | {f["id"] for f in chat_hot}
    for entity_id, label, cap in pages:
        mine = sorted(_top([f for f in warm if f["about_entity_id"] == entity_id], cap), key=lambda f: f["id"])
        if mine:
            notes[f"{PAGE_PREFIX}{entity_id}:{label}"] = "\n".join(fact_line(f, speakers, waiting) for f in mine)
            loaded.update(f["id"] for f in mine)
    body = "\n".join(fact_line(f, speakers) for f in shared)
    versions = tuple((f["id"], prompt_version(f, waiting)) for f in (*hot, *warm) if f["id"] in loaded)
    return Views(f"{SHARED_OPEN}\n{body}\n</always_in_mind>", notes, frozenset(loaded), versions)


def _top(facts: list[dict[str, Any]], cap: int) -> list[dict[str, Any]]:
    """Owner-confirmed first, then the newest. Never by last use: recall marks what it finds as used, so ranking by
    it would push a shown fact off the page on every recall and reload the prompt."""
    ranked = sorted(facts, key=lambda f: (f["confirmed_by_owner"], f["created_at"] or "", f["id"]), reverse=True)
    return ranked[:cap]


def _pages(
    conn: sqlite3.Connection, owner_id: int, scope: str, chat_id: int | str, present: dict[int, int],
) -> list[tuple[int, str, int]]:
    """The chat's own page first, then each person in it, each with how many of its facts load. Read-only: a page
    nobody wrote yet is skipped."""
    found: list[tuple[int, str, int]] = []
    if vis.is_group_chat(str(chat_id)):
        own = db.find_entity(conn, "group", str(chat_id))
    elif scope == "owner_dm":
        own = db.find_entity(conn, "owner", "owner")
    else:
        own = db.find_entity(conn, "person", str(chat_id))
    if own is not None:
        found.append((int(own["id"]), "You" if own["kind"] == "owner" else str(own["label"]), CHAT_PAGE_CAP))
    for user_id in sorted(present):
        entity = db.entity_row(conn, present[user_id])
        if entity is not None and all(entity["id"] != e for e, _, _ in found):
            found.append((int(entity["id"]), "You" if entity["kind"] == "owner" else str(entity["label"]), PERSON_PAGE_CAP))
    return found


async def views(app: App, scope: str, chat_id: int, participant_ids: list[int]) -> Views | None:
    """This chat's structured memory, or None while layered memory is off (the Markdown notes are read instead)."""
    from dom.memory.service import ready

    if not await ready(app):
        return None
    return await app.store.pac_read(render, int(app.config.owner_id), scope, chat_id, list(participant_ids))


async def owner_context(app: App) -> tuple[str, list[str]] | None:
    """The owner's DM memory for a one-off owner prompt (a reminder): the shared block and the DM's blocks. None
    while layered memory is off."""
    if app.config.owner_id is None:
        return None
    owner = int(app.config.owner_id)
    found = await views(app, "owner_dm", owner, [owner])
    if found is None:
        return None
    return found.shared, [block for key, text in found.notes.items() if (block := format_block(key, text))]


def format_block(key: str, content: str) -> str | None:
    """A held structured block as the prompt shows it, or None for a Markdown note's key."""
    if key == CHAT_KEY:
        return f'<always_in_mind scope="chat">\n{content}\n</always_in_mind>'
    if key.startswith(PAGE_PREFIX):  # "page:<entity id>:<label>": two people of one name keep their own pages
        label = key[len(PAGE_PREFIX):].partition(":")[2]
        return f"<page about={quoteattr(label)}>\n{content}\n</page>"
    return None


def is_layered_prefix(memory_text: str | None) -> bool:
    return bool(memory_text) and memory_text.startswith(SHARED_OPEN)  # type: ignore[union-attr]

