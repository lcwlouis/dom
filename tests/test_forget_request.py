"""A friend or group member asks Dom to forget something (`dom.memory.forget_request`): their own words go for good on
their word, and anything else becomes the owner's Forget or Keep card."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from test_memory_writer import CorrectionJev, facts, inbox, layered, ops, put, seed
from tghelpers import FRIEND, GROUP, OWNER

from dom.jev import JevUnavailable
from dom.memory import dashboard, db, engine, forget_request, migrate, service
from dom.memory_pass import MemoryPass
from dom.models import VISIBILITY_OWNER_PRIVATE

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


@pytest.mark.parametrize("cleanup", ["read error", "unexpected error", "success"])
async def test_chat_forget_reports_incomplete_note_cleanup_to_the_owner(make_app, monkeypatch, cleanup):
    app = await start(make_app)
    app.dispatch.jev = CorrectionJev(**SURE)
    fact = await told(app)
    rel = "private/USER.md"
    note = app.home.root / rel
    note.parent.mkdir(exist_ok=True)
    note.write_text(f"- {PEANUTS}\n- Drinks tea\n", encoding="utf-8")
    real_read = Path.read_text

    def unreadable(path, *args, **kwargs):
        if path == note:
            raise PermissionError("denied")
        return real_read(path, *args, **kwargs)

    def interrupted(*args, **kwargs):
        raise RuntimeError("cleanup interrupted")

    if cleanup == "read error":
        monkeypatch.setattr(Path, "read_text", unreadable)
    elif cleanup == "unexpected error":
        monkeypatch.setattr(migrate, "scrub_notes", interrupted)

    await ask(app, {"fact": fact})
    assert everywhere(app, "peanuts") == []
    assert excluded(app) == {1, 5}
    assert ("peanuts" in real_read(note, encoding="utf-8")) == (cleanup != "success")
    events = list(app.store._conn.execute(
        "SELECT chat_id, visibility_scope, text FROM messages WHERE role = 'event' "
        "AND (text LIKE '%clean up%' OR text LIKE '%Cleanup%')"
    ))
    if cleanup == "success":
        assert events == []
    else:
        [(chat, visibility, text)] = events
        assert (chat, visibility) == (str(OWNER), VISIBILITY_OWNER_PRIVATE)
        assert "removed a fact from memory" in text
        assert "peanuts" not in text
        if cleanup == "read error":
            assert rel in text
        else:
            assert "could not finish" in text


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


# ---- the independent review of PR 507 ----------------------------------------------------------------------------


def card(app):
    [item] = [i for i in dashboard.inbox(app.store._conn, OWNER)["items"] if i["kind"] == "forget_ask"]
    return item


PEANUTS = "Fran is allergic to peanuts"


async def test_one_anonymous_admin_cannot_forget_anothers_words(make_app):
    """Everyone who writes as the group shares its id, so it is nobody's word in particular."""
    app = await start(make_app)
    app.dispatch.jev = CorrectionJev(**SURE)
    await put(app, GROUP, 1, "we meet on fridays", sender=GROUP, name="Study Group")
    app.script.contents.append(ops({"op": "add", "about": "group", "text": "Meets on Fridays", "voice": "said", "msg": 1}))
    assert await MemoryPass(app).run(GROUP)
    await ask(app, {"fact": facts(app)["Meets on Fridays"]["id"]}, GROUP, sender=GROUP)
    assert "Meets on Fridays" in facts(app)
    assert "Dom can't tell who asked" in card(app)["reason"]
    await put(app, GROUP, 6, "the code is on the door", sender=GROUP)
    await ask(app, {"told": 6}, GROUP, msg=7, sender=GROUP)
    assert excluded(app) == set()


async def test_what_they_only_forwarded_is_not_their_own_word(make_app):
    app = await start(make_app)
    app.dispatch.jev = CorrectionJev(**SURE)
    await put(app, FRIEND, 1, "Bob is moving to Oslo")
    app.store._conn.execute("UPDATE messages SET forwarded = 1 WHERE msg_id = 1")
    app.script.contents.append(ops(
        {"op": "add", "about": f"person:{FRIEND}", "text": "Bob is moving to Oslo", "voice": "said", "msg": 1}))
    assert await MemoryPass(app).run(FRIEND)
    await ask(app, {"fact": facts(app)["Bob is moving to Oslo"]["id"]})
    assert "Bob is moving to Oslo" in facts(app) and card(app)


@pytest.mark.parametrize("how", ["merge", "replace"])
async def test_a_fact_that_took_in_the_owners_own_waits_for_the_owner(make_app, how):
    app = await start(make_app)
    app.dispatch.jev = CorrectionJev(**SURE)
    fact = await told(app)
    mine = seed(app, "friend", "Fran can't have peanuts", confirmed=True)
    with app.store._tx() as conn:
        unit = engine.open_unit(conn, "owner", "one fact")
        unit.merge(fact, [mine]) if how == "merge" else unit.replace(mine, fact)
    await ask(app, {"fact": fact})
    assert PEANUTS in facts(app) and "An earlier version" in card(app)["reason"]


@pytest.mark.parametrize("change", ["text = 'actually keep it'", "is_deleted = 1"])
async def test_a_request_changed_while_jev_reads_it_deletes_nothing(make_app, change):
    app = await start(make_app)
    fact = await told(app)

    class Slow(CorrectionJev):
        async def decide(self, state, questions):
            app.store._conn.execute(f"UPDATE messages SET {change} WHERE msg_id = 5")
            return await super().decide(state, questions)

    app.dispatch.jev = Slow(**SURE)
    await ask(app, {"fact": fact})
    assert PEANUTS in facts(app)
    assert len(inbox(app)) == (0 if "deleted" in change else 1)


async def test_the_same_words_on_someone_elses_card_and_note_are_left_alone(make_app, monkeypatch):
    app = await start(make_app)
    app.dispatch.jev = CorrectionJev(**SURE)
    fact = await told(app)
    other = seed(app, "owner", "Allergic to nothing")
    seed(app, "owner", PEANUTS.upper(), confirmed=True)  # the owner's copy, in other capitals
    with app.store._tx() as conn:
        waiting = engine.open_unit(conn, "memory_pass", "x").inbox_create(
            "disputed", PEANUTS, "why", target_fact_id=other, payload='{"op": "update"}')
    scrubbed = []

    async def scrub(_app, words):
        scrubbed.append(words)

    monkeypatch.setattr(service, "scrub_notes", scrub)
    await ask(app, {"fact": fact})
    assert PEANUTS not in facts(app) and scrubbed == []
    row = db.inbox_row(app.store._conn, waiting)
    assert (row["proposed_text"], row["state"]) == (PEANUTS, "needs_owner")


async def test_a_blanked_card_can_never_be_accepted(make_app):
    app = await start(make_app)
    fact = seed(app, "owner", "Lives in Oslo")
    with app.store._tx() as conn:
        blank = engine.open_unit(conn, "memory_pass", "x").inbox_create(
            "disputed", engine.FORGOTTEN, "why", target_fact_id=fact, payload='{"op": "update"}')
    with pytest.raises(engine.Refused):
        await app.store.pac_tx(dashboard.resolve, OWNER, blank, "accept", None, app.dispatch.now())
    assert facts(app)["Lives in Oslo"]["status"] == "current"


async def test_dom_no_longer_finds_or_rereads_the_messages(make_app):
    from datetime import datetime, timezone

    app = await start(make_app)
    app.dispatch.jev = CorrectionJev(**SURE)
    fact = await told(app, GROUP)
    since, until = datetime(2025, 1, 1, tzinfo=timezone.utc), datetime(2027, 1, 1, tzinfo=timezone.utc)

    async def reads():
        found = [await app.store.search_chat_history("peanuts", str(chat)) for chat in (GROUP, OWNER)]
        nightly = await app.store.reflection_messages(since, until, private=False)
        _, suggestions = await app.store.noticing_messages_since(since, until)
        return [bool(f) for f in found] + ["peanuts" in nightly, "peanuts" in str(suggestions)]

    assert await reads() == [True] * 4
    await ask(app, {"fact": fact}, GROUP)
    assert await reads() == [False] * 4


async def test_someone_else_saying_it_in_the_same_batch_counts(make_app):
    app = await start(make_app)
    app.dispatch.jev = CorrectionJev(**SURE)
    fact = await told(app, GROUP)
    await put(app, GROUP, 4, "Fran is allergic to peanuts, careful", sender=BOB, name="Bob")
    await ask(app, {"fact": fact}, GROUP, more=[
        {"op": "add", "about": f"person:{FRIEND}", "text": PEANUTS, "voice": "said", "msg": 4}])
    assert len(db.sources(app.store._conn, fact)) == 2 and card(app)


async def test_nothing_is_filed_from_the_request_itself(make_app):
    app = await start(make_app)
    app.dispatch.jev = CorrectionJev(**SURE)
    fact = await told(app)
    await ask(app, {"fact": fact}, more=[
        {"op": "add", "about": f"person:{FRIEND}", "text": "Fran cannot eat groundnuts", "voice": "said", "msg": 5}])
    assert facts(app) == {}


@pytest.mark.parametrize("asked_before", [False, True])
async def test_nothing_is_filed_from_a_request_the_owner_decides(make_app, asked_before):
    app = await start(make_app)
    fact = await told(app)  # no Jev, so the owner decides
    if asked_before:
        await ask(app, {"fact": fact}, msg=4)
    await ask(app, {"fact": fact}, more=[
        {"op": "add", "about": f"person:{FRIEND}", "text": "Fran cannot eat groundnuts", "voice": "said", "msg": 5}])
    assert set(facts(app)) == {PEANUTS}
    await service.forget_asked(app, card(app)["id"])
    assert facts(app) == {}


async def test_a_second_request_for_what_just_went_files_nothing(make_app):
    app = await start(make_app)
    app.dispatch.jev = CorrectionJev(**SURE)
    fact = await told(app)
    await put(app, FRIEND, 4, "forget the peanuts")
    await ask(app, {"fact": fact}, said="really, forget it", more=[
        {"op": "forget", "msg": 4, "fact": fact},
        {"op": "add", "about": f"person:{FRIEND}", "text": "Fran cannot eat groundnuts", "voice": "said", "msg": 5}])
    assert facts(app) == {}


@pytest.mark.parametrize("whose", ["anonymous", "forwarded"])
async def test_taking_back_what_isnt_plainly_theirs_stops_nothing_else(make_app, whose):
    app = await start(make_app)
    app.dispatch.jev = CorrectionJev(**SURE)
    sender = GROUP if whose == "anonymous" else FRIEND
    await put(app, GROUP, 1, "we meet on fridays", sender=sender, name="Study Group")
    if whose == "forwarded":
        app.store._conn.execute("UPDATE messages SET forwarded = 1 WHERE msg_id = 1")
    await ask(app, {"told": 1}, GROUP, sender=sender, more=[
        {"op": "add", "about": "group", "text": "Meets on Fridays", "voice": "said", "msg": 1}])
    assert "Meets on Fridays" in facts(app) and excluded(app) == set()


async def test_a_message_edited_while_jev_reads_it_stays_in_reach(make_app):
    """What it said then isn't saved; what it says now was never asked about."""
    app = await start(make_app)

    class Slow(CorrectionJev):
        async def decide(self, state, questions):
            app.store._conn.execute("UPDATE messages SET text = 'I live in Oslo' WHERE msg_id = 1")
            return await super().decide(state, questions)

    app.dispatch.jev = Slow(**SURE)
    await put(app, FRIEND, 1, "I got fired today")
    await ask(app, {"told": 1}, said="forget I told you about the job", more=[
        {"op": "add", "about": f"person:{FRIEND}", "text": "Fran lost their job", "voice": "said", "msg": 1}])
    assert facts(app) == {} and excluded(app) == {5}


async def test_a_message_taken_back_backs_no_other_fact(make_app):
    app = await start(make_app)
    app.dispatch.jev = CorrectionJev(**SURE)
    fact = await told(app)
    await put(app, FRIEND, 3, "yes still peanuts")
    await ask(app, {"told": 3}, more=[{"op": "still", "fact": fact, "msg": 3}])
    assert len(db.sources(app.store._conn, fact)) == 1


async def test_jev_reads_the_whole_request_or_the_owner_decides(make_app):
    app = await start(make_app)
    app.dispatch.jev = jev = CorrectionJev(**SURE)
    fact = await told(app)
    await ask(app, {"fact": fact}, said="forget the peanuts " + "la " * 300 + "no wait, keep it")
    assert "no wait, keep it" in jev.asked[-1][0]
    fact = await told(app, text="Fran likes tea", said="I like tea", msg=6)
    await ask(app, {"fact": fact}, msg=7, said="forget the tea " + "la " * 2000 + "no wait, keep it")
    assert "Fran likes tea" in facts(app) and card(app)["text"] == "Fran likes tea"


async def test_the_owners_forget_takes_the_askers_earlier_version_and_only_a_live_fact(make_app):
    app = await start(make_app)
    app.dispatch.jev = CorrectionJev(choice="unclear")
    fact = await told(app)
    await put(app, FRIEND, 2, "it's cashews actually")
    app.script.contents.append(ops({"op": "update", "fact": fact, "text": "Fran is allergic to cashews", "msg": 2}))
    assert await MemoryPass(app).run(FRIEND)
    await ask(app, {"fact": facts(app)["Fran is allergic to cashews"]["id"]}, said="forget that")
    assert "earlier versions" in card(app)["reason"]
    await service.forget_asked(app, card(app)["id"])
    assert facts(app) == {} and everywhere(app, "peanuts") == everywhere(app, "cashews") == []
    assert app.store._conn.execute("SELECT 1 FROM memory_change_units WHERE label = "
                                   "'Forgot a fact, as Fran asked and you agreed'").fetchone()

    fact = await told(app, msg=6)
    await ask(app, {"fact": fact}, msg=7)
    waiting = card(app)["id"]
    with app.store._tx() as conn:
        unit = engine.open_unit(conn, "owner", "x")
        unit.replace(fact, unit.add(db.owner_entity(conn, OWNER), "Fran eats anything", voice="said", source_kind="owner"))
    with pytest.raises(engine.Refused, match="fact_changed"):
        await service.forget_asked(app, waiting)


async def test_a_planned_message_and_an_edit_card_lose_the_words_too(make_app):
    app = await start(make_app)
    app.dispatch.jev = CorrectionJev(**SURE)
    fact, conn = await told(app), app.store._conn
    at = "2026-01-01T00:00:00+00:00"
    conn.execute("INSERT INTO mind (id, kind, source_chat_id, source_msg_chat_id, source_scope, source_msg_id, gist, state, "
                 "created_at, updated_at, expires_at) VALUES (9, 'news', ?, ?, 'friend_dm', 1, 'the peanuts', 'waiting', ?, ?, '9')",
                 (FRIEND, FRIEND, at, at))
    for number, kind, body in ((1, "cross_chat", {"text": "Fran and peanuts", "reason": "peanuts"}),
                               (2, "memory_edit", {"op": "correct", "page": 1, "fact": fact, "version": "x", "file": "Fran's page",
                                                   "old": PEANUTS, "new": "peanuts!", "diff": "peanuts", "reason": "peanuts"})):
        conn.execute("INSERT INTO proposals (id, kind, title, body_json, created_at, source) VALUES (?, ?, 'x: peanuts', ?, ?, 'chat')"
                     if number == 2 else
                     "INSERT INTO proposals (id, kind, title, body_json, created_at, source) VALUES (?, ?, 'Send a message', ?, ?, 'chat')",
                     (number, kind, json.dumps(body), at))
    conn.execute("INSERT INTO cross_chat (kind, source_chat_id, target_chat_id, text, status, proposal_id, created_at, updated_at, "
                 "mind_id) VALUES ('message', ?, ?, 'Fran and peanuts', 'awaiting_approval', 1, ?, ?, 9)", (FRIEND, OWNER, at, at))
    await ask(app, {"fact": fact})
    for table in ("mind", "cross_chat", "proposals"):
        assert not any("peanuts" in str(tuple(row)) for row in conn.execute(f"SELECT * FROM {table}")), table
    assert tuple(conn.execute("SELECT status, drop_reason FROM cross_chat").fetchone()) == ("dropped", "asked to forget")
    assert {r[0] for r in conn.execute("SELECT status FROM proposals")} == {"expired"}


async def test_a_failed_op_leaves_nothing_behind_and_a_malformed_one_stops_nothing(make_app, monkeypatch):
    app = await start(make_app)
    app.dispatch.jev = CorrectionJev(**SURE)
    fact = await told(app)
    await put(app, FRIEND, 3, "I moved to Oslo")
    real = forget_request._leave_out
    monkeypatch.setattr(forget_request, "_leave_out", lambda *a: (_ for _ in ()).throw(engine.Refused("broken")))
    oslo = {"op": "add", "about": f"person:{FRIEND}", "text": "Fran lives in Oslo", "voice": "said", "msg": 3}
    await ask(app, {"told": 3}, msg=4, more=[oslo])
    assert "Fran lives in Oslo" in facts(app)
    monkeypatch.setattr(forget_request, "_leave_out", real)
    await ask(app, {"fact": fact}, more=[{"op": "still", "fact": fact, "msg": 5, "text": 7}])
    assert PEANUTS not in facts(app) and await app.store.get_memory_cursor(FRIEND) == 5
