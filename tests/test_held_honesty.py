"""A filed message has a card or an undo window. Neither is a delivery receipt."""

import json
from unittest.mock import AsyncMock

import pytest

from dom.actions import Actions, Bubble, requested_actions
from dom.tools import TurnCtx
from dom.turn_ledger import WAITING_LINE, TurnLedger, verify
from test_agent import call, reply, said
from test_artifact_journey import request_turn
from test_cross_chat import approve_chat, process_ready
from test_cross_chat_undo import DELAY, client, only_item  # noqa: F401 (fixture)
from test_untrusted_sends import owner_app, owner_said
from test_usage import deliver
from tghelpers import FRIEND, GROUP, OWNER, tg

SEND = {"chat": "Hikers", "text": "running 10 min behind", "reason": "asked me to tell them"}


@pytest.mark.parametrize("same_batch", [True, False])
@pytest.mark.parametrize("auto", [True, False])
async def test_one_request_cannot_send_a_rewording_as_well(make_app, client, same_batch, auto):
    first = call("message_chat", SEND, "first")
    again = call("message_chat", dict(SEND, text="ten minutes late", reason="late bus"), "again")
    batches = [[first, again]] if same_batch else [[first], [call("remind", {"action": "list"}, "read")], [again]]
    app, script = await owner_app(make_app, client, *(reply(tool_calls=batch) for batch in batches), reply(said("Drafted.")))
    await approve_chat(app, GROUP, "Hikers")
    app.config = app.config.model_copy(update={"cross_chat_auto_send": auto})
    await deliver(app, tg(OWNER, OWNER, text="tell the hikers I'm 10 min late", msg_id=1))
    row = await only_item(app)
    assert row["text"] == SEND["text"] and row["target_chat_id"] == GROUP
    assert row["status"] == ("queued" if auto else "awaiting_approval")
    assert len(await app.proposals.pending()) == (0 if auto else 1)
    assert not app.bot.of("send", GROUP)
    for request in script.requests[1:]:
        offered = {tool["function"]["name"] for tool in request.get("tools", [])}
        assert "message_chat" not in offered
    if not same_batch:
        assert "remind" in {t["function"]["name"] for t in script.requests[1]["tools"]}
    if auto:
        await process_ready(app)
        app.dispatch.now.advance(seconds=DELAY)
        await process_ready(app)
        assert [msg[2] for msg in app.bot.of("send", GROUP)] == [SEND["text"]]


@pytest.mark.parametrize(("ask", "first_chat"), [
    ("Tell the hikers I'm late and tell Sora I'm late too.", "Hikers"),
    ("Tell the hikers and Sora I'm running late.", "Hikers"),
    ("Send two messages to the hikers, first the delay, then the reason.", "Hikers"),
    ("Please tell the hikers I'm late.", "Unknown chat"),
])
async def test_multiple_messages_and_corrected_recipients_can_still_be_filed(make_app, client, ask, first_chat):
    retry = first_chat == "Unknown chat"
    second = "Hikers" if retry or "two messages" in ask else "Sora"
    app, script = await owner_app(
        make_app, client, reply(tool_calls=[call("message_chat", dict(SEND, chat=first_chat))]),
        reply(tool_calls=[call("message_chat", dict(SEND, chat=second, text="Missed the bus."), "next")]),
        reply(said("Waiting for approval.")),
    )
    await approve_chat(app, GROUP, "Hikers")
    await approve_chat(app, FRIEND, "Sora")
    app.config = app.config.model_copy(update={"cross_chat_auto_send": False})
    await deliver(app, tg(OWNER, OWNER, text=ask, msg_id=1))
    assert "message_chat" in {t["function"]["name"] for t in script.requests[1]["tools"]}
    rows = await app.store.cross_chat_items()
    assert len(rows) == len(await app.proposals.pending()) == (1 if retry else 2)
    assert {r["target_chat_id"] for r in rows} == ({GROUP, FRIEND} if second == "Sora" else {GROUP})
    assert any(r["text"] == "Missed the bus." for r in rows)


@pytest.mark.parametrize(("ask", "claim"), [
    ("tell the hikers i'm running late", "Sent a note to the hikers saying you’re 10 min behind, just needs your tap first"),
    ("ask the hikers if 3 pm works", "Just pinged the hikers, waiting on your OK for the message to go through."),
    ("ask the hikers if 3 pm works", "Sent the hikers a note asking if 3pm works, just tap OK on the card."),
    ("let the hikers know", "sent it to the hikers for your OK first"),
    ("send a message to the hikers", "sent it to the hikers."),
    ("Message the hikers: running late", "Acknowledged it there."),
])
async def test_ordinary_approval_card_is_filed_once_and_reported_to_owner(make_app, client, ask, claim):
    app, script = await owner_app(make_app, client, reply(tool_calls=[call("message_chat", SEND)]), reply(said(claim)))
    await approve_chat(app, GROUP, "Hikers")
    app.config = app.config.model_copy(update={"cross_chat_auto_send": False})
    await deliver(app, tg(OWNER, OWNER, text=ask, msg_id=1))
    assert (await only_item(app))["status"] == "awaiting_approval"
    assert len(await app.proposals.pending()) == 1
    assert app.bot.of("send", GROUP) == []
    assert owner_said(app) == [WAITING_LINE]
    assert len(script.requests) == 2


@pytest.mark.parametrize("claim", ["sent it to the hikers.", "i couldn't send it.", "it's waiting on your ok."])
async def test_undo_window_is_queued_then_sent_once(make_app, client, claim):
    app, script = await owner_app(make_app, client, reply(tool_calls=[call("message_chat", SEND)]),
                                  reply(said(claim)))
    await approve_chat(app, GROUP, "Hikers")
    await deliver(app, tg(OWNER, OWNER, text="tell the hikers i'm running late", msg_id=1))
    assert (await only_item(app))["status"] == "queued"
    assert await app.proposals.pending() == []
    assert app.bot.of("send", GROUP) == []
    assert owner_said(app) == ["that message is queued. you can cancel it from the preview."]
    assert len(script.requests) == 2
    await process_ready(app)
    app.dispatch.now.advance(seconds=DELAY)
    await process_ready(app)
    assert [msg[2] for msg in app.bot.of("send", GROUP)] == [SEND["text"]]
    assert (await only_item(app))["status"] == "sent"


@pytest.mark.parametrize("claim", ["sent it to the hikers.", "queued it.", "it's waiting on your ok."])
async def test_refused_chat_message_does_not_claim_success_or_a_card(make_app, client, claim):
    app, _ = await owner_app(make_app, client, reply(tool_calls=[call("message_chat", SEND)]),
                             reply(said(claim)))
    await deliver(app, tg(OWNER, OWNER, text="tell the hikers i'm running late", msg_id=1))
    assert await app.store.cross_chat_items() == []
    assert await app.proposals.pending() == []
    assert owner_said(app) == ["i couldn't send that message."]


@pytest.mark.parametrize("words, answer", [
    ("Message the hikers: pickup at 11am", "Got it, which hikers?"),
    ("Message the hikers: pickup at 11am", "I haven't replied there."),
    ("Message the hikers: pickup at 11am", "I can acknowledge it there after your OK."),
    ("Message from Juniper: lunch at 11am", "I acknowledged it here."),
    ("Message Sora about lunch", "Noted, but I still need the time."),
    ("Message from Sora: lunch at 11am", "Noted, lunch at 11am"),
    ("Message in 111", "Got it"),
    ("Message in the hikers chat: see you there", "Got it"),
    ("Text on the invitation: 11am pickup", "Noted, 11am pickup"),
    ("Message about Sora: 11am pickup", "Got it"),
    ("Draft an email for my manager", "Got it, here's my suggestion."),
])
async def test_a_question_or_an_unrelated_ack_is_not_a_reason_to_send(make_app, words, answer):
    ctx = await request_turn(make_app(), 1, text=words)
    actions = Actions(bubbles=[Bubble(text=answer)])
    assert await verify(actions, TurnLedger(), requested_actions(words), ctx, True) == actions


@pytest.mark.parametrize("claim", [
    "It's just an FYI in Flat 4B, nothing to forward anywhere. Acknowledged it there.",
    "I replied there.",
    "I've acknowledged it in the group.",
])
async def test_an_answer_in_another_chat_needs_a_receipt(make_app, claim):
    words = "Message Flat 4B: parcel pickup is at 11am."
    ctx = await request_turn(make_app(), 1, text=words)
    answer = await verify(Actions(bubbles=[Bubble(text=claim)]), TurnLedger(), requested_actions(words), ctx, True)
    assert answer.bubbles[0].text == "i haven't sent that message."


async def test_a_second_empty_acknowledgement_tells_the_owner_nothing_went_out(make_app):
    words = "Message the hikers: pickup at 11am"
    ctx = await request_turn(make_app(), 1, text=words)
    actions = Actions(bubbles=[Bubble(text="Noted, 11am pickup. Want a nudge?")])
    answer = await verify(actions, TurnLedger(), requested_actions(words), ctx, True)
    assert answer.bubbles[0].text == "i haven't sent that message. Want a nudge?"


@pytest.mark.parametrize("draft", [
    "Running 10 min late. Start without me, I'll catch up.",
    "Running 10 min late, the bus left earlier and he might get a bike.",
    "running 20 min behind",
])
async def test_a_delay_alone_cannot_authorize_advice_reasons_or_a_changed_time(make_app, client, draft):
    first = call("message_chat", dict(SEND, text=draft), "extra")
    fixed = call("message_chat", SEND, "fixed")
    app, script = await owner_app(make_app, client, reply(tool_calls=[first]), reply(tool_calls=[fixed]),
                                  reply(said("Drafted.")))
    await approve_chat(app, GROUP, "Hikers")
    await deliver(app, tg(OWNER, OWNER, text="tell the hikers I'm 10 min late", msg_id=1))
    row = await only_item(app)
    assert row["text"] == SEND["text"] and row["status"] == "queued"
    assert not app.bot.of("send", GROUP)
    refused = next(m["content"] for m in script.requests[1]["messages"] if m["role"] == "tool")
    assert refused.startswith("error:") and "10 min" in refused
    await process_ready(app)
    app.dispatch.now.advance(seconds=DELAY)
    await process_ready(app)
    assert [msg[2] for msg in app.bot.of("send", GROUP)] == [SEND["text"]]


async def test_an_explicit_extra_instruction_can_be_in_the_message(make_app, client):
    text = "Running 10 min late. Start without me."
    app, _ = await owner_app(make_app, client, reply(tool_calls=[call("message_chat", dict(SEND, text=text))]),
                             reply(said("Drafted.")))
    await approve_chat(app, GROUP, "Hikers")
    await deliver(app, tg(OWNER, OWNER, text="Tell the hikers I'm 10 min late and to start without me.", msg_id=1))
    assert (await only_item(app))["text"] == text


async def test_pending_message_does_not_erase_a_confirmed_email(make_app):
    app = make_app()
    app.dispatch.jev = AsyncMock()
    ctx = TurnCtx("owner_dm", OWNER, OWNER, app.home, app.store, OWNER, app=app)
    ledger = TurnLedger()
    ledger.record({"name": "gmail", "arguments": json.dumps({"action": "send"})}, "Sent email.", ("gmail", "", 1))
    ledger.record({"name": "message_chat"}, "asked the owner for approval", ("message_chat", "", 1))
    draft = Actions(bubbles=[Bubble(text="sent the email. sent it to the hikers too.")])
    answer = await verify(draft, ledger, requested_actions("send the email"), ctx, True)
    app.dispatch.jev.decide.assert_not_awaited()
    assert answer.bubbles[0].text == f"sent the email.\n{WAITING_LINE}"
