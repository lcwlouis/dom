"""Overnight upkeep (spec §6.2, M2, M3): plans age out, Always in mind is kept near its budget by logged, undoable
moves of the least-used facts, and a fact the owner moved back is asked about, never moved again."""

from datetime import date, datetime, timedelta, timezone

import pytest

from dom.memory import db, demotion, engine
from dom.memory.migrate import tokens
from dom.store import Store

OWNER = 7
NOW = datetime(2026, 12, 9, 2, 0, tzinfo=timezone.utc)
TODAY = date(2026, 12, 9)


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path, owner_id=OWNER)
    yield s
    s.close()


def tx(store, fn):
    with store._tx() as conn:
        return fn(conn)


def add(store, text, *, used, layer="hot", policy="auto", voice="said", until=None, uses=0):
    def run(conn):
        unit = engine.open_unit(conn, "owner", "seed")
        fact_id = unit.add(db.owner_entity(conn, OWNER), text, voice=voice, source_kind="owner", layer=layer,
                           policy=policy, valid_until=until, kind="plan" if until else "fact",
                           last_used_at=used.isoformat())
        conn.execute("UPDATE memory_facts SET use_count = ? WHERE id = ?", (uses, fact_id))
        return fact_id
    return tx(store, run)


def row(store, fact_id):
    return db.fact_row(store._conn, fact_id)


def test_past_plans_age_out_as_one_unit(store):
    old = add(store, "Haircut booked", used=NOW, until="2026-12-01")
    future = add(store, "Trip to Japan", used=NOW, until="2027-04-30")
    result = tx(store, lambda c: demotion.upkeep(c, TODAY, 10_000, NOW))
    assert result["aged"] == 1
    assert (row(store, old)["status"], row(store, old)["layer"]) == ("past", "warm")
    assert row(store, future)["status"] == "current"
    reason = store._conn.execute("SELECT reason FROM memory_events WHERE op = 'age_out'").fetchone()[0]
    assert reason == "Date passed (2026-12-01); moved to Past plans"
    assert tx(store, lambda c: demotion.upkeep(c, TODAY, 10_000, NOW))["aged"] == 0


def test_under_budget_nothing_moves(store):
    add(store, "Allergic to peanuts", used=NOW)
    assert tx(store, lambda c: demotion.upkeep(c, TODAY, 2000, NOW)) == {"aged": 0, "moved": 0, "asked": 0}
    assert store._conn.execute("SELECT COUNT(*) FROM memory_change_units WHERE actor = 'auto_demote'").fetchone()[0] == 0


def test_over_budget_the_least_used_move_down_with_a_reason_never_reworded(store):
    fresh = add(store, "Fresh fact " + "a" * 80, used=NOW - timedelta(days=1), uses=5)
    stale = add(store, "Stale fact " + "b" * 80, used=datetime(2026, 11, 9, tzinfo=timezone.utc))
    inferred = add(store, "Inferred " + "c" * 80, used=NOW - timedelta(days=1), voice="inferred", uses=5)
    budget = tokens(row(store, fresh)["text"]) + 1
    result = tx(store, lambda c: demotion.upkeep(c, TODAY, budget, NOW))
    assert result["moved"] == 2
    assert row(store, stale)["layer"] == "warm" and row(store, inferred)["layer"] == "warm"
    assert row(store, fresh)["layer"] == "hot"
    assert row(store, stale)["text"] == "Stale fact " + "b" * 80
    units = store._conn.execute("SELECT id FROM memory_change_units WHERE actor = 'auto_demote'").fetchall()
    assert len(units) == 1  # one reviewable unit
    reasons = [r[0] for r in store._conn.execute("SELECT reason FROM memory_events WHERE op = 'demote' ORDER BY id")]
    assert reasons[0] == "Not mentioned since 9 November; still recalled when relevant"


def test_keep_in_mind_then_dom_asks_instead_of_moving_it_again(store):
    """The M3 Dev check, as a test: lower the budget, upkeep moves a fact, Keep in mind, upkeep again asks."""
    fact = add(store, "Walks after lunch " + "x" * 60, used=datetime(2026, 10, 1, tzinfo=timezone.utc))
    tx(store, lambda c: demotion.upkeep(c, TODAY, 5, NOW))
    assert row(store, fact)["layer"] == "warm"
    event = store._conn.execute("SELECT id FROM memory_events WHERE op = 'demote'").fetchone()[0]
    tx(store, lambda c: engine.undo_demotion(c, event))
    assert (row(store, fact)["layer"], row(store, fact)["demote_policy"]) == ("hot", "ask")
    result = tx(store, lambda c: demotion.upkeep(c, TODAY, 5, NOW + timedelta(days=1)))
    assert result == {"aged": 0, "moved": 0, "asked": 1}
    assert row(store, fact)["layer"] == "hot"
    card = store._conn.execute("SELECT id, kind, state, target_fact_id FROM memory_inbox").fetchone()
    assert tuple(card)[1:] == ("demote_ask", "needs_owner", fact)
    # no second card while one is open
    assert tx(store, lambda c: demotion.upkeep(c, TODAY, 5, NOW + timedelta(days=2)))["asked"] == 0
    # Keep in mind on the card: snoozed, no new card for a month
    tx(store, lambda c: demotion.answer_ask(c, card[0], False, NOW + timedelta(days=2)))
    assert row(store, fact)["layer"] == "hot"
    assert tx(store, lambda c: demotion.upkeep(c, TODAY, 5, NOW + timedelta(days=3)))["asked"] == 0
    assert tx(store, lambda c: demotion.upkeep(c, TODAY, 5, NOW + timedelta(days=40)))["asked"] == 1
    card = store._conn.execute("SELECT id FROM memory_inbox WHERE state = 'needs_owner'").fetchone()[0]
    tx(store, lambda c: demotion.answer_ask(c, card, True, NOW + timedelta(days=40)))
    assert row(store, fact)["layer"] == "warm"


def test_at_most_three_ask_cards(store):
    for n in range(5):
        add(store, f"Kept fact {n} " + "y" * 60, used=NOW - timedelta(days=n), policy="ask")
    assert tx(store, lambda c: demotion.upkeep(c, TODAY, 5, NOW))["asked"] == demotion.MAX_ASKS


def test_undoing_the_whole_overnight_unit_also_makes_dom_ask(store):
    fact = add(store, "Old fact " + "z" * 60, used=datetime(2026, 10, 1, tzinfo=timezone.utc))
    tx(store, lambda c: demotion.upkeep(c, TODAY, 5, NOW))
    unit = store._conn.execute("SELECT id FROM memory_change_units WHERE actor = 'auto_demote'").fetchone()[0]
    tx(store, lambda c: engine.undo_unit(c, unit))
    assert (row(store, fact)["layer"], row(store, fact)["demote_policy"]) == ("hot", "ask")
    assert tx(store, lambda c: demotion.upkeep(c, TODAY, 5, NOW))["moved"] == 0


async def test_the_nightly_job_is_registered_only_with_layered_memory(make_app):
    from dom.memory import service

    app = make_app()
    await service.start(app)
    assert "layered-memory" not in app.dispatch.jobs._jobs
    app.config = app.config.model_copy(update={"memory": app.config.memory.model_copy(update={"layered": True})})
    await service.start(app)
    assert "layered-memory" in app.dispatch.jobs._jobs
    await demotion.run(app)  # nothing to do, nothing raised
