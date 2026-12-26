"""What a "Let's do it" tap comes to: help, a question for what is missing, or a plain "not done", kept on the card
and picked up after a restart. A tap authorizes what the card describes, once, and nothing wider."""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta

import httpx
import pytest
from aiogram.exceptions import TelegramBadRequest

from dom import noticings
from test_owner_events import texts as owner_events
from test_usage import chat
from tghelpers import FINAL, OWNER

REPLY = json.dumps({"no_response": False, "bubbles": [{"text": "here's a short packing list: socks, charger"}]})
NOT_DONE = "don't count it as done"


async def card(app, *, action="chat", payload=None, title="Draft packing list", body="Want a quick packing list?"):
    [item] = await app.store.create_noticings(app.dispatch.now().date().isoformat(), [{
        "kind": "help", "title": title, "body": body, "action_kind": action,
        "action_payload_json": json.dumps(payload or {}), "source_kind": "owner_dm", "source_chat_id": str(OWNER),
        "source_msg_id": 1, "source_label": "Your DM",
    }], app.dispatch.now().isoformat(), daily_cap=None)
    return item


async def settled(app):
    await asyncio.gather(*app.dispatch._tasks, return_exceptions=True)


async def tap(app, item):
    result = await app.noticings.decide(item["id"], True, settle_telegram=False)
    await settled(app)
    return result


async def outcome(app, item):
    return (await app.store.get_noticing(item["id"]))["outcome"]


def said(app):
    return [call[2] for call in app.bot.of("send", OWNER)]


async def test_a_tap_helps_once_and_the_card_says_only_that_dom_replied(make_app):
    app = make_app()
    app.script.contents = [REPLY]
    item = await card(app)

    ok, message, _ = await tap(app, item)
    again = await tap(app, item)

    assert ok and message == noticings.FOLLOW_QUEUED
    assert again[:2] == (False, "Already handled.")
    assert await outcome(app, item) == noticings.FOLLOW_REPLIED
    assert said(app) == ["here's a short packing list: socks, charger"]
    assert len(app.script.requests) == 1
    note = str(app.script.requests[0]["messages"])
    assert "go-ahead for what the card describes, once" in note and "ask for just that" in note


@pytest.mark.parametrize("content", [
    json.dumps({"no_response": True}),
    json.dumps({"no_response": False, "react": "👍", "bubbles": []}),
    "not a reply at all",
], ids=["silent", "reaction-only", "malformed"])
async def test_no_usable_answer_is_said_and_never_left_as_success(make_app, content):
    app = make_app()
    app.script.contents = [content] * 6
    item = await card(app)

    await tap(app, item)

    assert await outcome(app, item) == noticings.FOLLOW_FAILED
    assert len(said(app)) == 1 and NOT_DONE in said(app)[0] and "Draft packing list" in said(app)[0]


async def test_a_model_that_errors_is_said(make_app):
    app = make_app()
    item = await card(app)

    async def respond(request):
        return httpx.Response(500, json={"error": "boom"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        app.client = chat(http, app)
        await tap(app, item)

    assert await outcome(app, item) == noticings.FOLLOW_FAILED
    assert len(said(app)) == 1 and NOT_DONE in said(app)[0]


async def test_paused_model_calls_are_said_without_calling_the_model(make_app, monkeypatch):
    app = make_app()
    item = await card(app)

    async def paused(*_):
        return False

    monkeypatch.setattr(app.dispatch, "turn_allowed", paused)
    await tap(app, item)

    assert app.script.requests == []
    assert await outcome(app, item) == noticings.FOLLOW_FAILED
    assert len(said(app)) == 1 and "paused" in said(app)[0]


async def test_a_reply_and_a_notice_that_cannot_be_sent_are_not_called_told(make_app, monkeypatch):
    app = make_app()
    app.script.contents = [REPLY]
    item = await card(app)

    async def refuse(*args, **kwargs):
        raise TelegramBadRequest(method=None, message="nope")

    monkeypatch.setattr(app.bot, "send_message", refuse)
    await tap(app, item)

    assert await outcome(app, item) == noticings.FOLLOW_UNTOLD


async def test_a_promise_with_no_tool_behind_it_is_put_back(make_app):
    app = make_app()
    app.script.contents = [
        json.dumps({"no_response": False, "bubbles": [{"text": "on it, i'll look it up now"}]}),
        REPLY,
    ]
    item = await card(app)

    await tap(app, item)

    assert len(app.script.requests) == 2
    assert said(app) == ["here's a short packing list: socks, charger"]


async def test_the_tap_grants_the_follow_up_turn_no_reminder_of_its_own_choosing(make_app):
    app = make_app()
    guess = {"id": "call_1", "type": "function", "function": {
        "name": "remind",
        "arguments": json.dumps({"action": "create", "text": "Pack", "when": "2030-01-01T09:00"}),
    }}
    ask = json.dumps({"no_response": False, "bubbles": [{"text": "what day and time should i remind you?"}]})
    requests = []

    async def respond(request):
        requests.append(json.loads(request.content))
        message = {"role": "assistant", "content": ask}
        if len(requests) == 1:
            message = {"role": "assistant", "content": None, "tool_calls": [guess]}
        return httpx.Response(200, json={"choices": [{"message": message}]})

    item = await card(app, body="Want a reminder to pack?")
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        app.client = chat(http, app)
        await tap(app, item)

    assert "does not authorize changing reminders" in str(requests)  # the model was told the call did nothing

    assert await app.dispatch.reminders.active() == []
    assert await outcome(app, item) == noticings.FOLLOW_REPLIED
    assert said(app) == ["what day and time should i remind you?"]


async def test_a_clear_reminder_card_is_set_once_and_the_receipt_says_when(make_app):
    app = make_app()
    when = (app.dispatch.now() + timedelta(days=2)).replace(tzinfo=None, minute=0, second=0, microsecond=0)
    item = await card(app, action="reminder", payload={"text": "Renew ID card", "when": when.isoformat()})

    await tap(app, item)
    await tap(app, item)

    [reminder] = await app.dispatch.reminders.active()
    assert reminder["text"] == "Renew ID card"
    [receipt] = said(app)
    assert "Renew ID card" in receipt and f"{when:%H:%M}" in receipt
    assert (await outcome(app, item)).startswith("Scheduled reminder #")
    assert app.script.requests == []


@pytest.mark.parametrize(("payload", "asks"), [
    ({"text": "Renew ID card"}, "What day and time"),
    ({"text": "Renew ID card", "when": "2030-04-01"}, "What day and time"),  # a day alone: no clock time is made up
    ({"text": "Renew ID card", "when": "2001-04-01T09:00"}, "has passed"),
    ({"when": "2030-04-01T09:00"}, "What should it say"),
    ({}, "What should it say and what day and time"),
    ({"text": "Renew ID card", "when": "2030-04-01T09:00", "repeat": "hourly"}, "How often"),
], ids=["no-time", "day-only", "past", "no-text", "neither", "unknown-repeat"])
async def test_a_reminder_card_missing_something_asks_for_just_that(make_app, payload, asks):
    app = make_app()
    item = await card(app, action="reminder", payload=payload, title="Renew ID")

    ok, message, _ = await tap(app, item)

    assert ok and message.startswith("Not set yet")
    assert await app.dispatch.reminders.active() == []
    assert len(said(app)) == 1 and asks in said(app)[0]
    assert app.script.requests == []


async def test_a_set_reminder_stays_set_when_its_goal_link_breaks(make_app, monkeypatch):
    app = make_app()
    goal = await app.goals.create("Renew ID", category="productivity")

    async def broken(*args, **kwargs):
        raise RuntimeError("disk")

    monkeypatch.setattr(app.goals, "link_reminder", broken)
    item = await card(app, action="reminder", payload={
        "text": "Renew ID card", "when": "2030-04-01T09:00", "goal_id": goal["public_id"],
    })

    await tap(app, item)

    assert len(await app.dispatch.reminders.active()) == 1
    assert (await outcome(app, item)).startswith("Scheduled reminder #")


# ---- after a restart --------------------------------------------------------------------------------------------


async def left_behind(app, state, *, action="chat"):
    """A card accepted and left in `state`, as a stopped process leaves it."""
    item = await card(app, action=action)
    await app.store.decide_noticing(item["id"], "accepted", state, app.dispatch.now().isoformat())
    return item


@pytest.mark.parametrize("state", [noticings.FOLLOW_QUEUED, noticings.CLAIMED])
async def test_a_follow_up_that_never_started_runs_once_after_a_restart(make_app, state):
    app = make_app()
    app.script.contents = [REPLY]
    item = await left_behind(app, state)

    await app.noticings.recover()
    await app.noticings.recover()
    await settled(app)

    assert len(app.script.requests) == 1
    assert await outcome(app, item) == noticings.FOLLOW_REPLIED


@pytest.mark.parametrize(("state", "action"), [
    (noticings.FOLLOW_WORKING, "chat"), (noticings.CLAIMED, "reminder"), (noticings.CLAIMED, "cross_chat"),
])
async def test_work_that_may_have_started_is_not_repeated_and_is_said_once(make_app, state, action):
    app = make_app()
    item = await left_behind(app, state, action=action)

    await app.noticings.recover()
    await app.noticings.recover()
    await settled(app)

    assert app.script.requests == []
    assert await app.dispatch.reminders.active() == []
    assert await outcome(app, item) == noticings.FOLLOW_INTERRUPTED
    assert len(said(app)) == 1 and "haven't repeated it" in said(app)[0]


async def test_an_old_tap_is_not_revived(make_app):
    app = make_app()
    item = await left_behind(app, noticings.FOLLOW_QUEUED)
    app.dispatch.now.advance(days=2)

    await app.noticings.recover()
    await settled(app)

    assert app.script.requests == [] and said(app) == []
    assert await outcome(app, item) == noticings.FOLLOW_TOO_OLD
    assert any("Draft packing list" in event for event in await owner_events(app))


async def test_cards_accepted_before_this_and_finished_ones_are_left_alone(make_app):
    app = make_app()
    old = await left_behind(app, "Following up in your DM.")  # every earlier follow-up kept these words
    done = await left_behind(app, noticings.FOLLOW_REPLIED)

    await app.noticings.recover()
    await settled(app)

    assert app.script.requests == [] and said(app) == []
    assert await outcome(app, old) == "Following up in your DM."
    assert await outcome(app, done) == noticings.FOLLOW_REPLIED


async def test_two_runs_of_one_follow_up_call_the_model_once(make_app):
    app = make_app()
    app.script.contents = [REPLY, REPLY]
    item = await left_behind(app, noticings.FOLLOW_QUEUED)
    row = await app.store.get_noticing(item["id"])

    await asyncio.gather(app.noticings._follow_up(row), app.noticings._follow_up(row))

    assert len(app.script.requests) == 1
