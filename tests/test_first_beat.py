"""The first beat (dom.first_beat): a reaction or a tiny line within about two seconds of a message whose answer is slow."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from dom import first_beat
from dom.config import DispatchConfig, ModelEndpoint
from dom.dispatch import Dispatcher
from dom.llm import ChatClient
from dom.presence import Presence
from dom.telegram.handlers import handle_message
from dom.triage import Triage
from tghelpers import GROUP, OWNER, Clock, FixedRandom, ModelScript, drain_dispatch, no_sleep, tg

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
        owner_dm=True, addressed=False, reactions=True, line_possible=True, rng=Rng(), last=None, now=NOW,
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


def test_a_group_beat_is_a_reaction_and_only_for_a_message_to_him():
    assert choose(verdict(), owner_dm=False) is None  # not addressed: Dom may well stay quiet
    assert choose(verdict(), owner_dm=False, addressed=True) == "reaction"
    assert choose(verdict(), owner_dm=False, addressed=True, rolls=(0.0, 0.0)) == "reaction"  # never a line
    assert choose(verdict(emoji=None), owner_dm=False, addressed=True) is None
    assert choose(verdict(confident=False), owner_dm=False, addressed=True) is None
    assert choose(verdict(action="react"), owner_dm=False, addressed=True) is None


# --- what a line may say -----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("line", ["hmm", "wait lemme think", "LMAO ok", "ooh...", "hold on", "hmm?", "\"ok\"", " haha "])
def test_a_filler_line_passes(line):
    assert first_beat.clean(line) == line.strip().strip('"').lower()


@pytest.mark.parametrize("line", [
    "-", "", None, "sure, checking now", "let me check", "i'll remind you", "yes", "no", "it's 5pm", "wait 5 sec",
    "hmm\nok", "wait lemme think about it for a bit", "ok 👍", "see https://example.com", "hold on, sending it",
])
def test_anything_that_could_answer_state_or_promise_is_dropped(line):
    assert first_beat.clean(line) is None


def test_the_reply_is_not_told_to_say_it_again_and_a_repeat_is_spotted():
    assert "hmm" in first_beat.note("hmm") and "do not say it again" in first_beat.note("hmm")
    assert first_beat.same("hmm", "Hmm...") and not first_beat.same("hmm", "hmm so the answer")


# --- in a chat ---------------------------------------------------------------------------------------------------------


class Rolls(FixedRandom):
    def __init__(self, *rolls):
        super().__init__()
        self.rolls = list(rolls)

    def random(self):
        return self.rolls.pop(0) if self.rolls else 0.99


class Jev:
    def __init__(self, effort="light", action="reply", emoji="🔥"):
        self.effort, self.action, self.emoji = effort, action, emoji
        self.calls = []

    async def decide(self, state, questions):
        self.calls.append(questions)
        if "reminder" in questions:
            return dict.fromkeys(questions)
        return {
            "action": {"type": "choice", "choice": self.action, "confidence": 1},
            "emoji": {"type": "choice", "choice": self.emoji},
            "done": {"type": "choice", "choice": "no", "confidence": 1},
            "effort": {"type": "choice", "choice": self.effort, "confidence": 0.95,
                       "probabilities": {self.effort: 0.95}},
        }


@pytest.fixture
def chat(make_app):
    async def setup(
        *, beat=True, rolls=(0.0, 0.9), jev=None, contents=(), host="https://llm.test/v1", chat_id=OWNER, online=True,
    ):
        app = make_app(contents=contents)
        config = app.config.model_copy(update={"dispatch": DispatchConfig(first_beat=beat)})
        endpoint = ModelEndpoint(base_url=host, model="m", api_key_env=None, input=("text",))
        app.config = config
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
    await handle_message(app, tg(chat_id=chat_id, sender=OWNER, text=text, msg_id=7, **kw))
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


async def test_a_group_message_that_is_not_to_him_gets_none(chat):
    app, _ = await chat(chat_id=GROUP)
    await send(app, "so who's coming on saturday", chat_id=GROUP)
    assert not app.bot.of("react")


async def test_a_group_message_to_him_gets_a_reaction_only(chat):
    app, _ = await chat(chat_id=GROUP, rolls=(0.0, 0.0))  # the dice would pick a line, which a group never gets
    await send(app, "@dombot what's a good name for a cat", chat_id=GROUP)
    (_, chat_id, msg_id, reaction), = app.bot.of("react")
    assert (chat_id, msg_id, reaction[0].emoji) == (GROUP, 7, "🔥")
    assert [call[2] for call in app.bot.of("send")] == ["hey"]  # only the reply's text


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
