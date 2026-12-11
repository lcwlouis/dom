"""Memory knows how sure it is (approved idea #100, v0.11.0): facts carry age and confidence, the prompt marks old or
unconfirmed ones so Dom hedges, one stale important fact at a time gets a casual check in the owner's DM, and the
owner saying it still holds refreshes it."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest
from tghelpers import FRIEND, OWNER

from dom.memory import db, engine, recall
from dom.memory import prompt as layered
from dom.memory_pass import MemoryPass
from dom.prompt import FRAME_LAYERED
from dom.store import Store

NOW = datetime.now(timezone.utc)  # the prompt reads the clock: ages here are relative to it


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path, owner_id=OWNER)
    yield s
    s.close()


def tx(store, fn):
    with store._tx() as conn:
        return fn(conn)


def add(store, text, *, page="owner", source="owner", said_by=None, confirmed=False, age=timedelta(days=1),
        layer="hot", kind="fact"):
    def run(conn):
        unit = engine.open_unit(conn, "owner", "seed")
        owner = db.owner_entity(conn, OWNER)
        friend = db.person_entity(conn, OWNER, FRIEND, "Fran")
        about = owner if page == "owner" else friend
        speaker = {"friend": friend, "owner": owner, None: None}[said_by]
        return unit.add(about, text, voice="said", source_kind=source, said_by=speaker, confirmed=confirmed,
                        layer=layer, kind=kind, created_at=(NOW - age).isoformat())
    return tx(store, run)


def fact(store, fact_id):
    return db.facts(store._conn, ids=[fact_id], layers=db.LAYERS, statuses=db.STATUSES)[0]


def doubts(store, fact_id):
    row = fact(store, fact_id)
    return layered.doubts(row, layered._speakers(store._conn, [row]), NOW)


def test_how_sure_dom_is_comes_from_who_said_it_and_when(store):
    assert doubts(store, add(store, "Likes tea", said_by="owner")) == []
    assert doubts(store, add(store, "Likes jazz", source="import")) == ["imported"]
    assert doubts(store, add(store, "Likes opera", source="import", confirmed=True)) == []
    assert doubts(store, add(store, "Is learning Dutch", source="migration", said_by="friend")) == ["second-hand"]
    assert doubts(store, add(store, "Fran bakes", page="friend", source="migration", said_by="owner")) == []
    assert doubts(store, add(store, "Works at the bakery", age=timedelta(days=200))) == [
        "last heard over 6 months ago"]
    assert doubts(store, add(store, "Lives by the sea", age=timedelta(days=400), source="import")) == [
        "imported", "last heard over a year ago"]


def test_confirming_an_old_fact_makes_it_fresh_again(store):
    old = add(store, "Works at the bakery", age=timedelta(days=200))
    tx(store, lambda c: engine.open_unit(c, "owner", "yes").confirm(old))
    assert doubts(store, old) == []


def test_the_prompt_marks_what_dom_is_not_sure_of(store):
    add(store, "Likes jazz", source="import")
    add(store, "Likes tea")
    text = tx(store, lambda c: layered.render(c, OWNER, "owner_dm", OWNER, [OWNER])).notes[layered.CHAT_KEY]
    assert "- Likes jazz (not sure: imported)" in text
    assert "- Likes tea\n" in text + "\n"
    assert "(not sure: …)" in FRAME_LAYERED and "<memory_check>" in FRAME_LAYERED


def check(store, now):
    found = tx(store, lambda c: recall.stale_check(c, now))
    return found["text"] if found else ""


def asked(store, text, now):
    fact_id = store._conn.execute("SELECT id FROM memory_facts WHERE text = ?", (text,)).fetchone()[0]
    tx(store, lambda c: recall.checked(c, fact_id, now))


def test_one_stale_important_fact_at_a_time_gets_a_casual_check(store):
    add(store, "Works at the bakery", age=timedelta(days=300))
    add(store, "Rents a flat in town", age=timedelta(days=250))
    add(store, "Fresh fact", age=timedelta(days=2))
    add(store, "Old trip", age=timedelta(days=300), kind="plan")  # a plan is not asked about
    add(store, "Old warm fact", age=timedelta(days=300), layer="warm")  # only what Dom keeps in mind
    first = check(store, NOW)
    assert first in ("Works at the bakery", "Rents a flat in town")  # one at a time
    asked(store, first, NOW)
    assert check(store, NOW + timedelta(days=3)) == ""  # then a rest
    later = check(store, NOW + timedelta(days=8))
    assert later and later != first  # a different fact next time


def test_the_check_waits_for_a_reply_to_go_out_and_is_never_offered_twice(store):
    add(store, "Works at the bakery", age=timedelta(days=300))
    assert check(store, NOW) == "Works at the bakery"
    assert check(store, NOW + timedelta(minutes=5)) == "Works at the bakery"  # a cancelled turn asked nothing
    asked(store, "Works at the bakery", NOW + timedelta(minutes=6))
    assert check(store, NOW + timedelta(minutes=7)) == ""  # asked once: not on the next turn
    assert check(store, NOW + timedelta(days=30)) == ""  # nor after the rest, for weeks


async def test_only_a_reply_that_asks_it_uses_up_the_check(make_app):
    """Review #410 round 2, item 5: an unrelated reply ("hey") used up the question for 60 days. It stays offered until
    a reply that goes out brings the fact up."""
    from test_memory_prompt import _turn, layered_app
    from tghelpers import FINAL, turn_requests

    from dom.presence import parse_habits

    asks = json.dumps({"no_response": False, "react": None, "bubbles": [{"text": "still at the bakery these days?"}]})
    app = await layered_app(make_app, (FINAL, asks, FINAL))
    add(app.store, "Works at the bakery", age=timedelta(days=300) + (NOW - app.dispatch.now()))  # the turn's clock
    await app.store.set_chat_auth_status(OWNER, "approved", title="Owner")
    await app.dispatch.presence.wake(OWNER, parse_habits(""))
    await _turn(app, OWNER, OWNER, 1, "hey", minutes=0)
    await _turn(app, OWNER, OWNER, 2, "how's it going")
    await _turn(app, OWNER, OWNER, 3, "ok night")
    notes = [r["messages"][1]["content"] for r in turn_requests(app)]
    assert len(notes) == 3
    assert ["<memory_check>" in note for note in notes] == [True, True, False]


def test_a_reply_asks_the_check_when_it_names_the_facts_subject():
    assert recall.asked_in("Works at the bakery", ["still at the bakery?"])
    assert not recall.asked_in("Works at the bakery", ["hey", "how was your day"])


def test_a_fact_heard_again_is_no_longer_checked(store):
    job = add(store, "Works at the bakery", age=timedelta(days=300))
    assert check(store, NOW) == "Works at the bakery"
    tx(store, lambda c: engine.open_unit(c, "owner", "yes").confirm(job))
    assert check(store, NOW + timedelta(days=1)) == ""


async def test_the_owner_saying_it_still_holds_refreshes_it(make_app):
    app = make_app(contents=())
    app.config = app.config.model_copy(update={"memory": app.config.memory.model_copy(update={"layered": True})})
    from dom.memory import service

    await service.start(app)
    with app.store._tx() as conn:
        unit = engine.open_unit(conn, "owner", "seed")
        job = unit.add(db.owner_entity(conn, OWNER), "Works at the bakery", voice="said", source_kind="owner",
                       created_at="2025-01-01T00:00:00+00:00")
    app.script.contents.append(json.dumps({"ops": [{"op": "still", "fact": job, "msg": 1}]}))
    from dom.models import StoredMessage

    await app.store.record_new_message(StoredMessage(
        chat_id=str(OWNER), msg_id=1, sender_user_id=OWNER, authored=True, sender_name="Lou", role="user",
        is_bot=False, visibility_scope=app.store.visibility_for(OWNER), text="yep, still at the bakery",
        created_at="2026-12-08T10:00:00+00:00",
    ))
    assert await MemoryPass(app).run(OWNER)
    row = fact(app.store, job)
    assert row["confirmed_by_owner"] == 1 and row["text"] == "Works at the bakery"
    assert layered.doubts(row, {}, datetime.now(timezone.utc)) == []


async def _still_pass(make_app, *, forwarded=False):
    """A memory pass in the owner's DM that reads "still" on an old fact from message 1. Returns (app, fact id)."""
    app = make_app(contents=())
    app.config = app.config.model_copy(update={"memory": app.config.memory.model_copy(update={"layered": True})})
    from dom.memory import service
    from dom.models import StoredMessage

    await service.start(app)
    with app.store._tx() as conn:
        unit = engine.open_unit(conn, "owner", "seed")
        job = unit.add(db.owner_entity(conn, OWNER), "Works at the bakery", voice="said", source_kind="owner",
                       created_at="2025-01-01T00:00:00+00:00")
    app.script.contents.append(json.dumps({"ops": [{"op": "still", "fact": job, "msg": 1}]}))
    await app.store.record_new_message(StoredMessage(
        chat_id=str(OWNER), msg_id=1, sender_user_id=OWNER, authored=not forwarded, forwarded=forwarded,
        sender_name="Lou", role="user", is_bot=False, visibility_scope=app.store.visibility_for(OWNER),
        text="yep, still at the bakery", created_at="2026-12-08T10:00:00+00:00",
    ))
    assert await MemoryPass(app).run(OWNER)
    return app, job


async def test_a_forward_is_not_the_owners_word_that_a_fact_still_holds(make_app):
    app, job = await _still_pass(make_app, forwarded=True)
    row = fact(app.store, job)
    assert row["confirmed_by_owner"] == 0
    assert layered.doubts(row, {}, datetime.now(timezone.utc)) == ["last heard over a year ago"]


async def test_undoing_still_leaves_the_fact_as_old_as_it_was(make_app):
    app, job = await _still_pass(make_app)
    assert layered.doubts(fact(app.store, job), {}, datetime.now(timezone.utc)) == []
    unit_id = app.store._conn.execute(
        "SELECT unit_id FROM memory_events WHERE fact_id = ? AND op = 'confirm'", (job,)).fetchone()[0]
    with app.store._tx() as conn:
        engine.undo_unit(conn, unit_id)
    row = fact(app.store, job)
    assert row["confirmed_by_owner"] == 0
    assert layered.doubts(row, {}, datetime.now(timezone.utc)) == ["last heard over a year ago"]


async def test_undoing_one_still_keeps_the_fact_confirmed_while_another_stands(make_app):
    """Review #410 round 2, item 4: two times the owner said a fact still holds; undoing the first cleared the
    confirmation although the second stood."""
    app, job = await _still_pass(make_app)
    from dom.models import StoredMessage

    app.script.contents.append(json.dumps({"ops": [{"op": "still", "fact": job, "msg": 2}]}))
    await app.store.record_new_message(StoredMessage(
        chat_id=str(OWNER), msg_id=2, sender_user_id=OWNER, authored=True, sender_name="Lou", role="user",
        is_bot=False, visibility_scope=app.store.visibility_for(OWNER), text="yes still there",
        created_at="2026-12-09T10:00:00+00:00",
    ))
    assert await MemoryPass(app).run(OWNER)
    first = app.store._conn.execute(
        "SELECT unit_id FROM memory_events WHERE fact_id = ? AND op = 'confirm' ORDER BY id LIMIT 1", (job,)).fetchone()[0]
    with app.store._tx() as conn:
        engine.undo_unit(conn, first)
    assert fact(app.store, job)["confirmed_by_owner"] == 1
    second = app.store._conn.execute(
        "SELECT e.unit_id FROM memory_events e JOIN memory_change_units u ON u.id = e.unit_id WHERE e.fact_id = ? "
        "AND e.op = 'confirm' AND u.actor = 'memory_pass' AND e.unit_id != ?", (job, first)).fetchone()
    assert second is not None
    with app.store._tx() as conn:
        engine.undo_unit(conn, second[0])
    assert fact(app.store, job)["confirmed_by_owner"] == 0


async def test_a_forward_backing_a_fact_is_not_hearing_it_again(make_app):
    """Review #408/#410 round 2, item 3: a forwarded message saying an old fact made it look heard lately."""
    app = make_app(contents=())
    app.config = app.config.model_copy(update={"memory": app.config.memory.model_copy(update={"layered": True})})
    from dom.memory import service
    from dom.models import StoredMessage

    await service.start(app)
    with app.store._tx() as conn:
        job = engine.open_unit(conn, "owner", "seed").add(
            db.owner_entity(conn, OWNER), "Works at the bakery", voice="said", source_kind="owner",
            created_at="2025-01-01T00:00:00+00:00")
    app.script.contents.append(json.dumps({"ops": [{"op": "add", "about": "owner", "text": "Works at the bakery",
                                                    "voice": "said", "msg": 1}]}))
    await app.store.record_new_message(StoredMessage(
        chat_id=str(OWNER), msg_id=1, sender_user_id=OWNER, authored=False, forwarded=True, sender_name="Lou",
        role="user", is_bot=False, visibility_scope=app.store.visibility_for(OWNER),
        text="Works at the bakery", created_at="2026-12-08T10:00:00+00:00",
    ))
    assert await MemoryPass(app).run(OWNER)
    row = fact(app.store, job)
    assert len([s for s in db.sources(app.store._conn, job) if s["message_id"]]) == 1  # backed, but not heard
    assert layered.doubts(row, {}, datetime.now(timezone.utc)) == ["last heard over a year ago"]
