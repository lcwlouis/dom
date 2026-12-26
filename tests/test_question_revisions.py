"""A question stays good while the owner's request says the same thing, whatever Dom does with its attachment, and a
question cancelled while Telegram is still taking it closes on the friend's screen too."""

import itertools
import json

import pytest
from aiogram.types import PhotoSize

from dom import contextual
from dom.telegram.handlers import handle_edited_message, handle_message
from test_agent import call, reply, said
from test_cross_chat import call_tool, process_ready
from test_questions import QUESTION, approve_card, press, ready, reports, shown, state, toast
from test_turn_effects import Model, restart, use
from tghelpers import FRIEND, OWNER, drain_dispatch, tg

ASKED_AT = itertools.count(900)  # the owner's message ids
CAPTION = "Ask Sora whether this place works"


def captioned(app, msg_id, caption, photo="menu"):
    picture = [PhotoSize(file_id=photo, file_unique_id=photo, width=1, height=1)]
    return tg(OWNER, OWNER, text=None, msg_id=msg_id, caption=caption, photo=picture).model_copy(
        update={"date": app.dispatch.now()})


async def ask_by_caption(app):
    """The owner asks in the caption of a photo; returns that message's id."""
    msg_id = next(ASKED_AT)
    args = {"chat": "Sora", "text": QUESTION, "reason": "Asked", "reply_by": "2026-01-01 15:00"}
    use(app, Model(reply(tool_calls=[call("message_chat", args)]), reply(said("Okay."))))
    await handle_message(app, captioned(app, msg_id, CAPTION))
    await drain_dispatch(app.dispatch)
    [question] = await app.store.live_questions()
    assert json.loads(question["source"])["versions"][0][0] == msg_id
    return msg_id


async def bookkeeping(app, msg_id):
    """What Dom does to an attachment by itself: describes it, then drops the kept file to make room."""
    await app.store.set_media_description(OWNER, msg_id, "A menu on a table.")
    assert await app.store.update_media(OWNER, msg_id, {"removed": True}, remove=("file", "bytes"))
    row = await app.store.get_message(OWNER, msg_id)
    assert row.updated_at is not None and row.text == CAPTION  # it still moves for those who read it


async def to_friend(app):
    await process_ready(app)  # the card reaches the owner
    await approve_card(app)
    [question] = await app.store.live_questions()
    assert question["state"] == "open"
    return question


@pytest.mark.parametrize("when", ["filed", "sent", "report_queued"])
async def test_attachment_bookkeeping_leaves_the_question_standing(make_app, when):
    app = await ready(make_app)
    msg_id = await ask_by_caption(app)
    if when == "filed":
        await bookkeeping(app, msg_id)
    question = await to_friend(app)
    if when == "sent":
        await bookkeeping(app, msg_id)
    await press(app, question, 0)
    assert toast(app) == "Got it. Only “Yes” goes back."
    if when == "report_queued":
        await bookkeeping(app, msg_id)
    assert await reports(app) == [f"Sora answered: Yes\nYour question: {QUESTION}"]


async def test_the_deadline_is_still_reported_after_attachment_bookkeeping(make_app):
    app = await ready(make_app)
    msg_id = await ask_by_caption(app)
    await to_friend(app)
    await bookkeeping(app, msg_id)
    app.dispatch.now.advance(hours=4)
    assert await reports(app) == [f"No confirmed answer from Sora.\nYour question: {QUESTION}"]


async def change(app, msg_id, how):
    """What the owner can do to the request, each with Dom's own bookkeeping around it."""
    await bookkeeping(app, msg_id)
    if how == "removed":
        await app.store.record_message_delete(str(OWNER), [msg_id])
    elif how == "another_photo":
        await handle_edited_message(app, captioned(app, msg_id, CAPTION, photo="other"))
    else:
        await handle_edited_message(app, captioned(app, msg_id, "Never mind"))
        if how == "edited_back":
            await handle_edited_message(app, captioned(app, msg_id, CAPTION))
    await drain_dispatch(app.dispatch)


@pytest.mark.parametrize("how", ["edited", "edited_back", "another_photo", "removed"])
@pytest.mark.parametrize("when", ["filed", "sent"])
async def test_a_real_change_to_the_request_still_ends_the_question(make_app, how, when):
    app = await ready(make_app)
    msg_id = await ask_by_caption(app)
    if when == "filed":
        await change(app, msg_id, how)
        await process_ready(app)
        await approve_card(app)
        assert not app.bot.of("send", FRIEND)
        [report] = await reports(app)
        assert report.startswith("Your question to Sora didn't go out (the message you asked it in was changed")
        return
    question = await to_friend(app)
    await change(app, msg_id, how)
    await press(app, question, 0)
    assert toast(app) == "This question is closed."
    [report] = await reports(app)
    assert report.startswith("I stopped waiting on Sora")


async def test_a_request_already_edited_when_stamped_is_judged_by_its_edits_alone(make_app):
    app = await ready(make_app)
    msg_id = await ask_by_caption(app)
    [question] = await app.store.live_questions()
    thread = json.loads(question["source"])["thread"]
    await handle_edited_message(app, captioned(app, msg_id, "Does this place work?"))  # edited once, then stamped
    edited = await app.store.get_message(OWNER, msg_id)
    words = await app.store.pac_read(lambda conn: contextual._message(conn, OWNER, msg_id))
    stamp = contextual.RequestStamp(OWNER, thread, ((
        msg_id, words["id"], words["reply_to_msg_id"], words["revision"], contextual.RequestStamp.digest(edited.text)),))
    await app.store.set_media_description(OWNER, msg_id, "A menu on a table.")
    assert await app.store.pac_read(stamp.stands)
    await handle_edited_message(app, captioned(app, msg_id, "No"))
    await handle_edited_message(app, captioned(app, msg_id, "Does this place work?"))
    assert not await app.store.pac_read(stamp.stands)


async def test_a_message_edited_before_revisions_were_counted_is_still_caught(make_app):
    """A stamp kept from an earlier release holds the old timestamp; an edit made then left no revision behind."""
    app = await ready(make_app)
    msg_id = await ask_by_caption(app)
    [question] = await app.store.live_questions()
    source = json.loads(question["source"])
    stamp = contextual.RequestStamp(OWNER, source["thread"], tuple(map(tuple, source["versions"])))
    await bookkeeping(app, msg_id)
    assert await app.store.pac_read(stamp.stands)
    # As an older release left an edit and edit-back: the same words, marked edited, nothing counted.
    await app.store.pac_tx(lambda conn: conn.execute(
        "UPDATE messages SET is_edited = 1, updated_at = '2026-01-01T12:00:00+00:00' WHERE chat_id = ? AND msg_id = ?",
        (str(OWNER), msg_id)))
    assert not await app.store.pac_read(stamp.stands)


# --- cancelled while Telegram is taking the message ---

def cancel_during_the_write(app, monkeypatch, then=None):
    """The owner's cancel lands after the send is claimed and before Telegram confirms it; `then` may fail the send."""
    real = app.bot.send_message
    cancelled = []

    async def send(chat_id, text, **kw):
        if chat_id == FRIEND:
            said_so = await call_tool(app, "owner_dm", OWNER, "between_chats", action="cancel_question", chat="Sora")
            assert said_so.startswith("Stopped waiting on Sora")
            cancelled.append(chat_id)
            if then is not None:
                raise then
        return await real(chat_id, text, **kw)

    monkeypatch.setattr(app.bot, "send_message", send)
    return cancelled


def row(app):
    return dict(app.store._conn.execute("SELECT * FROM questions").fetchone())


async def test_a_cancel_during_the_send_closes_the_buttons_once_it_is_confirmed(make_app, monkeypatch):
    app = await ready(make_app)
    await ask_by_caption(app)
    cancelled = cancel_during_the_write(app, monkeypatch)
    await process_ready(app)
    await approve_card(app)
    assert cancelled == [FRIEND] and len(app.bot.of("send", FRIEND)) == 1
    [item] = await app.store.cross_chat_items()
    assert item["status"] == "sent"
    question = row(app)
    assert question["state"] == "cancelled" and question["message_id"] == item["sent_msg_id"] is not None
    assert shown(app) == [["Closed"]]
    assert app.bot.of("markup", FRIEND)[-1][2] == item["sent_msg_id"]

    await press(app, question, 0)
    assert toast(app) == "This question is closed."
    app.dispatch.now.advance(hours=4)
    assert await reports(app) == [] and (await state(app, question))["answer"] is None
    assert len(app.bot.of("send", FRIEND)) == 1 and len(app.bot.of("markup", FRIEND)) == 1


async def test_buttons_still_owed_are_closed_after_a_restart(make_app, monkeypatch):
    app = await ready(make_app)
    await ask_by_caption(app)
    cancel_during_the_write(app, monkeypatch)
    with monkeypatch.context() as patch:  # the process ends before the worker gets to the buttons
        async def not_yet():
            return None

        patch.setattr(app.dispatch.cross_chat.questions, "redraw", not_yet)
        await process_ready(app)
        await approve_card(app)
    assert not app.bot.of("markup", FRIEND)
    restart(app, Model(), minutes=1)
    await app.dispatch.cross_chat.reconcile()
    await process_ready(app)
    assert shown(app) == [["Closed"]] and len(app.bot.of("send", FRIEND)) == 1


async def test_a_cancelled_send_that_is_never_confirmed_stays_quiet(make_app, monkeypatch):
    app = await ready(make_app)
    await ask_by_caption(app)
    cancel_during_the_write(app, monkeypatch, then=TimeoutError())
    await process_ready(app)
    await approve_card(app)
    app.dispatch.now.advance(hours=4)
    assert await reports(app) == [] and not app.bot.of("markup", FRIEND)
    assert row(app)["state"] == "cancelled" and row(app)["message_id"] is None


async def test_a_deadline_that_passes_during_the_send_closes_it_and_says_so_once(make_app, monkeypatch):
    app = await ready(make_app)
    await ask_by_caption(app)
    real = app.bot.send_message

    async def slow(chat_id, text, **kw):
        if chat_id == FRIEND:
            app.dispatch.now.advance(hours=4)
        return await real(chat_id, text, **kw)

    monkeypatch.setattr(app.bot, "send_message", slow)
    await process_ready(app)
    await approve_card(app)
    assert await reports(app) == [f"No confirmed answer from Sora.\nYour question: {QUESTION}"]
    assert shown(app) == [["Closed"]] and row(app)["state"] == "expired"
