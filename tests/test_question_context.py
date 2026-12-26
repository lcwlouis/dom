"""A reply to one bounded question is not free text to tell the owner, nor an invitation to ask again."""

from datetime import timedelta

import pytest

from dom import discretion
from test_agent import reply, said
from test_openers import always_try, ready_chat
from test_questions import OTHER, ask, delivered, press, ready, reports, source_change
from test_turn_effects import Model, use
from tghelpers import FRIEND, OWNER


async def test_a_pending_question_keeps_the_friends_words_out_of_elsewhere_even_after_settling(make_app):
    app = await ready(make_app)
    mind, now = app.dispatch.mind, app.dispatch.now
    first = "Sora went kayaking"
    aside = "Sora has an interview"
    assert await mind.add_happening(FRIEND, "friend_dm", "Sora", first, now())
    assert first in await mind.block_for(OWNER, "owner_dm", now())
    question, _ = await delivered(app)
    assert first not in await mind.block_for(OWNER, "owner_dm", now())
    assert await mind.add_happening(FRIEND, "friend_dm", "Sora", aside, now()) is None
    assert await mind.add_happening(OTHER, "friend_dm", "Kai", "Kai is walking", now())
    await press(app, question, 0)
    assert await mind.add_happening(FRIEND, "friend_dm", "Sora", aside, now()) is None
    assert "Kai is walking" in await mind.block_for(OWNER, "owner_dm", now())
    assert len(await reports(app)) == 1
    now.advance(minutes=11)
    block = await mind.block_for(OWNER, "owner_dm", now())
    assert first in block and aside not in block
    assert await mind.add_happening(FRIEND, "friend_dm", "Sora", "A new conversation", now())


@pytest.mark.parametrize("answered", [True, False])
async def test_a_question_report_does_not_prove_a_different_note_was_sent(make_app, answered):
    app = await ready(make_app)
    question, _ = await delivered(app)
    now = app.dispatch.now
    if answered:
        await press(app, question, 0)
    else:
        now.advance(hours=4)
        await app.dispatch.cross_chat.questions.expire()
    assert len(await reports(app)) == 1
    assert await app.store.owner_heard_from(FRIEND, now() - timedelta(days=1)) == (False, False)
    claim = await discretion.relay_state(app.store, FRIEND, now())
    assert not claim.told


@pytest.mark.parametrize("close", ["cancel", "source_edited", "deadline_before_sweep"])
async def test_a_friends_reply_in_progress_is_still_private_when_the_question_closes(make_app, close):
    app = await ready(make_app)
    question, _ = await delivered(app)
    now = app.dispatch.now
    questions = app.dispatch.cross_chat.questions
    if close == "cancel":
        await questions.cancel("Sora")
    elif close == "source_edited":
        await source_change(app, "edited")
        await press(app, question, 0)
    else:
        now.advance(hours=3, minutes=1)
    assert await app.store.question_pending(FRIEND, now())
    assert await app.dispatch.mind.add_happening(FRIEND, "friend_dm", "Sora", "Private aside", now()) is None
    assert "closed" in await questions.note(FRIEND)
    await questions.expire()
    now.advance(minutes=11)
    assert not await app.store.question_pending(FRIEND, now())
    assert "Private aside" not in await app.dispatch.mind.block_for(OWNER, "owner_dm", now())


async def test_cancelling_before_delivery_does_not_hold_back_a_friends_unrelated_message(make_app):
    app = await ready(make_app)
    await ask(app)
    await app.dispatch.cross_chat.questions.cancel("Sora")
    assert not await app.store.question_pending(FRIEND, app.dispatch.now())


async def test_a_waiting_question_is_no_reason_to_start_a_new_conversation(make_app):
    app = await ready(make_app)
    question, _ = await delivered(app)
    openers, now = always_try(app, enabled=False, friends=True)
    await ready_chat(app, FRIEND, msg_id=5001)
    now.advance(minutes=46)
    model = Model(reply(said("did you decide yet?")))
    use(app, model)
    assert await app.store.question_pending(FRIEND, now())
    assert not await openers._check_chat(FRIEND, "friend_dm", now())
    assert not model.requests and len(app.bot.of("send", FRIEND)) == 1
    await press(app, question, 0)
    now.advance(minutes=11)
    assert not await app.store.question_pending(FRIEND, now())
    assert await openers._check_chat(FRIEND, "friend_dm", now())
    assert len(model.requests) == 1
    assert "already closed" in model.requests[0]["messages"][1]["content"]
