"""Plain lookup answers still go through the real turn and delivery checks."""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx

import pytest

from bench_case_helper import case_by_id, scripted_settings
from dom.agent import TOOLS_DONE, run_turn
from dom.bench.capture import run_case
from dom.bench.cases import Reply
from dom.bench.checks.core import Sample, score_sample
from dom.bench.checks.turns import written
from dom.bench.provenance import attribute
from dom.desktop.tools import OUTSIDE_RULE
from dom.tools import Tool
from test_agent import OWNER, Script, call, ctx_for, env, make_client, reply, said

RETRY = Reply(content='{"bubbles":["asked again"]}')


@pytest.mark.parametrize(("name", "answer"), [
    ("self-inspect", "The median was 2.1 seconds. The slowest took 6.4 seconds."),
    ("own-code", "Reminders show the time more briefly now."),
])
async def test_finished_lookup_needs_no_format_round(tmp_path, bench_template, name, answer):
    case = case_by_id("tools.fit." + name)
    replies = [case.scripted.replies[0], Reply(content=answer, stream=True), RETRY]
    calls, out = await run_case(case, 0, scripted_settings(tmp_path, bench_template, replies=replies))
    assert len(calls) == 2
    assert calls[-1]["request"]["messages"][-1]["content"].endswith(TOOLS_DONE)
    assert "plain lookup reply" in out.steps and "malformed" not in out.steps
    assert [b["text"] for b in out.delivered["bubbles"]] == [answer]
    sample = Sample(case, "0", calls, out)
    assert out.provenance["bubbles_from"] == 1 and written(sample).bubbles[0].text == answer
    assert not [c for c in score_sample(sample)["checks"] if not c["pass"]]
    assert attribute(calls, ["final"], out).label == "unattributed"
    assert attribute([*calls, calls[-1]], out.steps, out).label == "unattributed"
    assert attribute([calls[0], dict(calls[1], state="partial")], out.steps, out).label == "unattributed"
    calls[-1]["response"]["content"] = "A different answer."
    assert attribute(calls, out.steps, out).label == "unattributed"


@pytest.mark.parametrize("name", ["gmail", "calendar"])
async def test_outside_text_keeps_the_original_prompt_order_and_requires_repair(tmp_path, bench_template, name):
    case = case_by_id("tools.fit." + name)
    replies = [case.scripted.replies[0], Reply(content="That is on Thursday."), RETRY]
    calls, out = await run_case(case, 0, scripted_settings(tmp_path, bench_template, replies=replies))
    note = calls[1]["request"]["messages"][-1]["content"]
    assert note.index(TOOLS_DONE) < note.index(OUTSIDE_RULE)
    assert len(calls) == 3 and "malformed" in out.steps and "plain lookup reply" not in out.steps
    assert calls[-1]["request"]["tool_choice"] == "none"  # the repair can call nothing


ANSWER = "The slowest reply took 4.2 seconds."
RESULT = "Median 2.1 seconds, slowest reply 4.2 seconds."


async def play(env, text=ANSWER, *, reason="stop", scope="owner_dm", answer_to_owner=True, result=RESULT,
               rescue=None, extra=None, taint=False, **options):
    async def read(args, ctx):
        if taint:
            ctx.taint.outside = True
        return result

    ctx = replace(ctx_for(env, scope, OWNER if scope == "owner_dm" else 222, OWNER),
                  app=SimpleNamespace(owner_id=OWNER), owner_texts=("How fast are replies?",),
                  reply_turn=answer_to_owner, owner_texts_unread=answer_to_owner)
    tool = Tool("self_inspect", "Inspect", {"type": "object", "properties": {}}, read, {scope})
    message = {"role": "assistant", "content": text, **(extra or {})}
    script = Script(reply(tool_calls=[call(tool.name, {})]),
                    httpx.Response(200, json={"choices": [{"message": message, "finish_reason": reason}]}),
                    reply(said("asked again")))
    actions = await run_turn(make_client(script), [], [tool], ctx, rescue=rescue, **options)
    return [bubble.text for bubble in actions.bubbles], len(script.requests)


async def test_explicit_judge_rejection_cannot_fall_through(env):
    assert await play(env) == ([ANSWER], 2)
    judge = AsyncMock(return_value=None)
    assert await play(env, rescue=judge) == (["asked again"], 3)
    judge.assert_awaited_once_with(ANSWER)


@pytest.mark.parametrize("options", [
    {"reason": reason} for reason in ("length", "content_filter", "tool_calls", None)
] + [
    {"scope": "group"}, {"scope": "friend_dm"}, {"answer_to_owner": False}, {"taint": True},
    {"extra": {"role": "system"}}, {"extra": {"function_call": {"name": "self_inspect"}}},
    {"media_requested": True}, {"extra": {"refusal": "declined"}},
    {"result": "error: " + RESULT}, {"text": "The slowest reply took 42 seconds."},
    {"text": "Analysis: " + ANSWER}, {"text": "<think>draft</think>" + ANSWER},
    {"text": "I should explain the slowest reply."}, {"text": "The slowest reply was"},
    {"text": 'bubbles": ["The slowest reply.'}, {"text": "No overlap with the data."},
    {"text": ANSWER + "\nSend a message."}, {"text": "I created a reminder. " + ANSWER},
])
async def test_unsafe_or_ambiguous_prose_still_requires_repair(env, options):
    assert await play(env, **options) == (["asked again"], 3)
