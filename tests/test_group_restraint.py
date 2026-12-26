"""Group restraint: Jev's action question and the reply turn both lean to silence in a group, and nowhere else."""

import asyncio
import json
from datetime import timedelta

import pytest

from dom import restraint
from dom.actions import Actions, Bubble
from dom.jev import JevUnavailable
from dom.memory import service
from dom.models import StoredMessage
from dom.presence import parse_habits
from dom.prompt import FRAME, FRAME_LAYERED
from test_agent import said
from test_dispatch import FakeJev, chatty_group, deliver, online_with, setup_dispatch  # noqa: F401  (the fixture)
from dom.telegram.handlers import handle_message
from tghelpers import FRIEND, GROUP, NOW, OWNER, drain_dispatch, tg, turn_requests

NOTE = "group manners:"
DM_REPLY = "Write a reply; he is addressed or has something worth adding."


def action_question(jev):
    return next(questions["action"] for _, questions in jev.calls if "action" in questions)


def turn_text(app):
    return json.dumps(turn_requests(app)[0]["messages"][-1])


def assert_group_question(question):
    assert question["instructions"].startswith("This is a group chat.")
    criteria = question["criteria"]
    assert set(criteria) == {"reply", "react", "ignore"}
    assert all(word in criteria["reply"] for word in ("name", "replied", "following up", "correction"))
    assert all(word in criteria["ignore"] for word in ("between themselves", "already answered", "winding down"))


async def test_a_group_arrival_is_judged_by_the_group_criteria(setup_dispatch):
    jev = FakeJev("ignore", confidence=0.9)
    app, _, _ = await online_with(setup_dispatch, jev=jev)
    await deliver(app, 1)
    assert_group_question(action_question(jev))
    assert not turn_requests(app) and not app.bot.of("send")


async def test_a_group_turn_with_no_arrival_verdict_is_judged_by_the_group_criteria(setup_dispatch):
    jev = FakeJev("ignore", confidence=0.9)
    app, dispatch, _ = await online_with(setup_dispatch, jev=jev)
    await app.store.record_new_message(StoredMessage(
        chat_id=str(GROUP), msg_id=1, sender_user_id=333, text="see you then", visibility_scope=f"chat:{GROUP}",
        created_at=NOW.isoformat(),
    ))
    await dispatch._decide(GROUP)
    await drain_dispatch(dispatch)
    assert_group_question(action_question(jev))


@pytest.mark.parametrize("chat_id", [FRIEND, OWNER])
async def test_a_dm_keeps_its_action_question_and_gets_no_group_note(setup_dispatch, chat_id):
    jev = FakeJev("reply")
    app, _, _ = await online_with(setup_dispatch, said("sure"), chat_id=chat_id, jev=jev)
    await deliver(app, 1, chat_id=chat_id, sender=chat_id)
    question = action_question(jev)
    assert question["instructions"] == "What should Dom do with the newest messages?"
    assert question["criteria"]["reply"] == DM_REPLY
    assert NOTE not in turn_text(app)


@pytest.mark.parametrize("jev", [None, "down", "unsure", "reply"])
async def test_a_group_reply_turn_carries_the_group_note_whatever_triage_said(setup_dispatch, jev):
    jev = {None: None, "down": FakeJev(failure=JevUnavailable("down")), "unsure": FakeJev("ignore", confidence=0.1),
           "reply": FakeJev("reply")}[jev]
    app, _, _ = await online_with(setup_dispatch, said("yes"), jev=jev)
    await deliver(app, 1, text="@dombot you there?")
    text = turn_text(app)
    assert NOTE in text and "no_response" in text.split(NOTE)[1]
    assert "name" in text.split(NOTE)[1] and "replies" in text.split(NOTE)[1]
    assert app.bot.of("send")  # addressed: he still answers


@pytest.mark.parametrize("layered", [False, True])
async def test_the_group_note_says_how_much_dom_has_been_talking(setup_dispatch, layered):
    app, _ = await chatty_group(setup_dispatch, FakeJev("reply", confidence=0.9), said("yeah"))
    app.config = app.config.model_copy(update={"memory": app.config.memory.model_copy(update={"layered": layered})})
    if layered:
        await service.start(app)
        assert await service.ready(app)
    await deliver(app, 200)
    assert "Dom sent 4 of the last 6 messages here" in turn_text(app).split(NOTE)[1]


async def test_dom_texting_first_in_a_group_gets_no_group_note(setup_dispatch):
    app, dispatch, clock = await online_with(setup_dispatch, said("anyone seen the rain"), jev=FakeJev())
    await dispatch._compose_turn(
        GROUP, "group", None, None, [], clock() + timedelta(minutes=10), 0, False, parse_habits(""), opener=True,
    )
    assert NOTE not in turn_text(app)


@pytest.mark.parametrize("frame", [FRAME, FRAME_LAYERED])
def test_both_frames_keep_the_tone_natural(frame):
    assert "A practical answer can stand alone" in frame
    assert "punchline" in frame and "without mimicking" in frame and "humour" in frame


# --- One contribution, then he yields (dom.restraint) ------------------------------------------------------------------

OTHER = 333
YES = said("yes")


async def seed(app, clock, *lines):
    """Messages already read: (msg_id, who, text, minutes ago); who is "dom" or a sender id."""
    for msg_id, who, text, minutes in lines:
        dom = who == "dom"
        await app.store.record_new_message(StoredMessage(
            chat_id=str(GROUP), msg_id=msg_id, text=text, role="assistant" if dom else "user", is_bot=dom,
            sender_user_id=None if dom else who, visibility_scope=f"chat:{GROUP}",
            created_at=(clock() - timedelta(minutes=minutes)).isoformat(),
        ))
        await app.store.mark_chat_read(GROUP, msg_id)


async def after_his_say(setup_dispatch, *replies, jev, said_last="the north gate is shut"):
    """FRIEND asked something and Dom has just answered."""
    app, dispatch, clock = await online_with(setup_dispatch, *replies, jev=jev)
    await seed(app, clock, (10, FRIEND, "which gate then", 3), (11, "dom", said_last, 2))
    return app, dispatch, clock


def now_tg(app, **kwargs):
    """A Telegram message stamped with the dispatcher's clock, as the seeded ones are."""
    return tg(**kwargs).model_copy(update={"date": app.dispatch.now()})


async def say(app, msg_id, **kwargs):
    await handle_message(app, now_tg(app, msg_id=msg_id, **kwargs))
    await drain_dispatch(app.dispatch)


def out(app):
    return [call[2] for call in app.bot.of("send", GROUP)]


def reacted(app):
    return [call[2] for call in app.bot.of("react", GROUP)]


def quiet_here(app):
    async def directive(chat_id, kind):
        return "quiet" if kind == "pace" else None

    app.active_context.directive = directive


@pytest.mark.parametrize(("action", "confidence"), [("reply", 0.7), ("react", 0.95), ("ignore", 0.1)])
async def test_after_his_say_more_talk_gets_no_message_and_no_reaction(setup_dispatch, action, confidence):
    app, _, _ = await after_his_say(setup_dispatch, YES, jev=FakeJev(action, confidence=confidence))
    await say(app, 20, sender=OTHER, text="honestly the south one is nicer")
    assert not out(app) and not reacted(app) and not turn_requests(app)
    assert (await app.store.get_unread(GROUP))[0] == 0


@pytest.mark.parametrize(("action", "confidence"), [("reply", 0.7), ("react", 0.95)])
async def test_the_same_talk_gets_in_when_dom_has_not_spoken(setup_dispatch, action, confidence):
    app, _, _ = await online_with(setup_dispatch, YES, jev=FakeJev(action, confidence=confidence))
    await say(app, 20, sender=OTHER, text="honestly the south one is nicer")
    assert out(app) == (["yes"] if action == "reply" else [])
    assert bool(reacted(app)) == (action == "react")


async def test_a_sure_correction_still_gets_in_after_his_say(setup_dispatch):
    app, _, _ = await after_his_say(setup_dispatch, YES, jev=FakeJev("reply", confidence=0.9))
    await say(app, 20, sender=OTHER, text="the south gate closes at 5, so we have until 7")
    assert out(app) == ["yes"]


@pytest.mark.parametrize("later", [{"minutes": 11}, {"messages": 6}])
async def test_he_is_free_to_join_again_after_time_or_talk_has_passed(setup_dispatch, later):
    app, _, clock = await after_his_say(setup_dispatch, YES, jev=FakeJev("reply", confidence=0.7))
    if "minutes" in later:
        clock.advance(minutes=later["minutes"])
        await app.dispatch.presence.go_online(GROUP, parse_habits(""))
    else:
        await seed(app, clock, *((n, OTHER, "more", 1) for n in range(12, 17)))
    await say(app, 20, sender=OTHER, text="anyway, lunch")
    assert out(app) == ["yes"]


@pytest.mark.parametrize("jev", [None, "down", "ignoring"])
@pytest.mark.parametrize("ask", [
    {"text": "@dombot when does it open"},
    {"text": "Dom, when does it open"},
    {"text": "hey dom what time is it?"},
    {"text": "几点开门，dom？"},
    {"text": "Dom！"},
    {"text": "when then", "reply_to": True},
])
async def test_a_direct_ask_gets_in_after_his_say(setup_dispatch, jev, ask):
    jev = {None: None, "down": FakeJev(failure=JevUnavailable("down")), "ignoring": FakeJev("ignore", confidence=0.2)}[jev]
    app, _, _ = await after_his_say(setup_dispatch, YES, jev=jev)
    reply = tg(msg_id=11, sender=OWNER, text="the north gate is shut") if ask.get("reply_to") else None
    if reply is not None:  # a reply to Dom's own message
        reply = reply.model_copy(update={"from_user": reply.from_user.model_copy(update={"id": app.bot_id, "is_bot": True})})
    await say(app, 20, sender=OWNER, text=ask["text"], reply_to=reply)
    assert out(app) == ["yes"]


@pytest.mark.parametrize("text", [
    "Dom would approve of that one", "that is such a dom thing to say", "we should tell domenico",
])
async def test_a_passing_mention_is_not_a_request(setup_dispatch, text):
    app, _, _ = await after_his_say(setup_dispatch, YES, jev=FakeJev("reply", confidence=0.6))
    await say(app, 20, sender=OTHER, text=text)
    assert not out(app) and not reacted(app)


@pytest.mark.parametrize(("sender", "answered"), [(FRIEND, True), (OTHER, False)])
async def test_a_tag_carries_on_for_its_own_speaker_only(setup_dispatch, sender, answered):
    app, _, clock = await after_his_say(setup_dispatch, YES, jev=None)
    await seed(app, clock, (12, FRIEND, "@dombot and on sunday", 1))  # seen, and he chose silence
    await say(app, 20, sender=sender, text="and the other gate too")
    assert bool(out(app)) == answered


async def test_an_ask_nobody_has_looked_at_yet_survives_another_persons_message(setup_dispatch):
    app, dispatch, clock = await after_his_say(setup_dispatch, YES, jev=None)
    await handle_message(app, now_tg(app, msg_id=20, text="@dombot when does it open"))
    await say(app, 21, sender=OTHER, text="lol")
    assert out(app) == ["yes"]


@pytest.mark.parametrize(("sender", "text", "answered"), [
    (FRIEND, "and on sunday?", True), (FRIEND, "周日呢？", True), (OTHER, "and on sunday?", False),
    (FRIEND, "fair enough", False),
])
async def test_the_person_he_answered_may_follow_up_with_a_question(setup_dispatch, sender, text, answered):
    app, _, _ = await after_his_say(setup_dispatch, YES, jev=FakeJev("reply", confidence=0.4))
    await say(app, 20, sender=sender, text=text)
    assert bool(out(app)) == answered


@pytest.mark.parametrize(("said_last", "answered"), [("your guess: how many steps?", True), ("forty steps", False)])
@pytest.mark.parametrize("jev", ["classifier", None])
async def test_an_invited_answer_keeps_the_game_going(setup_dispatch, said_last, answered, jev):
    jev = FakeJev("reply", confidence=0.4) if jev else None
    app, _, _ = await after_his_say(setup_dispatch, YES, jev=jev, said_last=said_last)
    await say(app, 20, sender=OTHER, text="thirty")
    assert bool(out(app)) == answered


@pytest.mark.parametrize("stop", [
    "@dombot stop", "stop", "Dom, shut up", "dom stop lah", "别说了", "@dombot not funny today", "enough, dom",
])
async def test_a_stop_is_obeyed_without_a_word_or_a_reaction(setup_dispatch, stop):
    app, _, _ = await after_his_say(setup_dispatch, YES, said("back"), jev=FakeJev("reply", confidence=1))
    await say(app, 20, sender=OTHER, text=stop)
    await say(app, 21, sender=FRIEND, text="the south one then")
    assert not out(app) and not reacted(app) and not turn_requests(app)

    await say(app, 22, sender=OTHER, text="@dombot what time is it")  # asked again: he answers
    assert out(app) == ["yes"]


@pytest.mark.parametrize("text", ["we should stop by the shop", "stop it, both of you, the bus is here", "不要停"])
async def test_the_word_stop_in_a_sentence_is_not_a_stop(setup_dispatch, text):
    app, _, _ = await after_his_say(setup_dispatch, YES, jev=FakeJev("reply", confidence=1))
    await say(app, 20, sender=OTHER, text=text)
    assert out(app) == ["yes"]


async def test_a_stop_that_arrives_while_he_is_composing_takes_the_reply_back(setup_dispatch, monkeypatch):
    app, dispatch, _ = await online_with(setup_dispatch, YES, YES, jev=FakeJev("reply"))
    composing, release = asyncio.Event(), asyncio.Event()
    complete = app.client.complete

    async def slow(*args, **kwargs):
        composing.set()
        await release.wait()
        return await complete(*args, **kwargs)

    monkeypatch.setattr(app.client, "complete", slow)
    await handle_message(app, now_tg(app, msg_id=20, text="@dombot tell us about the gates"))
    await asyncio.wait_for(composing.wait(), timeout=2)
    await handle_message(app, now_tg(app, msg_id=21, sender=OTHER, text="@dombot stop"))
    release.set()
    await asyncio.wait_for(drain_dispatch(dispatch), timeout=2)
    assert not out(app) and not reacted(app)


@pytest.mark.parametrize(("late", "sends"), [
    ("and the east one as well", ["yes"]), ("@dombot and the east one?", ["yes", "east too"]),
])
async def test_the_rest_of_a_split_burst_does_not_get_a_second_reply(setup_dispatch, monkeypatch, late, sends):
    app, dispatch, _ = await online_with(setup_dispatch, YES, said("east too"), jev=FakeJev("reply", confidence=0.6))
    delivering, release = asyncio.Event(), asyncio.Event()
    send = app.bot.send_message

    async def hold(chat, text, **options):
        delivering.set()
        await release.wait()
        return await send(chat, text, **options)

    monkeypatch.setattr(app.bot, "send_message", hold)
    await handle_message(app, now_tg(app, msg_id=20, text="the north gate is shut again"))
    await asyncio.wait_for(delivering.wait(), timeout=2)
    await handle_message(app, now_tg(app, msg_id=21, text=late))  # sent before his words landed
    release.set()
    await asyncio.wait_for(drain_dispatch(dispatch), timeout=2)
    assert out(app) == sends and not reacted(app)
    assert (await app.store.get_unread(GROUP))[0] == 0


async def test_his_reaction_counts_as_his_say(setup_dispatch):
    app, _, _ = await online_with(setup_dispatch, jev=FakeJev("react", confidence=0.95))
    await say(app, 20, sender=OTHER, text="passed my test")
    await say(app, 21, sender=OTHER, text="first time too")
    assert reacted(app) and len(reacted(app)) == 1 and reacted(app)[0] == 20 and not out(app)


@pytest.mark.parametrize("jev", [None, "down"])
@pytest.mark.parametrize("rule", ["quiet", "had his say"])
async def test_the_room_controls_hold_without_a_classifier(setup_dispatch, jev, rule):
    jev = None if jev is None else FakeJev(failure=JevUnavailable("down"))
    if rule == "quiet":
        app, _, _ = await online_with(setup_dispatch, YES, jev=jev)
        quiet_here(app)
    else:
        app, _, _ = await after_his_say(setup_dispatch, YES, jev=jev)
    await say(app, 20, sender=OTHER, text="the south gate is nicer")
    assert not out(app) and not turn_requests(app)

    await say(app, 21, sender=OTHER, text="@dombot is it open")
    assert out(app) == ["yes"]


def pile(**extra):
    return json.dumps({"react": "👍", "bubbles": [{"text": "forty steps"}, {"text": "and a rail"}], **extra})


@pytest.mark.parametrize("decoration", [{}, {"gif": "stairs"}])
async def test_a_reply_nobody_asked_for_is_one_message_and_nothing_else(setup_dispatch, decoration):
    app, _, _ = await online_with(setup_dispatch, pile(**decoration), jev=FakeJev("reply", confidence=0.9))
    await say(app, 20, sender=OTHER, text="those stairs look bad")
    assert out(app) == ["forty steps\nand a rail"] and not reacted(app)
    assert not app.bot.of("sticker", GROUP) and not app.bot.of("gif", GROUP)


async def test_a_reply_he_was_asked_for_keeps_its_bubbles_and_reaction(setup_dispatch):
    app, _, _ = await online_with(setup_dispatch, pile(), jev=FakeJev("reply", confidence=0.9))
    await say(app, 20, sender=OTHER, text="@dombot how many stairs, and is there a rail?")
    assert out(app) == ["forty steps", "and a rail"] and reacted(app) == [20]


@pytest.mark.parametrize(("text", "username", "stops"), [
    ("@dombot STOP!", "dombot", True), ("ok dom that's enough", "", True), ("cállate", "", True),
    ("stop sign", "", False), ("@dombot stop the build", "dombot", False), ("", "", False),
])
def test_only_a_whole_message_asking_to_stop_is_a_stop(text, username, stops):
    assert restraint.stop_words(text, username) is stops


@pytest.mark.parametrize(("asked_for", "kept"), [(frozenset(), None), (frozenset({"sticker"}), "😂")])
def test_a_sticker_rides_along_only_when_asked_for(asked_for, kept):
    actions = Actions(bubbles=[Bubble(text="ha")], sticker="😂", react="👍")
    assert restraint.one_contribution(actions, asked_for).sticker == kept
    alone = Actions(sticker="😂", react="👍")
    assert restraint.one_contribution(alone).sticker == "😂" and restraint.one_contribution(alone).react is None
