import json
import re

import pytest

from dom import capabilities
from dom._version import VERSION
from dom.tools import Tool, enabled_tools
from test_usage import deliver, online
from tghelpers import GROUP, OWNER, tg, turn_requests

TAIL_MARKER = "</chat_window>"


def _sheet(text: str) -> str:
    return re.search(r"<capabilities>.*?</capabilities>", text, re.DOTALL).group(0)


@pytest.mark.parametrize("scope", ["group", "friend_dm", "owner_dm"])
async def test_the_sheet_is_generated_from_the_scope_version_and_settings(make_app, scope):
    app = make_app()
    owner_tool = Tool("example_tool", "Only here.", {}, None, {"owner_dm"})
    tools = [*await enabled_tools(app, scope), owner_tool]
    sheet = capabilities.sheet(app, scope, tools)
    assert sheet.startswith("<capabilities>") and sheet.endswith("</capabilities>")
    assert "source of truth" in sheet and f"version: {VERSION}" in sheet
    assert ("example_tool" in sheet) == (scope == "owner_dm")  # a tool another scope offers never names itself here
    assert all(tool.name in sheet for tool in tools if scope in tool.scopes)
    assert "understands: text\n" in sheet and all(word not in sheet.split("understands:")[1].split("\n")[0] for word in ("photos", "GIFs"))
    assert "desktop: off" in sheet and "GIFs: off" in sheet
    assert ("T3 bridge: off" in sheet) == (scope == "owner_dm")
    assert all(phrase in sheet for phrase in ("read receipts", "deleted messages", "chats he isn't in"))
    assert "never save it" in sheet

    app.media_describer = object()
    app.config = app.config.model_copy(update={"desktop_mode": "local"})
    sheet = capabilities.sheet(app, scope, tools)
    assert "understands: text, photos, GIFs, video, voice" in sheet
    assert ("desktop: on (local)" in sheet) == (scope == "owner_dm")


async def test_the_sheet_leaves_out_everything_that_moves_during_the_day(make_app):
    app = make_app()
    app.config = app.config.model_copy(update={"desktop_mode": "local"})
    sheet = capabilities.sheet(app, "owner_dm", await enabled_tools(app, "owner_dm"))
    assert "unavailable" not in sheet and "reachable" not in sheet and "starts on use" not in sheet
    assert "desktop now" in await capabilities.live(app, "owner_dm", OWNER)  # the state itself is in the tail


async def test_the_sheet_is_in_the_cached_prefix_and_the_tail_has_only_what_moves(make_app):
    app = make_app()
    await online(app)
    await deliver(app, tg())
    messages = turn_requests(app)[-1]["messages"]
    assert "understands: text" in _sheet(messages[0]["content"])
    assert "<capabilities>" not in messages[1]["content"] and "understands: text" not in messages[1]["content"]
    assert messages[0]["content"].rstrip().endswith("</capabilities>")  # last, so the prefix chats share stays shared


async def test_the_prefix_stays_byte_stable_while_state_and_grants_move(make_app):
    app = make_app(contents=(
        '{"no_response": false, "react": null, "bubbles": [{"text": "a"}]}',
        '{"no_response": false, "react": null, "bubbles": [{"text": "b"}]}',
        '{"no_response": false, "react": null, "bubbles": [{"text": "c"}]}',
    ))
    await online(app)
    await deliver(app, tg(text="one", msg_id=1))
    app.dispatch.now.advance(minutes=2)
    await app.guest_desktop.grant_session(GROUP, 0.25, screenshots=True)  # a grant appears between turns
    await deliver(app, tg(text="two", msg_id=2))
    app.dispatch.now.advance(minutes=20)  # and expires
    await online(app)
    await deliver(app, tg(text="three", msg_id=3))
    first, second, third = (request["messages"] for request in turn_requests(app))
    assert first[0]["content"].encode() == second[0]["content"].encode() == third[0]["content"].encode()
    tail = lambda messages: messages[1]["content"].rsplit(TAIL_MARKER, 1)[1]
    assert "guest desktop session" not in tail(first) and "guest desktop session" not in tail(third)
    assert "guest desktop session granted to this chat until" in tail(second) and "screenshots allowed" in tail(second)
    assert "<capabilities>" not in "".join(tail(m) for m in (first, second, third))


async def test_a_settings_change_changes_the_sheet_once(make_app):
    app = make_app(contents=tuple('{"no_response": false, "react": null, "bubbles": [{"text": "x"}]}' for _ in range(3)))
    await online(app)
    prefixes = []
    for n in (1, 2, 3):
        if n == 3:
            app.media_describer = object()  # a setting changed between turns two and three
        await deliver(app, tg(text=str(n), msg_id=n))
        prefixes.append(turn_requests(app)[-1]["messages"][0]["content"])
        app.dispatch.now.advance(minutes=1)
    assert prefixes[0] == prefixes[1] != prefixes[2]
    assert "understands: text, photos, GIFs, video, voice" in prefixes[2]
    assert prefixes[0].replace("understands: text\n", "") == prefixes[2].replace("understands: text, photos, GIFs, video, voice\n", "")


async def test_the_owner_dm_tail_has_the_desktop_state_and_a_tool_free_turn_says_so(make_app):
    app = make_app()
    app.config = app.config.model_copy(update={"desktop_mode": "local"})
    live = await capabilities.live(app, "owner_dm", OWNER, tool_free=True)
    assert "tools this turn: none" in live and "desktop now: unavailable" in live
    assert await capabilities.live(app, "group", GROUP) == ""  # nothing moving in a group with no grant


@pytest.mark.parametrize("line", [
    "Dom can't see photos yet",
    "Dom cannot send voice notes",
    "I have no desktop access",
    "Dominic doesn't have a calendar tool",
    "Dom's tools are limited to search",
    "the bot is unable to read read receipts",
    "Dom has access to the owner's Gmail now",
])
def test_notes_never_hold_what_dom_himself_can_or_cannot_do(line):
    assert capabilities.states_own_capability(line)


@pytest.mark.parametrize("line", [
    "Lou can't send photos while driving",
    "Sam has no calendar and misses meetings",
    "Dom gave Sam a lift on Friday",
    "Dom likes the photos Lou took in Kyoto",
    "Likes voice notes more than texts",
])
def test_ordinary_facts_are_not_mistaken_for_capability_claims(line):
    assert not capabilities.states_own_capability(line)
