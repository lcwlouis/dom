"""The memory doctor as a conversation (dom/memory_checkup.py): the owner says something about Dom seems off, and one
tool shows which note line and which repeated messages explain it, changing nothing; fixes go through approval."""

import json
from datetime import timedelta

import pytest

from dom.memory_checkup import MEMORY_CHECKUP_TOOL, repeated_phrases
from dom.memory_edit import PROPOSE_MEMORY_EDIT_TOOL
from dom.models import StoredMessage
from dom.tools import enabled_tools
from dom.review import SERVER
from test_memory_doctor import NOW, DoctorJev, doctor_app, doctor_rows, private
from test_memory_edit import _ctx
from test_traits import put
from tghelpers import OWNER

GROUP = -100123
NOTE = f"memory/chats/{GROUP}.md"
JOKE = "Sam is banned from every kitchen for crimes against toast"
FACT = "Plays badminton on Fridays"
SECRET = "Sam keeps the toast recipe in a private drawer"
UNRELATED = "Allergic to walnuts"


async def say(app, msg_id, text, *, chat=GROUP, role="assistant", **extra):
    await app.store.record_new_message(StoredMessage(
        chat_id=str(chat), msg_id=msg_id, role=role, is_bot=role == "assistant", text=text,
        sender_user_id=None if role == "assistant" else 7, sender_name="" if role == "assistant" else "Robin",
        visibility_scope=app.store.visibility_for(chat),
        created_at=(NOW - timedelta(hours=1) + timedelta(minutes=msg_id)).isoformat(), **extra,
    ))


async def weird_group(app):
    await app.store.set_chat_auth_status(str(GROUP), "approved", title="Climbing")
    put(app.home, NOTE, f"- {JOKE}\n- {FACT}\n")
    put(app.home, "private/USER.md", f"- {SECRET}\n- {UNRELATED}\n")
    await say(app, 1, "anyone climbing tonight?", role="user")
    await say(app, 2, "Only if Sam stays away from the toast")
    await say(app, 3, "Careful, banned from every kitchen, that one")
    await say(app, 4, "Sam and toast again? Banned from every kitchen for it")
    await say(app, 5, "Reminder that Sam is banned from every kitchen")


async def checkup(app, **args):
    ctx = _ctx(app)
    raw = await MEMORY_CHECKUP_TOOL.handler(args, ctx)
    return json.loads(raw), ctx


def entry(found, text):
    (match,) = [item for item in found["note_lines"] if text in item["line"]]
    return match


async def test_a_checkup_names_the_note_line_and_the_repeated_messages_and_changes_nothing(make_app):
    app = doctor_app(make_app, DoctorJev(jokes={JOKE: "bit"}))
    await weird_group(app)
    note = app.home.read(NOTE)
    found, ctx = await checkup(app, chat="climbing", about="toast")
    assert found["chat"] == "Climbing" and found["your_messages_read"] == 4
    line = entry(found, JOKE)
    assert line["file"] == NOTE and line["line"] == f"- {JOKE}"
    assert line["checks"] == ["Jev: a joke or dig saved as a fact."]
    assert line["your_messages_echoing_it"] == 4 and "banned from every kitchen" in line["latest"]["text"]
    assert "checks" not in entry(found, FACT)
    assert found["your_messages_saying_it"]["count"] == 2
    (phrase,) = found["phrases_you_repeat"]
    assert "banned from every kitchen" in phrase["phrase"] and phrase["messages"] == 3
    assert ctx.tainted  # it read what people in the group wrote
    assert app.home.read(NOTE) == note and await app.proposals.pending() == []
    assert await doctor_rows(app) == []


async def test_the_fix_offered_goes_through_the_normal_approval_card(make_app):
    app = doctor_app(make_app, DoctorJev(jokes={JOKE: "bit"}))
    await weird_group(app)
    found, _ = await checkup(app, chat=str(GROUP))
    line = entry(found, JOKE)
    raw = await PROPOSE_MEMORY_EDIT_TOOL.handler(
        {"file": line["file"], "op": "remove", "old": line["line"], "reason": "A joke, not a fact"}, _ctx(app))
    assert json.loads(raw)["status"] == "waiting for the owner's approval"
    (row,) = await app.proposals.pending()
    assert JOKE in app.home.read(NOTE)
    assert await app.proposals.decide(row["id"], True, revision=SERVER) == "Approved"
    assert app.home.read(NOTE) == f"- {FACT}\n"


async def test_a_private_line_shows_only_when_it_holds_the_words_and_is_marked_unread_there(make_app):
    app = doctor_app(make_app, DoctorJev())
    await weird_group(app)
    put(app.home, "memory/MEMORY.md", "- Toast club meets on Mondays {chat -100999}\n")
    found, _ = await checkup(app, chat="Climbing")
    assert [item["file"] for item in found["note_lines"]] == [NOTE, NOTE]
    found, _ = await checkup(app, chat="Climbing", about="toast")
    assert entry(found, SECRET)["read_in_this_chat"] is False
    assert entry(found, "Toast club")["read_in_this_chat"] is False  # tagged to another chat
    assert "read_in_this_chat" not in entry(found, JOKE)
    assert not any(UNRELATED in item["line"] for item in found["note_lines"])


async def test_without_jev_no_line_is_called_a_joke(make_app):
    app = doctor_app(make_app)
    await weird_group(app)
    found, _ = await checkup(app, chat="Climbing")
    assert all("checks" not in item for item in found["note_lines"])
    assert "Jev isn't set up" in found["checks_missing"]
    assert entry(found, JOKE)["your_messages_echoing_it"] == 4  # the echoes need no model


async def test_without_a_chat_it_looks_at_the_dm_and_its_private_notes(make_app):
    app = doctor_app(make_app, DoctorJev(jokes={SECRET: "fact_in_bit"}))
    await weird_group(app)
    await say(app, 20, "That toast recipe stays in its drawer", chat=OWNER)
    found, ctx = await checkup(app)
    line = entry(found, SECRET)
    assert line["file"] == "private/USER.md" and line["your_messages_echoing_it"] == 1
    assert line["checks"] == ["Jev: a real fact worded as a joke or dig."]
    assert not any(item["file"] == NOTE for item in found["note_lines"])
    assert not ctx.tainted


async def test_a_look_asks_jev_only_about_the_likeliest_lines_and_shows_what_a_run_judged_before(make_app):
    jev = DoctorJev(jokes={UNRELATED: "bit"})
    app = doctor_app(make_app, jev)
    await weird_group(app)
    await say(app, 20, "That toast recipe stays in its drawer", chat=OWNER)
    found, _ = await checkup(app)
    asked = [text for batch in jev.jokes_asked for text in batch]
    assert SECRET in asked and UNRELATED not in asked  # echoed by Dom's reply, and not
    assert not any(UNRELATED in item["line"] for item in found["note_lines"])
    await app.memory_doctor.run()  # a run judges every line
    jev.jokes_asked.clear()
    found, _ = await checkup(app)
    assert jev.jokes_asked == []
    assert entry(found, UNRELATED)["checks"] == ["Jev: a joke or dig saved as a fact."]


async def test_the_status_pointer_is_given_only_when_carried_history_is_offered(make_app, monkeypatch):
    app = doctor_app(make_app, DoctorJev())
    await weird_group(app)
    await say(app, 6, "Off to the quarry")
    await app.store._run(app.store._conn.execute, "UPDATE messages SET pac_seen = 1 WHERE msg_id = 6")
    monkeypatch.setattr(app.active_context, "history_offered", lambda: False)
    found, _ = await checkup(app, chat="Climbing")
    assert "carried_history" not in found["left_out"]
    monkeypatch.setattr(app.active_context, "history_offered", lambda: True)
    found, _ = await checkup(app, chat="Climbing")
    assert "carried_history" in found["left_out"]


async def test_a_reply_said_under_a_status_stays_out_of_the_dm(make_app):
    app = doctor_app(make_app, DoctorJev())
    await weird_group(app)
    await say(app, 6, "Off to the quarry, banned from every kitchen")
    await app.store._run(app.store._conn.execute, "UPDATE messages SET pac_seen = 1 WHERE msg_id = 6")
    found, _ = await checkup(app, chat="Climbing", about="quarry")
    assert found["your_messages_saying_it"]["count"] == 0 and found["left_out"].startswith("1 message")
    assert "quarry" not in json.dumps(found["note_lines"])


async def test_only_the_owners_dm_may_ask_and_only_with_memory_edits_on(make_app):
    app = doctor_app(make_app, DoctorJev())
    await weird_group(app)

    def names(tools):
        return [tool.name for tool in tools]

    assert "memory_checkup" in names(await enabled_tools(app, "owner_dm"))
    for scope in ("group", "friend_dm"):
        assert "memory_checkup" not in names(await enabled_tools(app, scope))
    for ctx in (_ctx(app, scope="group", chat_id=GROUP), _ctx(app, sender_id=4242)):
        assert (await MEMORY_CHECKUP_TOOL.handler({}, ctx)).startswith("error:")
    assert (await MEMORY_CHECKUP_TOOL.handler({"chat": "no such place"}, _ctx(app))).startswith("error: Choose")
    app.config = app.config.model_copy(update={"memory_self_edit": False})
    assert "memory_checkup" not in names(await enabled_tools(app, "owner_dm"))
    assert (await MEMORY_CHECKUP_TOOL.handler({}, _ctx(app))).startswith("error:")
    assert private(app).read("private/USER.md").startswith(f"- {SECRET}")


@pytest.mark.parametrize("texts, found", [
    (["mind the blue kettle", "mind the blue kettle"], []),  # twice is not a habit
    (["mind the blue kettle", "mind the blue kettle today", "please mind the blue kettle"], [("mind the blue kettle", 3)]),
    (["and so it is", "and so it is", "and so it is"], []),
])
def test_repeated_phrases_are_found_once_each(texts, found):
    assert repeated_phrases(texts) == found
