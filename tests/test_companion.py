"""The social pilot (`dom.companion`): an earlier take of Dom's own, a joke a chat shares, and a discovery in place of
the interest card. Every wanted case sits beside the one that must not happen."""

import json
from datetime import timedelta

import pytest

from dom import companion, interests
from dom.config import DispatchConfig
from dom.memory.engine import hide_messages
from dom.memory_pass import MemoryPass
from dom.models import StoredMessage
from dom.noticings import is_discovery
from dom.store.store import UnreadText
from dom.style import REPEAT_REQUEST
from dom.window import start_fresh
from test_interests import note
from test_openers import always_try
from test_reflection import finished_reading
from test_selfwork import TopicJev
from test_traits import put
from test_usage import deliver, online
from tghelpers import FRIEND, GROUP, OWNER, tg, turn_requests

TAKE = "Ferries beat bridges, because a bridge is only a road that got lucky."
ASKING = "so are you still on team ferries, or do bridges win?"
ROVER = "the moon rover"


class Jev:
    """Answers the pilot's two questions as told and nothing else, so triage and the rest fail open."""

    def __init__(self, take=None, bit=None, during=None):
        self.answers = {"take": take, "bit": bit}
        self.asked: list[tuple[str, str]] = []
        self.during = during  # what happens while the pilot's call is out

    async def decide(self, state, questions):
        ours = [(name, state) for name in questions if name in self.answers]
        self.asked += ours
        if ours and self.during:
            await self.during()
        return {name: pick(self.answers.get(name)) for name in questions}


def pick(choice):
    return None if choice is None else {"type": "choice", "choice": choice, "confidence": 0.9}


def pilot(app, on=True):
    app.config = app.config.model_copy(update={"dispatch": DispatchConfig(companion=on)})


async def said(app, text, msg_id, *, ago, chat=OWNER, who="dom", reply_to=None, **over):
    user = {"dom": None, "owner": OWNER, "friend": FRIEND}[who]
    return await app.store.record_new_message(StoredMessage(
        chat_id=str(chat), msg_id=msg_id, role="assistant" if who == "dom" else "user", is_bot=who == "dom",
        sender_user_id=user, sender_name=who, text=text, reply_to_msg_id=reply_to, authored=who != "dom",
        visibility_scope=app.store.visibility_for(chat), created_at=(app.dispatch.now() - ago).isoformat(), **over,
    ))


def sql(app, statement, *values):
    return app.store._run(lambda: app.store._conn.execute(statement, values).fetchall())


def note_of(app):
    return json.dumps(turn_requests(app)[-1]["messages"])


# --- An earlier take --------------------------------------------------------------------------------------------------


async def take_app(make_app, jev, *, text=TAKE, ago=timedelta(days=3)):
    app = make_app()
    await online(app, OWNER)
    app.dispatch.jev = jev
    await said(app, text, 5, ago=ago)
    return app


async def test_the_take_he_gave_comes_back_when_the_owner_is_on_it_again(make_app):
    jev = Jev(take="1")
    app = await take_app(make_app, jev)
    await deliver(app, tg(OWNER, OWNER, ASKING, 100))
    prompt = note_of(app)
    assert "your_earlier_take" in prompt and "road that got lucky" in prompt
    assert "unless they give you a real reason" in prompt
    [(_, state)] = jev.asked
    assert "road that got lucky" in state and "team ferries" in state


async def test_no_take_when_jev_sees_nothing_to_bring_back_or_there_is_no_jev(make_app):
    app = await take_app(make_app, Jev(take="none"))
    await deliver(app, tg(OWNER, OWNER, ASKING, 100))
    assert "your_earlier_take" not in note_of(app)
    app.dispatch.jev = None
    await deliver(app, tg(OWNER, OWNER, "ferries or bridges then?", 101))
    assert "your_earlier_take" not in note_of(app)


async def test_the_switch_turns_the_take_off(make_app):
    jev = Jev(take="1")
    app = await take_app(make_app, jev)
    pilot(app, on=False)
    await deliver(app, tg(OWNER, OWNER, ASKING, 100))
    assert "your_earlier_take" not in note_of(app) and not jev.asked


async def test_another_subject_a_fresh_take_or_his_journal_is_never_asked_about(make_app):
    jev = Jev(take="1")
    app = await take_app(make_app, jev, ago=timedelta(hours=2))
    put(app.home, "private/JOURNAL.md", "## 2025-12-30\nPrivately I think ferries are a bit sad.\n")
    put(app.home, interests.REL, note(opinions=["- ferries are underrated (2025-12-28, journal:2025-12-28)"]))
    await deliver(app, tg(OWNER, OWNER, ASKING, 100))  # said two hours ago: still this conversation
    await deliver(app, tg(OWNER, OWNER, "what should i cook tonight", 101))
    assert not jev.asked and "your_earlier_take" not in note_of(app)


async def test_a_deleted_or_forgotten_message_is_never_brought_back(make_app):
    jev = Jev(take="1")
    app = await take_app(make_app, jev)
    await said(app, "Night ferries beat every bridge, since you can sleep on one.", 11, ago=timedelta(days=4))
    await app.store.record_message_delete(str(OWNER), [5])
    [(row,)] = await sql(app, "SELECT id FROM messages WHERE msg_id = 11")
    await app.store._run(lambda: hide_messages(app.store._conn, [row]))
    await deliver(app, tg(OWNER, OWNER, ASKING, 100))
    assert not jev.asked and "your_earlier_take" not in note_of(app)


async def test_a_take_rests_for_a_week_after_it_comes_back(make_app):
    jev = Jev(take="1")
    app = await take_app(make_app, jev)
    await deliver(app, tg(OWNER, OWNER, ASKING, 100))
    app.dispatch.now.advance(days=2)
    await deliver(app, tg(OWNER, OWNER, "ferries though", 101))
    assert "your_earlier_take" not in note_of(app) and len(jev.asked) == 1
    app.dispatch.now.advance(days=6)
    await deliver(app, tg(OWNER, OWNER, "ferries again", 102))
    assert "your_earlier_take" in note_of(app)


async def test_only_the_owners_dm_hears_an_earlier_take(make_app):
    jev = Jev(take="1")
    app = make_app()
    await online(app, FRIEND)
    app.dispatch.jev = jev
    await said(app, TAKE, 10, ago=timedelta(days=3), chat=FRIEND)
    await deliver(app, tg(FRIEND, FRIEND, ASKING, 100))
    assert not jev.asked and "your_earlier_take" not in note_of(app)


# --- A shared joke ----------------------------------------------------------------------------------------------------

CALLBACK = json.dumps({"bubbles": [{"text": "does the moon rover know?"}]})
PLAIN = json.dumps({"bubbles": [{"text": "a second one, bold"}]})


async def joke(app, chat=OWNER, who="owner", theirs="the moon rover got my shin again", their_ago=timedelta(days=9),
               **over):
    """Dom named a chair twice, long enough ago, and someone there used the name too."""
    await said(app, "all hail the moon rover", 10, ago=timedelta(days=12), chat=chat)
    await said(app, theirs, 11, ago=their_ago, chat=chat, who=who, **over)
    await said(app, "the moon rover strikes back", 12, ago=timedelta(days=8), chat=chat)


async def chat_app(make_app, jev, chat=OWNER):
    app = make_app()
    await online(app, chat)
    app.dispatch.jev = jev
    return app


async def put_back(app, chat=OWNER, sender=OWNER, msg_id=100):
    """Deliver a message that doesn't name the chair, have Dom call back to it, and say whether he was made to reword."""
    app.script.contents += [CALLBACK, PLAIN]
    before = len(app.script.requests)
    await deliver(app, tg(chat, sender, "i have bought another chair", msg_id))
    repeated = any(REPEAT_REQUEST[1:] in json.dumps(request["messages"])
                   for request in app.script.requests[before:])
    sent = [call[2] for call in app.bot.of("send", chat)][-1]
    assert sent == ("a second one, bold" if repeated else "does the moon rover know?")
    app.script.contents.clear()
    return repeated


async def test_a_joke_both_use_gets_through_the_repeat_check(make_app):
    jev = Jev(bit="welcome")
    app = await chat_app(make_app, jev)
    await joke(app)
    assert not await put_back(app)
    [(_, state)] = jev.asked
    assert "got my shin" in state and "another chair" in state


async def test_his_own_tic_is_still_put_back(make_app):
    jev = Jev(bit="welcome")
    app = await chat_app(make_app, jev)
    await joke(app, theirs="that chair again")
    assert await put_back(app) and not jev.asked


async def test_quoting_him_is_not_taking_the_joke_up(make_app):
    jev = Jev(bit="welcome")
    app = await chat_app(make_app, jev)
    await joke(app, theirs='why do you keep saying "moon rover"')
    await said(app, "all hail the moon rover", 13, ago=timedelta(days=7), who="owner")  # sent back to him word for word
    await said(app, "moon rover", 14, ago=timedelta(days=7), who="owner", reply_to=10)
    await said(app, "moon rover news", 15, ago=timedelta(days=7), who="owner", forwarded=True)
    assert await put_back(app) and not jev.asked


async def test_the_joke_is_over_after_a_month_without_them(make_app):
    app = await chat_app(make_app, Jev(bit="welcome"))
    await joke(app, their_ago=timedelta(days=31))
    assert await put_back(app)


async def test_he_does_not_start_it_again_within_days(make_app):
    app = await chat_app(make_app, Jev(bit="welcome"))
    await joke(app)
    await said(app, "the moon rover awaits", 13, ago=timedelta(days=1))
    assert await put_back(app)


async def test_two_callbacks_nobody_picks_up_rest_it_until_they_use_it_again(make_app):
    app = await chat_app(make_app, Jev(bit="welcome"))
    await joke(app)
    await said(app, "the moon rover awaits", 13, ago=timedelta(days=5))
    assert await put_back(app)
    await said(app, "ok the moon rover wins", 14, ago=timedelta(days=4), who="owner")
    assert not await put_back(app, msg_id=101)


async def test_drop_it_is_remembered(make_app):
    jev = Jev(bit="dropped")
    app = await chat_app(make_app, jev)
    await joke(app)
    assert await put_back(app)
    jev.answers["bit"] = "welcome"
    app.dispatch.now.advance(days=4)
    assert await put_back(app, msg_id=101) and len(jev.asked) == 1


async def test_a_bad_moment_an_unsure_answer_or_no_jev_keeps_the_check(make_app):
    jev = Jev(bit="not_now")
    app = await chat_app(make_app, jev)
    await joke(app)
    assert await put_back(app)
    jev.answers["bit"] = None
    app.dispatch.now.advance(days=4)
    assert await put_back(app, msg_id=101)
    app.dispatch.jev = None
    app.dispatch.now.advance(days=4)
    assert await put_back(app, msg_id=102)


async def test_the_switch_turns_the_joke_off(make_app):
    jev = Jev(bit="welcome")
    app = await chat_app(make_app, jev)
    pilot(app, on=False)
    await joke(app)
    assert await put_back(app) and not jev.asked


async def test_a_joke_from_another_room_does_not_travel(make_app):
    jev = Jev(bit="welcome")
    app = await chat_app(make_app, jev)
    await app.store.set_chat_auth_status(FRIEND, "approved")
    await joke(app, chat=FRIEND, who="friend")
    assert await put_back(app) and not jev.asked


async def test_in_a_group_only_whoever_shares_it_brings_it_back(make_app):
    jev = Jev(bit="welcome")
    app = await chat_app(make_app, jev, GROUP)
    await joke(app, chat=GROUP, who="friend")
    assert await put_back(app, GROUP, OWNER) and not jev.asked  # someone else is being answered
    app.dispatch.now.advance(days=4)
    await online(app, GROUP)
    assert not await put_back(app, GROUP, FRIEND, msg_id=101)


# --- What may be recalled ---------------------------------------------------------------------------------------------

TOKEN = "ghp_" + "a1B2c3D4" * 5  # made up, in the shape of a GitHub token


async def forget_event(app, ago):
    """A Forget of some fact in layered memory, `ago` before now."""
    at = (app.dispatch.now() - ago).isoformat()
    await sql(app, "INSERT INTO memory_change_units (actor, label, created_at) VALUES ('owner', 'Forgot', ?)", at)
    await sql(app, "INSERT INTO memory_events (unit_id, seq, op, summary, created_at) "
                   "SELECT MAX(id), 1, 'forget', 'Forgotten', ? FROM memory_change_units", at)


async def forget_pass(app, ago, text):
    """The memory pass reading the owner's `text`."""
    now = app.dispatch.now
    at, now.at = now.at, now.at - ago
    await said(app, text, 90, ago=timedelta(), who="owner")
    app.script.contents.append(json.dumps({"ops": []}))
    await MemoryPass(app).run(OWNER)
    now.at = at


async def hidden_message(app, ago):
    """A message told to be left out of memory: the words of a Forget that had no fact to remove."""
    row = await said(app, "my locker is the blue one", 91, ago=ago, who="owner")
    await app.store._run(lambda: hide_messages(app.store._conn, [row]))


async def fresh_start(app, ago):
    row = await said(app, "starting over", 92, ago=ago, who="owner")
    await start_fresh(app.store, OWNER, row, (app.dispatch.now() - ago).isoformat())


FORGETS = [forget_event, hidden_message, fresh_start, lambda app, ago: forget_pass(app, ago, "forget what i said")]


@pytest.mark.parametrize("forget", FORGETS)
async def test_nothing_said_before_a_forget_comes_back(make_app, forget):
    jev = Jev(take="1", bit="welcome")
    app = await take_app(make_app, jev)
    await joke(app)
    await forget(app, timedelta(days=1))
    await deliver(app, tg(OWNER, OWNER, ASKING, 100))
    assert "your_earlier_take" not in note_of(app)
    assert await put_back(app, msg_id=101) and not jev.asked
    await said(app, TAKE, 102, ago=timedelta(hours=13))  # said since: it may come back
    await deliver(app, tg(OWNER, OWNER, "ferries or bridges then?", 103))
    assert "your_earlier_take" in note_of(app)


async def test_a_pass_with_nothing_to_forget_leaves_recall_alone(make_app):
    app = await take_app(make_app, Jev(take="1"))
    await forget_pass(app, timedelta(days=1), "i booked the night train")
    await deliver(app, tg(OWNER, OWNER, ASKING, 100))
    assert "your_earlier_take" in note_of(app)


async def test_secrets_are_masked_before_jev_sees_anything(make_app):
    jev = Jev(take="1", bit="welcome")
    long = TAKE + " " + "and so on " * 31  # the token lies across where the text is cut
    app = await take_app(make_app, jev, text=f"{long}{TOKEN}")
    await joke(app, theirs=f"the moon rover got my shin again, {'ow ' * 52}{TOKEN}")
    await deliver(app, tg(OWNER, OWNER, ASKING, 100))
    taken = note_of(app).split("<your_earlier_take>")[1].split("</your_earlier_take>")[0]
    assert "road that got lucky" in taken and "ghp_" not in taken
    assert not await put_back(app, msg_id=101)
    assert [name for name, _ in jev.asked] == ["take", "bit"]
    assert all("ghp_" not in state for _, state in jev.asked)
    assert "road that got lucky" in jev.asked[0][1] and "got my shin" in jev.asked[1][1]


def withheld_by(app, what):
    async def edit():
        await sql(app, "UPDATE messages SET text = text || ' (no longer)' WHERE msg_id IN (5, 10, 11)")

    async def delete():
        await app.store.record_message_delete(str(OWNER), [5, 10, 11])

    async def off():
        pilot(app, on=False)

    async def forget():
        await companion.forgot(app)

    async def nothing():
        pass

    return {"edit": edit, "delete": delete, "off": off, "forget": forget, "nothing": nothing}[what]


@pytest.mark.parametrize("what", ["nothing", "edit", "delete", "off", "forget"])
async def test_a_take_changed_or_withdrawn_while_jev_answers_is_not_used(make_app, what):
    jev = Jev(take="1")
    app = await take_app(make_app, jev)
    jev.during = withheld_by(app, what)
    await deliver(app, tg(OWNER, OWNER, ASKING, 100))
    assert jev.asked and ("your_earlier_take" in note_of(app)) == (what == "nothing")


@pytest.mark.parametrize("what", ["nothing", "edit", "delete", "off", "forget", "stop"])
async def test_a_joke_changed_or_withdrawn_while_jev_answers_is_put_back(make_app, what):
    jev = Jev(bit="welcome")
    app = await chat_app(make_app, jev)
    await joke(app)
    if what == "stop":
        jev.during = lambda: said(app, "enough now", 200, ago=timedelta(), who="owner")
    else:
        jev.during = withheld_by(app, what)
    assert await put_back(app) == (what != "nothing")
    assert jev.asked


async def test_a_voice_note_among_what_is_answered_keeps_the_check(make_app):
    app = await chat_app(make_app, Jev(bit="welcome"))
    typed = UnreadText("another chair", True, 100, OWNER)
    heard = UnreadText("[voice]", True, 101, OWNER, "voice")
    assert companion.callback(app, OWNER, "owner_dm", None, [typed]) is not None
    assert companion.callback(app, OWNER, "owner_dm", None, [typed, heard]) is None


def in_topic(msg_id, text, thread_id=None):
    topic = {} if thread_id is None else {"message_thread_id": thread_id, "is_topic_message": True}
    return tg(OWNER, OWNER, text, msg_id, **topic)


@pytest.mark.parametrize("asked_in", [None, 7])
async def test_a_take_and_a_joke_stay_in_the_topic_they_were_said_in(make_app, asked_in):
    jev = Jev(take="1", bit="welcome")
    app = await chat_app(make_app, jev)
    await said(app, TAKE, 20, ago=timedelta(days=3), thread_id=7)
    for msg_id, days, text, who in ((10, 12, "all hail the moon rover", "dom"), (11, 9, "the moon rover got my shin", "owner"),
                                    (12, 8, "the moon rover strikes back", "dom")):
        await said(app, text, msg_id, ago=timedelta(days=days), who=who, thread_id=7)
    await deliver(app, in_topic(100, ASKING, asked_in))
    assert ("your_earlier_take" in note_of(app)) == (asked_in == 7)
    app.script.contents += [CALLBACK, PLAIN]
    before = len(app.script.requests)
    await deliver(app, in_topic(101, "i have bought another chair", asked_in))
    assert ([name for name, _ in jev.asked].count("bit") == 1) == (asked_in == 7)
    assert len(app.script.requests) - before == (1 if asked_in == 7 else 2)


async def test_only_their_reactions_and_direct_replies_reach_jev(make_app):
    jev = Jev(bit="welcome")
    app = await chat_app(make_app, jev, GROUP)
    await joke(app, chat=GROUP, who="friend")
    await said(app, "lunch anyone", 20, ago=timedelta(days=7), chat=GROUP, who="owner")
    await said(app, "please give the rover a rest", 21, ago=timedelta(days=7), chat=GROUP, who="owner", reply_to=12)
    await said(app, "ha, never", 22, ago=timedelta(days=7), chat=GROUP, who="friend")
    await put_back(app, GROUP, FRIEND)
    [(_, state)] = jev.asked
    assert "ha, never" in state and "lunch anyone" not in state
    assert 'from="someone_else" at=' in state and "give the rover a rest" in state


# --- A discovery ------------------------------------------------------------------------------------------------------

FOUND = "Ports hand out berths by the tide, days ahead. The moon is running the loading bay."


async def reading_app(make_app, *, extra=()):
    app = make_app()
    app.dispatch.jev = TopicJev()
    task = await finished_reading(app, "how ports schedule ships", "Ports book berths days ahead by tide window.")
    today = app.dispatch.now().date()
    put(app.home, interests.REL, note(into=[
        f"- how ports schedule ships (since {today}, last {today}, reading:{task['public_id']})", *extra,
    ]))
    return app, task


async def reflect(app, *replies):
    app.script.contents += [json.dumps({"goal_updates": [], "noticings": []}), *replies]
    await app.noticings.reflect()


async def cards(app):
    return [row for row in await app.store.list_noticings(limit=50) if row["source_label"] == interests.CARD_LABEL]


def drafted(text):
    return json.dumps({"discovery": text})


def drafts(app):
    return [r for r in app.script.requests if "what_you_read" in json.dumps(r) and "discovery" in json.dumps(r)]


async def test_the_card_says_what_he_found_and_goes_out_once(make_app):
    app, _ = await reading_app(make_app)
    openers, now = always_try(app, enabled=True)
    await reflect(app, drafted(FOUND))
    [card] = await cards(app)
    assert card["body"] == FOUND and is_discovery(card)
    assert "berths days ahead" in json.dumps(drafts(app))
    await openers.maybe(now())
    [(_, _, text, kw)] = [send for send in app.bot.of("send", OWNER) if send[3].get("reply_markup")]
    assert text == FOUND and [b.text for b in kw["reply_markup"].inline_keyboard[0]] == ["Tell me more", "Not this one"]


async def test_nothing_worth_telling_sends_nothing_and_does_not_block_another_interest(make_app):
    app, _ = await reading_app(make_app)
    await reflect(app, drafted(None))
    assert await cards(app) == []
    app.dispatch.now.advance(days=1)
    await reflect(app)
    assert await cards(app) == [] and len(drafts(app)) == 1  # once that week
    app.dispatch.now.advance(days=7)
    today = app.dispatch.now().date()
    text = app.home.read_memory_file(interests.REL)
    put(app.home, interests.REL, text.replace("## Into lately", (
        f"## Into lately\n- tide tables (since {today}, last {today - timedelta(days=1)}, chat:group)"
    )))
    await reflect(app)
    [card] = await cards(app)
    assert card["title"] == "tide tables" and not is_discovery(card)


async def test_a_draft_that_asks_something_or_fails_leaves_the_usual_card(make_app):
    app, _ = await reading_app(make_app)
    await reflect(app, drafted("Ports use tides. Want to hear more?"))
    [card] = await cards(app)
    assert card["body"] == interests.card_body(interests.read(app.home).into[0]) and not is_discovery(card)


async def test_off_there_is_no_model_call_and_the_card_is_as_before(make_app):
    app, _ = await reading_app(make_app)
    pilot(app, on=False)
    await reflect(app)
    [card] = await cards(app)
    assert "Want to hear what I found?" in card["body"] and not drafts(app)


async def test_a_turned_down_topic_is_never_drafted(make_app):
    app, _ = await reading_app(make_app)
    await said(app, "more on how ports schedule ships", 50, ago=timedelta(days=2))
    started = await app.store.add_started("opener", OWNER, app.dispatch.now())
    await app.store.add_started_part(started, OWNER, 50)
    await app.started.rate(started, "not_this")
    await reflect(app)
    assert await cards(app) == [] and not drafts(app)


async def test_a_drafted_discovery_is_settled_unsent_when_its_reading_goes_or_the_pilot_is_off(make_app):
    app, task = await reading_app(make_app)
    openers, now = always_try(app, enabled=True)
    await reflect(app, drafted(FOUND))
    await sql(app, "DELETE FROM self_tasks WHERE id = ?", task["id"])
    await openers.maybe(now())
    [card] = await cards(app)
    assert card["status"] == "shadow" and card["outcome"] == "Its reading is gone"
    assert not any(send[3].get("reply_markup") for send in app.bot.of("send", OWNER))


@pytest.mark.parametrize("what", ["nothing", "off", "gone", "secret"])
async def test_a_discovery_is_checked_again_once_drafted(make_app, what):
    app, task = await reading_app(make_app)
    complete = app.client.complete

    async def draft(request, tools, **kw):
        reply = await complete(request, tools, **kw)
        if what == "off" and "what_you_read" in json.dumps(request):
            pilot(app, on=False)
        if what == "gone" and "what_you_read" in json.dumps(request):
            await sql(app, "DELETE FROM self_tasks WHERE id = ?", task["id"])
        return reply

    app.client.complete = draft
    await reflect(app, drafted(f"{FOUND} The key was {TOKEN}." if what == "secret" else FOUND))
    assert [is_discovery(card) for card in await cards(app)] == [what == "nothing"]


async def test_switching_off_stops_a_discovery_already_drafted(make_app):
    app, _ = await reading_app(make_app)
    openers, now = always_try(app, enabled=True)
    await reflect(app, drafted(FOUND))
    pilot(app, on=False)
    await openers.maybe(now())
    [card] = await cards(app)
    assert card["status"] == "shadow" and not any(send[3].get("reply_markup") for send in app.bot.of("send", OWNER))
