"""Always in mind by importance, with headroom (v0.11.0): nightly upkeep trims to a target below the budget, least
important first, moves down what nobody mentioned for weeks and moves up what Dom keeps recalling, each move logged with
a plain reason in one undoable unit. A one-time re-sort does the same on the first start."""

import math
from datetime import date, datetime, timedelta, timezone

import pytest

from dom.memory import dashboard, db, demotion, engine, recall
from dom.memory.migrate import tokens
from dom.store import Store


def recall_and_count(conn, owner, scope, chat, people, texts, loaded):
    """A turn's recall whose reply then reached the chat: the block, with its uses counted."""
    block, uses = recall._recall(conn, owner, scope, chat, people, texts, loaded)
    recall.count_uses(conn, uses, owner, chat)
    return block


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


def add(store, text, *, used, layer="hot", policy="auto", voice="said", uses=0, confirmed=False, page="owner",
        source="owner", said_by_owner=False, excerpt="", override=None):
    def run(conn):
        unit = engine.open_unit(conn, "owner", "seed")
        entity = (db.owner_entity(conn, OWNER) if page == "owner"
                  else db.ensure_entity(conn, "topic", "general", "Shared notes", str(OWNER)) if page == "topic"
                  else db.ensure_entity(conn, "person", page, page.title(), str(OWNER)))
        fact_id = unit.add(entity, text, voice=voice, source_kind=source, layer=layer, policy=policy,
                           said_by=db.owner_entity(conn, OWNER) if said_by_owner else None,
                           excerpt=excerpt, override=override,
                           confirmed=confirmed, last_used_at=used.isoformat(), created_at=used.isoformat())
        conn.execute("UPDATE memory_facts SET use_count = ? WHERE id = ?", (uses, fact_id))
        conn.executemany("INSERT INTO memory_fact_uses (fact_id, used_at) VALUES (?, ?)",
                         [(fact_id, used.isoformat())] * uses)  # each use, at the last-use time
        return fact_id
    return tx(store, run)


def row(store, fact_id):
    return db.fact_row(store._conn, fact_id)


def layer(store, fact_id):
    return row(store, fact_id)["layer"]


def hot_tokens(store):
    return sum(tokens(f["text"]) for f in db.facts(store._conn, layers=("hot",)))


def night(store, budget, now=NOW):
    return tx(store, lambda c: demotion.upkeep(c, TODAY, budget, now))


def test_the_target_leaves_headroom_under_the_budget():
    assert demotion.target(2000) == 1300


def test_importance_puts_the_owners_confirmed_and_used_facts_first(store):
    core = add(store, "Allergic to peanuts", used=NOW - timedelta(days=40), confirmed=True)
    used = add(store, "Training for a half marathon", used=NOW - timedelta(days=1), uses=6)
    inferred = add(store, "Seems tired on Mondays", used=NOW - timedelta(days=40), voice="inferred",
                   source="migration")
    friend = add(store, "Mei likes jazz", used=NOW - timedelta(days=40), page="42", source="migration")
    shared = add(store, "The climbing group meets Thursdays", used=NOW - timedelta(days=40), page="topic",
                 source="migration")
    facts = {f["id"]: f for f in db.facts(store._conn, layers=("hot",))}
    rank = sorted(facts, key=lambda i: demotion.importance(facts[i], NOW), reverse=True)
    assert rank.index(core) < rank.index(inferred) and rank.index(used) < rank.index(inferred)
    assert rank.index(shared) < rank.index(friend)  # the shared notes are all other chats keep in mind
    assert rank[-1] in (inferred, friend)


def test_over_the_target_the_least_important_move_down_until_it_fits(store):
    keep = [add(store, f"Core fact {n} " + "k" * 60, used=NOW - timedelta(days=2), uses=4, confirmed=True)
            for n in range(3)]
    weak = [add(store, f"Weak guess {n} " + "w" * 60, used=NOW - timedelta(days=2), voice="inferred",
                source="migration") for n in range(3)]
    budget = math.ceil(hot_tokens(store) / 0.9)  # under the budget, over the target
    result = night(store, budget)
    assert result["moved"] >= 1 and result["asked"] == 0
    assert hot_tokens(store) <= demotion.target(budget)
    assert all(layer(store, f) == "hot" for f in keep)
    assert any(layer(store, f) == "warm" for f in weak)
    units = store._conn.execute("SELECT label, reason FROM memory_change_units WHERE actor = 'auto_demote'").fetchall()
    assert len(units) == 1
    assert f"aiming for about {demotion.target(budget)}" in units[0][1]
    reasons = {r[0] for r in store._conn.execute("SELECT reason FROM memory_events WHERE op = 'demote'")}
    assert reasons == {demotion.ROOM_REASON}


def test_making_room_leaves_the_shared_notes_while_they_fit_their_part(store):
    shared = [add(store, f"Shared note {n} " + "s" * 60, used=NOW - timedelta(days=10), page="topic",
                  source="migration", override="any") for n in range(3)]
    owner = [add(store, f"Owner note {n} " + "o" * 60, used=NOW - timedelta(days=2), source="migration")
             for n in range(4)]
    budget = math.ceil(hot_tokens(store) / 0.9)
    night(store, budget)
    assert all(layer(store, f) == "hot" for f in shared)
    assert any(layer(store, f) == "warm" for f in owner)
    assert hot_tokens(store) <= demotion.target(budget)


def test_unmentioned_for_three_weeks_moves_down_even_under_budget_but_confirmed_core_stays(store):
    quiet = add(store, "Likes rainy days", used=NOW - timedelta(days=30))
    recent = add(store, "Started pottery", used=NOW - timedelta(days=3))
    core = add(store, "Lives in a flat by the sea", used=NOW - timedelta(days=90), confirmed=True)
    result = night(store, 10_000)
    assert result["moved"] == 1
    assert layer(store, quiet) == "warm" and layer(store, recent) == "hot" and layer(store, core) == "hot"
    reason = store._conn.execute("SELECT reason FROM memory_events WHERE op = 'demote'").fetchone()[0]
    assert reason.startswith("Not mentioned since 9 November")


def test_the_owners_profile_is_core_like_what_they_confirmed(store):
    rule = add(store, "Messages only between 06:30 and 21:30 " + "r" * 30, used=NOW - timedelta(days=60),
               source="migration", excerpt="private/USER.md")
    headed = add(store, "Prefers plain replies " + "h" * 30, used=NOW - timedelta(days=60), source="migration",
                 excerpt="private/USER.md › Style")
    noted = add(store, "Background note " + "n" * 30, used=NOW - timedelta(days=2), source="migration",
                excerpt="private/NOTES.md › Background")
    busy = add(store, "Busy project note " + "b" * 30, used=NOW - timedelta(days=1), uses=30, layer="warm", page="42")
    budget = math.ceil((tokens(row(store, rule)["text"]) + tokens(row(store, headed)["text"]) + 1)
                       / demotion.TARGET_SHARE)
    night(store, budget)
    assert (layer(store, rule), layer(store, headed)) == ("hot", "hot")  # never for disuse, last to make room
    assert (layer(store, noted), layer(store, busy)) == ("warm", "warm")


def test_the_three_week_clock_starts_at_the_re_sort(store):
    old = add(store, "Likes rainy days", used=NOW - timedelta(days=200))
    tx(store, lambda c: demotion.resort_once(c, 10_000, NOW - timedelta(days=5)))
    assert night(store, 10_000)["moved"] == 0
    assert layer(store, old) == "hot"
    assert night(store, 10_000, NOW + timedelta(days=17))["moved"] == 1


def test_facts_dom_keeps_recalling_move_up_into_the_room_left(store):
    often = add(store, "Plays the cello on Sundays", used=NOW - timedelta(days=1), uses=4, layer="warm")
    once = add(store, "Once visited Lisbon", used=NOW - timedelta(days=1), uses=1, layer="warm")
    long_ago = add(store, "Read every Le Guin book", used=NOW - timedelta(days=40), uses=9, layer="warm")
    asked = add(store, "Hates coriander", used=NOW - timedelta(days=1), uses=9, layer="warm", policy="ask")
    result = night(store, 10_000)
    assert result["promoted"] == 1
    assert layer(store, often) == "hot"
    assert (layer(store, once), layer(store, long_ago), layer(store, asked)) == ("warm", "warm", "warm")
    reason = store._conn.execute("SELECT reason FROM memory_events WHERE op = 'promote'").fetchone()[0]
    assert reason == "Recalled 4 times lately, so Dom keeps it in mind"


def test_a_fact_dom_keeps_recalling_takes_the_place_of_one_nobody_uses(store):
    idle = add(store, "Old note " + "i" * 60, used=NOW - timedelta(days=15), source="migration")
    often = add(store, "Plays the cello on Sundays " + "c" * 40, used=NOW - timedelta(days=1), uses=6, layer="warm",
                page="42")
    budget = math.ceil(hot_tokens(store) / demotion.TARGET_SHARE)  # full to the target: no room without a swap
    result = night(store, budget)
    assert (result["moved"], result["promoted"]) == (1, 1)
    assert (layer(store, idle), layer(store, often)) == ("warm", "hot")


def test_a_few_move_up_a_night_and_recall_never_outweighs_the_owners_own(store):
    mine = [add(store, f"My own fact {n} " + "m" * 40, used=NOW - timedelta(days=3), said_by_owner=True)
            for n in range(4)]
    loud = [add(store, f"Project note {n} " + "p" * 40, used=NOW - timedelta(days=1), uses=40, layer="warm",
                page="42") for n in range(8)]
    budget = math.ceil(hot_tokens(store) / demotion.TARGET_SHARE) * 3
    result = night(store, budget)
    assert result["promoted"] == demotion.MAX_UP
    assert all(layer(store, f) == "hot" for f in mine)
    assert sum(layer(store, f) == "hot" for f in loud) == demotion.MAX_UP


def test_nothing_moves_up_without_room_under_the_target(store):
    add(store, "Core fact " + "k" * 200, used=NOW, uses=4, confirmed=True)
    often = add(store, "Plays the cello on Sundays " + "c" * 40, used=NOW - timedelta(days=1), uses=4, layer="warm")
    budget = math.ceil(hot_tokens(store) / demotion.TARGET_SHARE)
    assert night(store, budget)["promoted"] == 0
    assert layer(store, often) == "warm"


def test_ask_and_locked_facts_never_move_on_doms_own(store):
    asked = add(store, "Kept " + "a" * 80, used=NOW - timedelta(days=90), policy="ask")
    locked = add(store, "Locked " + "l" * 80, used=NOW - timedelta(days=90), policy="locked")
    night(store, 40)
    assert layer(store, asked) == "hot" and layer(store, locked) == "hot"


def test_undoing_a_move_up_takes_it_back_and_dom_leaves_it_alone(store):
    often = add(store, "Plays the cello on Sundays", used=NOW - timedelta(days=1), uses=4, layer="warm")
    night(store, 10_000)
    unit = store._conn.execute("SELECT id FROM memory_change_units WHERE actor = 'auto_demote'").fetchone()[0]
    tx(store, lambda c: engine.undo_unit(c, unit))
    assert (layer(store, often), row(store, often)["demote_policy"]) == ("warm", "ask")
    assert night(store, 10_000, NOW + timedelta(days=1))["promoted"] == 0


def test_the_owner_moving_a_fact_down_keeps_dom_from_moving_it_back(store):
    fact = add(store, "Plays the cello on Sundays", used=NOW - timedelta(days=1), uses=4)
    tx(store, lambda c: dashboard.act(c, OWNER, fact, "layer", "warm"))
    assert (layer(store, fact), row(store, fact)["demote_policy"]) == ("warm", "ask")
    assert night(store, 10_000)["promoted"] == 0


def test_the_re_sort_runs_once_as_one_unit(store):
    keep = add(store, "Core fact " + "k" * 60, used=NOW, uses=4, confirmed=True)
    weak = [add(store, f"Weak guess {n} " + "w" * 60, used=NOW, voice="inferred", source="migration")
            for n in range(4)]
    budget = math.ceil(hot_tokens(store) / 0.95)
    result = tx(store, lambda c: demotion.resort_once(c, budget, NOW))
    assert result is not None and result["moved"] >= 1
    assert layer(store, keep) == "hot" and hot_tokens(store) <= demotion.target(budget)
    units = store._conn.execute("SELECT id, label FROM memory_change_units WHERE actor = 'auto_demote'").fetchall()
    assert len(units) == 1 and units[0][1].startswith("One-time re-sort")
    assert tx(store, lambda c: demotion.resort_once(c, budget, NOW)) is None
    tx(store, lambda c: engine.undo_unit(c, units[0][0]))
    assert all(layer(store, f) == "hot" for f in weak)


def test_a_loaded_fact_the_chat_talks_about_counts_as_used(store):
    cello = add(store, "Plays the cello in an orchestra", used=NOW - timedelta(days=30))
    other = add(store, "Allergic to peanuts", used=NOW - timedelta(days=30))
    loaded = frozenset({cello, other})
    tx(store, lambda c: recall_and_count(c, OWNER, "owner_dm", OWNER, [OWNER],
                                                 ["orchestra rehearsal tonight, cello is heavy"], loaded))
    assert row(store, cello)["use_count"] == 1
    assert row(store, other)["use_count"] == 0


async def test_the_first_start_with_layered_memory_re_sorts_once(make_app):
    from dom.memory import service

    app = make_app()
    app.config = app.config.model_copy(update={"memory": app.config.memory.model_copy(update={"layered": True})})
    await service.start(app)
    since = app.store._conn.execute("SELECT value FROM kv WHERE key = ?", (demotion.SINCE_KEY,)).fetchone()
    assert since is not None
    await service.start(app)
    assert app.store._conn.execute("SELECT value FROM kv WHERE key = ?", (demotion.SINCE_KEY,)).fetchone() == since


def test_undoing_a_move_up_after_the_fact_was_reworded_is_a_conflict(store):
    """Review #408 finding 4: the successor inherited Always in mind, and Undo moved only the old row back while
    saying the move was undone."""
    often = add(store, "Plays the cello on Sundays", used=NOW - timedelta(days=1), uses=4, layer="warm")
    night(store, 10_000)
    unit = store._conn.execute("SELECT id FROM memory_change_units WHERE actor = 'auto_demote'").fetchone()[0]

    def reword(conn):
        old = db.fact_row(conn, often)
        u = engine.open_unit(conn, "memory_pass", "chat")
        new = u.add(old["about_entity_id"], "Plays the cello on Saturdays", voice="said", source_kind="owner",
                    layer=old["layer"])
        u.replace(often, new)
        return new
    successor = tx(store, reword)
    with pytest.raises(engine.UndoConflict):
        tx(store, lambda c: engine.undo_unit(c, unit))
    assert layer(store, successor) == "hot"
    assert store._conn.execute("SELECT undone_by_unit_id FROM memory_change_units WHERE id = ?",
                               (unit,)).fetchone()[0] is None


def test_the_owner_bringing_a_fact_back_from_the_archive_keeps_dom_from_moving_it_up(store):
    """Review #408 finding 6: Archive -> Recalled by the owner left the fact `auto`, so upkeep could promote it the
    same night."""
    fact = add(store, "Plays the cello on Sundays", used=NOW - timedelta(days=1), uses=4, layer="cold")
    tx(store, lambda c: dashboard.act(c, OWNER, fact, "layer", "warm"))
    assert (layer(store, fact), row(store, fact)["demote_policy"]) == ("warm", "ask")
    assert night(store, 10_000)["promoted"] == 0


def test_private_topic_notes_do_not_use_up_the_shared_allowance(store):
    """Review #408 finding 7: DM-only notes on a topic page counted toward the 800-token shared allowance, so a
    public note within it was moved out to make room."""
    public = add(store, "The climbing group meets Thursdays " + "c" * 950, used=NOW - timedelta(days=20),
                 page="topic", source="migration", override="any")
    private = [add(store, f"Private topic note {n} " + "p" * 950, used=NOW - timedelta(days=2), page="topic",
                   source="migration", override="owner_dm") for n in range(4)]
    budget = math.ceil(hot_tokens(store) / 0.9)
    night(store, budget)
    assert layer(store, public) == "hot"
    assert any(layer(store, f) == "warm" for f in private)


def test_the_five_a_night_cap_holds_across_runs_the_same_day(store):
    """Review #408 finding 8: the start-up re-sort promoted five, then the nightly job five more the same night (and a
    restart after commit five more again)."""
    loud = [add(store, f"Project note {n} " + "p" * 40, used=NOW - timedelta(days=1), uses=6, layer="warm",
                page="42") for n in range(12)]
    first = tx(store, lambda c: demotion.resort_once(c, 10_000, NOW))
    assert first["promoted"] == demotion.MAX_UP
    assert night(store, 10_000, NOW + timedelta(hours=1))["promoted"] == 0
    assert night(store, 10_000, NOW + timedelta(days=1))["promoted"] == demotion.MAX_UP
    assert sum(layer(store, f) == "hot" for f in loud) == 2 * demotion.MAX_UP


def test_one_shared_word_is_not_a_use_and_old_uses_do_not_count(store):
    """Review #408 finding 9: three turns about violin lessons promoted "Mira stores allergy supplies in a violin
    case". Only a good match counts as a use, and only uses within the window count toward moving up."""
    case = add(store, "Mira stores allergy supplies in a violin case", used=NOW - timedelta(days=30), layer="warm",
               page="42")
    lessons = add(store, "Takes violin lessons with Mira", used=NOW - timedelta(days=30), layer="warm")
    old = add(store, "Plays the cello on Sundays", used=NOW - timedelta(days=20), uses=9, layer="warm")
    for text in ("violin lessons were rough today", "my violin teacher Mira says lessons go well",
                 "more violin lessons with Mira tomorrow"):
        tx(store, lambda c, t=text: recall_and_count(c, OWNER, "owner_dm", OWNER, [OWNER], [t], frozenset()))
    tx(store, lambda c: recall_and_count(c, OWNER, "owner_dm", OWNER, [OWNER], ["cello on Sundays"],
                                                 frozenset()))
    night(store, 10_000, datetime.now(timezone.utc) + timedelta(minutes=1))
    assert layer(store, case) == "warm"
    assert layer(store, old) == "warm"  # nine uses, but only one lately
    assert layer(store, lessons) == "hot"


def test_a_standing_profile_rule_outranks_a_casual_note_and_stays_past_the_target(store):
    rule = add(store, "Messages only between 06:30 and 21:30 " + "r" * 200, used=NOW - timedelta(days=60),
               source="migration", excerpt="private/USER.md")
    casual = add(store, "Had a nice walk " + "c" * 30, used=NOW - timedelta(days=1), uses=8, said_by_owner=True)
    budget = math.ceil(tokens(row(store, rule)["text"]) / 0.9)  # the rule alone is past the target, under the budget
    night(store, budget)
    assert layer(store, rule) == "hot"  # the soft target yields to what the owner's profile says
    assert layer(store, casual) == "warm"


def test_a_profile_rule_reworded_in_a_chat_stays_core(store):
    """Review #408 round 2, item 2: the replacement of an unconfirmed USER.md rule kept no profile source, so it lost
    its core place and left Always in mind after three weeks unmentioned."""
    rule = add(store, "Messages only between 06:30 and 21:30", used=NOW - timedelta(days=60), source="migration",
               excerpt="private/USER.md › Rules")

    def reword(conn):
        unit = engine.open_unit(conn, "memory_pass", "Noted from a chat")
        new = unit.add(db.owner_entity(conn, OWNER), "Messages only between 07:00 and 21:30", voice="said",
                       source_kind="owner", layer="hot", created_at=(NOW - timedelta(days=23)).isoformat(),
                       last_used_at=(NOW - timedelta(days=23)).isoformat())
        unit.replace(rule, new)
        return new
    successor = tx(store, reword)
    assert successor in tx(store, demotion.profile_facts)
    night(store, 10_000)
    assert layer(store, successor) == "hot"
