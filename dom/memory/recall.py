"""Recalled when needed, at turn time (spec §5.1): facts from the pages Dom has not loaded, matched to what was just
said, in the turn note after the chat window (uncached).

A plain word match over the facts' full-text index, no model call and no embedding on the reply path, at most
`LIMIT` facts, each one passed through `dom.memory.visibility` for this chat first. A recalled fact that matches well
(`strong`) counts as used, so it stays in mind longer; so does a fact already loaded (Always in mind, the chat's pages)
that the turn talks about, or nightly upkeep could never tell which of those Dom actually uses. Building the note only
reads: the turn carries what it would count (`Uses`), and the reply's first message recorded in the chat counts it, in
the transaction recording it (`count_uses`). A turn that fails to send, says nothing or is cancelled counts nothing,
so asking once and retrying is one use.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from itertools import batched, zip_longest
from typing import TYPE_CHECKING

from dom import notes
from dom.memory import db
from dom.memory import visibility as vis
from dom.memory.prompt import OLD, Views, fact_line, heard, _speakers, prompt_version, waiting_for_chat

if TYPE_CHECKING:
    from dom.telegram.handlers import App

log = logging.getLogger(__name__)

LIMIT = 8
_MAX_WORDS = 24
_MAX_CANDIDATES = 2048
_PAIR_SCAN = 8192
_BATCH = 96
CHECK_KEY = "memory:stale_check"
CHECK_REST = timedelta(days=7)  # from one check to the next
CHECK_AGAIN = timedelta(days=60)  # before the same fact is checked again


def query_words(texts: Iterable[str]) -> list[str]:
    """Give each message a turn before taking more terms from a long paste. Unread texts arrive oldest first."""
    groups = []
    for text in texts:
        words = notes.topic_words(text, fold_plurals=False)
        groups.append(sorted(w for w in notes.shared_words(words, words)
                             if len(w) >= 3 or (len(w) == 2 and notes.cjk_pair(w) and not notes.everyday(w))))
    chosen: dict[str, None] = {}
    for row in zip_longest(*reversed(groups)):
        for word in row:
            if word:
                chosen[word] = None
                if len(chosen) == _MAX_WORDS:
                    return list(chosen)
    return list(chosen)


def _forms(word: str) -> set[str]:
    """Use the same whole-word forms for retrieval and use counting."""
    forms = {word}
    if len(word) >= 2 and word.isalpha() and not notes.cjk_pair(word):
        if len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
            if notes.topic_words(word[:-1]):  # don't turn "news" into the filler "new"
                forms.add(word[:-1])
            if word.endswith(("xes", "ches", "shes", "zes", "sses")):
                forms.add(word[:-2])
            elif word.endswith("ies"):
                forms.add(word[:-3] + "y")
        if word.endswith(("s", "x", "ch", "sh", "z")):
            forms.add(word + "es")
        elif word.endswith("y") and word[-2] not in "aeiou":
            forms.add(word[:-1] + "ies")
        else:
            forms.add(word + "s")
    return forms


def _term(word: str) -> str:
    return "(" + " OR ".join('"' + w.replace('"', '""') + '"' for w in sorted(_forms(word))) + ")"


def _word_hits(conn: sqlite3.Connection, words: list[str]) -> tuple[list[int], bool]:
    if not words:
        return [], False
    terms = [_term(word) for word in words]
    # Keep the FTS rowid order so SQLite can stop before ranking the whole index.
    sql = ("SELECT memory_facts_fts.rowid, bm25(memory_facts_fts) FROM memory_facts_fts "
           "WHERE memory_facts_fts MATCH ? ")  # active status and layer checked in fact_audiences after LIMIT
    rows = conn.execute(sql + "ORDER BY memory_facts_fts.rowid DESC LIMIT ?",
                        (" OR ".join(terms), _MAX_CANDIDATES + 1)).fetchall()
    incomplete = len(rows) > _MAX_CANDIDATES
    if incomplete:
        log.debug("Memory word recall reached the candidate limit")
        rows.pop()
        # A common term may fill the recent window. Sample the older matches for each
        # term separately, adding their BM25 contributions when several match one row.
        older: dict[int, float] = {}
        for term in terms:
            for key, score in conn.execute(
                sql + "AND memory_facts_fts.rowid < ? ORDER BY memory_facts_fts.rowid LIMIT ?",
                (term, rows[-1][0], _BATCH),
            ):
                older[key] = older.get(key, 0.0) + score
        rows.extend(older.items())
    return [i for i, score in sorted(rows, key=lambda r: (r[1], r[0]))], incomplete


def _pair_hits(conn: sqlite3.Connection, pairs: list[str]) -> tuple[list[int], bool]:
    """FTS indexes a CJK run as one token. Check pairs in SQLite, only on turns using them."""
    if not pairs:
        return [], False
    score = " + ".join("(instr(text, ?) > 0)" for _ in pairs)
    # A rowid walk can stop early. The layer index would sort the whole match set first.
    # Cap the number of rows inspected independently from the number ranked.
    rows = conn.execute(
        f"SELECT id, CASE WHEN status = 'current' AND layer IN ('hot', 'warm') THEN {score} ELSE 0 END "
        "FROM memory_facts NOT INDEXED ORDER BY id DESC LIMIT ?",
        (*pairs, _PAIR_SCAN + 1),
    )
    matches = []
    incomplete = False
    for n, (key, count) in enumerate(rows):
        if n == _PAIR_SCAN or len(matches) == _MAX_CANDIDATES:
            incomplete = True
            log.debug("Memory pair recall stopped early")
            break
        if count:
            matches.append((count, key))
    return [key for _, key in sorted(matches, reverse=True)], incomplete


def _hits(conn: sqlite3.Connection, texts: list[str]) -> tuple[list[int], bool]:
    words = query_words(texts)
    try:
        indexed, word_limit = _word_hits(conn, [w for w in words if not notes.cjk_pair(w)])
        pairs, pair_limit = _pair_hits(conn, [w for w in words if notes.cjk_pair(w)])
    except sqlite3.OperationalError:
        log.debug("Memory lookup unavailable")
        return [], True
    # The scores cover different scripts and are not comparable. Alternate for mixed queries.
    return list(dict.fromkeys(i for row in zip_longest(indexed, pairs) for i in row if i is not None)), word_limit or pair_limit


def strong(text: str, said: frozenset[str]) -> bool:
    """What was said matches a fact well: two of its topic words (or its only one). One shared everyday word ("violin"
    for a fact about a violin case) is no use of the fact."""
    own = notes.topic_words(text, fold_plurals=False)
    return bool(own) and len(notes.shared_words(own, said)) >= min(2, len(own))


def _said(texts: list[str]) -> frozenset[str]:
    return frozenset().union(*(notes.topic_words(t) for t in texts))


def _select(
    conn: sqlite3.Connection, owner_id: int, scope: str, chat_id: int | str, participant_ids: list[int],
    texts: list[str], loaded: frozenset[int], *, include_loaded: bool,
) -> tuple[list[dict], list[dict], bool]:
    """Select by audience before filling either quota. Only hydrate selected facts, then recheck."""
    hits, incomplete = _hits(conn, texts)
    if not hits:
        return [], [], incomplete
    present = db.entities_for_users(conn, participant_ids)
    where = vis.Where(str(chat_id), scope, frozenset(present.values()))
    remaining = set(loaded.intersection(hits)) if include_loaded else set()
    selected: list[int] = []
    seen: list[int] = []
    for batch in batched(hits, _BATCH):
        eligible = db.visible_facts(db.fact_audiences(conn, batch), where, str(owner_id))
        permitted = {f["id"] for f in eligible}
        for key in batch:
            if key in permitted:
                if key not in loaded and len(selected) < LIMIT:
                    selected.append(key)
                elif key in remaining and len(seen) < LIMIT:
                    seen.append(key)
        remaining.difference_update(batch)
        if len(selected) == LIMIT and (not remaining or len(seen) == LIMIT):
            break
    facts = db.facts(conn, ids=selected + seen, layers=("hot", "warm"))
    by_id = {f["id"]: f for f in db.visible_facts(facts, where, str(owner_id))}
    return [by_id[i] for i in selected if i in by_id], [by_id[i] for i in seen if i in by_id], incomplete


def recall(
    conn: sqlite3.Connection, owner_id: int, scope: str, chat_id: int | str, participant_ids: list[int],
    texts: list[str], loaded: frozenset[int],
) -> list[dict]:
    found, _, _ = _select(conn, owner_id, scope, chat_id, participant_ids, texts, loaded, include_loaded=False)
    return found


@dataclass(frozen=True)
class Uses:
    """The facts a turn's note would count as used once its reply reaches the chat: each fact's id and the version
    (`content_hash`) it matched as, and the audience it was checked for. Ids and hashes only, never what a fact says,
    so a reply noted before its send (`dom.dispatch._reply_json`) carries no memory text."""
    facts: tuple[tuple[int, str], ...]
    scope: str
    people: tuple[int, ...]
    # Weak matches and already-loaded facts must also be checked before a resend, but never promoted for that.
    shown: tuple[tuple[int, str], ...] = ()

    def as_json(self) -> dict:
        data = {"facts": [[i, h] for i, h in self.facts], "scope": self.scope, "people": list(self.people)}
        if self.shown:
            data["shown"] = list(self.shown)
        return data

    @classmethod
    def from_json(cls, data: object) -> Uses | None:
        """What `as_json` wrote, or None (nothing, or a note from before uses were carried)."""
        if not isinstance(data, dict) or not isinstance(data.get("scope"), str):
            return None
        try:
            facts = tuple((int(i), str(h)) for i, h in data.get("facts") or ())
            shown = tuple((int(i), str(h)) for i, h in data.get("shown") or ())
            people = tuple(int(p) for p in data.get("people") or ())
        except (TypeError, ValueError):
            return None
        return cls(facts, data["scope"], people, shown) if facts or shown else None


def _recall(
    conn: sqlite3.Connection, owner_id: int, scope: str, chat_id: int | str, participant_ids: list[int],
    texts: list[str], loaded: frozenset[int], versions: tuple[tuple[int, str], ...] = (),
) -> tuple[str, Uses | None]:
    """The `<recalled_memory>` block and what its turn counts as used once its reply goes out. Read only."""
    found, seen, incomplete = _select(conn, owner_id, scope, chat_id, participant_ids, texts, loaded, include_loaded=True)
    said = frozenset(form for text in texts for word in notes.topic_words(text, fold_plurals=False)
                     for form in _forms(word))
    strong_ = tuple(dict.fromkeys((f["id"], f["content_hash"]) for f in found + seen if strong(f["text"], said)))
    waiting = waiting_for_chat(conn, owner_id, scope, chat_id) if found else {}
    shown = versions + tuple((f["id"], prompt_version(f, waiting)) for f in found)
    uses = Uses(strong_, scope, tuple(int(p) for p in participant_ids), shown) if strong_ or shown else None
    if not found and not incomplete:
        return "", uses
    speakers = _speakers(conn, found)
    lines = [f"{fact_line(f, speakers, waiting)} (about {f['entity_label'] if f['entity_kind'] != 'owner' else 'you'})"
             for f in found]
    if incomplete:
        lines.append("Memory lookup was incomplete. Do not infer that something was never said from a missing match.")
    return (
        "<recalled_memory>\nFacts from your memory that may bear on what was just said; not loaded above.\n"
        + "\n".join(lines) + "\n</recalled_memory>"
    ), uses


def still_valid(conn: sqlite3.Connection, uses: Uses, owner_id: int, chat_id: int, scope: str) -> bool:
    """Validate all prompt dependencies before resuming a saved reply, independently of use counting."""
    if scope != uses.scope:
        return False
    present = db.entities_for_users(conn, uses.people)
    where = vis.Where(str(chat_id), scope, frozenset(present.values()))
    ids = {i for i, _ in uses.shown + uses.facts}
    rows = db.visible_facts(db.facts(conn, ids=ids, layers=("hot", "warm")), where, str(owner_id))
    by_id = {f["id"]: f for f in rows}
    if ids != by_id.keys():
        return False
    waiting = waiting_for_chat(conn, owner_id, scope, chat_id)
    return (all(prompt_version(by_id[i], waiting) == version for i, version in uses.shown)
            and all(by_id[i]["content_hash"] == version for i, version in uses.facts))


def count_uses(conn: sqlite3.Connection, uses: Uses | None, owner_id: int | str, chat_id: int | str) -> list[int]:
    """In the transaction recording a reply's first message: count `uses` (`db.used`). Only a fact still current, in
    Always in mind or a loaded layer, still readable by that chat's audience, and still worded as it was matched: one
    deleted, corrected, reworded, moved away or hidden while the reply was on its way doesn't count. The ids counted."""
    if uses is None or not uses.facts:
        return []
    present = db.entities_for_users(conn, uses.people)
    where = vis.Where(str(chat_id), uses.scope, frozenset(present.values()))
    version = dict(uses.facts)
    rows = db.visible_facts(db.facts(conn, ids=list(version), layers=("hot", "warm")), where, str(owner_id))
    still = {f["id"] for f in rows if version.get(f["id"]) == f["content_hash"]}
    counted = [i for i in version if i in still]
    db.used(conn, counted)
    return counted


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
) -> tuple[str, Uses | None]:
    """The turn note, strong matches to count on delivery, and versions to recheck on resend.
    A turn without recall can still have facts already loaded in its prompt. Writes nothing."""
    if views is None:
        return "", None
    return await app.store.pac_read(
        _recall, int(app.config.owner_id), scope, chat_id, list(participant_ids), texts, views.loaded, views.versions,
    )


async def check_for_turn(
    app: App, chat_id: int, scope: str, views: Views | None,
) -> tuple[tuple[int, str], str] | None:
    """In the owner's DM with layered memory on: the fact to check (`stale_check`), as its id and words, and its
    `<memory_check>` block. The turn calls `checked_in_turn` with what its reply said once it goes out."""
    if views is None or scope != "owner_dm" or str(chat_id) != str(app.config.owner_id):
        return None
    fact = await app.store.pac_read(stale_check, app.dispatch.now())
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
