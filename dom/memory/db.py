"""Rows of the layered memory: pages (entities), facts, their sources and links, and the reads every surface shares.

Free functions over an open `sqlite3.Connection`, the way `dom.active_context.db` does it: writers call them inside
`Store._tx` (through `Store.pac_tx`, the store's one-transaction helper), readers through `Store.pac_read`. `Store`
itself gains no method (ordering plan §5). Every change to a fact goes through `dom.memory.engine`, which logs it.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections.abc import Iterable, Sequence
from datetime import datetime, timezone
from typing import Any

from dom.memory import visibility as vis

FACT_KINDS = ("fact", "preference", "plan", "event")
STATUSES = ("current", "replaced", "past", "disputed")
LAYERS = ("hot", "warm", "cold")
LAYER_LABELS = {"hot": "Always in mind", "warm": "Recalled when needed", "cold": "Archive only"}
LIVE = ("current", "disputed")  # a fact Dom may be using, so one a card may change
USED = ("hot", "warm")  # the layers Dom reads (Always in mind, Recalled when needed): Archive only is out of his sight
POLICIES = ("auto", "ask", "locked")
ENTITY_KINDS = ("owner", "person", "group", "place", "project", "goal", "topic")
MAX_TEXT = 1000
FACT_COLUMNS = (
    "id", "about_entity_id", "text", "voice", "said_by_entity_id", "source_chat_id", "source_kind", "kind", "status",
    "layer", "demote_policy", "demote_ask_snoozed_until", "visibility_override", "confirmed_by_owner", "valid_from",
    "valid_until", "event_date", "superseded_by_fact_id", "last_used_at", "use_count", "content_hash", "created_at",
    "updated_at",
)
ENTITY_COLUMNS = (
    "id", "kind", "entity_key", "label", "telegram_user_id", "telegram_chat_id", "default_visibility",
    "merged_into_id", "created_at", "updated_at",
)
INBOX_COLUMNS = (
    "id", "kind", "state", "import_batch_id", "target_fact_id", "candidate_entity_id", "proposed_text",
    "payload_json", "reason", "attempts", "errors", "retry_at", "resolved_unit_id", "created_at", "updated_at",
)

_BULLETS = re.compile(r"^(?:[-*+]\s+|[•·◦▪‣●]\s*|\d{1,3}[.)]\s+)+")
_TAG = re.compile(r"\{(?:any|chat -?\d+|core (?:owner|dom) [^{}\n]*|entities [^{}\n]*)\}")


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def set_kv(conn: sqlite3.Connection, key: str, value: str) -> None:
    """Write one `kv` row in the caller's transaction."""
    conn.execute(
        "INSERT INTO kv (key, value, updated_at) VALUES (?, ?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value, "
        "updated_at = excluded.updated_at",
        (key, value, now()),
    )


def normalise_text(text: str) -> str:
    """A fact as it is stored: one plain line, with no bullet, note tag or stray whitespace. Raises ValueError when
    nothing is left."""
    out = " ".join(_TAG.sub(" ", str(text)).split())
    out = _BULLETS.sub("", out).strip()
    if not out:
        raise ValueError("empty fact")
    if len(out) > MAX_TEXT:
        raise ValueError("fact too long")
    return out


def content_hash(text: str) -> str:
    """The same hash `dom.knowledge` keys its vectors on, so an unchanged fact is never embedded twice."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _row(conn: sqlite3.Connection, sql: str, args: Sequence[Any], columns: Sequence[str]) -> dict[str, Any] | None:
    row = conn.execute(sql, args).fetchone()
    return dict(zip(columns, row)) if row is not None else None


def fact_row(conn: sqlite3.Connection, fact_id: int) -> dict[str, Any] | None:
    return _row(conn, f"SELECT {', '.join(FACT_COLUMNS)} FROM memory_facts WHERE id = ?", (fact_id,), FACT_COLUMNS)


def entity_row(conn: sqlite3.Connection, entity_id: int) -> dict[str, Any] | None:
    return _row(
        conn, f"SELECT {', '.join(ENTITY_COLUMNS)} FROM memory_entities WHERE id = ?", (entity_id,), ENTITY_COLUMNS,
    )


def inbox_row(conn: sqlite3.Connection, inbox_id: int) -> dict[str, Any] | None:
    return _row(conn, f"SELECT {', '.join(INBOX_COLUMNS)} FROM memory_inbox WHERE id = ?", (inbox_id,), INBOX_COLUMNS)


def live_dispute(conn: sqlite3.Connection, fact_id: int, payload: dict[str, Any]) -> bool:
    fact = fact_row(conn, fact_id)
    return bool(fact and _dispute_matches(fact["status"], fact["content_hash"], payload))


def _dispute_matches(status: str, digest: str, payload: dict[str, Any]) -> bool:
    return status in ("current", "disputed") and payload.get("version", digest) == digest


def _open_disputes(conn: sqlite3.Connection, target: int | None = None) -> Iterable[tuple[int, str]]:
    """Check every card against the fact version read by the same query, oldest card first."""
    where = " AND i.target_fact_id = ?" if target is not None else ""
    for fact_id, text, payload, status, digest in conn.execute(
        "SELECT i.target_fact_id, i.proposed_text, i.payload_json, f.status, f.content_hash "
        "FROM memory_inbox i JOIN memory_facts f ON f.id = i.target_fact_id "
        "WHERE i.kind = 'disputed' AND i.state IN ('needs_owner', 'waiting')"
        + where + " ORDER BY i.id", (target,) if target is not None else (),
    ):
        request = loads(payload) or {}
        if _dispute_matches(status, digest, request):
            yield int(fact_id), "" if request.get("op") in ("outdated", "forget") else str(text or "")


def waiting_changes(conn: sqlite3.Connection) -> dict[int, str]:
    """Fact id -> the words a change waiting for the owner's OK would give it ("" for one that takes it out): an open
    Disputed card or a pending memory-edit card. Ignore an edit whose recorded version no longer matches, even
    before stale proposals are closed. Unversioned cards still count as a waiting question (R3-1)."""
    found: dict[int, str] = {}
    for fact_id, text in conn.execute(
        "SELECT json_extract(body_json, '$.fact'), json_extract(body_json, '$.new') FROM proposals "
        "WHERE kind = 'memory_edit' AND status = 'pending' AND json_valid(body_json) "
        "AND json_type(body_json, '$.fact') = 'integer' AND (json_extract(body_json, '$.version') IS NULL OR "
        "json_extract(body_json, '$.version') = (SELECT content_hash FROM memory_facts "
        "WHERE id = json_extract(body_json, '$.fact'))) ORDER BY id",
    ):
        found[int(fact_id)] = str(text or "")
    for fact_id, text in _open_disputes(conn):
        found.setdefault(fact_id, text)
    return found


def disputed(conn: sqlite3.Connection, fact_id: int) -> bool:
    """Whether an open Disputed card asks the owner about the fact (`waiting_changes`)."""
    return next(iter(_open_disputes(conn, fact_id)), None) is not None


def sources(conn: sqlite3.Connection, fact_id: int) -> list[dict[str, Any]]:
    cols = ("id", "fact_id", "message_id", "import_batch_id", "excerpt", "noted_at")
    return [dict(zip(cols, row)) for row in conn.execute(
        f"SELECT {', '.join(cols)} FROM memory_fact_sources WHERE fact_id = ? ORDER BY id", (fact_id,),
    )]


def links(conn: sqlite3.Connection, fact_id: int) -> list[int]:
    return [row[0] for row in conn.execute(
        "SELECT entity_id FROM memory_fact_links WHERE fact_id = ? ORDER BY entity_id", (fact_id,),
    )]


# What a fact says and who may see it: what a change made elsewhere must leave as it was for the memory pass's change
# to go ahead. Where it sits (layer, how Dom may move it) and how much it is used are left out, so overnight upkeep
# moving a fact while the model thinks never costs the owner's correction.
REVISION_COLUMNS = (
    "about_entity_id", "text", "voice", "said_by_entity_id", "kind", "status", "visibility_override",
    "confirmed_by_owner", "valid_from", "valid_until", "event_date", "superseded_by_fact_id",
)


def revision(fact: dict[str, Any]) -> str:
    return json.dumps([fact.get(column) for column in REVISION_COLUMNS], ensure_ascii=False)


def fact_state(conn: sqlite3.Connection, fact_id: int) -> dict[str, Any] | None:
    """A fact with its sources and links: what an audit event snapshots, so Undo puts back all of it."""
    row = fact_row(conn, fact_id)
    if row is None:
        return None
    row["_sources"] = sources(conn, fact_id)
    row["_links"] = links(conn, fact_id)
    return row


def dumps(value: dict[str, Any] | None) -> str | None:
    return None if value is None else json.dumps(value, ensure_ascii=False, sort_keys=True)


def loads(value: str | None) -> dict[str, Any] | None:
    if not value:
        return None
    try:
        out = json.loads(value)
    except ValueError:
        return None
    return out if isinstance(out, dict) else None


def used(conn: sqlite3.Connection, fact_ids: Iterable[int], stamp: str | None = None) -> None:
    """Dom used these facts: they count toward staying in mind (`use_count`, `last_used_at`) and toward moving up
    (`memory_fact_uses`). Not an event: what they say doesn't change."""
    stamp = stamp or now()
    for fact_id in dict.fromkeys(fact_ids):
        conn.execute("UPDATE memory_facts SET last_used_at = ?, use_count = use_count + 1 WHERE id = ?", (stamp, fact_id))
        conn.execute("INSERT INTO memory_fact_uses (fact_id, used_at) VALUES (?, ?)", (fact_id, stamp))


def recent_uses(conn: sqlite3.Connection, since: str) -> dict[int, int]:
    """Fact id -> how often Dom used it since `since`."""
    return {int(r[0]): int(r[1]) for r in conn.execute(
        "SELECT fact_id, COUNT(*) FROM memory_fact_uses WHERE used_at >= ? GROUP BY fact_id", (since,),
    )}


# ---- pages ---------------------------------------------------------------


def find_entity(conn: sqlite3.Connection, kind: str, key: str) -> dict[str, Any] | None:
    found = _row(
        conn, f"SELECT {', '.join(ENTITY_COLUMNS)} FROM memory_entities WHERE kind = ? AND entity_key = ?",
        (kind, key), ENTITY_COLUMNS,
    )
    seen: set[int] = set()
    while found is not None and found["merged_into_id"] is not None and found["id"] not in seen:
        seen.add(found["id"])
        found = entity_row(conn, found["merged_into_id"])
    return found


def ensure_entity(
    conn: sqlite3.Connection,
    kind: str,
    key: str,
    label: str,
    owner_chat_id: str,
    *,
    telegram_user_id: int | None = None,
    telegram_chat_id: str | None = None,
    source_chat_id: str | None = None,
    default_visibility: str | None = None,
) -> int:
    """The page for (`kind`, `key`), made with the M1 default when it is new. A merged page answers with the page it
    was merged into. Never logged: making an empty page changes nothing Dom knows."""
    if kind not in ENTITY_KINDS:
        raise ValueError(f"unknown page kind {kind!r}")
    if default_visibility == vis.ANY:
        raise ValueError("only the owner widens a page to Anywhere (engine.Unit.set_default_visibility)")
    if (found := find_entity(conn, kind, key)) is not None:
        return int(found["id"])
    default = default_visibility or vis.initial_default(kind, source_chat_id, owner_chat_id)
    stamp = now()
    cur = conn.execute(
        "INSERT INTO memory_entities (kind, entity_key, label, telegram_user_id, telegram_chat_id, default_visibility, "
        "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (kind, key, label.strip() or key, telegram_user_id, telegram_chat_id, default, stamp, stamp),
    )
    return int(cur.lastrowid)


def owner_entity(conn: sqlite3.Connection, owner_id: int | str, label: str = "You") -> int:
    return ensure_entity(conn, "owner", "owner", label, str(owner_id), telegram_user_id=int(owner_id))


def person_entity(conn: sqlite3.Connection, owner_id: int | str, user_id: int, label: str = "") -> int:
    if int(user_id) == int(owner_id):
        return owner_entity(conn, owner_id)
    return ensure_entity(
        conn, "person", str(int(user_id)), label or _person_label(conn, user_id), str(owner_id),
        telegram_user_id=int(user_id), telegram_chat_id=str(int(user_id)),
    )


def group_entity(conn: sqlite3.Connection, owner_id: int | str, chat_id: int | str, label: str = "") -> int:
    return ensure_entity(
        conn, "group", str(chat_id), label or _chat_title(conn, chat_id) or f"Group {chat_id}", str(owner_id),
        telegram_chat_id=str(chat_id),
    )


def _person_label(conn: sqlite3.Connection, user_id: int) -> str:
    try:
        row = conn.execute(
            "SELECT preferred_name, display_name, current_handle FROM people_identities WHERE telegram_user_id = ?",
            (int(user_id),),
        ).fetchone()
    except sqlite3.OperationalError:
        row = None
    if row:
        for value in row:
            if value:
                return str(value)
    return f"Person {user_id}"


def _chat_title(conn: sqlite3.Connection, chat_id: int | str) -> str:
    try:
        row = conn.execute("SELECT title FROM chats WHERE chat_id = ?", (str(chat_id),)).fetchone()
    except sqlite3.OperationalError:
        return ""
    return str(row[0]) if row and row[0] else ""


# ---- reads ---------------------------------------------------------------


# When Dom last heard a fact was so: written, said again in a message a person wrote, confirmed or reworded. A note
# line moved over, an import batch or a forward is not hearing it again, and neither is an undo (it logs the same op
# back).
HEARD_AT = (
    "MAX(f.created_at, "
    "COALESCE((SELECT MAX(s.noted_at) FROM memory_fact_sources s LEFT JOIN messages m ON m.id = s.message_id "
    "WHERE s.fact_id = f.id AND s.message_id IS NOT NULL AND NOT COALESCE(m.forwarded, 0)), ''), "
    "COALESCE((SELECT MAX(ev.created_at) FROM memory_events ev JOIN memory_change_units u ON u.id = ev.unit_id "
    "WHERE ev.fact_id = f.id AND ev.op IN ('confirm', 'correct') AND ev.undone_by_unit_id IS NULL "
    "AND u.actor != 'undo'), ''))"
)


def facts(
    conn: sqlite3.Connection,
    *,
    entity_ids: Iterable[int] | None = None,
    layers: Iterable[str] = LAYERS,
    statuses: Iterable[str] = ("current",),
    ids: Iterable[int] | None = None,
    include_heard_at: bool = True,
) -> list[dict[str, Any]]:
    """Facts with their page's kind and visibility fields joined in (`entity_kind`, `entity_default`,
    `entity_chat`), and optionally `heard_at` (`HEARD_AT`), ordered by id so rendering is deterministic.
    The search mirror does not need either history lookup used to compute the hearing date."""
    where = [f"f.layer IN ({_marks(layers := tuple(layers))})", f"f.status IN ({_marks(statuses := tuple(statuses))})"]
    args: list[Any] = [*layers, *statuses]
    if entity_ids is not None:
        entity_ids = tuple(entity_ids)
        if not entity_ids:
            return []
        where.append(f"f.about_entity_id IN ({_marks(entity_ids)})")
        args.extend(entity_ids)
    if ids is not None:
        ids = tuple(ids)
        if not ids:
            return []
        where.append(f"f.id IN ({_marks(ids)})")
        args.extend(ids)
    cols = ", ".join(f"f.{c}" for c in FACT_COLUMNS)
    heard = f", {HEARD_AT}" if include_heard_at else ""
    rows = conn.execute(
        f"SELECT {cols}, e.kind, e.default_visibility, e.telegram_chat_id, e.label{heard} FROM memory_facts f "
        f"JOIN memory_entities e ON e.id = f.about_entity_id WHERE {' AND '.join(where)} ORDER BY f.id",
        args,
    )
    fields = (*FACT_COLUMNS, "entity_kind", "entity_default", "entity_chat", "entity_label")
    if include_heard_at:
        fields += ("heard_at",)
    return [dict(zip(fields, row)) for row in rows]


def fact_audiences(conn: sqlite3.Connection, ids: Sequence[int]) -> list[dict[str, Any]]:
    """Only the columns visible_facts needs for a batch of recall candidates."""
    fields = ("id", "about_entity_id", "visibility_override", "source_kind", "source_chat_id",
              "entity_kind", "entity_default", "entity_chat")
    rows = conn.execute(
        "SELECT f.id, f.about_entity_id, f.visibility_override, f.source_kind, f.source_chat_id, "
        "e.kind, e.default_visibility, e.telegram_chat_id FROM memory_facts f "
        "JOIN memory_entities e ON e.id = f.about_entity_id "
        f"WHERE f.id IN ({_marks(ids)}) AND f.status = 'current' AND f.layer IN ('hot', 'warm')", ids,
    )
    return [dict(zip(fields, row)) for row in rows]


def audience(fact: dict[str, Any], owner_chat_id: str) -> str:
    """`vis.effective` for a row from `facts`."""
    return vis.effective(
        fact, {"default_visibility": fact["entity_default"], "telegram_chat_id": fact["entity_chat"]}, owner_chat_id,
    )


def visible_facts(
    facts_: Iterable[dict[str, Any]], where: vis.Where, owner_chat_id: str,
) -> list[dict[str, Any]]:
    """The rows of `facts_` that `where` may read: the one filter every prompt, recall and search applies."""
    if where.scope == "owner_dm" and where.chat_id != str(owner_chat_id):
        where = vis.Where(where.chat_id, "friend_dm", where.present)  # only the owner's own DM reads everything
    return [
        fact for fact in facts_
        if vis.visible(audience(fact, owner_chat_id), where, fact["entity_kind"], fact["about_entity_id"])
    ]


def entities_for_users(conn: sqlite3.Connection, user_ids: Iterable[int]) -> dict[int, int]:
    """Telegram user id -> page id, for the people who have a page."""
    user_ids = tuple(int(u) for u in user_ids)
    if not user_ids:
        return {}
    return {int(row[0]): int(row[1]) for row in conn.execute(
        f"SELECT telegram_user_id, id FROM memory_entities WHERE kind IN ('person', 'owner') AND merged_into_id IS NULL "
        f"AND telegram_user_id IN ({_marks(user_ids)})",
        user_ids,
    )}


def human_message(conn: sqlite3.Connection, message_id: int) -> bool:
    """Whether `messages.id` is a live message a person wrote: not Dom's, not a bot's, not deleted, not composed under
    an owner status (PAC §6.5). Only such a message may back a fact someone "said"."""
    row = conn.execute(
        "SELECT role, is_bot, is_deleted, pac_seen FROM messages WHERE id = ?", (int(message_id),),
    ).fetchone()
    return row is not None and row[0] == "user" and not row[1] and not row[2] and not row[3]


def forwarded(conn: sqlite3.Connection, message_id: int) -> bool:
    """Whether `messages.id` was forwarded (or quotes another chat): not its sender's own words (migration 0074)."""
    row = conn.execute("SELECT forwarded FROM messages WHERE id = ?", (int(message_id),)).fetchone()
    return bool(row and row[0])


def _marks(values: Sequence[Any]) -> str:
    return ", ".join("?" for _ in values)
