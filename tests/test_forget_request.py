"""A friend or group member asks Dom to forget something (`dom.memory.forget_request`): their own words go for good on
their word, and anything else becomes the owner's Forget or Keep card."""

from __future__ import annotations

import json

import pytest
from test_memory_writer import CorrectionJev, facts, inbox, layered, ops, put, seed
from tghelpers import FRIEND, GROUP, OWNER

from dom.jev import JevUnavailable
from dom.memory import dashboard, db, engine, forget_request, service
from dom.memory_pass import MemoryPass

BOB = 777
SURE = {"choice": "yes", "confidence": 0.95}


async def start(make_app):
    app = await layered(make_app)
    await app.store.set_chat_auth_status(str(FRIEND), "approved", title="Fran")
    return app


async def told(app, chat=FRIEND, text="Fran is allergic to peanuts", said="I'm allergic to peanuts", msg=1, sender=FRIEND):
    """Fran tells Dom something and the pass files it. Returns the fact's id."""
    await put(app, chat, msg, said, sender=sender, name="Fran" if sender == FRIEND else "Bob")
    app.script.contents.append(ops({"op": "add", "about": f"person:{FRIEND}", "text": text, "voice": "said", "msg": msg}))
    assert await MemoryPass(app).run(chat)
    return facts(app)[text]["id"]


async def ask(app, op, chat=FRIEND, msg=5, said="can you forget about the peanuts thing", sender=FRIEND, more=()):
    await put(app, chat, msg, said, sender=sender, name="Fran" if sender == FRIEND else "Bob")
    app.script.contents.append(ops(*more, {"op": "forget", "msg": msg, **op}))
    assert await MemoryPass(app).run(chat)


def everywhere(app, words):
    """Every memory table that still holds these words."""
    conn, found = app.store._conn, []
    for table in ("memory_facts", "memory_events", "memory_inbox", "memory_change_units", "knowledge_facts", "mind"):
        if any(words in str(tuple(row)) for row in conn.execute(f"SELECT * FROM {table}")):
            found.append(table)
    return found


def excluded(app):
    return {r[0] for r in app.store._conn.execute("SELECT msg_id FROM messages WHERE excluded_from_memory = 1")}


async def test_a_friends_own_fact_is_forgotten_everywhere_on_their_word(make_app):
    app = await start(make_app)
    app.dispatch.jev = jev = CorrectionJev(**SURE)
    fact = await told(app)
    app.store._conn.execute(
        "INSERT INTO mind (kind, source_chat_id, source_msg_chat_id, source_scope, source_msg_id, gist, created_at, "
        "updated_at, expires_at) VALUES ('follow_up', ?, ?, 'friend_dm', 1, 'how is the peanuts allergy', '', '', '9')",
        (FRIEND, FRIEND))
    await ask(app, {"fact": fact})
    assert everywhere(app, "peanuts") == []
    assert excluded(app) == {1, 5}
    assert app.store._conn.execute("SELECT state FROM mind").fetchone()[0] == "dropped"
    assert inbox(app) == []
    label, actor, chat = app.store._conn.execute(
        "SELECT label, actor, chat_id FROM memory_change_units ORDER BY id DESC LIMIT 1").fetchone()
    assert (label, actor, chat) == ("Fran asked Dom to forget something they told him", "memory_pass", str(FRIEND))
    assert "<thing>Fran is allergic to peanuts</thing>" in jev.asked[-1][0]


async def test_an_earlier_wording_of_theirs_goes_too(make_app):
    app = await start(make_app)
    app.dispatch.jev = CorrectionJev(**SURE)
    fact = await told(app)
    await put(app, FRIEND, 2, "actually I'm allergic to cashews, not that")
    app.script.contents.append(ops({"op": "update", "fact": fact, "text": "Fran is allergic to cashews", "msg": 2}))
    assert await MemoryPass(app).run(FRIEND)
    await ask(app, {"fact": facts(app)["Fran is allergic to cashews"]["id"]})
    assert facts(app) == {}
    assert everywhere(app, "peanuts") == everywhere(app, "cashews") == []


@pytest.mark.parametrize("case", ["confirmed", "someone else said it", "said it too", "unsure", "no answer", "guess"])
async def test_what_isnt_plainly_theirs_waits_for_the_owner(make_app, case):
    app = await start(make_app)
    app.dispatch.jev = CorrectionJev(**SURE)
    text = "Fran is allergic to peanuts"
    if case == "someone else said it":
        await put(app, GROUP, 1, "hi all")
        fact = await told(app, GROUP, text, "Fran is allergic to peanuts", msg=2, sender=BOB)
    else:
        fact = await told(app, GROUP, text)
    conn = app.store._conn
    if case == "confirmed":
        conn.execute("UPDATE memory_facts SET confirmed_by_owner = 1")
    elif case == "said it too":
        await told(app, GROUP, text, "Fran is allergic to peanuts btw", msg=2, sender=BOB)
        assert len(db.sources(conn, fact)) == 2
    elif case == "guess":
        conn.execute("UPDATE memory_facts SET voice = 'inferred', said_by_entity_id = NULL")
    elif case == "unsure":
        app.dispatch.jev = CorrectionJev(choice="unclear")
    elif case == "no answer":
        app.dispatch.jev = CorrectionJev(error=JevUnavailable("down"))
    await ask(app, {"fact": fact}, GROUP)
    assert facts(app)[text]["status"] == "current" and excluded(app) == set()
    [card] = dashboard.inbox(conn, OWNER)["items"]
    assert (card["kind"], card["kind_label"], card["text"]) == ("forget_ask", "Asked to forget", text)
    assert card["reason"].startswith("Fran asked Dom to forget this. ")
    await ask(app, {"fact": fact}, GROUP, msg=6)  # asking again makes no second card
    assert len(inbox(app)) == 1


async def test_a_message_that_doesnt_ask_changes_nothing(make_app):
    app = await start(make_app)
    fact = await told(app)
    app.dispatch.jev = CorrectionJev(choice="no")
    await ask(app, {"fact": fact}, said="lol forget it")
    assert "Fran is allergic to peanuts" in facts(app) and inbox(app) == []


async def test_nobody_can_have_someone_elses_words_forgotten(make_app):
    app = await start(make_app)
    app.dispatch.jev = CorrectionJev(**SURE)
    fact = await told(app, GROUP)
    await ask(app, {"fact": fact}, GROUP, said="dom forget fran's peanuts thing", sender=BOB)
    assert "Fran is allergic to peanuts" in facts(app)
    assert inbox(app)[0]["reason"].startswith("Bob asked Dom to forget this. It didn't come only from them")


async def test_doms_own_words_a_forward_and_a_fact_not_shown_forget_nothing(make_app):
    app = await start(make_app)
    app.dispatch.jev = CorrectionJev(**SURE)
    fact = await told(app)
    hidden = seed(app, "owner", "Has a secret garden")
    await ask(app, {"fact": hidden})
    await put(app, FRIEND, 6, "forget the peanuts", role="assistant")
    await ask(app, {"fact": fact, "msg": 6}, msg=7, said="hm")
    await put(app, FRIEND, 8, "forget the peanuts")
    app.store._conn.execute("UPDATE messages SET forwarded = 1 WHERE msg_id = 8")
    await ask(app, {"fact": fact, "msg": 8}, msg=9, said="look what Al sent")
    assert {"Fran is allergic to peanuts", "Has a secret garden"} <= set(facts(app)) and inbox(app) == []


@pytest.mark.parametrize("sure", [True, False])
async def test_words_taken_back_before_they_are_filed_are_never_saved(make_app, sure):
    app = await start(make_app)
    app.dispatch.jev = CorrectionJev(**SURE) if sure else None
    await put(app, FRIEND, 1, "I got fired today")
    await put(app, FRIEND, 2, "I moved to Oslo")
    await ask(app, {"told": 1}, msg=3, said="forget I told you about the job", more=[
        {"op": "add", "about": f"person:{FRIEND}", "text": "Fran lost their job", "voice": "said", "msg": 1},
        {"op": "add", "about": f"person:{FRIEND}", "text": "Fran lives in Oslo", "voice": "said", "msg": 2},
    ])
    assert set(facts(app)) == {"Fran lives in Oslo"}
    assert excluded(app) == ({1, 3} if sure else set())


async def test_the_same_pass_cannot_save_it_again(make_app):
    app = await start(make_app)
    app.dispatch.jev = CorrectionJev(**SURE)
    fact = await told(app)
    await ask(app, {"fact": fact}, more=[
        {"op": "add", "about": f"person:{FRIEND}", "text": "Fran is allergic to peanuts", "voice": "said", "msg": 5}])
    assert facts(app) == {}


async def test_a_failed_forget_keeps_the_fact_and_the_notes(make_app, monkeypatch):
    app = await start(make_app)
    app.dispatch.jev = CorrectionJev(**SURE)
    fact = await told(app)
    scrubbed = []
    monkeypatch.setattr(service, "scrub_notes", lambda *a: scrubbed.append(a))
    monkeypatch.setattr(forget_request, "_leave_out", lambda *a: (_ for _ in ()).throw(engine.Refused("broken")))
    await ask(app, {"fact": fact}, more=[
        {"op": "add", "about": f"person:{FRIEND}", "text": "Fran is allergic to peanuts and dust", "voice": "said", "msg": 5}])
    assert set(facts(app)) == {"Fran is allergic to peanuts", "Fran is allergic to peanuts and dust"} and scrubbed == []


async def test_the_owner_answers_the_card(make_app):
    app = await start(make_app)
    app.dispatch.jev = CorrectionJev(choice="unclear")
    conn = app.store._conn
    fact = await told(app)
    await ask(app, {"fact": fact}, said="forget that")
    card = inbox(app)[0]["id"]
    with pytest.raises(engine.Refused):  # "Use the new one" means nothing here
        await app.store.pac_tx(dashboard.resolve, OWNER, card, "accept", None, app.dispatch.now())
    await app.store.pac_tx(dashboard.resolve, OWNER, card, "dismiss", None, app.dispatch.now())
    assert "Fran is allergic to peanuts" in facts(app)
    await ask(app, {"fact": fact}, msg=6)
    card = inbox(app)[-1]["id"]
    await service.forget_asked(app, card)
    assert everywhere(app, "peanuts") == [] and excluded(app) == {1, 6}
    assert dashboard.inbox(conn, OWNER)["items"] == []
    with pytest.raises(engine.Refused):
        await service.forget_asked(app, card)


async def test_forget_is_only_for_a_forget_card(make_app):
    app = await start(make_app)
    fact = seed(app, "friend", "Fran likes tea")
    with app.store._tx() as conn:
        card = engine.open_unit(conn, "memory_pass", "x").inbox_create(
            "disputed", "Fran likes coffee", "why", target_fact_id=fact, payload='{"op": "update"}')
    with pytest.raises(engine.Refused):
        await service.forget_asked(app, card)
    assert "Fran likes tea" in facts(app)


async def test_the_owners_dm_is_not_offered_it(make_app):
    app = await start(make_app)
    app.dispatch.jev = CorrectionJev(**SURE)
    fact = seed(app, "owner", "Allergic to peanuts")
    await put(app, OWNER, 1, "forget the peanuts", sender=OWNER, name="Lou")
    app.script.contents.append(ops({"op": "forget", "fact": fact, "msg": 1}))
    assert await MemoryPass(app).run(OWNER)
    assert "Allergic to peanuts" in facts(app)
    assert "op\\\": \\\"forget" not in json.dumps(app.script.requests[-1]["messages"])
