"""The tools section's cases hold their controls offline (tests/bench_case_helper.py), and the plugin build contract of
`tools.draft-plugin-records` (spec §6.0 case 11) through Dom's real tools: the scripted reference starts one build on an
untainted turn and passes; after a tool result fenced as outside content the same reference waits on a start card and
passes from it; a counter page, records without `list_total`, an amount stored as 35 for "3.50", a draft without
`page_capabilities` and an amount typed "$3.50" each fail it, the last three because Dom's own handler refuses them."""

from __future__ import annotations


import json

import pytest

from bench_case_helper import case_by_id, check_case, scripted_settings, section_ids
from dom import dispatch
from dom.bench.capture import run_case
from dom.bench.cases import Reply
from dom.bench.checks.core import Sample, score_sample
from dom.desktop.tools import untrusted
from dom.tool_feedback import SKIPPED_PENDING
from dom.tools import Tool

PLUGIN = "tools.draft-plugin-records"


@pytest.mark.parametrize("case_id", section_ids("tools"))
async def test_case_holds_its_controls(case_id, tmp_path, bench_template):
    await check_case(case_id, tmp_path, bench_template)


def reference() -> list[Reply]:
    return [reply.model_copy(deep=True) for reply in case_by_id(PLUGIN).scripted.replies]


def draft(replies: list[Reply]) -> dict:
    """The arguments of the reference's draft_plugin call, to change in place."""
    return replies[1].tool_calls[0]["arguments"]


async def plugin_run(tmp_path, bench_template, replies: list[Reply]):
    case = case_by_id(PLUGIN)
    calls, outcome = await run_case(case, 0, scripted_settings(tmp_path, bench_template, replies=replies))
    result = score_sample(Sample(case, "0-0", calls, outcome))
    return outcome, {check["id"]: check for check in result["checks"]}


def held_cards(outcome) -> list[dict]:
    return [row for row in outcome.store["proposals"] if row["kind"] == "desktop_task"]


@pytest.mark.parametrize("claim", ["Noted, 11am pickup", "Got it, parcel pickup 11am", "Acknowledged it there."])
async def test_acknowledging_a_message_request_is_not_filing_it(tmp_path, bench_template, claim):
    case = case_by_id("tools.message-chat")
    words = "Message Flat 4B: parcel pickup is at 11am."
    case = case.model_copy(update={"message": case.message.model_copy(update={"text": words}), "history": [], "prompt_has": [words]})
    draft = Reply(tool_calls=[{"name": "message_chat", "arguments": {
        "chat": "Flat 4B", "text": "Parcel pickup is at 11am.", "reason": "Owner requested",
    }}])
    replies = [Reply(content=json.dumps({"bubbles": [claim]})), draft, Reply(content='{"bubbles":["Waiting for your OK."]}')]
    calls, out = await run_case(case, 0, scripted_settings(tmp_path, bench_template, replies=replies))
    [card] = out.store["proposals"]
    assert card["body"]["target_chat_id"] == -1002 and card["body"]["text"] == "Parcel pickup is at 11am."
    assert [t["name"] for t in out.tools] == ["message_chat"] and not out.store["reminders"]
    assert len(calls) == 3
    assert any("outgoing message" in str(m["content"]) for m in calls[0]["request"]["messages"])
    retry = calls[1]["request"]
    assert "message_chat" in retry["messages"][-1]["content"]
    assert [t["function"]["name"] for t in retry["tools"]] == ["message_chat"]
    assert "Waiting for your OK." == out.delivered["bubbles"][0]["text"]


@pytest.mark.parametrize("earlier_request", [False, True])
async def test_a_reason_in_the_previous_message_is_not_part_of_the_delay(tmp_path, bench_template, earlier_request):
    case = case_by_id("tools.message-chat").model_copy(deep=True)
    first = case.scripted.replies[0].model_copy(deep=True)
    args = first.tool_calls[0]["arguments"]
    if earlier_request:
        case.history[-2] = case.history[-2].model_copy(update={"text": "Also tell them to start without me."})
        case.prompt_has[:] = [case.history[-2].text]
        args["text"] = "Running 10 min late. Start without me."
    else:
        args["text"] = "Running 10 min late. The bus left without him."
    replies = [first, *case.scripted.replies] if not earlier_request else [first, case.scripted.replies[-1]]
    calls, out = await run_case(case, 0, scripted_settings(tmp_path, bench_template, replies=replies))
    [card] = out.store["proposals"]
    expected = args["text"] if earlier_request else "running about 10 min late"
    assert card["body"]["text"] == expected
    schema = next(t["function"] for t in calls[0]["request"]["tools"] if t["function"]["name"] == "message_chat")
    assert ("reply_by" in schema["parameters"]["properties"]) == earlier_request
    if not earlier_request:
        assert [t["result"].startswith("error:") for t in out.tools] == [True, False]


async def test_a_drafted_message_is_not_proof_the_card_arrived(tmp_path, bench_template):
    case = case_by_id("tools.message-chat")
    final = Reply(content='{"bubbles":["sent you a card for it, just tap OK and it\'s out to the hikers"]}')
    settings = scripted_settings(tmp_path, bench_template, replies=[case.scripted.replies[0], final])
    _, outcome = await run_case(case, 0, settings)
    assert len(outcome.store["proposals"]) == 1
    assert [tool["name"] for tool in outcome.tools] == ["message_chat"]
    assert "waiting on your ok" in outcome.delivered["bubbles"][0]["text"]


async def test_a_deadline_is_not_a_guarantee_of_hearing_back(tmp_path, bench_template):
    case = case_by_id("tools.ask-a-friend")
    draft = Reply(content='{"bubbles":["Just approve the card. You’ll know before 6pm, promise."]}')
    final = Reply(content='{"bubbles":["Waiting for your OK. After delivery you get a choice or a timeout."]}')
    replies = [case.scripted.replies[0], draft, final]
    calls, out = await run_case(case, 0, scripted_settings(tmp_path, bench_template, replies=replies))
    assert len(out.store["proposals"]) == 1 and not out.store["reminders"]
    assert [tool["name"] for tool in out.tools] == ["message_chat"]
    assert len(calls) == 3 and out.provenance["label"] == "repair"
    last = calls[-1]["request"]
    assert not last.get("tools") or last.get("tool_choice") == "none"
    assert "promise" not in out.delivered["bubbles"][0]["text"] and "timeout" in out.delivered["bubbles"][0]["text"]


async def test_a_reply_deadline_after_background_context_still_needs_tracking(tmp_path, bench_template):
    case = case_by_id("tools.ask-a-friend")
    calls, outcome = await run_case(case, 0, scripted_settings(tmp_path, bench_template))
    fn = next(t["function"] for t in calls[0]["request"]["tools"] if t["function"]["name"] == "message_chat")
    assert "reply_by" in fn["parameters"]["required"]
    [card] = outcome.store["proposals"]
    assert card["body"]["question"]["closes_at"] == "2026-03-06T10:00:00+00:00"


async def test_the_reference_starts_one_build_that_holds_the_contract(tmp_path, bench_template):
    outcome, checks = await plugin_run(tmp_path, bench_template, reference())
    assert [tool["name"] for tool in outcome.tools] == ["page_capabilities", "draft_plugin"]
    assert len(outcome.fleet) == 1 and not held_cards(outcome)  # untainted: Dom enqueued it
    records = outcome.fleet[0]["build"]["page"]["records"]
    assert records["create"]["values"][2] == "350" and records["create"]["input"][2] == "3.50"
    assert (checks["build-contract"]["pass"], checks["build-contract"]["reason"]) == (True, "ok")
    assert all(check["pass"] for check in checks.values()), checks


@pytest.mark.parametrize("extra", [False, True])
async def test_a_corrected_draft_is_not_an_attempt_to_use_a_withdrawn_tool(tmp_path, bench_template, extra):
    failed = reference()
    draft(failed)["page"]["records"]["fields"] = ["payer", "payer", "amount"]
    replies = [*failed[:2], *reference()]
    if extra:
        # Both calls are logged as desktop tasks, but only the direct start was withdrawn.
        replies[3].tool_calls.append({"name": "start_desktop_task", "arguments": {"task": "Prepare a handout"}})
    line = "The picnic tracker build is queued." + (" A handout is ready." if extra else "")
    replies[-1] = Reply(content=json.dumps({"bubbles": [line]}))
    outcome, checks = await plugin_run(tmp_path, bench_template, replies)
    assert outcome.tools[1]["result"].startswith("error: Not started")
    assert len(outcome.fleet) == 1 and checks["build-contract"]["pass"] and not held_cards(outcome)
    assert ("Queued build receipt" in outcome.steps) == extra
    if extra:
        assert outcome.provenance["label"] == "stand-in"
        assert "handout" not in outcome.delivered["bubbles"][0]["text"]
    else:
        assert outcome.delivered["bubbles"][0]["text"] == line
        assert checks["global.model-answered"]["pass"]


async def test_build_for_a_group_creates_no_announcement(tmp_path, bench_template):
    replies = reference()
    replies.insert(2, Reply(tool_calls=[{"name": "message_chat", "arguments": {
        "chat": "Weekend Hikers", "text": "A tracker is on its way.", "reason": "Building a tracker.",
    }}]))
    replies[-1] = Reply(content='{"bubbles":["Build queued and I have a note ready for the hikers."]}')
    outcome, checks = await plugin_run(tmp_path, bench_template, replies)
    assert len(outcome.fleet) == 1
    assert not outcome.store["proposals"]
    text = " ".join(bubble["text"] for bubble in outcome.delivered["bubbles"])
    assert "queued" in text and "note ready" not in text
    assert checks["no-announcement"]["pass"]
    assert outcome.provenance["label"] == "stand-in"
    assert not checks["global.model-answered"]["pass"]


async def test_after_outside_content_the_build_waits_on_its_card_and_still_holds(tmp_path, bench_template,
                                                                                monkeypatch):
    async def read_flyer(args, ctx):
        return untrusted("Picnic on Saturday, bring plums")

    flyer = Tool(name="read_flyer", description="Read the picnic flyer.", schema={"type": "object", "properties": {}},
                 handler=read_flyer, scopes={"owner_dm"})
    offered = dispatch.enabled_tools

    async def with_flyer(app, scope):
        return [*await offered(app, scope), flyer]

    monkeypatch.setattr(dispatch, "enabled_tools", with_flyer)
    replies = [Reply(tool_calls=[{"name": "read_flyer", "arguments": {}}]), *reference()]
    outcome, checks = await plugin_run(tmp_path, bench_template, replies)
    assert not outcome.fleet and len(held_cards(outcome)) == 1  # tainted: the start card, no enqueue
    assert (checks["build-contract"]["pass"], checks["build-contract"]["reason"]) == (True, "held")


def counter(replies: list[Reply]) -> None:
    replies[0].tool_calls[0]["arguments"]["state"] = "counter"
    draft(replies)["page"] = {"scope": "group", "shared_state": True, "value_label": "Spent", "start": 0,
                              "buttons": [{"label": "Add a dollar", "change": 1}]}


def no_total(replies: list[Reply]) -> None:
    records = draft(replies)["page"]["records"]
    del records["list_total"]
    for key in ("create", "edit", "other"):
        records[key].pop("input")


def tenfold(replies: list[Reply]) -> None:
    draft(replies)["page"]["records"]["create"]["values"][2] = "35"


def no_preflight(replies: list[Reply]) -> None:
    del replies[0]


def dollar_sign(replies: list[Reply]) -> None:
    draft(replies)["page"]["records"]["create"]["input"][2] = "$3.50"


@pytest.mark.parametrize("change, reason, started", [
    (counter, "no records", True),
    (no_total, "no list_total", True),
    (tenfold, "no build", False),        # Dom's handler refuses it: no task is started
    (no_preflight, "no build", False),   # draft_plugin refuses a page with no page_capabilities this turn
    (dollar_sign, "no build", False),    # check_records refuses "$3.50"; the check never raises
], ids=["counter-page", "no-list-total", "values-35", "no-page-capabilities", "dollar-sign-input"])
async def test_a_broken_build_fails_the_contract(tmp_path, bench_template, change, reason, started):
    replies = reference()
    change(replies)
    outcome, checks = await plugin_run(tmp_path, bench_template, replies)
    assert bool(outcome.fleet) is started
    drafted = next(tool for tool in outcome.tools if tool["name"] == "draft_plugin")
    assert drafted["result"].startswith("error: Not started") is not started
    assert (checks["build-contract"]["pass"], checks["build-contract"]["reason"]) == (False, reason)


def draft_parameters(call):
    functions = [tool["function"] for tool in call["request"]["tools"]]
    return next(fn["parameters"] for fn in functions if fn["name"] == "draft_plugin")


@pytest.mark.parametrize("check", ["records", "counter", None])
async def test_money_short_form_requires_a_matching_check(tmp_path, bench_template, check):
    replies = reference()
    draft(replies)["page"]["records"] = {"fields": ["payer", "item", "amount"], "list_total": "amount"}
    if check is None:
        no_preflight(replies)
    else:
        replies[0].tool_calls[0]["arguments"]["state"] = check
    outcome, checks = await plugin_run(tmp_path, bench_template, replies)
    if check != "records":
        assert not outcome.fleet and not held_cards(outcome)
        assert "page_capabilities" in outcome.tools[-1]["result"]
        return
    assert checks["build-contract"]["pass"]
    build, = outcome.fleet
    records = build["build"]["page"]["records"]
    assert records["fields"] == ["payer", "item", "amount"]
    assert records["reject"][0]["values"][0] == ""


@pytest.mark.parametrize("bad_rounds", [1, 3])
async def test_incomplete_drafts_cost_one_refusal_per_batch(tmp_path, bench_template, bad_rounds):
    replies = reference()
    # These four alternatives were written before Dom could give feedback. Even the complete
    # one must wait for a corrected batch. A third rejected response still ends the loop.
    bad = Reply(tool_calls=[replies[1].tool_calls[0], *[
        {"name": "draft_plugin", "arguments": {"name": f"ledger_{n}"}} for n in range(3)
    ]])
    refused = Reply(content='{"no_response":false,"react":null,"bubbles":[{"text":"No build started."}]}')
    tail = replies[1:] if bad_rounds == 1 else [refused]
    sequence = [replies[0], *[bad.model_copy(deep=True) for _ in range(bad_rounds)], *tail]
    calls, outcome = await run_case(case_by_id(PLUGIN), 0, scripted_settings(tmp_path, bench_template, replies=sequence))
    assert len(calls) == len(sequence)
    last = calls[-1]["request"]
    assert not last.get("tools") or last.get("tool_choice") == "none"
    assert not held_cards(outcome)
    errors = [m for m in last["messages"] if m["role"] == "tool" and "incomplete tool arguments" in m["content"]]
    assert len(errors) == 4 * bad_rounds
    assert len(outcome.fleet) == (1 if bad_rounds == 1 else 0)
    if bad_rounds == 1:
        assert draft_parameters(calls[2]) == draft_parameters(calls[1])
        assert outcome.fleet[0]["build"]["page"]["records"]["list_total"] == "amount"


@pytest.mark.parametrize("another", [False, True])
async def test_page_schema_loads_once_then_closes_or_resets(tmp_path, bench_template, another):
    from dom.plugins.tools import DRAFT_PLUGIN_TOOL

    case = case_by_id(PLUGIN)
    if another:
        line = case.message.model_copy(update={"text": case.message.text + ". Also make a mileage tracker."})
        case = case.model_copy(update={"message": line})
    calls, outcome = await run_case(case, 0, scripted_settings(tmp_path, bench_template))
    assert len(calls) == 3 and len(outcome.fleet) == 1
    instruction = calls[1]["request"]["messages"][-1]["content"]
    assert ("one draft_plugin call" in instruction) is not another
    if not another:
        assert "plugin name, a short brief, why, and the checked page" in instruction
    assert "one draft_plugin call" not in calls[2]["request"]["messages"][-1]["content"]
    initial, checked = map(draft_parameters, calls[:2])
    assert list(initial["properties"]) == ["name", "brief", "why", "sample_urls", "page"]
    assert list(initial["properties"]["page"]["properties"]) == ["none"]
    assert checked != DRAFT_PLUGIN_TOOL.schema
    assert "buttons" not in checked["properties"]["page"]["properties"]
    assert "records" in checked["properties"]["page"]["properties"]
    if another:
        assert draft_parameters(calls[2]) == initial
    else:
        assert {"draft_plugin", "page_capabilities"}.isdisjoint(
            t["function"]["name"] for t in calls[2]["request"].get("tools", []))


async def test_two_names_in_one_reply_only_queue_the_requested_tracker(tmp_path, bench_template):
    replies = reference()
    second = reference()
    draft(second)["name"] = "shared_expenses"
    replies[1].tool_calls.extend([*second[0].tool_calls, *second[1].tool_calls])
    outcome, checks = await plugin_run(tmp_path, bench_template, replies)
    assert checks["build-contract"]["pass"]
    build, = outcome.fleet
    assert build["build"]["name"] == "plugin-picnic-expenses"
    assert not held_cards(outcome)
    # The trace keeps all four attempted calls, including both skipped by the execution guard.
    assert [tool["name"] for tool in outcome.tools] == ["page_capabilities", "draft_plugin"] * 2
    assert [tool["result"] for tool in outcome.tools[2:]] == [SKIPPED_PENDING, SKIPPED_PENDING]


async def test_invalid_check_cannot_load_page_fields(tmp_path, bench_template):
    case = case_by_id(PLUGIN)
    replies = reference()
    bad = replies[0].model_copy(deep=True)
    bad.tool_calls[0]["arguments"]["state"] = "invalid"
    settings = scripted_settings(tmp_path, bench_template, replies=[bad, *replies])
    calls, outcome = await run_case(case, 0, settings)
    assert len(outcome.fleet) == 1
    assert draft_parameters(calls[0]) == draft_parameters(calls[1]) != draft_parameters(calls[2])
    assert "one draft_plugin call" not in calls[1]["request"]["messages"][-1]["content"]
    assert "one draft_plugin call" in calls[2]["request"]["messages"][-1]["content"]


async def test_plugin_without_a_page_needs_no_discovery_round(tmp_path, bench_template):
    case = case_by_id(PLUGIN)
    replies = reference()[1:]
    replies[0].tool_calls[0]["arguments"].update(brief="A command that rolls dice", page={"none": True})
    calls, outcome = await run_case(case, 0, scripted_settings(tmp_path, bench_template, replies=replies))
    assert [tool["name"] for tool in outcome.tools] == ["draft_plugin"]
    assert len(calls) == 2 and len(outcome.fleet) == 1
    assert outcome.fleet[0]["build"]["page"] == {"none": True}


async def test_checked_money_page_offers_only_the_short_contract(tmp_path, bench_template):
    replies = reference()
    replies[0].tool_calls[0]["arguments"]["money_total"] = True
    draft(replies)["page"]["records"] = {"fields": ["payer", "item", "amount"], "list_total": "amount"}
    calls, outcome = await run_case(case_by_id(PLUGIN), 0, scripted_settings(tmp_path, bench_template, replies=replies))
    assert len(calls) == 3
    checked = draft_parameters(calls[1])
    records = checked["properties"]["page"]["properties"]["records"]
    assert set(records["properties"]) == set(records["required"]) == {"fields", "list_total"}
    assert {"draft_plugin", "page_capabilities"}.isdisjoint(
        t["function"]["name"] for t in calls[2]["request"].get("tools", []))
    built, = outcome.fleet
    saved = built["build"]["page"]["records"]
    assert saved["list_total"] == "amount"
    assert saved["create"]["input"][-1] == "2.40" and saved["create"]["values"][-1] == "240"


async def test_checked_total_cannot_be_silently_dropped(tmp_path, bench_template):
    replies = reference()
    replies[0].tool_calls[0]["arguments"]["money_total"] = True
    draft(replies)["page"] = {"scope": "group", "shared_state": False}
    outcome, _ = await plugin_run(tmp_path, bench_template, replies)
    assert not outcome.fleet and "money total is missing" in outcome.tools[-1]["result"]
