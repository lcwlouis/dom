"""Group restraint: Jev's action question and the reply turn both lean to silence in a group, and nowhere else."""

import asyncio
import json
from datetime import timedelta

import pytest
from aiogram.types import MessageOriginHiddenUser, Voice

from dom import restraint, turn_log
from dom.actions import Actions, Bubble
from dom.dispatch import _reply_json
from dom.jev import JevUnavailable
from dom.memory import service
from dom.models import StoredMessage
from dom.presence import parse_habits
from dom.prompt import FRAME, FRAME_LAYERED
from test_agent import said
from test_dispatch import FakeJev, chatty_group, deliver, online_with, setup_dispatch  # noqa: F401  (the fixture)
from test_gifs import StubGifs, animation_bot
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
        GROUP, "group", None, None, [], clock() + timedelta(minutes=10), 0, False, parse_habits(""), opener="chat",
    )
    assert NOTE not in turn_text(app)


@pytest.mark.parametrize("frame", [FRAME, FRAME_LAYERED])
def test_both_frames_keep_the_tone_natural(frame):
    assert "A practical answer can stand alone" in frame
    assert "punchline" in frame and "without mimicking" in frame and "humour" in frame
    assert "first goodbye" in frame and "already said goodbye" in frame and "a group winding down" in frame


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


@pytest.mark.parametrize("jev", [None, FakeJev("reply", confidence=0.7)])
async def test_an_answered_invitation_does_not_follow_him_through_a_group_discussion(setup_dispatch, jev):
    # The voice benchmark starts at composition. This is the routing decision before it.
    app, _, clock = await online_with(setup_dispatch, YES, jev=jev)
    await seed(
        app, clock, (10, OTHER, "ridge loop or the flat one for saturday?", 6),
        (11, FRIEND, "Dom, you pick a side", 5), (12, "dom", "ridge loop. worth it for the view", 4),
        (13, OTHER, "my knees have filed a complaint", 3),
    )
    await say(app, 20, sender=FRIEND, text="flat is fine but then there is nothing to look at")
    assert not out(app) and not reacted(app) and not turn_requests(app)
    assert (await app.store.get_unread(GROUP))[0] == 0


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
    "Dom, calm down. Let us sort this out.", "not funny today, Dom. stop.", "Dom, stop, we've got it",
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
    ("Dom, calm down", "", True), ("Dominic, give it a rest lah", "", True), ("keep calm and stop by", "", False),
    ("Dom, calm down — let us handle it", "", True), ("@dombot stop. Leave it to us.", "dombot", True),
    ("Dom, chill out, we’ve got this.", "", True), ("Dom, calm down. And tell us the time", "", False),
    ("Please don't stop", "", False), ("Dom, stop. What time is it?", "", False),
    ("we've got this", "", False), ("Dom, calm down. Let us sort this out tomorrow at 8.", "", False),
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


# --- A stop takes back what has not gone out yet ------------------------------------------------------------------------

LATER = 6000  # ids above the fake bot's own (from 5000): said after what Dom has just sent


def two_bubbles(**extra):
    return json.dumps({"bubbles": [{"text": "one"}, {"text": "two"}], **extra})


async def mid_send(setup_dispatch, monkeypatch, *replies, ask="@dombot tell us about the gates"):
    """Dom is asked, and his first bubble waits at Telegram until `release` is set."""
    app, dispatch, _ = await online_with(setup_dispatch, *replies, jev=FakeJev("reply", confidence=0.9))
    animation_bot(app)
    app.gifs = StubGifs()
    delivering, release = asyncio.Event(), asyncio.Event()
    send = app.bot.send_message

    async def hold_first(chat, text, **options):
        delivering.set()
        await release.wait()
        return await send(chat, text, **options)

    monkeypatch.setattr(app.bot, "send_message", hold_first)
    await handle_message(app, now_tg(app, msg_id=20, text=ask))
    await asyncio.wait_for(delivering.wait(), timeout=2)
    return app, dispatch, release


def to_dom(app, msg_id=5001):
    reply = tg(msg_id=msg_id, text="one")
    return reply.model_copy(update={"from_user": reply.from_user.model_copy(update={"id": app.bot_id, "is_bot": True})})


@pytest.mark.parametrize(("stop", "replying"), [
    ("@dombot stop", False), ("Dom, calm down", False), ("Dominic, knock it off", False), ("not funny today", False),
    ("enough", False), ("stop", False), ("calm down", False), ("stop", True),
    ("Dom, calm down. Let us sort this out.", False),
])
async def test_a_stop_between_bubbles_drops_the_rest_and_the_gif(setup_dispatch, monkeypatch, stop, replying):
    app, dispatch, release = await mid_send(setup_dispatch, monkeypatch, two_bubbles(gif="stairs"))
    await handle_message(app, now_tg(
        app, msg_id=LATER, sender=OTHER, text=stop, reply_to=to_dom(app) if replying else None,
    ))
    release.set()
    await asyncio.wait_for(drain_dispatch(dispatch), timeout=2)
    assert out(app) == ["one"] and not app.bot.of("animation", GROUP)
    assert (await app.store.get_unread(GROUP))[0] == 0 and not await app.store.pending_sends(GROUP)
    assert len(turn_requests(app)) == 1


@pytest.mark.parametrize("talk", ["the south one is nicer", "we should stop by the shop", "不要停"])
async def test_other_talk_between_bubbles_leaves_the_reply_whole(setup_dispatch, monkeypatch, talk):
    app, dispatch, release = await mid_send(setup_dispatch, monkeypatch, two_bubbles(gif="stairs"), YES)
    await handle_message(app, now_tg(app, msg_id=LATER, sender=OTHER, text=talk))
    release.set()
    await asyncio.wait_for(drain_dispatch(dispatch), timeout=2)
    assert out(app)[:2] == ["one", "two"] and app.bot.of("animation", GROUP)


@pytest.mark.parametrize("stop", ["@dombot stop", "Dom, calm down", "Dominic, enough"])
@pytest.mark.parametrize("topic", [None, 7])
async def test_a_stop_in_another_topic_takes_nothing_back(setup_dispatch, monkeypatch, stop, topic):
    app, dispatch, release = await mid_send(setup_dispatch, monkeypatch, two_bubbles(), YES)
    where = {} if topic is None else {"message_thread_id": topic, "is_topic_message": True}
    await handle_message(app, now_tg(app, msg_id=LATER, sender=OTHER, text=stop, **where))
    release.set()
    await asyncio.wait_for(drain_dispatch(dispatch), timeout=2)
    assert out(app) == (["one"] if topic is None else ["one", "two"])


async def test_a_stop_while_he_types_takes_the_reaction_too(setup_dispatch, monkeypatch):
    app, dispatch, _ = await online_with(setup_dispatch, pile(), jev=FakeJev("reply", confidence=0.9))
    noted, release = asyncio.Event(), asyncio.Event()
    begin = app.store.begin_send

    async def hold(*args, **kwargs):
        noted.set()
        await release.wait()
        return await begin(*args, **kwargs)

    monkeypatch.setattr(app.store, "begin_send", hold)
    await handle_message(app, now_tg(app, msg_id=20, text="@dombot how many stairs?"))
    await asyncio.wait_for(noted.wait(), timeout=2)
    await handle_message(app, now_tg(app, msg_id=21, sender=OTHER, text="Dom, calm down"))
    release.set()
    await asyncio.wait_for(drain_dispatch(dispatch), timeout=2)
    assert not out(app) and not reacted(app) and not await app.store.pending_sends(GROUP)


@pytest.mark.parametrize(("said_after", "reacts"), [("Dom, calm down", False), ("nice one", True)])
async def test_a_reaction_not_yet_sent_is_dropped_by_a_stop(setup_dispatch, said_after, reacts):
    app, dispatch, _ = await online_with(setup_dispatch, jev=FakeJev("ignore", confidence=0.9))
    await say(app, 20, sender=OTHER, text="passed my test")
    await say(app, 21, sender=FRIEND, text=said_after)
    await dispatch._perform_reaction(GROUP, 20, "👍", None)
    assert bool(reacted(app)) == reacts


@pytest.mark.parametrize(("said_after", "wanted"), [("enough", False), ("nice", True)])
async def test_media_still_being_made_is_dropped_by_a_stop(setup_dispatch, monkeypatch, said_after, wanted):
    app, dispatch, _ = await online_with(
        setup_dispatch, json.dumps({"bubbles": [{"text": "listen"}], "voice": "forty steps"}),
        jev=FakeJev("ignore", confidence=0.9),
    )
    queued = []

    async def made(*args, **kwargs):
        queued.append(args[-1])  # still_wanted, asked right up to the send

    async def keeps(chat_id, scope, actions, *args, **kwargs):
        return actions

    monkeypatch.setattr("dom.telegram.executor.deliver_studio", made)
    monkeypatch.setattr(dispatch, "_screen_studio", keeps)
    dispatch.jev = FakeJev("reply", confidence=0.9)
    await say(app, 20, sender=OTHER, text="@dombot say it")
    dispatch.jev = FakeJev("ignore", confidence=0.9)
    assert await queued[0]() is True
    await say(app, LATER, sender=FRIEND, text=said_after)
    assert await queued[0]() is wanted


@pytest.mark.parametrize(("said_after", "resent"), [("Dom, calm down", []), ("ok then", ["the rest of it"])])
async def test_the_unsent_rest_of_a_cut_off_reply_is_dropped_by_a_stop(setup_dispatch, said_after, resent):
    app, dispatch, _ = await online_with(setup_dispatch, jev=None)
    await seed(app, dispatch.now, (10, OTHER, "@dombot what happened", 1), (11, FRIEND, said_after, 0))
    await app.store.begin_send(GROUP, None, 10, at=dispatch.now(), reply_json=_reply_json(
        Actions(bubbles=[Bubble(text="the rest of it")]), pac_turn=None, follow_ups=[], memory_check=None,
    ))
    await dispatch._reconcile_sends(GROUP)
    assert out(app) == resent and not await app.store.pending_sends(GROUP)


# --- The owner's own request has priority, and only their own -----------------------------------------------------------


@pytest.mark.parametrize(("action", "text"), [
    ("ignore", "Dom can you check the gate times"), ("react", "@dombot remind us about the gate"),
    ("ignore", "Dominic please sum that up"), ("react", "Dom, which gate"),
])
async def test_the_owners_ask_is_answered_whatever_triage_made_of_it(setup_dispatch, action, text):
    app, _, _ = await after_his_say(setup_dispatch, YES, jev=FakeJev(action, confidence=0.99))
    await say(app, 20, sender=OWNER, text=text)
    assert out(app) == ["yes"] and not reacted(app)


@pytest.mark.parametrize("said_by", [
    {"sender": OTHER, "text": "Dom, which gate"},  # another member: triage's verdict stands
    {"sender": OWNER, "text": "which gate though"},  # the owner, not asking him
    {"sender": OWNER, "text": "Dom would know which gate"},
    {"sender": OWNER, "text": "Dom, which gate", "forward_origin": "forwarded"},
])
async def test_nobody_else_and_no_ordinary_owner_talk_overrides_triage(setup_dispatch, said_by):
    if said_by.get("forward_origin"):
        said_by = {**said_by, "forward_origin": MessageOriginHiddenUser(date=NOW, sender_user_name="Sam")}
    app, _, _ = await after_his_say(setup_dispatch, YES, jev=FakeJev("ignore", confidence=0.99))
    await say(app, 20, **said_by)
    assert not out(app) and not reacted(app) and not turn_requests(app)


async def test_the_owners_ask_is_not_passed_on_to_the_next_person(setup_dispatch):
    app, dispatch, _ = await after_his_say(setup_dispatch, YES, said("again"), jev=FakeJev("ignore", confidence=0.99))
    await say(app, 20, sender=OWNER, text="Dom, which gate")
    await say(app, LATER, sender=OTHER, text="which one indeed?")
    assert out(app) == ["yes"] and len(turn_requests(app)) == 1


@pytest.mark.parametrize("stop", ["Dom, stop", "Dom, calm down"])
async def test_the_owners_stop_is_still_a_stop(setup_dispatch, stop):
    app, _, _ = await after_his_say(setup_dispatch, YES, jev=FakeJev("reply", confidence=0.99))
    await say(app, 20, sender=OWNER, text=stop)
    assert not out(app) and not reacted(app) and not turn_requests(app)


# --- Four people, one point, seven things Dom wants to say --------------------------------------------------------------

BURST = [(OTHER, "that queue was unreal"), (FRIEND, "forty minutes"), (OWNER, "never again"), (444, "lol same")]


def seven():
    return json.dumps({
        "react": "😂", "gif": "queue",
        "bubbles": [{"text": t} for t in ("ha", "brutal", "forty?", "classic", "rip")],
    })


@pytest.mark.parametrize("asked", [False, True])
async def test_a_burst_from_four_people_draws_one_message_unless_the_owner_asks(setup_dispatch, asked):
    app, _, _ = await online_with(
        setup_dispatch, seven(), said("the early one"), jev=FakeJev("reply", confidence=0.75),
    )
    animation_bot(app)
    app.gifs = StubGifs()
    for index, (sender, text) in enumerate(BURST):
        if asked and sender == OWNER:
            text = "Dom, which one should we take instead?"
        await say(app, LATER + index, sender=sender, text=text)
    first, *rest = out(app)  # the five lines it wrote go out as one message, once
    assert all(word in first for word in ("ha", "brutal", "forty?", "classic", "rip"))
    assert rest == (["the early one"] if asked else [])
    assert not reacted(app) and not app.bot.of("animation", GROUP)
    assert len(turn_requests(app)) == 1 + asked


# --- A reply between two other people (dom.restraint.between_others) ----------------------------------------------------


def line(msg_id, who, text, reply_to=None):
    """A window row: `who` is "dom" or a sender id."""
    dom = who == "dom"
    return StoredMessage(
        chat_id=str(GROUP), msg_id=msg_id, text=text, reply_to_msg_id=reply_to, role="assistant" if dom else "user",
        is_bot=dom, sender_user_id=None if dom else who, visibility_scope=f"chat:{GROUP}",
        created_at=(NOW - timedelta(minutes=1)).isoformat(),
    )


def between(*rows, unread=1):
    """`between_others` of the last row, with where Dom stands worked out as the dispatcher does."""
    at = restraint.standing(rows, rows[-1], unread=unread, now=NOW, username="dombot")
    return restraint.between_others(rows[-1], rows, at, unread=unread, username="dombot")


WALK = line(10, OTHER, "anyone up for the walk")
ANSWER = line(11, FRIEND, "me, at nine", 10)


def voiced(row, transcript):
    """`row` as a voice note: no text of its own, and what was said written to its description."""
    media = json.dumps({"kind": "voice", "description": transcript})
    return row.model_copy(update={"text": "", "media_json": media})


CLIP = ANSWER.model_copy(update={"text": "", "media_json": json.dumps({
    "kind": "video_note", "description": "A man talks. Its sound could not be transcribed.",
    "watched": {"sound": "not transcribed"},
})})


@pytest.mark.parametrize("newest", [ANSWER, voiced(ANSWER, "me, at nine")], ids=["typed", "voice note"])
def test_a_reply_to_someone_else_is_between_them(newest):
    assert between(WALK, newest) is True


@pytest.mark.parametrize(("rows", "unread"), [
    pytest.param([line(10, "dom", "the north gate is shut"), line(11, FRIEND, "fine by me", 10)], 1, id="to Dom"),
    pytest.param([line(10, FRIEND, "nine then"), line(11, FRIEND, "or ten", 10)], 1, id="to their own"),
    pytest.param([WALK, line(11, FRIEND, "me, at nine", 4)], 1, id="not in the window"),
    pytest.param([WALK, line(11, FRIEND, "even dom would come", 10)], 1, id="has his name"),
    pytest.param([WALK, line(11, FRIEND, "@dombot are you in", 10)], 1, id="tags him"),
    pytest.param(
        [WALK, line(11, "dom", "your guess: how many steps?"), line(12, FRIEND, "forty", 10)], 1, id="invited answer",
    ),
    pytest.param(
        [WALK, line(11, FRIEND, "which gate"), line(12, "dom", "the north one"), line(13, FRIEND, "told you", 10)],
        1, id="the person he answered carries on",
    ),
    pytest.param(
        [WALK, line(11, OTHER, "@dombot when does it open"), line(12, FRIEND, "me too", 10)], 2,
        id="an ask nobody has looked at",
    ),
    pytest.param([WALK, line(11, FRIEND, "me, at nine")], 1, id="no reply at all"),
    pytest.param([WALK, voiced(ANSWER, "even dom would come")], 1, id="says his name in a voice note"),
    pytest.param(
        [WALK, line(11, OTHER, "does anyone know the gate code"), line(12, FRIEND, "me, at nine", 10)], 2,
        id="more than one message unread",
    ),
    pytest.param([WALK, voiced(ANSWER, None)], 1, id="a voice note nobody could transcribe"),
    pytest.param([voiced(WALK, None), ANSWER], 1, id="to a voice note nobody could transcribe"),
    pytest.param([WALK, CLIP], 1, id="a clip whose speech could not be transcribed"),
    pytest.param([voiced(WALK, "dom, anyone up for the walk"), ANSWER], 1, id="to a voice note that names him"),
    pytest.param(
        [line(10, OTHER, "@dombot when does it open"), line(11, "dom", "at nine", 10),
         line(12, FRIEND, "and when does it close", 10)], 1, id="joins someone's question to him",
    ),
    pytest.param([WALK, ANSWER.model_copy(update={"is_bot": True})], 1, id="from a bot"),
    pytest.param([WALK.model_copy(update={"is_bot": True}), ANSWER], 1, id="to a bot"),
])
def test_what_is_not_between_others(rows, unread):
    assert between(*rows, unread=unread) is False


async def between_friends(setup_dispatch, monkeypatch, mode, jev=None):
    """OTHER's message is in the window, `group_rule` is at `mode`, and what the turns log is collected."""
    jev = jev or FakeJev("reply")
    app, _, clock = await online_with(setup_dispatch, YES, jev=jev)
    app.config = app.config.model_copy(update={"dispatch": app.config.dispatch.model_copy(update={"group_rule": mode})})
    await seed(app, clock, (10, OTHER, "anyone up for the walk", 3))
    events = []
    monkeypatch.setattr(turn_log, "event", lambda kind, **facts: events.append((kind, facts)))
    return app, jev, events


async def answer_other(app, text="me, at nine"):
    await say(app, 20, sender=FRIEND, text=text, reply_to=tg(msg_id=10, sender=OTHER, text="anyone up for the walk"))


def asked(jev, question):
    return [questions for _, questions in jev.calls if question in questions]


def group_rule(events):
    return [facts for kind, facts in events if kind == "group_rule"]


async def test_watch_still_asks_the_model(setup_dispatch, monkeypatch):
    app, jev, events = await between_friends(setup_dispatch, monkeypatch, "watch")
    await answer_other(app)
    assert out(app) == ["yes"] and len(asked(jev, "action")) == 1
    assert group_rule(events) == [{"mode": "watch", "quiet": True}]


async def test_off_records_nothing(setup_dispatch, monkeypatch):
    app, jev, events = await between_friends(setup_dispatch, monkeypatch, "off")
    await answer_other(app)
    assert out(app) == ["yes"] and len(asked(jev, "action")) == 1 and not group_rule(events)


@pytest.mark.parametrize("pings", ["off", "shadow"])
async def test_on_stays_quiet_without_asking(setup_dispatch, monkeypatch, pings):
    app, jev, events = await between_friends(setup_dispatch, monkeypatch, "on")
    app.config = app.config.model_copy(update={
        "between_chats": app.config.between_chats.model_copy(update={"pings": pings}),
    })
    await answer_other(app)
    assert not asked(jev, "action") and not turn_requests(app)
    assert not out(app) and not reacted(app)
    assert (await app.store.get_unread(GROUP))[0] == 0
    assert group_rule(events) == [{"mode": "on", "quiet": True}]


async def test_on_still_asks_when_the_owner_could_be_pinged(setup_dispatch, monkeypatch):
    """The ping is still the model's to judge; only whether Dom speaks is not asked."""
    class Wanted(FakeJev):
        async def decide(self, state, questions):
            answers = await super().decide(state, questions)
            if "for_owner" not in questions:
                return answers
            return {**answers, "for_owner": {"type": "choice", "choice": "asking", "confidence": 1}}

    app, jev, _ = await between_friends(setup_dispatch, monkeypatch, "on", jev=Wanted("reply"))
    noticed = []

    async def names(msg, scope):
        return "Rowan"

    async def notice(msg, verdict):
        noticed.append(verdict)

    monkeypatch.setattr(app.dispatch, "_owner_names", names)
    monkeypatch.setattr(app.dispatch.cross_chat, "noticed", notice)
    await answer_other(app, text="is rowan coming to this")
    [questions] = asked(jev, "for_owner")
    assert "Rowan" in questions["for_owner"]["instructions"] and not asked(jev, "action")
    assert [verdict.confident_owner_call for verdict in noticed] == ["asking"]
    assert not out(app) and not turn_requests(app)


async def test_on_keeps_quiet_when_the_ping_check_is_down(setup_dispatch, monkeypatch):
    app, jev, _ = await between_friends(
        setup_dispatch, monkeypatch, "on", jev=FakeJev(failure=JevUnavailable("down")),
    )
    await answer_other(app)
    assert asked(jev, "for_owner") and not asked(jev, "action")
    assert not out(app) and not turn_requests(app)


async def test_on_still_asks_about_a_reply_that_names_him(setup_dispatch, monkeypatch):
    app, jev, events = await between_friends(setup_dispatch, monkeypatch, "on")
    await answer_other(app, text="only if dom maps the route")
    assert len(asked(jev, "action")) == 1 and out(app) == ["yes"]
    assert group_rule(events) == [{"mode": "on", "quiet": False}]


@pytest.mark.parametrize(("mode", "calls"), [("watch", 1), ("on", 0)])
async def test_a_group_turn_with_no_arrival_verdict_follows_the_rule_too(setup_dispatch, monkeypatch, mode, calls):
    app, jev, events = await between_friends(setup_dispatch, monkeypatch, mode)
    await app.store.record_new_message(line(20, FRIEND, "me, at nine", 10))
    await app.dispatch._decide(GROUP)
    await drain_dispatch(app.dispatch)
    assert len(asked(jev, "action")) == calls
    assert bool(out(app)) == bool(calls)
    assert group_rule(events) == [{"mode": mode, "quiet": True}]
    assert (await app.store.get_unread(GROUP))[0] == 0


async def test_the_row_in_the_window_is_judged_over_the_one_read_before_it(setup_dispatch):
    """The newest message is read before its voice note is transcribed; the window read afterwards has the transcript."""
    app, _, _ = await online_with(setup_dispatch, jev=FakeJev())
    early = voiced(ANSWER, None)
    assert await app.dispatch._between_others(GROUP, "group", early, [WALK, early], 1) is False  # nobody heard it
    assert await app.dispatch._between_others(GROUP, "group", early, [WALK, voiced(ANSWER, "me, at nine")], 1) is True
    assert await app.dispatch._between_others(GROUP, "group", early, [WALK, voiced(ANSWER, "dom, map it")], 1) is False


async def test_a_voice_note_that_cannot_be_transcribed_is_still_asked_about(setup_dispatch, monkeypatch):
    app, jev, events = await between_friends(setup_dispatch, monkeypatch, "on")

    class Deaf:
        async def describe(self, media, *, request):
            return None

    app.media_describer = Deaf()
    await handle_message(app, now_tg(
        app, msg_id=20, sender=FRIEND, text=None, voice=Voice(file_id="f", file_unique_id="u", duration=2),
        reply_to=tg(msg_id=10, sender=OTHER, text="anyone up for the walk"),
    ))
    await drain_dispatch(app.dispatch)
    assert len(asked(jev, "action")) == 1 and group_rule(events)[-1] == {"mode": "on", "quiet": False}


@pytest.mark.parametrize("arrives", [True, False], ids=["on arrival", "in a turn with no arrival verdict"])
async def test_an_earlier_unread_question_is_not_dropped_with_the_reply_after_it(setup_dispatch, monkeypatch, arrives):
    app, jev, events = await between_friends(setup_dispatch, monkeypatch, "on")
    await app.store.record_new_message(line(19, OTHER, "does anyone know the gate code"))
    if arrives:
        await answer_other(app)
    else:
        await app.store.record_new_message(line(20, FRIEND, "me, at nine", 10))
        await app.dispatch._decide(GROUP)
        await drain_dispatch(app.dispatch)
    assert group_rule(events)[-1] == {"mode": "on", "quiet": False}
    assert len(asked(jev, "action")) == 1 and out(app) == ["yes"]


async def test_a_voice_note_naming_him_is_judged_once_it_is_transcribed(setup_dispatch, monkeypatch):
    app, jev, events = await between_friends(setup_dispatch, monkeypatch, "on")
    release = asyncio.Event()

    class Describer:
        async def describe(self, media, *, request):
            await release.wait()
            return "only if dom maps the route"

    app.media_describer = Describer()
    await handle_message(app, now_tg(
        app, msg_id=20, sender=FRIEND, text=None, voice=Voice(file_id="f", file_unique_id="u", duration=2),
        reply_to=tg(msg_id=10, sender=OTHER, text="anyone up for the walk"),
    ))
    for _ in range(50):  # the arrival has read the message and is waiting for the transcript
        await asyncio.sleep(0)
    assert not jev.calls
    release.set()
    await drain_dispatch(app.dispatch)
    assert len(asked(jev, "action")) == 1 and out(app) == ["yes"]
    assert group_rule(events) == [{"mode": "on", "quiet": False}]


@pytest.mark.parametrize("arrives", [True, False], ids=["on arrival", "in a turn with no arrival verdict"])
async def test_a_rule_that_fails_leaves_the_model_asked(setup_dispatch, monkeypatch, arrives):
    app, jev, events = await between_friends(setup_dispatch, monkeypatch, "on")

    def broken(*args, **kwargs):
        raise ValueError("a bad row")

    monkeypatch.setattr(restraint, "between_others", broken)
    if arrives:
        await answer_other(app)
    else:
        await app.store.record_new_message(line(20, FRIEND, "me, at nine", 10))
        await app.dispatch._decide(GROUP)
        await drain_dispatch(app.dispatch)
    assert len(asked(jev, "action")) == 1 and out(app) == ["yes"]
    assert not group_rule(events)
