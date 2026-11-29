"""The owner's actions, each one commit-path transaction (spec §4.2, §6.7, §7.3, §9.1): Undo with its
compare-and-swap, Too much, Pause and Resume, turning a chat on or off, Clear, Withdraw and level edits.

Only these functions (and the card's Allow) write a looser level, and each is called from an owner action: a tap,
a dashboard edit or a correction in words (I1). Tightening is applied at once; anything revealing goes through
`db.recompute`, which holds it behind its note.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime

from dom.active_context import db

LOOSENING_ORIGINS = ("setup", "correction", "tap", "card", "dashboard")


@dataclass
class Result:
    ok: bool
    message: str
    events: list[int] = field(default_factory=list)
    withdraw_offer: list[int] = field(default_factory=list)  # ended heard rows the owner may withdraw instead
    ctx: db.Ctx | None = None
    lines: list[str] = field(default_factory=list)


def _recompute(conn: sqlite3.Connection, ctx: db.Ctx, env: dict) -> None:
    db.recompute(conn, ctx, mode=env["mode"], owner_id=env["owner_id"], covers_on=env["covers"])


def heard_of_event(conn: sqlite3.Connection, event_id: int) -> list[dict]:
    """Heard rows a change made: rows it opened, and rows of the status it set."""
    rows = conn.execute(
        "SELECT h.* FROM pac_heard h JOIN pac_history s ON s.id = h.history_id WHERE s.event_id = ? OR h.event_id = ?",
        (event_id, event_id),
    ).fetchall()
    return [dict(r) for r in rows]


def _ended_offer(conn: sqlite3.Connection, event_id: int, now: datetime) -> tuple[list[int], bool]:
    rows = heard_of_event(conn, event_id)
    started = [r for r in rows if (db.parse(r["from_at"]) or now) <= now]
    live = any(r["until_at"] is None for r in started)
    ended = [r["id"] for r in started if r["until_at"] is not None and r["ended"] != "withdrawn"]
    return ended, live


def undo(conn: sqlite3.Connection, event_id: int, via: str, now: datetime, env: dict, *, revert: bool = False) -> Result:
    """§7.3: undo applies only if the target row's event id still equals this event. `revert` is code reverting a
    change whose note never arrived (N-3): nothing was heard, so nothing is withdrawn."""
    row = conn.execute("SELECT * FROM pac_events WHERE id = ?", (event_id,)).fetchone()
    if row is None:
        return Result(False, "That change is gone; see the dashboard")
    target = row["target"] or ""
    prior = json.loads(row["prior_json"]) if row["prior_json"] else None
    ctx = db.Ctx(now, withdraw=None if revert else ("undo", via))
    seq = db.latest_owner_seq(conn, env["owner_id"])
    current_event: int | None
    if target == "pick":
        current = db.pick(conn)
        current_event = current["event_id"] if current else None
    elif target.startswith("slot|"):
        _, name, aud = target.split("|", 2)
        current = db.slot(conn, name, aud)
        current_event = current["event_id"] if current else None
    elif target.startswith("level|"):
        _, subject, aud = target.split("|", 2)
        current = db.level_row(conn, subject, aud)
        current_event = current["event_id"] if current else None
    elif target.startswith("chat|"):
        chat = target.partition("|")[2]
        current = conn.execute("SELECT pac_on, pac_on_at FROM chats WHERE chat_id = ?", (chat,)).fetchone()
        current_event = event_id if current and current["pac_on"] and current["pac_on_at"] == row["at"] else None
    else:
        return Result(False, "That can't be undone here; see the dashboard")
    if current_event != event_id:
        ended, live = _ended_offer(conn, event_id, now)
        if ended and not live:
            return Result(False, "That's changed since; nothing undone. Withdraw what chats heard before?",
                          withdraw_offer=ended)
        return Result(False, "That's changed since; nothing undone")
    ended, live = _ended_offer(conn, event_id, now)
    if ended and not live and target in ("pick",) and not revert:
        return Result(False, "That has ended. Withdraw what chats heard?", withdraw_offer=ended)
    undo_event = db.event(conn, "undo", now, stage=via, target=target, prior={"undid": event_id})
    ctx.event_id = undo_event
    if target == "pick":
        if prior is None or (prior.get("entry_id") is None and not prior.get("cover")):
            db.write_pick(conn, now, entry_id=None, cover=None, until=None, source_ids=[], seq=seq, action="undo_pick",
                          check_seq=False)
        else:
            until = db.parse(prior.get("until"))
            source = json.loads(prior.get("source_msg_ids") or "{}")
            db.write_pick(conn, now, entry_id=prior.get("entry_id"), cover=prior.get("cover"),
                          until=until if until and until > now else None, source_ids=source.get("ids", []), seq=seq,
                          action="undo_pick", check_seq=False, deadline=db.parse(source.get("deadline")))
    elif target.startswith("slot|"):
        _, name, aud = target.split("|", 2)
        value = json.loads(prior["value_json"]) if prior and prior.get("value_json") else None
        until = db.parse(prior.get("until")) if prior else None
        db.write_slot(conn, now, name, aud, value if until and until > now else None, until, seq=seq, action="undo_slot",
                      check_seq=False)
    elif target.startswith("level|"):
        _, subject, aud = target.split("|", 2)
        level = prior.get("level") if prior else None
        db.set_level(conn, subject, aud, level, "tap", now, action="undo_level")
        if row["action"] == "card_allow" and subject.startswith("e:") and aud.startswith("chat:"):
            snooze(conn, int(subject[2:]), int(aud[5:]), now)
    elif target.startswith("chat|"):
        chat = target.partition("|")[2]
        _chat_off_rows(conn, int(chat), now)
        if not revert:
            ctx.withdraw = ("undo", via)
    _recompute(conn, ctx, env)
    return Result(True, "Undone", events=[undo_event], ctx=ctx)


def target_event(conn: sqlite3.Connection, target: str) -> int | str | None:
    """What a change's target row holds now: its event id (pick, slot, level), or a chat's `on` or `off`."""
    if target == "pick":
        row = db.pick(conn)
    elif target.startswith("slot|"):
        _, name, aud = target.split("|", 2)
        row = db.slot(conn, name, aud)
    elif target.startswith("level|"):
        _, subject, aud = target.split("|", 2)
        row = db.level_row(conn, subject, aud)
    elif target.startswith("chat|"):
        chat = conn.execute("SELECT pac_on FROM chats WHERE chat_id = ?", (target.partition("|")[2],)).fetchone()
        return "on" if chat and chat["pac_on"] else "off"
    else:
        return None
    return row["event_id"] if row else None


def redo_of(conn: sqlite3.Connection, event_id: int) -> dict | None:
    """Before a dropped change is reverted (N-3): what its target row holds, so Try again can re-apply it as a new
    change (§7.2). Codes and ids only, never owner text (I7). None when the row no longer holds this change."""
    row = conn.execute("SELECT action, target, at FROM pac_events WHERE id = ?", (event_id,)).fetchone()
    target = (row["target"] or "") if row else ""
    if target.startswith("chat|"):
        chat = conn.execute("SELECT pac_on, pac_on_at, pac_members FROM chats WHERE chat_id = ?",
                            (target.partition("|")[2],)).fetchone()
        if chat is None or not chat["pac_on"] or chat["pac_on_at"] != row["at"]:
            return None
        return {"target": target, "members": chat["pac_members"]}
    if target_event(conn, target) != event_id:
        return None
    if target == "pick":
        pick = db.pick(conn)
        return {"target": target, "entry_id": pick["entry_id"], "cover": pick["cover"], "until": pick["until"],
                "source_msg_ids": pick["source_msg_ids"]}
    if target.startswith("slot|"):
        _, name, aud = target.split("|", 2)
        slot = db.slot(conn, name, aud)
        return {"target": target, "value_json": slot["value_json"], "until": slot["until"]}
    _, subject, aud = target.split("|", 2)
    level = db.level_row(conn, subject, aud)
    return {"target": target, "level": level["level"], "origin": level["origin"], "action": row["action"]}


def try_again(conn: sqlite3.Connection, redo: list[dict], via: str, now: datetime, env: dict) -> Result:
    """Re-apply a dropped change as a new change, so it gets a new note and hold like any loosening (§7.2, N-3). A part
    whose row changed since it was reverted, or whose time has run out, is skipped; with nothing left it is refused."""
    seq = db.latest_owner_seq(conn, env["owner_id"])
    events: list[int] = []
    for spec in redo:
        target = spec.get("target") or ""
        if target_event(conn, target) != spec.get("expect"):
            continue  # something newer changed it: re-applying would undo that
        if target == "pick" or target.startswith("slot|"):
            until = db.parse(spec.get("until"))
            if until is None or until <= now:
                continue
            if target == "pick":
                source = json.loads(spec.get("source_msg_ids") or "{}")
                events.append(db.write_pick(
                    conn, now, entry_id=spec.get("entry_id"), cover=spec.get("cover"), until=until,
                    source_ids=source.get("ids", []), seq=seq, action="try_again", stage=via, check_seq=False,
                    deadline=db.parse(source.get("deadline")),
                ))
            else:
                _, name, aud = target.split("|", 2)
                value = json.loads(spec["value_json"]) if spec.get("value_json") else None
                events.append(db.write_slot(conn, now, name, aud, value, until, seq=seq, action="try_again",
                                            check_seq=False))
        elif target.startswith("level|"):
            _, subject, aud = target.split("|", 2)
            card = spec.get("action") == "card_allow"
            events.append(db.set_level(conn, subject, aud, spec.get("level"), spec.get("origin") or "dashboard", now,
                                       action="card_allow" if card else "try_again", stage=via))
            if card and subject.startswith("e:") and aud.startswith("chat:"):
                # The card that reopened when the Allow was dropped is the one this answers.
                pair = (int(subject[2:]), int(aud[5:]))
                found = conn.execute("SELECT proposal_id FROM pac_evidence WHERE entry_id = ? AND chat_id = ?", pair).fetchone()
                if found and found[0]:
                    conn.execute("UPDATE proposals SET status = 'approved', decided_at = ? WHERE id = ? AND status = 'pending'",
                                 (db.iso(now), found[0]))
                conn.execute("UPDATE pac_evidence SET days = '[]' WHERE entry_id = ? AND chat_id = ?", pair)
        elif target.startswith("chat|"):
            chat = target.partition("|")[2]
            row = conn.execute("SELECT authorization_status FROM chats WHERE chat_id = ?", (chat,)).fetchone()
            if row is None or row["authorization_status"] != "approved":
                continue
            event_id = db.event(conn, "chat_on", now, stage=via, target=target)
            at = conn.execute("SELECT at FROM pac_events WHERE id = ?", (event_id,)).fetchone()[0]
            conn.execute("UPDATE chats SET pac_on = 1, pac_on_at = ?, pac_members = ? WHERE chat_id = ?",
                         (at, spec.get("members"), chat))
            events.append(event_id)
    if not events:
        return Result(False, "That's changed since; nothing to try again")
    ctx = db.Ctx(now, event_id=events[-1])
    _recompute(conn, ctx, env)
    return Result(True, "Tried again", events=events, ctx=ctx)


def too_much(conn: sqlite3.Connection, chats: list[int], via: str, now: datetime, env: dict) -> Result:
    """Less for the newest activity line's audiences, origin `tap` (§4.2)."""
    from dom.active_context.plan import step

    events: list[int] = []
    lines: list[str] = []
    for chat in chats:
        for event_id, words in step(conn, "less", [chat], f"chat:{chat}", now, origin="tap", family=None, source_msg=None,
                                    covers_on=env["covers"]):
            events.append(event_id)
            lines.append(words)
    if not events:
        return Result(False, "Nothing to say less about")
    ctx = db.Ctx(now, withdraw=("too_much", via), event_id=events[-1])
    _recompute(conn, ctx, env)
    _clear_evidence_for(conn, events)
    return Result(True, "Saying less", events=events, ctx=ctx, lines=lines)


def pause(conn: sqlite3.Connection, via: str, now: datetime, env: dict) -> Result:
    """Clear every slot and the pick, bump the epoch and withdraw every live heard row, in one commit (§9.1)."""
    seq = db.latest_owner_seq(conn, env["owner_id"])
    event_id = db.event(conn, "pause", now, stage=via)
    if db.pick(conn) is not None:
        db.write_pick(conn, now, entry_id=None, cover=None, until=None, source_ids=[], seq=seq, action="pause_pick",
                      check_seq=False)
    for row in conn.execute("SELECT slot, target FROM pac_slots WHERE value_json IS NOT NULL").fetchall():
        db.write_slot(conn, now, row["slot"], row["target"], None, None, seq=seq, action="pause_slot", check_seq=False)
    conn.execute("UPDATE pac_state SET paused = 1, epoch = epoch + 1 WHERE id = 1")
    ctx = db.Ctx(now, withdraw=("pause", via), event_id=event_id)
    _recompute(conn, ctx, env)
    return Result(True, "Paused: no chat hears anything until you resume", events=[event_id], ctx=ctx)


def resume(conn: sqlite3.Connection, via: str, now: datetime, env: dict) -> Result:
    if not db.state(conn)["paused"]:
        return Result(False, "Sharing isn't paused")
    event_id = db.event(conn, "resume", now, stage=via)
    conn.execute("UPDATE pac_state SET paused = 0 WHERE id = 1")
    ctx = db.Ctx(now, event_id=event_id)
    _recompute(conn, ctx, env)
    return Result(True, "Resumed", events=[event_id], ctx=ctx)


def chat_on(conn: sqlite3.Connection, chat_id: int, members: int | None, via: str, now: datetime, env: dict,
            setup: dict[str, str] | None = None) -> Result:
    """Turn a chat on. Only approved groups and friend DMs qualify; the first view is held like any new line (§2).
    `setup` holds only the starting-table rows the owner changed ({subject: level}), written as `setup` rows."""
    if env["owner_id"] is not None and chat_id == env["owner_id"]:
        return Result(False, "Your own DM never hears this")
    row = conn.execute("SELECT authorization_status, pac_on FROM chats WHERE chat_id = ?", (str(chat_id),)).fetchone()
    if row is None or row["authorization_status"] != "approved":
        return Result(False, "Only approved chats can be turned on")
    if row["pac_on"]:
        return Result(False, "Already on")
    event_id = db.event(conn, "chat_on", now, stage=via, target=f"chat|{chat_id}")
    at = db.parse(conn.execute("SELECT at FROM pac_events WHERE id = ?", (event_id,)).fetchone()[0])
    conn.execute(
        "UPDATE chats SET pac_on = 1, pac_on_at = ?, pac_members = ? WHERE chat_id = ?",
        (db.iso(at or now), members, str(chat_id)),
    )
    events = [event_id]
    for subject, level in (setup or {}).items():
        events.append(db.set_level(conn, subject, f"chat:{chat_id}", level, "setup", now, action="setup"))
    ctx = db.Ctx(now, event_id=event_id)
    _recompute(conn, ctx, env)
    return Result(True, "Turned on", events=events, ctx=ctx)


def _chat_off_rows(conn: sqlite3.Connection, chat_id: int, now: datetime) -> None:
    conn.execute("UPDATE chats SET pac_on = 0 WHERE chat_id = ?", (str(chat_id),))
    # Its learning dates go and its open cards are dismissed; snooze and retirement survive (N-4).
    for row in conn.execute("SELECT proposal_id FROM pac_evidence WHERE chat_id = ? AND proposal_id IS NOT NULL",
                            (chat_id,)).fetchall():
        conn.execute("UPDATE proposals SET status = 'rejected', decided_at = ? WHERE id = ? AND status = 'pending'",
                     (db.iso(now), row[0]))
    conn.execute("DELETE FROM pac_evidence WHERE chat_id = ?", (chat_id,))


def chat_off(conn: sqlite3.Connection, chat_id: int, via: str, now: datetime, env: dict | None) -> Result:
    """Turning a chat off withdraws what it hears (owner decision Q1: fails closed). `env` None is the store taking
    the chat out of the approved chats in this transaction (`via` "unapproved"): only this chat is recomputed, and its
    view empties whatever the mode, since it is no longer approved."""
    row = conn.execute("SELECT pac_on FROM chats WHERE chat_id = ?", (str(chat_id),)).fetchone()
    if row is None or not row["pac_on"]:
        return Result(False, "Already off")
    event_id = db.event(conn, "chat_off", now, stage=via, target=f"chat|{chat_id}|off")
    _chat_off_rows(conn, chat_id, now)
    ctx = db.Ctx(now, withdraw=("chat_off", via), event_id=event_id)
    if env is None:
        db.recompute(conn, ctx, mode="on", owner_id=None, chats=[int(chat_id)])
    else:
        _recompute(conn, ctx, env)
    return Result(True, "Turned off", events=[event_id], ctx=ctx)


def clear(conn: sqlite3.Connection, position: str, via: str, now: datetime, env: dict) -> Result:
    """Clear one line everywhere, withdrawn (the dashboard's Clear, and Withdraw on a live status)."""
    seq = db.latest_owner_seq(conn, env["owner_id"])
    event_id = db.event(conn, "clear", now, stage=via, target=position)
    if position == "activity" and db.pick(conn) is not None:
        db.write_pick(conn, now, entry_id=None, cover=None, until=None, source_ids=[], seq=seq, action="clear_pick",
                      check_seq=False)
    elif position == "availability" and db.slot(conn, "availability", "everywhere") is not None:
        db.write_slot(conn, now, "availability", "everywhere", None, None, seq=seq, action="clear_slot", check_seq=False)
    elif position.startswith("directive:"):
        for row in conn.execute("SELECT target FROM pac_slots WHERE slot = ? AND value_json IS NOT NULL",
                                (position,)).fetchall():
            db.write_slot(conn, now, position, row["target"], None, None, seq=seq, action="clear_slot", check_seq=False)
    ctx = db.Ctx(now, withdraw=("clear", via), event_id=event_id)
    _recompute(conn, ctx, env)
    return Result(True, "Cleared", events=[event_id], ctx=ctx)


def withdraw(conn: sqlite3.Connection, heard_ids: list[int], via: str, now: datetime, env: dict, *,
             expect_event: int | None = None, how: str = "withdraw") -> Result:
    """Withdraw heard rows (§6.7). A live row's status is cleared everywhere (that is Clear); an ended row is marked
    withdrawn and its replies masked. Compare-and-swap on a single row's event id; replaying changes nothing."""
    rows = [dict(r) for r in conn.execute(
        f"SELECT h.*, s.position FROM pac_heard h JOIN pac_history s ON s.id = h.history_id "
        f"WHERE h.id IN ({','.join('?' * len(heard_ids))})", heard_ids,
    )] if heard_ids else []
    if not rows:
        return Result(False, "Nothing to withdraw")
    if expect_event is not None and len(rows) == 1 and rows[0]["ended"] != "withdrawn" and rows[0]["event_id"] != expect_event:
        return Result(False, "That's changed since; see the dashboard")
    if all(r["ended"] == "withdrawn" for r in rows):
        return Result(True, "Already withdrawn")
    event_id = db.event(conn, "withdraw", now, stage=via)
    live_positions = {r["position"] for r in rows if r["until_at"] is None}
    result = Result(True, "Withdrawn", events=[event_id])
    for position in live_positions:
        cleared = clear(conn, position, via, now, env)
        result.events.extend(cleared.events)
        result.ctx = cleared.ctx
    ended = [r["id"] for r in rows if r["until_at"] is not None]
    db.withdraw_heard(conn, ended, how, via, now, event_id)
    return result


def set_level(conn: sqlite3.Connection, subject: str, audience: str, level: str | None, via: str, now: datetime,
              env: dict, *, expect_event: int | None | str = "any", origin: str = "dashboard") -> Result:
    """A level edit through the commit path: a tightening withdraws what it downgrades, a loosening is held."""
    prior = db.level_row(conn, subject, audience)
    looser = _looser(subject, prior["level"] if prior else None, level)
    event_id = db.set_level(conn, subject, audience, level, origin, now, expect_event=expect_event)
    ctx = db.Ctx(now, event_id=event_id, withdraw=None if looser else ("less", via))
    _recompute(conn, ctx, env)
    if not looser:
        _clear_evidence_for(conn, [event_id])
    return Result(True, "Saved", events=[event_id], ctx=ctx)


def _looser(subject: str, before: str | None, after: str | None) -> bool:
    order = {"nothing": 0, "general": 1, "specific": 2}
    before_rank = order.get(before or "general", 1)
    after_rank = order.get(after or "general", 1)
    return after_rank > before_rank


def snooze(conn: sqlite3.Connection, entry_id: int, chat_id: int, now: datetime) -> str:
    """Not now: 60 days, and a second Not now retires the pair for good (§4.3)."""
    from datetime import timedelta

    row = conn.execute("SELECT * FROM pac_card_state WHERE entry_id = ? AND chat_id = ?", (entry_id, chat_id)).fetchone()
    not_nows = (row["not_nows"] if row else 0) + 1
    retired = 1 if not_nows >= 2 else 0
    conn.execute(
        "INSERT INTO pac_card_state (entry_id, chat_id, snoozed_until, not_nows, retired) VALUES (?, ?, ?, ?, ?) "
        "ON CONFLICT(entry_id, chat_id) DO UPDATE SET snoozed_until = excluded.snoozed_until, "
        "not_nows = excluded.not_nows, retired = MAX(retired, excluded.retired)",
        (entry_id, chat_id, db.iso(now + timedelta(days=60)), not_nows, retired),
    )
    conn.execute("UPDATE pac_evidence SET days = '[]', proposal_id = NULL WHERE entry_id = ? AND chat_id = ?",
                 (entry_id, chat_id))
    return "retired" if retired else "snoozed"


def _clear_evidence_for(conn: sqlite3.Connection, events: list[int]) -> None:
    """A tightening on an entry clears its pair's dates, so a fresh card needs two new days (§4.3)."""
    for event_id in events:
        row = conn.execute("SELECT target FROM pac_events WHERE id = ?", (event_id,)).fetchone()
        if not row or not (row["target"] or "").startswith("level|e:"):
            continue
        _, subject, audience = row["target"].split("|", 2)
        if audience.startswith("chat:"):
            conn.execute("UPDATE pac_evidence SET days = '[]' WHERE entry_id = ? AND chat_id = ?",
                         (int(subject[2:]), int(audience[5:])))
