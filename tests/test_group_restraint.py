"""Group restraint: Jev's action question and the reply turn both lean to silence in a group, and nowhere else."""

import json
from datetime import timedelta

import pytest

from dom.jev import JevUnavailable
from dom.memory import service
from dom.models import StoredMessage
from dom.presence import parse_habits
from dom.prompt import FRAME, FRAME_LAYERED
from test_agent import said
from test_dispatch import FakeJev, chatty_group, deliver, online_with, setup_dispatch  # noqa: F401  (the fixture)
from tghelpers import FRIEND, GROUP, NOW, OWNER, drain_dispatch, turn_requests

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
