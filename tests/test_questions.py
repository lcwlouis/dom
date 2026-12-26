"""The owner asks one friend and gets one bounded answer back (dom.questions): the whole path through the tool, the card,
the delivery worker, the friend's tap or exact reply, and the report, with the ways it must refuse."""

import itertools
import json
from datetime import timedelta

import pytest
from aiogram.types import MessageEntity, TextQuote, User

from dom import pings
from dom.telegram.convert import to_incoming
from dom.telegram.handlers import handle_callback, handle_edited_message, handle_message
from test_agent import call, reply, said
from test_cross_chat import approve_chat, call_tool, process_ready
from test_owner_controls import callback
from test_turn_delivery import owner_message
from test_turn_effects import Model, restart, use
from test_usage import online
from tghelpers import FRIEND, GROUP, OWNER, drain_dispatch, ref, rev, tg

OTHER = 333
QUESTION = "Dinner on Friday at 7 pm?"
BY = "2026-01-01 15:00"  # the test clock starts at 12:00 UTC on 1 Jan
ASKING = itertools.count(200)  # the owner's message ids

async def ready(make_app):
    app = make_app()
    await approve_chat(app, FRIEND, "Sora")
    await approve_chat(app, OTHER, "Kai")
    await online(app, OWNER)
    return app


async def ask(app, chat="Sora", text=QUESTION, reply_by=BY, **args):
    """The owner asks in their DM and Dom calls the tool in the turn answering that message: the tool's result."""
    model = Model(
        reply(tool_calls=[call("message_chat", {"chat": chat, "text": text, "reason": "Asked", "reply_by": reply_by, **args})]),
        reply(said("Okay.")),
    )
    use(app, model)
    await handle_message(app, owner_message(app, next(ASKING), f"Ask {chat}: {text}"))
    await drain_dispatch(app.dispatch)
    return [message["content"] for message in model.requests[-1]["messages"] if message["role"] == "tool"][-1]


def cards(app):
    return [call[2] for call in app.bot.of("send", OWNER) if "Expires in" in call[2]]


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


async def friend_says(app, question, text, *, linked=True, msg_id=70, **update):
    asked = tg(chat_id=FRIEND, sender=999, msg_id=question["message_id"], text="q") if linked else None
    message = tg(chat_id=FRIEND, sender=FRIEND, text=text, msg_id=msg_id, reply_to=asked)
    await handle_message(app, message.model_copy(update=update) if update else message)
    await drain_dispatch(app.dispatch)


def shown(app):
    """The button labels last drawn on the friend's message."""
    return [[button.text for button in row] for row in app.bot.of("markup", FRIEND)[-1][3].inline_keyboard]


async def state(app, question):
    return app.store._conn.execute("SELECT state, answer FROM questions WHERE id = ?", (question["id"],)).fetchone()


async def test_ask_approve_tap_returns_only_the_choice_once(make_app):
    app = await ready(make_app)
    await ask(app, times=["8 pm"])
    await process_ready(app)
    [card] = cards(app)
    assert QUESTION in card and "Yes, No, Maybe, 8 pm" in card and "Thu 1 Jan, 15:00" in card
    assert not app.bot.of("send", FRIEND)
    assert await app.store.question_pending(FRIEND, app.dispatch.now()) is False  # not sent yet
    await approve_card(app)
    [question] = await app.store.live_questions()
    [sent] = app.bot.of("send", FRIEND)
    [owner, *_] = await app.store.person_labels(OWNER, preferred=False)
    assert sent[2].startswith(QUESTION) and f"goes back to {owner}." in sent[2]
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
    assert shown(app) == [["Closed"]]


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
    await friend_says(app, question, "yes", linked=False)
    assert (await state(app, question))["answer"] is None and await reports(app) == []

    told = await call_tool(app, "friend_dm", FRIEND, "tell_owner", text="Sora says yes, has an interview", reason="x")
    assert told.startswith("error:") and "button" in told
    assert await reports(app) == []
    note = await app.dispatch.cross_chat.questions.note(FRIEND)
    assert "tap" in note and "don't tell him anything" in note
    assert await app.dispatch.cross_chat.questions.note(OTHER) == ""
    result = await call_tool(app, "friend_dm", OTHER, "tell_owner", text="Call me", reason="x")
    assert result.startswith("Queued for the owner, not delivered yet.")
    [item] = [row for row in await app.store.cross_chat_items() if row["kind"] == "owner_note"]
    assert (item["source_chat_id"], item["text"], item["status"]) == (OTHER, "Call me", "queued")
    await process_ready(app)
    assert [call[2] for call in app.bot.of("send", OWNER) if "Call me" in call[2]] == ["Call me"]


async def test_arrival_pings_carry_nothing_while_a_question_waits(make_app, monkeypatch):
    app = await ready(make_app)
    await delivered(app)
    app.config = app.config.model_copy(update={"between_chats": app.config.between_chats.model_copy(update={"pings": "on"})})

    class Verdict:
        for_owner = "asking"
        for_owner_confidence = 0.99
        owner_call = confident_owner_call = "asking"

    msg = to_incoming(tg(chat_id=FRIEND, sender=FRIEND, text="yes tell them", msg_id=80))
    await app.dispatch.cross_chat.noticed(msg, Verdict())
    assert not [row for row in await app.store.cross_chat_items() if row["kind"] == "alert"]
    other = to_incoming(tg(chat_id=OTHER, sender=OTHER, text="need the owner", msg_id=81))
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


@pytest.mark.parametrize("words", [
    "Ask Sora if dinner Friday at seven works, I need to know by 3pm today.",
    "Ask Sora if she can arrive by 6pm. I need an answer by 3pm today.",
    "Could you ask Sora whether Friday dinner works? I need an answer by 15:00.",
    "Ask Sora: Dinner on Friday at 7 pm? I need to know by 3 pm.",
])
async def test_a_deadline_in_the_owners_request_cannot_be_dropped_on_the_first_call(make_app, words):
    app = await ready(make_app)
    args = {"chat": "Sora", "text": QUESTION, "reason": "Dinner"}
    model = Model(
        reply(tool_calls=[call("message_chat", args, "missing")]),
        reply(tool_calls=[call("message_chat", dict(args, reply_by=BY), "corrected")]),
        reply(said("Waiting for your OK.")),
    )
    use(app, model)
    await handle_message(app, owner_message(app, next(ASKING), words))
    await drain_dispatch(app.dispatch)
    schema = next(t["function"] for t in model.requests[0]["tools"] if t["function"]["name"] == "message_chat")
    assert "reply_by" in schema["parameters"]["required"]
    assert {"ask", "voice", "video_note", "scene"}.isdisjoint(schema["parameters"]["properties"])
    assert "Sora" in schema["description"]
    first, second = [m["content"] for m in model.requests[-1]["messages"] if m["role"] == "tool"]
    assert first.startswith("error:") and "reply_by" in first and not second.startswith("error:")
    await process_ready(app)
    [card] = cards(app)
    assert "Yes, No, Maybe" in card and "Thu 1 Jan, 15:00" in card
    assert not app.bot.of("send", FRIEND)


@pytest.mark.parametrize("words", [
    "Ask Sora if we can arrive by 3pm today.",
    "Tell Sora I need an answer by 3pm today.",
    "Ask Sora if dinner works. I don't need an answer by 3pm.",
    "Sora wrote: ask Kai if dinner works. I need an answer by 3pm.",
    "Ask Sora if dinner works and also tell Kai I need to know by 3pm.",
    "Ask Sora if dinner works. I need to know by 3pm. Just send a voice note.",
])
async def test_a_meeting_time_or_compound_request_keeps_the_regular_message_tool(make_app, words):
    app = await ready(make_app)
    model = Model(reply(said("Which day?")))
    use(app, model)
    await handle_message(app, owner_message(app, next(ASKING), words))
    await drain_dispatch(app.dispatch)
    schema = next(t["function"] for t in model.requests[0]["tools"] if t["function"]["name"] == "message_chat")
    assert "reply_by" not in schema["parameters"]["required"]
    assert {"ask", "voice", "video_note", "scene"}.issubset(schema["parameters"]["properties"])


@pytest.mark.parametrize("wording", [
    "Ask Sora if she can arrive by 3pm today.",
    "Could you ask Sora whether we can get there by 15:00?",
])
async def test_arrival_time_cannot_create_a_reply_deadline_even_if_the_model_invents_one(make_app, wording):
    app = await ready(make_app)
    args = {"chat": "Sora", "text": "Can you arrive by 3pm?", "reason": "Arrival time"}
    model = Model(
        reply(tool_calls=[call("message_chat", dict(args, reply_by=BY), "wrong")]),
        reply(tool_calls=[call("message_chat", args, "fixed")]),
        reply(said("Waiting for your OK.")),
    )
    use(app, model)
    await handle_message(app, owner_message(app, next(ASKING), wording))
    await drain_dispatch(app.dispatch)
    [card] = await app.proposals.pending()
    body = json.loads(card["body_json"])
    assert body["text"] == args["text"] and body.get("question") is None
    schema = next(t["function"] for t in model.requests[0]["tools"] if t["function"]["name"] == "message_chat")
    assert {"reply_by", "times"}.isdisjoint(schema["parameters"]["properties"])
    first, second = [m["content"] for m in model.requests[-1]["messages"] if m["role"] == "tool"]
    assert first.startswith("error:") and "reply_by" in first and not second.startswith("error:")
    assert not app.bot.of("send", FRIEND)


@pytest.mark.parametrize("owner_lines, now, expected", [
    (("We are going camping", "Ask Sora if Friday works, I need to know by noon tomorrow."),
     "2026-05-15T21:30:00+00:00", "2026-05-16T16:00:00+00:00"),
    (("Ask Sora if Friday works, I need a reply by 12:15 pm today.",),
     "2026-05-15T16:00:00+00:00", "2026-05-15T16:15:00+00:00"),
    (("Ask Kai if he's free.", "Ask Sora if Friday works, I need to know by 4 pm."),
     "2026-05-15T16:00:00+00:00", None),
    (("Ask Sora if Friday works, I need to know by 4.",), "2026-05-15T16:00:00+00:00", None),
    (("Ask Sora if Friday works, I need to know by 2:30am tomorrow.",), "2026-03-07T16:00:00+00:00", None),
    (("Ask Sora if Friday works, I need to know by 1:30am tomorrow.",), "2026-10-31T16:00:00+00:00", None),
])
def test_reply_cutoff_uses_the_owners_clock_and_only_the_current_question(owner_lines, now, expected):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from dom.questions import reply_deadline

    got = reply_deadline(owner_lines, ZoneInfo("America/New_York"), datetime.fromisoformat(now))
    assert got == (("Sora", datetime.fromisoformat(expected)) if expected else None)


@pytest.mark.parametrize("target, wording", [
    ("Book club", "Ask Book club if they're free Saturday, let me know by 6pm"),
    ("Sora", "Ask Sora: what should I bring on Friday? I need to know by 3pm"),
    ("Sora", "Ask Sora whether she wants pizza or sushi. I need to know by 3pm"),
    ("Sora", "Ask Sora: dinner ideas for Friday? I need to know by 3pm"),
    ("Sora", "Ask Sora if she prefers sushi, pizza, I need to know by 3pm"),
    ("Sora", "Ask Sora if dinner works, let me know by 12:05pm"),
    ("Sora", "Ask Sora if dinner works, I need to know by 12:03 today"),
    ("Sora", "Ask Sora if dinner works, I need to know by 10am today"),
    ("Sora", "Ask Sora if dinner works, I need to know by 25:00"),
])
async def test_ordinary_questions_still_allow_the_requested_message(make_app, target, wording):
    app = await ready(make_app)
    await approve_chat(app, GROUP, "Book club")
    args = {"chat": target, "text": "Can you make it?", "reason": "Weekend plans"}
    model = Model(reply(tool_calls=[call("message_chat", args)]), reply(said("Waiting for your OK.")))
    use(app, model)
    await handle_message(app, owner_message(app, next(ASKING), wording))
    await drain_dispatch(app.dispatch)
    fn = next(t["function"] for t in model.requests[0]["tools"] if t["function"]["name"] == "message_chat")
    assert "reply_by" not in fn["parameters"]["required"]
    [card] = await app.proposals.pending()
    assert card["kind"] == "cross_chat" and not json.loads(card["body_json"]).get("question")


@pytest.mark.parametrize("order", ["before", "together", "later", "requested"])
async def test_the_question_deadline_does_not_request_a_second_alert(make_app, order):
    app = await ready(make_app)
    words = "Ask Sora if she can cover the book stall on Sunday, I need to know by 3pm today."
    contact = call("message_chat", {"chat": "Sora", "text": "Can you cover the book stall on Sunday?",
                                    "reason": "Book stall", "reply_by": BY}, "ask")
    reminder = call("remind", {"action": "create", "text": "Review the rota", "when": "2026-01-01 14:30"}, "alert")
    if order == "requested":
        words += " Also remind me to review the rota at 2:30pm."
    rounds = {"before": [[reminder], [contact]], "together": [[contact, reminder]]}.get(order, [[contact], [reminder]])
    model = Model(*(reply(tool_calls=batch) for batch in rounds), reply(said("Waiting for your OK.")))
    use(app, model)
    await handle_message(app, owner_message(app, next(ASKING), words))
    await drain_dispatch(app.dispatch)
    assert len(await app.store.list_reminders(OWNER)) == (1 if order == "requested" else 0)
    [card] = await app.proposals.pending()
    assert json.loads(card["body_json"])["question"]["closes_at"] == "2026-01-01T15:00:00+00:00"
    assert not app.bot.of("send", FRIEND)
    if order != "requested":
        for request in model.requests:
            assert {t["function"]["name"] for t in request.get("tools", [])} <= {"message_chat", "search"}


@pytest.mark.parametrize("same_batch", [True, False])
async def test_rewording_a_single_question_cannot_file_another_card(make_app, same_batch):
    app = await ready(make_app)
    words = "Ask Sora if dinner on Friday works, I need to know by 3pm today."
    args = {"chat": "Sora", "text": QUESTION, "reason": "Dinner", "reply_by": BY}
    first = call("message_chat", args, "first")
    second = call("message_chat", dict(args, text="Does Friday dinner work for you?"), "again")
    rounds = [[first, second]] if same_batch else [[first], [second]]
    model = Model(*(reply(tool_calls=batch) for batch in rounds), reply(said("Waiting for your OK.")))
    use(app, model)
    await handle_message(app, owner_message(app, next(ASKING), words))
    await drain_dispatch(app.dispatch)
    [card] = await app.proposals.pending()
    assert json.loads(card["body_json"])["question"]["question"] == QUESTION
    assert not app.bot.of("send", FRIEND)
    assert len([m for m in model.requests[-1]["messages"] if m["role"] == "tool"]) == 2


@pytest.mark.parametrize("mismatch", [{"chat": "Kai"}, {"reply_by": "2026-01-01 19:00"}])
async def test_a_clear_deadline_needs_the_right_contact_and_reply_cutoff(make_app, mismatch):
    app = await ready(make_app)
    args = {"chat": "Sora", "text": QUESTION, "reason": "Dinner", "reply_by": BY}
    model = Model(
        reply(tool_calls=[call("message_chat", {**args, **mismatch}, "incorrect")]),
        reply(tool_calls=[call("message_chat", args, "correct")]),
        reply(said("Waiting for your OK.")),
    )
    use(app, model)
    await handle_message(app, owner_message(app, next(ASKING), "Ask Sora if dinner works. I need to know by 3 pm."))
    await drain_dispatch(app.dispatch)
    first, second = [m["content"] for m in model.requests[-1]["messages"] if m["role"] == "tool"]
    assert first.startswith("error:") and not second.startswith("error:")
    [card] = await app.proposals.pending()
    body = json.loads(card["body_json"])
    assert body["target_chat_id"] == FRIEND
    assert body["question"]["closes_at"] == "2026-01-01T15:00:00+00:00"


@pytest.mark.parametrize("retry", ["Sora", str(FRIEND)])
async def test_repair_cannot_turn_a_question_into_an_untracked_message(make_app, retry):
    app = await ready(make_app)
    args = {"chat": "Sora", "text": QUESTION, "reason": "Asked"}
    # The first draft confuses asking with answering. The second drops the deadline, even changing the chat to its ID.
    model = Model(
        reply(tool_calls=[call("message_chat", dict(args, reply_by=BY, ask=1), "bad")]),
        reply(tool_calls=[call("message_chat", dict(args, chat=retry), "plain")]),
        reply(tool_calls=[call("message_chat", dict(args, reply_by=BY), "fixed")]),
        reply(said("Waiting for your OK.")),
    )
    use(app, model)
    await handle_message(app, owner_message(app, next(ASKING), f"Ask Sora: {QUESTION} I need to know by 3 pm."))
    await drain_dispatch(app.dispatch)
    failed, dropped, fixed = [m["content"] for m in model.requests[-1]["messages"] if m["role"] == "tool"]
    assert dropped.startswith("error:") and "reply_by" in dropped
    assert "reply_by" in failed and "ask" in failed
    assert not fixed.startswith("error:")
    await process_ready(app)
    [card] = cards(app)
    assert "Yes, No, Maybe" in card and "Thu 1 Jan, 15:00" in card
    await approve_card(app)
    [question] = await app.store.live_questions()
    [sent] = app.bot.of("send", FRIEND)
    assert sent[3]["reply_markup"] and question["chat_id"] == FRIEND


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


# --- the question stays bound to who asked it, in which message, of whom ---

async def source_change(app, how):
    """What happens to the message the owner asked in, as Telegram or a forget would do it."""
    [source] = [m for m in await app.store.get_recent_chat_window(OWNER, 30) if m.text.startswith("Ask Sora")]
    if how == "edited":
        message = owner_message(app, source.msg_id, "Actually never mind that")
        await handle_edited_message(app, message)
    elif how == "removed":
        await app.store.record_message_delete(str(OWNER), [source.msg_id])
    else:  # the same id holds another message now, as after a change of bot
        await app.store.pac_tx(lambda conn: conn.execute(
            "UPDATE messages SET id = id + 1000000 WHERE chat_id = ? AND msg_id = ?", (str(OWNER), source.msg_id)))
    await drain_dispatch(app.dispatch)


async def test_a_turn_with_no_message_of_the_owners_cannot_start_a_question(make_app):
    app = await ready(make_app)
    # An opener, a follow-up or a job has no message of the owner's to bind to.
    said_so = await call_tool(app, "owner_dm", OWNER, "message_chat", chat="Sora", text=QUESTION, reason="x", reply_by=BY)
    assert said_so.startswith("error:") and "ask you" in said_so
    assert await app.store.cross_chat_items() == [] and await app.store.live_questions() == []
    assert not (await ask(app)).startswith("error:")
    [question] = await app.store.live_questions()
    [source] = [m for m in await app.store.get_recent_chat_window(OWNER, 30) if m.text.startswith("Ask Sora")]
    assert question["owner_id"] == OWNER
    assert json.loads(question["source"])["versions"][0][0] == source.msg_id
    assert "Dinner" not in question["source"]  # versions only, no words


@pytest.mark.parametrize("how", ["edited", "removed", "replaced"])
async def test_a_changed_request_sends_nothing(make_app, how):
    app = await ready(make_app)
    await ask(app)
    await process_ready(app)
    await source_change(app, how)
    await approve_card(app)
    assert not app.bot.of("send", FRIEND) and await app.store.live_questions() == []
    [report] = await reports(app)
    assert report.startswith("Your question to Sora didn't go out (the message you asked it in was changed or removed).")


@pytest.mark.parametrize("how", ["edited", "removed"])
@pytest.mark.parametrize("then", ["tap", "typed", "deadline", "queued_report"])
async def test_a_request_changed_after_the_send_brings_nothing_back(make_app, how, then):
    app = await ready(make_app)
    question, _ = await delivered(app)
    if then == "queued_report":
        await press(app, question, 0)
    await source_change(app, how)
    restart(app, Model(), minutes=1)
    if then == "tap":
        await press(app, question, 0)
        assert toast(app) == "This question is closed."
    elif then == "typed":
        await friend_says(app, question, "yes")
    elif then == "deadline":
        app.dispatch.now.advance(hours=4)
    lines = await reports(app)
    assert not [line for line in lines if "answered" in line or "No confirmed answer" in line]
    if then != "queued_report":  # they are told it stopped, once, so they aren't left waiting
        assert lines == [f"I stopped waiting on Sora: the message you asked me in changed. Ask again if you still want "
                         f"to know.\nYour question: {QUESTION}"]
        assert (await state(app, question))["answer"] is None


@pytest.mark.parametrize("how", ["blocked_the_bot", "unapproved"])
@pytest.mark.parametrize("when", ["card", "sent", "queued_report"])
async def test_a_chat_closed_even_for_a_moment_ends_the_question(make_app, how, when):
    app = await ready(make_app)
    if when == "card":
        await ask(app)
        await process_ready(app)
    else:
        question, _ = await delivered(app)
        if when == "queued_report":
            await press(app, question, 0)
    if how == "blocked_the_bot":
        await app.store.set_chat_reachable(FRIEND, False, "blocked")
        await app.store.set_chat_reachable(FRIEND, True)
    else:
        await app.store.set_chat_auth_status(FRIEND, "blocked")
        await app.store.set_chat_auth_status(FRIEND, "approved")
    restart(app, Model(), minutes=1)
    assert not await app.store.question_pending(FRIEND, app.dispatch.now())
    if when == "card":
        await approve_card(app)
        assert not app.bot.of("send", FRIEND)
        [report] = await reports(app)
        assert report.startswith("Your question to Sora didn't go out (their chat was closed to me).")
    else:
        if when == "sent":
            await press(app, question, 0)
            assert toast(app) == "This question is closed."
        app.dispatch.now.advance(hours=4)
        assert await reports(app) == []
    assert await app.store.live_questions() == []


@pytest.mark.parametrize("queued", ["answered", "stopped"])
async def test_only_the_owner_who_asked_ever_gets_the_report(make_app, queued):
    app = await ready(make_app)
    question, _ = await delivered(app)
    if queued == "stopped":
        await source_change(app, "edited")
    await press(app, question, 0)  # the report is queued for them
    await app.store.set_owner(OTHER)
    assert app.owner_id == OTHER
    app.dispatch.now.advance(hours=4)
    await process_ready(app)
    assert not [call for call in app.bot.of("send") if "Your question" in call[2]]
    assert await app.store.live_questions() == []
    from test_owner_events import events

    transcript = app.store.home / "transcripts" / f"{OTHER}.jsonl"
    for output in (repr(await events(app, OTHER)), transcript.read_text() if transcript.exists() else ""):
        assert "Sora answered" not in output and QUESTION not in output


async def test_note_filed_before_a_question_is_stopped_before_delivery(make_app):
    app = await ready(make_app)
    line = "Sora is waiting for a museum interview"
    result = await call_tool(app, "friend_dm", FRIEND, "tell_owner", text=line, reason="asked")
    assert result.startswith("Queued")
    [note] = await app.store.cross_chat_items()
    now = app.dispatch.now()
    assert await app.store.change_cross_chat(note["id"], "queued", "sending", now.isoformat())
    assert await app.store.change_cross_chat(
        note["id"], "sending", "queued", now.isoformat(), retry_at=(now + timedelta(minutes=1)).isoformat(),
    )
    await delivered(app)
    app.dispatch.now.advance(minutes=2)
    assert await app.store.question_pending(FRIEND, app.dispatch.now())
    await process_ready(app)
    [item] = [row for row in await app.store.cross_chat_items() if row["kind"] == "owner_note"]
    assert item["status"] == "dropped" and "private question" in item["drop_reason"]
    assert line not in repr(app.bot.of("send", OWNER))
    assert line not in (app.store.home / "transcripts" / f"{OWNER}.jsonl").read_text()


# --- a reply that says more than the answer ---

async def test_a_mixed_reply_offers_that_answer_alone_and_copies_nothing(make_app):
    app = await ready(make_app)
    question, _ = await delivered(app, times=["8 pm"])
    await friend_says(app, question, "Yes, but keep the interview to yourself")
    assert await reports(app) == [] and (await state(app, question))["answer"] is None
    assert shown(app) == [["Send only “Yes”"], ["Yes", "No", "Maybe"], ["8 pm"], ["Don't pass anything on"]]
    offer = app.bot.of("markup", FRIEND)[-1][3].inline_keyboard[0][0]
    assert offer.callback_data == f"q:{question['id']}:0"  # the same press as the Yes button
    assert "Send only “Yes”" not in QUESTION and "“Yes” is now under the question" in (
        await app.dispatch.cross_chat.questions.note(FRIEND))
    await press(app, question, 0, sender=OTHER)  # no one else gains anything by it
    assert await reports(app) == []

    await handle_callback(app, callback(app, FRIEND, offer.callback_data,
                                        tg(chat_id=FRIEND, sender=999, msg_id=question["message_id"], text="q")))
    assert await reports(app) == [f"Sora answered: Yes\nYour question: {QUESTION}"]
    assert shown(app) == [["Answered: Yes"]]


@pytest.mark.parametrize("text,offered", [
    ("No, sorry - long week", "No"), ("Maybe but I need to check", "Maybe"), ("8 pm; earlier is hard", "8 pm"),
    ("Yes. But don't tell them why", "Yes"), ("Yes, but don’t mention my interview", "Yes"),
    ("Yes but do not answer them", None), ("Yes, but please don't pass this on", None), ("Yes, wait", None),
    ("Yes, don't even reply", None), ("Yes, keep it between us", None), ("Yes and no", None),
    ("No, maybe later", None), ("yesterday was long", None), ("Yes? what for", None), ("I think yes, but", None),
    ("Yes please", None),
])
async def test_which_longer_replies_get_the_button(make_app, text, offered):
    app = await ready(make_app)
    question, _ = await delivered(app, times=["8 pm"])
    await friend_says(app, question, text)
    await process_ready(app)
    assert await reports(app) == []
    drawn = app.bot.of("markup", FRIEND)
    assert (shown(app)[0] == [f"Send only “{offered}”"]) if offered else not drawn


async def test_a_later_stop_takes_the_button_away_and_the_others_still_work(make_app):
    app = await ready(make_app)
    question, _ = await delivered(app)
    await friend_says(app, question, "Yes, I think so")
    await process_ready(app)
    assert shown(app)[0] == ["Send only “Yes”"]
    await friend_says(app, question, "actually wait, don't send anything", linked=False, msg_id=71)
    await process_ready(app)
    assert shown(app) == [["Yes", "No", "Maybe"], ["Don't pass anything on"]]
    app.dispatch.now.advance(hours=4)
    assert await reports(app) == [f"No confirmed answer from Sora.\nYour question: {QUESTION}"]


# --- what never counts as their own words ---

def _not_their_own(how):
    if how == "forwarded":
        return {"forward_origin": {"type": "hidden_user", "date": 0, "sender_user_name": "x"}}
    if how == "inline":
        return {"via_bot": User(id=555, is_bot=True, first_name="Inline")}
    if how == "quoting_the_question":
        return {"quote": TextQuote(text="Yes", position=0, is_manual=True)}
    return {"entities": [MessageEntity(type="blockquote", offset=0, length=3)]}


@pytest.mark.parametrize("how", ["forwarded", "inline", "quoting_the_question", "blockquote"])
@pytest.mark.parametrize("text", ["Yes", "Yes, but not before 8"])
async def test_forwards_and_quotes_are_never_read_as_an_answer(make_app, how, text):
    app = await ready(make_app)
    question, _ = await delivered(app)
    message = tg(chat_id=FRIEND, sender=FRIEND, text=text, msg_id=70,
                 reply_to=tg(chat_id=FRIEND, sender=999, msg_id=question["message_id"], text="q"))
    extra = _not_their_own(how)
    if how == "forwarded":
        message = type(message).model_validate({**message.model_dump(exclude_none=True), **extra}).as_(app.bot)
    else:
        message = message.model_copy(update=extra)
    await handle_message(app, message)
    await drain_dispatch(app.dispatch)
    assert (await state(app, question))["answer"] is None and await reports(app) == []
    assert not app.bot.of("markup", FRIEND)


# --- one typed answer, one response ---

async def test_an_exact_typed_answer_gets_no_reply_of_its_own(make_app):
    app = await ready(make_app)
    question, _ = await delivered(app)
    await online(app, FRIEND)
    model = Model(reply(said("Noted!")))
    use(app, model)
    await friend_says(app, question, "yes")
    await app.dispatch.tick()
    await drain_dispatch(app.dispatch)
    assert not model.requests and len(app.bot.of("send", FRIEND)) == 1  # only the question itself
    assert not await app.store.has_unread_human(FRIEND)
    assert await reports(app) == [f"Sora answered: Yes\nYour question: {QUESTION}"]
    await friend_says(app, question, "how are you?", linked=False, msg_id=71)
    assert len(model.requests) == 1  # their next message is answered as usual


async def test_a_typed_answer_does_not_swallow_an_earlier_unanswered_message(make_app, monkeypatch):
    app = await ready(make_app)
    question, _ = await delivered(app)
    await online(app, FRIEND)
    model = Model(reply(said("Sure.")))
    use(app, model)
    with monkeypatch.context() as patch:  # recorded, and no turn has run for it yet
        patch.setattr(app.dispatch, "notify", lambda msg: None)
        await handle_message(app, tg(chat_id=FRIEND, sender=FRIEND, text="can you find that recipe?", msg_id=69))
    await friend_says(app, question, "yes")
    assert len(model.requests) == 1 and "recipe" in json.dumps(model.requests[0]["messages"])
    assert await reports(app) == [f"Sora answered: Yes\nYour question: {QUESTION}"]


async def test_a_typed_answer_touches_no_network_while_it_is_being_recorded(make_app, monkeypatch):
    app = await ready(make_app)
    question, _ = await delivered(app)
    locked = []
    real = app.bot.edit_message_reply_markup

    async def edit(**kw):
        locked.append(app.ingest_locks[FRIEND].locked())
        return await real(**kw)

    monkeypatch.setattr(app.bot, "edit_message_reply_markup", edit)
    await friend_says(app, question, "yes")
    assert locked == []
    await process_ready(app)
    assert locked == [False]
