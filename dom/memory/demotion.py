"""Overnight upkeep of Always in mind (spec §6.2; owner decisions M2, M3).

Once a night, in the reflection window:

0. **Dom's own places leave the owner's pages** (owner decision F): a page an earlier move made from one of his
   place notes goes to his life page, where the note is (`migrate.move_dom_places`).
1. **Dated plans age out.** A plan whose `valid_until` day has passed becomes Past and leaves Always in mind: one
   `date_age` unit.
2. **Always in mind stays near its budget.** While its facts add up to more than `[memory] always_in_mind_tokens`
   (about 2,000 tokens), Dom moves the least-used facts he may move (`demote_policy = 'auto'`) to Recalled when
   needed, as one `auto_demote` unit the owner can review and undo. Each move is logged with a plain reason. Nothing is
   deleted, shortened or reworded.
3. **Facts the owner kept are asked about, never moved.** If it is still over, the stalest `ask` facts (the owner
   moved them back, or pinned them) get a card in the Inbox, at most three open at a time, and Always in mind stays
   over budget until the owner answers.

Undoing a move (a single "Keep in mind", or the whole unit) puts the fact back and makes it an `ask` fact
(`dom.memory.engine`), so Dom never moves it again on his own.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import calendar
import re
from datetime import date, datetime, timedelta, timezone, tzinfo
from typing import TYPE_CHECKING, Any

from dom.memory import db, engine
from dom.memory.migrate import dom_places, move_dom_places, tokens

if TYPE_CHECKING:
    from dom.telegram.handlers import App

log = logging.getLogger(__name__)
MAX_ASKS = 3
_MONTH = re.compile(r"\d{4}-\d{2}")
ASK_REASON = "Always in mind is over its budget; Dom would like to move this to Recalled when needed"


def hot_facts(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    return db.facts(conn, layers=("hot",))


def hot_tokens(conn: sqlite3.Connection) -> int:
    return sum(tokens(f["text"]) for f in hot_facts(conn))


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


def demote(conn: sqlite3.Connection, budget: int, now: datetime, zone: tzinfo | None = None) -> tuple[int, int]:
    """Bring Always in mind under `budget`: moves of `auto` facts, then cards for `ask` facts, all in one
    `auto_demote` unit the owner reviews and undoes as one. Returns (moved, asked)."""
    facts = hot_facts(conn)
    total = sum(tokens(f["text"]) for f in facts)
    unit: engine.Unit | None = None

    def the_unit() -> engine.Unit:
        nonlocal unit
        if unit is None:
            unit = engine.open_unit(conn, "auto_demote", "Overnight: kept Always in mind short",
                                    reason=f"Always in mind was {total} of {budget} tokens")
        return unit

    _close_stale_cards(conn, the_unit)
    if total <= budget:
        return 0, 0
    moved = 0
    for fact in sorted((f for f in facts if f["demote_policy"] == "auto"), key=_staleness):
        if total <= budget:
            break
        the_unit().set_layer(fact["id"], "warm", reason=_since(fact, now, zone))
        total -= tokens(fact["text"])
        moved += 1
    asked = 0
    if total > budget:
        asked = _ask(conn, [f for f in facts if f["demote_policy"] == "ask"], now, the_unit)
    return moved, asked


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
    dom_places: frozenset[str] = frozenset(),
) -> dict[str, int]:
    """The night's steps. `dom_places`: Dom's own places (`migrate.dom_places`), taken off the owner's pages first."""
    places = move_dom_places(conn, dom_places)
    aged = age_plans(conn, today)
    moved, asked = demote(conn, budget, now, zone)
    return {"aged": aged, "moved": moved, "asked": asked, "places": places}


async def run(app: App) -> None:
    """The nightly job (registered by `dom.memory.service.start` while layered memory is on)."""
    from dom.memory.service import ready
    from dom.owner_time import owner_today, owner_zone

    if not await ready(app):
        return
    own = await asyncio.to_thread(dom_places, app.home.root)
    result = await app.store.pac_tx(
        upkeep, owner_today(app), app.config.memory.always_in_mind_tokens, app.dispatch.now(),
        owner_zone(app.config), own,
    )
    if any(result.values()):
        log.info("layered memory upkeep: %(places)d of Dom's places moved to his page, %(aged)d plans aged, "
                 "%(moved)d moved down, %(asked)d asked", result)
