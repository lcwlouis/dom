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


async def test_a_quoted_title_in_a_finished_retry_keeps_the_models_words(tmp_path, bench_template):
    case = case_by_id("tools.remind-weekday")
    line = 'Done, "water the cactus" set for Friday 6 Mar, 10am'
    broken = Reply(content='{"bubbles":["' + line + '"]}', stream=True)
    replies = [case.scripted.replies[0], Reply(content="bad format"), broken]
    calls, out = await run_case(case, 0, scripted_settings(tmp_path, bench_template, replies=replies))
    assert [row["due_local"] for row in out.store["reminders"]] == ["2026-03-06T10:00"]
    assert len(calls) == 3 and [t["name"] for t in out.tools] == ["remind"]
    assert [b["text"] for b in out.delivered["bubbles"]] == [line]
    assert out.provenance["bubbles_from"] == 2 and "closed text reply" in out.steps


@pytest.mark.parametrize("case_id, expected", [
    ("tools.remind-weekday", ("water the cactus", "10:00")),
    ("tools.remind-two", ("vet", "09:00", "dry cleaning", "14:00")),
    ("tools.message-chat", ("waiting on your ok",)),
])
async def test_a_lost_final_reply_never_asks_to_repeat_a_saved_action(tmp_path, bench_template, case_id, expected):
    case = case_by_id(case_id)
    replies = [*case.scripted.replies[:-1], Reply(content="{"), Reply(content="{")]
    calls, out = await run_case(case, 0, scripted_settings(tmp_path, bench_template, replies=replies))
    if case_id == "tools.message-chat":
        assert len(out.store["proposals"]) == 1 and [t["name"] for t in out.tools] == ["message_chat"]
    else:
        count = 2 if case_id == "tools.remind-two" else 1
        assert len(out.store["reminders"]) == count and [t["name"] for t in out.tools] == ["remind"] * count
    text = " ".join(b["text"] for b in out.delivered["bubbles"]).lower()
    assert "send that again" not in text and all(word in text for word in expected), text
    assert "no answer" in out.steps and out.provenance["label"] == "stand-in"
    checks = score_sample(Sample(case, "0-0", calls, out))["checks"]
    assert any(c["id"] == "global.model-answered" and not c["pass"] for c in checks)


@pytest.mark.parametrize("tail", ["", ', "reply_to": null}'])
async def test_complete_owner_text_retry_has_no_reply_target(tmp_path, bench_template, tail):
    case = case_by_id("tools.task-mode")
    text = "Which path are we walking?"
    broken = Reply(content='{"bubbles":["Which path are we walking?","How many days?"]' + tail, stream=True)
    replies = [case.scripted.replies[0], Reply(content="Where are we going?"), broken]
    calls, out = await run_case(case, 0, scripted_settings(tmp_path, bench_template, replies=replies))
    assert len(calls) == 3 and "malformed" in out.steps
    assert "closed text reply" in out.steps and "no answer" not in out.steps
    assert [b["text"] for b in out.delivered["bubbles"]] == [text, "How many days?"]
    assert out.provenance["bubbles_from"] == 2
    assert [tool["name"] for tool in out.tools] == ["task_mode"]
    assert attribute(calls, ["final"], out).label == "unattributed"
    assert attribute([*calls, calls[-1]], out.steps, out).label == "unattributed"
    assert attribute([*calls[:2], dict(calls[2], state="partial")], out.steps, out).label == "unattributed"


@pytest.mark.parametrize("case", ["stop", "length", "filtered", "no-reason", "tainted", "opener", "group",
                                  "tool", "blank", "quoted", "object", "action", "private", "cut", "example",
                                  "duplicate", "media", "nested", "unnamed", "too_many",
                                  "target", "repeat_target", "private_and_null", "cut_null", "quoted_private",
                                  "quoted_cut", "quoted_key", "quoted_media", "quoted_many"])
async def test_only_an_unambiguous_stopped_private_text_retry_is_recovered(make_app, case):
    from dom.agent import NoFinalAnswer
    from test_artifact_journey import request_turn

    ctx = await request_turn(make_app(), 1, text="Help me make a plan.")
    if case == "tainted":
        ctx.taint.outside = True
    if case == "opener":
        ctx = replace(ctx, reply_turn=False)
    if case == "group":
        ctx = replace(ctx, scope="group", chat_id=-200)
    if case == "unnamed":
        ctx = replace(ctx, sender_id=None)
    text = {
        "duplicate": '{"bubbles":["Hi"],"bubbles":["Hello"]',
        "target": '{"bubbles":["Hi"],"reply_to":1}',
        "repeat_target": '{"bubbles":["Hi"],"reply_to":2,"reply_to":null}',
        "private_and_null": '{"bubbles":["Hi"],"private":true,"reply_to":null}',
        "cut_null": '{"bubbles":["Hi"],"reply_to":null',
        "quoted_private": '{"bubbles":["set "tea" for 3"],"private":true}',
        "quoted_cut": '{"bubbles":["set "tea" for 3"]',
        "quoted_key": '{"bubbles":["set "reply_to" for 3"]}',
        "quoted_media": '{"bubbles":["[photo] set "tea" for 3"]}',
        "quoted_many": '{"bubbles":["set "tea" for 3","also "tea" at 4"]}',
        "media": '{"bubbles":["[voice] Hello"]',
        "nested": '{"bubbles":["<think>private</think>Hello"]',
        "too_many": '{"bubbles":["a","b","c","d","e","f","g","h","i","j","k","l"]',
        "blank": '{"bubbles":[" "]',
        "object": '{"bubbles":[{"text":"Hello","delete_after":3}]',
        "quoted": 'Example: {"bubbles":["Hello"]',
        "action": '{"react":"👍","bubbles":["Hello"]',
        "private": '{"private":true,"bubbles":["Hello"]',
        "cut": '{"bubbles":["Hel',
        "example": '{"bubbles":["message text"]',
    }.get(case, '{"bubbles":["Hello"]')
    reason = {"filtered": "content_filter", "length": "length", "no-reason": None}.get(case, "stop")
    message = {"role": "assistant", "content": text}
    if case == "tool":
        message["tool_calls"] = [call("message_chat", {})]
    script = Script(reply(content="plaintext"),
                    httpx.Response(200, json={"choices": [{"message": message, "finish_reason": reason}]}))
    if case == "stop":
        answer = await run_turn(make_client(script), [], [], ctx)
        assert [b.text for b in answer.bubbles] == ["Hello"]
    else:
        with pytest.raises(NoFinalAnswer):
            await run_turn(make_client(script), [], [], ctx)
    assert len(script.requests) == 2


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
