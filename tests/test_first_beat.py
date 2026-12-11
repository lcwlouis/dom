"""The first beat (dom.first_beat): a reaction or a tiny line within about two seconds of a message whose answer is slow."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from dom import first_beat
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import SendMessage

from dom.adapters import ListedModel
from dom.config import DispatchConfig, ModelEndpoint
from dom.dispatch import Dispatcher
from dom.llm import ChatClient
from dom.presence import Presence
from dom.telegram.handlers import handle_message
from dom.triage import Triage
from tghelpers import FRIEND, GROUP, OWNER, Clock, FixedRandom, ModelScript, drain_dispatch, no_sleep, tg

NOW = datetime(2026, 1, 1, 12, tzinfo=timezone.utc)


def verdict(**kw) -> Triage:
    base = dict(action="reply", emoji="🤔", kapoh=None, confident=True, confidence=0.9, effort="light", effort_confidence=0.9)
    return Triage(**{**base, **kw})


def choose(v: Triage, *, rolls=(0.0, 0.0), **kw):
    rolls = iter(rolls)

    class Rng:
        def random(self):
            return next(rolls)

    args = dict(
        scope="owner_dm", reactions=True, line_possible=True, rng=Rng(), last=None, now=NOW,
    ) | kw
    return first_beat.choose(v, **args)


# --- the rules ---------------------------------------------------------------------------------------------------------


def test_a_slow_owner_message_gets_a_reaction_or_a_line():
    assert choose(verdict(), rolls=(0.0, 0.9)) == "reaction"  # 0.9 is past LINE_CHANCE
    assert choose(verdict(), rolls=(0.0, 0.1)) == "line"
    assert choose(verdict(), line_possible=False) == "reaction"
    assert choose(verdict(emoji=None)) == "line"
    assert choose(verdict(emoji=None), line_possible=False) is None
    assert choose(verdict(), reactions=False) == "line"


@pytest.mark.parametrize("fast", [
    verdict(effort="off", effort_confidence=0.95),  # small talk: the answer is quick
    verdict(action="react"), verdict(action="ignore"),  # no answer is coming
])
def test_no_beat_when_the_answer_is_quick_or_none_is_coming(fast):
    assert choose(fast) is None


def test_small_talk_that_needs_a_skill_or_is_long_is_not_quick():
    assert choose(verdict(effort="off", effort_confidence=0.95, skill="plan")) is not None
    assert choose(verdict(effort="off", effort_confidence=0.95, likely_long=True)) is not None


def test_an_unsure_reply_verdict_still_means_an_answer_in_the_owner_dm():
    assert choose(verdict(confident=False, confidence=0.2)) is not None


def test_the_dice_are_kinder_to_a_plain_slow_turn_than_a_heavy_one():
    plain, deep = verdict(), verdict(effort="deep")
    assert choose(plain, rolls=(0.6, 0.9)) is None and choose(deep, rolls=(0.6, 0.9)) == "reaction"
    assert choose(deep, rolls=(0.95, 0.9)) is None


def test_a_chat_gets_no_second_beat_within_the_gap():
    assert choose(verdict(), last=NOW - first_beat.GAP + timedelta(seconds=1)) is None
    assert choose(verdict(), last=NOW - first_beat.GAP) is not None


def test_only_a_dm_gets_a_beat_and_a_friend_never_a_line():
    for scope in ("group", "topic", ""):
        assert choose(verdict(), scope=scope) is None  # a group's reply is screened first: no public reaction before it
    assert choose(verdict(), scope="friend_dm", rolls=(0.0, 0.0)) == "reaction"  # the dice would pick a line
    assert choose(verdict(emoji=None), scope="friend_dm") is None


# --- what a line may say -----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("line", ["hmm", "wait lemme think", "LMAO ok", "ooh...", "hold on", "hmm?", "\"hmm\"", " haha "])
def test_a_holding_phrase_passes(line):
    assert first_beat.clean(line) == line.strip().strip('"').lower()


@pytest.mark.parametrize("line", [
    "-", "", None, "sure, checking now", "let me check", "i'll remind you", "yes", "no", "it's 5pm", "wait 5 sec",
    "hmm\nok", "wait lemme think about it for a bit", "ok 👍", "see https://example.com", "hold on, sending it",
    "ok", "ok, give me one", "ok give me one", "hmm 5", "hmm  ok", "hmm\u2028ok", "hmm\u00a0ok", "hmm\tok", "hmm !",
    "hmm!!!!", "hmm.....", "hmm, ok", "lmao classic cat", "wait lemme think\u2028",
])
def test_anything_that_could_answer_state_or_promise_is_dropped(line):
    assert first_beat.clean(line) is None


def test_the_reply_is_not_told_to_say_it_again_and_a_repeat_is_spotted():
    assert "hmm" in first_beat.note("hmm") and "do not say it again" in first_beat.note("hmm")
    assert first_beat.same("hmm", "Hmm...") and first_beat.same("wait lemme think", "wait lemme think!")
    assert not first_beat.same("hmm", "hmm so the answer") and not first_beat.same("hmm", "hmm 5")
    assert not first_beat.same("hmm", "5") and not first_beat.same("hmm", "hmm ok") and not first_beat.same("hmm", "")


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
    async def setup(
        *, beat=True, rolls=(0.0, 0.9), jev=None, contents=(), host="https://llm.test/v1", chat_id=OWNER, online=True,
        effort="auto", efforts=("none", "low", "high"),
    ):
        app = make_app(contents=contents)
        config = app.config.model_copy(update={"dispatch": DispatchConfig(first_beat=beat)})
        endpoint = ModelEndpoint(base_url=host, model="m", api_key_env=None, input=("text",), reasoning_effort=effort)
        app.config = config
        app.client = ChatClient(endpoint, None, httpx.AsyncClient(transport=httpx.MockTransport(app.script)), sleep=no_sleep)
        if efforts:  # what the server lists: it reasons, and takes "none"
            app.client.listed = ListedModel("m", "m", True, efforts, mandatory=False)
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


async def test_an_approved_friends_dm_gets_a_reaction_and_never_a_line(chat):
    app, _ = await chat(chat_id=FRIEND, rolls=(0.0, 0.1), host="http://192.0.2.10:8080/v1")
    await send(app, chat_id=FRIEND)
    (_, chat_id, msg_id, reaction), = app.bot.of("react")
    assert (chat_id, msg_id, reaction[0].emoji) == (FRIEND, 7, "🔥")
    assert [call[2] for call in app.bot.of("send")] == ["hey"]


LOCAL = "http://192.0.2.10:8080/v1"
ANSWER = json.dumps({"bubbles": [{"text": "so here is the answer"}]})


async def test_a_line_is_sent_before_the_reply_and_the_reply_is_told(chat):
    app, _ = await chat(rolls=(0.0, 0.1), host=LOCAL, contents=["hmm", ANSWER])
    await send(app)
    assert [call[2] for call in app.bot.of("send")] == ["hmm", "so here is the answer"]
    beat, real = app.script.requests
    assert beat["max_tokens"] == first_beat.LINE_TOKENS and "tools" not in beat
    assert beat["messages"][-1] == {"role": "user", "content": "how do i set up a cron job that runs every monday"}
    assert first_beat.note("hmm") in real["messages"][-1]["content"]
    assert not app.bot.of("react")


async def test_a_line_the_reply_repeats_is_not_sent_twice(chat):
    reply = json.dumps({"bubbles": [{"text": "Hmm"}, {"text": "so here is the answer"}]})
    app, _ = await chat(rolls=(0.0, 0.1), host=LOCAL, contents=["hmm", reply])
    await send(app)
    assert [call[2] for call in app.bot.of("send")] == ["hmm", "so here is the answer"]


@pytest.mark.parametrize("answer", ["sure, checking now", "-", "wait 5 sec"])
async def test_a_line_that_is_not_filler_becomes_the_reaction(chat, answer):
    app, _ = await chat(rolls=(0.0, 0.1), host=LOCAL, contents=[answer])
    await send(app)
    assert [call[2] for call in app.bot.of("send")] == ["hey"]
    assert len(app.bot.of("react")) == 1


async def test_a_home_model_that_is_down_costs_the_beat_nothing_but_the_line(chat):
    app, _ = await chat(rolls=(0.0, 0.1), host=LOCAL)

    def refuse(request):
        raise httpx.ConnectError("down")

    app.client.http = httpx.AsyncClient(transport=httpx.MockTransport(refuse))
    await send(app)
    assert len(app.bot.of("react")) == 1  # the emoji stands in; the real reply's own failure is another story


async def test_a_hosted_chat_model_never_writes_a_line(chat):
    app, _ = await chat(rolls=(0.0, 0.1), contents=[ANSWER])
    await send(app)
    assert [call[2] for call in app.bot.of("send")] == ["so here is the answer"] and len(app.script.requests) == 1
    assert len(app.bot.of("react")) == 1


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


# --- the review's findings ---------------------------------------------------------------------------------------------


def hook_model(app, before):
    """Run `before()` while the home model's answer is on its way, as a slow call would let the world move on."""
    async def handler(request):
        await before()
        return app.script(request)

    app.client.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def test_a_reaction_is_not_sent_once_approval_was_revoked_during_jevs_call(chat):
    async def revoke():
        await app.store.set_chat_auth_status(FRIEND, "blocked")

    app, _ = await chat(chat_id=FRIEND, jev=Jev(during=revoke))
    await send(app, chat_id=FRIEND)
    assert not app.bot.of("react") and not app.bot.of("send")


async def test_a_pending_line_and_its_reaction_are_dropped_when_dom_falls_asleep(chat):
    async def sleep():
        await app.dispatch.presence.sleep(OWNER, app.dispatch._habits())

    app, _ = await chat(rolls=(0.0, 0.1), host=LOCAL, contents=["hmm", ANSWER])
    hook_model(app, sleep)
    await send(app)
    assert not app.bot.of("react") and "hmm" not in [call[2] for call in app.bot.of("send")]


async def test_a_line_and_its_fallback_reaction_are_dropped_when_a_newer_message_came(chat):
    async def newer():
        app.dispatch._latest[OWNER] = tg(chat_id=OWNER, sender=OWNER, text="never mind", msg_id=8)  # the one now newest

    app, _ = await chat(rolls=(0.0, 0.1), host=LOCAL, contents=["hmm", ANSWER])
    hook_model(app, newer)
    await send(app)
    assert not app.bot.of("react") and "hmm" not in [call[2] for call in app.bot.of("send")]


async def test_a_beat_is_dropped_once_the_arrival_is_dropped(chat):
    app, _ = await chat()
    arrival = None
    original = app.dispatch._first_beat

    async def watch(arr, *args):
        nonlocal arrival
        arrival = arr
        arr.close_beat()  # the arrival was dropped (migrated, unanswered) before the beat could send
        await original(arr, *args)

    app.dispatch._first_beat = watch
    await send(app)
    assert arrival is not None and arrival.beat_closed and not app.bot.of("react")


async def test_a_repeat_of_the_beat_never_removes_part_of_the_answer(chat):
    reply = json.dumps({"bubbles": [{"text": "hmm 5 is the answer"}, {"text": "hmm 5"}]})
    app, _ = await chat(rolls=(0.0, 0.1), host=LOCAL, contents=["hmm", reply])
    await send(app)
    assert [call[2] for call in app.bot.of("send")] == ["hmm", "hmm 5 is the answer", "hmm 5"]


async def test_a_reply_that_is_only_the_beat_again_is_not_sent_a_second_time(chat):
    app, _ = await chat(rolls=(0.0, 0.1), host=LOCAL, contents=["hmm", json.dumps({"bubbles": [{"text": "hmm"}]})])
    await send(app)
    assert [call[2] for call in app.bot.of("send")] == ["hmm"]


async def test_a_reply_that_is_the_beat_again_with_a_reaction_still_reacts(chat):
    reply = json.dumps({"bubbles": [{"text": "Hmm!"}], "react": "👍"})
    app, _ = await chat(rolls=(0.0, 0.1), host=LOCAL, contents=["hmm", reply])
    await send(app)
    assert [call[2] for call in app.bot.of("send")] == ["hmm"] and len(app.bot.of("react")) == 1


async def test_a_line_with_more_than_a_holding_phrase_becomes_the_reaction(chat):
    app, _ = await chat(rolls=(0.0, 0.1), host=LOCAL, contents=["ok, give me one", ANSWER])
    await send(app)
    assert [call[2] for call in app.bot.of("send")] == ["so here is the answer"] and len(app.bot.of("react")) == 1


async def test_one_reaction_per_reply_the_beats_stands_and_the_replys_is_dropped(chat):
    reply = json.dumps({"bubbles": [{"text": "so here is the answer"}], "react": "👍"})
    app, _ = await chat(contents=[reply])
    await send(app)
    (_, _, _, reaction), = app.bot.of("react")
    assert reaction[0].emoji == "🔥" and [call[2] for call in app.bot.of("send")] == ["so here is the answer"]


async def test_a_reply_without_a_beat_reaction_keeps_its_own(chat):
    reply = json.dumps({"bubbles": [{"text": "so here is the answer"}], "react": "👍"})
    app, _ = await chat(beat=False, contents=[reply])
    await send(app)
    assert [call[3][0].emoji for call in app.bot.of("react")] == ["👍"]


async def test_a_slow_telegram_reaction_is_dropped_at_the_deadline_and_never_lands_after_the_reply(chat, monkeypatch):
    monkeypatch.setattr(first_beat, "DEADLINE", 0.05)
    app, _ = await chat()

    async def stuck(chat_id, message_id, reaction=None, **kw):
        await asyncio.sleep(3600)  # a flood wait, or a slow API

    app.bot.set_message_reaction = stuck
    await send(app)
    assert [call[2] for call in app.bot.of("send")] == ["hey"] and not app.bot.of("react")
    assert OWNER not in app.dispatch._last_beat  # it did not land, so it gave its slot back


async def test_the_gap_runs_from_the_delivery_and_a_beat_in_flight_holds_the_slot(chat):
    app, _ = await chat()
    clock = app.dispatch.now.__self__ if hasattr(app.dispatch.now, "__self__") else None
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


async def test_the_reply_is_not_told_of_a_line_telegram_refused(chat):
    app, _ = await chat(rolls=(0.0, 0.1), host=LOCAL, contents=["hmm", ANSWER])
    sent = app.bot.send_message

    async def refuse_the_line(chat_id, text, **kw):
        if text == "hmm":
            raise TelegramBadRequest(method=SendMessage(chat_id=1, text="x"), message="Bad Request: no")
        return await sent(chat_id, text, **kw)

    app.bot.send_message = refuse_the_line
    await send(app)
    real = app.script.requests[-1]
    assert first_beat.note("hmm") not in real["messages"][-1]["content"]
    assert [call[2] for call in app.bot.of("send")] == ["so here is the answer"]
    assert OWNER not in app.dispatch._last_beat


async def test_a_flood_waited_line_does_not_hold_the_reply(chat, monkeypatch):
    monkeypatch.setattr(first_beat, "DEADLINE", 0.05)
    app, _ = await chat(rolls=(0.0, 0.1), host=LOCAL, contents=["hmm", ANSWER])

    async def stuck(chat_id, text, **kw):
        if text == "hmm":
            await asyncio.sleep(3600)
        return await original(chat_id, text, **kw)

    original = app.bot.send_message
    app.bot.send_message = stuck
    await send(app)
    assert [call[2] for call in app.bot.of("send")] == ["so here is the answer"]


@pytest.mark.parametrize("kwargs", [
    {"effort": "high"},  # fixed: the beat would be sent at high
    {"efforts": ()},  # the server lists nothing: no way to tell it to stop thinking
    {"efforts": ("low", "high")},  # it reasons and cannot be turned off
])
async def test_a_route_that_cannot_turn_thinking_off_gets_reactions_only(chat, kwargs):
    app, _ = await chat(rolls=(0.0, 0.1), host=LOCAL, contents=[ANSWER], **kwargs)
    await send(app)
    assert len(app.script.requests) == 1 and len(app.bot.of("react")) == 1  # the one model call is the reply's own


async def test_the_line_goes_out_with_thinking_off(chat):
    app, _ = await chat(rolls=(0.0, 0.1), host=LOCAL, contents=["hmm", ANSWER])
    await send(app)
    assert app.script.requests[0]["reasoning_effort"] == "none"


@pytest.mark.parametrize(("online", "before", "after"), [
    (True, [True], [True]),  # Jev's "done" ends the wait at once
    (False, [], [False]),  # the wait runs out first, so a burst of messages is still one turn
])
async def test_an_offline_owner_dm_keeps_its_whole_wait_and_an_online_one_still_ends_it_early(chat, online, before, after):
    app, _ = await chat(online=online, jev=Jev(done="yes"))
    wait, early = asyncio.Event(), []
    decide = app.dispatch._decide

    async def hold(seconds):  # the debounce, which only the test lets go
        await wait.wait()

    async def watch(chat_id, **kw):
        early.append(kw.get("early", False))
        await decide(chat_id, **kw)

    app.dispatch.sleep, app.dispatch._decide = hold, watch
    await handle_message(app, tg(chat_id=OWNER, sender=OWNER, text="how do i set up a cron job", msg_id=7))
    await asyncio.sleep(0.1)  # Jev has answered "done" by now
    assert early == before
    wait.set()
    await drain_dispatch(app.dispatch)
    assert early == after
