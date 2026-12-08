"""Overnight upkeep of Always in mind (spec §6.2; owner decisions M2, M3).

Once a night, in the reflection window:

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

import logging
import sqlite3
from datetime import date, datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

from dom.memory import db, engine
from dom.memory.migrate import tokens

if TYPE_CHECKING:
    from dom.telegram.handlers import App

log = logging.getLogger(__name__)
MAX_ASKS = 3
ASK_REASON = "Always in mind is over its budget; Dom would like to move this to Recalled when needed"


def hot_facts(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    return db.facts(conn, layers=("hot",))


def hot_tokens(conn: sqlite3.Connection) -> int:
    return sum(tokens(f["text"]) for f in hot_facts(conn))


def age_plans(conn: sqlite3.Connection, today: date) -> int:
    """Plans whose end day has passed: Past, out of Always in mind. Returns how many."""
    rows = conn.execute(
        "SELECT id, valid_until FROM memory_facts WHERE status = 'current' AND valid_until IS NOT NULL "
        "AND valid_until < ? ORDER BY id",
        (today.isoformat(),),
    ).fetchall()
    rows = [(fid, until) for fid, until in rows if _date(until) is not None and _date(until) < today]
    if not rows:
        return 0
    unit = engine.open_unit(conn, "date_age", "Plans whose day has passed")
    for fact_id, until in rows:
        unit.age_out(fact_id, reason=f"Date passed ({until}); moved to Past plans")
    engine.drop_if_empty(unit)
    return len(rows)


def _date(value: str) -> date | None:
    try:
        return date.fromisoformat(value[:10])
    except (TypeError, ValueError):
        return None


def _staleness(fact: dict[str, Any]) -> tuple:
    """Least used first: the oldest last use, then fewer uses, then Dom's own inferences before what someone said."""
    return (fact["last_used_at"] or fact["created_at"] or "", fact["use_count"], fact["voice"] != "inferred", fact["id"])


def _since(fact: dict[str, Any]) -> str:
    stamp = fact["last_used_at"] or fact["created_at"] or ""
    try:
        at = datetime.fromisoformat(stamp)
    except ValueError:
        return "Not mentioned in a while; still recalled when relevant"
    return f"Not mentioned since {at.day} {at:%B}; still recalled when relevant"


def demote(conn: sqlite3.Connection, budget: int, now: datetime) -> tuple[int, int]:
    """Bring Always in mind under `budget`: moves of `auto` facts, then cards for `ask` facts. Returns (moved,
    asked)."""
    facts = hot_facts(conn)
    total = sum(tokens(f["text"]) for f in facts)
    if total <= budget:
        return 0, 0
    moved = 0
    unit: engine.Unit | None = None
    for fact in sorted((f for f in facts if f["demote_policy"] == "auto"), key=_staleness):
        if total <= budget:
            break
        if unit is None:
            unit = engine.open_unit(conn, "auto_demote", "Overnight: kept Always in mind short",
                                    reason=f"Always in mind was {total} of {budget} tokens")
        unit.set_layer(fact["id"], "warm", reason=_since(fact))
        total -= tokens(fact["text"])
        moved += 1
    asked = 0
    if total > budget:
        asked = _ask(conn, [f for f in facts if f["demote_policy"] == "ask"], now)
    return moved, asked


def _ask(conn: sqlite3.Connection, candidates: list[dict[str, Any]], now: datetime) -> int:
    open_cards = {row[0] for row in conn.execute(
        "SELECT target_fact_id FROM memory_inbox WHERE kind = 'demote_ask' AND state = 'needs_owner'",
    )}
    room = MAX_ASKS - len(open_cards)
    if room <= 0:
        return 0
    stamp = now.astimezone(timezone.utc).isoformat()
    due = [f for f in candidates if f["id"] not in open_cards
           and (not f["demote_ask_snoozed_until"] or f["demote_ask_snoozed_until"] <= stamp)]
    chosen = sorted(due, key=_staleness)[:room]
    if not chosen:
        return 0
    unit = engine.open_unit(conn, "auto_demote", "Overnight: asked before moving facts you kept")
    for fact in chosen:
        unit.inbox_create("demote_ask", fact["text"], ASK_REASON, target_fact_id=fact["id"],
                          candidate_entity_id=fact["about_entity_id"])
    return len(chosen)


SNOOZE = timedelta(days=30)


def answer_ask(conn: sqlite3.Connection, inbox_id: int, move: bool, now: datetime) -> int:
    """The owner's answer to an ask card: "Move it" (to Recalled when needed) or "Keep in mind" (no new card about
    it for `SNOOZE`). One owner unit either way."""
    item = db.inbox_row(conn, inbox_id)
    if item is None or item["kind"] != "demote_ask" or item["state"] != "needs_owner":
        raise engine.Refused("not_an_open_ask")
    unit = engine.open_unit(conn, "owner", "Moved down, as you said" if move else "Kept in mind")
    if item["target_fact_id"] is not None and db.fact_row(conn, item["target_fact_id"]) is not None:
        if move:
            unit.set_layer(item["target_fact_id"], "warm", reason="You said Dom may move it")
        else:
            until = (now.astimezone(timezone.utc) + SNOOZE).isoformat()
            unit.set_policy(item["target_fact_id"], "ask", snoozed_until=until,
                            reason="You kept it in mind; Dom won't ask again for a month")
    unit.inbox_resolve(inbox_id, "resolved" if move else "dismissed")
    return unit.id


def upkeep(conn: sqlite3.Connection, today: date, budget: int, now: datetime) -> dict[str, int]:
    aged = age_plans(conn, today)
    moved, asked = demote(conn, budget, now)
    return {"aged": aged, "moved": moved, "asked": asked}


async def run(app: App) -> None:
    """The nightly job (registered by `dom.memory.service.start` while layered memory is on)."""
    from dom.memory.service import ready
    from dom.owner_time import owner_today

    if not await ready(app):
        return
    result = await app.store.pac_tx(
        upkeep, owner_today(app), app.config.memory.always_in_mind_tokens, app.dispatch.now(),
    )
    if any(result.values()):
        log.info("layered memory upkeep: %(aged)d plans aged, %(moved)d moved down, %(asked)d asked", result)
