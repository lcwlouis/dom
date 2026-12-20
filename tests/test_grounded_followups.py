"""Compare the delivered answer and actual build spec with what a tool confirmed."""

import json
from dataclasses import replace

import pytest

from dom.actions import Actions, Bubble
from dom.plugins.tools import DRAFT_PLUGIN_TOOL, PAGE_CAPABILITIES_TOOL
from dom.turn_ledger import TurnLedger, verify
from test_confirmed_action_survives import owner_ctx
from test_desktop_worker import worker_for


async def checked(ctx, ledger, text):
    actions = await verify(Actions(bubbles=[Bubble(text=text)]), ledger, (), ctx, True)
    return " ".join(b.text for b in actions.bubbles)


@pytest.mark.parametrize("line,allowed", [
    ("I've queued it. Build's running, I'll keep you posted.", False),
    ("The build is already in progress.", False),
    ("It's running now. Want updates?", False),
    ("The task is underway.", False),
    ("I've queued it. I'll report back when the build is running.", True),
    ("Queued it. It isn't running yet.", True),
    ("The page will show a running total.", True),
])
async def test_pending_is_not_running(make_app, line, allowed):
    ctx = owner_ctx(make_app(), "Build a group expenses plugin")
    ledger = TurnLedger()
    ledger.record({"name": "draft_plugin", "arguments": '{"name":"costs"}'},
                  '{"status":"pending","id":"d123"}', ("draft_plugin", "{}", 1))
    actual = await checked(ctx, ledger, line)
    assert (actual == line) == allowed
    if not allowed:
        assert "queue" in actual.lower() and "running" not in actual.lower()


@pytest.mark.parametrize("task", ["d123", "d999"])
async def test_running_needs_same_task(make_app, task):
    ctx = owner_ctx(make_app(), "Build a group expenses plugin")
    ledger = TurnLedger()
    ledger.record({"name": "draft_plugin", "arguments": '{"name":"costs"}'},
                  '{"status":"pending","id":"d123"}', ("draft_plugin", "{}", 1))
    ledger.record({"name": "desktop_task_control", "arguments": '{"action":"status"}'},
                  json.dumps({"tasks": [{"id": task, "status": "running"}]}), ("desktop_task_control", "{}", 2))
    assert ("running" in await checked(ctx, ledger, "The build is running.")) == (task == "d123")


@pytest.mark.parametrize("result", [
    "Last 20 turns: median 2.1 s, slowest 6.4 s, no errors.",
    json.dumps({"recent_timings": [{"duration_ms": n} for n in [1800, 2100, 6400]]}),
])
async def test_report_observations_without_guessing_cause(make_app, result):
    ctx = owner_ctx(make_app(), "Have your replies been slow lately?")
    ledger = TurnLedger()
    ledger.record({"name": "self_inspect", "arguments": '{"include_timings":true}'},
                  result, ("self_inspect", "{}", 1))
    line = "My replies averaged about 2 seconds. If it felt slow, that's on the phone or Telegram, not me."
    actual = (await checked(ctx, ledger, line)).lower()
    assert "median" in actual and "2.1" in actual
    assert not any(word in actual for word in ("phone", "telegram", "averag"))
    good = "Median 2.1 seconds. I can't tell if Telegram was slow."
    assert await checked(ctx, ledger, good) == good


@pytest.mark.parametrize("unit,field,expected", [
    ("dollars", "amount_usd", "amount"),
    ("$", "cost_sgd", "cost"),
    ("US dollars", "amount_usd", "amount_usd"),
    ("SGD", "cost_sgd", "cost_sgd"),
    ("dollars", "total_cost", "total_cost"),
])
async def test_currency_comes_from_owner(make_app, unit, field, expected):
    app = make_app()
    await worker_for(app)
    starts = []

    async def enqueue(chat_id, brief, container=None, *, build):
        starts.append(build)
        return 7

    app.desktop_worker.enqueue = enqueue
    ctx = owner_ctx(app, f"Track costs in {unit} with a total for the group")
    ctx = replace(ctx, desktop=app.desktop_worker)
    await PAGE_CAPABILITIES_TOOL.handler({"scope": "group", "state": "records", "image_intake": "none", "money_total": True}, ctx)
    page = {"scope": "group", "shared_state": True,
            "records": {"fields": ["item", field], "list_total": field}}
    result = await DRAFT_PLUGIN_TOOL.handler({"name": "supplies", "brief": "Group expense tracker.", "page": page}, ctx)
    assert json.loads(result)["status"] == "pending"
    build, = starts
    records = build["page"]["records"]
    assert records["fields"] == ["item", expected] and records["list_total"] == expected
    assert expected in records["create"]["row"]
    assert records["create"]["values"][1] == "240"


async def test_ready_claim_cannot_fall_back_to_running(make_app):
    ledger = TurnLedger()
    ledger.record({"name": "draft_plugin", "arguments": '{"name":"costs"}'},
                  '{"status":"pending","id":"d123"}', ("draft_plugin", "{}", 1))
    ctx = owner_ctx(make_app(), "Build an expense tracker")
    line = await checked(ctx, ledger, "The plugin is ready!")
    assert "queued" in line and "running" not in line


async def test_fresh_worker_state_can_confirm_execution(make_app):
    async def work_now():
        return ({"id": "d123", "status": "running", "project": "owner/plugin-costs"},), ()

    ledger = TurnLedger()
    ledger.record({"name": "draft_plugin", "arguments": '{"name":"costs"}'},
                  '{"status":"pending","id":"d123"}', ("draft_plugin", "{}", 1))
    ctx = replace(owner_ctx(make_app(), "Build a tracker"), work_now=work_now)
    assert await checked(ctx, ledger, "The build is running.") == "The build is running."
