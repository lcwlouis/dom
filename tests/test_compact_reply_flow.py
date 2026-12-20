"""Focused offline regression tests for the portable compact reply format through `run_turn`."""

import json

import pytest

from dom import turn_log
from dom.actions import TEXT_REPLY, Actions, Bubble, requested_actions
from dom.agent import run_turn
from dom.tools import REMIND_REQUEST, TurnCtx, core_tools
from test_agent import Script, call, make_client, reply
from tghelpers import OWNER


def _compact(*bubbles: str) -> str:
    return json.dumps({"bubbles": list(bubbles)})


def _owner_ctx(app, owner_text: str) -> TurnCtx:
    return TurnCtx(
        scope="owner_dm", chat_id=OWNER, sender_id=OWNER, home=app.home, store=app.store,
        owner_id=OWNER, app=app, reminders=app.dispatch.reminders, owner_texts=(owner_text,),
    )


async def test_real_tool_then_compact_reply_persists_once_without_reply_tool(make_app):
    app = make_app()
    owner_text = "remind me at 15:00 to water the plants"
    script = Script(
        reply(tool_calls=[call("remind", {"action": "create", "text": "Water the plants", "when": "2026-01-01T15:00"})]),
        reply(content=_compact("Set for 15:00 to water the plants.")),
    )

    actions = await run_turn(
        make_client(script),
        [{"role": "user", "content": owner_text}],
        core_tools(),
        _owner_ctx(app, owner_text),
        requested=requested_actions(owner_text),
        required_tool=("remind", REMIND_REQUEST),
        keep_word=True,
    )

    assert actions == Actions(bubbles=[Bubble(text="Set for 15:00 to water the plants.")])
    assert len(script.requests) == 2 and not script.responses

    # Real tool effect persisted once, with no duplicate execution.
    active = await app.dispatch.reminders.active()
    assert len(active) == 1
    assert len(await app.dispatch.reminders.list_all()) == 1
    assert active[0]["text"] == "Water the plants"
    assert active[0]["due_at"] == "2026-01-01T15:00:00+00:00"

    # Native tools stay offered with no forced reply tool or response_format on either call.
    for req in script.requests:
        assert "response_format" not in req
        assert "tool_choice" not in req
        names = [tool["function"]["name"] for tool in req["tools"]]
        assert "remind" in names and "reply" not in names

    tool_messages = [m for m in script.requests[1]["messages"] if m["role"] == "tool"]
    assert len(tool_messages) == 1
    receipt = json.loads(tool_messages[0]["content"])
    assert receipt["action"] == "create" and receipt["id"] == active[0]["public_id"]
    assert TEXT_REPLY in script.requests[1]["messages"][-1]["content"]


@pytest.mark.parametrize(("owner_text", "tool_call", "required", "expected_put_back"), [
    (
        "remind me at 15:00 to water the plants",
        None,
        ("remind", REMIND_REQUEST),
        "Required tool put back",
    ),
    (
        "remind me yesterday at 15:00 to water the plants",
        call("remind", {"action": "create", "text": "Water the plants", "when": "2025-12-31T15:00"}),
        None,
        "Completion claim put back",
    ),
], ids=["no_tool_called", "real_tool_refused"])
async def test_compact_reply_honesty_blocks_unbacked_action_claim(
    make_app, owner_text, tool_call, required, expected_put_back,
):
    app = make_app()
    responses = [
        *([reply(tool_calls=[tool_call])] if tool_call else []),
        reply(content=_compact("Done, I set a reminder for 15:00 to water the plants.")),
        reply(content=_compact("All set, your reminder for 15:00 is saved.")),
    ]
    script = Script(*responses)

    trace = turn_log.TurnTrace()
    with turn_log.track(trace):
        actions = await run_turn(
            make_client(script),
            [{"role": "user", "content": owner_text}],
            core_tools(),
            _owner_ctx(app, owner_text),
            requested=requested_actions(owner_text),
            required_tool=required,
            keep_word=True,
        )

    assert len(script.requests) == len(responses) and not script.responses
    assert not await app.dispatch.reminders.active()
    assert not await app.dispatch.reminders.list_all()

    reply_text = " ".join(bubble.text for bubble in actions.bubbles).casefold()
    assert "all set" not in reply_text and "saved" not in reply_text
    assert "haven't" in reply_text
    assert "Unsupported action claim blocked" in trace.steps
    assert trace.steps.count(expected_put_back) == 1

    # No request forces a synthetic reply tool or response_format; refused tool is not repeated.
    for req in script.requests:
        assert "response_format" not in req
        assert "tool_choice" not in req
        assert all(tool["function"]["name"] != "reply" for tool in req.get("tools", ()))
    tool_messages = [m for m in script.requests[-1]["messages"] if m["role"] == "tool"]
    if tool_call is None:
        assert not tool_messages
    else:
        assert len(tool_messages) == 1 and tool_messages[0]["content"].startswith("error:")
