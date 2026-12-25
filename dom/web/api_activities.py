"""JSON API for Settings → Activities and Settings → Carried history (PAC spec §12, §12.1), under api_memory.PREFIX.

Every POST is in JSON_POSTS, so it needs the dashboard's auth, a same-origin Origin and a JSON body; every GET is
owner-only and sent with `no-store` (the app's security headers). Every change goes through the commit path in
dom.active_context: a loosening is held behind its note like any revealing change, a tightening applies at once.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from datetime import date, datetime, time, timedelta, timezone, tzinfo
from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from dom.active_context import control, db, history, learning, render
from dom.active_context.checks import REASONS
from dom.active_context.seeds import COVERS, MAX_FAMILIES, MAX_SPECIFICS
from dom.web.api_memory import PREFIX
from dom.web.model_settings import _input, _snapshot, save_values
from dom.web.shared import owner_app

router = APIRouter()
ACT = f"{PREFIX}/activities"
CARRIED = f"{PREFIX}/carried"
JSON_POSTS = {
    f"{ACT}/entries", f"{ACT}/levels", f"{ACT}/evidence", f"{ACT}/chats", f"{ACT}/clear", f"{ACT}/pause",
    f"{ACT}/resume", f"{ACT}/undo", f"{ACT}/canary", f"{ACT}/settings", f"{ACT}/check-model", f"{ACT}/try-again",
    f"{CARRIED}/withdraw", f"{CARRIED}/delete",
}
RARELY_USED = timedelta(days=60)
ORIGIN_WORDS = {"setup": "set at turn-on", "correction": "your words", "tap": "Too much", "card": "allowed from a card",
                "dashboard": "set here"}
EVENT_WORDS = {
    "pick": "an activity was picked", "clear_pick": "the activity was cleared", "cover": "a cover was used",
    "availability": "your availability was set", "back": "you said you were back", "directive": "a directive was set",
    "directive_clear": "a directive was cleared", "less": "a chat now hears less", "more": "a chat may hear more",
    "wrong": "you said a line was wrong", "level": "a level was changed", "undo": "a change was undone",
    "pause": "sharing was paused", "resume": "sharing was resumed", "chat_on": "a chat was turned on",
    "chat_off": "a chat was turned off", "card_allow": "you allowed a chat to hear more",
    "card_notnow": "you said Not now to a card", "draft": "a new activity was drafted",
    "draft_approve": "you approved a new activity", "draft_reject": "you rejected a new activity",
    "draft_refused": "a draft was refused", "draft_duplicate": "a draft matched an activity on the list",
    "entry_edit": "an activity's wording changed", "entry_add": "you added an activity",
    "entry_merge": "two activities were merged", "entry_archive": "an activity was archived",
    "entry_reparent": "an activity moved family", "entry_restore": "an activity was restored",
    "entry_delete": "an activity was deleted", "withdraw": "you withdrew what chats heard", "clear": "a line was cleared",
    "canary": "the checks ran", "degraded": "sharing was reduced", "dropped": "a job was dropped",
    "note_dropped": "a change couldn't reach you", "history_delete": "history was deleted",
    "setup": "a level was set at turn-on", "mode": "the sharing mode changed", "clear_slot": "a line was cleared",
    "undo_pick": "an activity was undone", "undo_slot": "a line was undone", "undo_level": "a level was undone",
    "pause_pick": "the activity was cleared by Pause", "pause_slot": "a line was cleared by Pause",
    "draft_skipped": "a draft was skipped (limits)",
}


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class EntryOp(Strict):
    op: Literal["add", "edit", "approve", "reject", "merge", "archive", "restore", "delete", "reparent", "reset"]
    id: int | None = Field(default=None, gt=0, lt=2**63)
    rev: int = Field(default=0, ge=0)
    family: str | None = Field(default=None, max_length=40)
    predicate: str | None = Field(default=None, max_length=80)
    slot: Literal["part", "until"] | None = None
    into: int | None = Field(default=None, gt=0, lt=2**63)
    request_id: str = Field(default="", max_length=64)


class LevelEdit(Strict):
    subject: str = Field(max_length=60, pattern=r"^(f:[a-z_0-9]{1,40}|e:\d{1,18})$")
    audience: str = Field(max_length=40, pattern=r"^(groups|friends|chat:-?\d{1,18})$")
    level: Literal["general", "nothing", "specific"] | None
    event_id: int | None = Field(default=None, ge=0)


class PairSnapshot(Strict):
    """What the page showed for a pair: its entry's rev, the chat's family and entry rows and its pac_on (§4.3)."""
    rev: int | None
    family_event: int | None
    entry_event: int | None
    on: bool


class EvidenceOp(Strict):
    op: Literal["allow", "notnow", "unretire", "forget"]
    entry_id: int = Field(gt=0, lt=2**63)
    chat_id: int
    proposal_id: str | int | None = None  # the card's public id (a plain number from a tab opened before v0.9.2)
    snapshot: PairSnapshot | None = None  # Allow without a card compares it, and is refused when the pair moved


class ChatToggle(Strict):
    chat_id: int
    on: bool
    setup: dict[str, Literal["general", "nothing"]] = Field(default_factory=dict, max_length=12)


class ClearLine(Strict):
    position: Literal["activity", "availability", "directive:media", "directive:pace", "directive:tone"]


class UndoEvent(Strict):
    event_id: int = Field(gt=0, lt=2**63)


class Empty(Strict):
    pass


class Settings(Strict):
    revision: str = Field(max_length=128)
    mode: Literal["off", "shadow", "on"]
    covers: bool
    hold_seconds: int = Field(ge=30, le=45)
    notify: Literal["silent", "sound"]


class CheckModel(Strict):
    model: str = Field(min_length=3, max_length=120)
    revision: str = Field(max_length=128)


class Withdraw(Strict):
    heard_ids: list[int] = Field(default_factory=list, max_length=50)
    history_id: int | None = Field(default=None, gt=0, lt=2**63)
    event_id: int | None = Field(default=None, ge=0)


class Delete(Strict):
    history_ids: list[int] = Field(default_factory=list, max_length=200)
    older_than_days: Literal[30, 90, 365] | None = None
    all: bool = False


def _env(app) -> dict:
    return app.active_context.notes.env()


def _now(app) -> datetime:
    return app.active_context.now()


# ---- the page models -----------------------------------------------------------------------------------------------

def _page(conn: sqlite3.Connection, ac, now: datetime) -> dict:
    tz = ac.tz
    st = db.state(conn)
    owner = ac.owner_id
    pick = db.live_pick(conn, now)
    pick_view = None
    if pick is not None:
        chosen = db.entry(conn, pick["entry_id"]) if pick["entry_id"] else None
        source = json.loads(pick["source_msg_ids"] or "{}").get("ids", [])
        pick_view = {
            "entry_id": pick["entry_id"], "cover": pick["cover"], "until": pick["until"],
            "sentence": render.activity_sentence(
                {"cover": pick["cover"]} if pick["cover"] else {"predicate": chosen["predicate"], "slot": chosen["slot"]},
                now, tz) if (pick["cover"] or chosen) else "",
            "family": chosen["family"] if chosen else None, "event_id": pick["event_id"],
            "source_msg": source[-1] if source else None,
            "source_at": f"{db.parse(pick['changed_at']).astimezone(tz):%H:%M}" if pick["changed_at"] else "",
        }
    typed = []
    if (slot := db.live_slot(conn, "availability", now)) is not None:
        value = json.loads(slot["value_json"])
        typed.append({"position": "availability", "sentence": render.availability_sentence(
            {"pos": "availability", **value}, now, tz), "until": slot["until"], "event_id": slot["event_id"]})
    directives = []
    for row in conn.execute("SELECT * FROM pac_slots WHERE slot LIKE 'directive:%' AND value_json IS NOT NULL"):
        until = db.parse(row["until"])
        if until is None or until <= now:
            continue
        kind = row["slot"].partition(":")[2]
        value = json.loads(row["value_json"]).get("value")
        off = []
        if row["target"].startswith("chat:"):
            chat = conn.execute("SELECT title, pac_on FROM chats WHERE chat_id = ?", (row["target"][5:],)).fetchone()
            if chat and not chat["pac_on"]:
                off.append(chat["title"] or row["target"][5:])
        directives.append({"kind": kind, "value": value, "target": row["target"], "until": row["until"],
                           "sentence": render.directive_line(kind, value), "skipped": off, "event_id": row["event_id"]})
    chats = []
    for row in conn.execute(
        "SELECT chat_id, title, pac_on, pac_on_at, pac_members FROM chats WHERE authorization_status = 'approved' "
        "ORDER BY title COLLATE NOCASE",
    ):
        if owner is not None and str(row["chat_id"]) == str(owner):
            continue
        cid = int(row["chat_id"])
        own = conn.execute("SELECT COUNT(*) FROM pac_levels WHERE audience = ?", (f"chat:{cid}",)).fetchone()[0]
        view = db.view_row(conn, cid)
        hears = []
        for pos in db.POSITIONS:
            pending = view["pending"].get(pos)
            line = db.effective(view, now).get(pos)
            if line:
                hears.append({"position": pos, "text": render.short(line, now, tz), "pending": False})
            if pending and (db.parse(pending.get("visible_at")) is None or db.parse(pending["visible_at"]) > now):
                hears.append({"position": pos, "text": render.short(pending["value"], now, tz), "pending": True,
                              "visible_at": pending.get("visible_at"),
                              "event_id": (pending.get("events") or [None])[-1]})
        chats.append({
            "chat_id": cid, "title": row["title"] or str(cid), "class": db.chat_class(cid), "on": bool(row["pac_on"]),
            "on_at": row["pac_on_at"], "own_levels": own, "members": row["pac_members"], "hears": hears,
        })
    families = []
    for general in db.families(conn):
        entries = []
        for entry in db.specifics(conn, general["family"]):
            last = db.parse(entry["last_used_at"])
            entries.append({
                "id": entry["id"], "predicate": entry["predicate"], "rev": entry["rev"], "origin": entry["origin"],
                "sentence": render.activity_sentence(entry, now, tz), "uses": entry["uses"],
                "last_used": entry["last_used_at"], "rarely_used": last is None or now - last > RARELY_USED,
                "slot": entry["slot"],
            })
        families.append({
            "family": general["family"], "general": {
                "id": general["id"], "predicate": general["predicate"], "rev": general["rev"], "slot": general["slot"],
                "sentence": render.activity_sentence(general, now, tz),
            },
            "lifetime_minutes": db.lifetime_minutes(conn, general["family"]), "entries": entries,
            "count": len(entries), "max": MAX_SPECIFICS,
        })
    columns = ["groups", "friends"] + sorted({row[0] for row in conn.execute(
        "SELECT DISTINCT audience FROM pac_levels WHERE audience LIKE 'chat:%'")})
    titles = {f"chat:{c['chat_id']}": c["title"] for c in chats}
    levels = []
    for fam in families:
        cells = {}
        for col in columns:
            row = db.level_row(conn, f"f:{fam['family']}", col)
            cells[col] = {"level": row["level"] if row else None, "origin": ORIGIN_WORDS.get(row["origin"]) if row else None,
                          "event_id": row["event_id"] if row else None}
        entry_rows = []
        for entry in fam["entries"]:
            ecells = {}
            for col in columns:
                row = db.level_row(conn, f"e:{entry['id']}", col)
                ecells[col] = {"level": row["level"] if row else None,
                               "origin": ORIGIN_WORDS.get(row["origin"]) if row else None,
                               "event_id": row["event_id"] if row else None}
            entry_rows.append({"id": entry["id"], "predicate": entry["predicate"], "cells": ecells})
        levels.append({"family": fam["family"], "general": fam["general"]["predicate"], "cells": cells,
                       "entries": entry_rows})
    noticed = []
    for row in conn.execute(
        "SELECT e.entry_id, e.chat_id, e.days, (SELECT public_id FROM proposals WHERE id = e.proposal_id), s.snoozed_until, s.retired, p.predicate, c.title "
        "FROM pac_evidence e LEFT JOIN pac_card_state s ON s.entry_id = e.entry_id AND s.chat_id = e.chat_id "
        "LEFT JOIN pac_entries p ON p.id = e.entry_id LEFT JOIN chats c ON c.chat_id = CAST(e.chat_id AS TEXT) "
        "UNION SELECT s.entry_id, s.chat_id, '[]', NULL, s.snoozed_until, s.retired, p.predicate, c.title "
        "FROM pac_card_state s LEFT JOIN pac_entries p ON p.id = s.entry_id "
        "LEFT JOIN chats c ON c.chat_id = CAST(s.chat_id AS TEXT) WHERE NOT EXISTS "
        "(SELECT 1 FROM pac_evidence e WHERE e.entry_id = s.entry_id AND e.chat_id = s.chat_id)",
    ):
        noticed.append({"entry_id": row[0], "chat_id": row[1], "days": json.loads(row[2] or "[]"), "proposal_id": row[3],
                        "snoozed_until": row[4], "retired": bool(row[5]), "predicate": row[6], "title": row[7] or str(row[1]),
                        "snapshot": learning.snapshot(conn, row[0], row[1])})
    covers = []
    for code, predicate in COVERS.items():
        last = conn.execute("SELECT MAX(at) FROM pac_events WHERE action = 'cover' AND stage = ?", (code,)).fetchone()[0]
        covers.append({"code": code, "sentence": f"The owner {predicate}.", "last_used": last})
    archive = [{"id": r["id"], "predicate": r["predicate"], "status": r["status"], "family": r["family"],
                "at": r["decided_at"] or r["created_at"], "rev": r["rev"]}
               for r in conn.execute("SELECT * FROM pac_entries WHERE status IN ('rejected', 'expired', 'archived') "
                                     "ORDER BY COALESCE(decided_at, created_at) DESC LIMIT 100")]
    waiting = {"drafts": [], "cards": []}
    for row in conn.execute("SELECT * FROM proposals WHERE status = 'pending' AND kind IN ('activity_draft', 'activity_level') "
                            "ORDER BY id"):
        body = json.loads(row["body_json"])
        if row["kind"] == "activity_draft":
            entry = db.entry(conn, body.get("entry_id"))
            if entry is None:
                continue
            waiting["drafts"].append({"proposal_id": row["public_id"], "entry_id": entry["id"], "rev": entry["rev"],
                                      "predicate": entry["predicate"], "family": entry["family"],
                                      "new_family": bool(body.get("new_family")), "created": row["created_at"]})
        else:
            chat = conn.execute("SELECT title FROM chats WHERE chat_id = ?", (str(body["chat_id"]),)).fetchone()
            entry = db.entry(conn, body.get("entry_id")) or {}
            general = db.general_of(conn, entry.get("family", "")) or {}
            waiting["cards"].append({"proposal_id": row["public_id"], "entry_id": body["entry_id"], "chat_id": body["chat_id"],
                                     "title": chat["title"] if chat else str(body["chat_id"]),
                                     "predicate": body.get("predicate"), "now_hears": general.get("predicate")})
    events = []
    for row in conn.execute("SELECT * FROM pac_events WHERE at >= ? ORDER BY at DESC, id DESC LIMIT 100",
                            (db.iso(now - timedelta(days=30)),)):
        words = EVENT_WORDS.get(row["action"], row["action"].replace("_", " "))
        if row["action"] == "draft_refused" and row["stage"] in REASONS:
            words += f": {REASONS[row['stage']]} ({row['stage']})"
        events.append({"id": row["id"], "at": row["at"], "words": words, "action": row["action"]})
    counts = st["notices"].get("counts", {})
    shadow = {}
    for action in ("pick", "draft", "draft_approve", "draft_reject", "draft_refused", "card_allow", "card_notnow",
                   "less", "wrong", "canary"):
        shadow[action] = conn.execute("SELECT COUNT(*) FROM pac_events WHERE action = ? AND at >= ?",
                                      (action, db.iso(now - timedelta(days=30)))).fetchone()[0]
    return {
        "state": {"paused": bool(st["paused"]), "degraded": bool(st["degraded"]), "degraded_reason": st["degraded_reason"],
                  "canary": st["notices"].get("canary"), "dropped": st["notices"].get("dropped")},
        "now": {"pick": pick_view, "typed": typed, "directives": directives},
        "waiting": waiting, "chats": chats, "families": families,
        "levels": {"columns": [{"key": c, "title": "Groups" if c == "groups" else "Friends" if c == "friends"
                                else titles.get(c, c)} for c in columns], "rows": levels},
        "noticed": noticed, "covers": covers, "archive": archive, "history": events,
        "health": {"counts": {k: v for k, v in counts.items() if k != "day"}, "caps": {"read": 300, "observe": 60, "draft": 3},
                   "shadow": shadow},
        "limits": {"families": MAX_FAMILIES, "specifics": MAX_SPECIFICS},
        "has_history": conn.execute("SELECT 1 FROM pac_history LIMIT 1").fetchone() is not None,
        "tz": str(tz),
    }


async def _view(app) -> dict:
    ac = app.active_context
    now = _now(app)
    page = await app.store.pac_read(_page, ac, now)
    try:
        revision = (await asyncio.to_thread(_snapshot, app.config.home)).revision
    except HTTPException:
        revision = None  # config.toml can't be read: the page shows, and a settings save says why it can't
    cfg = app.config.active_context
    page["settings"] = {
        "revision": revision, "mode": cfg.mode, "covers": cfg.covers, "hold_seconds": cfg.hold_seconds,
        "notify": cfg.notify, "jev_model": cfg.jev_model, "leak_guard_on": ac.leak_guard_on(),
    }
    page["summary"] = await ac.notes.summary_lines(would=cfg.mode != "on")
    return page


@router.get(ACT)
async def read_activities(request: Request) -> dict:
    return await _view(owner_app(request))


@router.get(ACT + "/view")
async def read_chat_view(request: Request, chat_id: int) -> dict:
    app = owner_app(request)
    if not await app.store.is_chat_approved(chat_id) or chat_id == app.owner_id:
        raise HTTPException(404, "Not an approved chat")
    ac = app.active_context
    view = await ac.view_for(chat_id)
    would = await ac.view_for(chat_id, would=True)
    return {"hears": list(view.sentences) + list(view.directives), "would": list(would.sentences) + list(would.directives)}


def _result(ok: bool, message: str, status: int = 409) -> None:
    if not ok:
        raise HTTPException(status, message)


async def _commit(app, fn, *args, **kwargs) -> control.Result:
    try:
        result = await app.store.pac_tx(fn, *args, **kwargs)
    except db.Refused as refused:
        raise HTTPException(409, refused.message) from None
    if result.ok and result.ctx is not None:
        from dom.active_context.plan import Applied

        await app.active_context.after_commit(Applied(events=result.events, lines=result.lines, ctx=result.ctx))
    return result


@router.post(ACT + "/entries")
async def entries(request: Request) -> dict:
    app = owner_app(request)
    edit = await _input(request, EntryOp)
    drafts = app.active_context.drafts
    if edit.op == "reset":
        await drafts.reset_list()
        return {"ok": True, "message": "Seeds restored", **await _view(app)}
    if edit.op == "add":
        if not edit.family or not edit.predicate:
            raise HTTPException(422, "A family and a sentence are needed")
        ok, message = await drafts.add(edit.family, edit.predicate, edit.slot)
        _result(ok, message, 422)
    elif edit.id is None:
        raise HTTPException(422, "Which entry?")
    elif edit.op == "edit":
        ok, message = await drafts.edit(edit.id, edit.rev, edit.predicate or "", via="dashboard")
        _result(ok, message, 409 if "changed" in message else 422)
    elif edit.op in ("approve", "reject"):
        message = await drafts.decide(edit.id, edit.rev, edit.op, via="dashboard")
        _result(message in ("Approved", "Rejected"), message)
    else:
        ok, message = await drafts.hygiene(edit.op, edit.id, edit.rev, into=edit.into, family=edit.family)
        _result(ok, message)
    return {"ok": True, "message": message, **await _view(app)}


@router.post(ACT + "/levels")
async def levels(request: Request) -> dict:
    app = owner_app(request)
    edit = await _input(request, LevelEdit)
    kind = edit.subject[0]
    if edit.level is not None and edit.level not in ({"f": ("general", "nothing"), "e": ("specific", "general")}[kind]):
        raise HTTPException(422, "That level doesn't fit")
    result = await _commit(app, control.set_level, edit.subject, edit.audience, edit.level, "dashboard", _now(app),
                           _env(app), expect_event=edit.event_id)
    return {"ok": True, "message": result.message, **await _view(app)}


@router.post(ACT + "/evidence")
async def evidence(request: Request) -> dict:
    app = owner_app(request)
    edit = await _input(request, EvidenceOp)
    cards = app.active_context.learning
    if edit.op in ("allow", "notnow") and edit.proposal_id is not None:
        key = await app.store.resolve("p", edit.proposal_id)
        if key is None:
            raise HTTPException(409, "This card is out of date. Reload the page.")
        message = await cards.decide(key, edit.op, via="dashboard")
        _result(message in ("Allowed", "Not now", "Won't ask again"), message)
    elif edit.op == "allow":
        if edit.snapshot is None:
            raise HTTPException(422, "Reload the page and try again")
        result = await _commit(app, learning.allow_now, edit.entry_id, edit.chat_id, edit.snapshot.model_dump(),
                               "dashboard", _now(app), _env(app))
        message = result.message
    elif edit.op == "notnow":
        message = await app.store.pac_tx(control.snooze, edit.entry_id, edit.chat_id, _now(app))
    else:
        message = await cards.forget(edit.entry_id, edit.chat_id, edit.op)
    return {"ok": True, "message": message, **await _view(app)}


@router.post(ACT + "/chats")
async def chats(request: Request) -> dict:
    app = owner_app(request)
    edit = await _input(request, ChatToggle)
    chat_id = int(await app.store.resolve_chat_id(edit.chat_id))  # a group that became a supergroup: the supergroup
    if edit.on:
        members = await app.active_context.notes._member_count(chat_id)
        setup = {key: value for key, value in edit.setup.items() if key.startswith("f:")}
        result = await _commit(app, control.chat_on, chat_id, members, "dashboard", _now(app), _env(app), setup)
    else:
        result = await _commit(app, control.chat_off, chat_id, "dashboard", _now(app), _env(app))
    _result(result.ok, result.message)
    return {"ok": True, "message": result.message, **await _view(app)}


@router.post(ACT + "/clear")
async def clear(request: Request) -> dict:
    app = owner_app(request)
    edit = await _input(request, ClearLine)
    result = await _commit(app, control.clear, edit.position, "dashboard", _now(app), _env(app))
    return {"ok": True, "message": result.message, **await _view(app)}


@router.post(ACT + "/pause")
async def pause(request: Request) -> dict:
    app = owner_app(request)
    await _input(request, Empty)
    result = await _commit(app, control.pause, "dashboard", _now(app), _env(app))
    return {"ok": True, "message": result.message, **await _view(app)}


@router.post(ACT + "/resume")
async def resume(request: Request) -> dict:
    app = owner_app(request)
    await _input(request, Empty)
    result = await _commit(app, control.resume, "dashboard", _now(app), _env(app))
    _result(result.ok, result.message)
    return {"ok": True, "message": result.message, **await _view(app)}


@router.post(ACT + "/undo")
async def undo(request: Request) -> dict:
    app = owner_app(request)
    edit = await _input(request, UndoEvent)
    result = await _commit(app, control.undo, edit.event_id, "dashboard", _now(app), _env(app))
    if not result.ok:
        raise HTTPException(409, result.message)
    return {"ok": True, "message": result.message, **await _view(app)}


@router.post(ACT + "/canary")
async def canary(request: Request) -> dict:
    app = owner_app(request)
    await _input(request, Empty)
    clean = await app.active_context.canary.run(reason="retry")
    return {"ok": clean, "message": "Checks passed" if clean else "Checks didn't pass", **await _view(app)}


@router.post(ACT + "/try-again")
async def try_again(request: Request) -> dict:
    """A change whose note never arrived: re-applying it is a new change, with a new note and hold (§7.2)."""
    app = owner_app(request)
    await _input(request, Empty)

    def apply(conn: sqlite3.Connection, now: datetime, env: dict) -> control.Result:
        st = db.state(conn)
        dropped = st["notices"].pop("dropped", None)
        if not dropped:
            return control.Result(False, "Nothing to try again")
        result = control.try_again(conn, list(dropped.get("redo") or []), "dashboard", now, env)
        db.set_notices(conn, st["notices"])  # tried once: a part that changed since stays as it is now
        return result

    result = await _commit(app, apply, _now(app), _env(app))
    _result(result.ok, result.message)
    return {"ok": True, "message": result.message, **await _view(app)}


@router.post(ACT + "/settings")
async def settings(request: Request) -> dict:
    """The "What other chats may know" group of the Settings page. `on` needs the leak guard (§6.4, §10)."""
    app = owner_app(request)
    edit = await _input(request, Settings)
    if edit.mode == "on" and not app.active_context.leak_guard_on():
        raise HTTPException(409, "Turn the leak guard on first: on needs it to check Dom's replies")
    before = app.config.active_context.mode
    await save_values(
        app, edit.revision,
        {("active_context", "mode"): edit.mode, ("active_context", "covers"): edit.covers,
         ("active_context", "hold_seconds"): edit.hold_seconds, ("active_context", "notify"): edit.notify},
        lambda config: {"active_context": config.active_context},
        "Could not save activity sharing. Check config.toml and its permissions.",
    )
    await _mode_changed(app, before)
    return {"ok": True, "message": "Saved", **await _view(app)}


async def _mode_changed(app, before: str) -> None:
    """Going live recomputes every turned-on chat's view as pending behind one note; leaving `on` empties them."""
    after = app.config.active_context.mode
    if after == before:
        return
    ac = app.active_context
    now = _now(app)

    def apply(conn: sqlite3.Connection) -> db.Ctx:
        db.ensure_seeds(conn, now)
        ctx = db.Ctx(now, end="stopped", event_id=db.event(conn, "mode", now, stage=after))
        db.recompute(conn, ctx, mode=ac.effective_mode(), owner_id=ac.owner_id, covers_on=ac.cfg.covers)
        return ctx

    ctx = await app.store.pac_tx(apply)
    from dom.active_context.plan import Applied

    await ac.after_commit(Applied(events=[], lines=["Going live"] if after == "on" else [], ctx=ctx))
    if after != "off" and before == "off":
        ac._spawn(ac.canary.run(reason="mode"))


@router.post(ACT + "/check-model")
async def check_model(request: Request) -> dict:
    """Settings → Check a new model: run the canary against a candidate and save it only on a clean run (§5.5)."""
    app = owner_app(request)
    edit = await _input(request, CheckModel)
    if edit.model.startswith("~") or "latest" in edit.model:
        raise HTTPException(422, "Name a dated Jev build, not a floating alias")
    clean, missed = await app.active_context.canary.try_model(edit.model)
    if not clean:
        return {"ok": False, "message": f"Not saved: {len(missed)} checks missed", "missed": missed, **await _view(app)}
    await save_values(
        app, edit.revision, {("active_context", "jev_model"): edit.model},
        lambda config: {"active_context": config.active_context},
        "Could not save the model. Check config.toml and its permissions.",
    )
    return {"ok": True, "message": "Saved", **await _view(app)}


# ---- Carried history (§12.1) -----------------------------------------------------------------------------------------

def _gates(conn: sqlite3.Connection) -> list[dict]:
    """Intervals a live gate (mode, the leak guard, screen degradation) may have hidden a view without a commit."""
    rows = conn.execute("SELECT at, action, stage FROM pac_events WHERE action IN ('degraded', 'canary', 'mode', 'pause', "
                        "'resume') ORDER BY id").fetchall()
    gates, start = [], None
    for row in rows:
        closing = (row["action"] == "canary" and row["stage"] == "pass") or (row["action"] == "mode" and row["stage"] == "on")
        if not closing and row["action"] in ("degraded", "mode") and start is None:
            start = row["at"]
        elif closing and start is not None:
            gates.append({"from": start, "until": row["at"]})
            start = None
    if start is not None:
        gates.append({"from": start, "until": None})
    return gates


def _carried_bound(value: str, tz: tzinfo, *, end: bool) -> datetime | None:
    """Use the owner's calendar for plain dates and keep ISO timestamps as instants."""
    if len(value) != 10 or value[4] != "-" or value[7] != "-":
        return db.parse(value)
    try:
        day = date.fromisoformat(value)
    except ValueError:
        return None
    next_day = end and day < date.max
    local = datetime.combine(day + timedelta(days=1) if next_day else day,
                             time.max if end and not next_day else time.min, tz)
    try:
        bound = local.astimezone(timezone.utc)
    except OverflowError:
        # An extreme calendar date can cross Python's representable range when converted to UTC.
        return (datetime.min if day == date.min else datetime.max).replace(tzinfo=timezone.utc)
    # Use the last instant before the next local day, including on 23- or 25-hour days.
    return bound - timedelta(microseconds=1) if next_day else bound


@router.get(CARRIED)
async def read_carried(
    request: Request, chat_id: str = "", ended: Literal["any", "live", "ended", "withdrawn"] = "any",
    start: str = "", end: str = "", cursor: int | None = None,
) -> dict:
    app = owner_app(request)
    ac = app.active_context
    now = _now(app)
    begin = _carried_bound(start, ac.tz, end=False)
    stop = _carried_bound(end, ac.tz, end=True)
    chat = chat_id[:24] or None

    def read(conn: sqlite3.Connection) -> dict:
        rows = history.statuses(conn, now, chat=chat, ended=ended, days=None, start=begin, end=stop, cursor=cursor,
                                limit=20)
        chats = [{"chat_id": int(r["chat_id"]), "title": r["title"] or str(r["chat_id"])} for r in conn.execute(
            "SELECT DISTINCT h.chat_id, c.title FROM pac_heard h LEFT JOIN chats c ON c.chat_id = CAST(h.chat_id AS TEXT)")]
        return {"statuses": history.as_json(rows, ac.tz, _gates(conn)), "chats": chats,
                "next": rows[-1]["id"] if len(rows) == 20 else None}

    data = await app.store.pac_read(read)
    return {**data, "mode": app.config.active_context.mode, "tz": app.config.timezone}


@router.post(CARRIED + "/withdraw")
async def carried_withdraw(request: Request) -> dict:
    app = owner_app(request)
    edit = await _input(request, Withdraw)
    ids = list(edit.heard_ids)
    if edit.history_id is not None:
        ids += await app.store.pac_read(lambda c: [r[0] for r in c.execute(
            "SELECT id FROM pac_heard WHERE history_id = ?", (edit.history_id,))])
    if not ids:
        raise HTTPException(404, "Nothing to withdraw")
    result = await _commit(app, control.withdraw, ids, "dashboard", _now(app), _env(app),
                           expect_event=edit.event_id if len(ids) == 1 else None)
    if not result.ok and "changed" in result.message:
        raise HTTPException(409, result.message)
    return {"ok": True, "message": result.message}


@router.post(CARRIED + "/delete")
async def carried_delete(request: Request) -> dict:
    app = owner_app(request)
    edit = await _input(request, Delete)
    if not (edit.history_ids or edit.older_than_days or edit.all):
        raise HTTPException(422, "Nothing to delete")
    count = await app.store.pac_tx(lambda c: history.delete(
        c, _now(app), history_ids=edit.history_ids or None, older_than_days=edit.older_than_days, everything=edit.all))
    await app.active_context.after_commit(None)
    return {"ok": True, "message": f"Deleted {count}", "deleted": count}
