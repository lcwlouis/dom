"""What one read changes, applied inside the commit path's transaction (spec §3.2, §3.5, §3.6, §4.2, §7.1).

`apply_read` is pure database code: the answers have already been turned into a `ReadPlan` by `plan_read`, and the
commit writes it with `seq`, epoch and compare-and-swap checks, then recomputes every turned-on chat's view.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta, tzinfo

from dom.active_context import db
from dom.active_context.picker import CONFIDENT, accepts, choice, confidence, confident
from dom.active_context.seeds import BUSY, COVER_FAMILIES, MAX_LIFETIME_MINUTES

DIRECTIVE_KINDS = ("media", "pace", "tone")
DIRECTIVE_VALUES = {"media": ("less", "off"), "pace": ("quiet",), "tone": ("low_key",)}
FOR_NOW = timedelta(hours=4)


@dataclass
class ReadPlan:
    seq: int                                   # the owner-DM messages.id behind the read
    source_ids: list[int]
    epoch: int
    availability: tuple[str, datetime | None] | None = None  # (slow|away, time) or ("back", None)
    directives: list[tuple[str, str, str]] = field(default_factory=list)  # (kind, value|normal, target)
    pick: str = "unchanged"                    # unchanged | clear | set
    pick_entry: int | None = None
    pick_family: str | None = None
    pick_reason: str = ""
    cover: str | None = None
    correction: str | None = None              # less | more | wrong
    correction_chats: list[int] = field(default_factory=list)
    correction_class: str | None = None        # groups | friends
    correction_family: str | None = None
    exclude_entry: int | None = None           # "that's wrong": pick again without it
    replied_events: list[int] = field(default_factory=list)  # the changes of the note the owner replied to
    deadline: datetime | None = None
    targets_off: list[str] = field(default_factory=list)  # directive targets naming chats that are off


@dataclass
class Applied:
    events: list[int] = field(default_factory=list)
    lines: list[str] = field(default_factory=list)       # one note line per change, codes rendered as words
    refused: list[str] = field(default_factory=list)
    ctx: db.Ctx | None = None
    withdraw_offer: list[int] = field(default_factory=list)  # ended heard rows a Less or Wrong could also withdraw


def local_midnight(now: datetime, tz: tzinfo) -> datetime:
    local = now.astimezone(tz)
    midnight = (local + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return min(midnight, now + timedelta(hours=24))


def end_of_part(now: datetime, tz: tzinfo) -> datetime:
    """The end of the current part of the day: 12:00, 17:00 or 05:00."""
    local = now.astimezone(tz)
    hour = local.hour
    if 5 <= hour < 12:
        end = local.replace(hour=12, minute=0, second=0, microsecond=0)
    elif 12 <= hour < 17:
        end = local.replace(hour=17, minute=0, second=0, microsecond=0)
    else:
        base = local if hour >= 17 else local - timedelta(days=1)
        end = (base + timedelta(days=1)).replace(hour=5, minute=0, second=0, microsecond=0)
    return end


def target_of(answer: dict | None, chats: list[tuple[int, str]]) -> str | None:
    picked = choice(answer)
    if not confident(answer):
        return None
    if picked in ("everywhere", "groups", "friends"):
        return picked
    if picked and picked.startswith("ch") and picked[2:].isdigit():
        index = int(picked[2:]) - 1
        if 0 <= index < len(chats):
            return f"chat:{chats[index][0]}"
    return None


def plan_typed(plan: ReadPlan, answers: dict, times: list[datetime], chats: list[tuple[int, str]]) -> None:
    """Typed slots: availability and the directives, each at confidence >= 0.8 (§3.6)."""
    if not confident(answers.get("subject"), "owner_now"):
        return
    availability = answers.get("availability")
    state = choice(availability)
    if confident(availability) and state in ("slow", "away", "back"):
        at = None
        until = answers.get("until")
        picked = choice(until)
        if picked and picked.startswith("c") and picked[1:].isdigit() and confident(until):
            index = int(picked[1:]) - 1
            if 0 <= index < len(times):
                at = times[index]
        plan.availability = (state, at)
        plan.deadline = at if state != "back" else None
    target = target_of(answers.get("target"), chats) or "everywhere"
    for kind in DIRECTIVE_KINDS:
        answer = answers.get(kind)
        value = choice(answer)
        if confident(answer) and (value in DIRECTIVE_VALUES[kind] or value == "normal"):
            plan.directives.append((kind, value, target))


def plan_corrections(
    plan: ReadPlan, answers: dict, *, replied_note_chats: list[int] | None, chats: list[tuple[int, str]],
) -> None:
    """§4.2: a correction applies at >= 0.8, and only as a reply to a note or when it names a family or a chat."""
    answer = answers.get("correction")
    kind = choice(answer)
    if kind not in ("less", "more", "wrong") or not confident(answer):
        return
    family_answer = answers.get("correction_family")
    family = choice(family_answer)
    named_family = family[2:] if family and family.startswith("f_") and confident(family_answer) else None
    scope_answer = answers.get("correction_scope")
    scope = choice(scope_answer) if confident(scope_answer) else None
    named_chat = None
    if scope and scope.startswith("ch") and scope[2:].isdigit():
        index = int(scope[2:]) - 1
        named_chat = chats[index][0] if 0 <= index < len(chats) else None
    if kind == "wrong":
        if replied_note_chats is None:
            return
        plan.correction = "wrong"
        return
    if replied_note_chats is None and named_family is None and named_chat is None:
        return  # no time-window link: an unattached "they can know" loosens nothing
    plan.correction = kind
    plan.correction_family = named_family
    if named_chat is not None:
        plan.correction_chats = [named_chat]
    elif scope in ("groups", "friends"):
        plan.correction_class = scope
    elif replied_note_chats is not None:
        plan.correction_chats = list(replied_note_chats)
    else:
        plan.correction_class = None  # a named family alone applies to every turned-on chat's line for it


def plan_cover(plan: ReadPlan, answers: dict, *, covers_on: bool, current_family: str | None) -> None:
    """§3.5: only with the switch on, a confident `declining = yes`, a pick in at_home or resting (or none), and no
    typed `away` line."""
    if not covers_on or not accepts("declining", answers.get("declining"), "yes"):
        return
    family = plan.pick_family if plan.pick == "set" else (None if plan.pick == "clear" else current_family)
    if family is not None and family not in COVER_FAMILIES:
        return
    if plan.availability and plan.availability[0] == "away":
        return
    reason = answers.get("declining_reason")
    plan.cover = "lot_on" if confident(reason, "obligations") else "tired"


# ---- applying -----------------------------------------------------------------------------------------------------

def _chats_for(conn: sqlite3.Connection, plan: ReadPlan, owner_id: int | None) -> list[int]:
    on = [int(row["chat_id"]) for row in db.turned_on(conn, owner_id)]
    if plan.correction_chats:
        return [chat for chat in plan.correction_chats if chat in on]
    if plan.correction_class:
        return [chat for chat in on if db.chat_class(chat) == plan.correction_class]
    return on


def _audiences(plan: ReadPlan, chats: list[int]) -> list[tuple[str, list[int]]]:
    """Where a correction's rows go: one class row for a class scope, else one row per chat."""
    if plan.correction_class and not plan.correction_chats:
        return [(plan.correction_class, chats)]
    return [(f"chat:{chat}", [chat]) for chat in chats]


def step(
    conn: sqlite3.Connection, kind: str, chats: list[int], audience: str, now: datetime, *, origin: str,
    family: str | None, source_msg: int | None, covers_on: bool,
) -> list[tuple[int, str]]:
    """One step less or more for the line shown to `chats` (the first of them decides for a class row). Returns the
    (event id, description) of each row written."""
    out: list[tuple[int, str]] = []
    if not chats:
        return out
    view = db.effective(db.view_row(conn, chats[0]), now)
    line = view.get("activity")
    target = db.target_view(conn, chats[0], now, covers_on=covers_on)["activity"] if kind == "more" else None
    pick = db.live_pick(conn, now)
    chosen = db.entry(conn, pick["entry_id"]) if pick and pick["entry_id"] else None
    if family is None:
        family = (line or {}).get("family") or (chosen or {}).get("family")
    if family is None:
        return out
    if kind == "less":
        if line and line.get("family") == family and line.get("rendering") == "specific":
            event_id = db.set_level(conn, f"e:{line['pick_entry']}", audience, "general", origin, now, source_msg=source_msg,
                                    action="less")
            out.append((event_id, f"now hear only '{line['general']}' for '{line['specific']}'"))
        else:
            event_id = db.set_level(conn, f"f:{family}", audience, "nothing", origin, now, source_msg=source_msg, action="less")
            out.append((event_id, f"now hear nothing about '{family}'"))
        return out
    family_level, _ = db.resolve_level(conn, f"f:{family}", chats[0])
    if family_level == "nothing":
        event_id = db.set_level(conn, f"f:{family}", audience, "general", origin, now, source_msg=source_msg, action="more")
        out.append((event_id, f"may hear '{family}' again"))
    elif chosen and chosen["family"] == family and chosen["level"] == "specific" and (target or {}).get("rendering") != "specific":
        event_id = db.set_level(conn, f"e:{chosen['id']}", audience, "specific", origin, now, source_msg=source_msg, action="more")
        out.append((event_id, f"may hear '{chosen['predicate']}'"))
    return out


def apply_read(
    conn: sqlite3.Connection, plan: ReadPlan, now: datetime, tz: tzinfo, *, mode: str, owner_id: int | None,
    covers_on: bool,
) -> Applied:
    st = db.state(conn)
    if mode not in ("on", "shadow"):
        raise db.Refused("off")
    if st["paused"]:
        raise db.Refused("paused")
    if plan.epoch < st["epoch"]:
        raise db.Refused("epoch")
    db.purge(conn, now)
    applied = Applied()
    ctx = db.Ctx(now)
    source = plan.source_ids[-1] if plan.source_ids else None

    # Corrections act on the line each chat sees now, before anything else moves (§4.2).
    if plan.correction in ("less", "wrong") and plan.replied_events:
        # A reply in words to a note whose line has ended still changes the level for the future, and offers to
        # withdraw what chats heard then (§6.7).
        from dom.active_context.control import _ended_offer

        for event_id in plan.replied_events:
            ended, live = _ended_offer(conn, event_id, now)
            if ended and not live:
                applied.withdraw_offer.extend(ended)
    if plan.correction in ("less", "more"):
        chats = _chats_for(conn, plan, owner_id)
        for audience, members in _audiences(plan, chats):
            for event_id, words in step(conn, plan.correction, members, audience, now, origin="correction",
                                        family=plan.correction_family, source_msg=source, covers_on=covers_on):
                applied.events.append(event_id)
                applied.lines.append(f"{_audience_words(conn, audience)} {words}")
        if plan.correction == "less":
            ctx.withdraw = ("less", "words")
    if plan.correction == "wrong":
        current = db.live_pick(conn, now)
        if current is not None:
            plan.exclude_entry = current["entry_id"]
            try:
                event_id = db.write_pick(conn, now, entry_id=None, cover=None, until=None, source_ids=plan.source_ids,
                                         seq=plan.seq, action="wrong", check_seq=False)
                applied.events.append(event_id)
                applied.lines.append("Cleared what chats heard (that was wrong)")
                ctx.withdraw = ("wrong", "words")
            except db.Refused as refused:
                applied.refused.append(refused.code)

    # Typed slots.
    if plan.availability is not None:
        state_name, at = plan.availability
        try:
            if state_name == "back":
                if db.live_slot(conn, "availability", now) is not None:
                    event_id = db.write_slot(conn, now, "availability", "everywhere", None, None, seq=plan.seq,
                                             action="back", source_msg=source)
                    applied.events.append(event_id)
                    applied.lines.append("Cleared your availability")
                    ctx.end = "done"
            else:
                until = min(at, now + timedelta(hours=24)) if at else now + FOR_NOW
                value = {"state": state_name, "t": db.iso(at) if at else None}
                event_id = db.write_slot(conn, now, "availability", "everywhere", value, until, seq=plan.seq,
                                         action="availability", source_msg=source)
                applied.events.append(event_id)
        except db.Refused as refused:
            applied.refused.append(refused.code)
    for kind, value, target in plan.directives:
        try:
            if value == "normal":
                event_id = db.write_slot(conn, now, f"directive:{kind}", target, None, None, seq=plan.seq,
                                         action="directive_clear", source_msg=source)
            else:
                event_id = db.write_slot(conn, now, f"directive:{kind}", target, {"value": value},
                                         local_midnight(now, tz), seq=plan.seq, action="directive", source_msg=source)
            applied.events.append(event_id)
        except db.Refused as refused:
            applied.refused.append(refused.code)

    # The pick (never while degraded: typed lines and corrections only).
    if not st["degraded"]:
        _apply_pick(conn, plan, now, tz, applied, ctx)

    ctx.event_id = applied.events[-1] if applied.events else None
    db.recompute(conn, ctx, mode=mode, owner_id=owner_id, covers_on=covers_on)
    applied.ctx = ctx
    return applied


def _apply_pick(conn: sqlite3.Connection, plan: ReadPlan, now: datetime, tz: tzinfo, applied: Applied, ctx: db.Ctx) -> None:
    entry_id, cover = plan.pick_entry, plan.cover
    if plan.exclude_entry is not None and entry_id == plan.exclude_entry:
        chosen = db.entry(conn, entry_id)
        general = db.general_of(conn, chosen["family"]) if chosen else None
        entry_id = general["id"] if general and general["id"] != plan.exclude_entry else (db.busy_entry(conn) or {}).get("id")
    if plan.pick == "unchanged" and cover is None:
        return
    try:
        if plan.pick == "clear" and cover is None:
            if db.live_pick(conn, now) is not None:
                event_id = db.write_pick(conn, now, entry_id=None, cover=None, until=None, source_ids=plan.source_ids,
                                         seq=plan.seq, action="clear_pick", stage=plan.pick_reason)
                applied.events.append(event_id)
                ctx.end = "done" if plan.pick_reason == "done" else ctx.end
            return
        if cover is not None:
            current = db.live_pick(conn, now)
            family_until = db.parse(current["until"]) if current else None
            until = min(end_of_part(now, tz), family_until or now + timedelta(minutes=MAX_LIFETIME_MINUTES))
            event_id = db.write_pick(conn, now, entry_id=None, cover=cover, until=until, source_ids=plan.source_ids,
                                     seq=plan.seq, action="cover", stage=cover)
            applied.events.append(event_id)
            return
        chosen = db.entry(conn, entry_id)
        if chosen is None or chosen["status"] != "active":
            chosen = db.busy_entry(conn)
        if chosen is None:
            return
        current = db.live_pick(conn, now)
        until = db.pick_until(conn, chosen["family"], now, plan.deadline)
        if current is not None and current["entry_id"] == chosen["id"] and not current["cover"]:
            return  # the same pick: nothing new to say
        event_id = db.write_pick(conn, now, entry_id=chosen["id"], cover=None, until=until, source_ids=plan.source_ids,
                                 seq=plan.seq, action="pick", stage=plan.pick_reason, deadline=plan.deadline)
        if chosen["level"] == "specific":
            conn.execute("UPDATE pac_entries SET uses = uses + 1, last_used_at = ? WHERE id = ?",
                         (db.iso(now), chosen["parent_id"] or 0))
        applied.events.append(event_id)
    except db.Refused as refused:
        applied.refused.append(refused.code)


def _audience_words(conn: sqlite3.Connection, audience: str) -> str:
    if audience == "groups":
        return "Groups"
    if audience == "friends":
        return "Friends"
    chat = audience.partition(":")[2]
    row = conn.execute("SELECT title FROM chats WHERE chat_id = ?", (chat,)).fetchone()
    return (row["title"] if row and row["title"] else "That chat")


def family_from_stage1(name: str) -> str:
    return BUSY if not name else name


__all__ = ["ReadPlan", "Applied", "apply_read", "plan_typed", "plan_corrections", "plan_cover", "step",
           "local_midnight", "end_of_part", "CONFIDENT", "confidence"]
