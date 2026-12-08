"""Recalled when needed, at turn time (spec §5.1): facts from the pages Dom has not loaded, matched to what was just
said, in the turn note after the chat window (uncached).

A plain word match over the facts' full-text index, no model call and no embedding on the reply path, at most
`LIMIT` facts, each one passed through `dom.memory.visibility` for this chat first. A recalled fact counts as used, so
it stays in mind longer.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from typing import TYPE_CHECKING

from dom import notes
from dom.memory import db
from dom.memory import visibility as vis
from dom.memory.prompt import Views, fact_line, _speakers

if TYPE_CHECKING:
    from dom.telegram.handlers import App

LIMIT = 8
_MAX_WORDS = 24


def query_words(texts: Iterable[str]) -> list[str]:
    """The words worth matching, in a form FTS5 takes as plain terms (quoted, so no operator can be injected)."""
    words: list[str] = []
    for text in texts:
        for word in sorted(notes.topic_words(text)):
            if len(word) >= 3 and word not in words:
                words.append(word)
    return words[:_MAX_WORDS]


def recall(
    conn: sqlite3.Connection, owner_id: int, scope: str, chat_id: int | str, participant_ids: list[int],
    texts: list[str], loaded: frozenset[int],
) -> list[dict]:
    words = query_words(texts)
    if not words:
        return []
    match = " OR ".join('"' + w.replace('"', '""') + '"' for w in words)
    try:
        ids = [row[0] for row in conn.execute(
            "SELECT rowid FROM memory_facts_fts WHERE memory_facts_fts MATCH ? ORDER BY bm25(memory_facts_fts) LIMIT 60",
            (match,),
        )]
    except sqlite3.OperationalError:
        return []
    ids = [i for i in ids if i not in loaded]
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
    if not found:
        return ""
    stamp = db.now()
    for fact in found:
        conn.execute("UPDATE memory_facts SET last_used_at = ?, use_count = use_count + 1 WHERE id = ?",
                     (stamp, fact["id"]))
    speakers = _speakers(conn, found)
    lines = [f"{fact_line(f, speakers)} (about {f['entity_label'] if f['entity_kind'] != 'owner' else 'you'})"
             for f in found]
    return (
        "<recalled_memory>\nFacts from your memory that may bear on what was just said; not loaded above.\n"
        + "\n".join(lines) + "\n</recalled_memory>"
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
