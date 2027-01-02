"""The first beat (dom.first_beat): a reaction or a tiny line within about two seconds of a message whose answer is slow."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from dom import first_beat
from aiogram.exceptions import TelegramRetryAfter
from aiogram.methods import GetChat

from dom.config import DispatchConfig, ModelEndpoint
from dom.dispatch import Dispatcher
from dom.llm import ChatClient
from dom.presence import Presence
from dom.telegram.handlers import handle_message
from dom.triage import Triage
from tghelpers import FRIEND, GROUP, OWNER, Clock, FixedRandom, drain_dispatch, no_sleep, tg

NOW = datetime(2026, 1, 1, 12, tzinfo=timezone.utc)


def verdict(**kw) -> Triage:
    base = dict(action="reply", emoji="🤔", kapoh=None, confident=True, confidence=0.9, effort="light", effort_confidence=0.9)
    return Triage(**{**base, **kw})


def choose(v: Triage, *, rolls=(0.0,), **kw):
    args = dict(scope="owner_dm", reactions=True, rng=Rolls(*rolls), last=None, now=NOW) | kw
    return first_beat.choose(v, **args)


# --- the rules ---------------------------------------------------------------------------------------------------------


def test_a_slow_owner_message_gets_a_beat():
    assert choose(verdict())
    assert not choose(verdict(emoji=None))  # nothing to react with
    assert not choose(verdict(), reactions=False)  # Telegram refuses reactions here


@pytest.mark.parametrize("fast", [
    verdict(effort="off", effort_confidence=0.95),  # small talk: the answer is quick
    verdict(action="react"), verdict(action="ignore"),  # no answer is coming
])
def test_no_beat_when_the_answer_is_quick_or_none_is_coming(fast):
    assert not choose(fast)


def test_small_talk_that_needs_a_skill_or_is_long_is_not_quick():
    assert choose(verdict(effort="off", effort_confidence=0.95, skill="plan"))
    assert choose(verdict(effort="off", effort_confidence=0.95, likely_long=True))


def test_an_unsure_reply_verdict_still_means_an_answer_in_the_owner_dm():
    assert choose(verdict(confident=False, confidence=0.2))


def test_the_dice_are_kinder_to_a_plain_slow_turn_than_a_heavy_one():
    plain, deep = verdict(), verdict(effort="deep")
    assert not choose(plain, rolls=(0.6,)) and choose(deep, rolls=(0.6,))
    assert not choose(deep, rolls=(0.95,))


def test_a_chat_gets_no_second_beat_within_the_gap():
    assert not choose(verdict(), last=NOW - first_beat.GAP + timedelta(seconds=1))
    assert choose(verdict(), last=NOW - first_beat.GAP)


def test_only_a_dm_gets_a_beat():
    for scope in ("group", "topic", ""):
        assert not choose(verdict(), scope=scope)  # a group's reply is screened first: no public reaction before it
    assert choose(verdict(), scope="friend_dm")


# --- in a chat ---------------------------------------------------------------------------------------------------------


class Rolls(FixedRandom):
    def __init__(self, *rolls):
        super().__init__()
        self.rolls = list(rolls)

    def random(self):
        return self.rolls.pop(0) if self.rolls else 0.99


class Jev:
    def __init__(self, effort="light", action="reply", emoji="🔥", done="no", during=None):
        self.effort, self.action, self.emoji, self.done, self.during = effort, action, emoji, done, during
        self.calls = []

    async def decide(self, state, questions):
        self.calls.append(questions)
        if self.during is not None and "action" in questions:
            await self.during()
        if "reminder" in questions:
            return dict.fromkeys(questions)
        return {
            "action": {"type": "choice", "choice": self.action, "confidence": 1},
            "emoji": {"type": "choice", "choice": self.emoji},
            "done": {"type": "choice", "choice": self.done, "confidence": 1},
            "effort": {"type": "choice", "choice": self.effort, "confidence": 0.95,
                       "probabilities": {self.effort: 0.95}},
        }


@pytest.fixture
def chat(make_app):
    async def setup(*, beat=True, rolls=(0.0,), jev=None, contents=(), chat_id=OWNER, online=True):
        app = make_app(contents=contents)
        app.config = app.config.model_copy(update={"dispatch": DispatchConfig(first_beat=beat)})
        endpoint = ModelEndpoint(base_url="https://llm.test/v1", model="m", api_key_env=None, input=("text",))
        app.client = ChatClient(endpoint, None, httpx.AsyncClient(transport=httpx.MockTransport(app.script)), sleep=no_sleep)
        clock = Clock()
        presence = Presence(app.store, app.dispatch.presence.tz, Rolls(*rolls), clock)
        jev = jev or Jev()
        app.dispatch = Dispatcher(app, presence, jev, no_sleep, clock)
        await app.store.set_chat_auth_status(chat_id, "approved")
        if online:
            await app.dispatch.presence.wake(chat_id, app.dispatch._habits())  # online, so the message is judged at once
        return app, jev

    return setup


async def send(app, text="how do i set up a cron job that runs every monday", chat_id=OWNER, **kw):
    await handle_message(app, tg(chat_id=chat_id, sender=OWNER if chat_id == OWNER else FRIEND, text=text, msg_id=7, **kw))
    await drain_dispatch(app.dispatch)


def reactions(app):
    return [call[3][0].emoji for call in app.bot.of("react")]


async def test_a_slow_owner_message_is_reacted_to_before_the_reply(chat):
    app, _ = await chat()
    await send(app)
    (_, chat_id, msg_id, reaction), = app.bot.of("react")
    assert (chat_id, msg_id, reaction[0].emoji) == (OWNER, 7, "🔥")
    order = [call[0] for call in app.bot.calls if call[0] in ("react", "send")]
    assert order == ["react", "send"]  # the reaction first, then the real reply
    assert len(app.script.requests) == 1  # a reaction costs no model call


async def test_it_can_be_switched_off(chat):
    app, _ = await chat(beat=False)
    await send(app)
    assert not app.bot.of("react") and len(app.bot.of("send")) == 1


async def test_small_talk_gets_none(chat):
    app, _ = await chat(jev=Jev(effort="off"))
    await send(app, "lol ok")
    assert not app.bot.of("react")


async def test_a_second_message_inside_the_gap_gets_none(chat):
    app, _ = await chat()
    await send(app)
    await handle_message(app, tg(chat_id=OWNER, sender=OWNER, text="and what about tuesdays", msg_id=8))
    await drain_dispatch(app.dispatch)
    assert len(app.bot.of("react")) == 1


async def test_a_group_never_gets_a_beat_even_for_a_message_to_him(chat):
    app, _ = await chat(chat_id=GROUP)
    await send(app, "@dombot what's a good name for a cat", chat_id=GROUP)
    assert not app.bot.of("react")  # its reply is screened for leaks first: nothing public goes out before that
    assert [call[2] for call in app.bot.of("send")] == ["hey"]


async def test_an_approved_friends_dm_gets_a_reaction(chat):
    app, _ = await chat(chat_id=FRIEND)
    await send(app, chat_id=FRIEND)
    (_, chat_id, msg_id, reaction), = app.bot.of("react")
    assert (chat_id, msg_id, reaction[0].emoji) == (FRIEND, 7, "🔥")
    assert [call[2] for call in app.bot.of("send")] == ["hey"]


async def test_an_offline_dom_in_the_owner_dm_gets_the_beat_too_and_is_judged_in_the_one_call(chat):
    app, jev = await chat(online=False)
    assert (await app.dispatch.presence.state(OWNER, app.dispatch._habits()))[0] == "offline"
    await send(app)
    assert [list(q)[:2] for q in jev.calls if "action" in q] == [["action", "emoji"]]  # no urgency question: that call
    assert not [q for q in jev.calls if "urgency" in q]
    assert len(app.bot.of("react")) == 1
    assert len(app.bot.of("send")) == 1  # woken by the message, he answers
    assert (await app.dispatch.presence.state(OWNER, app.dispatch._habits()))[0] == "online"


async def test_an_offline_dom_never_stays_quiet_on_a_react_verdict_in_the_owner_dm(chat):
    app, _ = await chat(online=False, jev=Jev(action="react"))
    await send(app, "ok thanks")
    assert len(app.bot.of("send")) == 1 and not app.bot.of("react")  # as before, the wake answers; no beat, no reaction


@pytest.mark.parametrize(("online", "before", "after"), [
    (True, [True], [True]),  # Jev's "done" ends the wait at once
    (False, [], [False]),  # the wait runs out first, so a burst of messages is still one turn
])
async def test_an_offline_owner_dm_keeps_its_whole_wait_and_an_online_one_still_ends_it_early(chat, online, before, after):
    app, _ = await chat(online=online, jev=Jev(done="yes"))
    wait, judged, early = asyncio.Event(), asyncio.Event(), []
    decide, judge = app.dispatch._decide, app.dispatch._triage_arrival

    async def hold(seconds):  # the debounce, which only the test lets go
        await wait.wait()

    async def watch(chat_id, **kw):
        early.append(kw.get("early", False))
        await decide(chat_id, **kw)

    async def judging(arrival):
        try:
            await judge(arrival)
        finally:
            judged.set()

    app.dispatch.sleep, app.dispatch._decide, app.dispatch._triage_arrival = hold, watch, judging
    await handle_message(app, tg(chat_id=OWNER, sender=OWNER, text="how do i set up a cron job", msg_id=7))
    await judged.wait()  # Jev has answered "done", and what that starts has started
    assert early == before
    wait.set()
    await drain_dispatch(app.dispatch)
    assert early == after


# --- the review's findings ---------------------------------------------------------------------------------------------


async def test_a_reaction_is_not_sent_once_approval_was_revoked_during_jevs_call(chat):
    async def revoke():
        await app.store.set_chat_auth_status(FRIEND, "blocked")

    app, _ = await chat(chat_id=FRIEND, jev=Jev(during=revoke))
    await send(app, chat_id=FRIEND)
    assert not app.bot.of("react") and not app.bot.of("send")


async def test_a_reaction_is_dropped_when_dom_falls_asleep_before_it_goes(chat):
    async def sleep():
        await app.dispatch.presence.sleep(OWNER, app.dispatch._habits())

    app, _ = await chat(jev=Jev(during=sleep))
    await send(app)
    assert not app.bot.of("react")


async def test_a_reaction_is_dropped_when_a_newer_message_came(chat):
    async def newer():
        app.dispatch._latest[OWNER] = tg(chat_id=OWNER, sender=OWNER, text="never mind", msg_id=8)  # the one now newest

    app, _ = await chat(jev=Jev(during=newer))
    await send(app)
    assert not app.bot.of("react")


async def test_a_beat_is_dropped_once_the_arrival_is_dropped(chat):
    app, _ = await chat()
    seen = []
    original = app.dispatch._first_beat

    async def watch(arr, *args):
        seen.append(arr)
        arr.close_beat()  # the arrival was dropped (migrated, unanswered) before the beat could send
        await original(arr, *args)

    app.dispatch._first_beat = watch
    await send(app)
    assert seen and seen[0].beat_closed and not app.bot.of("react")
    assert OWNER not in app.dispatch._last_beat


async def test_a_flood_waited_reaction_is_dropped_not_retried(chat):
    app, _ = await chat()
    attempts = []

    async def flooded(chat_id, message_id, reaction=None, **kw):
        attempts.append(message_id)
        raise TelegramRetryAfter(method=GetChat(chat_id=1), message="Too Many Requests", retry_after=1)

    app.bot.set_message_reaction = flooded
    await send(app)
    assert attempts == [7]  # one attempt: a retry could land after the reply, or after approval was revoked
    assert [call[2] for call in app.bot.of("send")] == ["hey"] and OWNER not in app.dispatch._last_beat


async def test_the_reply_waits_at_most_a_moment_for_a_slow_reaction_and_it_never_lands_after(chat, monkeypatch):
    monkeypatch.setattr(first_beat, "SETTLE", 0.05)
    app, _ = await chat()

    async def stuck(chat_id, message_id, reaction=None, **kw):
        await asyncio.sleep(3600)  # a slow API

    app.bot.set_message_reaction = stuck
    await send(app)
    assert [call[2] for call in app.bot.of("send")] == ["hey"] and not app.bot.of("react")
    assert OWNER not in app.dispatch._last_beat  # not known to have landed, so it gave its slot back


async def test_a_reaction_that_runs_past_its_deadline_is_dropped(chat, monkeypatch):
    monkeypatch.setattr(first_beat, "DEADLINE", 0.05)
    app, _ = await chat()

    async def stuck(chat_id, message_id, reaction=None, **kw):
        await asyncio.sleep(3600)

    app.bot.set_message_reaction = stuck
    await send(app)
    assert not app.bot.of("react") and OWNER not in app.dispatch._last_beat


async def test_the_gap_runs_from_the_delivery_and_a_beat_in_flight_holds_the_slot(chat):
    app, _ = await chat()
    slots = []
    landed = app.bot.set_message_reaction

    async def slow(chat_id, message_id, reaction=None, **kw):
        slots.append(app.dispatch._last_beat.get(OWNER))  # reserved while it is on its way
        app.dispatch.now = lambda: NOW + timedelta(seconds=2)
        await landed(chat_id, message_id, reaction, **kw)

    app.bot.set_message_reaction = slow
    app.dispatch.now = lambda: NOW
    await send(app)
    assert slots == [NOW] and app.dispatch._last_beat[OWNER] == NOW + timedelta(seconds=2)  # from the delivery


async def test_a_beat_telegram_took_keeps_its_slot_whatever_happens_after(chat):
    app, _ = await chat()
    original = app.dispatch._first_beat

    async def then_fail(arrival, emoji, earlier):
        arrival.trace = None  # the work after Telegram's answer breaks
        await original(arrival, emoji, earlier)

    app.dispatch._first_beat = then_fail
    await send(app)
    assert len(app.bot.of("react")) == 1 and OWNER in app.dispatch._last_beat


async def test_one_reaction_per_message_the_beats_stands_and_the_replys_is_dropped(chat):
    reply = json.dumps({"bubbles": [{"text": "so here is the answer"}], "react": "👍"})
    app, _ = await chat(contents=[reply])
    await send(app)
    assert reactions(app) == ["🔥"] and [call[2] for call in app.bot.of("send")] == ["so here is the answer"]


async def test_a_reply_that_only_reacts_does_not_turn_the_beat_into_a_seen_eyes(chat):
    app, _ = await chat(contents=[json.dumps({"react": "👍"})])
    await send(app)
    assert reactions(app) == ["🔥"]  # the 👍 is dropped, and the quiet turn's 👀 would have overwritten the beat


async def test_a_reply_without_a_beat_reaction_keeps_its_own(chat):
    reply = json.dumps({"bubbles": [{"text": "so here is the answer"}], "react": "👍"})
    app, _ = await chat(beat=False, contents=[reply])
    await send(app)
    assert reactions(app) == ["👍"]


async def test_the_beat_is_settled_before_the_reply_is_screened(chat):
    app, _ = await chat()
    order = []
    settle, screen = app.dispatch._settle_beat, app.dispatch._hold_for_leak_check

    async def settled(arrival):
        order.append("settle")
        await settle(arrival)

    async def screened(*args, **kw):
        order.append("screen")
        return await screen(*args, **kw)

    app.dispatch._settle_beat, app.dispatch._hold_for_leak_check = settled, screened
    await send(app)
    assert order[:2] == ["settle", "screen"]  # what the reply may know is judged after the wait, not before it


async def test_first_beat_sets_first_useful_response_before_text(chat, monkeypatch):
    from dom import turn_log
    from dom.tools import _turn_timing_summary

    app, _ = await chat()
    elapsed = 0
    monkeypatch.setattr(turn_log, "monotonic", lambda: elapsed)
    original = app.bot.send_message

    async def send_later(*args, **kwargs):
        nonlocal elapsed
        elapsed += 1
        return await original(*args, **kwargs)

    monkeypatch.setattr(app.bot, "send_message", send_later)
    await send(app)
    assert reactions(app) == ["🔥"] and elapsed == 1
    timing = _turn_timing_summary((await app.store.recent_turns())[0])["phase_timings"]
    assert timing["first_useful_response_ms"] == timing["total_ms"] - 1000
