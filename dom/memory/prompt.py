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
from typing import TYPE_CHECKING, Any
from xml.sax.saxutils import quoteattr

from dom.memory import db
from dom.memory import visibility as vis
from dom.style import scrub_dashes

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


def fact_line(fact: dict[str, Any], speakers: dict[int, str]) -> str:
    """`- [You] Vegetarian (until 2027-04-30)` or `- [Dom inferred] Prefers short replies before 9am`."""
    if fact["voice"] == "inferred":
        who = "Dom inferred"
    elif fact.get("said_by_entity_id") and fact["said_by_entity_id"] in speakers:
        who = speakers[fact["said_by_entity_id"]]
    else:
        who = ""
    text = fact["text"]
    if fact.get("valid_until"):
        text += f" (until {fact['valid_until']})"
    return scrub_dashes(f"- [{who}] {text}" if who else f"- {text}")


def _speakers(conn: sqlite3.Connection, facts: list[dict[str, Any]]) -> dict[int, str]:
    ids = sorted({f["said_by_entity_id"] for f in facts if f.get("said_by_entity_id")})
    if not ids:
        return {}
    rows = conn.execute(
        f"SELECT id, kind, label FROM memory_entities WHERE id IN ({', '.join('?' for _ in ids)})", ids,
    ).fetchall()
    return {int(r[0]): ("You" if r[1] == "owner" else str(r[2])) for r in rows}


def _shared(fact: dict[str, Any], owner_chat: str) -> bool:
    return db.audience(fact, owner_chat) == vis.ANY and fact["entity_kind"] != "person"


def render(
    conn: sqlite3.Connection, owner_id: int, scope: str, chat_id: int | str, participant_ids: list[int],
) -> Views:
    owner_chat = str(owner_id)
    present = db.entities_for_users(conn, participant_ids)
    where = vis.Where(str(chat_id), scope, frozenset(present.values()))
    hot = db.facts(conn, layers=("hot",))
    shared = [f for f in hot if _shared(f, owner_chat)]
    shared_ids = {f["id"] for f in shared}
    chat_hot = [f for f in db.visible_facts(hot, where, owner_chat) if f["id"] not in shared_ids]
    pages = _pages(conn, owner_id, scope, chat_id, present)
    warm = db.visible_facts(db.facts(conn, entity_ids=[p for p, _ in pages], layers=("warm",)), where, owner_chat)
    speakers = _speakers(conn, [*shared, *chat_hot, *warm])
    notes: dict[str, str] = {}
    if chat_hot:
        notes[CHAT_KEY] = "\n".join(fact_line(f, speakers) for f in chat_hot)
    loaded = set(shared_ids) | {f["id"] for f in chat_hot}
    for entity_id, label in pages:
        cap = CHAT_PAGE_CAP if entity_id == pages[0][0] else PERSON_PAGE_CAP
        mine = sorted(_top([f for f in warm if f["about_entity_id"] == entity_id], cap), key=lambda f: f["id"])
        if mine:
            notes[f"{PAGE_PREFIX}{label}"] = "\n".join(fact_line(f, speakers) for f in mine)
            loaded.update(f["id"] for f in mine)
    body = "\n".join(fact_line(f, speakers) for f in shared)
    return Views(f"{SHARED_OPEN}\n{body}\n</always_in_mind>", notes, frozenset(loaded))


def _top(facts: list[dict[str, Any]], cap: int) -> list[dict[str, Any]]:
    """Owner-confirmed first, then the most recently used."""
    ranked = sorted(facts, key=lambda f: (f["confirmed_by_owner"], f["last_used_at"] or f["created_at"] or ""),
                    reverse=True)
    return ranked[:cap]


def _pages(
    conn: sqlite3.Connection, owner_id: int, scope: str, chat_id: int | str, present: dict[int, int],
) -> list[tuple[int, str]]:
    """The chat's own page first, then each person in it. Read-only: a page nobody wrote yet is skipped."""
    found: list[tuple[int, str]] = []
    if vis.is_group_chat(str(chat_id)):
        own = db.find_entity(conn, "group", str(chat_id))
    elif scope == "owner_dm":
        own = db.find_entity(conn, "owner", "owner")
    else:
        own = db.find_entity(conn, "person", str(chat_id))
    if own is not None:
        found.append((int(own["id"]), "You" if own["kind"] == "owner" else str(own["label"])))
    for user_id in sorted(present):
        entity = db.entity_row(conn, present[user_id])
        if entity is not None and all(entity["id"] != e for e, _ in found):
            found.append((int(entity["id"]), "You" if entity["kind"] == "owner" else str(entity["label"])))
    return found


async def views(app: App, scope: str, chat_id: int, participant_ids: list[int]) -> Views | None:
    """This chat's structured memory, or None while layered memory is off (the Markdown notes are read instead)."""
    from dom.memory.service import ready

    if not await ready(app):
        return None
    return await app.store.pac_read(render, int(app.config.owner_id), scope, chat_id, list(participant_ids))


def format_block(key: str, content: str) -> str | None:
    """A held structured block as the prompt shows it, or None for a Markdown note's key."""
    if key == CHAT_KEY:
        return f'<always_in_mind scope="chat">\n{content}\n</always_in_mind>'
    if key.startswith(PAGE_PREFIX):
        return f"<page about={quoteattr(key[len(PAGE_PREFIX):])}>\n{content}\n</page>"
    return None


def is_layered_prefix(memory_text: str | None) -> bool:
    return bool(memory_text) and memory_text.startswith(SHARED_OPEN)  # type: ignore[union-attr]

