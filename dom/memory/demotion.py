"""Overnight upkeep of Always in mind (spec §6.2; owner decisions M2, M3; v0.11.0 "in mind by importance").

Once a night, in the reflection window:

0. **Dom's own places leave the owner's pages** (owner decision F): a page an earlier move made from one of his
   place notes goes to his life page, where the note is (`migrate.move_dom_places`).
1. **Dated plans age out.** A plan whose `valid_until` day has passed becomes Past and leaves Always in mind: one
   `date_age` unit.
2. **Always in mind keeps what matters, with room to spare** (`tidy`), as one `auto_demote` unit the owner can review
   and undo, each move logged with a plain reason. Nothing is deleted, shortened or reworded.
   a. A fact nobody mentioned for `UNUSED` moves to Recalled when needed, even under budget, unless it is an
      owner-confirmed fact about the owner.
   b. Past the target (`TARGET_SHARE` of `[memory] always_in_mind_tokens`), the least important facts Dom may move
      (`demote_policy = 'auto'`) move down until it fits (`importance`), core facts (`_core`) last: the target
      yields when they alone are past it. The shared notes, all that groups and
      friends keep in mind, are left alone while they fit their part (`SHARED_HOT_TOKENS`).
   c. Still past the whole budget, the stalest `ask` facts (the owner moved them back, or pinned them) get a card in
      the Inbox, at most three open at a time, and Always in mind stays over until the owner answers.
   d. Facts Dom keeps recalling (`PROMOTE_USES` good matches within `PROMOTE_WITHIN`) move up, most important
      first, while they fit under the target, at most `MAX_UP` a night. (b) and (d) are one ranking, so a fact Dom
      keeps recalling can take the place of one nobody uses.

Undoing a move (a single "Keep in mind", or the whole unit) puts the fact back and makes it an `ask` fact
(`dom.memory.engine`), so Dom never moves it again on his own. `resort_once` runs the same selection once, on the
first start with this release, and starts the clock for (a) then.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import calendar
import re
from datetime import date, datetime, timedelta, timezone, tzinfo
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from dom.memory import db, engine
from dom.memory.migrate import SHARED_HOT_TOKENS, dom_place_lines, dom_places, move_dom_places, tokens
from dom.memory.prompt import shared_fact

if TYPE_CHECKING:
    from dom.telegram.handlers import App

log = logging.getLogger(__name__)
MAX_ASKS = 3
TARGET_SHARE = 0.65  # Always in mind is filled to about this share of its budget, never to the brim
UNUSED = timedelta(days=21)
PROMOTE_USES = 3
PROMOTE_WITHIN = timedelta(days=14)
MAX_UP = 5  # moves up a night: what Dom keeps in mind shifts a few facts at a time
UPS_KEY = "memory:in_mind_ups"  # {"day": the owner's day, "count": moves up made that day}, so a restart never adds more
ROOM_REASON = "Made room for what matters more; still recalled when relevant"
SINCE_KEY = "memory:in_mind_since"
PROFILE = "private/USER.md"  # when mentions of loaded facts started counting as use (`resort_once`)
_MONTH = re.compile(r"\d{4}-\d{2}")
ASK_REASON = "Always in mind is over its budget; Dom would like to move this to Recalled when needed"


def hot_facts(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    return db.facts(conn, layers=("hot",))


def age_plans(conn: sqlite3.Connection, today: date) -> int:
    """Plans whose end day has passed: Past, out of Always in mind. Returns how many. Not a `locked` plan, and not
    one the owner brought back by undoing its aging while its date is still the same (M3: he said no). A month
    (`2026-11`) ends on its last day; a date Dom can't read is left alone and logged."""
    rows = conn.execute(
        "SELECT f.id, f.valid_until FROM memory_facts f WHERE f.status = 'current' AND f.kind = 'plan' "
        "AND f.valid_until IS NOT NULL AND f.demote_policy != 'locked' AND NOT EXISTS ("
        "  SELECT 1 FROM memory_events e WHERE e.fact_id = f.id AND e.op = 'age_out' "
        "  AND e.undone_by_unit_id IS NOT NULL AND json_extract(e.before_json, '$.valid_until') = f.valid_until"
        ") ORDER BY f.id",
    ).fetchall()
    due = []
    for fact_id, until in rows:
        end = _end_day(until)
        if end is None:
            log.warning("layered memory: fact %s has an end date Dom can't read; left as it is", fact_id)
        elif end < today:
            due.append((fact_id, until))
    if not due:
        return 0
    unit = engine.open_unit(conn, "date_age", "Plans whose day has passed")
    for fact_id, until in due:
        unit.age_out(fact_id, reason=f"Date passed ({until}); moved to In the past")
    engine.drop_if_empty(unit)
    return len(due)


def _end_day(value: str) -> date | None:
    """The last day a `valid_until` covers: a day as it is, a month to its last day."""
    try:
        return date.fromisoformat(value[:10])
    except (TypeError, ValueError):
        pass
    if isinstance(value, str) and _MONTH.fullmatch(value):
        year, month = int(value[:4]), int(value[5:7])
        if 1 <= month <= 12:
            return date(year, month, calendar.monthrange(year, month)[1])
    return None


def _when(stamp: str | None) -> datetime | None:
    """A stored time as an aware datetime (a naive one is UTC), or None when it can't be read."""
    if not stamp:
        return None
    try:
        at = datetime.fromisoformat(stamp)
    except (TypeError, ValueError):
        return None
    return at if at.tzinfo is not None else at.replace(tzinfo=timezone.utc)


def _staleness(fact: dict[str, Any]) -> tuple:
    """Least used first: the oldest last use, then fewer uses, then Dom's own inferences before what someone said."""
    at = _when(fact["last_used_at"] or fact["created_at"])
    return (at or datetime.min.replace(tzinfo=timezone.utc), fact["use_count"], fact["voice"] != "inferred", fact["id"])


def _since(fact: dict[str, Any], now: datetime, zone: tzinfo | None = None) -> str:
    """The move's reason, in the owner's own days; the year only when it isn't this one."""
    at = _when(fact["last_used_at"] or fact["created_at"])
    if at is None:
        return "Not mentioned in a while; still recalled when relevant"
    local, today = at.astimezone(zone or timezone.utc), now.astimezone(zone or timezone.utc)
    day = f"{local.day} {local:%B}" + (f" {local.year}" if local.year != today.year else "")
    return f"Not mentioned since {day}; still recalled when relevant"


def target(budget: int) -> int:
    """How full Always in mind is kept: room to spare for what the day brings."""
    return int(budget * TARGET_SHARE)


def profile_facts(conn: sqlite3.Connection) -> frozenset[int]:
    """Facts moved over from the owner's profile (`private/USER.md`), which was read on every turn: core, like a
    fact the owner confirmed. A fact that replaced one (reworded in a chat, or merged) is one too: the rule still
    stands, in new words."""
    return frozenset(row[0] for row in conn.execute(
        "WITH RECURSIVE profile(id) AS ("
        "  SELECT fact_id FROM memory_fact_sources WHERE excerpt = ? OR excerpt LIKE ? "
        "  UNION SELECT f.superseded_by_fact_id FROM memory_facts f JOIN profile p ON f.id = p.id "
        "  WHERE f.superseded_by_fact_id IS NOT NULL"
        ") SELECT id FROM profile",
        (PROFILE, f"{PROFILE} %"),
    ))


def importance(
    fact: dict[str, Any], now: datetime, owner_page: int | None = None, profile: frozenset[int] = frozenset(),
) -> float:
    """How much a fact matters to keep in mind: about the owner or in the shared notes (all that other chats keep in
    mind), confirmed by the owner or from their profile (or at least said by them), and used, often and lately.
    Dom's own inferences count least."""
    score = {"owner": 2.0, "topic": 2.0, "project": 1.0, "goal": 1.0}.get(fact["entity_kind"], 0.0)
    if fact["confirmed_by_owner"] or fact["id"] in profile:
        score += 3
    elif fact["source_kind"] == "owner" or (fact["said_by_entity_id"] is not None
                                            and fact["said_by_entity_id"] == owner_page):
        score += 1
    if fact["voice"] == "inferred":
        score -= 1
    score += min(int(fact["use_count"] or 0), 8) / 4  # recall counts loosely: use adds up to 2, never outweighs who
    at = _when(fact["last_used_at"] or fact["created_at"])
    if at is not None:
        days = (now - at).days
        score += 2 if days <= 7 else 1 if days <= 30 else 0
    return score


def _core(fact: dict[str, Any], profile: frozenset[int]) -> bool:
    """What the owner confirmed about themselves, or their profile said: kept in mind even when nobody mentions it."""
    return (bool(fact["confirmed_by_owner"]) or fact["id"] in profile) and fact["entity_kind"] == "owner"


def _since_start(conn: sqlite3.Connection) -> datetime | None:
    row = conn.execute("SELECT value FROM kv WHERE key = ?", (SINCE_KEY,)).fetchone()
    return _when(row[0]) if row else None


def _unused(fact: dict[str, Any], now: datetime, start: datetime | None) -> bool:
    at = _when(fact["last_used_at"] or fact["created_at"])
    if at is None:
        return False
    if start is not None and start > at:
        at = start
    return now - at >= UNUSED


def tidy(
    conn: sqlite3.Connection, budget: int, now: datetime, zone: tzinfo | None = None, *,
    label: str = "Overnight: kept Always in mind to what matters",
) -> tuple[int, int, int]:
    """Keep Always in mind to what matters, under `target(budget)`: moves down and up of `auto` facts, then cards for
    `ask` facts past the whole budget, all in one `auto_demote` unit the owner reviews and undoes as one. Returns
    (moved down, asked, moved up)."""
    facts = hot_facts(conn)
    owner = db.find_entity(conn, "owner", "owner")
    owner_page = int(owner["id"]) if owner else None
    profile = profile_facts(conn)
    total = sum(tokens(f["text"]) for f in facts)
    goal = target(budget)
    unit: engine.Unit | None = None

    def the_unit() -> engine.Unit:
        nonlocal unit
        if unit is None:
            unit = engine.open_unit(conn, "auto_demote", label,
                                    reason=f"Always in mind was {total} of {budget} tokens; aiming for about {goal}")
        return unit

    _close_stale_cards(conn, the_unit)
    start = _since_start(conn)
    movable = [f for f in facts if f["demote_policy"] == "auto"]
    moved: set[int] = set()

    def move_down(fact: dict[str, Any], reason: str) -> None:
        nonlocal total
        the_unit().set_layer(fact["id"], "warm", reason=reason)
        total -= tokens(fact["text"])
        moved.add(fact["id"])

    for fact in sorted(movable, key=_staleness):
        if not _core(fact, profile) and _unused(fact, now, start):
            move_down(fact, _since(fact, now, zone))
    # What stays and what comes up is one ranking: the most important fill the target, the facts already in mind
    # winning ties, and a fact Dom keeps recalling can take the place of one nobody uses. The shared notes are all
    # that groups and friends keep in mind: room is made elsewhere while they fit their part.
    owner_chat = str(owner["telegram_user_id"]) if owner and owner["telegram_user_id"] is not None else ""
    in_block = {f["id"] for f in facts if f["id"] not in moved and shared_fact(f, owner_chat)}
    shared = sum(tokens(f["text"]) for f in facts if f["id"] in in_block)
    pool = [f for f in movable if f["id"] not in moved and (f["id"] not in in_block or shared > SHARED_HOT_TOKENS)]
    window = (now - PROMOTE_WITHIN).astimezone(timezone.utc).isoformat()
    conn.execute("DELETE FROM memory_fact_uses WHERE used_at < ?", (window,))
    recent = db.recent_uses(conn, window)
    candidates = [f for f in db.facts(conn, layers=("warm",))
                  if f["demote_policy"] == "auto" and recent.get(f["id"], 0) >= PROMOTE_USES]
    room = goal - (total - sum(tokens(f["text"]) for f in pool))
    keep: set[int] = set()
    day = now.astimezone(zone or timezone.utc).date().isoformat()
    ups = _ups_today(conn, day)
    before = ups
    # Core facts rank ahead of the rest, and the target is soft for them: one already in mind stays even when the
    # core alone is past it (the whole budget still asks the owner).
    for fact in sorted([*pool, *candidates], key=lambda f: (
            not _core(f, profile), -importance(f, now, owner_page, profile), f["layer"] != "hot", f["id"])):
        coming = fact["layer"] != "hot"
        size = tokens(fact["text"])
        if (size <= room or (_core(fact, profile) and not coming)) and not (coming and ups >= MAX_UP):
            keep.add(fact["id"])
            room -= size
            ups += coming
    for fact in sorted((f for f in pool if f["id"] not in keep),
                       key=lambda f: (importance(f, now, owner_page, profile), _staleness(f))):
        move_down(fact, ROOM_REASON)
    asked = 0
    if total > budget:
        asked = _ask(conn, [f for f in facts if f["demote_policy"] == "ask"], now, the_unit)
    promoted = 0
    for fact in sorted((f for f in candidates if f["id"] in keep),
                       key=lambda f: (-importance(f, now, owner_page, profile), f["id"])):
        the_unit().set_layer(fact["id"], "hot",
                             reason=f"Recalled {recent[fact['id']]} times lately, so Dom keeps it in mind")
        total += tokens(fact["text"])
        promoted += 1
    if ups != before:
        conn.execute(
            "INSERT INTO kv (key, value, updated_at) VALUES (?, ?, ?) ON CONFLICT(key) DO UPDATE SET "
            "value = excluded.value, updated_at = excluded.updated_at",
            (UPS_KEY, json.dumps({"day": day, "count": ups}), db.now()),
        )
    return len(moved), asked, promoted


def _ups_today(conn: sqlite3.Connection, day: str) -> int:
    row = conn.execute("SELECT value FROM kv WHERE key = ?", (UPS_KEY,)).fetchone()
    try:
        stored = json.loads(row[0]) if row else {}
    except ValueError:
        stored = {}
    return int(stored.get("count") or 0) if isinstance(stored, dict) and stored.get("day") == day else 0


def resort_once(
    conn: sqlite3.Connection, budget: int, now: datetime, zone: tzinfo | None = None,
) -> dict[str, int] | None:
    """The one-time re-sort on the first start with this release: the nightly selection, as one undoable unit, and
    the start of the clock for facts nobody mentions (old dates from the move must not empty Always in mind on the
    first night). None when it has run before."""
    if conn.execute("SELECT 1 FROM kv WHERE key = ?", (SINCE_KEY,)).fetchone():
        return None
    conn.execute("INSERT INTO kv (key, value, updated_at) VALUES (?, ?, ?)", (SINCE_KEY, now.isoformat(), db.now()))
    moved, asked, promoted = tidy(conn, budget, now, zone,
                                  label="One-time re-sort: Always in mind keeps what matters most")
    return {"moved": moved, "asked": asked, "promoted": promoted}


def _open_cards(conn: sqlite3.Connection) -> list[tuple[int, int | None]]:
    return [(int(r[0]), r[1]) for r in conn.execute(
        "SELECT id, target_fact_id FROM memory_inbox WHERE kind = 'demote_ask' AND state = 'needs_owner' ORDER BY id",
    )]


def _close_stale_cards(conn: sqlite3.Connection, the_unit) -> int:
    """Close each open ask card that no longer applies (its fact gone, already out of Always in mind, no longer
    current, or no longer an `ask` fact), so it doesn't hold one of the three slots."""
    closed = 0
    for card, target in _open_cards(conn):
        fact = db.fact_row(conn, target) if target is not None else None
        if fact is None or fact["layer"] != "hot" or fact["status"] != "current" or fact["demote_policy"] != "ask":
            the_unit().inbox_resolve(card, "dismissed")
            closed += 1
    return closed


def _ask(conn: sqlite3.Connection, candidates: list[dict[str, Any]], now: datetime, the_unit) -> int:
    cards = _open_cards(conn)
    room = MAX_ASKS - len(cards)
    if room <= 0:
        return 0
    asked_about = {target for _, target in cards}
    due = [f for f in candidates if f["id"] not in asked_about and _snooze_over(f, now)]
    chosen = sorted(due, key=_staleness)[:room]
    for fact in chosen:
        the_unit().inbox_create("demote_ask", fact["text"], ASK_REASON, target_fact_id=fact["id"],
                                candidate_entity_id=fact["about_entity_id"])
    return len(chosen)


def _snooze_over(fact: dict[str, Any], now: datetime) -> bool:
    until = _when(fact["demote_ask_snoozed_until"])
    return until is None or until <= now


SNOOZE = timedelta(days=30)


def answer_ask(conn: sqlite3.Connection, inbox_id: int, move: bool, now: datetime) -> int:
    """The owner's answer to an ask card: "Move it" (to Recalled when needed) or "Keep in mind" (no new card about
    it for `SNOOZE`). One owner unit either way."""
    item = db.inbox_row(conn, inbox_id)
    if item is None or item["kind"] != "demote_ask" or item["state"] != "needs_owner":
        raise engine.Refused("not_an_open_ask")
    unit = engine.open_unit(conn, "owner", "Moved down, as you said" if move else "Kept in mind")
    fact = db.fact_row(conn, item["target_fact_id"]) if item["target_fact_id"] is not None else None
    if fact is not None:
        if move:
            if fact["layer"] == "hot" and fact["status"] == "current":  # otherwise it has moved already
                unit.set_layer(fact["id"], "warm", reason="You said Dom may move it")
        else:
            until = (now.astimezone(timezone.utc) + SNOOZE).isoformat()
            policy = "locked" if fact["demote_policy"] == "locked" else "ask"  # never lower a lock
            unit.set_policy(fact["id"], policy, snoozed_until=until,
                            reason="You kept it in mind; Dom won't ask again for a month")
    unit.inbox_resolve(inbox_id, "resolved" if move else "dismissed")
    return unit.id


def upkeep(
    conn: sqlite3.Connection, today: date, budget: int, now: datetime, zone: tzinfo | None = None,
    dom_places: Mapping[str, frozenset[str]] | None = None,
) -> dict[str, int]:
    """The night's steps. `dom_places`: Dom's own places and what their notes hold (`migrate.dom_place_lines`), taken
    off the owner's pages first."""
    places = move_dom_places(conn, dom_places or {})
    aged = age_plans(conn, today)
    moved, asked, promoted = tidy(conn, budget, now, zone)
    return {"aged": aged, "moved": moved, "asked": asked, "places": places, "promoted": promoted}


async def run(app: App) -> None:
    """The nightly job (registered by `dom.memory.service.start` while layered memory is on)."""
    from dom.memory.service import ready
    from dom.owner_time import owner_today, owner_zone

    if not await ready(app):
        return
    own = await asyncio.to_thread(lambda: dom_place_lines(app.home.root, dom_places(app.home.root)))
    result = await app.store.pac_tx(
        upkeep, owner_today(app), app.config.memory.always_in_mind_tokens, app.dispatch.now(),
        owner_zone(app.config), own,
    )
    if any(result.values()):
        log.info("layered memory upkeep: %(places)d of Dom's places moved to his page, %(aged)d plans aged, "
                 "%(moved)d moved down, %(promoted)d moved up, %(asked)d asked", result)
