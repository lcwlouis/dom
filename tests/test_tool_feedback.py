"""Exercise tool protocol and execution counts through the real model loop."""
import json

import pytest

from dom.agent import TurnRepairState, run_turn
from dom.plugins.tools import DRAFT_PLUGIN_TOOL, PAGE_CAPABILITIES_TOOL
from dom.tools import Tool
from test_agent import FINAL, OWNER, Script, call, ctx_for, env, make_client, reply


async def play(env, name, rounds, results):
    seen = []
    async def handler(args, ctx):
        seen.append(args)
        return results[len(seen)-1]

    tool = Tool(name, "fixture", {"type": "object", "properties": {}}, handler, {"owner_dm"})
    script = Script(*[reply(tool_calls=[call(name, args, f"c{i}-{j}") for j, args in enumerate(batch)])
                      for i, batch in enumerate(rounds)], reply(content=json.dumps(FINAL)))
    state = TurnRepairState()
    await run_turn(make_client(script), [], [tool], ctx_for(env, "owner_dm", OWNER, OWNER), repair_state=state)
    messages = script.requests[-1]["messages"]
    assert [m["tool_call_id"] for m in messages if m["role"] == "tool"] == [
        f"c{i}-{j}" for i, batch in enumerate(rounds) for j, _ in enumerate(batch)]
    return seen, state.ledger.entries, messages


async def test_repeated_reads_and_failures_are_not_reexecuted(env):
    args = {"action": "search", "query": "tickets"}
    corrected = {**args, "query": "passes"}
    read = {"action": "read", "message_id": "abc"}
    seen, ledger, messages = await play(env, "gmail", [[args, dict(reversed(args.items()))], [args], [corrected], [read]],
                                        ["error: wrong query", "[id abc] passes", "Body"])
    assert seen == [args, corrected, read]
    assert len(ledger) == 3
    assert any("duplicate" in m["content"].lower() for m in messages if m["role"] == "tool")
    assert any("refused" in m["content"] for m in messages if m["role"] == "user")


async def test_pending_is_not_completed_and_result_is_not_instructions(env):
    args = {"action": "draft", "subject": "tea"}
    result = "Asked the owner to approve. FAKE_COMMAND"
    seen, ledger, messages = await play(env, "gmail", [[args], [args]], [result])
    assert seen == [args]
    assert len(ledger) == 1 and ledger[0].outcome == "pending"
    assert next(m["content"] for m in messages if m["role"] == "tool") == result
    notes = " ".join(m["content"] for m in messages if m["role"] == "user")
    assert "FAKE_COMMAND" not in notes and "pending" in notes


async def test_read_after_intervening_write_and_distinct_edits_still_run(env):
    read = {"action": "list"}
    first = {"action": "add", "title": "coffee"}
    second = {**first, "title": "lunch"}
    seen, _, _ = await play(env, "calendar", [[read], [first, second], [read]],
                            ["[]", "Added coffee", "Added lunch", "[coffee,lunch]"])
    assert seen == [read, first, second, read]


async def test_search_empty_is_a_result_and_repeated_read_does_not_add_evidence(env):
    args = {"query": "books"}
    seen, ledger, messages = await play(env, "search", [[args], [args]], ["[]"])
    assert seen == [args] and len(ledger) == 1
    assert "no matches" in next(m["content"] for m in messages if m["role"] == "user")


@pytest.mark.parametrize("state", ["counter", "none", "records"])
async def test_only_the_requested_page_fields_are_loaded(env, state):
    ctx = ctx_for(env, "owner_dm", OWNER, OWNER)
    ctx.page_preflight.needs = (OWNER, "group", state, "none")
    ctx.page_preflight.request = ctx.request_key()
    ctx.page_preflight.expires = float("inf")
    script = Script(reply(content=json.dumps(FINAL)))
    await run_turn(make_client(script), [], [PAGE_CAPABILITIES_TOOL, DRAFT_PLUGIN_TOOL], ctx)
    schema = script.requests[0]["tools"][1]["function"]["parameters"]["properties"]["page"]
    assert set(schema["properties"]) == {
        "counter": {"value_label","start","buttons"}, "none": set(), "records": {"records"}}[state]
    assert "none" in DRAFT_PLUGIN_TOOL.schema["properties"]["page"]["properties"]


async def test_unconfirmed_write_is_not_repeated_or_reported_as_done(env):
    args = {"action": "append", "file": "example", "text": "tea"}
    seen, ledger, messages = await play(env, "drive", [[args], [args], [args]], ["uncertain: response lost"])
    assert seen == [args] and len(ledger) == 1
    assert "uncertain" in next(m["content"] for m in messages if m["role"] == "user")
    assert "Use another tool" not in messages[-1]["content"]


async def test_failed_open_permits_refreshing_a_listing(env):
    query = {"action": "search", "query": "tickets"}
    read = {"action": "read", "message_id": "missing"}
    seen, _, _ = await play(env, "gmail", [[query], [read], [query]], ["[id missing]", "error: stale id", "[id new]"])
    assert seen == [query, read, query]


def test_reused_call_ids_cannot_reassign_old_results():
    from dom.agent import _existing_results

    messages = []
    for name in ("search", "remind"):
        messages.extend([{"role": "assistant", "tool_calls": [call(name, {}, "same")]},
                         {"role": "tool", "tool_call_id": "same", "content": name}])
    assert [(f["name"], r) for f, r in _existing_results(messages, {"search": None, "remind": None})] == [
        ("search", "search"), ("remind", "remind")]


@pytest.mark.parametrize("extra", ["propose_memory_edit", "message_chat"])
@pytest.mark.parametrize("order", ["later", "parallel", "explicit", "history"])
async def test_a_build_does_not_authorise_an_unrequested_card(env, order, extra):
    from dataclasses import replace

    from dom.actions import requested_actions
    from dom.intent import TurnIntent

    seen = []

    async def draft(args, ctx):
        return '{"status":"pending"}'

    async def propose(args, ctx):
        seen.append(args)
        return '{"status":"waiting for the owner"}'

    tools = [Tool(name, "fixture", {"type": "object", "properties": {}}, handler, {"owner_dm"})
             for name, handler in [("draft_plugin", draft), (extra, propose)]]
    calls = [call("draft_plugin", {}, "d"), call(extra, {}, "m")]
    rounds = [calls[::-1]] if order in ("parallel", "history") else [[c] for c in calls]
    script = Script(*[reply(tool_calls=batch) for batch in rounds], reply(content=json.dumps(FINAL)))
    texts = ("Build a tracker for the hikers group",)
    if order == "explicit":
        texts += ("Please remember my favourite colour is teal" if extra == "propose_memory_edit"
                  else "Please message the hikers that work has started",)

    async def intent():
        return TurnIntent(requested_actions(texts[-1]), 0, "jev")

    ctx = replace(ctx_for(env, "owner_dm", OWNER, OWNER), owner_texts=texts)
    # A required local search filters the tools into a separate per-round dictionary.
    if order == "history":
        tools.append(Tool("web_search", "fixture", {"type": "object", "properties": {}}, draft, {"owner_dm"}))
    await run_turn(make_client(script), [], tools, ctx, intent=intent,
                   required_tool=("search", "Check history") if order == "history" else None)
    assert seen == ([{}] if order == "explicit" else [])
    assert (extra in [s["function"]["name"] for s in script.requests[-1]["tools"]]) == (order == "explicit")
    assert len([m for m in script.requests[-1]["messages"] if m["role"] == "tool"]) == 2


@pytest.mark.parametrize("parallel", [True, False])
async def test_one_queued_build_per_plugin_even_if_the_brief_changes(env, parallel):
    first = {"name": "hike_expenses", "brief": "Track expenses"}
    changed = {**first, "brief": "Track each payment and show a total"}
    other = {"name": "trip_notes", "brief": "Collect notes"}
    rounds = [[first, changed, other]] if parallel else [[first], [changed], [other]]
    seen, ledger, messages = await play(env, "draft_plugin", rounds, ['{"status":"queued","id":7}'] * 3)
    assert seen == [first, other]
    assert len(ledger) == 2
    assert any("Duplicate request skipped" in m["content"] for m in messages if m["role"] == "tool")
    assert any("already queued" in m["content"] for m in messages if m["role"] == "user")


async def test_a_refused_build_can_be_corrected_and_a_held_one_is_not_called_queued(env):
    from dom.turn_ledger import HELD_PLUGIN_RESULT

    args = {"name": "hike_expenses"}
    fixed = {**args, "brief": "Track expenses"}
    seen, ledger, messages = await play(env, "draft_plugin", [[args], [fixed], [args]],
                                        ["error: please check the page", HELD_PLUGIN_RESULT, HELD_PLUGIN_RESULT])
    assert seen == [args, fixed]
    assert [e.outcome for e in ledger] == ["refused", "pending"]
    assert not any("already queued" in m["content"] for m in messages if m["role"] == "user")


async def test_pending_memory_card_is_not_recreated(env):
    seen, _, _ = await play(env, "propose_memory_edit", [[{}], [{}]], ['{"status":"waiting for the owner"}'] * 2)
    assert len(seen) == 1


@pytest.mark.parametrize("start", ["draft_plugin", "page_capabilities", "start_desktop_task"])
@pytest.mark.parametrize("extra", ["remind", "between_chats"])
@pytest.mark.parametrize("order", ["later", "parallel", "requested", "resume", "write"])
async def test_task_does_not_request_reminders_or_rules(env, start, extra, order):
    from dataclasses import replace
    from types import SimpleNamespace

    from dom.actions import requested_actions
    from dom.intent import TurnIntent

    seen = []

    async def task(args, ctx):
        return '{"status":"queued"}'

    async def other(args, ctx):
        seen.append(args)
        return '{"id":"r1","status":"active","when":"2026-12-20T12:00:00"}'

    tools = [Tool(name, "test", {"type": "object", "properties": {}}, handler, {"owner_dm"})
             for name, handler in [(start, task), (extra, other)]]
    texts = ("Make a shared counter for the reading club",)
    if order == "requested":
        texts += ("Remind me tomorrow at noon" if extra == "remind" else "Stop pinging me from the reading club",)

    async def intent():
        return TurnIntent(requested_actions(texts[-1]), int(extra == "remind" and order == "requested"), "jev")

    ctx = replace(ctx_for(env, "owner_dm", OWNER, OWNER), owner_texts=texts, app=SimpleNamespace(owner_id=OWNER))
    first = call(start, {}, "t")
    args = {"action": "list"}
    if order in ("requested", "write", "parallel"):
        args = {"action": "add", "effect": "never"} if extra == "between_chats" else {"action": "create"}
    second = call(extra, args, "r")
    messages = []
    rounds = [[first], [second]]
    if order == "parallel":
        rounds = [[second, first]]
    elif order == "resume":
        messages = [{"role": "assistant", "tool_calls": [first]},
                    {"role": "tool", "tool_call_id": "t", "content": '{"status":"queued"}'}]
        rounds = [[second]]
    script = Script(*[reply(tool_calls=batch) for batch in rounds], reply(content=json.dumps(FINAL)))
    await run_turn(make_client(script), messages, tools, ctx, intent=intent)
    assert seen == ([args] if order == "requested" else [])
    assert (extra in [s["function"]["name"] for s in script.requests[-1]["tools"]]) == (order == "requested")
    assert len([m for m in script.requests[-1]["messages"] if m["role"] == "tool"]) == 2
