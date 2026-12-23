"""What the dashboard's Memory pages read and do in layered mode (spec §9): the overview, a page, a fact's drawer, the
Inbox, Recent changes, and Dom's own life. Every function runs inside one store call (`pac_read` / `pac_tx`), and every
change is the owner's own change unit, so it shows in Recent changes and can be undone.

Owner only: the routes (`dom.web.api_layered`) are behind the dashboard's auth. Even so, Dom's feelings about people
(`dom_reflections`) appear only on Dom's own page, never beside a person's facts (spec §2.2).
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import unicodedata
from difflib import SequenceMatcher
from typing import Any

from dom.memory import db, demotion, engine, screen
from dom.memory import visibility as vis
from dom.memory.migrate import PLACEHOLDER_LABEL, tokens

LAYER_ORDER = ("hot", "warm", "cold")
ACTOR_LABELS = {
    "memory_pass": "From a chat", "import": "Import", "auto_demote": "Overnight tidy", "date_age": "Dates passed",
    "owner": "You", "doctor": "Memory check", "migration": "Moved from notes", "undo": "Undo",
}


def page_label(kind: str, label: str, page_id: int | None = None) -> str:
    """A page's name as the owner reads it: "You" for his own, and "Unnamed person" or "Unnamed group" for a page that
    still has a placeholder Dom gave ("Person <id>", "Group <id>", "handle_x") until `migrate.relabel_pages` names it."""
    if kind == "owner":
        return "You"
    if PLACEHOLDER_LABEL.fullmatch(label or ""):
        return ("Unnamed group" if kind == "group" else "Unnamed person") + (f" {page_id}" if page_id is not None else "")
    return label


def _audience_label(audience: str, chat_names: dict[str, str]) -> str:
    if audience == vis.OWNER_DM:
        return "Only your DM"
    if audience == vis.ANY:
        return "Anywhere"
    chat = audience.removeprefix(vis.CHAT)
    return chat_names.get(chat) or ("An unnamed group" if vis.is_group_chat(chat) else "A friend's DM")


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
        "page_label": page_label(fact.get("entity_kind", ""), fact.get("entity_label", ""), fact.get("about_entity_id")),
        "page_kind": fact.get("entity_kind", ""), "audience": audience, "audience_label": _audience_label(audience, names),
        "confirmed": bool(fact["confirmed_by_owner"]), "policy": fact["demote_policy"],
        "valid_until": fact["valid_until"], "said_by": speakers.get(said_by) if said_by else None,
        "source_kind": fact["source_kind"], "created_at": fact["created_at"], "last_used_at": fact["last_used_at"],
    }


def _speakers(conn: sqlite3.Connection, facts: list[dict[str, Any]]) -> dict[int, str]:
    ids = sorted({f["said_by_entity_id"] for f in facts if f.get("said_by_entity_id")})
    if not ids:
        return {}
    return {int(r[0]): page_label(r[1], r[2], r[0]) for r in conn.execute(
        f"SELECT id, kind, label FROM memory_entities WHERE id IN ({', '.join('?' for _ in ids)})", ids)}


def _facts(conn: sqlite3.Connection, owner_id: int, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    names, speakers = _chat_names(conn), _speakers(conn, rows)
    return [_fact(f, str(owner_id), names, speakers) for f in rows]


def _undo_audiences(conn, events, owner_id, names):
    # The oldest before-state is the result of undoing the whole unit, including
    # moves which also pinned an override. Events arrive newest first.
    result = {}
    facts = {}
    for event in events:
        before = db.loads(event["before_json"])
        if event["op"] == "set_default_visibility" and before:
            result[event["id"]] = db_label(before["default_visibility"], before["kind"])
        elif event["op"] in ("set_visibility", "move_entity"):
            facts[event["fact_id"]] = before
    for event in events:
        if event["op"] not in ("set_visibility", "move_entity", "correct"):
            continue
        fact = facts.get(event["fact_id"])
        if event["op"] == "correct" and event["fact_id"] not in facts:
            fact = db.fact_row(conn, event["fact_id"])
        if fact and (page := db.entity_row(conn, fact["about_entity_id"])):
            result[event["id"]] = _audience_label(vis.effective(fact, page, str(owner_id)), names)
    return result


def _units(conn: sqlite3.Connection, limit: int = 30, *, owner_id: int | None = None, library: bool = False) -> list[dict[str, Any]]:
    out = []
    names = _chat_names(conn)
    for row in conn.execute(
        "SELECT u.id, u.actor, u.label, u.reason, u.created_at, u.undone_by_unit_id, u.chat_id, "
        "(SELECT COUNT(*) FROM memory_events e WHERE e.unit_id = u.id) AS events FROM memory_change_units u "
        "ORDER BY u.id DESC LIMIT ?", (limit,),
    ):
        eligible = row[5] is None and row[1] not in ("undo", "migration")
        events = engine.undo_events(conn, row[0]) if eligible else []
        pending = {event["id"] for event in events}
        audiences = _undo_audiences(conn, events, owner_id, names) if owner_id is not None else {}
        out.append({
            "id": row[0], "actor": row[1], "who": ACTOR_LABELS.get(row[1], row[1]), "label": row[2], "reason": row[3],
            "at": row[4], "undone": row[5] is not None, "events": row[7],
            "can_undo": bool(pending),
            "changes": [
                {"id": e[0], "op": e[1], "summary": e[2], "reason": e[3], "fact_id": e[4], "undone": e[5] is not None,
                 **({"reverts": e[0] in pending} if library else {}),
                 **({"undo_audience": audiences[e[0]]} if e[0] in audiences else {}),
                 "page": page_label(e[6], e[7], e[8]) if e[6] else None}  # whose page: a summary names no one
                for e in conn.execute(
                    "SELECT e.id, e.op, e.summary, e.reason, e.fact_id, e.undone_by_unit_id, p.kind, p.label, p.id "
                    "FROM memory_events e LEFT JOIN memory_facts f ON f.id = e.fact_id "
                    "LEFT JOIN memory_entities p ON p.id = COALESCE(f.about_entity_id, e.entity_id) "
                    "WHERE e.unit_id = ? ORDER BY e.seq LIMIT ?", (row[0], -1 if library and pending else 50),
                )
            ],
        })
    return out


def overview(conn: sqlite3.Connection, owner_id: int, budget: int, library: bool = False) -> dict[str, Any]:
    hot = db.facts(conn, layers=("hot",))
    pages = []
    for row in conn.execute(
        "SELECT e.id, e.kind, e.label, e.default_visibility, "
        "SUM(CASE WHEN f.status IN ('current', 'disputed') THEN 1 ELSE 0 END), "
        "SUM(CASE WHEN f.layer = 'hot' AND f.status = 'current' THEN 1 ELSE 0 END) "
        "FROM memory_entities e LEFT JOIN memory_facts f ON f.about_entity_id = e.id "
        "WHERE e.merged_into_id IS NULL GROUP BY e.id ORDER BY e.kind, e.label",
    ):
        pages.append({"id": row[0], "kind": row[1], "label": page_label(row[1], row[2], row[0]),
                      "default_visibility": row[3], "facts": row[4] or 0, "always_in_mind": row[5] or 0})
    inbox = conn.execute("SELECT COUNT(*) FROM memory_inbox WHERE state IN ('needs_owner', 'waiting')").fetchone()[0]
    extra = {}
    if library:
        shelf = _facts(conn, owner_id, db.facts(conn, statuses=("current", "disputed")))
        for fact in shelf:
            audience = fact["audience"]
            fact["group"] = audience.startswith(vis.CHAT) and vis.is_group_chat(audience.removeprefix(vis.CHAT))
        extra["shelf"] = shelf
    return {
        **extra,
        "budget": budget, "target": demotion.target(budget), "used": sum(tokens(f["text"]) for f in hot),
        "always_in_mind": _facts(conn, owner_id, hot),
        "pages": pages, "inbox": inbox, "recent": _units(conn, owner_id=owner_id, library=library),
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

    labels = {int(r[0]): page_label(r[1], r[2], r[0]) for r in conn.execute(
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


def fact_pages(conn: sqlite3.Connection, ids: list[int]) -> dict[int, tuple[int, str]]:
    """Each current fact's page id and name, for a search index hit on it (`knowledge.LAYERED_FILE`); a fact gone
    since the index last refreshed has none."""
    if not ids:
        return {}
    marks = ", ".join("?" for _ in ids)
    return {
        int(fact_id): (int(page_id), page_label(kind, label, page_id))
        for fact_id, page_id, kind, label in conn.execute(
            "SELECT f.id, e.id, e.kind, e.label FROM memory_facts f JOIN memory_entities e ON e.id = f.about_entity_id "
            f"WHERE f.id IN ({marks}) AND f.status IN ('current', 'disputed')", tuple(ids),
        )
    }


def page(conn: sqlite3.Connection, owner_id: int, entity_id: int) -> dict[str, Any]:
    entity = _live_page(conn, entity_id)  # a merged page's old address opens the page it went into
    entity_id = entity["id"]
    rows = db.facts(conn, entity_ids=[entity_id], layers=db.LAYERS, statuses=db.STATUSES)
    linked = [dict(r) for r in conn.execute(
        "SELECT f.id FROM memory_fact_links l JOIN memory_facts f ON f.id = l.fact_id WHERE l.entity_id = ?",
        (entity_id,),
    )]
    linked_rows = db.facts(conn, ids=[r["id"] for r in linked], layers=db.LAYERS, statuses=("current",)) if linked else []
    facts = _facts(conn, owner_id, rows)
    current = [f for f in facts if f["status"] in ("current", "disputed")]
    return {
        "page": {"id": entity["id"], "kind": entity["kind"], "label": page_label(entity["kind"], entity["label"], entity["id"]),
                 "default_visibility": entity["default_visibility"],
                 "defaults": [{"value": v, "label": db_label(v, entity["kind"])} for v in _defaults(entity["kind"])],
                 "merge": _merge_choices(conn, entity)},
        "layers": {layer: [f for f in current if f["layer"] == layer] for layer in LAYER_ORDER},
        "past": [f for f in facts if f["status"] == "past"],
        "replaced": [f for f in facts if f["status"] == "replaced"],
        "linked": _facts(conn, owner_id, linked_rows),
    }


def _live_page(conn: sqlite3.Connection, entity_id: int) -> dict[str, Any]:
    """The page `entity_id` is now: itself, or the page it was merged into."""
    entity = db.entity_row(conn, entity_id)
    seen: set[int] = set()
    while entity is not None and entity["merged_into_id"] is not None and entity["id"] not in seen:
        seen.add(entity["id"])
        entity = db.entity_row(conn, entity["merged_into_id"])
    if entity is None or entity["merged_into_id"] is not None:
        raise engine.Refused("no_such_page")
    return entity


# ---- Merge with… (owner decision B) ------------------------------------------------------------------------------


def _name(label: str) -> str:
    """A page's name as a merge compares it: no accents, case, "the", or punctuation ("The harbour cafe" is
    "Harbour Café"). Letters of every script count."""
    plain = "".join(c for c in unicodedata.normalize("NFKD", label) if not unicodedata.combining(c)).casefold()
    words = re.sub(r"[\W_]+", " ", plain).split()
    return " ".join(words[1:] if words[:1] == ["the"] and len(words) > 1 else words)


def _twins(a: str, b: str) -> bool:
    """Two names that look like one thing: the same once tidied, or near enough when both are long and carry the same
    numbers ("Room 10" and "Room 11", or "Sam" and "Sami", are not twins)."""
    if not a or not b:
        return False
    if a == b:
        return True
    return (min(len(a), len(b)) >= 6 and re.findall(r"\d+", a) == re.findall(r"\d+", b)
            and SequenceMatcher(None, a, b).ratio() >= 0.85)


def merge_refusal(keep: dict[str, Any], other: dict[str, Any]) -> str | None:
    """Why `other` and `keep` can't be one page, or None. You and each group have one page, and two Telegram accounts
    are two people."""
    if keep["id"] == other["id"]:
        return "same_page"
    if keep["kind"] != other["kind"]:
        return "different_kinds"
    if keep["kind"] in ("owner", "group"):
        return "not_mergeable"
    if keep["telegram_user_id"] is not None and other["telegram_user_id"] is not None:
        return "two_accounts"
    return None


def _merge_choices(conn: sqlite3.Connection, entity: dict[str, Any]) -> dict[str, Any]:
    """The pages this one can take in, by name, and the near-twins among them, suggested first."""
    if entity["kind"] in ("owner", "group"):
        return {"pages": [], "suggested": []}
    rows = [db.entity_row(conn, r[0]) for r in conn.execute(
        "SELECT id FROM memory_entities WHERE kind = ? AND merged_into_id IS NULL AND id != ? ORDER BY label COLLATE NOCASE",
        (entity["kind"], entity["id"]),
    )]
    pages = [r for r in rows if r is not None and merge_refusal(entity, r) is None]
    mine = _name(entity["label"])
    twins = [r for r in pages if _twins(mine, _name(r["label"]))]
    # `stays`: that page, not this one, is what is left (it is tied to a Telegram account; see `merge_pages`)
    out = lambda rs: [{"id": r["id"], "label": r["label"], "stays": r["telegram_user_id"] is not None}  # noqa: E731
                      for r in rs]
    return {"pages": out(pages), "suggested": out(twins)}


def merge_pages(conn: sqlite3.Connection, owner_id: int, keep_id: int, other_id: int) -> tuple[int, int]:
    """Merge with…: every fact on `other_id` moves to `keep_id` with its History and exactly who could see it, as
    one owner unit Recent changes can undo. A person's page tied to their Telegram account is always the one that
    stays, so writers and who's-in-the-chat still find it. Returns the unit and the page that stays."""
    keep, other = db.entity_row(conn, _page_id(keep_id)), db.entity_row(conn, _page_id(other_id))
    if keep is None or other is None or keep["merged_into_id"] is not None or other["merged_into_id"] is not None:
        raise engine.Refused("no_such_page")
    if (why := merge_refusal(keep, other)) is not None:
        raise engine.Refused(why)
    if other["telegram_user_id"] is not None:
        keep, other = other, keep
    unit = engine.open_unit(conn, "owner", f"Merged {other['label']} into {keep['label']}")
    unit.merge_page(other["id"], keep["id"], reason="You merged two pages about one thing")
    return unit.id, keep["id"]


def add_fact(conn: sqlite3.Connection, owner_id: int, entity_id: int, text: str, layer: str, config: Any = None) -> int:
    """Add a fact: your own words on a page, confirmed. In Always in mind, Dom asks before moving it down."""
    entity = db.entity_row(conn, _page_id(entity_id))
    if entity is None or entity["merged_into_id"] is not None:
        raise engine.Refused("no_such_page")
    if layer not in ("hot", "warm"):
        raise engine.Refused("bad_layer")
    unit = engine.open_unit(conn, "owner", "Added a fact")
    fact_id = unit.add(entity["id"], text, voice="said", source_kind="owner", layer=layer, confirmed=True,
                       policy="ask" if layer == "hot" else "auto", reason="You added it here")
    if unit.seq == 0:  # the page already says exactly this
        raise engine.Refused("already_there")
    _screen_widened(conn, owner_id, db.facts(conn, ids=[fact_id], layers=db.LAYERS, statuses=db.STATUSES), config)
    return unit.id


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


def _version(fact: dict[str, Any], owner_id: int) -> str:
    # Include inherited audience and page identity, but ignore reads and usage counters.
    fields = {k: v for k, v in fact.items() if k not in ("last_used_at", "use_count", "heard_at")}
    fields["audience"] = db.audience(fact, str(owner_id))
    return hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()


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
         "undone": e[6] is not None, "event": e[7], "inverse": e[5] == "undo"}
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
    required = vis.presence(fact["audience"], full["entity_kind"], full["about_entity_id"])
    audiences = [
        {"value": value, "label": _audience_label(value, names), "wider": vis.wider(
            floor, value, required=required, resulting=vis.presence(value, full["entity_kind"], full["about_entity_id"]),
        )}
        for value in dict.fromkeys(choices)
    ]
    preview = engine.forget_preview(conn, fact_id)
    pages = [{"id": r[0], "label": page_label(r[1], r[2], r[0])} for r in conn.execute(
        "SELECT id, kind, label FROM memory_entities WHERE merged_into_id IS NULL "
        "ORDER BY kind != 'owner', label COLLATE NOCASE")]  # You first, then by name: a long list stays findable
    return {
        "version": _version(full, owner_id), "fact": fact, "sources": sources, "history": history, "audiences": audiences, "pages": pages,
        "forget": {"history": preview.history, "pages": list(preview.pages), "messages": preview.messages},
    }


# ---- the owner's own changes ------------------------------------------------------------------------------------


def act(conn: sqlite3.Connection, owner_id: int, fact_id: int, action: str, value: Any,
        config: Any = None, version: str | None = None) -> int:
    """One owner change to a fact, as its own unit. Widening who may see it passes the secret screen first."""
    fact = db.fact_row(conn, fact_id)
    if fact is None:
        raise engine.Refused("no_such_fact")
    original = db.facts(conn, ids=[fact_id], statuses=db.STATUSES)[0]
    if version is not None and version != _version(original, owner_id):
        raise engine.Refused("stale_fact")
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
        if value != fact["layer"] and fact["demote_policy"] == "auto":  # where the owner put it, it stays
            unit.set_policy(fact_id, "ask", reason="You put it in mind; Dom asks before moving it" if value == "hot"
                            else "You chose where it sits; Dom won't move it up on his own")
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
        changed = db.facts(conn, ids=[fact_id], statuses=db.STATUSES)
        _screen_widened(conn, owner_id, changed, config, [original])
        if action == "move":
            old = db.audience(original, str(owner_id))
            new = db.audience(changed[0], str(owner_id))
            # Anywhere on a person page depends on that person's presence. A
            # different page cannot express that limit, so keep it private.
            required = vis.presence(old, original["entity_kind"], fact["about_entity_id"])
            resulting = vis.presence(new, changed[0]["entity_kind"], value)
            if vis.wider(old, new, required=required, resulting=resulting):
                pinned = vis.OWNER_DM if required is not None else old
                unit.set_visibility(fact_id, pinned, reason="Kept within the previous audience after moving")
    engine.drop_if_empty(unit)
    return unit.id


def _page_id(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 < value < 2**63:
        raise engine.Refused("no_such_page")
    return value


def _screen_widened(conn: sqlite3.Connection, owner_id: int, facts: list[dict[str, Any]], config: Any,
                    previous: list[dict[str, Any]] | None = None) -> None:
    """Refuse (rolling the whole change back) if any of `facts` now reaches past where it was said and looks like a
    password, PIN, code or key. Every widening goes through here: a fact's own setting, a page's default, a move onto
    a wider page, and a reworded fact that is already wider."""
    required = {f["id"]: vis.presence(db.audience(f, str(owner_id)), f["entity_kind"], f["about_entity_id"])
                for f in previous or []}
    for fact in facts:
        audience = db.audience(fact, str(owner_id))
        if vis.wider(vis.ceiling(fact, str(owner_id)), audience, required=required.get(fact["id"]),
                     resulting=vis.presence(audience, fact["entity_kind"], fact["about_entity_id"])) \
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
    previous = db.facts(conn, entity_ids=[entity_id], statuses=db.STATUSES)
    unit.set_default_visibility(entity_id, value, reason="You changed the page's default")
    _screen_widened(conn, owner_id, db.facts(conn, entity_ids=[entity_id], layers=db.LAYERS, statuses=db.STATUSES),
                    config, previous)
    engine.drop_if_empty(unit)
    return unit.id


def undo(conn: sqlite3.Connection, unit_id: int, partial: bool = False, expected: list[int] | None = None,
         owner_id: int | None = None, config: Any = None) -> int:
    """Undo one change unit. An undo itself is not undone again (Recent changes offers no Undo for it either)."""
    row = conn.execute("SELECT actor FROM memory_change_units WHERE id = ?", (unit_id,)).fetchone()
    if row is not None and row[0] == "undo":
        raise engine.Refused("nothing_to_undo")
    pending = engine.undo_events(conn, unit_id)
    if expected is not None and sorted(expected) != sorted(e["id"] for e in pending):
        raise engine.UndoConflict([])
    previous = db.facts(conn, ids={e["fact_id"] for e in pending if e["fact_id"]}, statuses=db.STATUSES)
    defaults = {e["entity_id"] for e in pending if e["op"] == "set_default_visibility"}
    previous.extend(db.facts(conn, entity_ids=defaults, statuses=db.STATUSES))
    undo_id = engine.undo_unit(conn, unit_id, partial=partial)
    # Screen the actual result inside the write transaction, including facts
    # inheriting a restored page default. A refusal rolls back the whole unit.
    events = engine.undo_events(conn, undo_id)
    ids = {e["fact_id"] for e in events if e["fact_id"] is not None}
    pages = {e["entity_id"] for e in events if e["op"] == "set_default_visibility"}
    changed = db.facts(conn, ids=ids, statuses=db.STATUSES)
    changed.extend(db.facts(conn, entity_ids=pages, statuses=db.STATUSES))
    if owner_id is None:
        owner_id = int(conn.execute("SELECT telegram_user_id FROM memory_entities WHERE kind='owner'").fetchone()[0])
    _screen_widened(conn, owner_id, changed, config, previous)
    return undo_id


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
    "journal_check": "From Dom's journal", "forget_ask": "Asked to forget",
}


def _card_kind(item: Any) -> str:
    """The kind the dashboard shows: a `disputed` row whose payload asks to forget is its own kind of card."""
    asks = item["kind"] == "disputed" and (db.loads(item["payload_json"]) or {}).get("op") == "forget"
    return "forget_ask" if asks else item["kind"]


def inbox(conn: sqlite3.Connection, owner_id: int) -> dict[str, Any]:
    rows = [dict(r) for r in conn.execute(
        "SELECT * FROM memory_inbox WHERE state IN ('needs_owner', 'waiting', 'refused') ORDER BY state = 'refused', id DESC LIMIT 200",
    )]
    targets = {r["target_fact_id"] for r in rows if r["target_fact_id"]}
    facts = {f["id"]: f for f in _facts(conn, owner_id, db.facts(conn, ids=sorted(targets), layers=db.LAYERS,
                                                                  statuses=db.STATUSES))} if targets else {}
    pages = {r[0]: page_label(r[1], r[2], r[0]) for r in conn.execute(
        "SELECT id, kind, label FROM memory_entities WHERE merged_into_id IS NULL")}
    for r in rows:  # a card that suggests a page since merged suggests the page it went into
        if r["candidate_entity_id"] and r["candidate_entity_id"] not in pages:
            try:
                r["candidate_entity_id"] = _live_page(conn, r["candidate_entity_id"])["id"]
            except engine.Refused:
                r["candidate_entity_id"] = None
    items = [{
        "id": r["id"], "kind": (kind := _card_kind(r)), "kind_label": INBOX_LABELS.get(kind, kind), "state": r["state"],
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
    elif _card_kind(item) == "disputed" and action == "accept":
        if item["proposed_text"] == engine.FORGOTTEN:
            raise engine.Refused("nothing_to_file")
        payload = json.loads(item["payload_json"] or "{}")
        target = item["target_fact_id"]
        if target is None or db.fact_row(conn, target) is None:
            raise engine.Refused("no_such_fact")
        if not db.live_dispute(conn, target, payload):
            raise engine.Refused("not_open")
        if payload.get("op") == "outdated":
            unit.retire(target, reason="You agreed it's no longer true")
            fact_id = target
        else:
            old = db.fact_row(conn, target)
            fact_id = unit.add(old["about_entity_id"], item["proposed_text"], voice="said", source_kind="owner",
                               kind=old["kind"], layer=old["layer"], policy=old["demote_policy"],
                               confirmed=True, reason="You accepted the change",
                               valid_until=engine.moved_day(old["valid_until"], old["text"], item["proposed_text"]),
                               event_date=engine.moved_day(old["event_date"], old["text"], item["proposed_text"]))
            if fact_id != target:
                # add() may have reused a current row. Preserve the stronger of the two policies.
                existing = db.fact_row(conn, fact_id)["demote_policy"]
                if db.POLICIES.index(old["demote_policy"]) > db.POLICIES.index(existing):
                    unit.set_policy(fact_id, old["demote_policy"], reason="Kept your movement rule")
                unit.replace(target, fact_id, reason="You accepted the change")
        unit.inbox_resolve(item_id, "resolved", fact_id=fact_id)
    elif item["kind"] in ("unfiled", "import_fact") and action == "file":
        if item["proposed_text"] in (screen.HELD_BACK, engine.FORGOTTEN):
            raise engine.Refused("nothing_to_file")
        target_page = _live_page(conn, page_id or item["candidate_entity_id"] or db.owner_entity(conn, owner_id))["id"]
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


MAX_FEELINGS = 3  # recorded from one journal entry
FEELING_CHARS = 200


def add_reflections(
    conn: sqlite3.Connection, feelings: object, journal_file: str, journal_date: str, config: Any = None,
) -> int:
    """Record the feelings about people Dom's journal entry expressed (spec §2.2: Dom's own page only, never a fact).
    Each is `{"about": a person's or group's page name or "", "text": one first-person sentence}`; a name that matches
    no single page leaves the pointer empty. A line that looks like a secret, or one already recorded for that entry, is
    skipped. Returns how many were added."""
    added = 0
    for item in (feelings if isinstance(feelings, list) else [])[:MAX_FEELINGS]:
        if not isinstance(item, dict) or not isinstance(item.get("text"), str):
            continue
        text = " ".join(item["text"].split())[:FEELING_CHARS]
        if not text or screen.looks_secret(text, config):
            continue
        if conn.execute("SELECT 1 FROM dom_reflections WHERE journal_file = ? AND journal_date = ? AND text = ?",
                        (journal_file, journal_date, text)).fetchone():
            continue
        about = " ".join(str(item.get("about") or "").split()).casefold()
        pages = [  # compared here: SQLite's lower() only folds ASCII
            row[0] for row in conn.execute(
                "SELECT id, label FROM memory_entities WHERE kind IN ('person', 'group') AND merged_into_id IS NULL")
            if about and " ".join(str(row[1]).split()).casefold() == about
        ]
        conn.execute(
            "INSERT INTO dom_reflections (about_entity_id, text, journal_file, journal_date, created_at) "
            "VALUES (?, ?, ?, ?, ?)", (pages[0] if len(pages) == 1 else None, text, journal_file, journal_date, db.now()),
        )
        added += 1
    return added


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
