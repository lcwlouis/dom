"""Overnight upkeep (spec §6.2, M2, M3): plans age out, Always in mind is kept near its budget by logged, undoable
moves of the least-used facts, and a fact the owner moved back is asked about, never moved again."""

import math
from datetime import date, datetime, timedelta, timezone

import pytest

from dom.memory import db, demotion, engine, migrate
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
    assert reason == "Date passed (2026-12-01); moved to In the past"
    assert tx(store, lambda c: demotion.upkeep(c, TODAY, 10_000, NOW))["aged"] == 0


def test_under_budget_nothing_moves(store):
    add(store, "Allergic to peanuts", used=NOW)
    assert tx(store, lambda c: demotion.upkeep(c, TODAY, 2000, NOW)) == {"aged": 0, "moved": 0, "asked": 0, "places": 0,
                                                                         "promoted": 0}
    assert store._conn.execute("SELECT COUNT(*) FROM memory_change_units WHERE actor = 'auto_demote'").fetchone()[0] == 0


def test_over_budget_the_least_used_move_down_with_a_reason_never_reworded(store):
    fresh = add(store, "Fresh fact " + "a" * 80, used=NOW - timedelta(days=1), uses=5)
    stale = add(store, "Stale fact " + "b" * 80, used=datetime(2026, 11, 9, tzinfo=timezone.utc))
    inferred = add(store, "Inferred " + "c" * 80, used=NOW - timedelta(days=1), voice="inferred", uses=5)
    budget = math.ceil((tokens(row(store, fresh)["text"]) + 1) / demotion.TARGET_SHARE)  # room for fresh alone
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
    assert result == {"aged": 0, "moved": 0, "asked": 1, "places": 0, "promoted": 0}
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


# ---- review findings (PR #295) ---------------------------------------------------------------------------------


def test_a_plan_the_owner_brought_back_is_not_aged_again_until_its_date_changes(store):
    plan = add(store, "Trip to Japan", used=NOW, until="2026-12-01")
    tx(store, lambda c: demotion.upkeep(c, TODAY, 10_000, NOW))
    unit = store._conn.execute("SELECT id FROM memory_change_units WHERE actor = 'date_age'").fetchone()[0]
    tx(store, lambda c: engine.undo_unit(c, unit))
    assert row(store, plan)["status"] == "current"
    assert tx(store, lambda c: demotion.upkeep(c, TODAY, 10_000, NOW))["aged"] == 0
    tx(store, lambda c: engine.open_unit(c, "owner", "new date")._update(
        plan, "correct", {"valid_until": "2026-12-05"}, "Changed: {text}", ""))
    assert tx(store, lambda c: demotion.upkeep(c, TODAY, 10_000, NOW))["aged"] == 1


def test_only_plans_age_and_odd_dates_are_read_or_left_alone(store):
    def seed(conn):
        unit = engine.open_unit(conn, "owner", "seed")
        page = db.owner_entity(conn, OWNER)
        ids = {}
        for text, kind, until in (("Likes tea till winter", "preference", "2026-12-01"),
                                  ("Exams in November", "plan", "2026-11"),
                                  ("Exams in December", "plan", "2026-12"),
                                  ("Some day", "plan", "soon")):
            ids[text] = unit.add(page, text, voice="said", source_kind="owner", layer="hot", kind=kind,
                                 valid_until=until)
        return ids
    ids = tx(store, seed)
    tx(store, lambda c: demotion.upkeep(c, TODAY, 10_000, NOW))
    assert row(store, ids["Likes tea till winter"])["status"] == "current"
    assert row(store, ids["Exams in November"])["status"] == "past"  # a month ends on its last day
    assert row(store, ids["Exams in December"])["status"] == "current"
    assert row(store, ids["Some day"])["status"] == "current"


def test_a_locked_plan_never_ages_on_its_own(store):
    plan = add(store, "Wedding anniversary", used=NOW, until="2026-12-01", policy="locked")
    assert tx(store, lambda c: demotion.upkeep(c, TODAY, 10_000, NOW))["aged"] == 0
    assert row(store, plan)["status"] == "current"


def test_cards_that_no_longer_apply_are_closed_and_free_their_slot(store):
    old = [add(store, f"Old kept fact {n} " + "x" * 80, used=NOW - timedelta(days=90 - n), policy="ask") for n in range(3)]
    assert tx(store, lambda c: demotion.upkeep(c, TODAY, 10, NOW))["asked"] == 3
    for fact_id in old:  # the owner moves them down by hand
        tx(store, lambda c, f=fact_id: engine.open_unit(c, "owner", "by hand").set_layer(f, "warm"))
    new = [add(store, f"New kept fact {n} " + "y" * 80, used=NOW - timedelta(days=50 - n), policy="ask") for n in range(2)]
    assert tx(store, lambda c: demotion.upkeep(c, TODAY, 10, NOW))["asked"] == 2
    open_targets = {r[0] for r in store._conn.execute(
        "SELECT target_fact_id FROM memory_inbox WHERE kind = 'demote_ask' AND state = 'needs_owner'")}
    assert open_targets == set(new)


def test_move_it_on_a_card_for_a_fact_already_moved_only_closes_the_card(store):
    fact = add(store, "Kept fact " + "z" * 80, used=NOW, policy="ask")
    tx(store, lambda c: demotion.upkeep(c, TODAY, 10, NOW))
    card = store._conn.execute("SELECT id FROM memory_inbox WHERE kind = 'demote_ask'").fetchone()[0]
    tx(store, lambda c: engine.open_unit(c, "owner", "archive").set_layer(fact, "cold"))
    tx(store, lambda c: demotion.answer_ask(c, card, True, NOW))
    assert row(store, fact)["layer"] == "cold"
    assert store._conn.execute("SELECT state FROM memory_inbox WHERE id = ?", (card,)).fetchone()[0] == "resolved"


def test_a_locked_fact_stays_locked(store):
    fact = add(store, "Kept fact " + "z" * 80, used=NOW, policy="ask")
    tx(store, lambda c: demotion.upkeep(c, TODAY, 10, NOW))
    card = store._conn.execute("SELECT id FROM memory_inbox WHERE kind = 'demote_ask'").fetchone()[0]
    tx(store, lambda c: engine.open_unit(c, "owner", "lock").set_policy(fact, "locked"))
    tx(store, lambda c: demotion.answer_ask(c, card, False, NOW))
    assert row(store, fact)["demote_policy"] == "locked"
    moved = add(store, "Movable " + "m" * 80, used=NOW - timedelta(days=100))
    tx(store, lambda c: demotion.upkeep(c, TODAY, 10, NOW))
    unit = store._conn.execute("SELECT unit_id FROM memory_events WHERE op = 'demote' AND fact_id = ?", (moved,)).fetchone()[0]
    tx(store, lambda c: engine.open_unit(c, "owner", "lock").set_policy(moved, "locked"))
    tx(store, lambda c: engine.undo_unit(c, unit, partial=True))
    assert row(store, moved)["demote_policy"] == "locked"


def test_a_snooze_with_another_offset_is_compared_as_a_time(store):
    fact = add(store, "Kept fact " + "z" * 80, used=NOW, policy="ask")
    store._conn.execute("UPDATE memory_facts SET demote_ask_snoozed_until = '2026-12-09T09:00:00+08:00' WHERE id = ?",
                        (fact,))  # 01:00 UTC, an hour before NOW
    assert tx(store, lambda c: demotion.upkeep(c, TODAY, 10, NOW))["asked"] == 1


def test_the_reason_uses_the_owners_day_and_an_old_year(store):
    from zoneinfo import ZoneInfo

    late = {"last_used_at": "2026-11-09T23:30:00+00:00", "created_at": ""}
    assert demotion._since(late, NOW, ZoneInfo("Asia/Singapore")) == (
        "Not mentioned since 10 November; still recalled when relevant")
    old = {"last_used_at": "2024-11-09T10:00:00+00:00", "created_at": ""}
    assert "9 November 2024" in demotion._since(old, NOW, ZoneInfo("UTC"))


def test_confirming_a_fact_counts_as_using_it(store):
    fact = add(store, "Allergic to peanuts", used=NOW - timedelta(days=60))
    tx(store, lambda c: engine.open_unit(c, "owner", "yes").confirm(fact))
    assert row(store, fact)["last_used_at"] > (NOW - timedelta(days=1)).isoformat()


def test_one_night_is_one_reviewable_unit(store):
    add(store, "Kept fact " + "z" * 80, used=NOW, policy="ask")
    add(store, "Movable " + "m" * 80, used=NOW - timedelta(days=100))
    tx(store, lambda c: demotion.upkeep(c, TODAY, 10, NOW))
    assert store._conn.execute("SELECT COUNT(*) FROM memory_change_units WHERE actor = 'auto_demote'").fetchone()[0] == 1


# ---- Dom's own places (owner decision F, 9 Dec) ------------------------------------------------------------


# What the bakery's note holds now (`migrate.dom_place_lines`): the line, and the old one in its former note.
BAKERY = {"the-bakery": frozenset(migrate.note_words(t) for t in ("Open from six", "Sold rye on Sundays"))}


def _seed_dom_place(store):
    """What the first move left before it knew: Dom's bakery as one of the owner's pages, its note's lines on it, a
    friend's fact linking to it, and an Inbox card for a prose line from its note."""
    def run(conn):
        unit = engine.open_unit(conn, "migration", "Moved to layered memory")
        bakery = db.ensure_entity(conn, "place", "the-bakery", "The bakery", str(OWNER))
        gym = db.ensure_entity(conn, "place", "boulder-gym", "Boulder gym", str(OWNER))
        friend = db.ensure_entity(conn, "person", "42", "Mei", str(OWNER))
        ids = {
            "open": unit.add(bakery, "Open from six", voice="said", source_kind="migration", override="any",
                             excerpt="memory/places/the-bakery.md"),
            "rye": unit.add(bakery, "Sold rye on Sundays", voice="said", source_kind="migration", layer="cold",
                            status="replaced"),
            "bread": unit.add(friend, "Buys bread at the bakery", voice="said", source_kind="migration",
                              links=[bakery]),
            "gym": unit.add(gym, "Open till 11pm", voice="said", source_kind="migration"),
        }
        card = unit.inbox_create("unfiled", "flour everywhere", "Not a list item",
                                 payload='{"file": "memory/places/the-bakery.md"}')
        return bakery, gym, ids, card
    return tx(store, run)


def test_upkeep_moves_dom_places_off_your_pages_as_one_undoable_unit(store):
    bakery, gym, ids, card = _seed_dom_place(store)
    result = tx(store, lambda c: demotion.upkeep(c, TODAY, 10_000, NOW, dom_places=BAKERY))
    assert result["places"] == 1
    assert db.entity_row(store._conn, bakery) is None
    assert row(store, ids["open"]) is None and row(store, ids["rye"]) is None
    assert row(store, ids["bread"]) is not None and db.links(store._conn, ids["bread"]) == []
    assert row(store, ids["gym"]) is not None and db.entity_row(store._conn, gym) is not None  # the owner's place stays
    assert db.inbox_row(store._conn, card)["state"] == "dismissed"
    unit_id, actor, label = store._conn.execute(
        "SELECT id, actor, label FROM memory_change_units ORDER BY id DESC LIMIT 1").fetchone()
    assert actor == "doctor" and "Dom's own places" in label
    # Nothing to do the next night.
    assert tx(store, lambda c: demotion.upkeep(c, TODAY, 10_000, NOW, dom_places=BAKERY))["places"] == 0

    # Undo puts the page, its facts (with their sources), the link and the card back exactly.
    tx(store, lambda c: engine.undo_unit(c, unit_id))
    assert db.entity_row(store._conn, bakery)["label"] == "The bakery"
    assert row(store, ids["open"])["about_entity_id"] == bakery
    assert db.sources(store._conn, ids["open"])[0]["excerpt"] == "memory/places/the-bakery.md"
    assert row(store, ids["rye"])["status"] == "replaced"
    assert db.links(store._conn, ids["bread"]) == [bakery]
    assert db.inbox_row(store._conn, card)["state"] == "needs_owner"


def test_upkeep_keeps_a_dom_place_page_that_holds_what_people_said(store):
    """A fact a chat or the owner put on the page since is the owner's memory: it stays, so the page stays; only the
    lines from Dom's own note leave."""
    bakery, _, ids, _ = _seed_dom_place(store)

    def said(conn):
        return engine.open_unit(conn, "owner", "seed").add(bakery, "You met Mei there", voice="said",
                                                            source_kind="owner")
    kept = tx(store, said)
    tx(store, lambda c: demotion.upkeep(c, TODAY, 10_000, NOW, dom_places=BAKERY))
    assert db.entity_row(store._conn, bakery) is not None
    assert row(store, kept) is not None and row(store, ids["open"]) is None


def test_upkeep_keeps_a_moved_line_someone_touched_since(store):
    """A line from the note that the owner corrected, or an Inbox card points at, is theirs now: it and its page
    stay."""
    bakery, _, ids, _ = _seed_dom_place(store)
    tx(store, lambda c: engine.open_unit(c, "owner", "Corrected").correct(ids["open"], "Open from seven"))
    tx(store, lambda c: demotion.upkeep(c, TODAY, 10_000, NOW, dom_places=BAKERY))
    assert row(store, ids["open"])["text"] == "Open from seven"
    assert row(store, ids["rye"]) is None
    assert db.entity_row(store._conn, bakery) is not None


def test_upkeep_never_moves_a_dom_place_again_once_the_owner_undid_it(store):
    bakery, _, ids, _ = _seed_dom_place(store)
    tx(store, lambda c: demotion.upkeep(c, TODAY, 10_000, NOW, dom_places=BAKERY))
    unit_id = store._conn.execute("SELECT max(id) FROM memory_change_units").fetchone()[0]
    tx(store, lambda c: engine.undo_unit(c, unit_id))
    assert tx(store, lambda c: demotion.upkeep(c, TODAY, 10_000, NOW, dom_places=BAKERY))["places"] == 0
    assert db.entity_row(store._conn, bakery) is not None
    assert row(store, ids["open"]) is not None and db.links(store._conn, ids["bread"]) == [bakery]


def test_undo_never_puts_moved_lines_on_a_page_that_took_the_old_id(store):
    """Page ids can be reused. If another page took the removed page's id, Undo refuses rather than filing Dom's lines
    on it, and a partial Undo leaves them off."""
    bakery, _, ids, _ = _seed_dom_place(store)
    tx(store, lambda c: demotion.upkeep(c, TODAY, 10_000, NOW, dom_places=BAKERY))
    unit_id = store._conn.execute("SELECT max(id) FROM memory_change_units").fetchone()[0]
    tx(store, lambda c: c.execute(
        "INSERT INTO memory_entities (id, kind, entity_key, label, default_visibility, created_at, updated_at) "
        "VALUES (?, 'place', 'pier', 'Pier', 'owner_dm', ?, ?)", (bakery, db.now(), db.now())))
    with pytest.raises(engine.UndoConflict):
        tx(store, lambda c: engine.undo_unit(c, unit_id))
    tx(store, lambda c: engine.undo_unit(c, unit_id, partial=True))
    assert row(store, ids["open"]) is None and row(store, ids["rye"]) is None
    assert db.links(store._conn, ids["bread"]) == []
    assert db.entity_row(store._conn, bakery)["label"] == "Pier"


def test_upkeep_without_dom_places_changes_no_page(store):
    bakery, _, ids, _ = _seed_dom_place(store)
    assert tx(store, lambda c: demotion.upkeep(c, TODAY, 10_000, NOW))["places"] == 0
    assert row(store, ids["open"]) is not None


def test_a_dom_place_line_upkeep_moved_still_leaves_the_owners_pages(store):
    """Review #408 finding 5: the start-up re-sort moved a line of Dom's own place note out of Always in mind, and that
    audit event made the place clean-up treat the line as the owner's own and leave it stranded."""
    bakery, _, ids, _ = _seed_dom_place(store)
    store._conn.execute("UPDATE memory_facts SET layer = 'hot', visibility_override = NULL WHERE id = ?", (ids["open"],))
    assert tx(store, lambda c: demotion.resort_once(c, 10, NOW))["moved"] >= 1
    assert row(store, ids["open"])["layer"] == "warm"
    assert tx(store, lambda c: demotion.upkeep(c, TODAY, 10_000, NOW, dom_places=BAKERY))["places"] == 1
    assert row(store, ids["open"]) is None and db.entity_row(store._conn, bakery) is None


def test_a_dom_place_line_its_note_no_longer_has_stays_on_the_owners_pages(store):
    """Review #408 round 2, item 1: a moved line leaves only while the note still holds it, or its words are gone."""
    bakery, _, ids, _ = _seed_dom_place(store)
    lost = {"the-bakery": frozenset({migrate.note_words("Sold rye on Sundays")})}
    assert tx(store, lambda c: demotion.upkeep(c, TODAY, 10_000, NOW, dom_places=lost))["places"] == 1
    assert row(store, ids["open"])["about_entity_id"] == bakery  # the note lost it: kept, and so is the page
    assert row(store, ids["rye"]) is None
    assert db.entity_row(store._conn, bakery) is not None
    gone = {"the-bakery": frozenset()}  # the note itself is missing
    tx(store, lambda c: demotion.upkeep(c, TODAY, 10_000, NOW, dom_places=gone))
    assert row(store, ids["open"]) is not None


def test_undoing_the_place_move_puts_back_each_lines_use_history(store):
    _, _, ids, _ = _seed_dom_place(store)
    uses = ["2026-12-08T10:00:00+00:00", "2026-12-09T10:00:00+00:00"]
    store._conn.executemany("INSERT INTO memory_fact_uses (fact_id, used_at) VALUES (?, ?)",
                            [(ids["open"], at) for at in uses])
    tx(store, lambda c: demotion.upkeep(c, TODAY, 10_000, NOW, dom_places=BAKERY))
    history = "SELECT used_at FROM memory_fact_uses WHERE fact_id = ? ORDER BY used_at"
    assert store._conn.execute(history, (ids["open"],)).fetchall() == []
    unit_id = store._conn.execute("SELECT max(id) FROM memory_change_units WHERE actor = 'doctor'").fetchone()[0]
    tx(store, lambda c: engine.undo_unit(c, unit_id))
    assert [r[0] for r in store._conn.execute(history, (ids["open"],))] == uses


def test_dom_place_lines_reads_the_note_and_its_former_note(tmp_path):
    places = tmp_path / "memory" / "places"
    places.mkdir(parents=True)
    (places / "the-bakery.md").write_text("# The bakery\n- Open from  Six\n")
    (places / "the-bakery.former.md").write_text("- Sold rye on Sundays [former 2026-10-01: removed]\n")
    (places / "boulder-gym.md").write_text("- Open till 11pm\n")
    found = migrate.dom_place_lines(tmp_path, frozenset({"the-bakery", "the-pier"}))
    assert found == {"the-bakery": BAKERY["the-bakery"], "the-pier": frozenset()}
