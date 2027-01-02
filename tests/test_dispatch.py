import asyncio
import json
from types import SimpleNamespace
from datetime import datetime, time, timedelta, timezone

import httpx
import pytest
from aiogram.types import PhotoSize
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramNetworkError
from aiogram.methods import SendMessage

from dom import turn_log
from dom.actions import Actions, Bubble
from dom.config import PresenceConfig
from dom.dispatch import NO_ANSWER_NOTICE, Arrival, Dispatcher
from dom.jev import JevClient, JevUnavailable
from dom.models import StoredMessage
from dom.telegram import executor
from dom.presence import Presence, parse_habits, read_habits
from dom.telegram.handlers import handle_message, to_incoming
from dom.usage import ModelCallSkipped
from test_agent import call as tool_call, said
from tghelpers import FRIEND, GROUP, NOW, OWNER, Clock, FixedRandom, drain_dispatch, go_offline, no_sleep, reaches, tg, turn_requests


class FakeJev:
    def __init__(self, action="reply", confidence=1, kapoh=0, failure=None, urgency=None, done=None, long=False, intent=None,
                 probabilities=None, effort=None):
        self.action, self.confidence, self.kapoh, self.effort = action, confidence, kapoh, effort
        self.probabilities = probabilities
        self.failure, self.urgency = failure, urgency
        self.done, self.long, self.intent = done, long, intent
        self.calls = []

    async def decide(self, state, questions):
        self.calls.append((state, questions))
        if self.failure:
            raise self.failure
        if "urgency" in questions:
            return {"urgency": {"type": "score", "score": self.urgency} if self.urgency is not None else None}
        if "kapoh" in questions:
            return {"kapoh": {"type": "score", "score": self.kapoh}}
        if "reminder" in questions:
            return dict(self.intent) if self.intent is not None else dict.fromkeys(questions)
        return {
            "action": {
                "type": "choice", "choice": self.action, "confidence": self.confidence,
                **({"probabilities": self.probabilities} if self.probabilities else {}),
            },
            "emoji": {"type": "choice", "choice": "👍"},
            "done": {"type": "choice", "choice": "yes", "confidence": self.done} if self.done is not None else None,
            "long": {"type": "choice", "choice": "yes", "confidence": 1} if self.long else None,
            **({"effort": {"type": "choice", "choice": self.effort, "confidence": 1}} if self.effort else {}),
        }


@pytest.fixture
def setup_dispatch(make_app):
    async def setup(jev=None, chat_id=GROUP, sleep=no_sleep):
        app = make_app()
        clock = Clock()
        presence = Presence(app.store, app.dispatch.presence.tz, FixedRandom(), clock)
        dispatch = app.dispatch = Dispatcher(app, presence, jev, sleep, clock)
        await app.store.set_chat_auth_status(chat_id, "approved")
        return app, dispatch, clock

    return setup


async def deliver(app, msg_id=1, **kwargs):
    await handle_message(app, tg(msg_id=msg_id, **kwargs))
    await drain_dispatch(app.dispatch)


@pytest.mark.parametrize("cancel_caller", [False, True])
async def test_migration_reserves_both_turn_slots_and_clears_the_old_chat(setup_dispatch, monkeypatch, cancel_caller):
    old, new = GROUP, -10666
    app, dispatch, clock = await setup_dispatch(chat_id=old)
    release_old, release_new, release_migration = (asyncio.Event() for _ in range(3))
    saving, old_entered, new_entered = (asyncio.Event() for _ in range(3))
    stopped = asyncio.Event()

    class Typing:
        stop = stopped.set

    msg = to_incoming(tg())
    dispatch._arrivals[old] = {msg.msg_id: Arrival(msg, typing=Typing())}
    dispatch._latest[old] = msg
    dispatch._first_notify[old] = clock()
    debounce = dispatch._debounces[old] = dispatch._spawn(asyncio.Event().wait())
    dispatch._interrupted[old] = {None: []}
    dispatch._followups[old] = {None: [msg.msg_id]}
    dispatch._trim_seq[old] = 2
    dispatch._stay_marks[old] = msg.msg_id
    dispatch._stay_pending[old] = None
    stay = dispatch._stay_running[old] = dispatch._spawn(asyncio.Event().wait())
    dispatch._group_no_answer_at[old] = clock()
    dispatch.note_admin(old, True)
    dispatch.prompt_cache.snapshot(app.home, "group", old, [], clock())

    real_migrate = app.store.migrate_chat

    async def save(*args, **kwargs):
        saving.set()
        await release_migration.wait()
        return await real_migrate(*args, **kwargs)

    async def turn(chat_id, entered, release):
        async with dispatch._dispatch_slot(chat_id, wait_media=False):
            entered.set()
            await release.wait()

    monkeypatch.setattr(app.store, "migrate_chat", save)
    turns = [asyncio.create_task(turn(old, old_entered, release_old)),
             asyncio.create_task(turn(new, new_entered, release_new))]
    await asyncio.wait_for(asyncio.gather(old_entered.wait(), new_entered.wait()), timeout=2)
    migration = asyncio.create_task(dispatch.migrate_chat(old, new))
    try:
        await asyncio.sleep(0)
        assert not saving.is_set()
        release_new.set()
        await turns[1]
        assert not saving.is_set()
        release_old.set()
        await asyncio.wait_for(saving.wait(), timeout=2)

        if cancel_caller:
            migration.cancel()
            await asyncio.sleep(0)
        old_entered.clear()
        new_entered.clear()
        turns.extend([asyncio.create_task(turn(old, old_entered, release_old)),
                      asyncio.create_task(turn(new, new_entered, release_new))])
        await asyncio.sleep(0)
        assert not old_entered.is_set() and not new_entered.is_set()
    finally:
        release_old.set()
        release_new.set()
        release_migration.set()
        await asyncio.wait_for(asyncio.gather(migration, *turns, return_exceptions=True), timeout=2)

    if cancel_caller:
        assert migration.cancelled()
    else:
        assert migration.result() == "migrated"
    assert await app.store.resolve_chat_id(old) == str(new)
    assert stopped.is_set() and debounce.cancelled() and stay.cancelled()
    for state in (dispatch._arrivals, dispatch._latest, dispatch._first_notify, dispatch._debounces,
                  dispatch._interrupted, dispatch._followups, dispatch._trim_seq, dispatch._stay_marks,
                  dispatch._stay_pending, dispatch._stay_running, dispatch._group_no_answer_at, dispatch._admin):
        assert old not in state
    assert (old, "group") not in dispatch.prompt_cache._notes
    assert dispatch._admin[new] is True


async def test_migration_flushes_pending_coding_notice_to_new_chat_id(setup_dispatch):
    from dom.dispatch import TurnAttempt

    old, new = GROUP, -10667
    app, dispatch, clock = await setup_dispatch(chat_id=old)
    interrupted = TurnAttempt(
        asyncio.current_task(), 1, turn_log.TurnTrace(), clock(), notices=["checked progress"],
    )
    dispatch._interrupted[old] = {None: [interrupted]}
    assert await dispatch.migrate_chat(old, new) == "migrated"
    await drain_dispatch(dispatch)
    assert app.bot.of("send", old) == []
    assert [c[2] for c in app.bot.of("send", new)] == ["🔎 Checked your coding work: checked progress"]


async def test_close_bounds_coding_notice_flood_wait(setup_dispatch):
    from aiogram.exceptions import TelegramRetryAfter

    app, dispatch, _ = await setup_dispatch(chat_id=OWNER)
    slept: list[float] = []

    async def record_sleep(seconds: float) -> None:
        slept.append(seconds)

    async def long_flood(chat_id, text, **kw):
        raise TelegramRetryAfter(
            method=SendMessage(chat_id=chat_id, text=text),
            message="Flood control exceeded. Retry in 60 seconds",
            retry_after=60,
        )

    app.sleep = record_sleep
    app.bot.send_message = long_flood
    dispatch._spawn(dispatch._send_coding_notice(OWNER, ["checked progress"]), committed=True)
    await asyncio.wait_for(dispatch.close(), timeout=2)
    assert slept == []


async def test_asleep_flood_no_calls_single_catchup(setup_dispatch):
    jev = FakeJev()
    app, dispatch, clock = await setup_dispatch(jev)
    clock.at = clock.at.replace(hour=2)
    for msg_id in range(1, 201):
        await handle_message(app, tg(msg_id=msg_id))
    await drain_dispatch(dispatch)
    await dispatch.tick()
    assert not jev.calls and not app.script.requests
    assert len(await app.store.get_recent_chat_window(GROUP, 200)) == 200
    clock.advance(hours=6)
    await dispatch.tick()
    await dispatch.tick()
    assert not jev.calls
    assert len(turn_requests(app)) == 1
    note = turn_requests(app)[0]["messages"][-1]["content"]
    assert "state: online" in note and "availability: you're around for a bit longer" in note
    assert "online minutes left" not in note
    assert "messages that arrived while away: 200" in note
    assert "you just came online" in note and "desktop: off" in turn_requests(app)[0]["messages"][0]["content"]
    assert (await app.store.list_chats("approved"))[0]["last_read_msg_id"] == 200


async def test_offline_wakes_after_n_messages(setup_dispatch):
    jev = FakeJev(kapoh=3)
    app, _, _ = await setup_dispatch(jev, chat_id=FRIEND)
    for msg_id in range(1, 5):
        await deliver(app, msg_id, chat_id=FRIEND)
    assert not app.script.requests and not jev.calls
    await deliver(app, 5, chat_id=FRIEND)
    assert len(app.script.requests) == 1 and not jev.calls


@pytest.mark.parametrize(("score", "wakes"), [
    (2, False),    # asleep, task can wait
    (2.5, True),   # asleep, urgent enough to wake
    (3, True),     # asleep, emergency
    (None, False), # refused
])
async def test_owner_urgency_wakes_a_sleeping_dom_only_above_the_threshold(setup_dispatch, score, wakes):
    jev = FakeJev(urgency=score)
    app, dispatch, clock = await setup_dispatch(jev, chat_id=OWNER)
    clock.at = clock.at.replace(hour=2)
    await deliver(app, chat_id=OWNER, sender=OWNER, text="Please check this.")

    (state, questions), = [c for c in jev.calls if "reminder" not in c[1]]
    assert "Please check this." in state
    assert list(questions) == ["urgency"]
    assert questions["urgency"]["type"] == "score"
    assert questions["urgency"]["criteria"] == [
        "casual chat, can wait", "would like an answer soon",
        "needs Dom now: a task, a deadline, a problem", "emergency",
    ]
    assert len(turn_requests(app)) == int(wakes)
    assert (await app.store.get_unread(OWNER))[0] == int(not wakes)
    presence, until = await dispatch.presence.state(OWNER, parse_habits(""))
    assert presence == ("online" if wakes else "asleep")
    if wakes:
        assert until == clock() + timedelta(minutes=15)
    else:
        await dispatch.tick()
        assert len([c for c in jev.calls if "reminder" not in c[1]]) == 1


@pytest.mark.parametrize("jev", [FakeJev(urgency=0), FakeJev(failure=JevUnavailable("unavailable")), None])
async def test_the_owner_dm_wakes_an_offline_dom_after_the_debounce_whatever_the_urgency(setup_dispatch, jev):
    """The away wait in the owner's DM is capped at the debounce: no urgency is asked, and Jev down changes nothing."""
    waits = []

    async def sleep(seconds):
        waits.append(seconds)

    app, dispatch, clock = await setup_dispatch(jev, chat_id=OWNER, sleep=sleep)
    clock.at = clock.at.replace(hour=12)
    assert (await dispatch.presence.state(OWNER, parse_habits("")))[0] == "offline"
    await deliver(app, chat_id=OWNER, sender=OWNER, text="what's a good name for a cat")

    assert len(turn_requests(app)) == 1 and (await app.store.get_unread(OWNER))[0] == 0
    assert (await dispatch.presence.state(OWNER, parse_habits("")))[0] == "online"
    assert not [c for c in (jev.calls if jev is not None else []) if "urgency" in c[1]]
    assert waits and max(waits) <= 4  # the debounce, at most 4 s in the owner's DM (a group's goes to 6)


async def test_a_groups_offline_wait_is_not_capped(setup_dispatch):
    jev = FakeJev(kapoh=0)
    app, dispatch, _ = await setup_dispatch(jev)
    await go_offline(dispatch, GROUP)
    await deliver(app)
    assert turn_requests(app) == [] and (await dispatch.presence.state(GROUP, parse_habits("")))[0] == "offline"


@pytest.mark.parametrize("hour", [2, 12])
async def test_friend_dm_never_runs_urgency_triage(setup_dispatch, hour):
    jev = FakeJev(urgency=3)
    app, _, clock = await setup_dispatch(jev, chat_id=FRIEND)
    clock.at = clock.at.replace(hour=hour)
    await deliver(app, chat_id=FRIEND)
    assert jev.calls == [] and turn_requests(app) == []


async def test_offline_kapoh_wakes_group(setup_dispatch):
    jev = FakeJev(kapoh=2.0)
    app, dispatch, _ = await setup_dispatch(jev)
    await go_offline(dispatch, GROUP)
    await deliver(app)
    assert list(jev.calls[0][1]) == ["kapoh", "for_owner"]  # pings start in shadow: the same call asks it
    assert len(app.script.requests) == 1
    assert (await dispatch.presence.state(GROUP, parse_habits("")))[0] == "online"


async def test_online_ignore_confident_no_model_call(setup_dispatch):
    ready = asyncio.Event()

    async def sleep(_):
        await ready.wait()

    jev = FakeJev("ignore", confidence=0.70)
    app, dispatch, _ = await setup_dispatch(jev, sleep=sleep)
    await dispatch.presence.go_online(GROUP, parse_habits(""))
    for msg_id in range(1, 21):
        await handle_message(app, tg(msg_id=msg_id))
    ready.set()
    await drain_dispatch(dispatch)
    assert jev.calls[-1][0].count("<msg ") == 15
    assert 'id="6"' in jev.calls[-1][0] and 'id="5"' not in jev.calls[-1][0]
    assert not app.script.requests
    assert not app.bot.calls  # a group gets no seen reaction


async def test_online_react_sets_reaction(setup_dispatch):
    app, dispatch, _ = await setup_dispatch(FakeJev("react"))
    await dispatch.presence.go_online(GROUP, parse_habits(""))
    await deliver(app, 42)
    assert not app.script.requests
    (_, chat_id, msg_id, reaction), = app.bot.of("react")  # the chosen reaction only, no seen reaction on top
    assert (chat_id, msg_id, reaction[0].emoji) == (GROUP, 42, "👍")


async def test_low_confidence_goes_to_model(setup_dispatch):
    app, dispatch, _ = await setup_dispatch(FakeJev("ignore", confidence=0.34))
    await dispatch.presence.go_online(GROUP, parse_habits(""))
    await deliver(app)
    assert len(app.script.requests) == 1


async def test_triage_confidence_threshold_follows_live_config(setup_dispatch):
    jev = FakeJev("ignore", confidence=0.45, probabilities={"reply": 0.15, "react": 0.05, "ignore": 0.8})
    app, dispatch, _ = await setup_dispatch(jev)
    await dispatch.presence.go_online(GROUP, parse_habits(""))
    await deliver(app, 1)
    assert len(app.script.requests) == 0  # 0.45 >= default 0.35: stayed silent
    app.config = app.config.model_copy(update={
        "dispatch": app.config.dispatch.model_copy(update={"triage_confidence": 0.50}),
    })
    await deliver(app, 2)
    assert len(app.script.requests) == 1  # 0.45 < live 0.50: fell through to chat model


async def test_a_weak_ignore_of_the_owner_in_his_dm_still_gets_a_reply(setup_dispatch):
    """LD4: a direct question in the owner's DM came back ignore 0.59 / reply 0.40 at confidence 0.38, which cleared
    the 0.35 setting, so it got only 👀. Ignoring there needs Jev's probability of it at 0.85."""
    jev = FakeJev("ignore", confidence=0.38, probabilities={"reply": 0.40, "react": 0.01, "ignore": 0.59})
    app, dispatch, _ = await setup_dispatch(jev, chat_id=OWNER)
    await dispatch.presence.go_online(OWNER, parse_habits(""))
    await deliver(app, chat_id=OWNER, sender=OWNER, text="would linen or cotton be better?")
    assert len(app.script.requests) == 1


@pytest.mark.parametrize("unavailable", [None, JevUnavailable("unavailable"), "refusal"])
async def test_jev_unavailable_falls_back(setup_dispatch, unavailable):
    jev = FakeJev(action=None) if unavailable == "refusal" else FakeJev(failure=unavailable)
    app, dispatch, _ = await setup_dispatch(jev)
    await go_offline(dispatch, GROUP)
    await deliver(app)
    assert not app.script.requests
    await dispatch.presence.go_online(GROUP, parse_habits(""))
    await deliver(app, 2)
    assert len(app.script.requests) == 1


async def test_debounce_coalesces_burst(setup_dispatch, gated_sleep):
    sleep, waits = gated_sleep
    app, dispatch, _ = await setup_dispatch(sleep=sleep)
    await dispatch.presence.go_online(GROUP, parse_habits(""))
    for msg_id in range(1, 4):
        await handle_message(app, tg(msg_id=msg_id, text=f"line {msg_id}"))
        await wait_for_sleeps(waits, msg_id)
    assert [seconds for seconds, _ in waits] == [3, 3, 3]
    assert not app.script.requests
    waits[-1][1].set()
    await drain_dispatch(dispatch)
    assert len(app.script.requests) == 1
    assert "line 3" in app.script.requests[0]["messages"][-1]["content"]


async def test_a_reply_that_promises_an_action_no_tool_backs_is_put_back_once(setup_dispatch):
    app, dispatch, _ = await setup_dispatch()
    await dispatch.presence.go_online(GROUP, parse_habits(""))
    promise = json.dumps({"bubbles": [{"text": "fine, i'll add it in again"}]})
    app.script.contents[:] = [promise, promise]
    await deliver(app)
    assert len(app.script.requests) == 2  # put back once, then the second answer is sent as it stands
    assert "no tool was called" in app.script.requests[1]["messages"][-1]["content"]
    assert app.script.requests[1]["tools"]


async def test_owner_wake_command_only_in_owner_dm(setup_dispatch):
    app, dispatch, clock = await setup_dispatch()
    clock.at = clock.at.replace(hour=2)
    await deliver(app, sender=OWNER, text="/wake")
    assert (await dispatch.presence.state(GROUP, parse_habits("")))[0] == "asleep"
    await deliver(app, chat_id=OWNER, sender=OWNER, text=f"/wake {GROUP}")
    assert (await dispatch.presence.state(GROUP, parse_habits("")))[0] == "online"
    assert len(app.script.requests) == 1
    await deliver(app, 2, chat_id=OWNER, sender=OWNER, text=f"/sleep {GROUP}")
    assert (await dispatch.presence.state(GROUP, parse_habits("")))[0] == "asleep"
    await deliver(app, 3, chat_id=OWNER, sender=OWNER, text="/wake")
    assert (await dispatch.presence.state(OWNER, parse_habits("")))[0] == "online"
    await deliver(app, 4, chat_id=OWNER, sender=OWNER, text=f"/wake {FRIEND}")
    assert (await dispatch.presence.state(FRIEND, parse_habits("")))[0] == "asleep"


@pytest.mark.parametrize("commands", [
    ("/sleep",), ("/wake",), ("/wake", "/sleep"), ("/sleep", "/wake"),
])
async def test_owner_override_during_reply(setup_dispatch, monkeypatch, commands):
    app, dispatch, _ = await setup_dispatch(FakeJev(urgency=3), chat_id=OWNER)
    await dispatch.presence.wake(OWNER, dispatch._habits())
    entered, release = asyncio.Event(), asyncio.Event()
    acknowledged = asyncio.Queue()
    complete, send = app.client.complete, app.bot.send_message

    async def held_complete(*args, **kwargs):
        if not entered.is_set():
            entered.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                # Keep the slot occupied through both commands while the turn unwinds.
                await release.wait()
                raise
        return await complete(*args, **kwargs)

    async def observed_send(chat_id, text, **kwargs):
        result = await send(chat_id, text, **kwargs)
        if text in ("Dom is up.", "Dom is asleep."):
            acknowledged.put_nowait(text)
        return result

    monkeypatch.setattr(app.client, "complete", held_complete)
    monkeypatch.setattr(app.bot, "send_message", observed_send)
    await handle_message(app, tg(chat_id=OWNER, sender=OWNER))
    pending = []
    try:
        await asyncio.wait_for(entered.wait(), 2)
        for msg_id, command in enumerate(commands, 2):
            pending.append(asyncio.create_task(handle_message(
                app, tg(msg_id=msg_id, chat_id=OWNER, sender=OWNER, text=command),
            )))
            ack = await asyncio.wait_for(acknowledged.get(), 2)
            assert ack == ("Dom is up." if command == "/wake" else "Dom is asleep.")
        if commands[-1] == "/sleep":
            await handle_message(app, tg(msg_id=4, chat_id=OWNER, sender=OWNER, text="did i break you"))
    finally:
        release.set()
        await asyncio.gather(*pending)
        await drain_dispatch(dispatch)
    awake = commands[-1] == "/wake"
    assert (await dispatch.presence.state(OWNER, dispatch._habits()))[0] == ("online" if awake else "asleep")
    assert [c[2] for c in app.bot.of("send") if c[2] == "hey"] == (["hey"] if awake else [])


async def test_awake_is_per_chat_whoever_summons_dom(setup_dispatch):
    """Summoned in one chat at night (an urgent DM, the owner's /wake, a group's pull), Dom is awake only there."""
    jev = FakeJev(urgency=3, kapoh=2.0)
    app, dispatch, clock = await setup_dispatch(jev, chat_id=OWNER)
    await app.store.set_chat_auth_status(GROUP, "approved")
    await app.store.set_chat_auth_status(FRIEND, "approved")
    clock.at = clock.at.replace(hour=2)
    habits = parse_habits("")

    async def states():
        return {chat: (await dispatch.presence.state(chat, habits))[0] for chat in (OWNER, GROUP, FRIEND)}

    assert await states() == {OWNER: "asleep", GROUP: "asleep", FRIEND: "asleep"}
    await deliver(app, chat_id=OWNER, sender=OWNER, text="Please check this now.")  # urgent enough to wake the DM
    assert await states() == {OWNER: "online", GROUP: "asleep", FRIEND: "asleep"}
    await deliver(app, 2, chat_id=OWNER, sender=OWNER, text=f"/wake {GROUP}")
    assert await states() == {OWNER: "online", GROUP: "online", FRIEND: "asleep"}
    await deliver(app, 3, chat_id=OWNER, sender=OWNER, text=f"/sleep {OWNER}")
    assert await states() == {OWNER: "asleep", GROUP: "online", FRIEND: "asleep"}
    clock.advance(minutes=45)  # the group's session runs out and the schedule's sleep takes it, the DM stays as it was
    assert (await dispatch.presence.state(GROUP, habits))[0] == "asleep"
    assert await states() == {OWNER: "asleep", GROUP: "asleep", FRIEND: "asleep"}


async def test_going_offline_in_a_test_leaves_no_memory_pass_to_read_its_next_message(setup_dispatch, monkeypatch):
    """`go_offline` and `away` (tghelpers) on a machine where the pass the session's end asked for is slow to start."""
    app, dispatch, _ = await setup_dispatch()
    memory_pass = dispatch._memory_pass

    async def starts_late(chat_id):
        await asyncio.sleep(0.02)
        return await memory_pass(chat_id)

    monkeypatch.setattr(dispatch, "_memory_pass", starts_late)
    await go_offline(dispatch, GROUP)
    await deliver(app)
    assert app.script.requests == []


async def test_expired_offline_session_is_caught_up_on_tick(setup_dispatch):
    app, dispatch, clock = await setup_dispatch()
    habits = parse_habits("")
    await dispatch.presence.go_online(GROUP, habits, minutes=5)
    clock.advance(minutes=5)
    await dispatch.tick()
    assert (await dispatch.presence.state(GROUP, habits))[0] == "offline"
    await drain_dispatch(dispatch)  # the ended session's memory pass, before there is a message for it to read
    await deliver(app)
    assert not app.script.requests
    clock.advance(hours=2)
    await dispatch.tick()
    await dispatch.tick()
    assert len(app.script.requests) == 1


async def test_reply_records_debounce_lock_triage_guard_typing_and_each_send(setup_dispatch, monkeypatch, gated_sleep):
    sleep, waits = gated_sleep
    app, dispatch, clock = await setup_dispatch(sleep=sleep)
    start = clock()
    elapsed = lambda: (clock() - start).total_seconds()
    monkeypatch.setattr("dom.dispatch.monotonic", elapsed)
    monkeypatch.setattr("dom.turn_log.monotonic", elapsed)
    app.config = app.config.model_copy(update={"leak_check": True})
    app.script.contents[:] = [json.dumps({"bubbles": [{"text": "one"}, {"text": "and two"}]})]

    def jev_reply(request):
        questions = json.loads(request.content)["questions"]
        if "leak" in questions:
            clock.advance(milliseconds=350)
            answers = {"leak": {"type": "score", "score": 0}}
        else:
            clock.advance(milliseconds=250)
            answers = {"action": {"type": "choice", "choice": "reply", "confidence": 1}}
        return httpx.Response(200, json={"answers": answers, "usage": {"input_tokens": 10, "output_tokens": 1}})

    async def type_for(seconds):
        clock.advance(seconds=seconds)

    send = app.bot.send_message

    async def send_message(*args, **kwargs):
        clock.advance(milliseconds=100)
        return await send(*args, **kwargs)

    app.sleep = type_for
    monkeypatch.setattr(app.bot, "send_message", send_message)
    async with httpx.AsyncClient(transport=httpx.MockTransport(jev_reply)) as http:
        dispatch.jev = JevClient(http, "test", "test-jev", "http://localhost")
        await dispatch.presence.go_online(GROUP, parse_habits(""))
        async with app.locks[GROUP]:
            # Asked: only then does a group reply keep two bubbles to time.
            await handle_message(app, tg(text="@dombot hi").model_copy(update={"date": start}))
            await dispatch._arrivals[GROUP][1].task
            await wait_for_sleeps(waits, 1)
            clock.advance(seconds=1)
            await handle_message(app, tg(msg_id=2).model_copy(update={"date": clock()}))
            await dispatch._arrivals[GROUP][2].task
            await wait_for_sleeps(waits, 2)
            clock.advance(seconds=3)
            waits[-1][1].set()
            await asyncio.sleep(0)
            clock.advance(seconds=2)
        await drain_dispatch(dispatch)

    [row] = await app.store.recent_turns()
    timings = [item for item in json.loads(row["trace"]) if "@" in item]
    assert timings == [
        "debounce@3250", "lock_wait@2000", "model@0", "guard@350", "send@100", "typing@1000", "send@100",
    ]
    assert (row["first_bubble_ms"], row["last_bubble_ms"]) == (5700, 6800)
    calls = json.loads(row["model_calls"])
    assert [(call["kind"], call["duration_ms"]) for call in calls] == [
        ("triage", 250), ("triage", 250), ("chat", 0), ("guard", 350),
    ]
    assert calls[0]["input_tokens"] == 10 and calls[-1]["cached_tokens"] is None


async def test_catch_up_records_unavailable_time_for_its_own_chat(setup_dispatch):
    app, dispatch, clock = await setup_dispatch()
    clock.at = clock.at.replace(hour=2)
    await dispatch.presence.wake(OWNER, parse_habits(""))
    await handle_message(app, tg().model_copy(update={"date": clock()}))
    await drain_dispatch(dispatch)
    assert not turn_requests(app)

    hours_away = 6
    clock.advance(hours=hours_away)
    await dispatch.tick()
    [row] = await app.store.recent_turns(str(GROUP))
    away_ms = hours_away * 60 * 60 * 1000
    assert f"away_wait@{away_ms}" in json.loads(row["trace"])
    assert row["first_bubble_ms"] == row["last_bubble_ms"] == away_ms


@pytest.mark.parametrize(("age", "late"), [(59, False), (60, False), (61, True)])
async def test_turn_note_is_qualitative_and_only_added_after_sixty_seconds(setup_dispatch, age, late):
    app, dispatch, clock = await setup_dispatch()
    await dispatch.presence.wake(GROUP, parse_habits(""))
    message = tg().model_copy(update={"date": clock() - timedelta(seconds=age)})
    await handle_message(app, message)
    await drain_dispatch(dispatch)
    [request] = turn_requests(app)
    prompt = request["messages"][-1]["content"]
    late_lines = [line for line in prompt.splitlines() if "you are answering late" in line]
    assert late_lines == ([
        "you are answering late. If it fits, you can give a reason from your life in your own words."
    ] if late else [])


@pytest.fixture
def gated_sleep():
    waits = []

    async def sleep(seconds):
        gate = asyncio.Event()
        waits.append((seconds, gate))
        await gate.wait()

    return sleep, waits


async def wait_for_sleeps(waits, count):
    async with asyncio.timeout(2):
        while len(waits) < count:
            await asyncio.sleep(0)


@pytest.mark.parametrize(("state", "expected_high"), [("online", 4), ("offline", 6), ("asleep", 6)])
async def test_sender_wait_uses_presence_range(setup_dispatch, gated_sleep, monkeypatch, state, expected_high):
    sleep, waits = gated_sleep
    app, dispatch, clock = await setup_dispatch(sleep=sleep)
    if state == "online":
        await dispatch.presence.go_online(GROUP, parse_habits(""))
    elif state == "asleep":
        clock.at = clock.at.replace(hour=2)
    draws = []

    def uniform(lo, hi):
        draws.append((lo, hi))
        return hi

    monkeypatch.setattr(dispatch.presence.rng, "uniform", uniform)
    await handle_message(app, tg())
    await wait_for_sleeps(waits, 1)
    assert draws == [(2, expected_high)]
    assert waits[0][0] == expected_high
    waits[0][1].set()
    await drain_dispatch(dispatch)


async def test_debounce_stops_restarting_after_fifteen_seconds(setup_dispatch, gated_sleep):
    sleep, waits = gated_sleep
    app, dispatch, clock = await setup_dispatch(sleep=sleep)
    await dispatch.presence.go_online(GROUP, parse_habits(""))
    for msg_id in range(1, 4):
        await handle_message(app, tg(msg_id=msg_id, text=f"line {msg_id}"))
        await wait_for_sleeps(waits, msg_id)
        clock.advance(seconds=5)
    timer = dispatch._debounces[GROUP]
    await handle_message(app, tg(msg_id=4, text="line 4"))
    assert dispatch._debounces[GROUP] is timer
    assert len(waits) == 3  # the fourth message arrived at the 15 s cap and did not restart the timer
    waits[-1][1].set()
    await drain_dispatch(dispatch)
    assert len(app.script.requests) == 1
    assert "line 4" in app.script.requests[0]["messages"][-1]["content"]


async def test_debounce_delay_is_shortened_to_the_cap(setup_dispatch, gated_sleep):
    sleep, waits = gated_sleep
    app, dispatch, clock = await setup_dispatch(sleep=sleep)
    await dispatch.presence.go_online(GROUP, parse_habits(""))
    await handle_message(app, tg(msg_id=1))
    await wait_for_sleeps(waits, 1)
    clock.advance(seconds=13)
    await handle_message(app, tg(msg_id=2))
    await wait_for_sleeps(waits, 2)
    assert [seconds for seconds, _ in waits] == [3, 2]
    waits[-1][1].set()
    await drain_dispatch(dispatch)


@pytest.mark.parametrize("confidence", [0.69, 0.70])
async def test_sender_done_can_skip_the_debounce(setup_dispatch, gated_sleep, confidence):
    sleep, waits = gated_sleep
    jev = FakeJev(done=confidence)
    app, dispatch, clock = await setup_dispatch(jev, sleep=sleep)
    await dispatch.presence.go_online(GROUP, parse_habits(""))
    await handle_message(app, tg().model_copy(update={"date": clock()}))
    await dispatch._arrivals[GROUP][1].task

    if confidence < 0.70:
        await wait_for_sleeps(waits, 1)
        assert len(waits) == 1 and not turn_requests(app)
        assert app.bot.of("action", GROUP)  # typing starts during the debounce
        clock.advance(seconds=3)
        waits[0][1].set()
    await asyncio.wait_for(drain_dispatch(dispatch), timeout=2)

    assert len(turn_requests(app)) == 1
    [row] = await app.store.recent_turns()
    trace = json.loads(row["trace"])
    assert f"Jev done=yes confidence={confidence}" in trace
    assert row["first_bubble_ms"] == (0 if confidence >= 0.70 else 3000)
    assert turn_log.visits_in(trace)[0]["reason"] == "next"
    # Measured in real time: a busy machine can take a few milliseconds here, never the debounce's 3 seconds.
    assert all(int(step.partition("@")[2]) < 1000 for step in trace if step.startswith("queue_wait@"))
    timings = {item.partition("@")[0] for item in trace if "@" in item}
    # Waiting on Jev's verdict is triage time; only a debounce that really ran out is debounce time.
    assert ("triage" in timings, "debounce" in timings) == (confidence >= 0.70, confidence < 0.70)


async def test_incomplete_burst_uses_original_15_second_cap_even_with_jev_in_flight(setup_dispatch, gated_sleep):
    sleep, waits = gated_sleep
    blocked = asyncio.Event()

    class SlowJev(FakeJev):
        async def decide(self, state, questions):
            if 'id="4"' in state:
                await blocked.wait()
            return await super().decide(state, questions)

    app, dispatch, clock = await setup_dispatch(SlowJev(), sleep=sleep)
    await dispatch.presence.go_online(GROUP, parse_habits(""))
    for msg_id, advance in enumerate([0, 4, 4, 5], start=1):
        clock.advance(seconds=advance)
        await handle_message(app, tg(msg_id=msg_id, text=f"fragment {msg_id}").model_copy(update={"date": clock()}))
        await wait_for_sleeps(waits, msg_id)
    assert [delay for delay, _ in waits] == [3, 3, 3, 2]
    timer = dispatch._debounces[GROUP]
    clock.advance(seconds=2)
    waits[-1][1].set()
    try:
        await asyncio.wait_for(timer, timeout=2)
        [request] = turn_requests(app)
        assert "fragment 4" in request["messages"][-1]["content"]
        [row] = await app.store.recent_turns()
        assert row["first_bubble_ms"] == 2000
    finally:
        blocked.set()
        await drain_dispatch(dispatch)


async def test_online_triage_slower_than_the_debounce_still_decides_the_turn(setup_dispatch, gated_sleep, monkeypatch):
    sleep, waits = gated_sleep
    release, parked = asyncio.Event(), asyncio.Event()

    class SlowJev(FakeJev):
        async def decide(self, state, questions):
            await release.wait()
            return await super().decide(state, questions)

    real_wait = asyncio.wait

    async def wait(tasks, **kwargs):  # the turn parks here until the arrival classification is in
        if list(tasks) == [dispatch._arrivals[GROUP][1].task]:
            parked.set()
        return await real_wait(tasks, **kwargs)

    app, dispatch, clock = await setup_dispatch(SlowJev(action="ignore", done=0.5), sleep=sleep)
    monkeypatch.setattr(asyncio, "wait", wait)
    await dispatch.presence.go_online(GROUP, parse_habits(""))
    await handle_message(app, tg().model_copy(update={"date": clock()}))
    await wait_for_sleeps(waits, 1)
    waits[0][1].set()  # the debounce ends while Jev is still thinking
    await asyncio.wait_for(parked.wait(), timeout=5)
    assert not turn_requests(app)  # the turn waits on Jev instead of generating
    clock.advance(seconds=3)
    release.set()
    await asyncio.wait_for(drain_dispatch(dispatch), timeout=5)

    assert not turn_requests(app) and not app.bot.of("send", GROUP)  # a confident "ignore" is honoured
    assert (await app.store.get_unread(GROUP))[0] == 0


async def test_new_message_cancels_generation_before_any_bubble(setup_dispatch, monkeypatch):
    app, dispatch, _ = await setup_dispatch(FakeJev(done=1))
    await dispatch.presence.go_online(GROUP, parse_habits(""))
    entered, cancelled = asyncio.Event(), asyncio.Event()
    complete = app.client.complete

    async def generate(*args, **kwargs):
        if not entered.is_set():
            entered.set()
            assert not app.locks[GROUP].locked()
            try:
                await asyncio.Future()
            finally:
                cancelled.set()
        return await complete(*args, **kwargs)

    monkeypatch.setattr(app.client, "complete", generate)
    await handle_message(app, tg(text="first thought"))
    await asyncio.wait_for(entered.wait(), timeout=2)
    await handle_message(app, tg(msg_id=2, text="and a detail"))
    await asyncio.wait_for(drain_dispatch(dispatch), timeout=2)

    assert cancelled.is_set() and not dispatch._slots
    [request] = turn_requests(app)
    note = request["messages"][-1]["content"]
    assert note.index("first thought") < note.index("and a detail")
    [bubble] = app.bot.of("send", GROUP)
    assert bubble[2] == "hey"
    [row] = await app.store.recent_turns()
    assert "Restarted before sending" in json.loads(row["trace"])
    assert "Superseded by person" in json.loads(row["trace"])  # who sent the newer message, so the cancels can be counted
    assert (await app.store.get_unread(GROUP))[0] == 0
    assert [m.reply_to_msg_id for m in await app.store.get_recent_chat_window(GROUP) if m.role == "assistant"] == [2]


async def test_restarted_reply_keeps_the_earlier_attempts_stage_times(setup_dispatch, monkeypatch):
    app, dispatch, _ = await setup_dispatch(FakeJev(done=1))
    await dispatch.presence.go_online(GROUP, parse_habits(""))
    entered = asyncio.Event()
    complete = app.client.complete

    async def generate(*args, **kwargs):
        if not entered.is_set():
            entered.set()
            with turn_log.model_call("slow-model", "chat", [{"role": "user", "content": "x"}], []):
                await asyncio.Future()
        return await complete(*args, **kwargs)

    monkeypatch.setattr(app.client, "complete", generate)
    await handle_message(app, tg(text="first thought"))
    await asyncio.wait_for(entered.wait(), timeout=2)
    await handle_message(app, tg(msg_id=2, text="and a detail"))
    await asyncio.wait_for(drain_dispatch(dispatch), timeout=2)

    [row] = await app.store.recent_turns()
    trace = json.loads(row["trace"])
    models = [call for call in json.loads(row["model_calls"]) if call["kind"] == "chat"]
    # One model stage per model call, so the stage bar and the call list agree.
    assert models[0]["model"] == "slow-model"
    assert len([item for item in trace if item.startswith("model@")]) == len(models) >= 1


@pytest.mark.parametrize(("reply_time", "first_pause"), [(0.5, [0.6]), (2.0, []), (3.0, [])])  # the first bubble types 40% of the 1.5 s left
async def test_first_bubble_uses_elapsed_reply_time_when_indicator_fails(
    setup_dispatch, monkeypatch, reply_time, first_pause,
):
    app, dispatch, clock = await setup_dispatch(chat_id=OWNER)
    await dispatch.presence.go_online(OWNER, parse_habits(""))
    app.script.contents[:] = [json.dumps({"bubbles": [{"text": "x" * 16}, {"text": "y" * 16}]})]
    started = clock()
    monkeypatch.setattr("dom.dispatch.monotonic", lambda: (clock() - started).total_seconds())
    complete = app.client.complete
    pauses = []

    async def finish_reply(*args, **kwargs):
        clock.advance(seconds=reply_time)
        return await complete(*args, **kwargs)

    async def fail_typing(*args, **kwargs):
        raise OSError("typing is temporarily unavailable")

    async def sleep(seconds):
        pauses.append((len(app.bot.of("send", OWNER)), seconds))
        clock.advance(seconds=seconds)

    monkeypatch.setattr(app.client, "complete", finish_reply)
    monkeypatch.setattr(app.bot, "send_chat_action", fail_typing)
    monkeypatch.setattr(app, "sleep", sleep)
    await deliver(app, chat_id=OWNER, sender=OWNER)

    assert [(sent, round(seconds, 6)) for sent, seconds in pauses] == [(0, seconds) for seconds in first_pause] + [(1, 2.0)]
    assert [call[2] for call in app.bot.of("send", OWNER)] == ["x" * 16, "y" * 16]


async def test_incoming_during_typing_pause_replaces_unsent_reply(setup_dispatch, monkeypatch):
    app, dispatch, _ = await setup_dispatch(FakeJev(done=1), chat_id=OWNER)
    await dispatch.presence.go_online(OWNER, parse_habits(""))
    app.script.contents[:] = ['{"bubbles":[{"text":"obsolete"}]}', '{"bubbles":[{"text":"updated"}]}']
    typing, stopped = asyncio.Event(), asyncio.Event()
    # The pause is what the reply's own time leaves of the typing: with real time, a slow machine leaves none.
    monkeypatch.setattr("dom.dispatch.monotonic", lambda: 0.0)

    async def sleep(_):
        if not typing.is_set():
            typing.set()
            try:
                await asyncio.Future()
            finally:
                stopped.set()

    monkeypatch.setattr(app, "sleep", sleep)
    await handle_message(app, tg(chat_id=OWNER, sender=OWNER))
    await reaches(typing, dispatch)
    await handle_message(app, tg(chat_id=OWNER, sender=OWNER, msg_id=2))
    await drain_dispatch(dispatch)

    assert stopped.is_set()
    assert [c[2] for c in app.bot.of("send", OWNER)] == ["updated"]
    assert len(await app.store.recent_turns()) == 1
    assert not dispatch._active and not dispatch._arrivals


@pytest.mark.parametrize("in_flight", [False, True])
async def test_message_during_delivery_gets_a_linked_followup(setup_dispatch, monkeypatch, in_flight):
    app, dispatch, clock = await setup_dispatch(FakeJev(done=1))
    await dispatch.presence.go_online(GROUP, parse_habits(""))
    app.script.contents[:] = [
        '{"bubbles":[{"text":"first bubble"},{"text":"second bubble","reply_to":1}]}',
        '{"bubbles":[{"text":"followup bubble"}]}',
    ]
    delivering, release = asyncio.Event(), asyncio.Event()
    if in_flight:
        send = app.bot.send_message

        async def hold_send(chat, text, **options):
            if text == "first bubble":
                delivering.set()
                await release.wait()
            return await send(chat, text, **options)

        monkeypatch.setattr(app.bot, "send_message", hold_send)
    else:
        async def hold_gap(seconds):
            if app.bot.of("send", GROUP):  # the first bubble is out: this is the pause before the next one
                delivering.set()
                await release.wait()

        monkeypatch.setattr(app, "sleep", hold_gap)

    # Asked: only then is there a second bubble for the new message to arrive ahead of.
    await handle_message(app, tg(text="@dombot before Dom answered").model_copy(update={"date": clock()}))
    await asyncio.wait_for(delivering.wait(), timeout=2)
    # This timestamp predates the first message to prove the prompt follows arrival order.
    await handle_message(app, tg(msg_id=2, text="new information").model_copy(update={"date": clock() - timedelta(seconds=1)}))
    release.set()
    await asyncio.wait_for(drain_dispatch(dispatch), timeout=2)

    before, after = (request["messages"][-1]["content"] for request in turn_requests(app))
    assert "new information" not in before
    assert "Messages with IDs 2 came in while you were answering" in after
    assert "Your earlier bubbles did not see them" in after
    assert after.index("before Dom answered") < after.index("new information") < after.index("second bubble")
    assert 'role="assistant" reply_to="1"' in after
    assert [c[2] for c in app.bot.of("send", GROUP)] == ["first bubble", "second bubble", "followup bubble"]
    rows = await app.store.get_recent_chat_window(GROUP)
    assert [m.reply_to_msg_id for m in rows if m.role == "assistant"] == [1, 1, 2]
    assert (await app.store.get_unread(GROUP))[0] == 0
    assert len(await app.store.recent_turns()) == 2


def hold_first_generation(app, monkeypatch):
    """Make the first model call wait to be cancelled; later calls go through."""
    entered, cancelled = asyncio.Event(), asyncio.Event()
    complete = app.client.complete

    async def generate(*args, **kwargs):
        if not entered.is_set():
            entered.set()
            try:
                await asyncio.Future()
            finally:
                cancelled.set()
        return await complete(*args, **kwargs)

    monkeypatch.setattr(app.client, "complete", generate)
    return entered, cancelled


class JudgesEachMessage(FakeJev):
    """Replies to the first message, ignores the second ("thanks!")."""

    async def decide(self, state, questions):
        self.action = "ignore" if 'id="2"' in state else "reply"
        self.done = 1 if 'id="2"' not in state else None
        return await super().decide(state, questions)


async def test_restart_keeps_an_answer_jev_already_chose_when_a_thank_you_arrives(setup_dispatch, monkeypatch):
    app, dispatch, _ = await setup_dispatch(JudgesEachMessage())
    await dispatch.presence.go_online(GROUP, parse_habits(""))
    entered, _ = hold_first_generation(app, monkeypatch)
    await handle_message(app, tg(text="can you send me the address?"))
    await asyncio.wait_for(entered.wait(), timeout=2)
    await handle_message(app, tg(msg_id=2, text="thanks!"))
    await asyncio.wait_for(drain_dispatch(dispatch), timeout=2)

    [bubble] = app.bot.of("send", GROUP)  # the question is answered once, not marked read unanswered
    assert bubble[2] == "hey"
    note = turn_requests(app)[-1]["messages"][-1]["content"]
    assert note.index("can you send me the address?") < note.index("thanks!")
    assert not app.bot.of("react")
    assert (await app.store.get_unread(GROUP))[0] == 0


async def test_a_second_restart_before_the_model_still_keeps_the_chosen_answer(setup_dispatch, monkeypatch):
    """Re-check of PR #12: a restart cancelled again before reaching the model used to forget the answer was chosen."""
    app, dispatch, _ = await setup_dispatch(JudgesEachMessage())
    await dispatch.presence.go_online(GROUP, parse_habits(""))
    entered, _ = hold_first_generation(app, monkeypatch)
    window_calls, in_restart, release = [], asyncio.Event(), asyncio.Event()
    real_window = dispatch._window

    async def window(*args, **kwargs):
        window_calls.append(1)
        if len(window_calls) == 2:  # the first restart: hold it before the model so a third message lands
            in_restart.set()
            await release.wait()
        return await real_window(*args, **kwargs)

    monkeypatch.setattr(dispatch, "_window", window)
    await handle_message(app, tg(text="can you send me the address?"))
    await asyncio.wait_for(entered.wait(), timeout=2)
    await handle_message(app, tg(msg_id=2, text="thanks!"))
    await asyncio.wait_for(in_restart.wait(), timeout=2)
    await handle_message(app, tg(msg_id=3, text="oh and sorry"))
    release.set()
    await asyncio.wait_for(drain_dispatch(dispatch), timeout=2)

    assert app.bot.of("send", GROUP)  # still answered, not marked read in silence
    assert (await app.store.get_unread(GROUP))[0] == 0


@pytest.mark.parametrize("during_media", [False, True])
async def test_restart_of_a_catch_up_turn_stays_a_catch_up_turn(setup_dispatch, gated_sleep, monkeypatch, during_media):
    sleep, waits = gated_sleep
    app, dispatch, clock = await setup_dispatch(FakeJev(action="ignore"), sleep=sleep)
    if during_media:
        entered = asyncio.Event()

        async def describe_unread_media(chat_id):
            if not entered.is_set():
                entered.set()
                await asyncio.Future()

        monkeypatch.setattr(dispatch, "_describe_unread_media", describe_unread_media)
    else:
        entered, _ = hold_first_generation(app, monkeypatch)
    for msg_id in range(1, 6):  # the fifth unread message wakes Dom
        await handle_message(app, tg(msg_id=msg_id, text=f"while you were out {msg_id}").model_copy(update={"date": clock()}))
        await wait_for_sleeps(waits, msg_id)
    waits[-1][1].set()
    await asyncio.wait_for(entered.wait(), timeout=2)
    await handle_message(app, tg(msg_id=6, text="and one more").model_copy(update={"date": clock()}))
    await wait_for_sleeps(waits, 6)
    waits[-1][1].set()
    await asyncio.wait_for(drain_dispatch(dispatch), timeout=2)

    [bubble] = app.bot.of("send", GROUP)  # online Jev would ignore "and one more"; the backlog is still answered
    assert bubble[2] == "hey"
    note = turn_requests(app)[-1]["messages"][-1]["content"]
    assert "messages that arrived while away: 5" in note and "you just came online" in note
    assert (await app.store.get_unread(GROUP))[0] == 0


@pytest.mark.parametrize("error", [RuntimeError, ModelCallSkipped, asyncio.CancelledError])
async def test_coding_notice_survives_a_failed_reply(setup_dispatch, monkeypatch, error):
    app, dispatch, _ = await setup_dispatch(chat_id=OWNER)
    await dispatch.presence.go_online(OWNER, parse_habits(""))

    async def compose(client, messages, tools, ctx, **kwargs):
        ctx.t3_notes.append("checked progress")
        raise error()

    monkeypatch.setattr("dom.dispatch.run_turn", compose)
    await deliver(app, chat_id=OWNER, sender=OWNER)

    assert [call[2] for call in app.bot.of("send", OWNER)] == ["🔎 Checked your coding work: checked progress"]


@pytest.mark.parametrize("finishes", [False, True])
async def test_restart_delivers_each_coding_notice_once(setup_dispatch, monkeypatch, finishes):
    app, dispatch, _ = await setup_dispatch(chat_id=OWNER)
    await dispatch.presence.go_online(OWNER, parse_habits(""))
    entered, successor = asyncio.Event(), asyncio.Event()
    release = asyncio.Event()

    async def compose(client, messages, tools, ctx, **kwargs):
        if not entered.is_set():
            ctx.t3_notes.append("checked progress")
            entered.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                if not finishes:
                    raise
                return Actions(no_response=True)
        successor.set()
        await release.wait()
        ctx.t3_notes.append("checked logs")
        return Actions(bubbles=[Bubble(text="hey")])

    monkeypatch.setattr("dom.dispatch.run_turn", compose)
    await handle_message(app, tg(chat_id=OWNER, sender=OWNER))
    await asyncio.wait_for(entered.wait(), timeout=2)
    await handle_message(app, tg(chat_id=OWNER, sender=OWNER, msg_id=2))
    await asyncio.wait_for(successor.wait(), timeout=2)
    already_sent = [call[2] for call in app.bot.of("send", OWNER)]
    release.set()
    await asyncio.wait_for(drain_dispatch(dispatch), timeout=2)

    if finishes:
        assert already_sent == ["🔎 Checked your coding work: checked progress"]
        assert [call[2] for call in app.bot.of("send", OWNER)][1:] == ["hey", "🔎 Checked your coding work: checked logs"]
    else:
        assert not already_sent
        assert [call[2] for call in app.bot.of("send", OWNER)] == ["hey", "🔎 Checked your coding work: checked progress; checked logs"]


async def test_typing_already_shown_before_a_restart_still_counts(setup_dispatch, monkeypatch):
    app, dispatch, _ = await setup_dispatch(FakeJev(done=1))
    await dispatch.presence.go_online(GROUP, parse_habits(""))
    now = [100.0]
    monkeypatch.setattr("dom.dispatch.monotonic", lambda: now[0])
    entered, _ = hold_first_generation(app, monkeypatch)
    typed = []
    real_perform = executor.perform

    async def perform(*args, **kwargs):
        typed.append(kwargs["typed_already"])
        return await real_perform(*args, **kwargs)

    monkeypatch.setattr(executor, "perform", perform)
    await handle_message(app, tg(text="first thought"))
    await asyncio.wait_for(entered.wait(), timeout=2)
    for _ in range(20):  # the indicator's first refresh
        await asyncio.sleep(0)
    now[0] += 3  # "typing…" showed for three seconds while Dom thought
    await handle_message(app, tg(msg_id=2, text="and a detail"))
    await asyncio.wait_for(drain_dispatch(dispatch), timeout=2)

    assert len(typed) == 1 and typed[0] >= 3


async def test_a_restart_dispatch_that_gives_up_leaves_no_stale_attempt_behind(setup_dispatch, gated_sleep, monkeypatch):
    sleep, waits = gated_sleep
    app, dispatch, _ = await setup_dispatch(JudgesEachMessage(), sleep=sleep)
    await dispatch.presence.go_online(GROUP, parse_habits(""))
    entered, cancelled = hold_first_generation(app, monkeypatch)
    await handle_message(app, tg(text="a thought"))
    await asyncio.wait_for(entered.wait(), timeout=2)
    await handle_message(app, tg(msg_id=2, text="another"))
    await asyncio.wait_for(cancelled.wait(), timeout=2)
    while GROUP not in dispatch._interrupted or len(waits) < 2:  # the cancelled attempt is filed; msg 2's timer runs
        await asyncio.sleep(0)
    await app.store.set_chat_auth_status(GROUP, "ignored")  # the owner dropped the chat before the restart ran
    waits[-1][1].set()
    await asyncio.wait_for(drain_dispatch(dispatch), timeout=2)

    assert GROUP not in dispatch._interrupted and not app.bot.of("send", GROUP)


async def test_arrival_triage_judges_a_photo_by_its_description(setup_dispatch):
    jev = FakeJev(action="reply", done=1)
    app, dispatch, _ = await setup_dispatch(jev)
    await dispatch.presence.go_online(GROUP, parse_habits(""))
    release = asyncio.Event()

    class Describer:
        async def describe(self, media, *, request):
            await release.wait()
            return "a street sign pointing to Elm Road"

    app.media_describer = Describer()
    photo = tg(text=None, photo=[PhotoSize(file_id="f", file_unique_id="u", width=1, height=1)])
    await handle_message(app, photo)
    for _ in range(50):
        await asyncio.sleep(0)
    assert not jev.calls  # Jev waits for the description instead of reading "[photo]"
    release.set()
    await asyncio.wait_for(drain_dispatch(dispatch), timeout=2)

    assert jev.calls and "Elm Road" in jev.calls[0][0]


async def test_restart_cap_finishes_the_third_attempt_and_queues_a_followup(setup_dispatch, monkeypatch):
    app, dispatch, _ = await setup_dispatch(FakeJev(done=1))
    await dispatch.presence.go_online(GROUP, parse_habits(""))
    attempts, release = asyncio.Queue(), asyncio.Event()
    complete = app.client.complete
    cancelled = []

    async def generate(messages, *args, **kwargs):
        note = messages[-1]["content"]
        await attempts.put(note)
        try:
            await release.wait()
        except asyncio.CancelledError:
            cancelled.append(note)
            raise
        return await complete(messages, *args, **kwargs)

    monkeypatch.setattr(app.client, "complete", generate)
    for msg_id in (1, 2, 3):
        await handle_message(app, tg(msg_id=msg_id, text=f"message {msg_id}"))
        assert f"message {msg_id}" in await asyncio.wait_for(attempts.get(), timeout=2)
    await handle_message(app, tg(msg_id=4, text="message 4"))
    assert len(cancelled) == 2
    release.set()
    await asyncio.wait_for(drain_dispatch(dispatch), timeout=2)

    first, followup = (request["messages"][-1]["content"] for request in turn_requests(app))
    assert "message 3" in first and "message 4" not in first
    assert "message 4" in followup and "Messages with IDs 4 came in while you were answering" in followup
    assert len(app.bot.of("send", GROUP)) == 2
    assert not (dispatch._active or dispatch._interrupted or dispatch._followups)
    rows = await app.store.recent_turns(str(GROUP))
    reasons_by_turn = [[visit["reason"] for visit in turn_log.visits_in(json.loads(row["trace"]))] for row in rows]
    assert sorted(reasons_by_turn) == [["next"], ["next", "resume", "resume"]]



async def test_long_owner_dm_requests_use_typing_without_an_ack(setup_dispatch):
    jev = FakeJev(done=1, long=True)
    app, dispatch, clock = await setup_dispatch(jev, chat_id=OWNER)
    await app.store.set_chat_auth_status(GROUP, "approved")
    for chat in (OWNER, GROUP):
        await dispatch.presence.go_online(chat, parse_habits(""))
    await deliver(app, 1, chat_id=OWNER, sender=OWNER)
    await deliver(app, 2, chat_id=OWNER, sender=OWNER)
    clock.advance(minutes=1)
    await deliver(app, 3, chat_id=OWNER, sender=OWNER)
    jev.long = False
    clock.advance(minutes=1)
    await deliver(app, 4, chat_id=OWNER, sender=OWNER)
    jev.long = True
    await deliver(app, 1, chat_id=GROUP)
    assert [c[2] for c in app.bot.of("send", OWNER)] == ["hey", "hey", "hey", "hey"]
    assert [c[2] for c in app.bot.of("send", GROUP)] == ["hey"]


async def test_background_poll_does_not_skip_a_chat_with_an_overdue_debounce(setup_dispatch, gated_sleep):
    sleep, waits = gated_sleep
    app, dispatch, clock = await setup_dispatch(sleep=sleep)
    await handle_message(app, tg())
    await wait_for_sleeps(waits, 1)
    await dispatch.tick()
    assert not app.script.requests  # the debounce is still within its cap
    clock.advance(seconds=20)
    await dispatch.tick()
    assert len(app.script.requests) == 1
    waits[-1][1].set()
    await drain_dispatch(dispatch)


def send_fails(app, *errors):
    """Make the next sends raise each error in turn (None lets a send through), then keep raising the last."""
    sends, send = [], app.bot.send_message

    async def failing(*args, **kwargs):
        error = errors[min(len(sends), len(errors) - 1)]
        sends.append(error)
        if error is not None:
            raise error
        return await send(*args, **kwargs)

    app.bot.send_message = failing
    return sends


def telegram_error(kind, message):
    return kind(method=SendMessage(chat_id=GROUP, text="x"), message=message)


@pytest.mark.parametrize("error", [
    telegram_error(TelegramForbiddenError, "Forbidden: bot was kicked from the group chat"),
    telegram_error(TelegramBadRequest, "Bad Request: chat not found"),
])
async def test_unreachable_chat_is_marked_read(setup_dispatch, error, caplog):
    app, dispatch, _ = await setup_dispatch()
    await dispatch.presence.go_online(GROUP, parse_habits(""))
    sends = send_fails(app, error)
    await deliver(app)
    assert len(sends) == 1
    assert (await app.store.get_unread(GROUP))[0] == 0
    assert "giving up" in caplog.text


@pytest.mark.parametrize("message", [
    "Bad Request: not enough rights to send text messages to the chat", "Bad Request: TOPIC_CLOSED",
    "Bad Request: message thread not found",
])
async def test_a_chat_dom_may_not_write_in_is_given_up_at_once_and_the_owner_told(setup_dispatch, message):
    app, dispatch, _ = await setup_dispatch()
    await dispatch.presence.go_online(GROUP, parse_habits(""))
    sends = send_fails(app, telegram_error(TelegramBadRequest, message))
    await deliver(app)
    assert len(sends) == 1 and (await app.store.get_unread(GROUP))[0] == 0
    events = [row.text for row in await app.store.get_recent_chat_window(OWNER) if row.role == "event"]
    assert any("Gave up on the unread messages" in text and "won't let me write there" in text for text in events)


async def test_giving_up_in_the_owners_dm_tells_him(setup_dispatch):
    app, dispatch, _ = await setup_dispatch()
    await dispatch.presence.go_online(OWNER, parse_habits(""))
    sends = send_fails(app, RuntimeError("network down"), RuntimeError("network down"), RuntimeError("network down"), None)
    for msg_id in (1, 2, 3):
        await deliver(app, msg_id, chat_id=OWNER, sender=OWNER)
    assert (await app.store.get_unread(OWNER))[0] == 0
    assert len(sends) == 4  # three failed turns, then the notice
    assert "Couldn't answer your last messages\nmy turns kept failing (RuntimeError)." in app.bot.of("send", OWNER)[-1][2]


async def test_other_bad_requests_are_retried_like_any_failure(setup_dispatch):
    app, dispatch, _ = await setup_dispatch()
    await dispatch.presence.go_online(GROUP, parse_habits(""))
    send_fails(app, telegram_error(TelegramBadRequest, "Bad Request: message is too long"))
    await deliver(app)
    assert (await app.store.get_unread(GROUP))[0] == 1


async def test_chat_is_marked_read_after_three_consecutive_failures(setup_dispatch, caplog):
    app, dispatch, _ = await setup_dispatch()
    await dispatch.presence.go_online(GROUP, parse_habits(""))
    sends = send_fails(app, RuntimeError("network down"))
    for msg_id in (1, 2):
        await deliver(app, msg_id)
        assert (await app.store.get_unread(GROUP))[0] == msg_id
    await deliver(app, 3)
    assert (await app.store.get_unread(GROUP))[0] == 0
    assert len(sends) == 3 and "giving up" in caplog.text
    await deliver(app, 4)
    assert (await app.store.get_unread(GROUP))[0] == 1  # the count starts again


async def test_a_successful_turn_resets_the_failure_count(setup_dispatch):
    app, dispatch, _ = await setup_dispatch()
    await dispatch.presence.go_online(GROUP, parse_habits(""))
    oops = RuntimeError("network down")
    send_fails(app, oops, oops, None, oops, oops)
    for msg_id in range(1, 6):
        if msg_id == 4:  # past the yield after the one reply that went out
            dispatch.now.advance(minutes=11)
            await dispatch.presence.go_online(GROUP, parse_habits(""))
        await deliver(app, msg_id)
    assert (await app.store.get_unread(GROUP))[0] == 2


async def test_an_exhausted_provider_budget_leaves_the_messages_unread_and_retries_later(setup_dispatch, monkeypatch):
    from dom.dispatch import PROVIDER_BUDGET_RETRY
    from dom.llm import BudgetRefusal, ChatBudgetExhausted

    app, dispatch, clock = await setup_dispatch()
    await dispatch.presence.go_online(GROUP, parse_habits(""))
    exhausted = ChatBudgetExhausted((BudgetRefusal("openrouter_credits", None, None, None, None),))
    answer = app.client.complete
    refusing = True

    async def complete(*args, **kwargs):
        if refusing:
            raise exhausted
        return await answer(*args, **kwargs)

    monkeypatch.setattr(app.client, "complete", complete)
    await app.store.record_new_message(StoredMessage(
        chat_id=str(GROUP), msg_id=1, sender_user_id=FRIEND, text="you there?",
        visibility_scope=app.store.visibility_for(GROUP), created_at=(clock.at - timedelta(seconds=20)).isoformat(),
    ))
    await dispatch.tick()
    await drain_dispatch(dispatch)
    assert (await app.store.get_unread(GROUP))[0] == 1  # not marked read, and no 👀 that says it was
    assert app.bot.of("react", GROUP) == [] and app.bot.of("send", GROUP) == []
    assert "insufficient credits" in app.bot.of("send", OWNER)[-1][2]

    refusing = False  # topped up
    clock.advance(minutes=1)
    await dispatch.tick()
    await drain_dispatch(dispatch)
    assert (await app.store.get_unread(GROUP))[0] == 1  # the tick waits out the backoff
    clock.advance(seconds=PROVIDER_BUDGET_RETRY.total_seconds())
    await dispatch.tick()
    await drain_dispatch(dispatch)
    assert (await app.store.get_unread(GROUP))[0] == 0 and len(app.bot.of("send", GROUP)) == 1


async def test_online_chat_with_an_orphaned_unread_message_is_answered_on_tick(setup_dispatch):
    app, dispatch, clock = await setup_dispatch()
    await dispatch.presence.go_online(GROUP, parse_habits(""))
    # Recorded before a restart: its debounce died with the process.
    await app.store.record_new_message(StoredMessage(
        chat_id=str(GROUP), msg_id=1, sender_user_id=FRIEND, text="did you see this?",
        visibility_scope=app.store.visibility_for(GROUP), created_at=(clock.at - timedelta(seconds=5)).isoformat(),
    ))
    await dispatch.tick()
    assert not app.script.requests  # too fresh: a live debounce would normally own it
    clock.advance(seconds=6)
    await dispatch.tick()
    assert len(app.script.requests) == 1
    await dispatch.tick()
    assert len(app.script.requests) == 1


@pytest.mark.parametrize("command", ["/wake", "/sleep"])
async def test_owner_command_for_an_unknown_chat_creates_nothing(setup_dispatch, command):
    app, _, _ = await setup_dispatch()
    await deliver(app, chat_id=OWNER, sender=OWNER, text=f"{command} 424242")
    assert app.bot.of("send", OWNER)[-1][2] == "unknown chat"
    assert "424242" not in [chat["chat_id"] for chat in await app.store.list_chats()]
    assert not app.script.requests


@pytest.mark.parametrize("command", ["/wake", "/sleep"])
async def test_owner_command_for_a_chat_that_is_not_approved_is_unknown(setup_dispatch, command):
    app, dispatch, _ = await setup_dispatch()
    await app.store.set_chat_auth_status(FRIEND, "pending_approval")
    await deliver(app, chat_id=OWNER, sender=OWNER, text=f"{command} {FRIEND}")
    assert app.bot.of("send", OWNER)[-1][2] == "unknown chat"
    assert (await dispatch.presence.state(FRIEND, parse_habits("")))[0] == "offline"
    assert not app.script.requests


async def test_decide_logs_a_failing_gate_instead_of_raising(setup_dispatch, caplog):
    app, dispatch, _ = await setup_dispatch()

    async def broken(chat_id):
        raise RuntimeError("database is locked")

    app.store.get_chat_auth_status = broken
    await dispatch._decide(GROUP)
    assert "database is locked" in caplog.text
    await dispatch.tick()  # the background poll path must not leak a task exception either
    assert all(task.exception() is None for task in list(dispatch._tasks) if task.done())


async def test_decide_logs_a_failing_media_wait_instead_of_raising(setup_dispatch, caplog):
    app, dispatch, _ = await setup_dispatch()

    async def broken(chat_id):
        raise RuntimeError("media wait broke")

    dispatch._wait_media = broken
    await dispatch._decide(GROUP)
    assert "media wait broke" in caplog.text


async def test_media_check_failure_does_not_stop_the_message_being_dispatched(setup_dispatch):
    app, dispatch, _ = await setup_dispatch()
    await dispatch.presence.go_online(GROUP, parse_habits(""))

    async def broken(chat_id, habits):
        raise RuntimeError("presence lookup failed")

    dispatch.presence.is_online = broken
    photo = tg(text=None, photo=[PhotoSize(file_id="f", file_unique_id="u", width=1, height=1)])
    app.media_describer = object()
    await handle_message(app, photo)
    await drain_dispatch(dispatch)
    assert len(app.script.requests) == 1


# ---- a turn that ends in silence ---------------------------------------------------------------

QUIET = json.dumps({"no_response": True})


def seen(app):
    return [(call[2], call[3][0].emoji) for call in app.bot.of("react")]


async def online_with(setup_dispatch, *replies, chat_id=GROUP, jev=None, sleep=no_sleep):
    app, dispatch, clock = await setup_dispatch(jev, chat_id=chat_id, sleep=sleep)
    app.script.contents[:] = list(replies)
    await dispatch.presence.go_online(chat_id, parse_habits(""))
    return app, dispatch, clock


async def test_online_turn_that_stays_quiet_marks_the_newest_message_seen(setup_dispatch):
    app, _, _ = await online_with(setup_dispatch, QUIET, chat_id=FRIEND)
    await deliver(app, 42, chat_id=FRIEND, sender=FRIEND)
    assert seen(app) == [(42, "👀")]
    assert not app.bot.of("send")
    assert last_outcome(app) == "Marked seen 👀"


def last_outcome(app) -> str:
    return app.store._conn.execute("SELECT outcome FROM turns ORDER BY id DESC LIMIT 1").fetchone()[0]


async def test_an_owner_message_the_model_left_unanswered_says_so_in_the_turn_log(setup_dispatch):
    """F-9: the owner asked, the model ran and nothing went out. The log says no answer, not a plain "marked seen"."""
    app, _, _ = await online_with(setup_dispatch, QUIET, chat_id=OWNER)
    await deliver(app, 42, chat_id=OWNER, sender=OWNER)
    assert seen(app) == [(42, "👀")]
    assert last_outcome(app) == "No answer: marked seen 👀"


async def test_an_owner_message_left_unanswered_without_the_seen_reaction_still_says_no_answer(setup_dispatch):
    app, _, _ = await online_with(setup_dispatch, QUIET, chat_id=OWNER)
    app.config = app.config.model_copy(update={"presence": PresenceConfig(seen_reaction=False)})
    await deliver(app, 42, chat_id=OWNER, sender=OWNER)
    assert not app.bot.of("react")
    assert last_outcome(app) == "No answer"


async def test_triage_ignore_marks_the_newest_message_seen_without_a_model_call(setup_dispatch):
    app, _, _ = await online_with(setup_dispatch, jev=FakeJev("ignore", confidence=0.9), chat_id=FRIEND)
    await deliver(app, 7, chat_id=FRIEND, sender=FRIEND)
    assert seen(app) == [(7, "👀")]
    assert not app.script.requests


async def test_a_reply_needs_no_seen_reaction(setup_dispatch):
    app, _, _ = await online_with(setup_dispatch, chat_id=FRIEND)  # the scripted model answers "hey"
    await deliver(app, 3, chat_id=FRIEND, sender=FRIEND)
    assert [call[2] for call in app.bot.of("send")] == ["hey"] and not app.bot.of("react")


async def test_a_chosen_reaction_needs_no_seen_reaction(setup_dispatch):
    app, _, _ = await online_with(setup_dispatch, json.dumps({"react": "🔥"}), chat_id=FRIEND)
    await deliver(app, 3, chat_id=FRIEND, sender=FRIEND)
    assert seen(app) == [(3, "🔥")]


async def test_an_unsupported_chosen_reaction_leaves_the_message_seen_not_unanswered(setup_dispatch):
    app, _, _ = await online_with(setup_dispatch, json.dumps({"react": "😏"}), chat_id=FRIEND)
    await deliver(app, 3, chat_id=FRIEND, sender=FRIEND)
    assert seen(app) == [(3, "👀")]


async def test_offline_and_asleep_chats_get_no_seen_reaction(setup_dispatch):
    app, _, clock = await setup_dispatch(chat_id=FRIEND)
    await deliver(app, 1, chat_id=FRIEND, sender=FRIEND)  # offline
    clock.at = clock.at.replace(hour=2)
    await deliver(app, 2, chat_id=FRIEND, sender=FRIEND)  # asleep
    assert not app.bot.calls and not app.script.requests


async def test_the_switch_turns_the_seen_reaction_off(setup_dispatch):
    app, _, _ = await online_with(setup_dispatch, QUIET, chat_id=FRIEND)
    app.config = app.config.model_copy(update={"presence": PresenceConfig(seen_reaction=False)})
    await deliver(app, 3, chat_id=FRIEND, sender=FRIEND)
    assert [call for call in app.bot.calls if call[0] != "action"] == []  # only "typing" while he thought


async def test_a_batch_gets_one_seen_reaction_on_its_newest_message(setup_dispatch):
    ready = asyncio.Event()

    async def sleep(_):
        await ready.wait()

    app, _, _ = await online_with(setup_dispatch, QUIET, sleep=sleep, chat_id=FRIEND)
    for msg_id in range(1, 6):
        await handle_message(app, tg(chat_id=FRIEND, msg_id=msg_id))
    ready.set()
    await drain_dispatch(app.dispatch)
    assert seen(app) == [(5, "👀")]


async def test_a_chat_that_rejects_reactions_is_not_asked_again(setup_dispatch):
    app, _, _ = await online_with(setup_dispatch, QUIET, QUIET, chat_id=FRIEND)
    attempts = []

    async def refuse(chat_id, message_id, reaction=None, **kw):
        attempts.append(message_id)
        raise telegram_error(TelegramBadRequest, "Bad Request: REACTION_INVALID")

    app.bot.set_message_reaction = refuse
    await deliver(app, 1, chat_id=FRIEND, sender=FRIEND)
    await deliver(app, 2, chat_id=FRIEND, sender=FRIEND)
    assert attempts == [1]
    assert len(turn_requests(app)) == 2  # both turns still ran


async def test_a_quiet_group_turn_gets_no_seen_reaction(setup_dispatch):
    app, _, _ = await online_with(setup_dispatch, QUIET)  # read receipts are a DM thing; 👀 on every group lull is noise
    await deliver(app, 42)
    assert not app.bot.of("react") and not app.bot.of("send")


async def test_a_transient_reaction_error_does_not_turn_reactions_off(setup_dispatch):
    app, _, _ = await online_with(setup_dispatch, QUIET, QUIET, chat_id=FRIEND)
    attempts = []

    async def flaky(chat_id, message_id, reaction=None, **kw):
        attempts.append(message_id)
        if len(attempts) == 1:
            raise telegram_error(TelegramNetworkError, "connection reset")

    app.bot.set_message_reaction = flaky
    await deliver(app, 1, chat_id=FRIEND, sender=FRIEND)
    await deliver(app, 2, chat_id=FRIEND, sender=FRIEND)
    assert attempts == [1, 2]


async def test_a_message_from_another_bot_is_not_marked_seen(setup_dispatch):
    app, dispatch, _ = await setup_dispatch()
    other_bot = StoredMessage(
        chat_id=str(GROUP), msg_id=9, is_bot=True, sender_user_id=777, visibility_scope=f"chat:{GROUP}",
        text="beep", created_at="2026-01-01T12:00:00+00:00",
    )
    await dispatch._mark_seen(GROUP, other_bot)
    assert not app.bot.calls


# ---- a reply that could not be produced is never silent ----------------------------------------

async def test_the_owner_is_told_when_no_model_could_answer(setup_dispatch, caplog):
    app, _, _ = await online_with(setup_dispatch, "prose", "more prose", chat_id=OWNER)
    with caplog.at_level("WARNING", logger="dom.agent"):
        await deliver(app, 5, chat_id=OWNER, sender=OWNER)
    assert [call[2] for call in app.bot.of("send", OWNER)] == [NO_ANSWER_NOTICE]
    assert not app.bot.of("react")
    assert "no usable final answer" in caplog.text and "[malformed malformed]" in caplog.text


async def test_a_friend_gets_an_in_character_line_and_owner_gets_an_event(setup_dispatch):
    from dom.dispatch import FRIEND_NO_ANSWER_LINE

    app, _, _ = await online_with(setup_dispatch, "prose", "more prose", chat_id=FRIEND)
    await deliver(app, 5, chat_id=FRIEND, sender=FRIEND)
    assert [call[2] for call in app.bot.of("send", FRIEND)] == [FRIEND_NO_ANSWER_LINE]
    assert not app.bot.of("react")
    events = [row.text for row in await app.store.get_recent_chat_window(OWNER) if row.role == "event"]
    assert any("no usable final answer" in text for text in events)


async def test_a_proactive_turn_that_cannot_answer_stays_quiet(setup_dispatch):
    app, dispatch, _ = await online_with(setup_dispatch, "prose", "more prose", chat_id=OWNER)
    until = dispatch.now() + timedelta(minutes=5)
    actions = await dispatch._compose_turn(OWNER, "owner_dm", None, None, [], until, 0, False, read_habits(app.home))
    assert actions == Actions(no_response=True)


async def test_provider_budget_notice_is_owner_only_deduplicated_and_visible_in_status(setup_dispatch, browser, caplog):
    from dom.config import ModelEndpoint
    from dom.llm import ChatClient, FallbackClient
    from dom.provider_budget import ProviderBudgetNotices
    from zoneinfo import ZoneInfo

    app, dispatch, clock = await setup_dispatch(FakeJev(), chat_id=FRIEND)
    app.config = app.config.model_copy(update={"timezone": "Asia/Singapore"})
    await app.store.set_chat_auth_status(GROUP, "approved")
    for chat in (FRIEND, GROUP, OWNER):
        await dispatch.presence.go_online(chat, parse_habits(""))
    endpoint = ModelEndpoint(base_url="https://openrouter.ai/api/v1", model="example/model", api_key_env="MODEL_KEY")
    app.config.models["chat"] = endpoint
    key = "fictional-provider-credential"
    tz = ZoneInfo(app.config.timezone)
    reset = clock().replace(hour=0) + timedelta(days=1)
    recovered = False

    def handler(request):
        assert request.headers["Authorization"] == f"Bearer {key}"
        if recovered:
            return httpx.Response(200, json={"choices": [{"message": {"content": '{"bubbles":[{"text":"back"}]}'}}]})
        return httpx.Response(403, json={"error": {
            "message": f"Workspace daily budget of $0.50 exceeded. {key}",
            "metadata": {"limit_source": "openrouter_workspace_budget", "scope": "workspace",
                         "limit_usd": 0.50, "spend_usd": 0.505, "resets_at": reset.isoformat()},
        }})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http, browser(app) as dashboard:
        app.client = FallbackClient(ChatClient(endpoint, key, http, sleep=no_sleep), None)
        await deliver(app, chat_id=FRIEND)
        await deliver(app, chat_id=GROUP)
        assert not app.bot.of("send", FRIEND) and not app.bot.of("send", GROUP)
        assert len(app.bot.of("send", OWNER)) == 1
        for msg_id in (1, 2):
            await deliver(app, msg_id, chat_id=OWNER, sender=OWNER)
        # Dedup survives a process restart.
        dispatch.provider_budget = ProviderBudgetNotices(app.store)
        await deliver(app, 3, chat_id=OWNER, sender=OWNER)
        (notice,) = app.bot.of("send", OWNER)
        line = notice[2]
        assert "OpenRouter's workspace budget ($0.50)" in line
        assert f"Resets {reset.astimezone(tz):%d %b at %H:%M}" in line
        home = await dashboard.get("/api/home")
        assert home.json()["provider_budget"] == line.replace("\n", " ")
        await deliver(app, 4, chat_id=OWNER, sender=OWNER, text="/status")
        assert "workspace budget" in app.bot.of("send", OWNER)[-1][2]
        clock.at = reset + timedelta(minutes=1)
        assert (await dashboard.get("/api/home")).json()["provider_budget"] is None
        reset += timedelta(days=1)
        await dispatch.presence.wake(OWNER, parse_habits(""))
        await deliver(app, 5, chat_id=OWNER, sender=OWNER)
        assert len([call for call in app.bot.of("send", OWNER) if call[2].startswith("OpenRouter")]) == 2
        recovered = True
        await deliver(app, 6, chat_id=OWNER, sender=OWNER)
        assert app.bot.of("send", OWNER)[-1][2] == "back"
        assert (await dashboard.get("/api/home")).json()["provider_budget"] is None
        assert key not in caplog.text + home.text + (await app.store.kv_get("chat_provider_budget"))


@pytest.mark.parametrize("valid", [True, False])
async def test_a_migrated_reply_under_a_status_is_rechecked_and_linked(setup_dispatch, monkeypatch, valid):
    """PAC §6.5–6.6: the bubbles left over when a group upgrades mid-reply go through the same re-check at send and
    get the same heard links as the first send, so a withdrawal or Pause in between stops them, and what goes out is
    masked by a later withdrawal."""
    from dom.dispatch import QueueWaits, _MigratedReply

    old, new = GROUP, -10668
    app, dispatch, clock = await setup_dispatch(chat_id=old)
    turn = SimpleNamespace(chat_id=old)  # only its chat is read here; the re-check and the links are stubbed

    async def still_valid(pac_turn):
        assert pac_turn is turn
        return valid

    async def heard_at_send(chat_id):
        assert chat_id == old
        return (7, 9)

    monkeypatch.setattr(app.active_context, "still_valid", still_valid)
    monkeypatch.setattr(app.active_context, "heard_at_send", heard_at_send)
    sent: list[tuple[int, tuple]] = []

    async def perform(bot, store, chat_id, reply_to, actions, **kw):
        sent.append((chat_id, kw.get("pac_heard")))

    monkeypatch.setattr(executor, "perform", perform)
    waits = QueueWaits(start=clock(), debounce_until=None)
    waits.migrated_reply = _MigratedReply(
        actions=Actions(bubbles=[Bubble(text="see you there")]), ephemeral_recipient=None,
        ephemeral_ineligible_reason=None, typing_cps=10.0, pac_turn=turn,
    )
    await dispatch._handle_mid_reply_migration(old, new, waits)
    assert sent == ([(new, (7, 9))] if valid else [])


async def test_a_reply_turn_carries_the_room_line_and_is_held_to_the_rooms_length(setup_dispatch):
    """W1: the note describes how the room texts, and a long reply to a short message is put back once."""
    long = json.dumps({"bubbles": [{"text": "so the thing about that is a very long story about the market " * 3}]})
    app, _, _ = await online_with(
        setup_dispatch, long, json.dumps({"bubbles": [{"text": "all good"}]}), chat_id=FRIEND,
    )
    await deliver(app, 42, chat_id=FRIEND, sender=FRIEND, text="hey")
    requests = turn_requests(app)
    note = requests[0]["messages"][-1]["content"]
    assert "this room: short messages (about 30 characters)" in note  # too few messages: the measured baseline
    put_back = [r for r in app.script.requests if "yours is" in r["messages"][-1]["content"]]
    assert len(requests) == 1 and len(put_back) == 1  # one put-back, tools withheld
    assert [c[2] for c in app.bot.of("send", FRIEND)] == ["all good"]


LONG_ANSWER = json.dumps({"bubbles": [{"text": "so the thing about that is a very long story about the market " * 3}]})


def length_put_backs(app):
    return [r for r in app.script.requests if "yours is" in r["messages"][-1]["content"]]


@pytest.mark.parametrize("chat_id", [FRIEND, GROUP])  # a group's deep turn is capped at light, and is still deep
async def test_a_turn_jev_marked_deep_is_never_length_put_back(setup_dispatch, chat_id):
    app, _, _ = await online_with(setup_dispatch, LONG_ANSWER, LONG_ANSWER, chat_id=chat_id, jev=FakeJev(effort="deep"))
    await deliver(app, 42, chat_id=chat_id, sender=FRIEND, text="hm, thoughts")
    assert not length_put_backs(app)
    assert app.bot.of("send", chat_id)[0][2].startswith("so the thing")


async def test_a_light_turn_is_still_length_put_back_with_jev_on(setup_dispatch):
    app, _, _ = await online_with(
        setup_dispatch, LONG_ANSWER, json.dumps({"bubbles": ["all good"]}), chat_id=FRIEND, jev=FakeJev(effort="light"),
    )
    await deliver(app, 42, chat_id=FRIEND, sender=FRIEND, text="hm, thoughts")
    assert len(length_put_backs(app)) == 1


@pytest.mark.parametrize("asked", ["caption", "after", "reply"])
async def test_an_answer_about_a_photo_is_never_length_put_back(setup_dispatch, asked):
    app, _, _ = await online_with(setup_dispatch, LONG_ANSWER, LONG_ANSWER, chat_id=FRIEND)
    picture = [PhotoSize(file_id="f", file_unique_id="u", width=1, height=1)]
    if asked == "caption":
        await deliver(app, 41, chat_id=FRIEND, sender=FRIEND, text=None, photo=picture, caption="what bird is this")
    else:
        photo = tg(msg_id=40, chat_id=FRIEND, sender=FRIEND, text=None, photo=picture)
        await handle_message(app, photo)
        await handle_message(app, tg(
            msg_id=41, chat_id=FRIEND, sender=FRIEND, text="what bird is this?",
            reply_to=photo if asked == "reply" else None,
        ))
        await drain_dispatch(app.dispatch)
    assert app.bot.of("send", FRIEND) and not length_put_backs(app)


async def test_a_burst_is_answered_as_one_for_the_style_gates(setup_dispatch):
    """S2: the length and bubble checks read every unread message the turn answers, not only the newest."""
    reply = json.dumps({"bubbles": [{"text": "trip was great, " * 3}, {"text": "food: amazing"}, {"text": "hotel: fine"}]})
    app, _, _ = await online_with(setup_dispatch, reply, chat_id=FRIEND)
    for msg_id, text in ((41, "how was the trip"), (42, "and the food?"), (43, "and the hotel?")):
        await handle_message(app, tg(msg_id=msg_id, chat_id=FRIEND, sender=FRIEND, text=text))
    await drain_dispatch(app.dispatch)
    assert len(app.script.requests) == 1  # twice the burst, not twice "and the hotel?": no put-back
    assert len(app.bot.of("send", FRIEND)) == 3  # two questions asked: more than two bubbles may go


async def test_unread_human_turn_is_what_a_turn_answers(setup_dispatch):
    app, _, _ = await setup_dispatch(chat_id=GROUP)
    for msg_id, text, sender in ((1, "first", FRIEND), (2, "a bot line", 999), (3, "second", FRIEND), (4, "later", FRIEND)):
        await app.store.record_new_message(StoredMessage(
            chat_id=str(GROUP), msg_id=msg_id, text=text, role="user", sender_user_id=sender, is_bot=sender == 999,
            visibility_scope=f"chat:{GROUP}", created_at="2026-11-20T10:00:00+00:00",
        ))
    await app.store.mark_chat_read(GROUP, 1)
    assert [item.text for item in await app.store.unread_human_turn(GROUP, 3, None)] == ["second"]


async def test_a_catch_up_turn_answers_the_newest_burst_not_the_backlog(setup_dispatch):
    """Re-check S-2: after Dom was away, the backlog from everyone is not what the style gates measure against."""
    app, _, _ = await setup_dispatch(chat_id=GROUP)
    rows = (
        (1, "what did everyone think of the long thing we talked about yesterday?", 4242, "09:00"),
        (2, "and who is coming on saturday?", FRIEND, "10:00"),
        (3, "hey", FRIEND, "10:30"),
        (4, "you up", FRIEND, "10:33"),
    )
    for msg_id, text, sender, at in rows:
        await app.store.record_new_message(StoredMessage(
            chat_id=str(GROUP), msg_id=msg_id, text=text, role="user", sender_user_id=sender,
            visibility_scope=f"chat:{GROUP}", created_at=f"2026-11-20T{at}:00+00:00",
        ))
    assert [item.text for item in await app.store.unread_human_turn(GROUP, 4, None)] == ["hey", "you up"]  # 30 min gap ends the burst
    assert [item.text for item in await app.store.unread_human_turn(GROUP, 2, None)] == ["and who is coming on saturday?"]  # another sender


async def test_the_owner_asking_what_the_note_answers_is_not_length_put_back(setup_dispatch, monkeypatch):
    """S2: an answer built from the turn note's own facts (the agenda here) to the owner's question may run long."""
    agenda = json.dumps({"bubbles": [{"text": "you've got the dentist at 9, lunch with the team at 1 and gym at 6 " * 2}]})
    app, _, _ = await online_with(setup_dispatch, agenda, chat_id=OWNER)

    async def turn_note(scope, chat_id):
        return "agenda today: 09:00 dentist, 13:00 team lunch, 18:00 gym"

    monkeypatch.setattr(app.google, "turn_note", turn_note)
    await deliver(app, 5, chat_id=OWNER, sender=OWNER, text="what's on today?")
    assert len(app.script.requests) == 1
    monkeypatch.setattr(app.google, "turn_note", lambda scope, chat_id: asyncio.sleep(0, ""))
    app.script.contents[:] = [agenda, json.dumps({"bubbles": [{"text": "busy day"}]})]
    await deliver(app, 6, chat_id=OWNER, sender=OWNER, text="what's on today?")
    assert len(app.script.requests) == 3  # nothing in the note to answer from: put back once


async def test_all_chats_are_read_for_the_room_only_when_this_chat_has_too_few(setup_dispatch, monkeypatch):
    """N3."""
    app, _, _ = await setup_dispatch(chat_id=GROUP)
    for n in range(20):
        await app.store.record_new_message(StoredMessage(
            chat_id=str(GROUP), msg_id=n + 1, text=f"message {n}", role="user", sender_user_id=FRIEND,
            visibility_scope=f"chat:{GROUP}", created_at=f"2026-11-20T10:{n:02d}:00+00:00",
        ))
    reads = []
    room_lines = app.store.room_lines

    async def counted(chat_id, *, private, limit=400):
        reads.append(chat_id)
        return await room_lines(chat_id, private=private, limit=limit)

    monkeypatch.setattr(app.store, "room_lines", counted)
    assert (await app.store.room_style(GROUP, private=False)).measured == 20 and reads == [GROUP]
    reads.clear()
    assert (await app.store.room_style(FRIEND, private=False)).measured == 20 and reads == [FRIEND, None]


async def test_a_turn_recomposed_after_an_activity_change_gets_no_second_style_put_back(setup_dispatch, monkeypatch):
    """v0.9.3 A1: P2 allows one style put-back per turn, including across the recompose a changed activity status
    forces (§6.6)."""
    long = json.dumps({"bubbles": [{"text": "so the thing about that is a very long story about the market " * 3}]})
    short = json.dumps({"bubbles": [{"text": "all good"}]})
    app, _, _ = await online_with(setup_dispatch, long, short, long, short, chat_id=FRIEND)
    from dom.active_context.service import PacTurn, View

    pac_turn = PacTurn(FRIEND, View(FRIEND), 0, "")

    async def recipient_turn(chat_id):
        return pac_turn

    checks = iter([False, True])

    async def still_valid(turn):
        return next(checks)

    monkeypatch.setattr(app.active_context, "recipient_turn", recipient_turn)
    monkeypatch.setattr(app.active_context, "still_valid", still_valid)
    await deliver(app, 42, chat_id=FRIEND, sender=FRIEND, text="hey")
    put_back = [r for r in app.script.requests if "yours is" in r["messages"][-1]["content"]]
    assert len(app.script.requests) == 3 and len(put_back) == 1  # compose, its put-back, the recompose as it stands
    assert [c[2] for c in app.bot.of("send", FRIEND)][0].startswith("so the thing")


@pytest.mark.parametrize(("chat", "text", "asked"), [
    (OWNER, "call me Louie", True), (OWNER, "call me later", False), (GROUP, "call me Louie", False),
])
async def test_a_name_change_in_the_owners_dm_requires_its_tool(setup_dispatch, monkeypatch, chat, text, asked):
    """Dominic Dev check (2026-12-01): the owner's plain name change makes the turn require set_preferred_name."""
    import dom.dispatch as dispatch_module

    seen = []
    real = dispatch_module.run_turn

    async def spy(*args, **kwargs):
        seen.append(kwargs.get("required_tool"))
        return await real(*args, **kwargs)

    monkeypatch.setattr(dispatch_module, "run_turn", spy)
    from tghelpers import FINAL

    app, _, _ = await online_with(setup_dispatch, FINAL, FINAL, FINAL, chat_id=chat)
    await deliver(app, 5, chat_id=chat, sender=OWNER, text=text)
    assert seen and (seen[0] is not None and seen[0][0] == "set_preferred_name") == asked


@pytest.mark.parametrize(("text", "answer"), [
    ("remember my sister's birthday is 3 May", "got it"), ("i'm going for a run, back at 6", "got it"),
    ("are you done with work?", "yep, done."), ("how was the weekend plan", "sorted, going hiking sat"),
])
async def test_ordinary_owner_chat_is_never_answered_with_a_false_done_check(setup_dispatch, text, answer):
    """v0.9.6 review (Fable): each of these was put back and then replaced with "I haven't done that."."""
    app, _, _ = await online_with(setup_dispatch, json.dumps({"bubbles": [{"text": answer}]}), chat_id=OWNER)
    await deliver(app, 5, chat_id=OWNER, sender=OWNER, text=text)
    assert [call[2] for call in app.bot.of("send")] == [answer]


@pytest.mark.parametrize(("chat", "put_back"), [(OWNER, True), (FRIEND, False)])
async def test_a_false_done_for_a_requested_reminder_is_put_back_in_the_owners_dm_only(setup_dispatch, chat, put_back):
    done, asks = json.dumps({"bubbles": [{"text": "done"}]}), json.dumps({"bubbles": [{"text": "9am or 9pm?"}]})
    app, _, _ = await online_with(setup_dispatch, done, asks, chat_id=chat)
    await deliver(app, 5, chat_id=chat, sender=chat, text="set a reminder for 9")
    assert [call[2] for call in app.bot.of("send")] == (["9am or 9pm?"] if put_back else ["done"])


@pytest.mark.parametrize("answer", [
    "noted", "got it, 9pm", "9pm stretch, noted", "will do", "okay 👍", "What time?",
    "Set for 9pm. Anything else?", "Done, set for 9pm. When it goes off I'll ping you.",
    "Set for 9pm, is that ok", "Reminder set for 9pm, which is in 2 hours", "Set for 9pm, can't wait!",
])
async def test_an_explicit_reminder_requires_its_tool_after_a_final_reply(setup_dispatch, answer):
    correction = "What time?" if answer == "What time?" else "Today or tomorrow?"
    owner = "remind me to stretch" if answer == "What time?" else "remind me to stretch at 9pm"
    app, _, _ = await online_with(setup_dispatch, said(answer), said(correction), chat_id=OWNER)
    await deliver(app, 5, chat_id=OWNER, sender=OWNER, text=owner)

    first, second = turn_requests(app)
    [remind] = [tool for tool in first["tools"] if tool["function"]["name"] == "remind"]
    # A plain timed request can only create its reminder on the retry. An open question keeps the full offer.
    assert second["tools"] == (first["tools"] if answer == "What time?" else [remind])
    assert "call remind" in second["messages"][-1]["content"]
    assert [call[2] for call in app.bot.of("send")] == [correction]
    assert await app.dispatch.reminders.active() == []


@pytest.mark.parametrize("answer", ["noted", "got it, 9pm", "9pm stretch, noted", "will do"])
async def test_a_reminder_still_unset_after_the_put_back_is_logged(setup_dispatch, answer, caplog):
    """Dev edge re-test (5 Dec): with no reminder row, an acknowledgement is a false "got it" and never goes out."""
    app, _, _ = await online_with(setup_dispatch, said(answer), said(answer), chat_id=OWNER)
    with caplog.at_level("INFO", logger="dom.agent"):
        await deliver(app, 5, chat_id=OWNER, sender=OWNER, text="remind me to stretch at 9pm")

    assert len(turn_requests(app)) == 2
    assert [call[2] for call in app.bot.of("send")] == ["i haven't set that reminder yet."]
    assert "reminder not set" in caplog.text
    assert await app.dispatch.reminders.active() == []


@pytest.mark.parametrize(("question", "answer"), [
    ("What time do you usually sleep?", "11"), ("What time?", "9pm"), ("What time?", "yes"),
    ("What time?", "one of those days"), ("What time?", "long day"), ("What time?", "2024"),
    ("What time?", "never mind"), ("What time?", "hello"), ("What time?", "remind me what their number is"),
])
async def test_the_next_owner_message_does_not_inherit_a_reminder_request(setup_dispatch, question, answer):
    app, _, _ = await online_with(setup_dispatch, said(question), said(question), chat_id=OWNER)
    await deliver(app, 5, chat_id=OWNER, sender=OWNER, text="remind me to stretch")
    initial_calls = len(turn_requests(app))
    app.script.contents[:] = [said("👍")]
    await deliver(app, 6, chat_id=OWNER, sender=OWNER, text=answer)
    assert len(turn_requests(app)) == initial_calls + 1
    assert [call[2] for call in app.bot.of("send")] == [question, "👍"]


@pytest.mark.parametrize(("chat", "message", "relayed"), [
    (OWNER, "remind me what their number is", False),
    (OWNER, "remind me again how it works?", False),
    (OWNER, "remind me to stretch at 9pm", True),
    (FRIEND, "remind me to stretch at 9pm", False),
    (GROUP, "remind me to stretch at 9pm", False),
])
async def test_the_reminder_put_back_needs_own_words_in_the_owner_dm(setup_dispatch, chat, message, relayed):
    from aiogram.types import MessageOriginHiddenUser

    app, _, _ = await online_with(setup_dispatch, said("noted"), chat_id=chat)
    kwargs = {"forward_origin": MessageOriginHiddenUser(date=NOW, sender_user_name="A friend")} if relayed else {}
    await deliver(app, 5, chat_id=chat, sender=FRIEND if chat == FRIEND else OWNER, text=message, **kwargs)

    assert len(turn_requests(app)) == 1
    assert [call[2] for call in app.bot.of("send")] == ["noted"]


@pytest.mark.parametrize("authored", [True, False])
async def test_an_earlier_own_reminder_request_in_the_turn_requires_the_tool(setup_dispatch, authored):
    """Owner decision (2 Dec): a reminder asked for in any of the owner's own messages this turn counts, also in the
    regex fallback (no Jev here); a forwarded one never does."""
    confirmation = "set for 9pm 👍"
    app, _, _ = await online_with(setup_dispatch, said(confirmation), said("I haven't set a reminder yet."), chat_id=OWNER)
    await app.store.record_new_message(StoredMessage(
        chat_id=str(OWNER), msg_id=4, sender_user_id=OWNER, authored=authored,
        visibility_scope=app.store.visibility_for(OWNER), text="remind me to stretch at 9pm", created_at=NOW.isoformat(),
    ))
    await deliver(app, 5, chat_id=OWNER, sender=OWNER, text="thanks!")

    requests = turn_requests(app)
    if authored:
        assert len(requests) == 2
        assert "The owner asked you to schedule a reminder" in requests[-1]["messages"][-1]["content"]
    else:
        assert len(requests) == 1
    assert [call[2] for call in app.bot.of("send")] == (["I haven't set a reminder yet."] if authored else [confirmation])
    assert await app.dispatch.reminders.active() == []


async def test_a_restarted_turn_keeps_its_withdrawn_nudge_and_used_put_back(setup_dispatch, monkeypatch):
    """v0.9.5 re-check (Sol): a newer message restarting the turn made a fresh attempt that forgot a nudge the first
    attempt withdrew and the put-back it used (P2: one per turn), so a voice note or a second put-back could follow."""
    app, dispatch, _ = await setup_dispatch(chat_id=OWNER)
    await dispatch.presence.go_online(OWNER, parse_habits(""))
    entered, seen = asyncio.Event(), []

    async def compose(client, messages, tools, ctx, **kwargs):
        state = kwargs["repair_state"]
        seen.append((state.put_back_used, state.media_nudge_withdrawn))
        if not entered.is_set():
            state.put_back_used = state.media_nudge_withdrawn = True
            entered.set()
            await asyncio.Future()  # cancelled by the newer message
        return Actions(bubbles=[Bubble(text="hey")])

    monkeypatch.setattr("dom.dispatch.run_turn", compose)
    await handle_message(app, tg(chat_id=OWNER, sender=OWNER))
    await asyncio.wait_for(entered.wait(), timeout=2)
    await handle_message(app, tg(chat_id=OWNER, sender=OWNER, msg_id=2))
    await asyncio.wait_for(drain_dispatch(dispatch), timeout=2)
    assert seen == [(False, False), (True, True)]


# ---- Jev owner-DM intent judgement (Tests 6-17) ----------------------------------------------


def _intent_answers(**overrides):
    answers = {
        kind: {"type": "choice", "choice": "no", "confidence": 0.95, "probabilities": {"yes": 0.05, "no": 0.95}}
        for kind in ("calendar", "booking", "send", "delete", "goal")
    }
    answers["reminder"] = {
        "type": "choice", "choice": "no", "confidence": 0.95, "probabilities": {"no": 0.95, "one": 0.03, "several": 0.02},
    }
    for kind, value in overrides.items():
        if value is None:
            answers[kind] = None
        elif kind == "reminder":
            probs = (
                {"no": 0.03, "one": 0.92, "several": 0.05}
                if value == "one"
                else {"no": 0.02, "one": 0.08, "several": 0.90}
                if value == "several"
                else {"no": 0.95, "one": 0.03, "several": 0.02}
            )
            answers["reminder"] = {"type": "choice", "choice": value, "confidence": 0.95, "probabilities": probs}
        else:
            probs = {"yes": 0.95, "no": 0.05} if value == "yes" else {"yes": 0.05, "no": 0.95}
            answers[kind] = {"type": "choice", "choice": value, "confidence": 0.95, "probabilities": probs}
    return answers


def _intent_calls(jev):
    from dom import intent

    return [call for call in jev.calls if set(call[1]) == set(intent.QUESTIONS)]


async def test_6_dev_1_explicit_reminder_with_jev_requires_put_back(setup_dispatch):
    jev = FakeJev(intent=_intent_answers(reminder="one"))
    app, _, _ = await online_with(setup_dispatch, said("noted"), said("Today or tomorrow?"), chat_id=OWNER, jev=jev)
    await deliver(app, 5, chat_id=OWNER, sender=OWNER, text="remind me to stretch at 9pm")

    requests = turn_requests(app)
    assert len(requests) == 2
    assert "call remind" in requests[1]["messages"][-1]["content"]
    assert [call[2] for call in app.bot.of("send")] == ["Today or tomorrow?"]
    assert len(_intent_calls(jev)) == 1


async def test_7_dev_2_send_me_a_reminder_and_control_regex_miss(setup_dispatch):
    # Exact Dev 2 transcript: Jev marks reminder=one and send=no; a "sent" claim is not flagged as an unbacked send.
    jev = FakeJev(intent=_intent_answers(reminder="one", send="no"))
    app, _, _ = await online_with(
        setup_dispatch, said("noted"), said("I sent you the note, what day did you mean?"), chat_id=OWNER, jev=jev,
    )
    await deliver(app, 5, chat_id=OWNER, sender=OWNER, text="send me a reminder to wake the dog at 8am")
    requests = turn_requests(app)
    assert len(requests) == 2
    assert "call remind" in requests[1]["messages"][-1]["content"]
    assert [call[2] for call in app.bot.of("send")] == ["I sent you the note, what day did you mean?"]

    # Control run on a wording regex reads as send only ("send a quick reminder ..."):
    # without Jev, remind is not required and "I sent it" is treated as an unbacked send;
    # with Jev (reminder=one, send=no), remind IS required and "I sent it" is not flagged as send.
    control_app, _, _ = await online_with(
        setup_dispatch, said("I sent it."), said("I haven't done that."), chat_id=OWNER, jev=None,
    )
    await deliver(control_app, 6, chat_id=OWNER, sender=OWNER, text="send a quick reminder to wake the dog at 8am")
    control_reqs = turn_requests(control_app)
    assert len(control_reqs) == 2
    assert "was not called successfully" in control_reqs[1]["messages"][-1]["content"]
    assert "call remind" not in control_reqs[1]["messages"][-1]["content"]

    fixed_app, _, _ = await online_with(
        setup_dispatch, said("I sent it."), said("What day?"), chat_id=OWNER,
        jev=FakeJev(intent=_intent_answers(reminder="one", send="no")),
    )
    await deliver(fixed_app, 7, chat_id=OWNER, sender=OWNER, text="send a quick reminder to wake the dog at 8am")
    fixed_reqs = turn_requests(fixed_app)
    assert len(fixed_reqs) == 2
    assert "call remind" in fixed_reqs[1]["messages"][-1]["content"]
    assert [call[2] for call in fixed_app.bot.of("send")] == ["What day?"]


async def test_8_dev_3_wake_catchup_burst_with_earlier_dom_reply_and_several_reminders(setup_dispatch):
    from dom.tools import REMIND_SEVERAL

    jev = FakeJev(urgency=0, intent=_intent_answers(reminder="several"))
    app, _, clock = await setup_dispatch(jev, chat_id=OWNER)
    clock.at = clock.at.replace(hour=2)  # asleep: an offline Dom now answers the owner's DM at once
    await app.store.record_new_message(StoredMessage(
        chat_id=str(OWNER), msg_id=1, role="assistant", sender_user_id=None,
        visibility_scope=app.store.visibility_for(OWNER), text="set, 8:15 walk the dog ⏰", created_at=NOW.isoformat(),
    ))
    await app.store.mark_chat_read(OWNER, 1)

    await deliver(app, 2, chat_id=OWNER, sender=OWNER, text="send me another reminder for 845 to walk the dog")
    await deliver(app, 3, chat_id=OWNER, sender=OWNER, text="send another at 9")
    assert turn_requests(app) == []  # stayed asleep
    jev.calls.clear()

    app.script.contents[:] = [said("9am dog walk, noted"), said("What days for both reminders?")]
    await deliver(app, 4, chat_id=OWNER, sender=OWNER, text="/wake")

    intent_calls = _intent_calls(jev)
    assert len(intent_calls) == 1
    assert [c for c in jev.calls if "action" in c[1]] == []  # triage did not run on catch-up
    state = intent_calls[0][0]
    assert '<earlier>\n<msg from="dom">set, 8:15 walk the dog ⏰</msg>\n</earlier>' in state
    assert '<msg from="owner">send me another reminder for 845 to walk the dog</msg>' in state
    assert '<msg from="owner">send another at 9</msg>' in state

    requests = turn_requests(app)
    assert len(requests) == 2
    assert REMIND_SEVERAL in requests[1]["messages"][-1]["content"]
    assert [call[2] for call in app.bot.of("send", OWNER)] == ["Dom is up.", "What days for both reminders?"]


async def test_9_recall_questions_are_not_put_back(setup_dispatch):
    jev = FakeJev(intent=_intent_answers(reminder="no"))
    app, _, _ = await online_with(setup_dispatch, said("His name is Sam."), chat_id=OWNER, jev=jev)
    await deliver(app, 5, chat_id=OWNER, sender=OWNER, text="remind me his name")
    assert len(turn_requests(app)) == 1
    assert [call[2] for call in app.bot.of("send")] == ["His name is Sam."]

    regex_app, _, _ = await online_with(setup_dispatch, said("555-0100."), chat_id=OWNER, jev=None)
    await deliver(regex_app, 6, chat_id=OWNER, sender=OWNER, text="remind me what their number is")
    assert len(turn_requests(regex_app)) == 1
    assert [call[2] for call in regex_app.bot.of("send")] == ["555-0100."]


async def test_10_reported_speech_and_plans_go_out_without_put_back(setup_dispatch):
    jev = FakeJev(intent=_intent_answers())
    for msg_id, text in enumerate(("my sister told me to book the restaurant", "i'll send it tonight"), start=5):
        app, _, _ = await online_with(setup_dispatch, said("nice, booked for when?"), chat_id=OWNER, jev=jev)
        await deliver(app, msg_id, chat_id=OWNER, sender=OWNER, text=text)
        assert len(turn_requests(app)) == 1
        assert [call[2] for call in app.bot.of("send")] == ["nice, booked for when?"]


@pytest.mark.parametrize(("chat_id", "thread_id"), [(GROUP, None), (GROUP, 77), (FRIEND, None)])
async def test_11_non_owner_chats_and_group_topics_never_call_jev_for_intent(setup_dispatch, chat_id, thread_id):
    jev = FakeJev(intent=_intent_answers(reminder="one"))
    app, _, _ = await online_with(setup_dispatch, said("noted"), chat_id=chat_id, jev=jev)
    await deliver(
        app, 5, chat_id=chat_id, sender=FRIEND, text="remind me to stretch at 9pm", thread_id=thread_id,
    )
    assert _intent_calls(jev) == []
    assert len(turn_requests(app)) == 1
    assert [call[2] for call in app.bot.of("send", chat_id)] == ["noted"]


@pytest.mark.parametrize("mode", ["unavailable", "skipped", "empty", "refusal"])
async def test_12_jev_failures_fall_back_to_regex(setup_dispatch, mode):
    class FailingIntentJev(FakeJev):
        async def decide(self, state, questions):
            if "reminder" in questions:
                self.calls.append((state, questions))
                if mode == "unavailable":
                    raise JevUnavailable("down")
                if mode == "skipped":
                    raise ModelCallSkipped("cap")
                if mode == "empty":
                    return {}
                return dict.fromkeys(questions)
            return await super().decide(state, questions)

    for msg_id, text in enumerate(("remind me to stretch at 9pm", "set a reminder for 9"), start=5):
        app, _, _ = await online_with(
            setup_dispatch, said("noted"), said("What day?"), chat_id=OWNER, jev=FailingIntentJev(),
        )
        await deliver(app, msg_id, chat_id=OWNER, sender=OWNER, text=text)
        requests = turn_requests(app)
        assert len(requests) == 2
        assert "call remind" in requests[1]["messages"][-1]["content"]
        assert [call[2] for call in app.bot.of("send")] == ["What day?"]


async def test_13_intent_timeout_cancels_jev_and_logs_regex_source(setup_dispatch, monkeypatch):
    from dom import intent

    monkeypatch.setattr(intent, "INTENT_WAIT", 0.05)
    never, asked = asyncio.Event(), asyncio.Event()
    cancelled = False
    events = []
    real_event = turn_log.event

    def capture_event(kind, /, **fields):
        events.append((kind, fields))
        return real_event(kind, **fields)

    monkeypatch.setattr(turn_log, "event", capture_event)

    class HangingIntentJev(FakeJev):
        async def decide(self, state, questions):
            nonlocal cancelled
            if "reminder" in questions:
                self.calls.append((state, questions))
                asked.set()
                try:
                    await never.wait()
                except asyncio.CancelledError:
                    cancelled = True
                    raise
            return await super().decide(state, questions)

    app, dispatch, _ = await online_with(
        setup_dispatch, said("noted"), said("Today or tomorrow?"), chat_id=OWNER, jev=HangingIntentJev(),
    )
    complete, turn_intent, asking = app.client.complete, dispatch._turn_intent, []

    def starts_asking(*args, **kwargs):
        pending = turn_intent(*args, **kwargs)
        asking.extend([pending._task] if pending._task is not None else [])
        return pending

    async def answers_once_jev_is_asked(*args, **kwargs):  # the wait runs from the turn's start, so it could end first
        was_asked = asyncio.ensure_future(asked.wait())
        if asking:  # an intent check that ends without asking Jev lets the reply go on, so the test fails below
            await asyncio.wait({was_asked, *asking}, return_when=asyncio.FIRST_COMPLETED)
        was_asked.cancel()
        return await complete(*args, **kwargs)

    monkeypatch.setattr(dispatch, "_turn_intent", starts_asking)
    monkeypatch.setattr(app.client, "complete", answers_once_jev_is_asked)
    await deliver(app, 5, chat_id=OWNER, sender=OWNER, text="remind me to stretch at 9pm")

    assert cancelled
    assert len(turn_requests(app)) == 2
    intent_events = [fields for kind, fields in events if kind == "intent"]
    assert len(intent_events) == 1 and intent_events[0]["source"] == "regex"


async def test_14_intent_runs_concurrently_and_tool_rounds_never_wait(setup_dispatch, monkeypatch):
    release = asyncio.Event()

    class GatedIntentJev(FakeJev):
        async def decide(self, state, questions):
            if "reminder" in questions:
                self.calls.append((state, questions))
                await release.wait()
                return _intent_answers(reminder="one")
            return await super().decide(state, questions)

    # 1. Jev finishes after the chat model's first reply returns -> verdict still used (put-back fires).
    app, _, _ = await online_with(
        setup_dispatch, said("noted"), said("What time?"), chat_id=OWNER, jev=GatedIntentJev(),
    )
    real_complete = app.client.complete

    async def release_after_first(*args, **kwargs):
        result = await real_complete(*args, **kwargs)
        release.set()
        return result

    monkeypatch.setattr(app.client, "complete", release_after_first)
    await deliver(app, 5, chat_id=OWNER, sender=OWNER, text="ping me to stretch")
    assert len(turn_requests(app)) == 2
    assert "call remind" in turn_requests(app)[1]["messages"][-1]["content"]

    # 2. Tool round never waits for Jev; final answer does.
    release.clear()
    tool_round_saw_released = []
    app2, _, _ = await online_with(
        setup_dispatch,
        json.dumps({"tool_calls": [tool_call("search", {"query": "x"})]}),
        said("noted"),
        said("What time?"),
        chat_id=OWNER,
        jev=GatedIntentJev(),
    )
    app2.script.contents[:] = [said("noted"), said("What time?")]
    complete2 = app2.client.complete
    step = 0

    async def scripted_with_tool(*args, **kwargs):
        nonlocal step
        step += 1
        if step == 1:
            return {"role": "assistant", "content": None, "tool_calls": [tool_call("search", {"query": "x"})]}
        if step == 2:
            tool_round_saw_released.append(release.is_set())
            release.set()
        return await complete2(*args, **kwargs)

    monkeypatch.setattr(app2.client, "complete", scripted_with_tool)
    await deliver(app2, 6, chat_id=OWNER, sender=OWNER, text="ping me to stretch")
    assert tool_round_saw_released == [False]  # tool round ran before Jev finished
    assert step == 3
    assert "call remind" in turn_requests(app2)[-1]["messages"][-1]["content"]
    assert [call[2] for call in app2.bot.of("send")] == ["What time?"]


async def test_15_supersede_cancels_first_jev_and_asks_again(setup_dispatch, monkeypatch):
    first_entered, first_jev_cancelled = asyncio.Event(), asyncio.Event()
    jev_blocked = asyncio.Event()

    class SupersedeJev(FakeJev):
        def __init__(self):
            super().__init__(done=1)
            self.intent_call_n = 0

        async def decide(self, state, questions):
            if "reminder" in questions:
                self.calls.append((state, questions))
                self.intent_call_n += 1
                if self.intent_call_n == 1:
                    try:
                        await jev_blocked.wait()
                    except asyncio.CancelledError:
                        first_jev_cancelled.set()
                        raise
                return _intent_answers(reminder="one")
            return await super().decide(state, questions)

    jev = SupersedeJev()
    app, dispatch, _ = await online_with(setup_dispatch, said("hey"), said("hey"), chat_id=OWNER, jev=jev)
    real_complete = app.client.complete

    async def slow_first(*args, **kwargs):
        if not first_entered.is_set():
            first_entered.set()
            await asyncio.Future()
        return await real_complete(*args, **kwargs)

    monkeypatch.setattr(app.client, "complete", slow_first)
    await handle_message(app, tg(chat_id=OWNER, sender=OWNER, msg_id=1, text="first line"))
    await asyncio.wait_for(first_entered.wait(), timeout=2)
    await handle_message(app, tg(chat_id=OWNER, sender=OWNER, msg_id=2, text="and remind me at 9"))
    await asyncio.wait_for(drain_dispatch(dispatch), timeout=2)

    assert first_jev_cancelled.is_set()
    intent_calls = _intent_calls(jev)
    assert len(intent_calls) == 2
    assert "first line" in intent_calls[1][0] and "and remind me at 9" in intent_calls[1][0]


async def test_15b_model_retry_reuses_settled_verdict(make_app):
    from dom.telegram.handlers import handle_callback
    from test_escalation import answer as escalation_answer, price_list, tap_for, wire

    retry_app = make_app()
    retry_jev = FakeJev(done=1, intent=_intent_answers(reminder="one"))
    retry_app.dispatch = Dispatcher(retry_app, retry_app.dispatch.presence, retry_jev, no_sleep, retry_app.dispatch.now)
    await retry_app.store.set_chat_auth_status(OWNER, "approved")
    await retry_app.dispatch.presence.go_online(OWNER, parse_habits(""))
    cloud_calls = []

    async def respond(request):
        if request.method == "GET":
            return price_list(request)
        body = json.loads(request.content)
        if body["model"] == "local":
            return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": "not json"}}]})
        cloud_calls.append(body)
        if len(cloud_calls) == 1:
            return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": said("noted")}}]})
        return escalation_answer()

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        wire(retry_app, http, explicit=True)
        await handle_message(retry_app, tg(chat_id=OWNER, sender=OWNER, msg_id=1, text="ping me to stretch"))
        await drain_dispatch(retry_app.dispatch)
        assert len(_intent_calls(retry_jev)) == 1

        [(kind, chat_id, text, options)] = [
            call for call in retry_app.bot.of("send", OWNER) if "Retry on cloud?" in call[2]
        ]
        card_id = retry_app.bot._next_id
        button = options["reply_markup"].inline_keyboard[0][0]
        await handle_callback(retry_app, tap_for(button, msg_id=card_id))
        await drain_dispatch(retry_app.dispatch)

    assert len(_intent_calls(retry_jev)) == 1  # reused, not asked again
    assert len(cloud_calls) == 2
    assert "call remind" in cloud_calls[1]["messages"][-1]["content"]


@pytest.mark.parametrize("authored", [True, False])
async def test_17_owner_decision_2_earlier_authored_message_with_jev_requires_remind(setup_dispatch, authored):
    class StateCheckingJev(FakeJev):
        async def decide(self, state, questions):
            if "reminder" in questions:
                self.calls.append((state, questions))
                asked = "remind me to stretch at 9pm" in state
                return _intent_answers(reminder="one" if asked else "no")
            return await super().decide(state, questions)

    jev = StateCheckingJev(done=1)
    app, _, _ = await online_with(
        setup_dispatch, said("9pm stretch, noted"), said("What day?"), chat_id=OWNER, jev=jev,
    )
    await app.store.record_new_message(StoredMessage(
        chat_id=str(OWNER), msg_id=4, sender_user_id=OWNER, authored=authored,
        visibility_scope=app.store.visibility_for(OWNER), text="remind me to stretch at 9pm", created_at=NOW.isoformat(),
    ))
    await deliver(app, 5, chat_id=OWNER, sender=OWNER, text="thanks!")

    requests = turn_requests(app)
    if authored:
        assert len(requests) == 2
        assert "call remind" in requests[1]["messages"][-1]["content"]
    else:
        assert len(requests) == 1
    assert [call[2] for call in app.bot.of("send")] == (["What day?"] if authored else ["9pm stretch, noted"])



# ---- room style: Jev's state line and the over-share rule (room style §4.2, §4.3) -----------------------------------

async def chatty_group(setup_dispatch, jev, *replies):
    """A group where Dom sent four of the last hour's six messages: well over a fair share among two people."""
    app, dispatch, clock = await online_with(setup_dispatch, *replies, jev=jev)
    for n, (dom, minutes) in enumerate([(False, 40), (True, 39), (True, 30), (True, 20), (True, 10)], start=100):
        await app.store.record_new_message(StoredMessage(
            chat_id=str(GROUP), msg_id=n, text="sure thing" if dom else "anyone up", role="assistant" if dom else "user",
            is_bot=dom, sender_user_id=None if dom else 333, visibility_scope=f"chat:{GROUP}",
            created_at=(clock() - timedelta(minutes=minutes)).isoformat(),
        ))
        await app.store.mark_chat_read(GROUP, n)
    return app, dispatch


async def test_jev_sees_how_much_of_the_group_dom_is_talking(setup_dispatch):
    jev = FakeJev("ignore", confidence=0.9)
    app, _ = await chatty_group(setup_dispatch, jev)
    await deliver(app, 200)
    state = jev.calls[-1][0]
    assert "This group: Dom sent 4 of the last 6 messages here; about 2 people are talking" in state


async def test_jev_sees_no_group_line_in_a_dm(setup_dispatch):
    jev = FakeJev("ignore", confidence=0.9)
    app, _, _ = await online_with(setup_dispatch, jev=jev, chat_id=FRIEND)
    await deliver(app, 1, chat_id=FRIEND, sender=FRIEND)
    assert "This group:" not in jev.calls[-1][0]


async def test_over_his_share_a_middling_reply_verdict_becomes_a_reaction(setup_dispatch):
    app, _ = await chatty_group(setup_dispatch, FakeJev("reply", confidence=0.7), "should not be sent")
    await deliver(app, 200)
    assert not turn_requests(app)
    (_, chat_id, msg_id, reaction), = app.bot.of("react")
    assert (chat_id, msg_id, reaction[0].emoji) == (GROUP, 200, "👍")


async def test_over_his_share_a_sure_reply_still_goes_through(setup_dispatch):
    app, _ = await chatty_group(setup_dispatch, FakeJev("reply", confidence=0.9), "yeah")
    await deliver(app, 200)
    assert "this room: " in json.dumps(turn_requests(app)[0])


async def test_over_his_share_he_still_answers_when_addressed(setup_dispatch):
    app, _ = await chatty_group(setup_dispatch, FakeJev("reply", confidence=0.5), "yeah")
    await deliver(app, 200, text="@dombot you there?")
    assert turn_requests(app) and not app.bot.of("react")


async def test_the_owners_quiet_directive_still_wins_over_the_share_rule(setup_dispatch, monkeypatch):
    app, _ = await chatty_group(setup_dispatch, FakeJev("reply", confidence=0.7), "should not be sent")

    async def directive(chat_id, kind):
        return "quiet" if kind == "pace" else None

    monkeypatch.setattr(app.active_context, "directive", directive)
    await deliver(app, 200)
    assert not turn_requests(app) and not app.bot.of("react")  # skipped outright, not even a reaction


async def test_over_his_share_a_confident_ignore_stays_silent(setup_dispatch):
    app, _ = await chatty_group(setup_dispatch, FakeJev("ignore", confidence=0.95), "should not be sent")
    await deliver(app, 200)
    assert not turn_requests(app) and not app.bot.of("react")


async def test_over_his_share_a_mention_earlier_in_the_burst_still_counts(setup_dispatch):
    app, dispatch = await chatty_group(setup_dispatch, FakeJev("reply", confidence=0.5), "yeah")
    await handle_message(app, tg(msg_id=200, text="@dombot can you check the venue"))
    await handle_message(app, tg(msg_id=201, text="and the time"))
    await drain_dispatch(dispatch)
    assert turn_requests(app) and not app.bot.of("react")


async def test_a_reply_recorded_before_a_crash_is_not_sent_again_after_restart(setup_dispatch, monkeypatch):
    """EA3: the delivered reply and the answered-through marker are one transaction, so a crash after the reply is
    stored can't leave its request unread for the next tick to answer again."""
    app, dispatch, clock = await setup_dispatch()
    await dispatch.presence.go_online(GROUP, parse_habits(""))

    async def crash(*args, **kwargs):
        raise RuntimeError("process died before mark_chat_read")

    monkeypatch.setattr(app.store, "mark_chat_read", crash)
    await deliver(app, chat_id=GROUP, text="did you see this?")
    assert len(app.bot.of("send", GROUP)) == 1
    assert any(row.role == "assistant" for row in await app.store.get_recent_chat_window(GROUP))
    monkeypatch.undo()

    restarted = Dispatcher(app, Presence(app.store, dispatch.presence.tz, FixedRandom(), clock), None, no_sleep, clock)
    app.dispatch = restarted
    clock.advance(minutes=5)
    await restarted.tick()
    await drain_dispatch(restarted)
    assert (await app.store.get_unread(GROUP))[0] == 0
    assert len(app.bot.of("send", GROUP)) == 1
    await restarted.close()


# --- an offline window that has already ended wakes at once -------------------------------------------------------

async def offline_group(setup_dispatch, jev, *, later_minutes=0, habits="", at=None):
    """A group Dom went offline in `later_minutes` ago (the window drawn is 52 minutes)."""
    app, dispatch, clock = await setup_dispatch(jev)
    if habits:
        (app.home.root / "memory").mkdir(exist_ok=True)
        (app.home.root / "memory" / "HABITS.md").write_text(habits)
    if at is not None:
        clock.at = at
    await go_offline(dispatch, GROUP, habits)
    clock.advance(minutes=later_minutes)
    return app, dispatch


@pytest.mark.parametrize("jev", [FakeJev(kapoh=0), None])
async def test_a_group_message_after_the_offline_window_ended_is_answered_at_once(setup_dispatch, jev):
    app, dispatch = await offline_group(setup_dispatch, jev, later_minutes=60)
    await deliver(app)
    assert len(turn_requests(app)) == 1
    assert (await dispatch.presence.state(GROUP, parse_habits("")))[0] == "online"


async def test_a_group_message_with_no_offline_window_stored_is_answered_at_once(setup_dispatch):
    app, dispatch, _ = await setup_dispatch(FakeJev(kapoh=0))
    assert (await app.store.get_presence(GROUP))["offline_until"] is None
    await deliver(app)
    assert len(turn_requests(app)) == 1


@pytest.mark.parametrize(("score", "wakes"), [(0, False), (2.0, True)])
async def test_a_running_offline_window_keeps_the_kapoh_rule(setup_dispatch, score, wakes):
    app, dispatch = await offline_group(setup_dispatch, FakeJev(kapoh=score), later_minutes=10)
    await deliver(app)
    assert len(turn_requests(app)) == int(wakes)


async def test_an_ended_offline_window_never_cuts_sleep_short(setup_dispatch):
    night = datetime(2026, 1, 1, 12, tzinfo=timezone.utc)
    app, dispatch = await offline_group(setup_dispatch, FakeJev(kapoh=3), at=night)
    habits = parse_habits("")
    asleep_at = datetime.combine(night.date(), habits.sleep_start, dispatch.presence.tz) + timedelta(hours=2)
    dispatch.presence.now.at = asleep_at.astimezone(timezone.utc)
    await deliver(app)
    assert turn_requests(app) == [] and (await dispatch.presence.state(GROUP, habits))[0] == "asleep"


@pytest.mark.parametrize(("later", "wakes"), [(30, False), (70, True)])  # 00:20 and 01:00; the window ends at 00:42
async def test_an_offline_window_over_midnight(setup_dispatch, later, wakes):
    habits = "sleep: 03:00-09:00"
    app, dispatch, clock = await setup_dispatch(FakeJev(kapoh=0))
    clock.at = datetime.combine(clock.at.date(), time(23, 50), dispatch.presence.tz).astimezone(timezone.utc)
    (app.home.root / "memory").mkdir(exist_ok=True)
    (app.home.root / "memory" / "HABITS.md").write_text(habits)
    until = await go_offline(dispatch, GROUP, habits)
    assert until.astimezone(dispatch.presence.tz).date() > clock.at.astimezone(dispatch.presence.tz).date()
    clock.advance(minutes=later)
    await deliver(app)
    assert len(turn_requests(app)) == int(wakes)
