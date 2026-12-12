"""What a turn's result does to the read cursor, catch-up and follow-ups (dom.turn_result), and the dispatch around it.

The dispatch tests here hold a turn at an exact point with explicit events (`SendGate`), never with sleeps."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from datetime import timedelta

import pytest
from aiogram.exceptions import TelegramNetworkError, TelegramRetryAfter
from aiogram.methods import SendMessage

from dom.actions import Actions, Bubble
from dom.dispatch import Dispatcher
from dom.models import StoredMessage
from dom.presence import Presence
from dom.telegram import executor, handlers
from dom.turn_result import AfterTurn, TurnResult, after_turn, pending_followups, rest_wait_as_catch_up
from dom.telegram.owner import set_global_preset
from test_studio import connect, studio_server  # noqa: F401  studio_server is a fixture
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


async def test_a_resend_cut_off_too_is_given_up_on_and_the_owner_told(make_app, monkeypatch):
    app = make_app(contents=(reply("first try"), reply("never composed")))
    await online(app, OWNER)
    dies = DiesRecording(app, monkeypatch, 1, 2)  # the reply, then its resend
    await handlers.handle_message(app, owner_message(app, 1, "question"))
    await drain_dispatch(app.dispatch)
    restart(app, minutes=1)
    await app.dispatch.tick()  # the resend reaches Telegram and dies before its record too
    assert sent_texts(app) == ["first try", "first try"]
    before = len(await events(app))

    monkeypatch.setattr(app.store, "record_new_message", dies.real)
    restart(app, minutes=1)
    await app.dispatch.tick()
    assert sent_texts(app) == ["first try", "first try"]  # never a third time
    assert len(turn_requests(app)) == 1
    assert await app.store.get_unread(OWNER) == (0, None)
    [told] = (await events(app))[before:]
    assert "sending it again was cut off too" in told["text"]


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
    app = make_app(contents=(json.dumps({"bubbles": [{"text": "part one"}, {"text": "part two"}]}),))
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
