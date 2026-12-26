"""Offline probes for provider-independent chat turns."""

import pytest

from dom.agent import parse_actions, run_turn
from dom.intent import PendingIntent, TurnIntent
from dom.tools import core_tools
from test_agent import Script, _tool_answering, call, env, make_client, owner_ctx, reply, said  # noqa: F401
from test_compact_reply_flow import _owner_ctx


@pytest.mark.parametrize("text", [
    '<think>candidate {"bubbles":["draft"]}</think>\nordinary prose',
    '<reasoning>secret {"bubbles":["draft"]}',
    '<scratchpad>{"private":true,"bubbles":["draft"]}</scratchpad>',
    'Sorry, I cannot return {"bubbles":["message text"]} right now.',
    '{"bubbles":["unfinished"]} then {"react":"👍"}',
    'Example: {"bubbles":["message text"]}',
    '{"bubbles":["partial"]}\nFinal: {"bubbles":',
])
def test_a_draft_or_example_is_not_the_final_answer(text):
    assert parse_actions(text) is None


def test_two_different_answers_are_ambiguous():
    text = '{"bubbles":["first"]}```json\n{"bubbles":["second"]}\n```'
    assert parse_actions(text) is None


@pytest.mark.parametrize("other", [
    '{"bubbles":["message text"]}',
    '{"bubbles":["[photo] dog"]}',
    '{"bubbles":["ok","elsewhere: neighbour"]}',
    '{"bubbles":[""]}',
    '{"bubbles":["ok"],"private":true}',
    '{"bubbles":["ok"],"reply_to":123}',
    '{"bubbles":["ok"],"bubbles":["ok"]}',
    '{"bubbles":[{"text":"ok"}]}',
    '{"bubbles":["ok"],"react":"👍"}',
    '{"bubbles":["<think>draft</think>"]}',
    '{"bubbles":["ok"]',
])
def test_a_fenced_copy_cannot_change_or_add_an_action(other):
    first = '{"bubbles":["original"]}'
    assert parse_actions(first + '```json\n' + other + '\n```') is None
    assert parse_actions(other + '```json\n' + other + '\n```') is None


@pytest.mark.parametrize("prefix, suffix", [("Example: ", ""), ("", " or maybe not"), ("", "\n{")])
def test_an_echo_in_prose_is_not_an_answer(prefix, suffix):
    raw = '{"bubbles":["ok"]}'
    assert parse_actions(prefix + raw + '```json\n' + raw + '\n```' + suffix) is None


def test_the_answer_after_reasoning_keeps_its_own_content():
    text = '<THINK>{"bubbles":["draft"]}</THINK>\n```json\n' + said('here is {a} token') + '\n```'
    assert parse_actions(text).bubbles[0].text == "here is {a} token"


@pytest.mark.parametrize("bad", ['{"bubbles":[]}', '{"react":"invalid"}', '{"no_response":false}',
                                 '<think>{"bubbles":["draft"]}</think>'])
async def test_empty_or_thinking_only_answer_gets_one_tool_free_correction(env, bad):
    script = Script(reply(bad), reply(said("all good")))
    actions = await run_turn(make_client(script), [], core_tools(), owner_ctx(env))
    assert [b.text for b in actions.bubbles] == ["all good"]
    assert "tools" not in script.requests[1]
    assert "draft" not in str(script.requests[1]["messages"])


@pytest.mark.parametrize("args", ['{"action":"create",', "[]", "", "{}", "[" * 1400])
async def test_invalid_second_call_prevents_the_first_write(make_app, args):
    app = make_app()
    query = "Remind me at three to water the plants and at four to get milk."
    calls = [call("remind", {"action": "create", "text": "water plants", "when": "2026-01-01T15:00"}),
             call("remind", {}, "c2")]
    calls[1]["function"]["arguments"] = args
    script = Script(reply(tool_calls=calls), reply(said("I couldn't set those.")))
    await run_turn(make_client(script), [], core_tools(), _owner_ctx(app, query))
    assert not await app.dispatch.reminders.list_all()
    results = [m for m in script.requests[1]["messages"] if m["role"] == "tool"]
    assert [m["tool_call_id"] for m in results] == ["c1", "c2"]
    assert all(m["content"].startswith("error:") for m in results)


async def test_history_wins_before_web_execution_and_repair_is_one_step(make_app):
    ran = []

    async def run(call, offered, ctx):
        name = call["function"]["name"]
        assert name in offered
        ran.append(name)
        return '[{"text":"blue"}]' if name == "search" else "ok"

    tools = [_tool_answering(name, "ok") for name in ("search", "web_search", "goals")]
    script = Script(
        reply(tool_calls=[call("web_search", {"query": "dinner"})]),
        reply(said("maybe red")),
        reply(tool_calls=[call("search", {"query": "dinner"}, "c2")]),
        reply(tool_calls=[call("goals", {"action": "list"}, "c3")]),
        reply(said("blue")),
    )
    await run_turn(make_client(script), [], tools, _owner_ctx(make_app(), "look up dinner"), run_tool=run,
                   required_tool=("web_search", "search online"),
                   intent=PendingIntent.ready(TurnIntent((), 0, "jev", "history")))
    assert ran == ["search", "goals"]
    rounds = [[t["function"]["name"] for t in req["tools"]] for req in script.requests]
    assert rounds[2] == ["search"]
    assert rounds[3] == ["search", "goals"]
    assert all("web_search" not in names for names in rounds[1:])
