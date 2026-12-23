"""What a turn's result does to the read cursor, catch-up and follow-ups (dom.turn_result), and the dispatch around it.

The dispatch tests here hold a turn at an exact point with explicit events (`SendGate`), never with sleeps."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from datetime import datetime, timedelta
from errno import ENETUNREACH
from types import SimpleNamespace

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramMigrateToChat, TelegramNetworkError, TelegramRetryAfter
from aiogram.methods import SendMessage
from aiohttp import ClientConnectorError

import dom.dispatch as dispatch_module
from dom.actions import Actions, Bubble
from dom.active_context.service import PacTurn, View
from dom.dispatch import Dispatcher
from dom.escalation import RetryTask
from dom.models import StoredMessage
from dom.presence import Presence
from dom.telegram import executor, handlers
from dom.turn_result import AfterTurn, TurnResult, after_turn, pending_followups, rest_wait_as_catch_up
from dom.telegram.owner import set_global_preset
from test_studio import connect, studio_server  # noqa: F401  studio_server is a fixture
from test_active_context_service import pac, screened_turn  # noqa: F401  pac is a fixture
from test_ephemeral import PRIVATE
from test_owner_events import events
from test_traits import put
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


def restart(app, **later) -> None:
    """A process restart: a fresh dispatcher, `later` on, that knows only what the store kept."""
    clock = Clock(app.dispatch.now() + timedelta(**later))
    presence = Presence(app.store, app.dispatch.presence.tz, FixedRandom(), clock)
    app.dispatch = Dispatcher(app, presence, None, no_sleep, clock)


def sent_texts(app, chat_id=OWNER) -> list[str]:
    return [call[2] for call in app.bot.of("send", chat_id)]


async def replies_recorded(app, chat_id=OWNER) -> list[str]:
    return [m.text for m in await app.store.get_recent_chat_window(chat_id) if m.role == "assistant"]


def owner_message(app, msg_id: int, text: str):
    """The owner's DM message, dated by the dispatch's clock, so a restart later sees it as an old unread message."""
    return tg(OWNER, OWNER, text=text, msg_id=msg_id).model_copy(update={"date": app.dispatch.now()})


def topic_message(msg_id: int, thread_id: int | None, text: str, clock):
    return tg(GROUP, FRIEND, text=text, msg_id=msg_id).model_copy(
        update={"date": clock(), "message_thread_id": thread_id, "is_topic_message": thread_id is not None},
    )


async def test_a_message_arriving_mid_send_is_a_follow_up_and_stays_unread_until_it_is_answered(make_app):
    app = make_app(contents=(reply("first answer"), reply("and about that")))
    await online(app, OWNER)
    gate = SendGate(app.bot)

    await handlers.handle_message(app, owner_message(app, 1, "question"))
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

    restart(app, hours=6)
    await app.dispatch.tick()
    assert app.bot.of("send", GROUP) == []
    assert [(tid, count) for tid, count, _ in await app.store.get_unread_topics(GROUP)] == [(None, 1), (77, 1)]
    assert await app.store.is_catch_up_pending(GROUP, None) and await app.store.is_catch_up_pending(GROUP, 77)

    flood["on"] = False
    restart(app, minutes=1)  # only the stored flags carry the catch-up across it
    await app.dispatch.tick()
    sent = [(call[2], call[3]["message_thread_id"]) for call in app.bot.of("send", GROUP)]
    assert sent == [("general answer", None), ("alpha answer", 77)]
    assert all("messages that arrived while away: 1" in request["messages"][-1]["content"]
               for request in turn_requests(app)[-2:])
    assert await app.store.get_unread_topics(GROUP) == []
    assert not await app.store.is_catch_up_pending(GROUP, None) and not await app.store.is_catch_up_pending(GROUP, 77)


# ---- a delivery and its read cursor: one transaction, and what each interrupt leaves ---------------------------------


async def test_a_reply_and_its_read_cursor_land_in_one_transaction_or_neither_does(make_app, monkeypatch):
    app = make_app(contents=(reply("first try"),))
    await online(app, OWNER)
    advance, failed = app.store._advance_read, []

    def dies_moving_the_cursor(*args):
        if not failed:
            failed.append(args)
            raise RuntimeError("the process died inside the record's transaction")
        return advance(*args)

    monkeypatch.setattr(app.store, "_advance_read", dies_moving_the_cursor)
    await handlers.handle_message(app, owner_message(app, 1, "question"))
    await drain_dispatch(app.dispatch)

    assert failed[0][1:4] == (str(OWNER), 1, None)  # the delivery's own cursor write, through the trigger
    assert sent_texts(app) == ["first try"]  # Telegram took it
    assert await replies_recorded(app) == []  # but its record went with the failed cursor write
    assert (await app.store.get_unread(OWNER))[0] == 1


async def studio_owner(app, server) -> None:
    await connect(app, server)
    put(app.home, "presets/portrait.md", "---\noutfits: [casual, formal]\n---\nHello.")
    await set_global_preset(app, "portrait", "Owner")
    await online(app, OWNER)


def hold_voice(app) -> tuple[asyncio.Event, asyncio.Event]:
    """Hold the studio's voice send before Telegram until the test lets it go: (reached, release)."""
    reached, release = asyncio.Event(), asyncio.Event()
    send_voice = app.bot.send_voice

    async def held(chat_id, file, **options):
        reached.set()
        await release.wait()
        return await send_voice(chat_id, file, **options)

    app.bot.send_voice = held
    return reached, release


def delivered_kinds(app) -> list[str]:
    return [call[0] for call in app.bot.calls if call[0] in ("send", "voice")]


async def test_every_delivered_message_moves_the_cursor_inside_its_own_record_and_nowhere_else(
    make_app, studio_server, monkeypatch,
):
    app = make_app(contents=(json.dumps({"bubbles": ["hey", "listen"], "voice": "Good morning"}),))
    await studio_owner(app, studio_server)
    record, mark = app.store.record_new_message, app.store.mark_chat_read
    hooked, separate = [], []

    async def spy_record(message, **kwargs):
        if message.role == "assistant":
            hooked.append(kwargs.get("commit_with") is not None)
        return await record(message, **kwargs)

    async def spy_mark(*args, **kwargs):
        separate.append(args)
        return await mark(*args, **kwargs)

    monkeypatch.setattr(app.store, "record_new_message", spy_record)
    monkeypatch.setattr(app.store, "mark_chat_read", spy_mark)
    await handlers.handle_message(app, owner_message(app, 1, "say it out loud too"))
    await drain_dispatch(app.dispatch)

    assert delivered_kinds(app) == ["send", "send", "voice"]
    assert hooked == [True, True, True]  # both bubbles and the studio's voice carry the cursor in their record
    assert separate == []  # and no second, separate cursor write follows any of them
    assert await app.store.get_unread(OWNER) == (0, None)


async def test_a_media_only_reply_is_read_once_queued_and_its_media_recorded_when_it_lands(make_app, studio_server):
    app = make_app(contents=(json.dumps({"voice": "Good morning"}),))
    await studio_owner(app, studio_server)
    reached, release = hold_voice(app)
    await handlers.handle_message(app, owner_message(app, 1, "send me a voice note"))
    await asyncio.wait_for(reached.wait(), timeout=5)
    await app.dispatch._wait_for_turns(OWNER)  # the turn itself is over; only its media is still on its way

    assert await app.store.get_unread(OWNER) == (0, None)  # read when queued, before anything is recorded
    assert await replies_recorded(app) == []
    release.set()
    await drain_dispatch(app.dispatch)
    assert delivered_kinds(app) == ["voice"]
    assert await replies_recorded(app) == ["[voice] Good morning"]
    assert await app.store.get_unread(OWNER) == (0, None)


async def test_late_media_of_an_older_turn_never_ends_a_newer_pending_catch_up(make_app, studio_server):
    app = make_app(contents=(json.dumps({"bubbles": ["hey"], "voice": "Good morning"}),))
    await studio_owner(app, studio_server)
    reached, release = hold_voice(app)
    await handlers.handle_message(app, owner_message(app, 1, "say it out loud"))
    await asyncio.wait_for(reached.wait(), timeout=5)
    await app.dispatch._wait_for_turns(OWNER)
    assert sent_texts(app) == ["hey"]

    # Meanwhile a newer message came in, and its catch-up turn hit the flood limit before sending anything: it is
    # unread and pending as a catch-up. Then the older turn's voice lands, and its record re-marks message 1 read.
    await app.store.record_new_message(StoredMessage(
        chat_id=str(OWNER), msg_id=2, sender_user_id=OWNER, visibility_scope=app.store.visibility_for(OWNER),
        text="and another thing", created_at=app.dispatch.now().isoformat(),
    ))
    await app.store.set_catch_up_pending(OWNER, None, True)
    release.set()
    await drain_dispatch(app.dispatch)

    assert delivered_kinds(app) == ["send", "voice"]
    count, newest = await app.store.get_unread(OWNER)
    assert (count, newest.msg_id) == (1, 2)
    assert await app.store.is_catch_up_pending(OWNER, None)  # still a catch-up: the cursor did not move


async def test_the_catch_up_flag_ends_only_when_the_cursor_moves(make_app):
    app = make_app()
    store = app.store
    await online(app, OWNER)
    for msg_id in (1, 2):
        await store.record_new_message(StoredMessage(
            chat_id=str(OWNER), msg_id=msg_id, sender_user_id=OWNER, visibility_scope=store.visibility_for(OWNER),
            text=f"message {msg_id}", created_at=app.dispatch.now().isoformat(),
        ))
    await store.mark_chat_read(OWNER, 1)
    await store.set_catch_up_pending(OWNER, None, True)
    await store.mark_chat_read(OWNER, 1)  # nothing new is read
    assert await store.is_catch_up_pending(OWNER, None)
    await store.mark_chat_read(OWNER, 2)
    assert not await store.is_catch_up_pending(OWNER, None)


async def test_an_interrupt_before_the_send_sends_nothing_and_the_next_start_answers_once(make_app, monkeypatch):
    app = make_app(contents=(
        reply("never sent: long enough that typing it takes a moment"), reply("answered after the restart"),
    ))
    await online(app, OWNER)
    typing, stopped = asyncio.Event(), asyncio.Event()

    async def hold_typing(_seconds):  # the first bubble's typing pause comes before the send boundary
        typing.set()
        try:
            await asyncio.Future()
        finally:
            stopped.set()

    monkeypatch.setattr(app, "sleep", hold_typing)
    await handlers.handle_message(app, owner_message(app, 1, "question"))
    await asyncio.wait_for(typing.wait(), timeout=5)
    await app.dispatch.close()  # shutdown cancels a turn that has not committed to sending

    assert stopped.is_set()
    assert sent_texts(app) == [] and await replies_recorded(app) == []
    assert await app.store.pending_sends(OWNER) == []  # nothing crossed the send boundary: nothing to finish
    assert (await app.store.get_unread(OWNER))[0] == 1

    monkeypatch.setattr(app, "sleep", no_sleep)
    restart(app, minutes=1)
    await app.dispatch.tick()
    assert sent_texts(app) == ["answered after the restart"]
    assert await app.store.get_unread(OWNER) == (0, None)


class DiesRecording:
    """Telegram took a reply's message, and its record transaction then fails (a full disk, say, or the process dying
    right there): the assistant records numbered in `which` (1 = the reply's first message) raise. The store is left
    exactly as such a crash leaves it: the message in the chat, no record of it, and the cursor where it was."""

    def __init__(self, app, monkeypatch, *which: int):
        self.real, self.which, self.count = app.store.record_new_message, set(which), 0
        monkeypatch.setattr(app.store, "record_new_message", self.record)

    async def record(self, message, **kwargs):
        if message.role == "assistant":
            self.count += 1
            if self.count in self.which:
                raise sqlite3.OperationalError("disk I/O error")
        return await self.real(message, **kwargs)


def outcomes(turns) -> list[str]:
    return [turn["outcome"] for turn in turns]


async def test_a_crash_after_telegrams_ack_resends_that_message_once_word_for_word(make_app, monkeypatch):
    app = make_app(contents=(reply("first try"), reply("never composed")))
    await online(app, OWNER)
    dies = DiesRecording(app, monkeypatch, 1)
    await handlers.handle_message(app, owner_message(app, 1, "question"))
    await drain_dispatch(app.dispatch)
    assert sent_texts(app) == ["first try"]  # Telegram took it
    assert await replies_recorded(app) == []
    assert (await app.store.get_unread(OWNER))[0] == 1  # the cursor never moved without the record
    assert len(await app.store.pending_sends(OWNER)) == 1  # the send is uncertain

    monkeypatch.setattr(app.store, "record_new_message", dies.real)
    restart(app, minutes=1)
    await app.dispatch.tick()
    assert sent_texts(app) == ["first try", "first try"]  # one repeat, the same words, rather than a new answer
    assert len(turn_requests(app)) == 1  # no model call
    assert await replies_recorded(app) == ["first try"]
    assert await app.store.get_unread(OWNER) == (0, None)
    assert await app.store.pending_sends(OWNER) == []
    assert "Resent after an interrupted send (1)" in outcomes(await app.store.recent_turns(str(OWNER)))


async def test_a_send_that_times_out_where_telegram_may_have_taken_it_is_resent_once_on_the_next_tick(make_app):
    app = make_app(contents=(reply("the answer"), reply("never composed")))
    await online(app, OWNER)
    real_send = app.bot.send_message
    timeouts = {"left": 1}

    async def taken_then_timed_out(chat_id, text, **kw):
        sent = await real_send(chat_id, text, **kw)
        if timeouts["left"]:
            timeouts["left"] -= 1
            raise TelegramNetworkError(method=SendMessage(chat_id=chat_id, text=text), message="request timed out")
        return sent

    app.bot.send_message = taken_then_timed_out
    await handlers.handle_message(app, owner_message(app, 1, "question"))
    await drain_dispatch(app.dispatch)
    assert sent_texts(app) == ["the answer"]
    assert (await app.store.get_unread(OWNER))[0] == 1

    app.dispatch.now.advance(minutes=1)  # the same process: its next tick settles the send before anything else
    await app.dispatch.tick()
    assert sent_texts(app) == ["the answer", "the answer"]
    assert len(turn_requests(app)) == 1
    assert await app.store.get_unread(OWNER) == (0, None)
    assert await app.store.pending_sends(OWNER) == []


def two_bubbles() -> str:
    return json.dumps({"bubbles": [{"text": "one"}, {"text": "two"}]})


async def test_a_crash_while_bubble_two_reaches_telegram_resends_it_once(make_app, monkeypatch):
    app = make_app(contents=(two_bubbles(),))
    await online(app, OWNER)
    dies = DiesRecording(app, monkeypatch, 2)  # "one" recorded and read the message; "two" reached Telegram only
    await handlers.handle_message(app, owner_message(app, 1, "tell me a story"))
    await drain_dispatch(app.dispatch)
    assert sent_texts(app) == ["one", "two"]
    assert await replies_recorded(app) == ["one"]
    assert await app.store.get_unread(OWNER) == (0, None)  # read with "one": no turn would ever replay the rest

    monkeypatch.setattr(app.store, "record_new_message", dies.real)
    restart(app, minutes=1)
    await app.dispatch.tick()
    assert sent_texts(app) == ["one", "two", "two"]  # at most the one message in flight repeats
    assert await replies_recorded(app) == ["one", "two"]
    assert len(turn_requests(app)) == 1
    assert await app.store.pending_sends(OWNER) == []


async def test_a_reply_cut_off_after_bubble_one_sends_the_rest_without_a_repeat(make_app):
    """The connection drops before bubble two reaches Telegram: the rest goes once, nothing shows twice."""
    app = make_app(contents=(two_bubbles(),))
    await online(app, OWNER)
    real_send = app.bot.send_message
    drops = {"left": 1}

    async def drops_before_two(chat_id, text, **kw):
        if text == "two" and drops["left"]:
            drops["left"] -= 1
            raise TelegramNetworkError(method=SendMessage(chat_id=chat_id, text=text), message="connection reset")
        return await real_send(chat_id, text, **kw)

    app.bot.send_message = drops_before_two
    await handlers.handle_message(app, owner_message(app, 1, "tell me a story"))
    await drain_dispatch(app.dispatch)
    assert sent_texts(app) == ["one"]

    restart(app, minutes=1)
    await app.dispatch.tick()
    assert sent_texts(app) == ["one", "two"]
    assert await replies_recorded(app) == ["one", "two"]
    assert len(turn_requests(app)) == 1


async def test_a_reply_cut_off_more_than_ten_minutes_ago_is_not_resent_and_the_owner_is_told_once(
    make_app, monkeypatch,
):
    app = make_app(contents=(reply("first try"), reply("never composed")))
    await online(app, OWNER)
    dies = DiesRecording(app, monkeypatch, 1)
    await handlers.handle_message(app, owner_message(app, 1, "question"))
    await drain_dispatch(app.dispatch)
    before = len(await events(app))

    monkeypatch.setattr(app.store, "record_new_message", dies.real)
    restart(app, minutes=11)
    await app.dispatch.tick()
    await app.dispatch.tick()
    assert sent_texts(app) == ["first try"]
    assert len(turn_requests(app)) == 1  # not answered again in other words either
    assert await app.store.get_unread(OWNER) == (0, None)
    assert await app.store.pending_sends(OWNER) == []
    [told] = (await events(app))[before:]
    assert "cut off" in told["text"] and "11 minutes old" in told["text"]


async def test_a_resend_that_fails_too_is_given_up_on_and_the_owner_told(make_app, monkeypatch):
    app = make_app(contents=(reply("first try"), reply("never composed")))
    await online(app, OWNER)
    dies = DiesRecording(app, monkeypatch, 1, 2)  # the reply, then its resend
    await handlers.handle_message(app, owner_message(app, 1, "question"))
    await drain_dispatch(app.dispatch)
    before = len(await events(app))
    restart(app, minutes=1)
    await app.dispatch.tick()  # the resend reaches Telegram and fails before its record too: given up at once
    assert sent_texts(app) == ["first try", "first try"]
    assert await app.store.pending_sends(OWNER) == []
    assert await app.store.get_unread(OWNER) == (0, None)
    [told] = (await events(app))[before:]
    assert "sending it again failed too" in told["text"]

    monkeypatch.setattr(app.store, "record_new_message", dies.real)
    restart(app, minutes=1)
    await app.dispatch.tick()
    assert sent_texts(app) == ["first try", "first try"]  # never a third time
    assert len(turn_requests(app)) == 1


async def test_a_resend_cut_off_by_a_crash_is_given_up_on_at_the_next_dispatch(make_app, monkeypatch):
    app = make_app(contents=(reply("first try"),))
    await online(app, OWNER)
    DiesRecording(app, monkeypatch, 1)
    await handlers.handle_message(app, owner_message(app, 1, "question"))
    await drain_dispatch(app.dispatch)
    await app.store.mark_resent(OWNER, None)  # as a process that died mid-resend leaves it
    before = len(await events(app))
    restart(app, minutes=1)
    await app.dispatch.tick()
    assert sent_texts(app) == ["first try"]
    assert await app.store.pending_sends(OWNER) == []
    [told] = (await events(app))[before:]
    assert "sending it again failed too" in told["text"]


async def test_a_cut_off_reply_in_one_topic_is_finished_there_before_another_topics_turn(make_app, monkeypatch):
    app = make_app(contents=(reply("alpha answer"), reply("beta answer")))
    await online(app, GROUP)
    dies = DiesRecording(app, monkeypatch, 1)
    await handlers.handle_message(app, topic_message(1, 77, "alpha question", app.dispatch.now))
    await drain_dispatch(app.dispatch)
    assert [(tid, count) for tid, count, _ in await app.store.get_unread_topics(GROUP)] == [(77, 1)]

    monkeypatch.setattr(app.store, "record_new_message", dies.real)
    restart(app, minutes=1)
    await handlers.handle_message(app, topic_message(2, 88, "beta question", app.dispatch.now))
    await drain_dispatch(app.dispatch)

    sent = [(call[2], call[3]["message_thread_id"]) for call in app.bot.of("send", GROUP)]
    assert sent == [("alpha answer", 77), ("alpha answer", 77), ("beta answer", 88)]
    assert len(turn_requests(app)) == 2  # topic 88's own turn; topic 77 got no new one
    assert FOLLOW_UP_NOTE not in turn_requests(app)[-1]["messages"][-1]["content"]
    assert await app.store.get_unread_topics(GROUP) == []
    assert await app.store.pending_sends(GROUP) == []


@pytest.mark.parametrize(
    ("sent", "sticker_sent", "gif_sent", "texts", "sticker", "gif"),
    [
        (0, False, False, ["one", "two"], "👍", "party"),
        (1, False, False, ["two"], "👍", "party"),
        (2, False, False, [], "👍", "party"),
        (2, True, False, [], None, "party"),
        (2, True, True, [], None, None),
        (3, False, False, [], None, None),  # more text than bubbles: the media fallback line went, nothing is left
    ],
)
def test_unsent_is_the_rest_of_a_reply_in_its_delivery_order(sent, sticker_sent, gif_sent, texts, sticker, gif):
    reply_actions = Actions(bubbles=[Bubble(text="one"), Bubble(text="two")], sticker="👍", gif="party", react="🔥")
    rest = executor.unsent(reply_actions, sent, sticker_sent=sticker_sent, gif_sent=gif_sent)
    assert ([b.text for b in rest.bubbles], rest.sticker, rest.gif, rest.react) == (texts, sticker, gif, None)


async def test_a_reply_cut_off_by_a_flood_wait_is_read_logged_and_not_replayed(make_app):
    app = make_app(contents=(json.dumps({"bubbles": [{"text": "part one"}, {"text": "part two"}]}),
                             reply("sorry, that cut out")))
    await online(app, OWNER)
    real_send = app.bot.send_message
    flood = {"on": True}

    async def floods_the_second(chat_id, text, **kw):
        if flood["on"] and text == "part two":
            raise TelegramRetryAfter(method=SendMessage(chat_id=chat_id, text=text), message="flood", retry_after=60)
        return await real_send(chat_id, text, **kw)

    app.bot.send_message = floods_the_second
    await handlers.handle_message(app, owner_message(app, 1, "question"))
    await drain_dispatch(app.dispatch)
    assert sent_texts(app) == ["part one"]
    assert await app.store.get_unread(OWNER) == (0, None)
    [turn] = await app.store.recent_turns(str(OWNER))
    assert turn["outcome"] == "Partially sent (1), flood limited"

    flood["on"] = False
    app.dispatch.now.advance(minutes=1)
    await app.dispatch.tick()
    assert sent_texts(app) == ["part one"]
    await handlers.handle_message(app, owner_message(app, 6000, "what was the rest?"))
    await drain_dispatch(app.dispatch)
    prompt = turn_requests(app)[-1]["messages"][-1]["content"]
    assert "reply to message 1 may be missing" in prompt
    assert "part one" in prompt and "part two" not in prompt
    assert sent_texts(app) == ["part one", "sorry, that cut out"]


# ---- connect failures: a short outage never loses a reply, nor answers it twice -----------------------------------


def connect_failure(chat_id, text) -> TelegramNetworkError:
    """The connection itself failed: no request left, so Telegram certainly took nothing."""
    error = TelegramNetworkError(method=SendMessage(chat_id=chat_id, text=text), message="Cannot connect")
    error.__cause__ = ClientConnectorError(
        SimpleNamespace(host="api.telegram.org", port=443, ssl=True, is_ssl=True),
        OSError(ENETUNREACH, "Network is unreachable"),
    )
    return error


def timed_out(chat_id, text) -> TelegramNetworkError:
    return TelegramNetworkError(method=SendMessage(chat_id=chat_id, text=text), message="request timed out")


@pytest.mark.parametrize(("exc", "uncertain"), [
    (connect_failure(OWNER, "x"), False),  # never reached Telegram
    (timed_out(OWNER, "x"), True),  # may have
    (sqlite3.OperationalError("disk I/O error"), True),  # Telegram took it, the record failed
    (asyncio.CancelledError(), False),
    (RuntimeError("a bug"), False),
])
def test_which_send_failures_leave_a_reply_to_finish(exc, uncertain):
    assert dispatch_module._send_uncertain(exc) is uncertain


async def test_a_connect_failure_before_anything_went_out_is_retried_as_a_turn_not_resent(make_app):
    app = make_app(contents=(reply("the answer"), reply("the answer, composed again")))
    await online(app, OWNER)
    real_send, down = app.bot.send_message, {"on": True}

    async def unreachable(chat_id, text, **kw):
        if down["on"]:
            raise connect_failure(chat_id, text)
        return await real_send(chat_id, text, **kw)

    app.bot.send_message = unreachable
    await handlers.handle_message(app, owner_message(app, 1, "question"))
    await drain_dispatch(app.dispatch)
    assert sent_texts(app) == []
    assert await app.store.pending_sends(OWNER) == []  # nothing can be in the chat: nothing to finish
    assert (await app.store.get_unread(OWNER))[0] == 1

    down["on"] = False
    app.dispatch.now.advance(minutes=1)
    await app.dispatch.tick()
    assert sent_texts(app) == ["the answer, composed again"]  # today's retry: the turn runs again
    assert len(turn_requests(app)) == 2
    assert await app.store.get_unread(OWNER) == (0, None)


async def test_a_connect_failure_after_bubble_one_keeps_the_rest_through_the_outage(make_app):
    app = make_app(contents=(two_bubbles(), reply("and about the second")))
    await online(app, OWNER)
    real_send, net = app.bot.send_message, {"down": False, "dropped": False}

    async def drops_at_two(chat_id, text, **kw):
        if text == "two" and not net["dropped"]:
            net["dropped"] = net["down"] = True  # the connection goes as bubble two leaves, and stays down
        if net["down"]:
            raise connect_failure(chat_id, text)
        return await real_send(chat_id, text, **kw)

    app.bot.send_message = drops_at_two
    await handlers.handle_message(app, owner_message(app, 1, "tell me a story"))
    await drain_dispatch(app.dispatch)
    assert sent_texts(app) == ["one"]
    [row] = await app.store.pending_sends(OWNER)  # part went out: a turn run again would answer in other words
    assert (row["sent"], row["resent"]) == (1, 0)
    before = len(await events(app))

    # Still down: the resend fails to connect, which doesn't use it up, and the new message waits behind it.
    await handlers.handle_message(app, owner_message(app, 2, "you there?"))
    await drain_dispatch(app.dispatch)
    await app.dispatch.tick()
    assert sent_texts(app) == ["one"]
    assert len(turn_requests(app)) == 1
    [row] = await app.store.pending_sends(OWNER)
    assert (row["sent"], row["resent"]) == (1, 0)

    net["down"] = False
    app.dispatch.now.advance(minutes=2)  # past a fresh message's debounce: the tick owns the waiting message now
    await app.dispatch.tick()
    assert sent_texts(app) == ["one", "two", "and about the second"]
    assert len(turn_requests(app)) == 2
    assert await app.store.pending_sends(OWNER) == []
    assert await app.store.get_unread(OWNER) == (0, None)
    assert len(await events(app)) == before  # finished, so nothing to tell


async def test_a_resend_cut_by_a_connect_failure_goes_on_from_what_it_sent(make_app):
    app = make_app(contents=(two_bubbles(),))
    await online(app, OWNER)
    real_send, calls = app.bot.send_message, {"n": 0}

    async def flaky(chat_id, text, **kw):
        calls["n"] += 1
        if calls["n"] == 3:  # the resend's second message: the connection fails
            raise connect_failure(chat_id, text)
        sent = await real_send(chat_id, text, **kw)
        if calls["n"] == 1:  # Telegram took it, and the answer timed out
            raise timed_out(chat_id, text)
        return sent

    app.bot.send_message = flaky
    await handlers.handle_message(app, owner_message(app, 1, "tell me a story"))
    await drain_dispatch(app.dispatch)
    app.dispatch.now.advance(minutes=1)
    await app.dispatch.tick()  # "one" again, then "two" can't connect
    assert sent_texts(app) == ["one", "one"]
    [row] = await app.store.pending_sends(OWNER)
    assert (row["sent"], row["resent"]) == (1, 0)  # the resend's own progress is recorded
    await app.dispatch.tick()
    assert sent_texts(app) == ["one", "one", "two"]
    assert await app.store.pending_sends(OWNER) == []


async def test_a_network_error_before_the_send_boundary_leaves_nothing_to_finish(make_app, monkeypatch):
    app = make_app(contents=(
        reply("never sent: long enough that typing it takes a moment"), reply("answered on the retry"),
    ))
    await online(app, OWNER)
    noted, begin_send = [], app.store.begin_send

    async def spy(*args, **kwargs):
        noted.append(args)
        return await begin_send(*args, **kwargs)

    async def typing_fails(_seconds):  # the typing pause comes before the send boundary
        raise timed_out(OWNER, "")

    monkeypatch.setattr(app.store, "begin_send", spy)
    monkeypatch.setattr(app, "sleep", typing_fails)
    await handlers.handle_message(app, owner_message(app, 1, "question"))
    await drain_dispatch(app.dispatch)
    assert len(noted) == 1  # the reply was noted, and its send never committed
    assert sent_texts(app) == [] and await app.store.pending_sends(OWNER) == []

    monkeypatch.setattr(app, "sleep", no_sleep)
    app.dispatch.now.advance(minutes=1)
    await app.dispatch.tick()
    assert sent_texts(app) == ["answered on the retry"]


async def test_a_private_group_reply_is_never_noted_for_a_resend(make_app, monkeypatch):
    app = make_app(contents=(PRIVATE, PRIVATE))
    app.config = app.config.model_copy(update={"ephemeral_replies": True})
    await online(app, GROUP)
    noted, begin_send = [], app.store.begin_send

    async def spy(*args, **kwargs):
        noted.append(args)
        return await begin_send(*args, **kwargs)

    monkeypatch.setattr(app.store, "begin_send", spy)
    await handlers.handle_message(app, tg(GROUP, OWNER))
    await drain_dispatch(app.dispatch)
    [sent] = app.bot.of("send", GROUP)
    assert sent[2] == "Owner-only answer." and sent[3]["ephemeral_message_parameters"] is not None
    assert noted == []  # its chat event is its record (see test_ephemeral): a resend could repeat it in the group


# ---- the owner-status re-check -------------------------------------------------------------------------------------


async def user_message(app, chat_id, msg_id, text="where is he?"):
    store = app.store
    await store.record_new_message(StoredMessage(
        chat_id=str(chat_id), msg_id=msg_id, role="user", sender_user_id=OWNER if chat_id == OWNER else FRIEND,
        visibility_scope=store.visibility_for(chat_id) if chat_id == OWNER else f"chat:{chat_id}", text=text,
        created_at=app.dispatch.now().isoformat(),
    ))


async def cut_off(app, chat_id, trigger, actions, *, pac_turn=None, follow_ups=(), memory_check=None, late_voices=(),
                  late_turn=()):
    """A reply noted before its send and never settled, as a crash right after `begin_send` leaves it."""
    await app.store.begin_send(chat_id, None, trigger, at=app.dispatch.now(), reply_json=dispatch_module._reply_json(
        actions, pac_turn=pac_turn, follow_ups=list(follow_ups), memory_check=memory_check,
        late_voices=late_voices, late_turn=late_turn,
    ))


def told_cut_off(rows) -> list[str]:
    return [row["text"] for row in rows if "cut off" in row["text"]]


async def test_a_reply_cut_off_under_a_status_withdrawn_since_is_not_resent(pac, monkeypatch):
    import httpx

    from dom.jev import JevClient

    app = pac()
    turn = await screened_turn(app)  # the group hears the owner is out
    app.script.contents[:] = [reply("not this afternoon")]

    def respond(request):
        questions = json.loads(request.content)["questions"]
        if "leak" in questions:
            return httpx.Response(200, json={"answers": {"leak": {"type": "score", "score": 0}}})
        return httpx.Response(200, json={"answers": {"action": {"type": "choice", "choice": "reply", "confidence": 1}}})

    app.dispatch.jev = JevClient(httpx.AsyncClient(transport=httpx.MockTransport(respond)), "fake", "guard")
    await online(app, GROUP)
    DiesRecording(app, monkeypatch, 1)
    await handlers.handle_message(app, tg(text="where is he?", msg_id=11))
    await drain_dispatch(app.dispatch)
    assert sent_texts(app, GROUP) == ["not this afternoon"]
    [row] = await app.store.pending_sends(GROUP)
    noted = dispatch_module._cut_off(GROUP, row["reply_json"]).pac
    assert noted is not None and noted.withdrawn_mark == turn.withdrawn_mark
    assert json.dumps(list(noted.view.lines)) == json.dumps(list(turn.view.lines)) != "[]"

    await app.active_context.notes.callback("pause", None)  # the owner takes it back
    before = len(await events(app))
    app.dispatch.now.advance(minutes=1)
    await app.dispatch.tick()
    assert sent_texts(app, GROUP) == ["not this afternoon"]  # not repeated to a chat that may no longer hear it
    assert await app.store.pending_sends(GROUP) == []
    assert (await app.store.get_unread(GROUP))[0] == 0
    [told] = told_cut_off((await events(app))[before:])
    assert "what this chat may know about you changed" in told and "status" not in told


async def test_a_reply_cut_off_under_a_status_still_in_view_is_resent_and_linked_to_it(pac):
    app = pac()
    turn = await screened_turn(app)
    await online(app, GROUP)
    await user_message(app, GROUP, 11)
    await cut_off(app, GROUP, 11, Actions(bubbles=[Bubble(text="not this afternoon")]), pac_turn=turn)
    await app.dispatch.tick()
    assert sent_texts(app, GROUP) == ["not this afternoon"]
    links = app.store._conn.execute("SELECT COUNT(*) FROM pac_reply_heard").fetchone()[0]
    assert links == len(turn.view.heard) > 0  # linked to what the chat heard, as a first send is (PAC §6.5)


async def test_a_reply_cut_off_under_directives_only_is_resent_and_never_called_a_shared_status(pac):
    app = pac()
    await online(app, GROUP)
    await user_message(app, GROUP, 11)
    directives = PacTurn(GROUP, View(GROUP, directives=("No stickers here.",)), 0, "")  # 0: nothing withdrawn
    assert directives.screened  # screened at compose time, yet no status of his was in it
    before = len(await events(app))
    await cut_off(app, GROUP, 11, Actions(bubbles=[Bubble(text="sure thing")]), pac_turn=directives)
    await app.dispatch.tick()
    assert sent_texts(app, GROUP) == ["sure thing"]
    assert told_cut_off((await events(app))[before:]) == []


# ---- what a resend settles, and every path settling a cut-off reply first -----------------------------------------


async def test_a_resend_settles_the_follow_up_and_memory_check_its_reply_carried(make_app, monkeypatch):
    app = make_app()
    await online(app, OWNER)
    await user_message(app, OWNER, 1, "question")
    await cut_off(app, OWNER, 1, Actions(bubbles=[Bubble(text="did you ask your sister?")]),
                  follow_ups=[7], memory_check=(3, "the owner's sister"))
    woven, checked = [], []

    async def weave(chat_id, texts, offered):
        woven.append((chat_id, texts, offered))

    async def check(app_, fact, texts):
        checked.append((fact, texts))
        return True

    monkeypatch.setattr(app.dispatch.follow_ups, "woven", weave)
    monkeypatch.setattr(dispatch_module.memory_recall, "checked_in_turn", check)
    await app.dispatch.tick()
    assert sent_texts(app) == ["did you ask your sister?"]
    assert woven == [(OWNER, ["did you ask your sister?"], [7])]
    assert checked == [((3, "the owner's sister"), ["did you ask your sister?"])]


async def test_a_cut_off_voice_note_is_named_to_the_owner_when_only_the_words_are_resent(make_app):
    app = make_app()
    await online(app, OWNER)
    await user_message(app, OWNER, 1, "sing me something")
    before = len(await events(app))
    await cut_off(app, OWNER, 1, Actions(bubbles=[Bubble(text="ok here goes")], voice="la la la"))
    await app.dispatch.tick()
    assert sent_texts(app) == ["ok here goes"]
    [told] = told_cut_off((await events(app))[before:])
    assert "not its voice note" in told


@pytest.mark.parametrize("path", ["late_document", "escalation_retry"])
async def test_every_path_into_a_turn_finishes_a_cut_off_reply_first(make_app, monkeypatch, path):
    app = make_app()
    await online(app, OWNER)
    await user_message(app, OWNER, 1, "read this")
    await cut_off(app, OWNER, 1, Actions(bubbles=[Bubble(text="the rest")]))
    seen = []

    async def turn(chat_id, *args, **kwargs):
        seen.append((sent_texts(app), await app.store.pending_sends(OWNER)))
        return dispatch_module.TopicResult(online=True, until=None)

    monkeypatch.setattr(app.dispatch, "_dispatch", turn)
    if path == "late_document":
        app.dispatch._landing_missed.add((OWNER, 1))
        await app.dispatch._late_document(
            SimpleNamespace(chat_id=OWNER, msg_id=1, thread_id=None), {"name": "a.pdf", "saved": "files/a.pdf"},
        )
    else:
        row = await app.store.get_message(OWNER, 1)
        await app.dispatch.retry_escalation(RetryTask(
            provider=None, chat_id=OWNER, msg_id=1, row_id=row.id, tool_results={}, away_count=0, skill=None,
        ))
    assert seen == [(["the rest"], [])]  # settled before the turn, never replaced by its note


async def test_a_note_that_would_replace_an_unsettled_one_tells_the_owner(make_app):
    app = make_app()
    first = await app.store.begin_send(OWNER, None, 1, '{"bubbles": []}', at=app.dispatch.now())
    second = await app.store.begin_send(OWNER, None, 2, '{"bubbles": []}', at=app.dispatch.now())
    assert first is None and second["trigger_msg_id"] == 1
    assert [row["trigger_msg_id"] for row in await app.store.pending_sends(OWNER)] == [2]


async def test_a_refused_resend_is_given_up_on_and_the_new_message_still_answered(make_app):
    app = make_app(contents=(reply("about the new one"), reply("fine")))
    await online(app, OWNER)
    await user_message(app, OWNER, 1, "question")
    await cut_off(app, OWNER, 1, Actions(bubbles=[Bubble(text="unconfirmed draft")]))
    real_send = app.bot.send_message

    async def refuses_the_rest(chat_id, text, **kw):
        if text == "unconfirmed draft":
            raise TelegramBadRequest(method=SendMessage(chat_id=chat_id, text=text), message="Bad Request: no")
        return await real_send(chat_id, text, **kw)

    app.bot.send_message = refuses_the_rest
    before = len(await events(app))
    await handlers.handle_message(app, owner_message(app, 2, "and another thing"))
    await drain_dispatch(app.dispatch)
    assert sent_texts(app) == ["about the new one"]  # not held up behind it
    assert await app.store.pending_sends(OWNER) == []
    assert await app.store.get_unread(OWNER) == (0, None)
    [told] = told_cut_off((await events(app))[before:])
    assert "sending it again failed too" in told
    prompt = turn_requests(app)[-1]["messages"][-1]["content"]
    assert "reply to message 1 may be missing" in prompt
    assert "never repeat an action" in prompt and "unconfirmed draft" not in prompt
    assert "Never infer that you found nothing" in prompt and "offer to check" in prompt
    await handlers.handle_message(app, owner_message(app, 6000, "new subject"))
    await drain_dispatch(app.dispatch)
    assert "reply to message 1 may be missing" not in turn_requests(app)[-1]["messages"][-1]["content"]
    assert sent_texts(app) == ["about the new one", "fine"]


async def test_exhausted_turn_recovery_is_local_to_the_original_topic(make_app):
    app = make_app(contents=[reply("lost reply")] * 3 + [reply("hello"), reply("sorry, it cut out")])
    await online(app, GROUP)
    real_send = app.bot.send_message

    async def refuse(chat_id, text, **kw):
        if text == "lost reply":
            raise TelegramBadRequest(method=SendMessage(chat_id=chat_id, text=text), message="Bad Request: no")
        return await real_send(chat_id, text, **kw)

    app.bot.send_message = refuse
    for mid, topic, text in [(1, 77, "question"), (2, 77, "?"), (3, 77, "still here"),
                             (4, 99, "another topic"), (6000, 77, "what happened?")]:
        await handlers.handle_message(app, topic_message(mid, topic, text, app.dispatch.now))
        await drain_dispatch(app.dispatch)
    prompts = [r["messages"][-1]["content"] for r in turn_requests(app)]
    assert ["may be missing or incomplete" in p for p in prompts] == [False] * 4 + [True]
    assert "reply to message 3 may be missing" in prompts[-1] and "lost reply" not in prompts[-1]
    assert sent_texts(app, GROUP) == ["hello", "sorry, it cut out"]


async def test_a_chat_that_migrates_during_a_resend_is_moved_and_the_owner_told(make_app):
    old, new = -4242, -1004242
    app = make_app()
    await online(app, old)
    await user_message(app, old, 1)
    await cut_off(app, old, 1, Actions(bubbles=[Bubble(text="the rest")]))

    async def migrates(chat_id, text, **kw):
        raise TelegramMigrateToChat(method=SendMessage(chat_id=chat_id, text=text), message="upgraded",
                                    migrate_to_chat_id=new)

    app.bot.send_message = migrates
    before = len(await events(app))
    await app.dispatch.tick()
    assert await app.store.resolve_chat_id(old) == str(new)
    assert await app.store.pending_sends(old) == [] and await app.store.pending_sends(new) == []
    [told] = told_cut_off((await events(app))[before:])
    assert "supergroup" in told


@pytest.mark.parametrize(("after_wake", "resent"), [(5, True), (11, False)])
async def test_a_cut_off_reply_waits_while_dom_sleeps_and_its_cutoff_counts_from_his_wake(make_app, after_wake, resent):
    app = make_app()
    app.dispatch.now.at = app.dispatch.now.at.replace(hour=2)
    await user_message(app, OWNER, 1, "question")
    await cut_off(app, OWNER, 1, Actions(bubbles=[Bubble(text="the rest")]))
    await app.dispatch.tick()
    assert sent_texts(app) == []  # never sent while he sleeps
    [row] = await app.store.pending_sends(OWNER)
    woke = datetime.fromisoformat(row["held_until"])

    before = len(await events(app))
    app.dispatch.now.at = woke + timedelta(minutes=after_wake)  # hours after it was written
    await app.dispatch.tick()
    assert ("the rest" in sent_texts(app)) is resent
    assert await app.store.pending_sends(OWNER) == []
    told = told_cut_off((await events(app))[before:])
    assert told == [] if resent else "11 minutes after I woke up" in told[0]


async def sleep_end(app):
    state, until = await app.dispatch.presence.state(OWNER, app.dispatch._habits())
    assert state == "asleep"
    return until


async def test_a_reply_already_stale_when_dom_falls_asleep_is_not_held_and_given_up_at_his_wake(make_app):
    app = make_app()
    await user_message(app, OWNER, 1, "question")
    await cut_off(app, OWNER, 1, Actions(bubbles=[Bubble(text="the rest")]))  # and Dom went down until the night
    app.dispatch.now.at = (app.dispatch.now.at + timedelta(days=1)).replace(hour=2)
    await app.dispatch.tick()
    [row] = await app.store.pending_sends(OWNER)
    assert row["held_until"] is None  # past the cutoff already: a wake can't make it fresh

    before = len(await events(app))
    app.dispatch.now.at = await sleep_end(app) + timedelta(minutes=5)
    await app.dispatch.tick()
    assert sent_texts(app) == []
    assert await app.store.pending_sends(OWNER) == []
    [told] = told_cut_off((await events(app))[before:])
    assert "minutes old" in told


async def test_a_reply_held_one_night_is_not_held_again_the_next(make_app):
    app = make_app()
    app.dispatch.now.at = app.dispatch.now.at.replace(hour=2)
    await user_message(app, OWNER, 1, "question")
    await cut_off(app, OWNER, 1, Actions(bubbles=[Bubble(text="the rest")]))
    await app.dispatch.tick()
    [row] = await app.store.pending_sends(OWNER)
    first_wake = row["held_until"]
    assert first_wake is not None

    app.dispatch.now.at = (datetime.fromisoformat(first_wake) + timedelta(days=1)).replace(hour=2)  # down all day
    await app.dispatch.tick()
    [row] = await app.store.pending_sends(OWNER)
    assert row["held_until"] == first_wake

    before = len(await events(app))
    app.dispatch.now.at = await sleep_end(app) + timedelta(minutes=5)
    await app.dispatch.tick()
    assert sent_texts(app) == []
    [told] = told_cut_off((await events(app))[before:])
    assert "after I woke up" in told


async def test_an_early_wake_starts_the_cutoff_then_not_at_the_sleeps_planned_end(make_app):
    app = make_app()
    await online(app, OWNER)  # woken by the owner hours before the sleep's end
    await user_message(app, OWNER, 1, "question")
    await cut_off(app, OWNER, 1, Actions(bubbles=[Bubble(text="the rest")]))
    app.dispatch.now.advance(minutes=2)
    await app.store.hold_send(OWNER, None, app.dispatch.now() + timedelta(hours=6))  # held while asleep
    real_send, down = app.bot.send_message, {"on": True}

    async def unreachable(chat_id, text, **kw):
        if down["on"]:
            raise connect_failure(chat_id, text)
        return await real_send(chat_id, text, **kw)

    app.bot.send_message = unreachable
    await app.dispatch.tick()
    [row] = await app.store.pending_sends(OWNER)
    assert row["held_until"] == app.dispatch.now().isoformat()

    down["on"] = False
    before = len(await events(app))
    app.dispatch.now.advance(minutes=11)
    await app.dispatch.tick()
    assert sent_texts(app) == []
    [told] = told_cut_off((await events(app))[before:])
    assert "11 minutes after I woke up" in told


@pytest.mark.parametrize(("floods", "went"), [("a", []), ("b", ["a"])])
async def test_a_resend_stopped_by_flood_control_is_given_up_on_and_the_owner_told(make_app, floods, went):
    app = make_app()
    await online(app, OWNER)
    await user_message(app, OWNER, 1, "question")
    await cut_off(app, OWNER, 1, Actions(bubbles=[Bubble(text="a"), Bubble(text="b")]))
    real_send = app.bot.send_message

    async def flood(chat_id, text, **kw):
        if text == floods:
            raise TelegramRetryAfter(method=SendMessage(chat_id=chat_id, text=text), message="flood", retry_after=60)
        return await real_send(chat_id, text, **kw)

    app.bot.send_message = flood
    before = len(await events(app))
    await app.dispatch.tick()
    assert sent_texts(app) == went
    assert await app.store.pending_sends(OWNER) == []
    assert await app.store.get_unread(OWNER) == (0, None)
    [told] = told_cut_off((await events(app))[before:])
    assert "flood limit" in told


async def test_a_resent_sticker_that_fails_sends_no_emoji_in_its_place(make_app):
    app = make_app()
    await online(app, OWNER)
    await user_message(app, OWNER, 1, "question")
    await cut_off(app, OWNER, 1, Actions(bubbles=[Bubble(text="nice")], sticker="👍"))
    app.store._conn.execute("UPDATE pending_sends SET sent = 1")  # the words went out; the sticker didn't
    await app.dispatch.tick()
    assert sent_texts(app) == []  # Dom has no 👍 sticker: a first send says it as "👍", a resend says nothing
    assert await app.store.pending_sends(OWNER) == []


async def test_a_resend_stopped_mid_send_goes_on_at_the_next_dispatch_rather_than_given_up(make_app):
    app = make_app()
    await online(app, OWNER)
    await user_message(app, OWNER, 1, "question")
    await cut_off(app, OWNER, 1, Actions(bubbles=[Bubble(text="the rest")]))
    gate = SendGate(app.bot)
    task = asyncio.create_task(app.dispatch._decide(OWNER, background=True))
    text, _ = await gate.next()
    assert text == "the rest"
    task.cancel()  # a /sleep, or a shutdown, while it is on its way
    with pytest.raises(asyncio.CancelledError):
        await task
    [row] = await app.store.pending_sends(OWNER)
    assert row["resent"] == 0

    app.bot.send_message = gate.real
    before = len(await events(app))
    await app.dispatch.tick()
    assert sent_texts(app) == ["the rest"]
    assert told_cut_off((await events(app))[before:]) == []


async def test_a_reply_whose_last_message_was_recorded_still_settles_what_it_carried(make_app, monkeypatch):
    app = make_app()
    await online(app, OWNER)
    await user_message(app, OWNER, 1, "question")
    await cut_off(app, OWNER, 1, Actions(bubbles=[Bubble(text="did you ask your sister?")]),
                  follow_ups=[7], memory_check=(3, "the owner's sister"))
    app.store._conn.execute("UPDATE pending_sends SET sent = 1")  # recorded, then the process died before on_sent
    woven, checked = [], []

    async def weave(chat_id, texts, offered):
        woven.append((chat_id, texts, offered))

    async def check(app_, fact, texts):
        checked.append((fact, texts))
        return True

    monkeypatch.setattr(app.dispatch.follow_ups, "woven", weave)
    monkeypatch.setattr(dispatch_module.memory_recall, "checked_in_turn", check)
    await app.dispatch.tick()
    assert sent_texts(app) == []
    assert woven == [(OWNER, ["did you ask your sister?"], [7])]
    assert checked == [((3, "the owner's sister"), ["did you ask your sister?"])]


async def test_a_forgotten_chat_or_a_bot_change_takes_its_cut_off_replies_with_it(make_app):
    app = make_app()
    store = app.store
    await store.set_chat_auth_status(GROUP, "left")
    await store.begin_send(GROUP, None, 1, '{"bubbles": []}', at=app.dispatch.now())
    assert await store.forget_chat(GROUP)
    assert await store.pending_sends(GROUP) == []

    await store.adopt_bot(1001)
    await store.begin_send(OWNER, None, 1, '{"bubbles": []}', at=app.dispatch.now())
    await store.adopt_bot(2002)  # the new bot numbers its messages afresh: the old trigger id means nothing now
    assert await store.pending_sends(OWNER) == []


@pytest.mark.parametrize(("choice", "confidence", "expected"), [
    ("nudge", 0.99, True), ("nudge", 0.6, False), ("other", 0.99, False),
])
async def test_bare_lookup_followup_uses_the_existing_intent_call(make_app, choice, confidence, expected):
    from test_intent import ScriptedJev

    guessed = "My reply never went out. I have no note of that."
    app = make_app(contents=(reply(guessed), reply("A new topic.")))
    await online(app, OWNER)
    await app.store.record_new_message(StoredMessage(
        chat_id=str(OWNER), msg_id=1, role="user", sender_user_id=OWNER, authored=True,
        visibility_scope=app.store.visibility_for(OWNER), text="Did you find the origami guide?",
        created_at=app.dispatch.now().isoformat(),
    ))
    await app.store.mark_chat_read(OWNER, 1)
    app.dispatch._note_reply_gap(OWNER, None, 1)
    jev = ScriptedJev({"lookup_followup": {"type": "choice", "choice": choice, "confidence": confidence}})
    app.dispatch.jev = jev
    await handlers.handle_message(app, owner_message(app, 2, "Still here."))
    await drain_dispatch(app.dispatch)
    assert sent_texts(app) == (["My reply may have been cut off. I can't verify the result. Want me to check?"]
                               if expected else [guessed])
    await handlers.handle_message(app, owner_message(app, 6000, "New topic"))
    await drain_dispatch(app.dispatch)
    assert sent_texts(app)[-1] == "A new topic."
    assert ["lookup_followup" in q for _, q in jev.calls if "reminder" in q and "booking" in q] == [True, False]
    assert len(turn_requests(app)) == 2
