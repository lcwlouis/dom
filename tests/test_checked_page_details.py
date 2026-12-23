"""Only details not already bound by the single-use page check need cross the model boundary."""

import json
from dataclasses import replace

import pytest

from dom.turn_tools import turn_schemas
from dom.plugins import draft_stream, tools
from test_artifact_journey import request_turn
from test_desktop_worker import worker_for
from tghelpers import OWNER

BASE = {"name": "chores", "brief": "A list for our flat"}
CHECK = {"scope": "group", "state": "records", "image_intake": "none", "money_total": True}
MONEY = {"records": {"fields": ["item", "amount"], "list_total": "amount"}}
COUNTER = {"value_label": "Score", "buttons": [{"label": "One", "change": 1}], "start": 0}


async def setup_turn(make_app, monkeypatch):
    app = make_app()
    await worker_for(app)
    starts = []

    async def start(args, ctx):
        starts.append(args["page"])
        return '{"id":"test"}'

    monkeypatch.setattr(tools, "_start_desktop_task", start)
    turn = await request_turn(app, 2, thread=7, text="Make a list")
    return replace(turn, desktop=app.desktop_worker), starts


async def test_edited_page_request_stops_after_check_before_queuing_a_build(make_app, monkeypatch):
    turn, starts = await setup_turn(make_app, monkeypatch)
    await tools.PAGE_CAPABILITIES_TOOL.handler(CHECK, turn)
    await turn.store.record_message_edit(OWNER, 2, "No page after all", dom_was_online_and_read=False)
    response = await tools.DRAFT_PLUGIN_TOOL.handler({**BASE, "page": MONEY}, turn)
    assert not starts and "Not started" in response
    assert turn.page_preflight.needs is None


def parameters(ctx):
    draft, check = tools.DRAFT_PLUGIN_TOOL, tools.PAGE_CAPABILITIES_TOOL
    schema = turn_schemas({draft.name: draft, check.name: check}, ctx)[0]
    return schema["function"]["parameters"]


@pytest.mark.parametrize("check,details", [
    (CHECK, MONEY),
    ({"scope": "owner_dm", "state": "counter", "image_intake": "none"}, COUNTER),
    ({"scope": "friend_dm", "state": "none", "image_intake": "picker"}, {}),
])
@pytest.mark.parametrize("encoded", [False, True])
async def test_checked_draft_needs_only_details(make_app, monkeypatch, check, details, encoded):
    turn, starts = await setup_turn(make_app, monkeypatch)
    await tools.PAGE_CAPABILITIES_TOOL.handler(check, turn)
    args = parameters(turn)
    assert "page" in args["required"]
    assert set(args["properties"]["page"]["properties"]) == details.keys()
    requested = json.dumps(details) if encoded else details
    result = await tools.DRAFT_PLUGIN_TOOL.handler({**BASE, "page": requested}, turn)
    assert len(starts) == 1, result
    full = {**details, "scope": check["scope"], "shared_state": check["state"] != "none"}
    if check["image_intake"] != "none":
        full["image_intake"] = check["image_intake"]
    assert starts[0] == tools.draft_page_spec(full)
    assert "Not started" in await tools.DRAFT_PLUGIN_TOOL.handler({**BASE, "page": requested}, turn)
    assert len(starts) == 1


async def test_changed_source_cannot_reuse_even_a_full_page(make_app, monkeypatch):
    turn, starts = await setup_turn(make_app, monkeypatch)
    full = {**MONEY, "scope": "group", "shared_state": True}
    for change in [
        {"thread_id": 8}, {"sender_id": None}, {"owner_texts": ("different",)}, {"owner_texts_unread": False},
        {"artifact_request": turn.artifact_request.model_copy(update={"id": 3, "msg_id": 9})},
        {"artifact_request": None},
    ]:
        await tools.PAGE_CAPABILITIES_TOOL.handler(CHECK, turn)
        other = replace(turn, **change)
        assert set(parameters(other)["properties"]["page"]["properties"]) == {"none"}
        result = await tools.DRAFT_PLUGIN_TOOL.handler({**BASE, "page": full}, other)
        assert "Not started" in result and not starts
        assert not turn.page_preflight.needs


async def test_conflicts_and_bad_partial_strings_consume_the_check(make_app, monkeypatch):
    turn, starts = await setup_turn(make_app, monkeypatch)
    for page in ({**MONEY, "scope": "friend_dm"}, {**MONEY, "image_intake": "picker"},
                 {**MONEY, "shared_state": False}, {**MONEY, "shared_state": 1},
                 {**MONEY, "extra": 3}, {"none": True}, {}, None, json.dumps(MONEY) + "!",
                 '{"records": {},' + json.dumps(MONEY)[1:], json.dumps(MONEY) + "}"):
        await tools.PAGE_CAPABILITIES_TOOL.handler(CHECK, turn)
        assert "Not started" in await tools.DRAFT_PLUGIN_TOOL.handler({**BASE, "page": page}, turn)
        assert not turn.page_preflight.needs and not starts


def test_checked_stream_example_matches_the_compact_schema():
    checked = tools.checked_draft_schema("group", "records", "none", money_total=True)
    stream = draft_stream.streamable(checked)["function"]["parameters"]["properties"]["page"]
    assert json.loads(stream["description"].split("Complete money page example: ")[1]) == MONEY
    with pytest.raises(ValueError):
        draft_stream.decode_page(json.dumps(MONEY))
