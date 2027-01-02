"""What Dom starts on his own, and the owner's Good or Not this on it (dom.started)."""

import asyncio
import json
from datetime import timedelta

import pytest
from aiogram.types import MessageOriginHiddenUser

from dom.jev import JevUnavailable
from dom.models import StoredMessage
from dom.started import ABOUT, TURNED_DOWN, UNCHECKED, which_asked_off
from dom.store.store import forget_old_bot_cards
from test_cross_chat_undo import tap
from test_follow_ups import ASKED, Jev as FollowJev, _true, at, items, noted, say, setup, tick_at, use
from test_goals import opener_record
from test_openers import Jev, always_try, group_permissions, ready_chat, substance
from test_web_auth import POST_HEADERS
from dom.telegram import handlers, owner
from tghelpers import FINAL, FRIEND, GROUP, NOW, OWNER, drain_dispatch, tg, turn_requests

FLAT = json.dumps({"bubbles": [{"text": "hey"}, {"text": "did the flat by the river call back?"}]})
GIG = json.dumps({"bubbles": [{"text": "what time is the gig tonight?"}]})


def about(choice, confidence=0.9):
    return {"type": "choice", "choice": choice, "confidence": confidence}


def rows(app):
    return [dict(row) for row in app.store._conn.execute("SELECT * FROM started_messages ORDER BY id")]


def labels(markup):
    return [(button.text, button.callback_data) for row in markup.inline_keyboard for button in row]


async def first_opener(app):
    openers, now = always_try(app)
    await openers.maybe(now())
    await drain_dispatch(app.dispatch)  # the buttons go on by themselves, after the turn
    return openers, now


async def turned_down(app, chat, text, msg_id, verdict="not_this", **ids):
    """Something Dom started in `chat` earlier, and what the owner made of it."""
    await app.store.record_new_message(StoredMessage(
        chat_id=str(chat), msg_id=msg_id, role="assistant", is_bot=True, text=text,
        visibility_scope=app.store.visibility_for(chat),
        created_at=(app.dispatch.now() - timedelta(hours=10)).isoformat(),
    ))
    started_id = await app.store.add_started("opener", chat, app.dispatch.now(), **ids)
    await app.store.add_started_part(started_id, chat, msg_id)
    if verdict:
        await app.started.rate(started_id, verdict)
    return started_id


def while_writing(app, monkeypatch, then):
    """`then` happens while Dom writes his next message."""
    compose = app.dispatch._compose_turn

    async def composing(*args, **kwargs):
        actions = await compose(*args, **kwargs)
        await then()
        return actions

    monkeypatch.setattr(app.dispatch, "_compose_turn", composing)


async def next_opener(app, openers, now, msg_id=6000):
    """The owner answered, and hours passed: the next opener's moment."""
    await opener_record(app, msg_id, minutes_ago=0)
    await app.store.mark_chat_read(OWNER, msg_id)
    app.bot._next_id = msg_id + 1
    now.advance(hours=4)
    await openers.maybe(now())


async def test_an_opener_in_the_owners_dm_carries_the_buttons_under_its_last_bubble(make_app):
    app = make_app(contents=(FLAT,))
    await first_opener(app)
    last = (await app.store.latest_chat_message(OWNER))[0]
    [(_, chat, msg_id, markup)] = app.bot.of("markup")
    assert (chat, msg_id) == (OWNER, last)
    assert labels(markup) == [("Good", "started:good:1"), ("Not this", "started:not_this:1")]
    [row] = rows(app)
    assert (row["kind"], row["verdict"], row["buttons_msg_id"]) == ("opener", None, last)
    assert (await app.store.started(1))["text"] == "hey did the flat by the river call back?"

    assert "Between chats" in await tap(app, "started:not_this:1", last)
    await drain_dispatch(app.dispatch)
    assert rows(app)[0]["verdict"] == "not_this"
    assert labels(app.bot.of("markup")[-1][3]) == [("Won't start on this again", "noop")]


async def test_only_the_owner_can_tap(make_app):
    from dom.telegram.handlers import handle_callback
    from test_cross_chat_undo import callback

    app = make_app(contents=(FLAT,))
    await first_opener(app)
    await handle_callback(app, callback(app, FRIEND, "started:not_this:1"))
    assert rows(app)[0]["verdict"] is None


async def test_a_topic_turned_down_is_named_in_the_note_and_an_opener_on_it_is_dropped(make_app):
    app = make_app(contents=(FLAT, FLAT))
    openers, now = await first_opener(app)
    await tap(app, "started:not_this:1")
    app.dispatch.jev = jev = Jev(substance=substance("real", 0.9), about=about("yes"))
    sent = len(app.bot.of("send", OWNER))
    await next_opener(app, openers, now)
    note = turn_requests(app)[-1]["messages"][1]["content"]
    assert "<topic>hey did the flat by the river call back?</topic>" in note
    [(state, questions)] = jev.calls
    assert questions["about"] is ABOUT and "<turned_down>\n<topic>hey did the flat" in state
    assert len(app.bot.of("send", OWNER)) == sent
    steps, row = await opener_steps_of(app)
    assert f"Opener dropped: {TURNED_DOWN}" in steps and row["outcome"] == "Stayed quiet"


async def opener_steps_of(app):
    row = [row for row in await app.store.recent_turns() if row["chat_id"] == str(OWNER)][0]
    return [step for step in json.loads(row["trace"]) if "@" not in step], row


@pytest.mark.parametrize(("answer", "sends"), [
    (about("no"), True), (about("no", 0.5), False), (None, False),
], ids=["elsewhere", "unsure", "no answer"])
async def test_only_a_sure_no_lets_an_opener_past_the_topics_turned_down(make_app, answer, sends):
    app = make_app(contents=(FLAT, GIG))
    openers, now = await first_opener(app)
    await tap(app, "started:not_this:1")
    app.dispatch.jev = Jev(substance=substance("real", 0.9), about=answer)
    before = len(app.bot.of("send", OWNER))
    await next_opener(app, openers, now)
    assert (len(app.bot.of("send", OWNER)) > before) is sends


async def test_with_jev_down_an_opener_waits_only_where_a_topic_was_turned_down(make_app):
    class Down:
        async def decide(self, state, questions):
            raise JevUnavailable("down", transport=True)

    app = make_app(contents=(FLAT, GIG))
    openers, now = await first_opener(app)
    await tap(app, "started:not_this:1")
    app.dispatch.jev = Down()
    before = len(app.bot.of("send", OWNER))
    await next_opener(app, openers, now)
    assert len(app.bot.of("send", OWNER)) == before
    assert f"Opener dropped: {UNCHECKED}" in (await opener_steps_of(app))[0]


@pytest.mark.parametrize(("reply", "sends"), [
    ("how was the flat?", False), ("any news about those flats?", False), ("how was the gig?", True),
])
async def test_without_jev_a_declined_subject_stays_out_of_openers_but_other_subjects_survive(make_app, reply, sends):
    app = make_app(contents=(FLAT, json.dumps({"bubbles": [{"text": reply}]})))
    app.dispatch.jev = None
    openers, now = await first_opener(app)
    await tap(app, "started:not_this:1")
    before = len(app.bot.of("send", OWNER))
    await next_opener(app, openers, now)
    messages = turn_requests(app)[-1]["messages"]
    assert "<topic>hey did the flat by the river call back?</topic>" in messages[1]["content"]
    assert "flat by the river" not in json.dumps(messages[2:])
    assert (len(app.bot.of("send", OWNER)) > before) is sends
    assert await app.started.against(OWNER, [reply], await app.started.turned_down(OWNER), None) == (
        None if sends else TURNED_DOWN)


async def test_a_spontaneous_owner_opener_cannot_act_on_old_requests(make_app):
    app = make_app(contents=(GIG,))
    await first_opener(app)
    tools = {tool["function"]["name"] for tool in turn_requests(app)[-1].get("tools") or ()}
    assert tools <= {"search", "web_search"}
    assert "search" in tools


async def test_a_direct_question_about_it_is_still_answered(make_app):
    """Not this only concerns what Dom starts: a reply's turn never hears of it."""
    from test_usage import deliver
    from tghelpers import tg

    app = make_app(contents=(FLAT, FINAL))
    await first_opener(app)
    await tap(app, "started:not_this:1")
    before = len(app.bot.of("send", OWNER))
    await deliver(app, tg(chat_id=OWNER, sender=OWNER, msg_id=6000, text="any thoughts on that flat?"))
    assert len(app.bot.of("send", OWNER)) > before
    assert "asked not to start" not in json.dumps(app.script.requests[-1])


async def test_what_is_turned_down_in_one_chat_never_reaches_another(make_app):
    app = make_app(contents=(FLAT, GIG))
    await first_opener(app)
    await tap(app, "started:not_this:1")
    assert await app.started.turned_down(OWNER) == ["hey did the flat by the river call back?"]
    assert await app.started.turned_down(FRIEND) == await app.started.turned_down(GROUP) == []
    await ready_chat(app, FRIEND)
    openers, now = always_try(app, friends=True)
    await openers.maybe(now())
    assert "flat by the river" not in json.dumps(app.script.requests[-1])
    [_, row] = rows(app)
    assert row["chat_id"] == FRIEND and row["buttons_msg_id"] is None
    assert all(call[1] == OWNER for call in app.bot.of("markup"))  # a friend never sees the buttons


async def test_an_opener_that_went_down_well_is_an_example_for_the_next(make_app):
    app = make_app(contents=(GIG, GIG))
    openers, now = await first_opener(app)
    assert await tap(app, "started:good:1") == "Good to know."
    app.dispatch.jev = jev = Jev(substance=substance("real", 0.9))
    await next_opener(app, openers, now)
    assert "<opening>what time is the gig tonight?</opening>" in turn_requests(app)[-1]["messages"][1]["content"]
    assert set(jev.calls[0][1]) == {"substance"}  # nothing turned down: nothing more is asked


async def test_not_this_on_a_goal_check_in_turns_its_rhythm_off(make_app):
    app = make_app(contents=(json.dumps({"bubbles": [{"text": "how's the 5k going?"}]}),))
    goal = await app.goals.create("Run a 5k", check_in_rhythm="weekly")
    app.dispatch.now.advance(days=8)
    await first_opener(app)
    [row] = rows(app)
    assert (row["kind"], row["goal_id"]) == ("checkin", goal["id"])
    assert "Goals page" in await tap(app, "started:not_this:1")
    assert (await app.store.get_goal(goal["id"]))["check_in_rhythm"] == ""


async def test_a_follow_up_is_rated_and_its_topic_kept_from_the_next_one(make_app, monkeypatch):
    app = make_app(contents=[ASKED])
    monkeypatch.setattr(type(app.dispatch.openers), "_group_can_send", lambda self, chat: _true())
    await setup(app, FollowJev(), mode="on")
    item_id = await noted(app)
    await tick_at(app, at("2026-01-03T18:00"))
    [row] = rows(app)
    assert (row["kind"], row["chat_id"], row["mind_id"], row["buttons_msg_id"]) == ("follow_up", GROUP, item_id, None)
    assert app.bot.of("markup") == []

    ok, _ = await app.started.rate(row["id"], "not_this")
    assert ok and await app.started.turned_down(GROUP) == ["ask how the tryouts went"]
    await app.store.prune_mind(app.dispatch.now() + timedelta(days=400))
    assert await app.started.turned_down(GROUP) == ["ask how the tryouts went"]  # its gist outlives the log

    jev = use(app, FollowJev(), mode="on")
    jev.answers["about"] = "yes"
    await say(app, "we find out about the team on Monday", msg_id=6)
    now = app.dispatch.now()
    again = await app.store.add_follow_up(GROUP, now, {
        "source_scope": "group", "source_title": "The Group", "source_msg_id": 6, "said_by": FRIEND,
        "gist": "ask if they made the team", "care": "plain", "target_chat_id": GROUP, "due_at": now, "why": "",
        "shadow": False, "expires_at": now + timedelta(hours=48),
    })
    await app.dispatch.follow_ups.tick()
    decided, checked = jev.calls
    assert "rule" not in decided[1] and checked[1] == {"about": ABOUT}
    assert "<topic>ask how the tryouts went</topic>" in checked[0] and "ask if they made the team" in checked[0]
    assert next(item for item in items(app) if item["id"] == again)["state"] == "dropped"


async def test_a_follow_up_already_decided_is_decided_again_after_a_not_this(make_app):
    app = make_app()
    jev = FollowJev()
    await setup(app, jev, mode="on")
    item_id = await noted(app, chat=FRIEND, scope="friend_dm")
    item = await app.store.mind_item(item_id)
    app.dispatch.now.advance(hours=1)
    await app.store.settle_follow_up(item_id, app.dispatch.now(), state="acting", why="decided")
    app.dispatch.now.advance(minutes=5)
    await turned_down(app, FRIEND, "how is the garden?", 90)
    item = await app.store.mind_item(item_id)
    jev.answers["about"] = "no"
    assert (await app.dispatch.follow_ups._current(item))["state"] == "acting"
    assert [set(asked) for _, asked in jev.calls] == [{"still_open", "fits", "care"}, {"about"}]


async def test_what_was_deleted_or_forgotten_is_no_topic(make_app):
    app = make_app(contents=(FLAT,))
    await first_opener(app)
    await tap(app, "started:not_this:1")
    app.store._conn.execute("UPDATE messages SET excluded_from_memory = 1 WHERE role = 'assistant'")
    assert await app.started.turned_down(OWNER) == [] and await app.store.started_log(10) == []
    app.store._conn.execute("UPDATE messages SET excluded_from_memory = 0, is_deleted = 1 WHERE role = 'assistant'")
    assert await app.started.turned_down(OWNER) == []
    assert (await app.started.rate(1, "good"))[0] is False


async def test_a_changed_bot_drops_the_buttons_and_a_forgotten_chat_its_rows(make_app):
    app = make_app(contents=(FLAT,))
    await first_opener(app)
    with app.store._tx() as conn:
        forget_old_bot_cards(conn, [str(OWNER)], app.dispatch.now().isoformat(), str(OWNER))
    count = len(app.bot.of("markup"))
    assert (await app.started.rate(1, "not_this"))[0]
    await drain_dispatch(app.dispatch)
    assert len(app.bot.of("markup")) == count  # no edit on a message the new bot can't change

    await ready_chat(app, FRIEND)
    started_id = await app.store.add_started("opener", FRIEND, app.dispatch.now())
    await app.store.add_started_part(started_id, FRIEND, 100)
    await app.store.set_chat_auth_status(FRIEND, "left")
    assert await app.store.forget_chat(FRIEND)
    assert [row["chat_id"] for row in rows(app)] == [OWNER]


async def test_the_dashboard_lists_them_and_rates_and_takes_back(make_app, browser):
    app = make_app(contents=(GIG,))
    await ready_chat(app, FRIEND)
    openers, now = always_try(app, friends=True)
    await openers.maybe(now())
    async with browser(app) as web:
        [row] = (await web.get("/api/between-chats")).json()["started"]
        assert row["text"] == "what time is the gig tonight?" and row["kind"] == "opener" and row["verdict"] is None
        assert row["chat"].startswith("DM with")
        body = {"id": row["id"], "verdict": "not_this"}
        assert (await web.post("/api/between-chats/started", json=body)).status_code == 403  # same origin only
        done = (await web.post("/api/between-chats/started", json=body, headers=POST_HEADERS)).json()
        assert done["ok"] and done["started"][0]["verdict"] == "not_this"
        assert await app.started.turned_down(FRIEND) == ["what time is the gig tonight?"]
        back = (await web.post(
            "/api/between-chats/started", json={"id": row["id"], "verdict": None}, headers=POST_HEADERS)).json()
        assert back["ok"] and back["started"][0]["verdict"] is None and await app.started.turned_down(FRIEND) == []
        bad = await web.post("/api/between-chats/started", json={"id": row["id"], "verdict": "meh"}, headers=POST_HEADERS)
        assert bad.status_code == 422
        gone = (await web.post(
            "/api/between-chats/started", json={"id": 99, "verdict": "good"}, headers=POST_HEADERS)).json()
        assert gone["ok"] is False


async def test_old_ones_go_but_a_topic_turned_down_stays(make_app):
    app = make_app(contents=(FLAT,))
    await first_opener(app)
    other = await app.store.add_started("opener", OWNER, app.dispatch.now())
    await tap(app, "started:not_this:1")
    await app.store.prune_started(app.dispatch.now() + timedelta(days=1))
    assert [row["id"] for row in rows(app)] == [1] and other == 2


async def test_a_chat_dom_was_online_in_lately_can_be_forgotten(make_app):
    """Its online times point at the chat's row, so forgetting it within their retention used to fail."""
    app = make_app()
    await ready_chat(app, FRIEND)
    count = "SELECT COUNT(*) FROM online_sessions WHERE chat_id = ?"
    assert app.store._conn.execute(count, (str(FRIEND),)).fetchone()[0] > 0
    assert not await app.store.forget_chat(FRIEND)  # still reachable: nothing goes
    assert app.store._conn.execute(count, (str(FRIEND),)).fetchone()[0] > 0
    await app.store.set_chat_auth_status(FRIEND, "left")
    assert await app.store.forget_chat(FRIEND, delete_history=True)
    assert app.store._conn.execute(count, (str(FRIEND),)).fetchone()[0] == 0


async def test_an_opener_the_owner_approved_is_one_to_rate_on_the_dashboard(make_app, monkeypatch):
    from dom.review import SERVER
    from test_cross_chat import process_ready
    from test_opener_asks import TWO, asking, the_card, tick

    app = await asking(make_app, monkeypatch, contents=(TWO,))
    await tick(app)
    assert rows(app) == []  # nothing went out yet
    await app.proposals.decide((await the_card(app))["id"], True, revision=SERVER)
    await process_ready(app)
    [row] = rows(app)
    assert (row["kind"], row["chat_id"], row["buttons_msg_id"]) == ("opener", GROUP, None)
    said = (await app.store.started(row["id"]))["text"]
    assert "did anyone finish that campaign?" in said and "i need to know" in said


async def test_a_follow_up_carried_to_their_dm_is_one_to_rate_too(make_app):
    from test_cross_chat import process_ready
    from test_cross_chat_undo import DELAY
    from test_follow_ups import ASKED_DM, INTERVIEW_GIST, previewed

    app = make_app(contents=[ASKED_DM])
    await previewed(app)
    assert rows(app) == []
    app.dispatch.now.advance(seconds=DELAY)
    await process_ready(app)
    [row] = rows(app)
    assert (row["kind"], row["chat_id"], row["mind_id"]) == ("follow_up", FRIEND, items(app)[0]["id"])
    await app.started.rate(row["id"], "not_this")
    assert await app.started.turned_down(FRIEND) == [INTERVIEW_GIST]


# ---- one chat's topics, and what is left of them ------------------------------------------------------------------


async def test_a_topic_turned_down_in_their_dm_is_never_read_beside_the_group(make_app, monkeypatch):
    app = make_app(contents=[ASKED])
    monkeypatch.setattr(type(app.dispatch.openers), "_group_can_send", lambda self, chat: _true())
    jev = FollowJev()
    jev.answers["about"] = "yes"
    await setup(app, jev, mode="on")
    await turned_down(app, FRIEND, "did the biopsy results come?", 90)
    await noted(app)
    await tick_at(app, at("2026-01-03T18:00"))
    assert items(app)[0]["state"] == "done"  # asked in the group
    assert "biopsy" not in json.dumps(jev.calls) and len(jev.calls) == 1


async def test_a_topic_turned_down_in_their_dm_counts_for_what_goes_there(make_app):
    from test_follow_ups import INTERVIEW, INTERVIEW_GIST

    app = make_app()
    jev = FollowJev(care="delicate")
    jev.answers["about"] = "yes"
    await setup(app, jev, mode="on")
    await turned_down(app, FRIEND, "how was the interview?", 90)
    await noted(app, text=INTERVIEW, gist=INTERVIEW_GIST)
    await tick_at(app, at("2026-01-03T18:00"))
    [item] = items(app)
    assert item["state"] == "dropped" and item["why"].endswith(TURNED_DOWN) and app.script.requests == []


async def test_a_follow_up_waits_when_its_topic_could_not_be_checked(make_app, monkeypatch):
    app = make_app()
    monkeypatch.setattr(type(app.dispatch.openers), "_group_can_send", lambda self, chat: _true())
    await setup(app, FollowJev(), mode="on")  # it gives no answer on the topic
    await turned_down(app, GROUP, "how is the garden?", 90)
    await noted(app)
    await tick_at(app, at("2026-01-03T18:00"))
    [item] = items(app)
    assert item["state"] == "open" and item["why"].endswith(UNCHECKED)


async def test_a_follow_up_that_was_unsent_is_no_topic_and_is_not_kept(make_app):
    app = make_app()
    await setup(app, FollowJev())
    item_id = await noted(app)
    started_id = await turned_down(app, GROUP, "how did the tryouts go?", 90, mind_id=item_id)
    assert await app.started.turned_down(GROUP) == ["ask how the tryouts went"]
    await app.store.record_message_delete(GROUP, [90])
    assert await app.started.turned_down(GROUP) == [] and await app.store.started_log(10) == []
    later = app.dispatch.now() + timedelta(days=400)
    await app.store.prune_mind(later)
    assert items(app) == []
    await app.store.prune_started(later)
    assert rows(app) == [] and started_id == 1


# ---- a Not this while something is on its way ---------------------------------------------------------------------


async def test_a_topic_turned_down_while_he_writes_stops_the_opener(make_app, monkeypatch):
    app = make_app(contents=(GIG,))
    while_writing(app, monkeypatch, lambda: turned_down(app, OWNER, "gig tonight?", 90))
    await first_opener(app)
    assert app.bot.of("send", OWNER) == [] and len(rows(app)) == 1
    assert f"Opener dropped: {TURNED_DOWN}" in (await opener_steps_of(app))[0]


async def test_a_check_in_stops_when_its_goal_was_turned_down_while_he_writes(make_app, monkeypatch):
    app = make_app(contents=(json.dumps({"bubbles": [{"text": "how's the 5k going?"}]}),))
    goal = await app.goals.create("Run a 5k", check_in_rhythm="weekly")
    app.dispatch.now.advance(days=8)
    while_writing(app, monkeypatch, lambda: turned_down(app, OWNER, "5k?", 90, goal_id=goal["id"]))
    await first_opener(app)
    assert app.bot.of("send", OWNER) == []


@pytest.mark.parametrize(("answer", "sends"), [("yes", False), ("no", True), (None, False)])
async def test_an_approved_opener_is_held_against_a_topic_turned_down_since(make_app, monkeypatch, answer, sends):
    from dom.review import SERVER
    from test_cross_chat import process_ready
    from test_opener_asks import TWO, asking, the_card, tick

    app = await asking(make_app, monkeypatch, contents=(TWO,))
    await tick(app)
    await app.proposals.decide((await the_card(app))["id"], True, revision=SERVER)
    app.dispatch.now.advance(seconds=5)
    await turned_down(app, GROUP, "that campaign again?", 90)
    app.dispatch.jev = jev = Jev(about=about(answer) if answer else None)
    await process_ready(app)
    assert bool(app.bot.of("send", GROUP)) is sends
    assert len(jev.calls) == 1 and "did anyone finish that campaign?" in jev.calls[0][0]


async def test_what_the_owner_approved_after_turning_a_topic_down_goes(make_app, monkeypatch):
    from dom.review import SERVER
    from test_cross_chat import process_ready
    from test_opener_asks import TWO, asking, the_card, tick

    app = await asking(make_app, monkeypatch, contents=(TWO,))
    await tick(app)
    app.dispatch.now.advance(seconds=5)
    await turned_down(app, GROUP, "that campaign again?", 90)
    app.dispatch.now.advance(seconds=5)
    await app.proposals.decide((await the_card(app))["id"], True, revision=SERVER)
    app.dispatch.jev = jev = Jev(about=about("yes"))
    await process_ready(app)
    assert app.bot.of("send", GROUP) and jev.calls == []


@pytest.mark.parametrize(("answer", "state"), [("yes", "dropped"), (None, "open")])
async def test_a_carried_follow_up_is_held_against_a_topic_turned_down_since(make_app, answer, state):
    from test_cross_chat import process_ready
    from test_cross_chat_undo import DELAY
    from test_follow_ups import ASKED_DM, previewed

    app = make_app(contents=[ASKED_DM])
    await previewed(app)
    await turned_down(app, FRIEND, "how did it go at the bank?", 90)
    app.dispatch.follow_ups.jev().answers["about"] = answer
    app.dispatch.now.advance(seconds=DELAY)
    await process_ready(app)
    assert app.bot.of("send", FRIEND) == [] and items(app)[0]["state"] == state


async def test_a_direct_follow_up_waits_when_a_topic_is_turned_down_while_he_writes(make_app, monkeypatch):
    app = make_app(contents=[ASKED])
    monkeypatch.setattr(type(app.dispatch.openers), "_group_can_send", lambda self, chat: _true())
    await setup(app, FollowJev(), mode="on")
    await noted(app)
    while_writing(app, monkeypatch, lambda: turned_down(app, GROUP, "tryouts?", 90))
    await tick_at(app, at("2026-01-03T18:00"))
    assert app.bot.of("send", GROUP) == [] and items(app)[0]["state"] == "acting"


async def test_a_topic_turned_down_while_jev_looks_at_another_still_counts(make_app, monkeypatch):
    from test_cross_chat import process_ready
    from test_cross_chat_undo import DELAY
    from test_follow_ups import ASKED_DM, previewed

    app = make_app(contents=[ASKED_DM])
    await previewed(app)
    await turned_down(app, FRIEND, "flowers", 90)
    later = await turned_down(app, FRIEND, "job interviews", 91, verdict=None)
    jev = app.dispatch.follow_ups.jev()
    decide = jev.decide

    async def deciding(state, questions):
        if "about" in questions:
            jev.answers["about"] = "yes" if "job interviews" in state else "no"
            app.dispatch.now.advance(seconds=1)
            await app.started.rate(later, "not_this")
        return await decide(state, questions)

    monkeypatch.setattr(jev, "decide", deciding)
    app.dispatch.now.advance(seconds=DELAY)
    await process_ready(app)
    assert app.bot.of("send", FRIEND) == [] and items(app)[0]["state"] == "dropped"


@pytest.mark.parametrize("carried", [False, True])
@pytest.mark.parametrize("answer, state", [("yes", "dropped"), (None, "open"), ("no", None)])
async def test_a_follow_up_is_checked_as_he_wrote_it_too(make_app, monkeypatch, carried, answer, state):
    """Its gist was clear of the topic turned down there; the message he made of it brings it in."""
    from test_follow_ups import INTERVIEW, INTERVIEW_GIST, LeakJev

    app = make_app(contents=[json.dumps({"bubbles": ["how did it go?", "and how is your garden?"]})])
    monkeypatch.setattr(type(app.dispatch.openers), "_group_can_send", lambda self, chat: _true())
    chat, jev = (FRIEND, FollowJev(care="delicate")) if carried else (GROUP, FollowJev())
    app.dispatch.jev = LeakJev(0.05)
    await setup(app, jev, mode="on")
    await noted(app, **({"text": INTERVIEW, "gist": INTERVIEW_GIST} if carried else {}))
    await turned_down(app, chat, "the garden", 90)
    decide = jev.decide

    async def deciding(state, questions):
        if "about" in questions:
            if "how is your garden" not in state:
                jev.answers["about"] = "no"
            elif answer is None:
                raise JevUnavailable("down")
            else:
                jev.answers["about"] = answer
        return await decide(state, questions)

    monkeypatch.setattr(jev, "decide", deciding)
    await tick_at(app, at("2026-01-03T18:00"))
    [item] = items(app)
    if state is None:
        assert item["state"] == ("waiting" if carried else "done")
        return
    assert item["state"] == state and app.bot.of("send", chat) == [] and await app.store.cross_chat_items() == []
    assert item["why"].endswith(TURNED_DOWN if answer else UNCHECKED)


# ---- photos, the buttons, the dashboard ---------------------------------------------------------------------------


@pytest.mark.parametrize("answer", ["yes", "no"])
async def test_what_a_photo_shows_is_a_topic_too(make_app, answer):
    from dom.actions import Actions

    app = make_app()
    app.dispatch.jev = jev = Jev(about=about(answer))
    photo = Actions(bubbles=[], image="A rainy street")

    async def allowed():
        return True

    def judged(topics):
        return app.dispatch.openers._not_worth_it(OWNER, "owner_dm", None, [], photo, allowed, topics, True)

    why = await judged(["[photo] A rainy street"])
    assert (why is None) is (answer == "no")
    [(state, asked)] = jev.calls
    assert "<shows>A rainy street</shows>" in state and set(asked) == {"about"}
    assert await judged([]) is None and len(jev.calls) == 1


async def test_a_tap_counts_though_telegram_never_takes_the_new_buttons(make_app, monkeypatch):
    """The rating and the goal's rhythm are kept together, and neither waits for the buttons."""
    app = make_app(contents=(json.dumps({"bubbles": [{"text": "how's the 5k going?"}]}),))
    goal = await app.goals.create("Run a 5k", check_in_rhythm="weekly")
    app.dispatch.now.advance(days=8)
    stuck = asyncio.Event()

    async def never(**kw):
        await stuck.wait()

    monkeypatch.setattr(app.bot, "edit_message_reply_markup", never)
    openers, now = always_try(app)
    await asyncio.wait_for(openers.maybe(now()), 5)  # the turn is over though the buttons aren't on
    assert "Goals page" in await asyncio.wait_for(tap(app, "started:not_this:1"), 5)
    assert rows(app)[0]["verdict"] == "not_this" and not app.locks[OWNER].locked()
    assert (await app.store.get_goal(goal["id"]))["check_in_rhythm"] == ""
    await asyncio.wait_for(app.dispatch.close(), 5)


async def test_the_buttons_give_up_on_a_long_flood_wait(make_app, monkeypatch):
    from aiogram.exceptions import TelegramRetryAfter
    from aiogram.methods import EditMessageReplyMarkup

    app = make_app(contents=(GIG,))
    slept = []

    async def flooded(**kw):
        raise TelegramRetryAfter(method=EditMessageReplyMarkup(), message="slow down", retry_after=600)

    async def sleep(seconds):
        slept.append(seconds)

    monkeypatch.setattr(app.bot, "edit_message_reply_markup", flooded)
    monkeypatch.setattr(app, "sleep", sleep)
    await first_opener(app)
    assert 600 not in slept and rows(app)[0]["verdict"] is None


async def test_the_dashboard_lists_every_rated_one_and_the_newest_with_words(make_app):
    app = make_app()
    await ready_chat(app, FRIEND)
    liked = await turned_down(app, FRIEND, "how was the ferry?", 80, verdict="good")
    seen = await turned_down(app, FRIEND, "what's for lunch?", 81, verdict=None)
    for msg_id in range(82, 97):
        await turned_down(app, FRIEND, "[sticker]", msg_id, verdict=None)  # nothing to rate
    assert [row["id"] for row in await app.store.started_log(1)] == [seen, liked]


async def peanuts_follow_up(make_app):
    """Fran told Dom of an allergy, and he has checked back on it: the app, the fact, and the follow-up."""
    from test_forget_request import SURE, start, told
    from test_memory_writer import CorrectionJev

    app = await start(make_app)
    app.dispatch.jev = CorrectionJev(**SURE)
    fact = await told(app)
    now = app.dispatch.now()
    item_id = await app.store.add_follow_up(FRIEND, now, {
        "source_scope": "friend_dm", "source_title": "Fran", "source_msg_id": 1, "said_by": FRIEND,
        "gist": "ask about the peanuts allergy", "care": "plain", "target_chat_id": FRIEND, "due_at": now, "why": "",
        "shadow": False, "expires_at": now + timedelta(hours=48),
    })
    await app.store.settle_follow_up(item_id, now, state="done", why="sent")
    return app, fact, item_id


async def test_a_follow_up_on_what_someone_had_forgotten_is_no_topic_any_more(make_app):
    from test_forget_request import ask

    app, fact, item_id = await peanuts_follow_up(make_app)
    await turned_down(app, FRIEND, "how is the peanuts thing?", 3, mind_id=item_id)
    await turned_down(app, FRIEND, "how is the garden?", 4)
    await ask(app, {"fact": fact})
    assert await app.started.turned_down(FRIEND) == ["how is the garden?"]
    assert ["peanuts" in row["text"] for row in await app.store.started_log(10)] == [False]


async def test_an_old_follow_up_still_there_to_rate_can_still_be_forgotten(make_app):
    from test_forget_request import ask

    app, fact, item_id = await peanuts_follow_up(make_app)
    noted_at = app.dispatch.now()
    app.dispatch.now.advance(hours=24)  # sent a day after it was noted: its row outlives the note's own 30 days
    started_id = await turned_down(app, FRIEND, "how is the peanuts thing?", 3, verdict=None, mind_id=item_id)
    before = noted_at + timedelta(hours=12)
    await app.store.prune_started(before)
    await app.store.prune_mind(before)
    await app.started.rate(started_id, "not_this")
    assert await app.started.turned_down(FRIEND) == ["ask about the peanuts allergy"]
    await ask(app, {"fact": fact})
    assert await app.started.turned_down(FRIEND) == [] and await app.store.started_log(10) == []


@pytest.mark.parametrize("parts_first", [0, 1])
async def test_one_forgotten_while_it_goes_out_is_not_noted_again(make_app, parts_first):
    from test_forget_request import ask

    app, fact, item_id = await peanuts_follow_up(make_app)
    sending = app.started.sending("follow_up", FRIEND, mind_id=item_id)
    for msg_id in (3, 4):
        await app.store.record_new_message(StoredMessage(
            chat_id=str(FRIEND), msg_id=msg_id, role="assistant", is_bot=True, text="how is the peanuts thing?",
            visibility_scope=app.store.visibility_for(FRIEND), created_at=app.dispatch.now().isoformat(),
        ))
    for msg_id in (3, 4)[:parts_first]:
        await sending.sent(msg_id)
    await ask(app, {"fact": fact})
    for msg_id in (3, 4)[parts_first:]:
        await sending.sent(msg_id)
    assert rows(app) == [] and await app.store.started_log(10) == []
    assert app.store._conn.execute("SELECT COUNT(*) FROM started_message_parts").fetchone()[0] == 0


async def test_forgetting_and_pruning_find_a_follow_ups_row_by_index(make_app):
    app = make_app()
    plan = app.store._conn.execute(
        "EXPLAIN QUERY PLAN DELETE FROM mind WHERE NOT EXISTS (SELECT 1 FROM started_messages s WHERE s.mind_id = mind.id)"
    ).fetchall()
    assert any("idx_started_messages_mind" in row["detail"] for row in plan)


# ---- asked to drop it, in words ----------------------------------------------------------------------------------------------

RAIN = "rain's coming in tonight, bring a brolly"


def asked(choice, confidence=0.9):
    return Jev(asked_off={"type": "choice", "choice": choice, "confidence": confidence})


async def told(app, chat, sender, text, msg_id, **more):
    """Someone writes in `chat`, and `heard` looks at it."""
    msg = tg(chat, sender, text=text, msg_id=msg_id, **more)
    await handlers.handle_message(app, msg)
    await drain_dispatch(app.dispatch)
    return msg


def asked_calls(jev):
    return [state for state, questions in jev.calls if "asked_off" in questions]


async def test_telling_him_to_drop_it_is_a_not_this_for_that_chat(make_app, browser):
    """The owner told him to stop with the weather, and the next opener was about the weather: words were kept nowhere."""
    app = make_app(contents=(FINAL,))
    await ready_chat(app, GROUP)
    app.dispatch.jev = jev = asked("1")
    await turned_down(app, GROUP, "did the band find a drummer", 40, verdict=None)
    await turned_down(app, GROUP, RAIN, 41, verdict=None)
    await turned_down(app, FRIEND, "umbrella weather again", 42, verdict=None)
    await told(app, GROUP, FRIEND, "enough with the weather already", 50)

    [state] = asked_calls(jev)
    assert f'<topic n="1">{RAIN}</topic>' in state and "umbrella" not in state
    assert [row["verdict"] for row in rows(app)] == [None, "not_this", None]
    assert await app.started.turned_down(GROUP) == [f"{RAIN} (then told: enough with the weather already)"]
    assert await app.started.turned_down(FRIEND) == []
    async with browser(app) as web:
        shown = {row["text"]: row for row in (await web.get("/api/between-chats")).json()["started"]}
        assert shown[RAIN]["asked"] == "enough with the weather already" and shown["did the band find a drummer"]["asked"] == ""
        await web.post("/api/between-chats/started", json={"id": shown[RAIN]["id"], "verdict": None}, headers=POST_HEADERS)
    assert await app.started.turned_down(GROUP) == []


@pytest.mark.parametrize("answer", [asked("none"), asked("1", 0.6), asked("7"), Jev(), None])
async def test_only_a_sure_yes_drops_a_topic(make_app, answer):
    app = make_app(contents=(FINAL,))
    await ready_chat(app, GROUP)
    app.dispatch.jev = answer
    await turned_down(app, GROUP, RAIN, 41, verdict=None)
    await told(app, GROUP, FRIEND, "lol it never rains here", 50)
    assert rows(app)[0]["verdict"] is None


async def test_nothing_is_asked_where_nothing_was_started_lately_or_about_a_bot(make_app):
    app = make_app(contents=(FINAL,))
    await ready_chat(app, GROUP)
    app.dispatch.jev = jev = asked("1")
    old = await turned_down(app, GROUP, RAIN, 41, verdict=None)
    app.store._conn.execute("UPDATE started_messages SET sent_at = ? WHERE id = ?",
                            ((app.dispatch.now() - timedelta(days=8)).isoformat(), old))
    app.store._conn.commit()
    await told(app, GROUP, FRIEND, "stop with the weather", 50)
    await turned_down(app, GROUP, "how was the hike", 51)  # already turned down
    await told(app, GROUP, FRIEND, "stop with the hike", 52)
    assert not asked_calls(jev)


async def test_words_deleted_since_are_no_longer_shown_and_go_with_their_row(make_app):
    app = make_app(contents=(FINAL,))
    await ready_chat(app, GROUP)
    app.dispatch.jev = asked("1")
    await turned_down(app, GROUP, RAIN, 41, verdict=None)
    await told(app, GROUP, FRIEND, "enough with the weather already", 50)
    app.store._conn.execute("UPDATE messages SET is_deleted = 1 WHERE msg_id = 50")
    app.store._conn.commit()
    assert await app.started.turned_down(GROUP) == [RAIN]  # still turned down
    app.store._conn.execute("UPDATE messages SET is_deleted = 1 WHERE msg_id = 41")
    app.store._conn.commit()
    await app.store.prune_started(app.dispatch.now() + timedelta(days=1))
    assert not app.store._conn.execute("SELECT 1 FROM kv WHERE key LIKE 'started:asked:%'").fetchall()


@pytest.mark.parametrize(("chances", "picked"), [
    ({"1": 0.34, "2": 0.02, "3": 0.6, "none": 0.04}, 2),  # two openings on the weather share one clear yes
    ({"1": 0.1, "2": 0.1, "3": 0.4, "none": 0.4}, None), ({"1": 0.2, "2": 0.1, "3": 0.2, "none": 0.5}, None),
])
def test_one_topic_started_on_twice_still_counts_as_one_yes(chances, picked):
    best = max(chances, key=chances.get)
    answer = {"type": "choice", "choice": best, "confidence": chances[best] - 0.05, "probabilities": chances}
    assert which_asked_off(answer, 3) == picked


# ---- told to be quiet, in words ----------------------------------------------------------------------------------


def hush(confidence=0.9, choice="yes", **more):
    return Jev(quiet={"type": "choice", "choice": choice, "confidence": confidence}, **more)


def quiet_calls(jev):
    return [state for state, questions in jev.calls if "quiet" in questions]


def paused_key(chat):
    return f"opener:quiet:{chat}"


async def said(app, chat, msg_id, text, *, role="user", name="Robin", sender=FRIEND, minutes_ago=10, **more):
    await app.store.record_new_message(StoredMessage(
        chat_id=str(chat), msg_id=msg_id, role=role, is_bot=role == "assistant",
        sender_user_id=None if role == "assistant" else sender, sender_name="" if role == "assistant" else name,
        visibility_scope=app.store.visibility_for(chat), text=text,
        created_at=(app.dispatch.now() - timedelta(minutes=minutes_ago)).isoformat(), **more,
    ))


async def hushable(make_app, monkeypatch, jev, *, contents=(FINAL,)):
    app = make_app(contents=contents)
    await ready_chat(app, GROUP)
    app.dispatch.jev = jev
    await turned_down(app, GROUP, RAIN, 101, verdict=None)
    return app


async def test_a_reply_to_someone_else_is_not_read_as_meant_for_dom(make_app, monkeypatch):
    jev = hush()
    app = await hushable(make_app, monkeypatch, jev)
    await said(app, GROUP, 110, "i could talk about this all night", name="Sam", sender=FRIEND + 1)
    await told(app, GROUP, FRIEND, "oh shut up", 111, reply_to=tg(GROUP, FRIEND, msg_id=110))
    assert not quiet_calls(jev) and not asked_calls(jev)
    assert await app.store.kv_get(paused_key(GROUP)) is None


async def test_a_forwarded_message_neither_quiets_him_nor_drops_a_topic(make_app, monkeypatch):
    jev = hush(asked_off={"type": "choice", "choice": "1", "confidence": 0.9})
    app = await hushable(make_app, monkeypatch, jev)
    origin = MessageOriginHiddenUser(date=NOW, sender_user_name="Someone Else")
    await told(app, GROUP, FRIEND, "stop texting us already", 110, forward_origin=origin)
    assert not quiet_calls(jev) and not asked_calls(jev)
    assert await app.store.kv_get(paused_key(GROUP)) is None and rows(app)[0]["verdict"] is None


@pytest.mark.parametrize("chat", [GROUP, OWNER], ids=["group", "dm"])
async def test_a_reply_to_their_own_line_can_still_be_meant_for_him(make_app, monkeypatch, chat):
    app = await hushable(make_app, monkeypatch, hush())
    sender = FRIEND if chat == GROUP else OWNER
    if chat == OWNER:
        await ready_chat(app, OWNER)
        await turned_down(app, OWNER, RAIN, 102, verdict=None)
    await said(app, chat, 110, "another one of these", sender=sender)
    await told(app, chat, sender, "dom stop texting me", 111, reply_to=tg(chat, sender, msg_id=110))
    assert await app.store.kv_get(paused_key(chat))


async def test_in_the_owners_dm_a_reply_is_meant_for_him_whoever_wrote_what_it_answers(make_app, monkeypatch):
    app = make_app(contents=(FINAL,))
    await ready_chat(app, OWNER)
    app.dispatch.jev = hush()
    await turned_down(app, OWNER, RAIN, 102, verdict=None)
    await said(app, OWNER, 110, "a line kept under another name", name="Sam")
    await told(app, OWNER, OWNER, "dom stop texting me", 111, reply_to=tg(OWNER, OWNER, msg_id=110))
    assert await app.store.kv_get(paused_key(OWNER))


async def test_a_group_reply_to_a_message_he_never_kept_cannot_quiet_him(make_app, monkeypatch):
    jev = hush()
    app = await hushable(make_app, monkeypatch, jev)
    await told(app, GROUP, FRIEND, "shut up", 110, reply_to=tg(GROUP, FRIEND, msg_id=9999))
    assert not quiet_calls(jev) and asked_calls(jev)  # a topic can still be dropped
    assert await app.store.kv_get(paused_key(GROUP)) is None


async def test_a_forum_topics_first_notice_is_not_a_reply(make_app, monkeypatch):
    app = await hushable(make_app, monkeypatch, hush())
    await said(app, GROUP, 50, "Weekend plans", name="Sam", sender=FRIEND + 1)  # the notice, kept under whoever opened the topic
    await told(app, GROUP, FRIEND, "dom stop texting us", 110, reply_to=tg(GROUP, FRIEND, msg_id=50),
               message_thread_id=50, is_topic_message=True)
    assert await app.store.kv_get(paused_key(GROUP))


async def test_a_private_row_is_not_sent_as_what_was_replied_to(make_app, monkeypatch):
    jev = hush(choice="no")
    app = await hushable(make_app, monkeypatch, jev)
    await app.store.record_new_message(StoredMessage(
        chat_id=str(GROUP), msg_id=110, role="user", sender_user_id=FRIEND, sender_name="Robin",
        visibility_scope="owner_private", text="PRIVATEWORDS", created_at=app.dispatch.now().isoformat(),
    ))
    await told(app, GROUP, FRIEND, "shut up dom", 111, reply_to=tg(GROUP, FRIEND, msg_id=110))
    [state] = quiet_calls(jev)
    assert "PRIVATEWORDS" not in state


async def test_nothing_from_before_a_fresh_start_is_read(make_app, monkeypatch):
    jev = hush(choice="no")
    app = await hushable(make_app, monkeypatch, jev)
    await said(app, GROUP, 110, "OLDWORDS", name="Sam", minutes_ago=30)
    await owner.fresh_start(app, GROUP, "The owner")
    await said(app, GROUP, 112, "new words", name="Alex", minutes_ago=0)
    await told(app, GROUP, FRIEND, "shut up dom", 113, reply_to=tg(GROUP, FRIEND, msg_id=110))
    [state] = quiet_calls(jev)
    assert "new words" in state and "OLDWORDS" not in state


async def test_jev_reads_what_it_answers_and_the_lines_before(make_app, monkeypatch):
    jev = hush(choice="no")
    app = await hushable(make_app, monkeypatch, jev)
    await said(app, GROUP, 110, "who has the tickets", name="Sam", minutes_ago=5)
    await said(app, GROUP, 111, "not me", name="Alex", minutes_ago=4)
    await told(app, GROUP, FRIEND, "shut up dom", 112, reply_to=tg(GROUP, FRIEND, msg_id=101))
    [(state, questions)] = [call for call in jev.calls if "quiet" in call[1]]
    assert set(questions) == {"asked_off", "quiet"}  # one call
    assert f'<replying_to from="Dom">{RAIN}</replying_to>' in state
    assert '<msg from="Sam">who has the tickets</msg>' in state and '<msg from="Alex">not me</msg>' in state
    assert "shut up dom</newest>" in state


async def test_told_to_be_quiet_he_starts_nothing_there_for_three_days(make_app, monkeypatch):
    app = await hushable(make_app, monkeypatch, hush(substance={"type": "choice", "choice": "new", "confidence": 0.9}))
    group_permissions(app, monkeypatch)
    openers, now = always_try(app, groups=True)
    await told(app, GROUP, FRIEND, "dom stop texting us", 110)
    until = await app.store.kv_get(paused_key(GROUP))
    assert until.split()[0] == (now() + timedelta(days=3)).isoformat()
    requests = len(app.script.requests)

    now.advance(days=2, hours=23)
    await ready_chat(app, GROUP, msg_id=7000)
    await openers.maybe(now())
    assert len(app.script.requests) == requests  # nothing composed

    await told(app, GROUP, FRIEND, "seriously, quiet", 7001)  # said again: three days from now, not six
    assert (await app.store.kv_get(paused_key(GROUP))).split()[0] == (now() + timedelta(days=3)).isoformat()
    now.advance(days=3, minutes=1)
    app.bot._next_id = 9000
    await ready_chat(app, GROUP, msg_id=8000)
    app.script.requests.clear()
    await openers.maybe(now())
    assert len(turn_requests(app)) == 1


@pytest.mark.parametrize("jev", [hush(0.79), hush(choice="no"), Jev()], ids=["unsure", "no", "no answer"])
async def test_only_a_sure_yes_makes_him_quiet(make_app, monkeypatch, jev):
    app = await hushable(make_app, monkeypatch, jev)
    await told(app, GROUP, FRIEND, "haha shut up you", 110)
    assert await app.store.kv_get(paused_key(GROUP)) is None


async def test_he_can_be_told_to_be_quiet_after_every_topic_was_turned_down(make_app, monkeypatch):
    app = make_app(contents=(FINAL,))
    await ready_chat(app, GROUP)
    app.dispatch.jev = jev = hush()
    await turned_down(app, GROUP, RAIN, 101)
    await told(app, GROUP, FRIEND, "just stop texting us", 110)
    assert not asked_calls(jev) and await app.store.kv_get(paused_key(GROUP))


async def test_quiet_does_not_stop_a_goal_check_in(make_app):
    app = make_app(contents=(FLAT,))
    goal = await app.goals.create("Learn pottery", category="interests", check_in_rhythm="daily")
    now = app.dispatch.now
    now.advance(days=2)
    await app.started.pause(OWNER, 5)
    openers, now = always_try(app)
    await openers.maybe(now())
    assert (await app.goals.get(goal["id"]))["last_checkin_at"] is not None


async def test_told_while_he_writes_the_opener_is_dropped(make_app, monkeypatch):
    app = make_app(contents=(FLAT,))
    openers, now = always_try(app)
    while_writing(app, monkeypatch, lambda: app.started.pause(OWNER, 5))
    await openers.maybe(now())
    assert app.bot.of("send", OWNER) == []
    assert "Opener dropped: asked to be quiet" in (await opener_steps_of(app))[0]


async def test_the_dashboard_shows_the_pause_and_lifts_it(make_app, monkeypatch, browser):
    app = await hushable(make_app, monkeypatch, hush())
    await told(app, GROUP, FRIEND, "dom stop texting us", 110)
    async with browser(app) as web:
        [pause] = (await web.get("/api/between-chats")).json()["quiet"]
        assert pause["chat_id"] == GROUP and pause["asked"] == "dom stop texting us" and pause["until"]
        lifted = await web.post("/api/between-chats/quiet/lift", json={"chat_id": GROUP}, headers=POST_HEADERS)
        assert lifted.json()["ok"] and lifted.json()["quiet"] == []
    assert await app.store.kv_get(paused_key(GROUP)) is None


async def test_a_pause_follows_its_group_and_goes_with_a_forgotten_chat(make_app):
    app = make_app()
    await ready_chat(app, GROUP)
    await app.started.pause(GROUP, 100)
    supergroup = GROUP - 5
    await app.store.migrate_chat(GROUP, supergroup)
    assert await app.started.paused(supergroup)
    await app.store.set_chat_auth_status(supergroup, "left")
    assert await app.store.forget_chat(supergroup)
    assert await app.store.kv_get(paused_key(supergroup)) is None
