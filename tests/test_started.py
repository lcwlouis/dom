"""What Dom starts on his own, and the owner's Good or Not this on it (dom.started)."""

import json
from datetime import timedelta

import pytest

from dom.jev import JevUnavailable
from dom.openers import ABOUT, TURNED_DOWN, UNCHECKED
from dom.store.store import forget_old_bot_cards
from test_cross_chat_undo import tap
from test_follow_ups import ASKED, Jev as FollowJev, _true, at, items, noted, say, setup, tick_at, use
from test_goals import opener_record
from test_openers import Jev, always_try, ready_chat, substance
from test_web_auth import POST_HEADERS
from tghelpers import FINAL, FRIEND, GROUP, OWNER, turn_requests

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
    return openers, now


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
    assert TURNED_DOWN in steps and row["outcome"] == "Stayed quiet"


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
    assert UNCHECKED in (await opener_steps_of(app))[0]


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

    jev = use(app, FollowJev(rule="yes"), mode="on")
    await say(app, "we find out about the team on Monday", msg_id=6)
    now = app.dispatch.now()
    again = await app.store.add_follow_up(GROUP, now, {
        "source_scope": "group", "source_title": "The Group", "source_msg_id": 6, "said_by": FRIEND,
        "gist": "ask if they made the team", "care": "plain", "target_chat_id": GROUP, "due_at": now, "why": "",
        "shadow": False, "expires_at": now + timedelta(hours=48),
    })
    await app.dispatch.follow_ups.tick()
    assert "ask how the tryouts went" in jev.calls[0][1]["rule"]["instructions"]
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
    started_id = await app.store.add_started("opener", FRIEND, app.dispatch.now())
    await app.store.rate_started(started_id, "not_this", app.dispatch.now())
    item = await app.store.mind_item(item_id)
    await app.dispatch.follow_ups._current(item)
    assert len(jev.calls) == 1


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
