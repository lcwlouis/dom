"""What the dashboard's Memory pages read and do in layered mode (spec §9): the overview, a page, a fact's drawer, the
Inbox, Recent changes, and Dom's own life. Every function runs inside one store call (`pac_read` / `pac_tx`), and every
change is the owner's own change unit, so it shows in Recent changes and can be undone.

Owner only: the routes (`dom.web.api_layered`) are behind the dashboard's auth. Even so, Dom's feelings about people
(`dom_reflections`) appear only on Dom's own page, never beside a person's facts (spec §2.2).
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from dom.memory import db, demotion, engine, screen
from dom.memory import visibility as vis
from dom.memory.migrate import tokens

LAYER_ORDER = ("hot", "warm", "cold")
ACTOR_LABELS = {
    "memory_pass": "From a chat", "import": "Import", "auto_demote": "Overnight tidy", "date_age": "Dates passed",
    "owner": "You", "doctor": "Memory check", "migration": "Moved from notes", "undo": "Undo",
}


def _audience_label(audience: str, chat_names: dict[str, str]) -> str:
    if audience == vis.OWNER_DM:
        return "Only your DM"
    if audience == vis.ANY:
        return "Anywhere"
    chat = audience.removeprefix(vis.CHAT)
    return chat_names.get(chat) or (f"Group {chat}" if vis.is_group_chat(chat) else f"DM {chat}")


def _chat_names(conn: sqlite3.Connection) -> dict[str, str]:
    try:
        return {str(r[0]): r[1] for r in conn.execute("SELECT chat_id, title FROM chats") if r[1]}
    except sqlite3.Error:
        return {}


def _fact(fact: dict[str, Any], owner_chat: str, names: dict[str, str], speakers: dict[int, str]) -> dict[str, Any]:
    audience = db.audience(fact, owner_chat)
    said_by = fact.get("said_by_entity_id")
    return {
        "id": fact["id"], "text": fact["text"], "layer": fact["layer"], "status": fact["status"],
        "voice": fact["voice"], "kind": fact["kind"], "page_id": fact["about_entity_id"],
        "page_label": "You" if fact.get("entity_kind") == "owner" else fact.get("entity_label", ""),
        "page_kind": fact.get("entity_kind", ""), "audience": audience, "audience_label": _audience_label(audience, names),
        "confirmed": bool(fact["confirmed_by_owner"]), "policy": fact["demote_policy"],
        "valid_until": fact["valid_until"], "said_by": speakers.get(said_by) if said_by else None,
        "source_kind": fact["source_kind"], "created_at": fact["created_at"], "last_used_at": fact["last_used_at"],
    }


def _speakers(conn: sqlite3.Connection, facts: list[dict[str, Any]]) -> dict[int, str]:
    ids = sorted({f["said_by_entity_id"] for f in facts if f.get("said_by_entity_id")})
    if not ids:
        return {}
    return {int(r[0]): ("You" if r[1] == "owner" else r[2]) for r in conn.execute(
        f"SELECT id, kind, label FROM memory_entities WHERE id IN ({', '.join('?' for _ in ids)})", ids)}


def _facts(conn: sqlite3.Connection, owner_id: int, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    names, speakers = _chat_names(conn), _speakers(conn, rows)
    return [_fact(f, str(owner_id), names, speakers) for f in rows]


def _units(conn: sqlite3.Connection, limit: int = 30) -> list[dict[str, Any]]:
    out = []
    for row in conn.execute(
        "SELECT u.id, u.actor, u.label, u.reason, u.created_at, u.undone_by_unit_id, u.chat_id, "
        "(SELECT COUNT(*) FROM memory_events e WHERE e.unit_id = u.id) AS events FROM memory_change_units u "
        "ORDER BY u.id DESC LIMIT ?", (limit,),
    ):
        out.append({
            "id": row[0], "actor": row[1], "who": ACTOR_LABELS.get(row[1], row[1]), "label": row[2], "reason": row[3],
            "at": row[4], "undone": row[5] is not None, "events": row[7],
            "can_undo": row[5] is None and row[1] not in ("undo",) and engine.undoable(conn, row[0]),
            "changes": [
                {"id": e[0], "op": e[1], "summary": e[2], "reason": e[3], "fact_id": e[4], "undone": e[5] is not None,
                 "page": ("You" if e[6] == "owner" else e[7]) if e[6] else None}  # whose page: a summary names no one
                for e in conn.execute(
                    "SELECT e.id, e.op, e.summary, e.reason, e.fact_id, e.undone_by_unit_id, p.kind, p.label "
                    "FROM memory_events e LEFT JOIN memory_facts f ON f.id = e.fact_id "
                    "LEFT JOIN memory_entities p ON p.id = COALESCE(f.about_entity_id, e.entity_id) "
                    "WHERE e.unit_id = ? ORDER BY e.seq LIMIT 50", (row[0],),
                )
            ],
        })
    return out


def overview(conn: sqlite3.Connection, owner_id: int, budget: int) -> dict[str, Any]:
    hot = db.facts(conn, layers=("hot",))
    pages = []
    for row in conn.execute(
        "SELECT e.id, e.kind, e.label, e.default_visibility, "
        "SUM(CASE WHEN f.status IN ('current', 'disputed') THEN 1 ELSE 0 END), "
        "SUM(CASE WHEN f.layer = 'hot' AND f.status = 'current' THEN 1 ELSE 0 END) "
        "FROM memory_entities e LEFT JOIN memory_facts f ON f.about_entity_id = e.id "
        "WHERE e.merged_into_id IS NULL GROUP BY e.id ORDER BY e.kind, e.label",
    ):
        pages.append({"id": row[0], "kind": row[1], "label": "You" if row[1] == "owner" else row[2],
                      "default_visibility": row[3], "facts": row[4] or 0, "always_in_mind": row[5] or 0})
    inbox = conn.execute("SELECT COUNT(*) FROM memory_inbox WHERE state IN ('needs_owner', 'waiting')").fetchone()[0]
    return {
        "budget": budget, "used": sum(tokens(f["text"]) for f in hot), "always_in_mind": _facts(conn, owner_id, hot),
        "pages": pages, "inbox": inbox, "recent": _units(conn),
    }


def search(conn: sqlite3.Connection, tokens: list[str], limit: int = 20) -> list[dict[str, Any]]:
    """The dashboard search box's Memory hits: pages whose name has every word, then current facts whose words (with
    their page's name) have every word, newest first. Owner-only, like every route here; Dom's feelings are never
    searched (they live on his own page)."""
    if not tokens:
        return []

    def has(*fields: str) -> bool:
        haystack = " ".join(fields).lower()
        return all(token in haystack for token in tokens)

    labels = {int(r[0]): ("You" if r[1] == "owner" else r[2]) for r in conn.execute(
        "SELECT id, kind, label FROM memory_entities WHERE merged_into_id IS NULL")}
    hits: list[dict[str, Any]] = [
        {"page_id": page_id, "fact_id": None, "title": label, "text": "A page in Dom's memory", "at": ""}
        for page_id, label in sorted(labels.items(), key=lambda item: item[1].lower()) if has(label)
    ]
    for fact_id, page_id, text, updated in conn.execute(
        "SELECT id, about_entity_id, text, updated_at FROM memory_facts WHERE status IN ('current', 'disputed') "
        "ORDER BY updated_at DESC, id DESC",
    ):
        if len(hits) >= limit:
            break
        label = labels.get(int(page_id), "")
        if label and has(text, label):
            hits.append({"page_id": int(page_id), "fact_id": int(fact_id), "title": label, "text": text, "at": updated})
    return hits[:limit]


def page(conn: sqlite3.Connection, owner_id: int, entity_id: int) -> dict[str, Any]:
    entity = db.entity_row(conn, entity_id)
    if entity is None:
        raise engine.Refused("no_such_page")
    rows = db.facts(conn, entity_ids=[entity_id], layers=db.LAYERS, statuses=db.STATUSES)
    linked = [dict(r) for r in conn.execute(
        "SELECT f.id FROM memory_fact_links l JOIN memory_facts f ON f.id = l.fact_id WHERE l.entity_id = ?",
        (entity_id,),
    )]
    linked_rows = db.facts(conn, ids=[r["id"] for r in linked], layers=db.LAYERS, statuses=("current",)) if linked else []
    facts = _facts(conn, owner_id, rows)
    current = [f for f in facts if f["status"] in ("current", "disputed")]
    return {
        "page": {"id": entity["id"], "kind": entity["kind"], "label": "You" if entity["kind"] == "owner" else entity["label"],
                 "default_visibility": entity["default_visibility"],
                 "defaults": [{"value": v, "label": db_label(v, entity["kind"])} for v in _defaults(entity["kind"])]},
        "layers": {layer: [f for f in current if f["layer"] == layer] for layer in LAYER_ORDER},
        "past": [f for f in facts if f["status"] == "past"],
        "replaced": [f for f in facts if f["status"] == "replaced"],
        "linked": _facts(conn, owner_id, linked_rows),
    }


def _defaults(kind: str) -> tuple[str, ...]:
    if kind == "owner":
        return ("owner_dm",)
    if kind == "group":
        return ("this_group", "owner_dm")
    return ("source_chat", "owner_dm", "any")


def db_label(value: str, kind: str) -> str:
    return {
        "owner_dm": "Only your DM", "source_chat": "Where it was said", "this_group": "This group",
        "any": "Every chat, for facts said in a group" if kind != "person" else "Anywhere this person is",
    }.get(value, value)


def fact_detail(conn: sqlite3.Connection, owner_id: int, fact_id: int) -> dict[str, Any]:
    row = db.fact_row(conn, fact_id)
    if row is None:
        raise engine.Refused("no_such_fact")
    full = db.facts(conn, ids=[fact_id], layers=db.LAYERS, statuses=db.STATUSES)[0]
    fact = _facts(conn, owner_id, [full])[0]
    names = _chat_names(conn)
    sources = []
    for source in db.sources(conn, fact_id):
        message = None
        if source["message_id"] is not None:
            m = conn.execute("SELECT chat_id, text, created_at, sender_name, is_deleted FROM messages WHERE id = ?",
                             (source["message_id"],)).fetchone()
            if m is not None:
                message = {"chat": names.get(str(m[0])) or str(m[0]), "text": "" if m[4] else (m[1] or "")[:280],
                           "at": m[2], "from": m[3]}
        sources.append({"excerpt": source["excerpt"], "import": source["import_batch_id"], "noted_at": source["noted_at"],
                        "message": message})
    history = [
        {"unit": e[0], "op": e[1], "summary": e[2], "reason": e[3], "at": e[4], "who": ACTOR_LABELS.get(e[5], e[5]),
         "undone": e[6] is not None, "event": e[7]}
        for e in conn.execute(
            "SELECT e.unit_id, e.op, e.summary, e.reason, e.created_at, u.actor, e.undone_by_unit_id, e.id "
            "FROM memory_events e JOIN memory_change_units u ON u.id = e.unit_id WHERE e.fact_id = ? ORDER BY e.id DESC",
            (fact_id,),
        )
    ]
    floor = vis.ceiling(full, str(owner_id))
    # Only your DM, where it was said, the group a group page is about, what it is now (a page default or an earlier
    # choice can put it in a chat none of those name), and Anywhere: the select always shows what is saved.
    choices = [vis.OWNER_DM, floor]
    if full.get("entity_kind") == "group" and full.get("entity_chat"):
        choices.append(vis.chat(full["entity_chat"]))
    choices += [fact["audience"], vis.ANY]
    audiences = [
        {"value": value, "label": _audience_label(value, names), "wider": vis.wider(floor, value)}
        for value in dict.fromkeys(choices)
    ]
    preview = engine.forget_preview(conn, fact_id)
    pages = [{"id": r[0], "label": "You" if r[1] == "owner" else r[2]} for r in conn.execute(
        "SELECT id, kind, label FROM memory_entities WHERE merged_into_id IS NULL "
        "ORDER BY kind != 'owner', label COLLATE NOCASE")]  # You first, then by name: a long list stays findable
    return {
        "fact": fact, "sources": sources, "history": history, "audiences": audiences, "pages": pages,
        "forget": {"history": preview.history, "pages": list(preview.pages), "messages": preview.messages},
    }


# ---- the owner's own changes ------------------------------------------------------------------------------------


def act(conn: sqlite3.Connection, owner_id: int, fact_id: int, action: str, value: Any, config: Any = None) -> int:
    """One owner change to a fact, as its own unit. Widening who may see it passes the secret screen first."""
    fact = db.fact_row(conn, fact_id)
    if fact is None:
        raise engine.Refused("no_such_fact")
    labels = {"correct": "Edited a fact", "layer": "Moved a fact", "visibility": "Changed who can see a fact",
              "confirm": "Confirmed a fact", "policy": "Changed how Dom may move a fact", "move": "Moved a fact to a page",
              "retire": "Marked a fact no longer true", "restore": "Brought a fact back"}
    if action not in labels:
        raise engine.Refused("bad_action")
    unit = engine.open_unit(conn, "owner", labels[action])
    if action == "correct":
        if not isinstance(value, str):
            raise engine.Refused("bad_text")
        unit.correct(fact_id, value, confirmed=True)
    elif action == "layer":
        unit.set_layer(fact_id, str(value), reason="You moved it")
        if value == "hot" and fact["demote_policy"] == "auto":
            unit.set_policy(fact_id, "ask", reason="You put it in mind; Dom asks before moving it")
    elif action == "visibility":
        unit.set_visibility(fact_id, None if value in (None, "") else str(value), reason="You changed who can see it")
    elif action == "confirm":
        unit.confirm(fact_id, reason="You confirmed it")
    elif action == "policy":
        unit.set_policy(fact_id, str(value), reason="You changed how Dom may move it")
    elif action == "move":
        unit.move_entity(fact_id, _page_id(value), reason="You moved it to another page")
    elif action == "retire":
        unit.retire(fact_id, reason="You said it's no longer true")
    elif action == "restore":
        unit.resolve_dispute(fact_id, "current", reason="You brought it back")
    if action in ("visibility", "move", "correct"):  # what changes who sees a fact, or what it says
        _screen_widened(conn, owner_id, db.facts(conn, ids=[fact_id], layers=db.LAYERS, statuses=db.STATUSES), config)
    engine.drop_if_empty(unit)
    return unit.id


def _page_id(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 < value < 2**63:
        raise engine.Refused("no_such_page")
    return value


def _screen_widened(conn: sqlite3.Connection, owner_id: int, facts: list[dict[str, Any]], config: Any) -> None:
    """Refuse (rolling the whole change back) if any of `facts` now reaches past where it was said and looks like a
    password, PIN, code or key. Every widening goes through here: a fact's own setting, a page's default, a move onto
    a wider page, and a reworded fact that is already wider."""
    for fact in facts:
        if vis.wider(vis.ceiling(fact, str(owner_id)), db.audience(fact, str(owner_id))) \
                and screen.looks_secret(fact["text"], config):
            raise engine.Refused("looks_secret")


def set_page_default(conn: sqlite3.Connection, owner_id: int, entity_id: int, value: str, config: Any = None) -> int:
    """The page's default: who can see each of its facts that has no setting of its own, the ones there now too."""
    entity = db.entity_row(conn, entity_id)
    if entity is None:
        raise engine.Refused("no_such_page")
    if value not in _defaults(entity["kind"]):
        raise engine.Refused("bad_visibility")
    unit = engine.open_unit(conn, "owner", "Changed who can see a page")
    unit.set_default_visibility(entity_id, value, reason="You changed the page's default")
    _screen_widened(conn, owner_id, db.facts(conn, entity_ids=[entity_id], layers=db.LAYERS, statuses=db.STATUSES),
                    config)
    engine.drop_if_empty(unit)
    return unit.id


def undo(conn: sqlite3.Connection, unit_id: int, partial: bool = False) -> int:
    """Undo one change unit. An undo itself is not undone again (Recent changes offers no Undo for it either)."""
    row = conn.execute("SELECT actor FROM memory_change_units WHERE id = ?", (unit_id,)).fetchone()
    if row is not None and row[0] == "undo":
        raise engine.Refused("nothing_to_undo")
    return engine.undo_unit(conn, unit_id, partial=partial)


def keep_in_mind(conn: sqlite3.Connection, event_id: int) -> int:
    """Keep in mind is for Dom's own overnight moves; a move you made is undone from Recent changes."""
    row = conn.execute("SELECT u.actor FROM memory_events e JOIN memory_change_units u ON u.id = e.unit_id "
                       "WHERE e.id = ?", (event_id,)).fetchone()
    if row is None or row[0] != "auto_demote":
        raise engine.Refused("not_a_demotion")
    return engine.undo_demotion(conn, event_id)


# ---- the Inbox --------------------------------------------------------------------------------------------------


INBOX_LABELS = {
    "disputed": "Disputed", "unfiled": "Not filed", "import_fact": "From an import", "demote_ask": "Move out of mind?",
    "journal_check": "From Dom's journal",
}


def inbox(conn: sqlite3.Connection, owner_id: int) -> dict[str, Any]:
    rows = [dict(r) for r in conn.execute(
        "SELECT * FROM memory_inbox WHERE state IN ('needs_owner', 'waiting', 'refused') ORDER BY state = 'refused', id DESC LIMIT 200",
    )]
    targets = {r["target_fact_id"] for r in rows if r["target_fact_id"]}
    facts = {f["id"]: f for f in _facts(conn, owner_id, db.facts(conn, ids=sorted(targets), layers=db.LAYERS,
                                                                  statuses=db.STATUSES))} if targets else {}
    pages = {r[0]: ("You" if r[1] == "owner" else r[2]) for r in conn.execute(
        "SELECT id, kind, label FROM memory_entities WHERE merged_into_id IS NULL")}
    items = [{
        "id": r["id"], "kind": r["kind"], "kind_label": INBOX_LABELS.get(r["kind"], r["kind"]), "state": r["state"],
        "text": r["proposed_text"], "reason": r["reason"], "created_at": r["created_at"],
        "fact": facts.get(r["target_fact_id"]), "page_id": r["candidate_entity_id"],
        "page_label": pages.get(r["candidate_entity_id"]) if r["candidate_entity_id"] else None,
    } for r in rows]
    return {"items": items, "pages": [{"id": k, "label": v} for k, v in sorted(pages.items(), key=lambda p: (p[1] != "You", p[1].lower()))]}


def resolve(conn: sqlite3.Connection, owner_id: int, item_id: int, action: str, page_id: int | None, now: Any) -> int:
    """The owner's answer to an Inbox card."""
    item = db.inbox_row(conn, item_id)
    if item is None or item["state"] not in ("needs_owner", "waiting", "refused"):
        raise engine.Refused("not_open")
    if item["kind"] == "demote_ask" and action in ("move", "keep"):
        return demotion.answer_ask(conn, item_id, action == "move", now)
    unit = engine.open_unit(conn, "owner", "Answered an Inbox card")
    if action == "dismiss":
        unit.inbox_resolve(item_id, "dismissed")
    elif item["kind"] == "disputed" and action == "accept":
        payload = json.loads(item["payload_json"] or "{}")
        target = item["target_fact_id"]
        if target is None or db.fact_row(conn, target) is None:
            raise engine.Refused("no_such_fact")
        if payload.get("op") == "outdated":
            unit.retire(target, reason="You agreed it's no longer true")
            fact_id = target
        else:
            old = db.fact_row(conn, target)
            fact_id = unit.add(old["about_entity_id"], item["proposed_text"], voice="said", source_kind="owner",
                               kind=old["kind"], layer=old["layer"], confirmed=True, reason="You accepted the change")
            if fact_id != target:
                unit.replace(target, fact_id, reason="You accepted the change")
        unit.inbox_resolve(item_id, "resolved", fact_id=fact_id)
    elif item["kind"] in ("unfiled", "import_fact", "journal_check") and action == "file":
        if item["proposed_text"] in (screen.HELD_BACK, engine.FORGOTTEN):
            raise engine.Refused("nothing_to_file")
        target_page = page_id or item["candidate_entity_id"] or db.owner_entity(conn, owner_id)
        if db.entity_row(conn, target_page) is None:
            raise engine.Refused("no_such_page")
        fact_id = unit.add(int(target_page), item["proposed_text"], voice="said", source_kind="owner",
                           confirmed=True, reason="You filed it from the Inbox")
        unit.inbox_resolve(item_id, "resolved", fact_id=fact_id)
    else:
        raise engine.Refused("bad_action")
    return unit.id


# ---- Dom's own life ---------------------------------------------------------------------------------------------


def reflections(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    return [
        {"id": r[0], "text": r[1], "page_label": r[2], "journal_date": r[3]}
        for r in conn.execute(
            "SELECT r.id, r.text, e.label, r.journal_date FROM dom_reflections r "
            "LEFT JOIN memory_entities e ON e.id = r.about_entity_id WHERE r.removed = 0 ORDER BY r.id DESC LIMIT 200",
        )
    ]


def remove_reflection(conn: sqlite3.Connection, reflection_id: int) -> None:
    if conn.execute("UPDATE dom_reflections SET removed = 1 WHERE id = ? AND removed = 0", (reflection_id,)).rowcount != 1:
        raise engine.Refused("no_such_reflection")


def copy_to_owner(conn: sqlite3.Connection, owner_id: int, text: str, config: Any = None) -> int:
    """M4: the owner's own "copy to my page" from Dom's journal. Only your DM, confirmed."""
    if screen.looks_secret(text, config):
        raise engine.Refused("looks_secret")
    unit = engine.open_unit(conn, "owner", "Copied from Dom's journal to your page")
    unit.add(db.owner_entity(conn, owner_id), text, voice="said", source_kind="owner", confirmed=True,
             reason="You copied it from Dom's journal")
    return unit.id
