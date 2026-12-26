"""The owner asks one friend and gets one bounded answer back (dom.questions): the whole path through the tool, the card,
the delivery worker, the friend's tap or exact reply, and the report, with the ways it must refuse."""

import json
from datetime import timedelta

import pytest

from dom import pings
from dom.telegram.convert import to_incoming
from dom.telegram.handlers import handle_callback, handle_message
from test_cross_chat import approve_chat, call_tool, process_ready
from test_owner_controls import callback
from tghelpers import FRIEND, GROUP, OWNER, drain_dispatch, ref, rev, tg

OTHER = 333
QUESTION = "Dinner on Friday at 7 pm?"
BY = "2026-01-01 15:00"  # the test clock starts at 12:00 UTC on 1 Jan


async def ready(make_app):
    app = make_app()
    await approve_chat(app, FRIEND, "Sora")
    await approve_chat(app, OTHER, "Kai")
    await app.store.resolve_person(OWNER, None, "Rowan")
    return app


async def ask(app, chat="Sora", text=QUESTION, reply_by=BY, **args):
    return await call_tool(app, "owner_dm", OWNER, "message_chat", chat=chat, text=text, reason="He asked",
                           reply_by=reply_by, **args)


async def approve_card(app):
    [card] = await app.proposals.pending()
    query = callback(app, OWNER, f"prop:yes:{ref(app, 'p', card['id'])}:{rev(app, card['id'])}")
    await handle_callback(app, query)
    await process_ready(app)


async def delivered(app, **args):
    """Ask, approve the card and let it go: returns the question and the message the friend got."""
    reply = await ask(app, **args)
    assert not reply.startswith("error:"), reply
    await process_ready(app)  # the card reaches the owner
    await approve_card(app)
    [question] = await app.store.live_questions()
    [sent] = app.bot.of("send", question["chat_id"])
    return question, sent


def press(app, question, key, *, sender=FRIEND, chat=FRIEND, message_id=None):
    message = tg(chat_id=chat, sender=999, msg_id=message_id or question["message_id"], text="q")
    return handle_callback(app, callback(app, sender, f"q:{question['id']}:{key}", message))


def toast(app):
    return app.bot.of("answer")[-1][2]


async def reports(app):
    await process_ready(app)
    return [call[2] for call in app.bot.of("send", OWNER) if "Your question" in call[2]]


async def friend_says(app, question, text, *, reply=True, msg_id=70, sender=FRIEND):
    quoted = tg(chat_id=FRIEND, sender=999, msg_id=question["message_id"], text="q") if reply else None
    await handle_message(app, tg(chat_id=FRIEND, sender=sender, text=text, msg_id=msg_id, reply_to=quoted))
    await drain_dispatch(app.dispatch)


async def state(app, question):
    return app.store._conn.execute("SELECT state, answer FROM questions WHERE id = ?", (question["id"],)).fetchone()


async def test_ask_approve_tap_returns_only_the_choice_once(make_app):
    app = await ready(make_app)
    await ask(app, times=["8 pm"])
    await process_ready(app)
    [card] = app.bot.of("send", OWNER)
    assert QUESTION in card[2] and "Yes, No, Maybe, 8 pm" in card[2] and "Thu 1 Jan, 15:00" in card[2]
    assert not app.bot.of("send", FRIEND)
    assert await app.store.question_pending(FRIEND, app.dispatch.now()) is False  # not sent yet
    await approve_card(app)
    [question] = await app.store.live_questions()
    [sent] = app.bot.of("send", FRIEND)
    assert sent[2].startswith(QUESTION) and "goes back to Rowan" in sent[2]
    assert [[b.text for b in row] for row in sent[3]["reply_markup"].inline_keyboard] == [
        ["Yes", "No", "Maybe"], ["8 pm"], ["Don't pass anything on"],
    ]
    assert question["state"] == "open" and question["message_id"] is not None
    assert await app.store.question_pending(FRIEND, app.dispatch.now())

    await press(app, question, 3)
    assert toast(app) == "Got it. Only “8 pm” goes back."
    await press(app, question, 0)  # a second tap changes nothing
    assert toast(app) == "This question is closed."
    [report] = await reports(app)
    assert report == f"Sora answered: 8 pm\nYour question: {QUESTION}"
    assert (await reports(app)) == [report]  # reported once
    assert await app.store.question_pending(FRIEND, app.dispatch.now())  # the rest of their burst is still held
    app.dispatch.now.advance(minutes=11)
    assert not await app.store.question_pending(FRIEND, app.dispatch.now())
    owner_dm = await app.store.get_recent_chat_window(OWNER, 20)
    assert any(m.role == "assistant" and m.text == report for m in owner_dm)


@pytest.mark.parametrize("wrong", ["stranger", "owner", "other_friend", "other_message", "bad_choice", "late", "revoked",
                                   "deleted"])
async def test_only_the_bound_friend_on_the_bound_message_in_time_can_answer(make_app, wrong):
    app = await ready(make_app)
    question, _ = await delivered(app)
    if wrong == "stranger":
        await press(app, question, 0, sender=OTHER)
    elif wrong == "owner":
        await press(app, question, 0, sender=OWNER)
    elif wrong == "other_friend":
        await press(app, question, 0, sender=OTHER, chat=OTHER)
    elif wrong == "other_message":
        await press(app, question, 0, message_id=question["message_id"] + 1)
    elif wrong == "bad_choice":
        await press(app, question, 9)
    elif wrong == "late":
        app.dispatch.now.advance(hours=3)
        await press(app, question, 0)
    elif wrong == "revoked":
        await app.store.set_chat_auth_status(FRIEND, "blocked")
        await press(app, question, 0)
    else:
        await app.store.record_message_delete(str(FRIEND), [question["message_id"]])
        await press(app, question, 0)
    assert toast(app) in ("not allowed", "This question is closed.")
    assert (await state(app, question))["answer"] is None
    assert not [line for line in await reports(app) if "answered" in line]


async def test_keeping_it_private_reads_exactly_like_no_reply_at_the_deadline(make_app):
    app = await ready(make_app)
    question, _ = await delivered(app)
    await press(app, question, "x")
    assert toast(app) == "Okay, nothing goes back."
    assert await reports(app) == []  # nothing goes early
    assert await app.store.question_pending(FRIEND, app.dispatch.now())
    await press(app, question, 0)  # having chosen, a later tap doesn't send
    app.dispatch.now.advance(hours=3, minutes=1)
    withheld = await reports(app)

    # The same words as test_no_reply_is_reported_once_at_the_deadline: nothing shows there was anything to withhold.
    assert withheld == [f"No confirmed answer from Sora.\nYour question: {QUESTION}"]
    await press(app, question, 0)  # late answers are never relayed
    assert await reports(app) == withheld


async def test_no_reply_is_reported_once_at_the_deadline(make_app):
    app = await ready(make_app)
    question, _ = await delivered(app)
    assert await reports(app) == []
    app.dispatch.now.advance(hours=3, minutes=1)
    assert await reports(app) == [f"No confirmed answer from Sora.\nYour question: {QUESTION}"]
    assert (await state(app, question))["state"] == "expired"
    [closed] = [call for call in app.bot.of("markup", FRIEND)]
    assert closed[3].inline_keyboard[0][0].text == "Closed"


@pytest.mark.parametrize("text,answered", [
    ("yes", "Yes"), ("Maybe.", "Maybe"), ("8 PM", "8 pm"),
    ("yes, but don't mention my interview", None), ("wait, let me check", None), ("please don't pass this on", None),
    ("I can do 9 instead", None),
])
async def test_only_an_exact_reply_to_the_question_counts_as_a_tap(make_app, text, answered):
    app = await ready(make_app)
    question, _ = await delivered(app, times=["8 pm"])
    await friend_says(app, question, text)
    assert (await state(app, question))["answer"] == answered
    lines = await reports(app)
    assert lines == ([f"Sora answered: {answered}\nYour question: {QUESTION}"] if answered else [])
    assert all("interview" not in line and "instead" not in line for line in lines)


async def test_an_unlinked_answer_is_never_guessed_and_the_friend_turn_cannot_tell_the_owner(make_app):
    app = await ready(make_app)
    question, _ = await delivered(app)
    await friend_says(app, question, "yes", reply=False)
    assert (await state(app, question))["answer"] is None and await reports(app) == []

    told = await call_tool(app, "friend_dm", FRIEND, "tell_owner", text="Sora says yes, has an interview", reason="x")
    assert told.startswith("error:") and "button" in told
    assert await reports(app) == []
    note = await app.dispatch.cross_chat.questions.note(FRIEND)
    assert "tap" in note and "don't tell him anything" in note
    assert await app.dispatch.cross_chat.questions.note(OTHER) == ""
    assert await call_tool(app, "friend_dm", OTHER, "tell_owner", text="Call me", reason="x") == "Sent to the owner."


async def test_arrival_pings_carry_nothing_while_a_question_waits(make_app, monkeypatch):
    app = await ready(make_app)
    await delivered(app)
    app.config = app.config.model_copy(update={"between_chats": app.config.between_chats.model_copy(update={"pings": "on"})})

    class Verdict:
        for_owner = "asking"
        for_owner_confidence = 0.99
        owner_call = confident_owner_call = "asking"

    msg = to_incoming(tg(chat_id=FRIEND, sender=FRIEND, text="yes tell Rowan", msg_id=80))
    await app.dispatch.cross_chat.noticed(msg, Verdict())
    assert not [row for row in await app.store.cross_chat_items() if row["kind"] == "alert"]
    other = to_incoming(tg(chat_id=OTHER, sender=OTHER, text="need Rowan", msg_id=81))
    await app.dispatch.cross_chat.noticed(other, Verdict())  # the control: a friend with no question still pings
    assert [row["source_chat_id"] for row in await app.store.cross_chat_items() if row["kind"] == "alert"] == [OTHER]

    # An urgent one still reaches him, as the fixed line: their words are never composed into it.
    composed = []

    async def compose(dispatch, rows):
        composed.append([row["source_chat_id"] for row in rows])

    monkeypatch.setattr(pings, "compose", compose)
    Verdict.for_owner = Verdict.owner_call = Verdict.confident_owner_call = "urgent"
    await app.dispatch.cross_chat.noticed(msg, Verdict())
    app.dispatch.now.advance(minutes=5)
    await process_ready(app)
    assert [line for _, _, line, _ in app.bot.of("send", OWNER) if "asking for you" in line]
    assert all(FRIEND not in chats for chats in composed)


@pytest.mark.parametrize("cut", ["sending", "sent", "answered"])
async def test_restart_keeps_the_wait_and_never_repeats_a_send_or_report(make_app, cut):
    from test_turn_effects import Model, restart

    app = await ready(make_app)
    if cut == "sending":  # killed after Telegram may have taken it, before Dom saw it confirmed
        await ask(app)
        [item] = await app.store.cross_chat_items()
        await app.store.pac_tx(lambda conn: conn.execute("UPDATE proposals SET status = 'approved'"))
        await app.dispatch.cross_chat.approved(item["id"])
        at = app.dispatch.now().isoformat()
        assert await app.store.change_cross_chat(item["id"], "queued", "sending", at)
        restart(app, Model(), minutes=1)
        await app.dispatch.cross_chat.reconcile()
        [report] = await reports(app)
        assert report.startswith("I couldn't confirm your question reached Sora")
        [question] = [dict(row) for row in app.store._conn.execute("SELECT * FROM questions")]
        await press(app, question, 0, message_id=5001)
        assert toast(app) == "This question is closed." and len(await reports(app)) == 1
        return
    question, _ = await delivered(app)
    if cut == "answered":  # killed with the report queued and unsent
        await press(app, question, 1)
    restart(app, Model(), minutes=1)
    await app.dispatch.cross_chat.reconcile()
    if cut == "sent":
        await press(app, question, 1)
    assert await reports(app) == [f"Sora answered: No\nYour question: {QUESTION}"]
    restart(app, Model(), minutes=1)
    await app.dispatch.cross_chat.reconcile()
    await press(app, question, 0)
    assert await reports(app) == [f"Sora answered: No\nYour question: {QUESTION}"]
    assert len(app.bot.of("send", FRIEND)) == 1


async def test_an_uncertain_report_is_not_sent_again(make_app, monkeypatch):
    app = await ready(make_app)
    question, _ = await delivered(app)
    await press(app, question, 0)
    tries = []

    async def lose_it(chat_id, text, **kw):
        tries.append(chat_id)
        raise TimeoutError

    monkeypatch.setattr(app.bot, "send_message", lose_it)
    await process_ready(app)
    await app.dispatch.cross_chat.reconcile()
    await process_ready(app)
    assert tries == [OWNER]
    [report] = [row for row in await app.store.cross_chat_items() if row["kind"] == "owner_note"]
    assert report["status"] == "dropped" and report["drop_reason"] == "may not have been sent"


@pytest.mark.parametrize("how", ["card_refused", "undo_cancelled", "cancel_command", "cancel_open", "unsend"])
async def test_what_the_owner_takes_back_closes_quietly(make_app, how):
    app = await ready(make_app)
    if how == "card_refused":
        await ask(app)
        await process_ready(app)
        [card] = await app.proposals.pending()
        await handle_callback(app, callback(app, OWNER, f"prop:no:{ref(app, 'p', card['id'])}:{rev(app, card['id'])}"))
        await process_ready(app)
        assert not app.bot.of("send", FRIEND)
    elif how == "undo_cancelled":
        await ask(app)
        [item] = await app.store.cross_chat_items()
        await app.store.pac_tx(lambda conn: conn.execute(
            "UPDATE cross_chat SET status = 'queued', send_after = created_at WHERE id = ?", (item["id"],)))
        await app.dispatch.cross_chat.cancel_send(item["id"])
    elif how == "cancel_command":
        await ask(app)
        said = await call_tool(app, "owner_dm", OWNER, "between_chats", action="cancel_question", chat="Sora")
        assert said.startswith("Stopped waiting on Sora")
        await process_ready(app)
        assert not app.bot.of("send", FRIEND) and not await app.proposals.pending()
    else:
        question, _ = await delivered(app)
        if how == "cancel_open":
            listed = await call_tool(app, "owner_dm", OWNER, "between_chats", action="list")
            assert "Waiting on Sora until" in listed
            await call_tool(app, "owner_dm", OWNER, "between_chats", action="cancel_question", chat="Sora")
        else:
            [item] = await app.store.cross_chat_items()
            assert (await app.dispatch.cross_chat.unsend(item["id"])).startswith("Unsent")
        await press(app, question, 0)
        assert toast(app) == "This question is closed."
    app.dispatch.now.advance(hours=4)
    assert await reports(app) == []
    assert await app.store.live_questions() == []


async def test_a_send_that_fails_is_reported_and_a_late_approval_sends_nothing(make_app, monkeypatch):
    from aiogram.exceptions import TelegramBadRequest

    app = await ready(make_app)
    await ask(app)
    await process_ready(app)
    real = app.bot.send_message

    async def refuse(chat_id, text, **kw):
        if chat_id == FRIEND:
            raise TelegramBadRequest(method=None, message="Bad Request: chat not found")
        return await real(chat_id, text, **kw)

    monkeypatch.setattr(app.bot, "send_message", refuse)
    await approve_card(app)
    [report] = await reports(app)
    assert report.startswith("Your question to Sora didn't go out (chat gone).")

    await ask(app, text="Lunch on Saturday?", reply_by="2026-01-01 12:30")
    await process_ready(app)
    app.dispatch.now.advance(minutes=40)
    assert await reports(app) == [report]  # the deadline passed with the card unanswered: nothing to say
    assert not app.bot.of("send", FRIEND) and await app.store.live_questions() == []
    assert await app.proposals.pending() == []  # the stale card can't be approved any more


async def test_forgetting_the_chat_drops_the_wait_and_any_report(make_app):
    app = await ready(make_app)
    question, _ = await delivered(app)
    await press(app, question, 0)
    await app.store.set_chat_auth_status(FRIEND, "left")
    assert await app.store.forget_chat(FRIEND)
    assert await reports(app) == []
    assert app.store._conn.execute("SELECT COUNT(*) FROM questions").fetchone()[0] == 0


async def test_refused_shapes(make_app):
    app = await ready(make_app)
    await approve_chat(app, GROUP, "Book club")
    for args in (
        {"chat": "Book club"}, {"reply_by": "2026-01-01 12:01"}, {"reply_by": "2026-03-01 12:00"}, {"reply_by": "soon"},
        {"times": ["yes"]}, {"times": ["8 pm", "9 pm", "10 pm", "11 pm"]}, {"voice": True}, {"ask": 1},
    ):
        assert (await ask(app, **args)).startswith("error:"), args
    assert await app.store.cross_chat_items() == []
    assert not (await ask(app)).startswith("error:")
    assert "still waiting" in await ask(app)  # the same question is not asked twice
    assert not (await ask(app, text="And Saturday?")).startswith("error:")
    refused = await call_tool(app, "friend_dm", FRIEND, "message_chat", chat="Kai", text="x", reason="y", reply_by=BY)
    assert refused == "tool not available here"


async def test_an_open_question_report_is_not_lost_to_the_note_limits(make_app):
    app = await ready(make_app)
    question, _ = await delivered(app)
    for n in range(6):
        await app.store.pac_tx(lambda conn, n=n: conn.execute(
            "INSERT INTO cross_chat (kind, source_chat_id, target_chat_id, text, reason, status, created_at, updated_at) "
            "VALUES ('owner_note', ?, ?, 'n', 'r', 'sent', ?, ?)",
            (OTHER, OWNER, app.dispatch.now().isoformat(), app.dispatch.now().isoformat())))
    await press(app, question, 0)
    assert await reports(app) == [f"Sora answered: Yes\nYour question: {QUESTION}"]
