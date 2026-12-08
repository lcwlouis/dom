"""The memory pass in layered mode (spec §4): structured ops through the engine, never the note files. A fact
someone "said" rests on a message a person wrote; the owner's DM may file onto any page; a change to a fact the owner
confirmed becomes an Inbox question; the PAC §11 fence holds; and no memory writer touches INTERESTS.md."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from tghelpers import FRIEND, GROUP, OWNER

from dom.memory import db, engine, migrate, writer
from dom.memory_pass import MemoryPass
from dom.models import StoredMessage

LONG_AGO = "2025-12-31T10:00:{:02d}+00:00"
# Built at run time so no credential-shaped literal sits in the source (scripts/check_public.py).
FAKE_PROVIDER_KEY = "sk" + "-" + "abcdefghijklmnopqrstuvwxyz123456"
FAKE_GITHUB_TOKEN = "gh" + "p_" + "abcdefghijklmnopqrstuvwxyz0123456789"


def ops(*items):
    return json.dumps({"ops": list(items)})


async def layered(make_app, *replies):
    app = make_app(contents=replies)
    app.config = app.config.model_copy(update={"memory": app.config.memory.model_copy(update={"layered": True})})
    from dom.memory import service

    await service.start(app)
    assert migrate.migrated(app.store._conn)
    await app.store.set_chat_auth_status(str(GROUP), "approved", title="Study Group")
    return app


async def put(app, chat_id, msg_id, text, sender=FRIEND, name="Fran", role="user"):
    await app.store.record_new_message(StoredMessage(
        chat_id=str(chat_id), msg_id=msg_id, sender_user_id=sender if role == "user" else None,
        authored=role == "user" and sender == OWNER, sender_name=name if role == "user" else "", role=role,
        is_bot=role == "assistant", visibility_scope=app.store.visibility_for(chat_id),
        text=text, created_at=LONG_AGO.format(msg_id % 60),
    ))


def facts(app):
    return {f["text"]: f for f in db.facts(app.store._conn, layers=db.LAYERS, statuses=db.STATUSES)}


def inbox(app):
    return [dict(r) for r in app.store._conn.execute("SELECT * FROM memory_inbox ORDER BY id")]


def seed(app, page, text, *, confirmed=False, override=None):
    with app.store._tx() as conn:
        unit = engine.open_unit(conn, "owner", "seed")
        entity = {"owner": lambda: db.owner_entity(conn, OWNER),
                  "friend": lambda: db.person_entity(conn, OWNER, FRIEND, "Fran")}[page]()
        return unit.add(entity, text, voice="said", source_kind="owner", confirmed=confirmed, override=override)


async def test_the_owner_dm_files_onto_his_page_and_tells_him(make_app):
    app = await layered(make_app, ops(
        {"op": "add", "about": "owner", "text": "Allergic to peanuts", "voice": "said", "msg": 1},
        {"op": "add", "about": f"person:{FRIEND}", "text": "Fran is moving to Oslo", "voice": "said", "msg": 1},
    ))
    await put(app, OWNER, 1, "I'm allergic to peanuts, and Fran is moving to Oslo", sender=OWNER, name="Lou")
    sent = []
    app.bot.send_message = _record(sent, app.bot.send_message)
    assert await MemoryPass(app).run(OWNER)
    f = facts(app)
    peanuts = f["Allergic to peanuts"]
    assert (peanuts["entity_kind"], peanuts["voice"], peanuts["source_chat_id"]) == ("owner", "said", str(OWNER))
    assert db.audience(peanuts, str(OWNER)) == "owner_dm"
    assert f["Fran is moving to Oslo"]["entity_kind"] == "person"
    assert db.audience(f["Fran is moving to Oslo"], str(OWNER)) == "owner_dm"
    assert [tuple(r) for r in app.store._conn.execute("SELECT actor, chat_id FROM memory_change_units "
                                                       "WHERE actor = 'memory_pass'")] == [("memory_pass", str(OWNER))]
    assert not (app.home.root / "private/NOTES.md").exists()  # the notes are not written
    assert await app.store.get_memory_cursor(OWNER) == 1
    assert any("Allergic to peanuts" in json.dumps(call) for call in sent)


def _record(sent, original):
    async def send(*args, **kwargs):
        sent.append({"args": [str(a) for a in args], "kwargs": {k: str(v) for k, v in kwargs.items()}})
        return await original(*args, **kwargs)
    return send


async def test_a_group_fact_stays_in_the_group_and_needs_a_person_to_have_said_it(make_app):
    app = await layered(make_app, ops(
        {"op": "add", "about": f"person:{FRIEND}", "text": "Vegetarian", "voice": "said", "msg": 5},
        {"op": "add", "about": f"person:{FRIEND}", "text": "Loves dumplings", "voice": "said", "msg": 6},
        {"op": "add", "about": f"person:{FRIEND}", "text": "Hates mornings", "voice": "said"},
        {"op": "add", "about": "group", "text": "Meets on Fridays", "voice": "inferred"},
    ))
    await put(app, GROUP, 5, "I'm vegetarian")
    await put(app, GROUP, 6, "Fran loves dumplings, I think", role="assistant")
    await put(app, GROUP, 7, "see you friday!")
    assert await MemoryPass(app).run(GROUP)
    f = facts(app)
    assert db.audience(f["Vegetarian"], str(OWNER)) == f"chat:{GROUP}"
    assert f["Vegetarian"]["said_by_entity_id"] == f["Vegetarian"]["about_entity_id"]
    assert "Loves dumplings" not in f and "Hates mornings" not in f  # Dom's words, or nobody's, are never "said"
    assert {i["proposed_text"] for i in inbox(app) if i["kind"] == "unfiled"} == {"Loves dumplings", "Hates mornings"}
    assert (f["Meets on Fridays"]["entity_kind"], f["Meets on Fridays"]["voice"]) == ("group", "inferred")
    assert db.audience(f["Meets on Fridays"], str(OWNER)) == f"chat:{GROUP}"


async def test_the_model_sees_only_what_this_chat_may_see(make_app):
    app = await layered(make_app, ops())
    seed(app, "owner", "OWNER-ONLY saving for a flat")
    seed(app, "friend", "FRIEND-ANY loves cats", override="any")
    await put(app, GROUP, 5, "cats and flats")
    await MemoryPass(app).run(GROUP)
    content = json.dumps(app.script.requests[0]["messages"])
    assert "FRIEND-ANY loves cats" in content and "OWNER-ONLY" not in content


async def test_changing_a_fact_the_owner_confirmed_asks_him_instead(make_app):
    app = await layered(make_app)
    kept = seed(app, "friend", "Lives in Leeds", confirmed=True, override="any")
    loose = seed(app, "friend", "Works at a bakery", override="any")
    app.script.contents.append(ops(
        {"op": "update", "fact": kept, "text": "Lives in York", "msg": 5},
        {"op": "update", "fact": loose, "text": "Works at a cafe", "msg": 5},
    ))
    await put(app, GROUP, 5, "I moved to York and work at a cafe now")
    assert await MemoryPass(app).run(GROUP)
    f = facts(app)
    assert f["Lives in Leeds"]["status"] == "current" and "Lives in York" not in f
    card = next(i for i in inbox(app) if i["kind"] == "disputed")
    assert (card["target_fact_id"], card["proposed_text"]) == (kept, "Lives in York")
    assert f["Works at a bakery"]["status"] == "replaced"
    assert f["Works at a bakery"]["superseded_by_fact_id"] == f["Works at a cafe"]["id"]


async def test_the_owner_may_change_his_own_confirmed_fact_from_his_dm(make_app):
    app = await layered(make_app)
    kept = seed(app, "owner", "Works as a nurse", confirmed=True)
    app.script.contents.append(ops({"op": "update", "fact": kept, "text": "Works as a doctor", "msg": 1},
                                   {"op": "outdated", "fact": kept, "msg": 1}))
    await put(app, OWNER, 1, "I'm a doctor now", sender=OWNER, name="Lou")
    assert await MemoryPass(app).run(OWNER)
    f = facts(app)
    assert f["Works as a nurse"]["status"] == "replaced" and f["Works as a doctor"]["status"] == "current"


async def test_a_fact_outside_this_chat_cannot_be_changed(make_app):
    app = await layered(make_app)
    private = seed(app, "owner", "Saving for a flat")
    app.script.contents.append(ops({"op": "outdated", "fact": private, "msg": 5},
                                   {"op": "update", "fact": private, "text": "Bought a flat", "msg": 5}))
    await put(app, GROUP, 5, "he bought a flat")
    assert await MemoryPass(app).run(GROUP)
    f = facts(app)
    assert f["Saving for a flat"]["status"] == "current" and "Bought a flat" not in f


async def test_the_status_fence_keeps_a_statused_window_to_this_chats_page(make_app):
    from dom.active_context.seeds import COVERS

    app = await layered(make_app, ops(
        {"op": "add", "about": f"person:{FRIEND}", "text": "Likes trivia", "voice": "said", "msg": 5},
        {"op": "add", "about": "group", "text": f"Lou {COVERS['tired']}", "voice": "inferred"},
        {"op": "add", "about": "group", "text": "Trivia night is on Tuesdays", "voice": "said", "msg": 5},
    ))
    await put(app, GROUP, 5, "trivia on tuesdays?")
    await put(app, GROUP, 6, "Lou is too tired to hang out", role="assistant")
    app.store._conn.execute("UPDATE messages SET pac_seen = 1 WHERE chat_id = ? AND msg_id = 6", (str(GROUP),))
    assert await MemoryPass(app).run(GROUP)
    f = facts(app)
    assert set(f) == {"Trivia night is on Tuesdays"}
    assert "owner's status" in app.script.requests[0]["messages"][0]["content"]


async def test_capability_lines_and_nags_are_never_saved(make_app):
    app = await layered(make_app, ops(
        {"op": "add", "about": "owner", "text": "Dom can't see videos", "voice": "said", "msg": 1},
        {"op": "add", "about": "owner", "text": "Remind him every hour until he says done", "voice": "said", "msg": 1},
    ))
    await put(app, OWNER, 1, "you can't see videos, and nag me hourly until I say done", sender=OWNER, name="Lou")
    assert await MemoryPass(app).run(OWNER)
    assert facts(app) == {}


async def test_an_unreadable_reply_writes_nothing_and_still_moves_on(make_app):
    app = await layered(make_app, "not json")
    await put(app, GROUP, 5, "hello")
    assert await MemoryPass(app).run(GROUP)
    assert facts(app) == {} and await app.store.get_memory_cursor(GROUP) == 5


async def test_a_pass_is_one_unit_the_owner_can_undo(make_app):
    app = await layered(make_app, ops(
        {"op": "add", "about": f"person:{FRIEND}", "text": "Vegetarian", "voice": "said", "msg": 5},
        {"op": "add", "about": "group", "text": "Meets on Fridays", "voice": "said", "msg": 5},
    ))
    await put(app, GROUP, 5, "I'm vegetarian; we meet fridays")
    await MemoryPass(app).run(GROUP)
    unit = app.store._conn.execute("SELECT id FROM memory_change_units WHERE actor = 'memory_pass'").fetchone()[0]
    with app.store._tx() as conn:
        engine.undo_unit(conn, unit)
    assert facts(app) == {}


def test_no_memory_writer_writes_interests_md():
    """#211: the interests file is read-only, Remove only, and never written by a memory writer."""
    root = Path(__file__).resolve().parents[1] / "dom"
    writers = [*sorted((root / "memory").glob("*.py")), root / "memory_pass.py", root / "memory_import.py",
               root / "memory_edit.py", root / "memory_doctor.py"]
    literal = re.compile(r"""["'][^"'\n]*INTERESTS(?:\.md)?["']""")
    for path in writers:
        assert not literal.search(path.read_text(encoding="utf-8")), path.name


@pytest.mark.parametrize("about, scope, chat, ok", [
    ("owner", "owner_dm", OWNER, True),
    ("place:boulder-gym", "owner_dm", OWNER, True),
    ("group", "group", GROUP, True),
    ("group", "owner_dm", OWNER, False),
    (f"person:{FRIEND}", "friend_dm", FRIEND, True),
    ("topic:general", "group", GROUP, False),
    ("place:Bad Slug!", "owner_dm", OWNER, False),
    ("person:abc", "group", GROUP, False),
])
def test_which_pages_a_chat_may_file_onto(about, scope, chat, ok):
    assert (writer.page_ref(about, scope, chat) is not None) == ok


# ---- the importer in layered mode ----------------------------------------------------------------------------


async def test_imported_facts_are_filed_on_the_owners_page_after_a_secret_screen(make_app, monkeypatch):
    app = await layered(make_app)
    for text in ("Has two sisters", "My bank password is hunter22", FAKE_PROVIDER_KEY, "Dom can't see videos"):
        assert await app.memory_import.stage(text, "import:chatgpt")

    async def downtime():
        return True

    monkeypatch.setattr(app.memory_import, "is_downtime", downtime)
    result = await app.memory_import.organize_downtime()
    assert result["placed"] == 1 and result["remaining"] == 0
    sisters = facts(app)["Has two sisters"]
    assert (sisters["entity_kind"], sisters["source_kind"], sisters["layer"]) == ("owner", "import", "warm")
    assert db.audience(sisters, str(OWNER)) == "owner_dm"
    batch = app.store._conn.execute("SELECT import_batch_id FROM memory_fact_sources WHERE fact_id = ?",
                                    (sisters["id"],)).fetchone()[0]
    assert batch == "import:chatgpt"
    refused = {i["proposed_text"]: i for i in inbox(app) if i["kind"] == "import_fact"}
    assert set(refused) == {"(held back: it looks like a password or key)", "Dom can't see videos"}
    assert all(i["state"] == "refused" for i in refused.values())
    assert not any("hunter22" in json.dumps(i) or "sk-abc" in json.dumps(i) for i in inbox(app))
    assert await app.memory_import.staged() == []
    assert app.script.requests == []  # filing needs no model call
    assert [tuple(r) for r in app.store._conn.execute("SELECT actor FROM memory_change_units WHERE actor = 'import'")] == [("import",)]


@pytest.mark.parametrize("text, secret", [
    ("Has two sisters", False),
    ("Phone is +65 9123 4567", False),
    ("My password: hunter22", True),
    ("api key = abcd1234efgh", True),
    (FAKE_GITHUB_TOKEN, True),
    ("Card 4111 1111 1111 1111", True),
    ("-----BEGIN RSA PRIVATE KEY-----", True),
    ("Recovery phrase is apple banana cherry", True),
])
def test_the_secret_screen(text, secret):
    from dom.memory import screen

    assert screen.looks_secret(text) == secret
