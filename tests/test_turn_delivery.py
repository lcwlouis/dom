"""What a turn's result does to the read cursor, catch-up and follow-ups (dom.turn_result), and the dispatch around it.

The dispatch tests here hold a turn at an exact point with explicit events (`SendGate`), never with sleeps."""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta

import pytest
from aiogram.exceptions import TelegramRetryAfter
from aiogram.methods import SendMessage

from dom.dispatch import Dispatcher
from dom.presence import Presence
from dom.telegram import handlers
from dom.turn_result import AfterTurn, TurnResult, after_turn, pending_followups, rest_wait_as_catch_up
from test_usage import online
from tghelpers import FRIEND, GROUP, OWNER, Clock, FixedRandom, drain_dispatch, no_sleep, tg, turn_requests

FOLLOW_UP_NOTE = "came in while you were answering"


# ---- the pure decision ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("result", "catch_up", "expected"),
    [
        # A reply went out: its first record already moved the cursor.
        (TurnResult(answered=True, read=True), False, AfterTurn(mark_read=False, mark_seen=False, keep_catch_up=False)),
        # Something went out that records nothing (a reaction, studio media queued): mark read now.
        (TurnResult(answered=True), False, AfterTurn(mark_read=True, mark_seen=False, keep_catch_up=False)),
        (TurnResult(answered=True), True, AfterTurn(mark_read=True, mark_seen=False, keep_catch_up=False)),
        # Nothing went out without a flood stop (a quiet model, a reply held back): read, and seen.
        (TurnResult(answered=False), False, AfterTurn(mark_read=True, mark_seen=True, keep_catch_up=False)),
        (TurnResult(answered=False), True, AfterTurn(mark_read=True, mark_seen=True, keep_catch_up=False)),
        # A flood stop after something went out: read through newest, once.
        (TurnResult(answered=True, flood_limited=True, read=True), False,
         AfterTurn(mark_read=False, mark_seen=False, keep_catch_up=False)),
        (TurnResult(answered=True, flood_limited=True), False,
         AfterTurn(mark_read=True, mark_seen=False, keep_catch_up=False)),
        (TurnResult(answered=True, flood_limited=True, read=True), True,
         AfterTurn(mark_read=False, mark_seen=False, keep_catch_up=False)),
        # A flood stop before anything went out: unread, and a catch-up stays one.
        (TurnResult(answered=False, flood_limited=True), False,
         AfterTurn(mark_read=False, mark_seen=False, keep_catch_up=False)),
        (TurnResult(answered=False, flood_limited=True), True,
         AfterTurn(mark_read=False, mark_seen=False, keep_catch_up=True)),
    ],
)
def test_after_turn(result, catch_up, expected):
    assert after_turn(result, catch_up=catch_up) == expected


@pytest.mark.parametrize(
    ("catch_up", "started_online", "expected"),
    [(False, True, False), (True, True, True), (False, False, True), (True, False, True)],
)
def test_rest_wait_as_catch_up(catch_up, started_online, expected):
    assert rest_wait_as_catch_up(catch_up=catch_up, started_online=started_online) is expected


@pytest.mark.parametrize(
    ("pending", "later", "completed", "bubble_out", "expected"),
    [
        ([], [], True, True, []),
        # A completed turn covered the follow-ups up to newest (5); newer ones stay.
        ([3, 5, 7], [], True, False, [7]),
        # What arrived while it ran becomes a follow-up only once a bubble went out.
        ([3], [6, 8], True, True, [6, 8]),
        ([3], [6, 8], True, False, []),
        # A failed turn covered nothing: its follow-ups wait for the retry.
        ([3, 5], [6], False, True, [3, 5, 6]),
        ([3, 5], [6], False, False, [3, 5]),
    ],
)
def test_pending_followups(pending, later, completed, bubble_out, expected):
    before = list(pending)
    assert pending_followups(pending, later, newest=5, completed=completed, bubble_out=bubble_out) == expected
    assert pending == before  # pure: the dispatch's list is not changed in place


# ---- the dispatch, held at exact points ----------------------------------------------------------------------------


def reply(text: str) -> str:
    return json.dumps({"bubbles": [{"text": text}]})


class SendGate:
    """Hold every `send_message` before it reaches Telegram until the test lets it go: `next()` waits for the next send
    to arrive and returns its text and the event that releases it. Past the gate the turn has crossed its send
    boundary (the attempt is committed); the send itself has not happened."""

    def __init__(self, bot):
        self.real = bot.send_message
        self.arrived: asyncio.Queue[tuple[str, asyncio.Event]] = asyncio.Queue()
        bot.send_message = self.send

    async def send(self, chat_id, text, **kw):
        go = asyncio.Event()
        await self.arrived.put((text, go))
        await go.wait()
        return await self.real(chat_id, text, **kw)

    async def next(self) -> tuple[str, asyncio.Event]:
        return await asyncio.wait_for(self.arrived.get(), timeout=5)  # a hang guard only: no test waits on time


def topic_message(msg_id: int, thread_id: int | None, text: str, clock):
    return tg(GROUP, FRIEND, text=text, msg_id=msg_id).model_copy(
        update={"date": clock(), "message_thread_id": thread_id, "is_topic_message": thread_id is not None},
    )


async def test_a_message_arriving_mid_send_is_a_follow_up_and_stays_unread_until_it_is_answered(make_app):
    app = make_app(contents=(reply("first answer"), reply("and about that")))
    await online(app, OWNER)
    gate = SendGate(app.bot)

    await handlers.handle_message(app, tg(OWNER, OWNER, text="question", msg_id=1))
    text, go = await gate.next()
    assert text == "first answer"
    # The first turn is committed: a newer message waits as a follow-up instead of cancelling it.
    await handlers.handle_message(app, tg(OWNER, OWNER, text="oh and also", msg_id=2))
    go.set()

    text, go = await gate.next()  # the follow-up turn, held before its send
    assert text == "and about that"
    count, newest = await app.store.get_unread(OWNER)
    assert (count, newest.msg_id) == (1, 2)  # the first turn read only through its own newest message
    go.set()
    await drain_dispatch(app.dispatch)

    note = turn_requests(app)[-1]["messages"][-1]["content"]
    assert f"Messages with IDs 2 {FOLLOW_UP_NOTE}" in note
    assert [call[2] for call in app.bot.of("send", OWNER)] == ["first answer", "and about that"]
    assert await app.store.get_unread(OWNER) == (0, None)


async def test_a_message_in_another_topic_mid_send_is_its_own_turn_not_a_follow_up(make_app):
    app = make_app(contents=(reply("alpha answer"), reply("beta answer")))
    await online(app, GROUP)
    gate = SendGate(app.bot)
    clock = app.dispatch.now

    await handlers.handle_message(app, topic_message(1, 77, "alpha question", clock))
    text, go = await gate.next()
    assert text == "alpha answer"
    await handlers.handle_message(app, topic_message(2, 88, "beta question", clock))
    go.set()

    text, go = await gate.next()
    assert text == "beta answer"
    # Topic 77's cursor moved with its reply; topic 88 is still unread, and its turn is not a follow-up of 77's.
    assert [(tid, count, msg.msg_id) for tid, count, msg in await app.store.get_unread_topics(GROUP)] == [(88, 1, 2)]
    go.set()
    await drain_dispatch(app.dispatch)

    assert all(FOLLOW_UP_NOTE not in request["messages"][-1]["content"] for request in turn_requests(app))
    sent = [(call[2], call[3]["message_thread_id"]) for call in app.bot.of("send", GROUP)]
    assert sent == [("alpha answer", 77), ("beta answer", 88)]
    assert await app.store.get_unread_topics(GROUP) == []


async def test_a_flood_stop_in_a_catch_up_keeps_every_topic_unread_and_pending_as_catch_up(make_app):
    app = make_app(contents=(reply("flooded"), reply("general answer"), reply("alpha answer")))
    await app.store.set_chat_auth_status(GROUP, "approved")
    app.dispatch.now.at = app.dispatch.now.at.replace(hour=2)  # asleep: these wait for the morning
    for message in (topic_message(10, None, "general question", app.dispatch.now),
                    topic_message(11, 77, "alpha question", app.dispatch.now)):
        await handlers.handle_message(app, message)
    await drain_dispatch(app.dispatch)

    real_send = app.bot.send_message
    flood = {"on": True}

    async def maybe_flood(chat_id, text, **kw):
        if flood["on"]:
            raise TelegramRetryAfter(method=SendMessage(chat_id=chat_id, text=text), message="flood", retry_after=60)
        return await real_send(chat_id, text, **kw)

    app.bot.send_message = maybe_flood

    def restart(at):
        clock = Clock(at)
        app.dispatch = Dispatcher(app, Presence(app.store, app.dispatch.presence.tz, FixedRandom(), clock), None,
                                  no_sleep, clock)

    restart(app.dispatch.now() + timedelta(hours=6))
    await app.dispatch.tick()
    assert app.bot.of("send", GROUP) == []
    assert [(tid, count) for tid, count, _ in await app.store.get_unread_topics(GROUP)] == [(None, 1), (77, 1)]
    assert await app.store.is_catch_up_pending(GROUP, None) and await app.store.is_catch_up_pending(GROUP, 77)

    flood["on"] = False
    restart(app.dispatch.now() + timedelta(minutes=1))  # a process restart: only the stored flags carry the catch-up
    await app.dispatch.tick()
    sent = [(call[2], call[3]["message_thread_id"]) for call in app.bot.of("send", GROUP)]
    assert sent == [("general answer", None), ("alpha answer", 77)]
    assert all("messages that arrived while away: 1" in request["messages"][-1]["content"]
               for request in turn_requests(app)[-2:])
    assert await app.store.get_unread_topics(GROUP) == []
    assert not await app.store.is_catch_up_pending(GROUP, None) and not await app.store.is_catch_up_pending(GROUP, 77)
