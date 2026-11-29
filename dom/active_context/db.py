"""Protected Active Context's rows: the one commit path, the per-chat published views and their hold, the Carried
history and the masking of Dom's replies (spec §4.1, §6.1, §6.5, §6.7, §7, §8).

Every function here takes a connection inside an open `BEGIN IMMEDIATE` transaction (`Store._tx`), so a change, the
views it moves, the heard rows it opens or ends and the replies it masks commit together or not at all (I5, I12).
Nothing here holds the owner's text: entry ids, approved predicates, codes, times and message ids only (I7).
"""

from __future__ import annotations

import json
import secrets
import sqlite3
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from dom.active_context.seeds import (
    BUSY, COVER_FAMILIES, DEADLINE_FAMILIES, DRAFTED_LIFETIME_MINUTES, MAX_LIFETIME_MINUTES, SEED_FAMILIES,
)

POSITIONS = ("activity", "availability")
TOMBSTONE_MINUTES = 10
EVENT_DAYS = 30
WITHDRAW_HOWS = ("undo", "too_much", "less", "wrong", "clear", "pause", "chat_off", "withdraw")
WITHDRAW_VIAS = ("note", "words", "dashboard", "asked")
ENDINGS = ("expired", "replaced", "done", "stopped", "withdrawn")


class Refused(Exception):
    """A change the commit path refuses: `code` is what the event records (superseded, stale, paused…)."""

    def __init__(self, code: str, message: str = ""):
        super().__init__(message or code)
        self.code = code
        self.message = message or code


def iso(at: datetime) -> str:
    return at.astimezone(timezone.utc).isoformat()


def parse(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        at = datetime.fromisoformat(value)
    except ValueError:
        return None
    return at if at.tzinfo else at.replace(tzinfo=timezone.utc)


def _loads(value: str | None, default: Any) -> Any:
    if not value:
        return default
    try:
        return json.loads(value)
    except ValueError:
        return default


# ---- state ------------------------------------------------------------------------------------------------------

def state(conn: sqlite3.Connection) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM pac_state WHERE id = 1").fetchone()
    if row is None:
        conn.execute("INSERT OR IGNORE INTO pac_state (id) VALUES (1)")
        row = conn.execute("SELECT * FROM pac_state WHERE id = 1").fetchone()
    out = dict(row)
    out["notices"] = _loads(out.pop("notices_json"), {})
    return out


def set_notices(conn: sqlite3.Connection, notices: dict) -> None:
    conn.execute("UPDATE pac_state SET notices_json = ? WHERE id = 1", (json.dumps(notices, sort_keys=True),))


def event(
    conn: sqlite3.Connection, action: str, now: datetime, *, stage: str | None = None, target: str | None = None,
    entry_id: int | None = None, source_msg: int | None = None, prior: Any = None,
) -> int:
    cur = conn.execute(
        "INSERT INTO pac_events (at, action, stage, target, entry_id, source_msg, prior_json) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (iso(now), action, stage, target, entry_id, source_msg, json.dumps(prior) if prior is not None else None),
    )
    return int(cur.lastrowid)


def latest_owner_seq(conn: sqlite3.Connection, owner_id: int | None) -> int:
    """For a tap, a dashboard action or Pause: the highest owner-DM row id at that moment (§7.1 step 3)."""
    if owner_id is None:
        return 0
    row = conn.execute("SELECT MAX(id) FROM messages WHERE chat_id = ?", (str(owner_id),)).fetchone()
    return int(row[0] or 0)


# ---- entries ----------------------------------------------------------------------------------------------------

def ensure_seeds(conn: sqlite3.Connection, now: datetime, *, reset: bool = False) -> int:
    """Insert each seed family's entries that are absent (by family and predicate, in any status). `reset` (Reset
    list) also brings an archived or rejected seed back to active; owner-added and approved entries are left alone."""
    added = 0
    for seed in SEED_FAMILIES:
        general = conn.execute(
            "SELECT id, status FROM pac_entries WHERE family = ? AND level = 'general' AND origin = 'seed' ORDER BY id LIMIT 1",
            (seed.family,),
        ).fetchone()
        if general is None:
            cur = conn.execute(
                "INSERT INTO pac_entries (family, level, predicate, slot, lifetime_minutes, status, origin, created_at) "
                "VALUES (?, 'general', ?, ?, ?, 'active', 'seed', ?)",
                (seed.family, seed.general, seed.slot, seed.lifetime_minutes, iso(now)),
            )
            general_id = int(cur.lastrowid)
            added += 1
        else:
            general_id = general["id"]
            if reset and general["status"] != "active":
                conn.execute("UPDATE pac_entries SET status = 'active', merged_into = NULL, rev = rev + 1 WHERE id = ?", (general_id,))
        for predicate, slot in seed.specifics:
            row = conn.execute(
                "SELECT id, status FROM pac_entries WHERE family = ? AND predicate = ? AND origin = 'seed'",
                (seed.family, predicate),
            ).fetchone()
            if row is None:
                if not reset and conn.execute(
                    "SELECT 1 FROM pac_entries WHERE origin = 'seed' AND predicate = ?", (predicate,),
                ).fetchone():
                    continue  # re-parented by the owner: it lives in another family now
                conn.execute(
                    "INSERT INTO pac_entries (family, level, parent_id, predicate, slot, status, origin, created_at) "
                    "VALUES (?, 'specific', ?, ?, ?, 'active', 'seed', ?)",
                    (seed.family, general_id, predicate, slot, iso(now)),
                )
                added += 1
            elif reset and row["status"] != "active":
                conn.execute("UPDATE pac_entries SET status = 'active', merged_into = NULL, rev = rev + 1 WHERE id = ?", (row["id"],))
    return added


def entry(conn: sqlite3.Connection, entry_id: int | None) -> dict | None:
    if entry_id is None:
        return None
    row = conn.execute("SELECT * FROM pac_entries WHERE id = ?", (entry_id,)).fetchone()
    return dict(row) if row else None


def general_of(conn: sqlite3.Connection, family: str) -> dict | None:
    row = conn.execute(
        "SELECT * FROM pac_entries WHERE family = ? AND level = 'general' AND status = 'active' ORDER BY id LIMIT 1",
        (family,),
    ).fetchone()
    return dict(row) if row else None


def families(conn: sqlite3.Connection) -> list[dict]:
    """Every active family's general entry, seeds first in their order, then the rest by id."""
    rows = [dict(r) for r in conn.execute(
        "SELECT * FROM pac_entries WHERE level = 'general' AND status = 'active' ORDER BY id",
    )]
    order = {seed.family: index for index, seed in enumerate(SEED_FAMILIES)}
    seen: set[str] = set()
    out = []
    for row in sorted(rows, key=lambda r: (order.get(r["family"], 99), r["id"])):
        if row["family"] not in seen:
            seen.add(row["family"])
            out.append(row)
    return out


def specifics(conn: sqlite3.Connection, family: str, statuses: Sequence[str] = ("active",)) -> list[dict]:
    marks = ",".join("?" * len(statuses))
    return [dict(r) for r in conn.execute(
        f"SELECT * FROM pac_entries WHERE family = ? AND level = 'specific' AND status IN ({marks}) ORDER BY id",
        (family, *statuses),
    )]


def lifetime_minutes(conn: sqlite3.Connection, family: str) -> int:
    general = general_of(conn, family)
    minutes = general["lifetime_minutes"] if general and general["lifetime_minutes"] else DRAFTED_LIFETIME_MINUTES
    return min(int(minutes), MAX_LIFETIME_MINUTES)


def pick_until(conn: sqlite3.Connection, family: str, now: datetime, deadline: datetime | None) -> datetime:
    """§3.7: the typed deadline from the same message for a deadline family, else now plus the family's lifetime;
    never more than 24 h ahead."""
    cap = now + timedelta(minutes=MAX_LIFETIME_MINUTES)
    if deadline is not None and family in DEADLINE_FAMILIES and deadline > now:
        return min(deadline, cap)
    return min(now + timedelta(minutes=lifetime_minutes(conn, family)), cap)


# ---- chats and levels -------------------------------------------------------------------------------------------

def chat_class(chat_id: int | str) -> str:
    return "groups" if str(chat_id).startswith("-") else "friends"


def turned_on(conn: sqlite3.Connection, owner_id: int | None) -> list[dict]:
    """Approved groups and friend DMs the owner turned on; the owner's DM is never one."""
    rows = conn.execute(
        "SELECT chat_id, title, pac_on_at, pac_members FROM chats WHERE pac_on = 1 AND authorization_status = 'approved'",
    ).fetchall()
    return [dict(r) for r in rows if owner_id is None or str(r["chat_id"]) != str(owner_id)]


def level_row(conn: sqlite3.Connection, subject: str, audience: str) -> dict | None:
    row = conn.execute("SELECT * FROM pac_levels WHERE subject = ? AND audience = ?", (subject, audience)).fetchone()
    return dict(row) if row else None


def resolve_level(conn: sqlite3.Connection, subject: str, chat_id: int | str, default: str = "general") -> tuple[str, dict | None]:
    """§4.1: the chat's row, else its class's row, else `default`."""
    for audience in (f"chat:{chat_id}", chat_class(chat_id)):
        if (row := level_row(conn, subject, audience)) is not None:
            return row["level"], row
    return default, None


def set_level(
    conn: sqlite3.Connection, subject: str, audience: str, level: str | None, origin: str, now: datetime,
    *, action: str = "level", expect_event: int | None | str = "any", source_msg: int | None = None,
    stage: str | None = None,
) -> int:
    """Write (or with None delete) one level row, compare-and-swap on its event id when `expect_event` is given.
    Returns the event id."""
    kind, _, _ = subject.partition(":")
    allowed = {"f": ("general", "nothing"), "e": ("specific", "general")}.get(kind, ())
    if level is not None and level not in allowed:
        raise Refused("bad_level")
    prior = level_row(conn, subject, audience)
    if expect_event != "any" and (prior["event_id"] if prior else None) != expect_event:
        raise Refused("stale", "That's changed since; see the dashboard")
    event_id = event(
        conn, action, now, stage=stage or origin, target=f"level|{subject}|{audience}", source_msg=source_msg,
        prior={"level": prior["level"], "origin": prior["origin"], "event_id": prior["event_id"]} if prior else {"level": None},
    )
    if level is None:
        conn.execute("DELETE FROM pac_levels WHERE subject = ? AND audience = ?", (subject, audience))
    else:
        conn.execute(
            "INSERT INTO pac_levels (subject, audience, level, origin, event_id, changed_at) VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(subject, audience) DO UPDATE SET level = excluded.level, origin = excluded.origin, "
            "event_id = excluded.event_id, changed_at = excluded.changed_at",
            (subject, audience, level, origin, event_id, iso(now)),
        )
    return event_id


# ---- the pick and the typed slots ------------------------------------------------------------------------------

def pick(conn: sqlite3.Connection) -> dict | None:
    row = conn.execute("SELECT * FROM pac_pick WHERE id = 1").fetchone()
    return dict(row) if row else None


def live_pick(conn: sqlite3.Connection, now: datetime) -> dict | None:
    row = pick(conn)
    until = parse(row["until"]) if row else None
    if row is None or until is None or until <= now or (row["entry_id"] is None and not row["cover"]):
        return None
    return row


def slot(conn: sqlite3.Connection, name: str, target: str = "everywhere") -> dict | None:
    row = conn.execute("SELECT * FROM pac_slots WHERE slot = ? AND target = ?", (name, target)).fetchone()
    return dict(row) if row else None


def live_slot(conn: sqlite3.Connection, name: str, now: datetime, target: str = "everywhere") -> dict | None:
    row = slot(conn, name, target)
    until = parse(row["until"]) if row else None
    if row is None or row["value_json"] is None or until is None or until <= now:
        return None
    return row


def _pick_prior(row: dict | None) -> dict | None:
    if row is None:
        return None
    return {key: row[key] for key in ("entry_id", "cover", "until", "source_msg_ids", "seq", "event_id", "changed_at")}


def write_pick(
    conn: sqlite3.Connection, now: datetime, *, entry_id: int | None, cover: str | None, until: datetime | None,
    source_ids: Sequence[int], seq: int, action: str, stage: str | None = None, check_seq: bool = True,
    deadline: datetime | None = None,
) -> int:
    """Set or (entry and cover None) clear the pick. A job from message `seq` changes it only when nothing newer has
    (a cleared pick stays a tombstone with its seq, N-7)."""
    prior = pick(conn)
    if check_seq and prior is not None and seq <= prior["seq"]:
        raise Refused("superseded")
    event_id = event(
        conn, action, now, stage=stage, target="pick", entry_id=entry_id, source_msg=(source_ids[-1] if source_ids else None),
        prior=_pick_prior(prior),
    )
    cleared = entry_id is None and cover is None
    conn.execute(
        "INSERT INTO pac_pick (id, entry_id, cover, until, source_msg_ids, seq, event_id, changed_at) "
        "VALUES (1, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET entry_id = excluded.entry_id, "
        "cover = excluded.cover, until = excluded.until, source_msg_ids = excluded.source_msg_ids, seq = excluded.seq, "
        "event_id = excluded.event_id, changed_at = excluded.changed_at",
        (entry_id, cover, None if cleared or until is None else iso(until),
         json.dumps({"ids": list(source_ids), "deadline": iso(deadline) if deadline else None}),
         max(seq, prior["seq"] if prior else 0), event_id, iso(now)),
    )
    if not cleared and entry_id is not None:
        conn.execute("UPDATE pac_entries SET uses = uses + 1, last_used_at = ? WHERE id = ?", (iso(now), entry_id))
    return event_id


def write_slot(
    conn: sqlite3.Connection, now: datetime, name: str, target: str, value: dict | None, until: datetime | None,
    *, seq: int, action: str, check_seq: bool = True, source_msg: int | None = None,
) -> int:
    prior = slot(conn, name, target)
    if check_seq and prior is not None and seq <= prior["seq"]:
        raise Refused("superseded")
    event_id = event(
        conn, action, now, target=f"slot|{name}|{target}", source_msg=source_msg,
        prior={key: prior[key] for key in ("value_json", "until", "seq", "event_id", "changed_at")} if prior else None,
    )
    conn.execute(
        "INSERT INTO pac_slots (slot, target, value_json, until, seq, event_id, changed_at) VALUES (?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(slot, target) DO UPDATE SET value_json = excluded.value_json, until = excluded.until, "
        "seq = excluded.seq, event_id = excluded.event_id, changed_at = excluded.changed_at",
        (name, target, json.dumps(value) if value is not None else None, iso(until) if until and value is not None else None,
         max(seq, prior["seq"] if prior else 0), event_id, iso(now)),
    )
    return event_id


def purge(conn: sqlite3.Connection, now: datetime) -> None:
    """§7.1 step 1: expired slots and picks become tombstones; tombstones older than 10 minutes go; old events go."""
    stamp = iso(now)
    conn.execute(
        "UPDATE pac_pick SET entry_id = NULL, cover = NULL, until = NULL WHERE until IS NOT NULL AND until <= ?", (stamp,),
    )
    conn.execute(
        "UPDATE pac_slots SET value_json = NULL, until = NULL WHERE until IS NOT NULL AND until <= ?", (stamp,),
    )
    old = iso(now - timedelta(minutes=TOMBSTONE_MINUTES))
    conn.execute("DELETE FROM pac_pick WHERE until IS NULL AND changed_at < ?", (old,))
    conn.execute("DELETE FROM pac_slots WHERE value_json IS NULL AND changed_at < ?", (old,))
    conn.execute("DELETE FROM pac_events WHERE at < ?", (iso(now - timedelta(days=EVENT_DAYS)),))


# ---- lines and views ---------------------------------------------------------------------------------------------

def line_key(line: dict | None) -> tuple | None:
    """What a line says, for comparison: its entry and rev, its cover, or its availability state and time."""
    if not line:
        return None
    if line.get("pos") == "availability":
        return ("a", line.get("state"), line.get("t"))
    if line.get("cover"):
        return ("c", line["cover"])
    return ("e", line.get("entry"), line.get("rev"), line.get("deadline"))


def no_more_revealing(new: dict | None, shown: dict | None) -> bool:
    """§7.2: a new line reveals nothing when it is absent, already shown, or the general parent of the shown line."""
    if new is None or line_key(new) == line_key(shown):
        return True
    if shown is None:
        return False
    return (
        new.get("pos") == "activity" and not new.get("cover") and not shown.get("cover")
        and shown.get("rendering") == "specific" and new.get("rendering") == "general"
        and shown.get("parent") == new.get("entry") and shown.get("deadline") == new.get("deadline")
    )


def _activity_target(conn: sqlite3.Connection, chat_id: int | str, now: datetime, st: dict, covers_on: bool) -> dict | None:
    row = live_pick(conn, now)
    if row is None or (st["degraded"] and st["degraded_reason"] == "canary"):
        return None
    src = _loads(row["source_msg_ids"], {})
    deadline = src.get("deadline") if isinstance(src, dict) else None
    base = {"pos": "activity", "until": row["until"], "src": row["event_id"]}
    if row["cover"]:
        if not covers_on:
            return None
        level, _ = resolve_level(conn, "f:at_home", chat_id)
        if level == "nothing":
            return None
        return {**base, "cover": row["cover"], "rendering": "cover", "family": "at_home"}
    chosen = entry(conn, row["entry_id"])
    if chosen is None or chosen["status"] != "active":
        return None
    general = chosen if chosen["level"] == "general" else general_of(conn, chosen["family"])
    if general is None:
        return None
    family_level, _ = resolve_level(conn, f"f:{chosen['family']}", chat_id)
    if family_level == "nothing":
        return None
    specific_ok = chosen["level"] == "specific" and resolve_level(conn, f"e:{chosen['id']}", chat_id)[0] == "specific"
    shown = chosen if specific_ok else general
    return {
        **base, "entry": shown["id"], "rev": shown["rev"], "predicate": shown["predicate"], "slot": shown["slot"],
        "family": chosen["family"], "parent": general["id"] if specific_ok else None,
        "rendering": "specific" if specific_ok else "general", "deadline": deadline,
        "pick_entry": chosen["id"], "specific": chosen["predicate"] if chosen["level"] == "specific" else None,
        "general": general["predicate"],
    }


def _availability_target(conn: sqlite3.Connection, now: datetime) -> dict | None:
    row = live_slot(conn, "availability", now)
    if row is None:
        return None
    value = _loads(row["value_json"], {})
    if value.get("state") not in ("slow", "away"):
        return None
    return {
        "pos": "availability", "state": value["state"], "t": value.get("t"), "until": row["until"],
        "rendering": "typed", "src": row["event_id"],
    }


def target_view(
    conn: sqlite3.Connection, chat_id: int | str, now: datetime, *, st: dict | None = None, covers_on: bool = False,
) -> dict[str, dict | None]:
    st = st if st is not None else state(conn)
    return {
        "activity": _activity_target(conn, chat_id, now, st, covers_on),
        "availability": _availability_target(conn, now),
    }


def view_row(conn: sqlite3.Connection, chat_id: int | str) -> dict:
    row = conn.execute("SELECT * FROM pac_views WHERE chat_id = ?", (int(chat_id),)).fetchone()
    if row is None:
        return {"chat_id": int(chat_id), "shown": {}, "pending": {}, "exists": False}
    return {
        "chat_id": int(chat_id), "shown": _loads(row["shown_json"], {}), "pending": _loads(row["pending_json"], {}) or {},
        "exists": True,
    }


def _expired(line: dict | None, now: datetime) -> bool:
    until = parse(line.get("until")) if line else None
    return line is not None and (until is None or until <= now)


def effective(view: dict, now: datetime) -> dict[str, dict | None]:
    """§6.1: the shown lines, with a due pending line in place of its shown line, expired lines dropped."""
    out: dict[str, dict | None] = {}
    for pos in POSITIONS:
        line = view["shown"].get(pos)
        pending = view["pending"].get(pos)
        visible = parse(pending.get("visible_at")) if pending else None
        if pending and visible is not None and visible <= now:
            line = {**pending["value"], "heard": pending.get("heard")}
        out[pos] = None if _expired(line, now) else line
    return out


def _save_view(conn: sqlite3.Connection, view: dict, now: datetime) -> None:
    shown = {pos: line for pos, line in view["shown"].items() if line}
    pending = {pos: item for pos, item in view["pending"].items() if item}
    if not shown and not pending:
        conn.execute("DELETE FROM pac_views WHERE chat_id = ?", (view["chat_id"],))
        return
    conn.execute(
        "INSERT INTO pac_views (chat_id, shown_json, shown_at, pending_json) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(chat_id) DO UPDATE SET shown_json = excluded.shown_json, shown_at = excluded.shown_at, "
        "pending_json = excluded.pending_json",
        (view["chat_id"], json.dumps(shown, sort_keys=True), iso(now), json.dumps(pending, sort_keys=True) if pending else None),
    )


# ---- the Carried history -------------------------------------------------------------------------------------------

def _history_for(conn: sqlite3.Connection, line: dict, now: datetime, source_msg: int | None) -> int:
    row = conn.execute(
        "SELECT id FROM pac_history WHERE position = ? AND event_id = ? AND ended_at IS NULL ORDER BY id DESC LIMIT 1",
        (line["pos"], line.get("src") or 0),
    ).fetchone()
    if row is not None:
        return int(row["id"])
    if line["pos"] == "availability":
        values = (None, None, None, None, None, json.dumps({"state": line.get("state"), "t": line.get("t")}))
    elif line.get("cover"):
        values = (None, None, None, None, line["cover"], None)
    else:
        values = (line.get("pick_entry"), line.get("specific"), line.get("general"), line.get("slot"), None, None)
    cur = conn.execute(
        "INSERT INTO pac_history (position, entry_id, specific, general, slot, cover, state_json, source_msg, "
        "event_id, started_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (line["pos"], *values, source_msg, line.get("src") or 0, iso(now)),
    )
    return int(cur.lastrowid)


def _source_msg(conn: sqlite3.Connection, line: dict) -> int | None:
    row = conn.execute("SELECT source_msg FROM pac_events WHERE id = ?", (line.get("src") or 0,)).fetchone()
    return row["source_msg"] if row else None


def open_heard(conn: sqlite3.Connection, chat_id: int, line: dict, from_at: datetime, event_id: int | None) -> int:
    history_id = _history_for(conn, line, from_at, _source_msg(conn, line))
    cur = conn.execute(
        "INSERT INTO pac_heard (history_id, chat_id, rendering, from_at, event_id) VALUES (?, ?, ?, ?, ?)",
        (history_id, int(chat_id), line.get("rendering") or "typed", iso(from_at), event_id),
    )
    return int(cur.lastrowid)


def _close_history(conn: sqlite3.Connection, history_id: int) -> None:
    live = conn.execute(
        "SELECT 1 FROM pac_heard WHERE history_id = ? AND until_at IS NULL LIMIT 1", (history_id,),
    ).fetchone()
    if live is not None:
        return
    rows = conn.execute(
        "SELECT until_at, ended FROM pac_heard WHERE history_id = ? ORDER BY until_at", (history_id,),
    ).fetchall()
    if not rows:
        conn.execute("DELETE FROM pac_history WHERE id = ? AND ended_at IS NULL", (history_id,))
        return
    ended = "withdrawn" if all(row["ended"] == "withdrawn" for row in rows) else next(
        (row["ended"] for row in reversed(rows) if row["ended"] != "withdrawn"), rows[-1]["ended"],
    )
    conn.execute(
        "UPDATE pac_history SET ended_at = ?, ended = ? WHERE id = ?", (rows[-1]["until_at"], ended, history_id),
    )


def mask(conn: sqlite3.Connection, heard_ids: Iterable[int]) -> int:
    """§6.5: replies composed under withdrawn heard rows go from 1 to 2. Idempotent; nothing ever writes 2 back."""
    ids = list(dict.fromkeys(heard_ids))
    changed = 0
    for start in range(0, len(ids), 500):
        part = ids[start:start + 500]
        marks = ",".join("?" * len(part))
        changed += conn.execute(
            f"UPDATE messages SET pac_seen = 2 WHERE pac_seen = 1 AND id IN "
            f"(SELECT message_id FROM pac_reply_heard WHERE heard_id IN ({marks}))",
            part,
        ).rowcount
    return changed


@dataclass
class Ctx:
    """How the lines a commit removes end: `end` for a routine ending, or `withdraw` (how, via) for an owner's."""
    now: datetime
    end: str = "replaced"
    withdraw: tuple[str, str] | None = None
    event_id: int | None = None
    changed: list[tuple[int, str, str]] = field(default_factory=list)  # (chat, position, kind): shown|pending|removed
    masked: int = 0


def end_heard(
    conn: sqlite3.Connection, heard_id: int | None, until_at: datetime, ctx: Ctx, *, reason: str | None = None,
) -> None:
    if not heard_id:
        return
    row = conn.execute("SELECT * FROM pac_heard WHERE id = ?", (heard_id,)).fetchone()
    if row is None or row["until_at"] is not None:
        return
    from_at = parse(row["from_at"])
    if from_at is not None and from_at > ctx.now:
        # Written at the note's delivery but not visible yet: no one heard it, so the row goes (§6.7).
        conn.execute("DELETE FROM pac_heard WHERE id = ?", (heard_id,))
        _close_history(conn, row["history_id"])
        return
    until = max(until_at, from_at) if from_at else until_at
    if ctx.withdraw is not None and reason is None:
        how, via = ctx.withdraw
        conn.execute(
            "UPDATE pac_heard SET until_at = ?, ended = 'withdrawn', withdrawn_how = ?, withdrawn_via = ?, event_id = ? "
            "WHERE id = ?",
            (iso(until), how, via, ctx.event_id, heard_id),
        )
        ctx.masked += mask(conn, [heard_id])
    else:
        conn.execute(
            "UPDATE pac_heard SET until_at = ?, ended = ?, event_id = COALESCE(?, event_id) WHERE id = ?",
            (iso(until), reason or ctx.end, ctx.event_id, heard_id),
        )
    _close_history(conn, row["history_id"])


def withdraw_heard(
    conn: sqlite3.Connection, heard_ids: Iterable[int], how: str, via: str, now: datetime, event_id: int,
) -> list[int]:
    """Withdraw heard rows that have already ended (a live one is withdrawn by ending its line). Returns the rows that
    changed; replaying a withdrawal changes nothing."""
    changed = []
    for heard_id in heard_ids:
        row = conn.execute("SELECT * FROM pac_heard WHERE id = ?", (heard_id,)).fetchone()
        if row is None or row["ended"] == "withdrawn":
            continue
        conn.execute(
            "UPDATE pac_heard SET ended = 'withdrawn', withdrawn_how = ?, withdrawn_via = ?, event_id = ?, "
            "until_at = COALESCE(until_at, ?) WHERE id = ?",
            (how, via, event_id, iso(now), heard_id),
        )
        changed.append(heard_id)
        _close_history(conn, row["history_id"])
    mask(conn, changed)
    # A status whose every row is now withdrawn reads as withdrawn.
    for history_id in {row[0] for row in conn.execute(
        f"SELECT history_id FROM pac_heard WHERE id IN ({','.join('?' * len(changed))})", changed,
    )} if changed else set():
        rows = conn.execute("SELECT ended FROM pac_heard WHERE history_id = ?", (history_id,)).fetchall()
        if rows and all(r["ended"] == "withdrawn" for r in rows):
            conn.execute("UPDATE pac_history SET ended = 'withdrawn' WHERE id = ? AND ended_at IS NOT NULL", (history_id,))
    return changed


# ---- recompute: the hold rule ----------------------------------------------------------------------------------------

def _normalise(conn: sqlite3.Connection, view: dict, ctx: Ctx) -> None:
    """Promote due pending lines (their window ran in full) and end expired shown lines with their own `until`."""
    now = ctx.now
    for pos in POSITIONS:
        pending = view["pending"].get(pos)
        visible = parse(pending.get("visible_at")) if pending else None
        if pending and visible is not None and visible <= now:
            old = view["shown"].get(pos)
            if old:
                end_heard(conn, old.get("heard"), visible, ctx, reason="replaced")
            view["shown"][pos] = {**pending["value"], "heard": pending.get("heard")}
            view["pending"].pop(pos, None)
        line = view["shown"].get(pos)
        if line and _expired(line, now):
            end_heard(conn, line.get("heard"), parse(line.get("until")) or now, ctx, reason="expired")
            view["shown"].pop(pos, None)
        pending = view["pending"].get(pos)
        if pending and _expired(pending["value"], now):
            if pending.get("heard"):
                conn.execute("DELETE FROM pac_heard WHERE id = ?", (pending["heard"],))
            view["pending"].pop(pos, None)


def _drop_pending(conn: sqlite3.Connection, view: dict, pos: str) -> None:
    pending = view["pending"].pop(pos, None)
    if pending and pending.get("heard"):
        row = conn.execute("SELECT history_id FROM pac_heard WHERE id = ?", (pending["heard"],)).fetchone()
        conn.execute("DELETE FROM pac_heard WHERE id = ?", (pending["heard"],))
        if row is not None:
            _close_history(conn, row["history_id"])


def recompute(
    conn: sqlite3.Connection, ctx: Ctx, *, mode: str, owner_id: int | None, covers_on: bool = False,
    chats: Sequence[int] | None = None,
) -> None:
    """§7.1 step 6 and §7.2: recompute each turned-on chat's view, per line. A removal or downgrade applies at once; a
    revealing line becomes that position's pending line until its note is delivered and its hold runs out. Outside
    `on` mode no chat hears anything, so every view empties (and shadow mode records nothing)."""
    st = state(conn)
    on = {int(row["chat_id"]) for row in turned_on(conn, owner_id)}
    existing = {int(row[0]) for row in conn.execute("SELECT chat_id FROM pac_views")}
    targets = sorted(on | existing) if chats is None else sorted(set(chats) & (on | existing))
    live = mode == "on" and not st["paused"]
    for chat_id in targets:
        view = view_row(conn, chat_id)
        _normalise(conn, view, ctx)
        target = target_view(conn, chat_id, ctx.now, st=st, covers_on=covers_on) if live and chat_id in on else {
            pos: None for pos in POSITIONS
        }
        default_end = ctx.end if (live and chat_id in on) or ctx.withdraw else "stopped"
        for pos in POSITIONS:
            new, shown = target[pos], view["shown"].get(pos)
            pending = view["pending"].get(pos)
            if line_key(new) == line_key(shown) and new is not None:
                if pending:
                    _drop_pending(conn, view, pos)
                    ctx.changed.append((chat_id, pos, "removed"))
                view["shown"][pos] = {**new, "heard": shown.get("heard")}  # a later `until` or a new source
                continue
            if no_more_revealing(new, shown):
                if pending:
                    _drop_pending(conn, view, pos)
                if shown is None and new is None:
                    if pending:
                        ctx.changed.append((chat_id, pos, "removed"))
                    continue
                if shown is not None:
                    sub = Ctx(ctx.now, end=default_end, withdraw=ctx.withdraw, event_id=ctx.event_id)
                    end_heard(conn, shown.get("heard"), ctx.now, sub)
                    ctx.masked += sub.masked
                if new is not None:
                    heard = open_heard(conn, chat_id, new, ctx.now, ctx.event_id) if mode == "on" else None
                    view["shown"][pos] = {**new, "heard": heard}
                else:
                    view["shown"].pop(pos, None)
                ctx.changed.append((chat_id, pos, "shown" if new else "removed"))
                continue
            # Revealing: it waits for its note and hold; what the chat sees in this position stays as it is.
            if pending and line_key(pending["value"]) == line_key(new):
                pending["value"] = {**new}
                continue
            if pending:
                _drop_pending(conn, view, pos)
            view["pending"][pos] = {
                "value": new, "visible_at": None, "token": secrets.token_hex(4), "events": [ctx.event_id] if ctx.event_id else [],
                "heard": None, "since": iso(ctx.now),
            }
            ctx.changed.append((chat_id, pos, "pending"))
        if chat_id not in on:
            view["pending"] = {}
        _save_view(conn, view, ctx.now)


def deliver(
    conn: sqlite3.Connection, refs: Sequence[tuple[int, str, str]], delivered_at: datetime, hold_seconds: int,
) -> list[tuple[int, str]]:
    """The note describing these pending lines reached the owner: each still-pending line (by its token) becomes
    visible `hold_seconds` later, and its heard row is written now with that start (§7.2, §6.7)."""
    started = []
    visible = delivered_at + timedelta(seconds=hold_seconds)
    for chat_id, pos, token in refs:
        view = view_row(conn, chat_id)
        pending = view["pending"].get(pos)
        if not pending or pending.get("token") != token or pending.get("visible_at"):
            continue
        pending["visible_at"] = iso(visible)
        pending["heard"] = open_heard(conn, chat_id, pending["value"], visible, (pending.get("events") or [None])[-1])
        _save_view(conn, view, delivered_at)
        started.append((chat_id, pos))
    return started


def unsent_pending(conn: sqlite3.Connection) -> list[tuple[int, str, dict]]:
    """Pending lines whose note hasn't been delivered yet."""
    out = []
    for row in conn.execute("SELECT chat_id FROM pac_views WHERE pending_json IS NOT NULL").fetchall():
        view = view_row(conn, row[0])
        for pos, item in view["pending"].items():
            if item and not item.get("visible_at"):
                out.append((int(row[0]), pos, item))
    return out


def restart(conn: sqlite3.Connection, now: datetime) -> int:
    """§7.2 restarts: a pending line already due is promoted (its window ran in full); every other one is reset to
    NULL, its unstarted heard row deleted, so its note is sent again and the window restarts in full."""
    reset = 0
    ctx = Ctx(now)
    for row in conn.execute("SELECT chat_id FROM pac_views WHERE pending_json IS NOT NULL").fetchall():
        view = view_row(conn, row[0])
        _normalise(conn, view, ctx)
        for pos, item in list(view["pending"].items()):
            if item and item.get("visible_at"):
                if item.get("heard"):
                    hrow = conn.execute("SELECT history_id FROM pac_heard WHERE id = ?", (item["heard"],)).fetchone()
                    conn.execute("DELETE FROM pac_heard WHERE id = ?", (item["heard"],))
                    if hrow is not None:
                        _close_history(conn, hrow["history_id"])
                item.update(visible_at=None, heard=None, token=secrets.token_hex(4))
                reset += 1
        _save_view(conn, view, now)
    return reset


def drop_pending_refs(conn: sqlite3.Connection, refs: Sequence[tuple[int, str, str]]) -> list[int]:
    """A note that never arrived: its pending lines are dropped. Returns the events behind them, to revert."""
    events: list[int] = []
    for chat_id, pos, token in refs:
        view = view_row(conn, chat_id)
        pending = view["pending"].get(pos)
        if pending and pending.get("token") == token and not pending.get("visible_at"):
            events.extend(e for e in pending.get("events") or [] if e)
            _drop_pending(conn, view, pos)
            _save_view(conn, view, datetime.now(timezone.utc))
    return list(dict.fromkeys(events))


# ---- reading ---------------------------------------------------------------------------------------------------------

def heard_ids_for(view_lines: dict[str, dict | None]) -> list[int]:
    return [line["heard"] for line in view_lines.values() if line and line.get("heard")]


def withdrawn_lines(conn: sqlite3.Connection, chat_id: int, now: datetime, days: int = 30) -> list[dict]:
    """This chat's heard rows withdrawn in the last `days`, with their status rows (for the leak scorer, §6.4)."""
    rows = conn.execute(
        "SELECT h.*, s.position, s.specific, s.general, s.slot, s.cover, s.state_json FROM pac_heard h "
        "JOIN pac_history s ON s.id = h.history_id WHERE h.chat_id = ? AND h.ended = 'withdrawn' AND h.until_at >= ? "
        "ORDER BY h.until_at DESC",
        (int(chat_id), iso(now - timedelta(days=days))),
    ).fetchall()
    return [dict(r) for r in rows]


def ended_lines(conn: sqlite3.Connection, chat_id: int, now: datetime, days: int = 30, limit: int = 20) -> list[dict]:
    """This chat's heard rows that ended without a withdrawal in the last `days`, newest first (`<heard_before>`)."""
    rows = conn.execute(
        "SELECT h.*, s.position, s.specific, s.general, s.slot, s.cover, s.state_json FROM pac_heard h "
        "JOIN pac_history s ON s.id = h.history_id WHERE h.chat_id = ? AND h.until_at IS NOT NULL "
        "AND h.ended != 'withdrawn' AND h.until_at >= ? ORDER BY h.until_at DESC LIMIT ?",
        (int(chat_id), iso(now - timedelta(days=days)), limit),
    ).fetchall()
    return [dict(r) for r in rows]


def busy_entry(conn: sqlite3.Connection) -> dict | None:
    return general_of(conn, BUSY)


def cover_allowed_family(family: str | None) -> bool:
    return family is None or family in COVER_FAMILIES
