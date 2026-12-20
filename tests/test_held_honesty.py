"""A filed message has a card or an undo window. Neither is a delivery receipt."""

import json
from unittest.mock import AsyncMock

import pytest

from dom.actions import Actions, Bubble, requested_actions
from dom.tools import TurnCtx
from dom.turn_ledger import WAITING_LINE, TurnLedger, verify
from test_agent import call, reply, said
from test_cross_chat import approve_chat, process_ready
from test_cross_chat_undo import DELAY, client, only_item  # noqa: F401 (fixture)
from test_untrusted_sends import owner_app, owner_said
from test_usage import deliver
from tghelpers import GROUP, OWNER, tg

SEND = {"chat": "Hikers", "text": "running 10 min behind", "reason": "asked me to tell them"}


@pytest.mark.parametrize(("ask", "claim"), [
    ("tell the hikers i'm running late", "Sent a note to the hikers saying you’re 10 min behind, just needs your tap first"),
    ("let the hikers know", "sent it to the hikers for your OK first"),
    ("send a message to the hikers", "sent it to the hikers."),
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
