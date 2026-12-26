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
from test_adaptive_effort import _jev_with

QUICK = "quick answer"
MORE = "one more thing I should have said"


# --- Jev's choice (§3.6) ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("answer", "thinks_more"), [
    ({"choice": "now_then_more", "confidence": 0.35}, True),
    ({"choice": "now_then_more", "confidence": 0.34}, False),
    # A second look on now_then_more and deep together: live, now_then_more alone never topped 0.38.
    ({"choice": "light", "confidence": 0.19, "probabilities": {"off": 0.19, "light": 0.39, "deep": 0.04,
                                                             "now_then_more": 0.38}}, True),
    ({"choice": "light", "confidence": 0.25, "probabilities": {"off": 0.01, "light": 0.5, "deep": 0.2,
                                                             "now_then_more": 0.15}}, True),
    ({"choice": "light", "confidence": 0.75, "probabilities": {"off": 0.02, "light": 0.81, "deep": 0.14,
                                                             "now_then_more": 0.03}}, False),
])
async def test_the_fourth_choice_is_offered_only_with_think_more_on(answer, thinks_more):
    seen = []
    answers = {"effort": {"type": "choice", **answer}}
    async with httpx.AsyncClient(transport=httpx.MockTransport(_jev_with(answers, seen))) as http:
        jev = JevClient(http, "k", "~typesafe/jev-latest")
        verdict = await triage_online(jev, "card", "<w/>", think_more=True)
        off = await triage_online(jev, "card", "<w/>")
    assert len(seen) == 2
    assert "now_then_more" in seen[0]["questions"]["effort"]["criteria"]
    assert "now_then_more" not in seen[1]["questions"]["effort"]["criteria"]
    assert (verdict.think_more, verdict.effort_level) == (thinks_more, "light")
    if answer["choice"] == "now_then_more":
        assert (off.effort, off.think_more) == (None, False)  # a choice that wasn't offered is no answer


@pytest.mark.parametrize("group", [False, True])
def test_phase_one_runs_at_light_in_every_chat(group):
    verdict = Triage("reply", None, None, True, 0.9, effort="now_then_more", effort_confidence=0.9)
    turn = effort.settle(verdict, group=group)
    assert (turn.level, turn.source, turn.think_more) == ("light", "jev", True)
    # Deep runs deep in a DM, so no second look; in a group deep is capped at light, and the second look is where it
    # goes deep.
    deep = Triage("reply", None, None, True, 0.9, effort="deep", effort_confidence=0.9)
    assert effort.settle(deep, group=group).think_more is group


async def test_jev_gates_a_group_follow_up():
    seen = []
    adds = {"follow_up": {"type": "choice", "choice": "adds", "confidence": 0.8}}
    nothing = {"follow_up": {"type": "choice", "choice": "nothing", "confidence": 0.9}}
    unsure = {"follow_up": {"type": "choice", "choice": "adds", "confidence": 0.5}}
    results = []
    for answers in (adds, nothing, unsure, {}):
        async with httpx.AsyncClient(transport=httpx.MockTransport(_jev_with(answers, seen))) as http:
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
    """Picks now_then_more for the first message only, and answers the group follow-up gate with `gate`. The leak check
    scores the follow-up `leak` (None: no usable answer) and anything else 0."""

    def __init__(self, gate=None, leak=0):
        self.gate = gate
        self.leak = leak
        self.gates = 0

    async def decide(self, state, questions):
        if "follow_up" in questions:
            self.gates += 1
            return {"follow_up": self.gate}
        if "leak" in questions:
            score = self.leak if MORE in state else 0
            return {"leak": None if score is None else {"type": "score", "score": score}}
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


PROSE = object()  # the think-more call answers with no usable final answer


async def _run(
    make_app, *, chat="owner", second=MORE, gate=None, think=True, hold=None, before=None, topic=None, text="hello",
    leak=0, ask=True,
):
    """One message (in a group, tagging him unless `ask` is off: a second look follows only a request there), answered
    with QUICK; the think-more call answers `second` (None: nothing to add, PROSE: no usable
    answer, a callable: called with the request, to answer or raise)."""
    from dom.dispatch import Dispatcher
    from dom.llm import ChatClient
    from dom.presence import Presence, parse_habits
    from dom.telegram.handlers import handle_message
    from tghelpers import FRIEND, GROUP, OWNER, Clock, FixedRandom, drain_dispatch, no_sleep, tg

    chat_id = {"group": GROUP, "friend": FRIEND, "owner": OWNER}[chat]
    sender = {"sender": OWNER} if chat == "owner" else {}
    app = make_app()
    app.config = app.config.model_copy(update={
        "dispatch": app.config.dispatch.model_copy(update={"think_more": think}), "leak_check": True,
    })
    endpoint = app.client.endpoint.model_copy(update={"reasoning_effort": "auto"})
    requests = []

    async def respond(request):
        body = json.loads(request.content)
        requests.append(body)
        if think_more.MORE_NOTE in json.dumps(body["messages"]):
            if hold is not None:
                await hold()
            if second is PROSE:
                return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": "prose"}}]})
            if callable(second):
                answer = second(request)
                return await answer if asyncio.iscoroutine(answer) else answer
            return _reply(second)
        return _reply(QUICK)

    app.client = ChatClient(endpoint, None, httpx.AsyncClient(transport=httpx.MockTransport(respond)), sleep=no_sleep)
    await model_lists.remember_probe(app.store, "https://llm.test/v1", "m", ("none", "low", "high"))
    clock = Clock()
    presence = Presence(app.store, app.dispatch.presence.tz, FixedRandom(), clock)
    jev = ThinkJev(gate, leak)
    app.dispatch = Dispatcher(app, presence, jev, no_sleep, clock)
    await app.store.set_chat_auth_status(chat_id, "approved")
    await app.dispatch.presence.go_online(chat_id, parse_habits(""))
    if before is not None:
        await before(app)
    traces = []
    turn_log.set_sink(traces.append)
    try:
        where = {"message_thread_id": topic, "is_topic_message": True} if topic is not None else {}
        said = f"@dombot {text}" if chat == "group" and ask else text
        await handle_message(app, tg(msg_id=1, chat_id=chat_id, text=said, **sender, **where))
        if hold is not None:
            drain = asyncio.ensure_future(drain_dispatch(app.dispatch))
            await hold.reached.wait()
            await handle_message(app, tg(
                msg_id=2, chat_id=chat_id, text="wait, also", **sender,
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
        share = room_style.hour_share(room_style.window_lines(rows), app.dispatch.now() + timedelta(minutes=1))
        assert share.dom == 2


async def test_a_group_reply_nobody_asked_for_gets_no_second_look(make_app):
    gate = {"type": "choice", "choice": "adds", "confidence": 0.95}
    _, sent, _, deep, _, jev = await _run(make_app, chat="group", gate=gate, ask=False)
    assert sent == [QUICK] and not deep and jev.gates == 0


async def test_a_follow_up_stays_in_the_topic_it_answers(make_app):
    gate = {"type": "choice", "choice": "adds", "confidence": 0.9}
    app, sent, _, _, _, _ = await _run(make_app, chat="group", gate=gate, topic=7)
    assert sent == [QUICK, MORE]
    assert [call[3].get("message_thread_id") for call in app.sends] == [7, 7]


async def test_the_leak_check_on_a_follow_up_reads_the_topic_it_answers(make_app):
    checked = []

    async def spy(app):
        real = app.dispatch._hold_for_leak_check

        async def hold(chat_id, scope, actions, *args, **kw):
            checked.append(([bubble.text for bubble in actions.bubbles], kw.get("thread_id")))
            return await real(chat_id, scope, actions, *args, **kw)

        app.dispatch._hold_for_leak_check = hold

    gate = {"type": "choice", "choice": "adds", "confidence": 0.9}
    _, sent, _, _, _, _ = await _run(make_app, chat="group", gate=gate, topic=7, before=spy)
    assert sent == [QUICK, MORE]
    assert ([MORE], 7) in checked and all(thread == 7 for _, thread in checked)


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


async def _chat_events(app, chat_id):
    return [row.text for row in await app.store.get_recent_chat_window(chat_id) if row.role == "event"]


@pytest.mark.parametrize(("chat", "text"), [("owner", "hello"), ("friend", "hello"), ("group", "@dombot hello")])
async def test_a_second_look_with_no_usable_answer_sends_nothing(make_app, chat, text):
    from dom.dispatch import FRIEND_NO_ANSWER_LINE, NO_ANSWER_NOTICE
    from tghelpers import GROUP, OWNER

    app, sent, _, deep, traces, _ = await _run(make_app, chat=chat, text=text, second=PROSE)
    assert deep and sent == [QUICK]  # never "Sorry, I couldn't put a reply together"
    assert NO_ANSWER_NOTICE not in sent and FRIEND_NO_ANSWER_LINE not in sent
    assert not any("no usable final answer" in event for event in await _chat_events(app, OWNER))
    assert GROUP not in app.dispatch._group_no_answer_at and await app.store.get_group_no_answer_at(GROUP) is None
    assert _think_trace(traces)[0].outcome == "Nothing to add"


async def test_a_friend_dm_gets_a_follow_up(make_app):
    app, sent, requests, deep, traces, _ = await _run(make_app, chat="friend")
    assert sent == [QUICK, MORE]
    assert requests[0]["reasoning_effort"] == "low" and deep[0]["reasoning_effort"] == "high"
    assert _think_trace(traces)[0].outcome == "Followed up in 1 bubble"


@pytest.mark.parametrize("second", [QUICK, f"  {QUICK.upper()}!  "])
async def test_a_follow_up_that_repeats_the_quick_answer_is_dropped(make_app, second):
    _, sent, _, deep, traces, _ = await _run(make_app, chat="friend", second=second)
    assert deep and sent == [QUICK]
    assert _think_trace(traces)[0].outcome == "Dropped: repeats the quick answer"


def test_the_repeat_guard_keeps_a_follow_up_with_something_new():
    assert think_more.repeats(["The meeting is at 3pm."], ["The meeting is at 3pm on Friday, not Thursday."]) is False
    assert think_more.repeats(["The meeting is at 3pm.", "Bring the slides."], ["the meeting is at 3pm"]) is True
    assert think_more.repeats(["Paris is the capital."], ["Paris is the capital, really."]) is True
    assert think_more.repeats(["one more thing I should have said"], ["actually, scratch that, it was Tuesday"]) is False


@pytest.mark.parametrize(
    ("quick", "follow_up"),
    [
        ("The meeting is at 3pm on Friday.", "The meeting is not at 3pm on Friday."),  # a correction by negation
        ("The meeting is not at 3pm on Friday.", "The meeting is at 3pm on Friday."),  # a negation taken back
        ("You can't park there after the market opens.", "You can park there after the market opens."),
        ("The meeting is at 3pm on Friday.", "The meeting is at 4pm on Friday."),  # a time
        ("The flight leaves on 12 March at 9am.", "The flight leaves on 13 March at 9am."),  # a date
        ("It costs 40 dollars for the whole group.", "It costs 14 dollars for the whole group."),  # a number
        ("The meeting is on Friday at the office.", "The meeting is on Monday at the office."),  # a day
        ("Sam is bringing the cake to the party tonight.", "Sam is bringing the cake to the party tomorrow."),
        ("I think Sam is bringing the cake to the party.", "I think Alex is bringing the cake to the party."),  # a name
    ],
)
def test_the_repeat_guard_keeps_a_correction_that_changes_one_meaning_word(quick, follow_up):
    assert think_more.repeats([quick], [follow_up]) is False


def test_the_repeat_guard_still_drops_a_rewording_that_keeps_every_meaning_word():
    assert think_more.repeats(["The meeting is not at 3pm on Friday."], ["The meeting is not at 3pm on Friday, really."]) is True
    assert think_more.repeats(["Sam can't make it at 3pm."], ["Sam can't make it at 3pm, sorry."]) is True
    assert think_more.repeats(["I think Sam is bringing the cake."], ["Yes, I think Sam is bringing the cake."]) is True


async def test_a_follow_up_the_leak_check_scores_high_is_held(make_app):
    app, sent, _, deep, traces, _ = await _run(make_app, chat="friend", leak=3)
    assert deep and sent == [QUICK]
    assert _think_trace(traces)[0].outcome == "Held back: possible leak"


async def test_a_follow_up_is_held_when_the_leak_check_cannot_run(make_app):
    _, sent, _, deep, traces, _ = await _run(make_app, chat="friend", leak=None)
    assert deep and sent == [QUICK]  # the quick answer still goes out unchecked; the optional follow-up does not
    assert _think_trace(traces)[0].outcome == "Held back: possible leak"


async def test_a_failure_inside_the_second_look_reaches_dom(make_app, caplog):
    from tghelpers import FRIEND

    def boom(request):
        raise RuntimeError("deep call broke")

    with caplog.at_level("ERROR", logger="dom.think_more"):
        app, sent, _, deep, traces, _ = await _run(make_app, chat="friend", second=boom)
    assert deep and sent == [QUICK]
    assert "think-more follow-up failed" in caplog.text
    [event] = await _chat_events(app, FRIEND)
    assert "second look" in event and "RuntimeError" in event
    assert _think_trace(traces)[0].outcome == "Failed: RuntimeError"


async def test_an_exhausted_provider_budget_sends_the_owner_notice(make_app):
    from dom.llm import BudgetRefusal, ChatBudgetExhausted
    from tghelpers import FRIEND, OWNER

    def exhausted(request):
        raise ChatBudgetExhausted((BudgetRefusal("openrouter_workspace_budget", "workspace", 0.5, 0.505, None),))

    app, sent, _, deep, traces, _ = await _run(make_app, chat="friend", second=exhausted)
    assert deep and sent == [QUICK]
    [(_, _, notice, _)] = app.bot.of("send", OWNER)
    assert "workspace budget" in notice
    assert _think_trace(traces)[0].outcome == "Dropped: provider budget exhausted"
    assert await _chat_events(app, FRIEND) == []


async def test_an_acp_route_skips_the_second_look_quietly(make_app, caplog):
    from dom.acp import AcpNotAllowed
    from tghelpers import OWNER

    def refused(request):
        raise AcpNotAllowed("Claude serves the owner's DM turns only")

    with caplog.at_level("ERROR", logger="dom.think_more"):
        app, sent, _, deep, traces, _ = await _run(make_app, second=refused)
    assert deep and sent == [QUICK]
    assert "Traceback" not in caplog.text and "think-more follow-up failed" not in caplog.text
    assert _think_trace(traces)[0].outcome == "Skipped: the chat route can't take a second look"
    assert await _chat_events(app, OWNER) == []


async def test_shutdown_cancels_a_running_second_look(make_app):
    from tghelpers import FRIEND

    reached, returned, closer = asyncio.Event(), [], []

    async def never(request):
        reached.set()
        await asyncio.Event().wait()
        returned.append(True)

    async def close_when_thinking(app):
        async def close():
            await reached.wait()
            await app.dispatch.close()
        closer.append(asyncio.ensure_future(close()))

    app, sent, _, deep, traces, _ = await _run(make_app, chat="friend", second=never, before=close_when_thinking)
    await closer[0]
    assert deep and sent == [QUICK] and not returned
    assert not app.dispatch.think_more._running
    assert _think_trace(traces)[0].outcome == "Stopped: shutting down"
    assert await _chat_events(app, FRIEND) == []


async def test_a_fallback_route_maps_the_deep_level_to_its_own_model(make_app):
    from dom.llm import ChatClient, FallbackClient
    from tghelpers import no_sleep

    async def with_fallback(app):
        primary = app.client
        fallback_endpoint = primary.endpoint.model_copy(update={"base_url": "https://fallback.test/v1", "model": "f"})
        await model_lists.remember_probe(app.store, "https://fallback.test/v1", "f", ("minimal", "medium"))
        fallback = ChatClient(fallback_endpoint, None, primary.http, sleep=no_sleep)
        app.client = FallbackClient(primary, fallback)

    def primary_down(request):
        if request.url.host == "llm.test":
            raise httpx.ConnectError("down", request=request)
        return _reply(MORE)

    _, sent, _, deep, traces, _ = await _run(make_app, before=with_fallback, second=primary_down)
    assert sent == [QUICK, MORE]
    [trace] = _think_trace(traces)
    calls = [(call.level, call.effort) for call in trace.model_calls]
    assert calls[-1] == ("deep", "medium")  # deep on that model's own scale, not the primary's "high"
