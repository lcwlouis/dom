"""What Dom privately knows, once layered memory is ready, comes from the facts (`dom.memory.known`), not the private
notes frozen at the move (KL1, KL2, KL7): the leak checks, the journal, the noticings, the own-work plan and the
import's duplicate check all read the facts, by audience."""

import json

import pytest

from dom import guard
from dom.memory import db, engine, known
from dom.noticings import r13_facts
from test_memory_writer import layered
from tghelpers import FRIEND, GROUP, OWNER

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


async def test_the_leak_reference_for_a_chat_leaves_out_what_that_chat_may_read(make_app):
    app = await seeded(make_app)
    in_group = guard.private_note_lines(app.home, GROUP)
    assert SECRET in in_group and GROUP_FACT not in in_group  # said there: no leak to repeat it there
    in_dm = guard.private_note_lines(app.home, FRIEND)
    assert SECRET in in_dm and GROUP_FACT in in_dm  # said in the group: private in a friend's DM
    assert guard.private_note_lines(app.home, OWNER) == ""  # the owner's DM reads everything


async def test_a_group_message_is_judged_against_the_facts_it_may_not_read(make_app, monkeypatch):
    app = await seeded(make_app)
    seen = {}

    async def leak_score(jev, private, text, **kwargs):
        seen["private"] = private
        return 0.0

    monkeypatch.setattr(guard, "leak_score", leak_score)
    await guard.chat_leak_score(app, object(), GROUP, "Hope the treatment goes well!")
    assert SECRET in seen["private"] and GROUP_FACT not in seen["private"]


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
