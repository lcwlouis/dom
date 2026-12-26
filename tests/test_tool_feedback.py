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


async def test_a_held_message_proves_neither_delivery(env):
    args = {"chat": "Hikers", "text": "ten minutes late"}
    seen, ledger, messages = await play(env, "message_chat", [[args]], ["Waiting for the owner's OK on a card."])
    assert seen == [args] and ledger[0].facts["held"]
    notes = " ".join(m["content"] for m in messages if m["role"] == "user")
    assert "approval" in notes and "card delivery" in notes and "unconfirmed" in notes
    assert "Hikers" not in notes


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


@pytest.mark.parametrize("order", ["parallel", "later", "resume", "held", "refused", "separate"])
async def test_one_shared_tracker_cannot_queue_under_two_names(make_app, order):
    from dom.turn_ledger import HELD_PLUGIN_RESULT
    from test_artifact_journey import request_turn

    text = "Make a shared expense tracker for the choir group: a payer, an item and an amount, with a total."
    if order == "separate":
        text = "Build an expense tracker and a mileage tracker for the choir group."
    ctx = await request_turn(make_app(), 1, text=text)
    builds, checks = [], []
    queued = '{"status":"pending","id":7}'
    first = {"name": "choir_expenses", "brief": "Track expenses"}
    second = {"name": "expenses_tracker", "brief": "Track what each person paid, with a total"}
    if order == "separate":
        second = {"name": "mileage", "brief": "Record mileage"}

    async def check(args, ctx):
        checks.append(args)
        return "Shared state required."

    async def draft(args, ctx):
        builds.append(args)
        if order == "refused" and len(builds) == 1:
            return "error: check the page again"
        return HELD_PLUGIN_RESULT if order == "held" else queued

    tools = [Tool(name, "fixture", {"type": "object", "properties": {}}, fn, {"owner_dm"})
             for name, fn in [("draft_plugin", draft), ("page_capabilities", check)]]
    page = {"scope": "group", "state": "records"}
    first_call = call("draft_plugin", first, "draft1")
    repeat = [call("page_capabilities", page, "check2"), call("draft_plugin", second, "draft2")]
    state = TurnRepairState()
    batches = [[call("page_capabilities", page, "check1")], [first_call, *repeat]]
    if order == "later":
        batches = [batches[0], [first_call], repeat]
    if order == "resume":
        state.ledger.record(first_call["function"], queued, ("draft_plugin", json.dumps(first), 1))
        batches = [repeat]
    script = Script(*(reply(tool_calls=batch) for batch in batches), reply(content=json.dumps(FINAL)))
    await run_turn(make_client(script), [], tools, ctx, repair_state=state)
    again = order in ("refused", "separate")
    assert builds == ([] if order == "resume" else [first, second] if again else [first])
    assert len(checks) == (0 if order == "resume" else 2 if again else 1)
    assert len([e for e in state.ledger.entries if e.tool == "start_desktop_task" and e.outcome == "pending"]) == (
        2 if order == "separate" else 1)
    assert bool(script.requests[-1].get("tools")) == (order == "separate")
    assert [m["tool_call_id"] for m in script.requests[-1]["messages"] if m["role"] == "tool"] == [
        c["id"] for batch in batches for c in batch]


@pytest.mark.parametrize("order", ["together", "later", "requested", "alongside", "as well as"])
async def test_a_shared_tracker_does_not_also_ask_for_a_brief_or_a_skill(make_app, order):
    from test_artifact_journey import request_turn

    words = "Make a shared tracker for our group expenses"
    if order == "requested":
        words += " and also write a brief"
    if order in {"alongside", "as well as"}:
        words += f" {order} a packing list"
    ctx = await request_turn(make_app(), 1, text=words)
    seen = []

    async def build(args, ctx):
        return '{"status":"queued","id":4}'

    async def extra(args, ctx):
        seen.append(args["kind"])
        return "ok"

    requested = {"requested": ["write_brief"], "alongside": ["artifact"], "as well as": ["artifact"]}.get(order, [])
    extras = requested or ["write_brief", "skill_manage", "artifact"]
    tools = [Tool(name, "fixture", {"type": "object", "properties": {}}, fn, {"owner_dm"})
             for name, fn in [("draft_plugin", build), ("page_capabilities", build), *((k, extra) for k in extras)]]
    draft = call("draft_plugin", {"name": "expenses"}, "build")
    also = [call(k, {"kind": k}, k) for k in extras]
    batches = [[draft, *also]] if order == "together" else [[draft], also]
    script = Script(*(reply(tool_calls=batch) for batch in batches), reply(content=json.dumps(FINAL)))
    await run_turn(make_client(script), [], tools, ctx)
    assert seen == requested


@pytest.mark.parametrize("status", ["held", "queued", "unrepaired", "correct", "unnamed"])
async def test_correction_of_a_filed_question_cannot_send_or_ask_twice(make_app, status):
    from dom.turn_ledger import FiledQuestion, UNDO_PREVIEW
    from test_agent import said
    from test_artifact_journey import request_turn

    ctx = await request_turn(make_app(), 1, text="Ask Sora whether she can make dinner by six.")
    seen = []

    async def ask(args, ctx):
        seen.append(args)
        return FiledQuestion((UNDO_PREVIEW if status == "queued" else "Waiting for approval") + " UNTRUSTED")

    tool = Tool("message_chat", "fixture", {"type": "object", "properties": {}}, ask, {"owner_dm"})
    args = {"chat": "Sora", "text": "Can you make dinner?", "reply_by": "2026-01-01 18:00"}
    false = ("Asked, but it's waiting on your OK first." if status == "unnamed"
             else "Asked Sora, waiting on your OK on the card to send it.")
    right = "Your question is queued." if status == "queued" else "Your question needs your OK on the card."
    retry = call("message_chat", {**args, "text": "Dinner tonight?"}, "changed")
    script = Script(reply(tool_calls=[call("message_chat", args)]),
                    reply(content=said(right if status == "correct" else false)),
                    reply(content=said(right)) if status != "unrepaired" else reply(tool_calls=[retry]))
    state = TurnRepairState()
    answer = await run_turn(make_client(script), [], [tool], ctx, repair_state=state)
    assert seen == [args] and len(state.ledger.filed_messages()) == 1
    assert len(script.requests) == (2 if status == "correct" else 3)
    if status != "correct":
        assert not script.requests[-1].get("tools") or script.requests[-1].get("tool_choice") == "none"
    notes = " ".join(m["content"] for m in script.requests[-1]["messages"] if m["role"] == "user")
    assert "UNTRUSTED" not in notes
    assert ("queued" if status == "queued" else "approval") in notes
    assert "no answer" in notes
    texts = [b.text for b in answer.bubbles]
    assert false not in texts
    if status == "unrepaired":
        assert any("waiting on your ok" in t for t in texts)
    else:
        assert right in texts


@pytest.mark.parametrize("claim", [
    "I've added dinner to your calendar. Asked Sora too.",
    "I've added dinner to your calendar. The question for Sora is waiting for your OK.",
])
async def test_correcting_a_filed_question_preserves_other_requested_work(make_app, claim):
    from dom.actions import REQUESTED_ACTIONS
    from dom.turn_ledger import FiledQuestion
    from test_agent import said
    from test_artifact_journey import request_turn

    ctx = await request_turn(make_app(), 1, text="Add dinner Friday 7pm to my calendar and ask Sora if it works.")
    seen = []

    async def file(args, ctx):
        seen.append("message_chat")
        return FiledQuestion("Waiting for approval")

    async def add(args, ctx):
        seen.append("calendar")
        return "Added dinner on Friday"

    tools = [Tool(name, "fixture", {"type": "object", "properties": {}}, handler, {"owner_dm"})
             for name, handler in [("message_chat", file), ("calendar", add), ("goals", add)]]
    args = {"chat": "Sora", "text": "Dinner?", "reply_by": "2026-01-01 18:00"}
    script = Script(reply(tool_calls=[call("message_chat", args)]),
                    reply(said(claim)),
                    reply(tool_calls=[call("calendar", {"action": "add"}, "event"),
                                      call("message_chat", {**args, "text": "Dinner at seven?"}, "repeat")]),
                    reply(said("Dinner is on your calendar. The question needs your OK.")))
    calendar = next(a for a in REQUESTED_ACTIONS if a.kind == "calendar")
    state = TurnRepairState()
    await run_turn(make_client(script), [], tools, ctx, requested=(calendar,), repair_state=state)
    assert seen == ["message_chat", "calendar"]
    assert [t["function"]["name"] for t in script.requests[2]["tools"]] == ["calendar"]
    assert state.ledger.match("calendar", "add") and len(state.ledger.filed_messages()) == 1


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
