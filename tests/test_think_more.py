"""Adaptive effort phase 2: answer now, think more, follow up (docs/superpowers/specs/2026-12-08-adaptive-effort.md §3.6)."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from dom import effort, model_lists, room_style, think_more, turn_log
from dom.jev import JevClient
from dom.style import Share
from dom.triage import Triage, triage_follow_up, triage_online

QUICK = "quick answer"
MORE = "one more thing I should have said"


# --- Jev's choice (§3.6) ---------------------------------------------------------------------------------------------


def _jev(answers, seen):
    def respond(request):
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"answers": answers})
    return respond


@pytest.mark.parametrize(("confidence", "thinks_more"), [(0.85, True), (0.84, False)])
async def test_the_fourth_choice_is_offered_only_with_think_more_on(confidence, thinks_more):
    seen = []
    answers = {"effort": {"type": "choice", "choice": "now_then_more", "confidence": confidence}}
    async with httpx.AsyncClient(transport=httpx.MockTransport(_jev(answers, seen))) as http:
        jev = JevClient(http, "k", "~typesafe/jev-latest")
        verdict = await triage_online(jev, "card", "<w/>", think_more=True)
        off = await triage_online(jev, "card", "<w/>")
    assert len(seen) == 2
    assert "now_then_more" in seen[0]["questions"]["effort"]["criteria"]
    assert "now_then_more" not in seen[1]["questions"]["effort"]["criteria"]
    assert (verdict.think_more, verdict.effort_level) == (thinks_more, "light")
    assert (off.effort, off.think_more) == (None, False)  # a choice that wasn't offered is no answer


@pytest.mark.parametrize("group", [False, True])
def test_phase_one_runs_at_light_in_every_chat(group):
    verdict = Triage("reply", None, None, True, 0.9, effort="now_then_more", effort_confidence=0.9)
    turn = effort.settle(verdict, group=group)
    assert (turn.level, turn.source, turn.think_more) == ("light", "jev", True)
    deep = Triage("reply", None, None, True, 0.9, effort="deep", effort_confidence=0.9)
    assert not effort.settle(deep, group=group).think_more


async def test_jev_gates_a_group_follow_up():
    seen = []
    adds = {"follow_up": {"type": "choice", "choice": "adds", "confidence": 0.8}}
    nothing = {"follow_up": {"type": "choice", "choice": "nothing", "confidence": 0.9}}
    unsure = {"follow_up": {"type": "choice", "choice": "adds", "confidence": 0.5}}
    results = []
    for answers in (adds, nothing, unsure, {}):
        async with httpx.AsyncClient(transport=httpx.MockTransport(_jev(answers, seen))) as http:
            results.append(await triage_follow_up(JevClient(http, "k", "~typesafe/jev-latest"), "card", "<w/>", [MORE]))
    assert results == [0.8, None, None, None]
    assert MORE in seen[0]["state"]


def test_a_follow_up_over_his_share_needs_the_over_share_confidence():
    over, fair = Share(dom=6, total=8, people=2), Share(dom=1, total=4, people=2)
    assert room_style.hold_follow_up(0.8, addressed=False, share=over)
    assert not room_style.hold_follow_up(0.9, addressed=False, share=over)
    assert not room_style.hold_follow_up(0.8, addressed=True, share=over)
    assert not room_style.hold_follow_up(0.8, addressed=False, share=fair)


# --- a dispatched turn -----------------------------------------------------------------------------------------------


class ThinkJev:
    """Picks now_then_more for the first message only, and answers the group follow-up gate with `gate`."""

    def __init__(self, gate=None):
        self.gate = gate
        self.gates = 0

    async def decide(self, state, questions):
        if "follow_up" in questions:
            self.gates += 1
            return {"follow_up": self.gate}
        if "action" not in questions:
            return dict.fromkeys(questions)
        choice = "light" if "wait, also" in state else "now_then_more"
        return {
            "action": {"type": "choice", "choice": "reply", "confidence": 1},
            "emoji": {"type": "choice", "choice": "👍"},
            "done": {"type": "choice", "choice": "yes", "confidence": 1},
            "effort": {"type": "choice", "choice": choice, "confidence": 0.9},
        }


def _reply(text):
    content = json.dumps({"no_response": text is None, "react": None, "bubbles": [{"text": text}] if text else []})
    return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": content}}]})


async def _run(make_app, *, chat="owner", second=MORE, gate=None, think=True, hold=None, before=None, topic=None):
    """One message, answered with QUICK; the think-more call answers `second` (None: nothing to add)."""
    from dom.dispatch import Dispatcher
    from dom.llm import ChatClient
    from dom.presence import Presence, parse_habits
    from dom.telegram.handlers import handle_message
    from tghelpers import GROUP, OWNER, Clock, FixedRandom, drain_dispatch, no_sleep, tg

    chat_id = GROUP if chat == "group" else OWNER
    app = make_app()
    app.config = app.config.model_copy(update={"dispatch": app.config.dispatch.model_copy(update={"think_more": think})})
    endpoint = app.client.endpoint.model_copy(update={"reasoning_effort": "auto"})
    requests = []

    async def respond(request):
        body = json.loads(request.content)
        requests.append(body)
        if think_more.MORE_NOTE in json.dumps(body["messages"]):
            if hold is not None:
                await hold()
            return _reply(second)
        return _reply(QUICK)

    app.client = ChatClient(endpoint, None, httpx.AsyncClient(transport=httpx.MockTransport(respond)), sleep=no_sleep)
    await model_lists.remember_probe(app.store, "https://llm.test/v1", "m", ("none", "low", "high"))
    clock = Clock()
    presence = Presence(app.store, app.dispatch.presence.tz, FixedRandom(), clock)
    jev = ThinkJev(gate)
    app.dispatch = Dispatcher(app, presence, jev, no_sleep, clock)
    await app.store.set_chat_auth_status(chat_id, "approved")
    await app.dispatch.presence.go_online(chat_id, parse_habits(""))
    if before is not None:
        await before(app)
    traces = []
    turn_log.set_sink(traces.append)
    try:
        where = {"message_thread_id": topic, "is_topic_message": True} if topic is not None else {}
        await handle_message(app, tg(msg_id=1, chat_id=chat_id, **({} if chat == "group" else {"sender": OWNER}), **where))
        if hold is not None:
            drain = asyncio.ensure_future(drain_dispatch(app.dispatch))
            await hold.reached.wait()
            await handle_message(app, tg(
                msg_id=2, chat_id=chat_id, text="wait, also", **({} if chat == "group" else {"sender": OWNER}),
            ))
            hold.release.set()
            await drain
        await drain_dispatch(app.dispatch)
    finally:
        turn_log.set_sink(None)
    app.sends = app.bot.of("send", chat_id)
    sent = [call[2] for call in app.sends]
    deep = [body for body in requests if think_more.MORE_NOTE in json.dumps(body["messages"])]
    return app, sent, requests, deep, traces, jev


def _think_trace(traces):
    return [trace for trace in traces if trace.label == "think more"]


async def test_a_follow_up_that_adds_something_is_sent_after_the_quick_answer(make_app):
    app, sent, requests, deep, traces, _ = await _run(make_app)
    assert sent == [QUICK, MORE]
    quick = requests[0]
    assert quick["reasoning_effort"] == "low"  # phase 1 at light
    assert think_more.NOW_NOTE in json.dumps(quick["messages"])
    assert len(deep) == 1 and deep[0]["reasoning_effort"] == "high"  # phase 2 at deep
    assert QUICK in json.dumps(deep[0]["messages"])  # it sees what he just sent
    assert "tools" not in deep[0]  # text only: a second look never runs a tool twice
    [trace] = _think_trace(traces)
    assert [event["phase"] for event in trace.events if event["type"] == "effort"] == [2]
    rows = app.store._conn.execute("SELECT role, text FROM messages ORDER BY id").fetchall()
    assert [tuple(row) for row in rows][-1] == ("assistant", MORE)


async def test_a_follow_up_that_adds_nothing_sends_nothing(make_app):
    _, sent, _, deep, traces, _ = await _run(make_app, second=None)
    assert sent == [QUICK] and len(deep) == 1
    assert _think_trace(traces)[0].outcome == "Nothing to add"


async def test_think_more_off_never_runs_phase_two(make_app):
    _, sent, requests, deep, _, _ = await _run(make_app, think=False)
    assert sent == [QUICK] and not deep
    assert think_more.NOW_NOTE not in json.dumps(requests[0]["messages"])


class Hold:
    def __init__(self):
        self.reached, self.release = asyncio.Event(), asyncio.Event()
        self.returned = False

    async def __call__(self):
        self.reached.set()
        await self.release.wait()
        self.returned = True


async def test_a_new_message_cancels_phase_two(make_app):
    hold = Hold()
    _, sent, _, deep, traces, _ = await _run(make_app, hold=hold)
    assert MORE not in sent and len(deep) == 1
    assert not hold.returned  # the deep call was stopped mid-call, not left to finish and then thrown away
    assert _think_trace(traces)[0].outcome == "Dropped: someone wrote"


async def test_the_spend_cap_blocks_the_deep_pass(make_app):
    async def capped(app):
        async def over_cap(*args, **kwargs):
            return True
        app.dispatch.usage.over_cap = over_cap  # the owner's DM still answers past the daily cap; phase 2 never does

    _, sent, _, deep, _, _ = await _run(make_app, before=capped)
    assert sent == [QUICK] and not deep


@pytest.mark.parametrize(("gate", "goes_out"), [
    ({"type": "choice", "choice": "adds", "confidence": 0.9}, True),
    ({"type": "choice", "choice": "nothing", "confidence": 0.9}, False),
    (None, False),
])
async def test_jev_decides_whether_a_group_follow_up_goes_out(make_app, gate, goes_out):
    app, sent, _, deep, _, jev = await _run(make_app, chat="group", gate=gate)
    assert len(deep) == 1 and jev.gates == 1
    assert deep[0]["reasoning_effort"] == "high"  # the group cap holds the quick answer only
    assert sent == ([QUICK, MORE] if goes_out else [QUICK])
    if goes_out:  # it counts toward his talk share like any message he sends there
        from tghelpers import GROUP
        rows = await app.store.get_window_from(GROUP, None, 10)
        share = room_style.hour_share(room_style.window_lines(rows), datetime.now(timezone.utc) + timedelta(minutes=1))
        assert share.dom == 2


async def test_a_follow_up_stays_in_the_topic_it_answers(make_app):
    gate = {"type": "choice", "choice": "adds", "confidence": 0.9}
    app, sent, _, _, _, _ = await _run(make_app, chat="group", gate=gate, topic=7)
    assert sent == [QUICK, MORE]
    assert [call[3].get("message_thread_id") for call in app.sends] == [7, 7]


async def test_the_owner_asking_for_quiet_drops_a_group_follow_up(make_app):
    async def quiet(app):
        async def directive(chat_id, kind):
            return "quiet" if kind == "pace" else None
        app.active_context.directive = directive

    gate = {"type": "choice", "choice": "adds", "confidence": 0.95}
    _, sent, _, _, _, _ = await _run(make_app, chat="group", gate=gate, before=quiet)
    assert MORE not in sent


def test_at_most_four_runs_an_hour_in_a_chat():
    class FakeDispatch:
        _closing = False

        def __init__(self):
            self.spawned = 0

        def now(self):
            return datetime(2026, 1, 1, 12, tzinfo=timezone.utc)

        def _spawn(self, coro):
            coro.close()
            self.spawned += 1
            return asyncio.Future(loop=asyncio.new_event_loop())

    dispatch = FakeDispatch()
    runner = think_more.ThinkMore(dispatch)
    for _ in range(6):
        runner.start(1, "owner_dm", None, None)
        runner._running.clear()
    assert dispatch.spawned == 4
