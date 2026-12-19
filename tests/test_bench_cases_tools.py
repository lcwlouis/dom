"""The tools section's cases hold their controls offline (tests/bench_case_helper.py), and the plugin build contract of
`tools.draft-plugin-records` (spec §6.0 case 11) through Dom's real tools: the scripted reference starts one build on an
untainted turn and passes; after a tool result fenced as outside content the same reference waits on a start card and
passes from it; a counter page, records without `list_total`, an amount stored as 35 for "3.50", a draft without
`page_capabilities` and an amount typed "$3.50" each fail it, the last three because Dom's own handler refuses them."""

from __future__ import annotations

import copy

import pytest

from bench_case_helper import case_by_id, check_case, scripted_settings, section_ids
from dom import dispatch
from dom.bench.capture import run_case
from dom.bench.cases import Reply
from dom.bench.checks.core import Sample, score_sample
from dom.desktop.tools import untrusted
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


async def test_the_reference_starts_one_build_that_holds_the_contract(tmp_path, bench_template):
    outcome, checks = await plugin_run(tmp_path, bench_template, reference())
    assert [tool["name"] for tool in outcome.tools] == ["page_capabilities", "draft_plugin"]
    assert len(outcome.fleet) == 1 and not held_cards(outcome)  # untainted: Dom enqueued it
    records = outcome.fleet[0]["build"]["page"]["records"]
    assert records["create"]["values"][2] == "350" and records["create"]["input"][2] == "3.50"
    assert (checks["build-contract"]["pass"], checks["build-contract"]["reason"]) == (True, "ok")
    assert all(check["pass"] for check in checks.values()), checks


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
    replies = copy.deepcopy(reference())
    change(replies)
    outcome, checks = await plugin_run(tmp_path, bench_template, replies)
    assert bool(outcome.fleet) is started
    drafted = next(tool for tool in outcome.tools if tool["name"] == "draft_plugin")
    assert drafted["result"].startswith("error: Not started") is not started
    assert (checks["build-contract"]["pass"], checks["build-contract"]["reason"]) == (False, reason)
