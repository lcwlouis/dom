"""What Dom privately knows, once layered memory is ready, comes from the facts (`dom.memory.known`), not the private
notes frozen at the move (KL1, KL2, KL7): the leak checks, the journal, the noticings, the own-work plan and the
import's duplicate check all read the facts, by audience."""

import json
import sqlite3
from types import SimpleNamespace

import pytest

from dom import doctor, guard
from dom.memory import db, engine, known
from dom.noticings import r13_facts
from test_cross_chat import approve_chat
from test_memory_writer import layered, put
from tghelpers import FRIEND, GROUP, OWNER, tg

SECRET = "Is being treated for stage three lymphoma at Mount Elizabeth"
GROUP_FACT = "The book club meets at Tanjong Pagar on the first Sunday"
SHARED = "Dom's favourite tram line is the number 28"
FROZEN = "Lives in an old flat near the canal"


def add(app, page, text, voice="said", **kwargs):
    with app.store._tx() as conn:
        unit = engine.open_unit(conn, "owner", "seed")
        entity = {
            "owner": lambda: db.owner_entity(conn, OWNER),
            "group": lambda: db.group_entity(conn, OWNER, GROUP, "Study Group"),
            "topic": lambda: db.ensure_entity(conn, "topic", "trams", "Trams", str(OWNER)),
            "friend": lambda: db.person_entity(conn, OWNER, FRIEND, "Fran"),
        }[page]()
        return unit.add(entity, text, voice=voice, **kwargs)


async def seeded(make_app, *replies):
    app = await layered(make_app, *replies)
    app.home.scoped(allow_private=True).write_file("private/USER.md", f"- {FROZEN}\n")  # the frozen copy, edited by hand
    add(app, "owner", SECRET, source_kind="owner", confirmed=True)
    add(app, "group", GROUP_FACT, voice="inferred", source_kind="chat", source_chat_id=str(GROUP))
    add(app, "topic", SHARED, source_kind="owner", override="any")
    return app


async def test_the_leak_reference_is_the_private_facts_once_memory_moved(make_app):
    app = await seeded(make_app)
    everything = guard.private_note_lines(app.home)
    assert SECRET in everything and GROUP_FACT in everything
    assert SHARED not in everything  # every chat may read it: not private anywhere
    assert FROZEN not in everything  # the frozen note is no longer what Dom knows
    terms, complete = guard.private_term_set(app.home)
    assert complete and "mount elizabeth" in terms
    with pytest.raises(ValueError):
        guard.check_local_private_text(app.config, app.home, [f"A page that says: {SECRET}."])
    guard.check_local_private_text(app.config, app.home, [f"A page that says: {FROZEN}."])


async def test_doctor_measures_the_leak_check_on_the_chat_with_the_most_private_facts(make_app, monkeypatch):
    app = await seeded(make_app)
    app.config = app.config.model_copy(update={"leak_check": True})
    monkeypatch.setattr(guard, "MAX_PRIVATE_PART_CHARS", 100)  # one fact a part
    monkeypatch.setattr(guard, "MAX_PRIVATE_PARTS", 2)
    group_only = doctor._leak_check(app.config, app.home.root)  # the group may read its own fact: one is private there
    assert group_only.status == "ok" and "50%" in group_only.detail
    await approve_chat(app, FRIEND)
    most = doctor._leak_check(app.config, app.home.root)  # both are private in a friend's DM
    assert most.status == "warn" and "100%" in most.detail
    assert "lymphoma" not in most.detail and "book club" not in most.detail


async def test_the_leak_reference_for_a_chat_leaves_out_what_that_chat_may_read(make_app):
    app = await seeded(make_app)
    in_group = guard.private_note_lines(app.home, GROUP)
    assert SECRET in in_group and GROUP_FACT not in in_group  # said there: no leak to repeat it there
    in_dm = guard.private_note_lines(app.home, FRIEND)
    assert SECRET in in_dm and GROUP_FACT in in_dm  # said in the group: private in a friend's DM
    assert guard.private_note_lines(app.home, OWNER) == ""  # the owner's DM reads everything


async def test_a_group_message_is_judged_against_the_facts_it_may_not_read(make_app, monkeypatch):
    app = await seeded(make_app)
    _, private = await scored_reference(app, monkeypatch, GROUP)
    assert SECRET in private and GROUP_FACT not in private


async def scored_reference(app, monkeypatch, chat_id, thread_id=None):
    seen = {}

    async def leak_score(jev, private, text, **kwargs):
        seen["private"] = private
        return 0.0

    monkeypatch.setattr(guard, "leak_score", leak_score)
    score = await guard.chat_leak_score(app, object(), chat_id, "Say hi to everyone", thread_id=thread_id)
    return score, seen.get("private")


async def test_a_person_counts_as_present_only_while_in_the_chats_window(make_app, monkeypatch):
    """The prompt sees an Anywhere fact about Fran in a group only while Fran is in its window; the leak check's
    reference holds it back on the same terms, so a group Fran wrote in months ago can't be told it as harmless."""
    app = await seeded(make_app)
    app.config = app.config.model_copy(update={"window_size": 10})
    fran = "Is moving to Melbourne in March for a new job"
    add(app, "friend", fran, source_kind="owner", override="any")
    await put(app, GROUP, 1, "Hello all")  # Fran, long before the window
    for msg_id in range(2, 13):
        await put(app, GROUP, msg_id, f"Message {msg_id}", sender=4242, name="Sam")
    _, private = await scored_reference(app, monkeypatch, GROUP)
    assert fran in private
    await put(app, GROUP, 13, "Back again")  # Fran is in the window now: the prompt there reads the fact
    _, private = await scored_reference(app, monkeypatch, GROUP)
    assert fran not in private and SECRET in private


async def test_a_side_thread_is_judged_with_the_people_in_its_own_window(make_app, monkeypatch):
    """A topic's or side thread's prompt reads that thread's window, so the leak check counts its people as present:
    with only Fran in the thread, Dom wishing Fran luck with the move is not a leak there."""
    from dom.models import StoredMessage

    app = await seeded(make_app)
    fran = "Is moving to Melbourne in March for a new job"
    add(app, "friend", fran, source_kind="owner", override="any")
    await put(app, GROUP, 1, "Morning", sender=4242, name="Sam")  # the main chat: Sam only
    await app.store.record_new_message(StoredMessage(
        chat_id=str(GROUP), msg_id=2, thread_id=77, sender_user_id=FRIEND, sender_name="Fran", role="user",
        visibility_scope=app.store.visibility_for(GROUP), text="Packing already", created_at="2026-01-01T10:02:00+00:00",
    ))
    _, private = await scored_reference(app, monkeypatch, GROUP)
    assert fran in private  # the main chat's window: Fran isn't there
    _, private = await scored_reference(app, monkeypatch, GROUP, thread_id=77)
    assert fran not in private


async def test_the_turn_checks_a_threaded_reply_against_its_threads_window(make_app, monkeypatch):
    app = await seeded(make_app)
    seen = []

    async def chat_leak_score(app, jev, chat_id, text, *, title="", view=None, thread_id=None, counts=None):
        seen.append(thread_id)
        return 0.0

    monkeypatch.setattr(guard, "chat_leak_score", chat_leak_score)
    app.config = app.config.model_copy(update={"leak_check": True})
    app.dispatch.jev = object()
    await app.dispatch._hold_text_for_leak_check(GROUP, "Good luck with the move!", "Study Group", thread_id=77)
    assert seen == [77]


async def test_an_unreadable_reference_holds_rather_than_passes(make_app, monkeypatch):
    from dom.plugins import tools as plugin_tools

    app = await seeded(make_app)

    def broken(self, chat_id=None, participants=()):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(known.Facts, "private", broken)
    with pytest.raises(guard.PrivateUnreadable):
        guard.private_note_lines(app.home)
    with pytest.raises(guard.PrivateUnreadable):  # Jev isn't asked: the caller holds, saying why
        await scored_reference(app, monkeypatch, GROUP)
    held = []

    async def notify_held(app, notice):
        held.append(notice)

    monkeypatch.setattr(guard, "notify_held", notify_held)
    app.jev = object()
    app.config = app.config.model_copy(update={"leak_check": True})
    plugin = SimpleNamespace(manifest=SimpleNamespace(network=True, name="lookup"))
    ctx = SimpleNamespace(chat_id=OWNER, model_allowed=None)
    assert await plugin_tools._held_by_leak_check(app, ctx, plugin, {"q": "anything"})
    assert held and "lookup" in held[0] and "couldn't all be read or checked" in held[0] and "looked like it leaked" not in held[0]


async def test_a_reply_the_notes_couldnt_be_checked_for_is_held_and_the_owner_told_why(make_app, monkeypatch):
    from test_guard import OUTGOING, FakeJev
    from test_usage import deliver, online

    app = await layered(make_app, OUTGOING)
    await online(app)
    app.config = app.config.model_copy(update={"leak_check": True})
    app.dispatch.jev = fake = FakeJev(0.0)

    def broken(self, chat_id=None, participants=()):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(known.Facts, "private", broken)
    await deliver(app, tg())
    assert not fake.scored and not app.bot.of("send", GROUP)
    [notice] = app.bot.of("send", OWNER)
    assert "couldn't all be read or checked" in notice[2] and "looked like it leaked" not in notice[2]


async def test_the_journal_reads_facts_by_audience(make_app):
    from dom import reflection
    from test_reflection import record

    app = await seeded(make_app, json.dumps({"entry": "a quiet day.", "mood": "calm", "nudges": {}}),
                       json.dumps({"entry": "kettle on."}))
    app.home.write_file("memory/MEMORY.md", "- FROZEN-PUBLIC-NOTE\n")
    await record(app, "Morning all", GROUP)
    await record(app, "Morning", OWNER, private=True)
    await reflection.run(app)
    public, private = (request["messages"][1]["content"] for request in app.script.requests)
    assert SHARED in public
    assert all(text not in public for text in (SECRET, GROUP_FACT, FROZEN, "FROZEN-PUBLIC-NOTE"))
    assert SECRET in private and FROZEN not in private


async def test_the_shared_and_owner_readers(make_app):
    app = await seeded(make_app)
    assert await known.read(app, known.shared) == [SHARED]
    assert await known.read(app, known.on_owner_page) == [SECRET]
    audiences = dict((text, audience) for audience, text in await known.read(app, known.by_audience))
    assert audiences == {SECRET: "owner_dm", GROUP_FACT: f"chat:{GROUP}", SHARED: "any"}


async def test_the_readers_wait_for_the_move(make_app):
    app = make_app()
    assert await known.read(app, known.shared) is None
    assert app.home.layered.facts is None
    app.home.scoped(allow_private=True).write_file("private/USER.md", f"- {FROZEN}\n")
    assert FROZEN in guard.private_note_lines(app.home)  # legacy mode: the private notes, as before


def test_noticings_keep_the_owners_facts_and_approved_groups_only():
    facts = [("owner_dm", "owner fact"), ("any", "shared fact"), (f"chat:{OWNER}", "owner chat fact"),
             (f"chat:{GROUP}", "group fact"), (f"chat:{FRIEND}", "friend fact"), ("chat:-999", "other group fact")]
    text, group_lines = r13_facts(facts, OWNER, {str(GROUP)})
    assert all(fact in text for fact in ("owner fact", "shared fact", "owner chat fact"))
    assert all(fact not in text for fact in ("group fact", "friend fact", "other group fact"))
    assert group_lines == ["group fact"]


async def test_a_reimport_skips_facts_learned_after_the_move(make_app):
    app = await seeded(make_app)
    preview = await app.memory_import.preview(f"- {SECRET}\n- Owns a kettle\n")
    assert (preview.facts, preview.duplicates) == (["Owns a kettle"], 1)


async def test_privacy_reads_do_not_scan_hearing_history(make_app):
    app = await seeded(make_app)
    sql = []
    conn = app.store._conn
    conn.set_trace_callback(sql.append)
    try:
        assert SECRET in guard.private_note_lines(app.home)
        assert SECRET in known.private(conn, OWNER, GROUP)
        assert SHARED in known.shared(conn, OWNER)
        assert GROUP_FACT in known.known_texts(conn, OWNER)
    finally:
        conn.set_trace_callback(None)
    assert not any("memory_fact_sources" in query for query in sql)
