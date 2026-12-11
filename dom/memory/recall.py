"""Recalled when needed, at turn time (spec §5.1): facts from the pages Dom has not loaded, matched to what was just
said, in the turn note after the chat window (uncached).

A plain word match over the facts' full-text index, no model call and no embedding on the reply path, at most
`LIMIT` facts, each one passed through `dom.memory.visibility` for this chat first. A recalled fact that matches well
(`strong`) counts as used, so it stays in mind longer; so does a fact already loaded (Always in mind, the chat's pages) that the turn talks about
(`mentioned`), or nightly upkeep could never tell which of those Dom actually uses.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING

from dom import notes
from dom.memory import db
from dom.memory import visibility as vis
from dom.memory.prompt import OLD, Views, fact_line, heard, _speakers

if TYPE_CHECKING:
    from dom.telegram.handlers import App

LIMIT = 8
_MAX_WORDS = 24
CHECK_KEY = "memory:stale_check"
CHECK_REST = timedelta(days=7)  # from one check to the next
CHECK_AGAIN = timedelta(days=60)  # before the same fact is checked again


def query_words(texts: Iterable[str]) -> list[str]:
    """The words worth matching, in a form FTS5 takes as plain terms (quoted, so no operator can be injected)."""
    words: list[str] = []
    for text in texts:
        for word in sorted(notes.topic_words(text)):
            if len(word) >= 3 and word not in words:
                words.append(word)
    return words[:_MAX_WORDS]


def _hits(conn: sqlite3.Connection, texts: list[str]) -> list[int]:
    """Fact ids matching what was said, best first."""
    words = query_words(texts)
    if not words:
        return []
    match = " OR ".join('"' + w.replace('"', '""') + '"' for w in words)
    try:
        return [row[0] for row in conn.execute(
            "SELECT rowid FROM memory_facts_fts WHERE memory_facts_fts MATCH ? ORDER BY bm25(memory_facts_fts) LIMIT 60",
            (match,),
        )]
    except sqlite3.OperationalError:
        return []


def strong(text: str, said: frozenset[str]) -> bool:
    """What was said matches a fact well: two of its topic words (or its only one). One shared everyday word ("violin"
    for a fact about a violin case) is no use of the fact."""
    own = notes.topic_words(text)
    return bool(own) and len(notes.shared_words(own, said)) >= min(2, len(own))


def _said(texts: list[str]) -> frozenset[str]:
    return frozenset().union(*(notes.topic_words(t) for t in texts))


def mentioned(conn: sqlite3.Connection, texts: list[str], loaded: frozenset[int]) -> list[int]:
    """Loaded facts the turn talks about: among the best `LIMIT` matches, matching what was said well (`strong`)."""
    said = _said(texts)
    found = []
    for fact_id in [i for i in _hits(conn, texts) if i in loaded][:LIMIT]:
        row = conn.execute("SELECT text FROM memory_facts WHERE id = ?", (fact_id,)).fetchone()
        if row and strong(row[0], said):
            found.append(fact_id)
    return found


def recall(
    conn: sqlite3.Connection, owner_id: int, scope: str, chat_id: int | str, participant_ids: list[int],
    texts: list[str], loaded: frozenset[int],
) -> list[dict]:
    ids = [i for i in _hits(conn, texts) if i not in loaded]
    if not ids:
        return []
    owner_chat = str(owner_id)
    present = db.entities_for_users(conn, participant_ids)
    where = vis.Where(str(chat_id), scope, frozenset(present.values()))
    rank = {fact_id: n for n, fact_id in enumerate(ids)}
    found = db.visible_facts(db.facts(conn, ids=ids, layers=("hot", "warm")), where, owner_chat)
    return sorted(found, key=lambda f: rank[f["id"]])[:LIMIT]


def _recall_and_touch(
    conn: sqlite3.Connection, owner_id: int, scope: str, chat_id: int | str, participant_ids: list[int],
    texts: list[str], loaded: frozenset[int],
) -> str:
    found = recall(conn, owner_id, scope, chat_id, participant_ids, texts, loaded)
    said = _said(texts)  # a recall shows any match, but only a strong one counts as Dom using the fact
    db.used(conn, [*(f["id"] for f in found if strong(f["text"], said)), *mentioned(conn, texts, loaded)])
    if not found:
        return ""
    speakers = _speakers(conn, found)
    lines = [f"{fact_line(f, speakers)} (about {f['entity_label'] if f['entity_kind'] != 'owner' else 'you'})"
             for f in found]
    return (
        "<recalled_memory>\nFacts from your memory that may bear on what was just said; not loaded above.\n"
        + "\n".join(lines) + "\n</recalled_memory>"
    )


def _stale(fact: dict, now: datetime) -> bool:
    at = heard(fact)
    return at is not None and now - at >= OLD


def _check_state(conn: sqlite3.Connection) -> tuple[dict, dict[int, str]]:
    try:
        state = json.loads((conn.execute("SELECT value FROM kv WHERE key = ?", (CHECK_KEY,)).fetchone() or ["{}"])[0])
    except ValueError:
        state = {}
    state = state if isinstance(state, dict) else {}
    asked = {int(k): v for k, v in (state.get("asked") or {}).items() if str(k).isdigit() and isinstance(v, str)}
    return state, asked


def stale_check(conn: sqlite3.Connection, now: datetime) -> dict | None:
    """The fact for the owner's DM turn note's `<memory_check>`: one important fact Dom may be out of date on (in
    Always in mind, on the owner's page, a fact or preference last heard over six months ago), for a casual check when
    it fits; None when there is nothing to check. Offered until a reply that goes out asks it (`checked`): then a rest until
    `CHECK_REST`, and the same fact not again for `CHECK_AGAIN`. Read only, so a turn that is cancelled or sends
    nothing hasn't asked. A fact heard again (said, confirmed, reworded) drops out at once."""
    from dom.memory.demotion import importance

    state, asked = _check_state(conn)
    since = _at(state.get("since"))
    if since is not None and now - since < CHECK_REST:
        return None
    waiting = db.waiting_changes(conn)
    due = [f for f in db.facts(conn, layers=("hot",)) if f["entity_kind"] == "owner"
           and f["kind"] in ("fact", "preference") and f["id"] not in waiting and _stale(f, now)
           and ((at := _at(asked.get(f["id"]))) is None or now - at >= CHECK_AGAIN)]
    if not due:
        return None
    owner = db.find_entity(conn, "owner", "owner")
    owner_page = int(owner["id"]) if owner else None
    return max(due, key=lambda f: (importance(f, now, owner_page), -f["id"]))


def checked(conn: sqlite3.Connection, fact_id: int, now: datetime) -> None:
    """A reply went out from a turn whose note offered the check on `fact_id`: it has had its one chance."""
    state, asked = _check_state(conn)
    asked[int(fact_id)] = now.isoformat()
    value = json.dumps({"fact": int(fact_id), "since": now.isoformat(),
                        "asked": {str(k): v for k, v in asked.items() if (a := _at(v)) and now - a < CHECK_AGAIN}})
    conn.execute(
        "INSERT INTO kv (key, value, updated_at) VALUES (?, ?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value, "
        "updated_at = excluded.updated_at", (CHECK_KEY, value, db.now()),
    )


def _at(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        at = datetime.fromisoformat(value)
    except ValueError:
        return None
    return at if at.tzinfo is not None else at.replace(tzinfo=timezone.utc)


def _check_block(fact: dict) -> str:
    at = heard(fact)
    when = f" (last heard {at:%B %Y})" if at is not None else ""
    return (
        f"<memory_check>\nYou may be out of date on this{when}: {fact['text']}\n"
        "If it fits what you're talking about, check it once, casually; otherwise leave it.\n</memory_check>"
    )


async def block_for_turn(
    app: App, chat_id: int, scope: str, participant_ids: list[int], texts: list[str], views: Views | None,
) -> str:
    """The turn note's `<recalled_memory>` block, or "" (layered memory off, nothing said, nothing found)."""
    if views is None or not any(t.strip() for t in texts):
        return ""
    return await app.store.pac_tx(
        _recall_and_touch, int(app.config.owner_id), scope, chat_id, list(participant_ids), texts, views.loaded,
    )


async def check_for_turn(
    app: App, chat_id: int, scope: str, views: Views | None,
) -> tuple[tuple[int, str], str] | None:
    """In the owner's DM with layered memory on: the fact to check (`stale_check`), as its id and words, and its
    `<memory_check>` block. The turn calls `checked_in_turn` with what its reply said once it goes out."""
    if views is None or scope != "owner_dm" or str(chat_id) != str(app.config.owner_id):
        return None
    fact = await app.store.pac_tx(stale_check, app.dispatch.now())
    return ((int(fact["id"]), str(fact["text"])), _check_block(fact)) if fact is not None else None


def asked_in(fact_text: str, sent: list[str]) -> bool:
    """Whether a reply brought the fact up: it names its subject (a topic word of the fact). "hey" doesn't."""
    return bool(notes.shared_words(notes.topic_words(fact_text), _said(sent)))


async def checked_in_turn(app: App, check: tuple[int, str], sent: list[str]) -> bool:
    """Marks the check asked (`checked`) when the reply that went out brought it up; otherwise it stays offered."""
    if not asked_in(check[1], sent):
        return False
    await app.store.pac_tx(checked, check[0], app.dispatch.now())
    return True
