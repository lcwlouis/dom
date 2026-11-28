"""`cross_chat_auto_send`: a relay the owner just asked for skips its approval card only when every check is clean."""

import json

import httpx
import pytest

from dom.agent import execute_tool_call
from dom.jev import JevClient
from dom.store.store import AUTO_SENT_SOURCE
from dom.tools import TurnCtx, enabled_tools
from dom.usage import UsageRecorder
from test_cross_chat import approve_chat, process_ready
from test_web_auth import POST_HEADERS
from tghelpers import FRIEND, GROUP, OWNER


def use_jev(app, client, score):
    def respond(request):
        return httpx.Response(200, json={"answers": {"leak": {"type": "score", "score": score}}, "usage": {"input_tokens": 7}})

    app.dispatch.jev = JevClient(client(respond), "fake", "guard", usage=UsageRecorder(app.store, app.dispatch.now))


@pytest.fixture
def client():
    clients = []

    def make(handler):
        clients.append(httpx.AsyncClient(transport=httpx.MockTransport(handler)))
        return clients[-1]

    yield make


async def relay(app, *, chat=GROUP, sender=OWNER, text="lunch at 2, see you there", **extra):
    offered = {tool.name: tool for tool in await enabled_tools(app, "owner_dm")}
    ctx = TurnCtx("owner_dm", OWNER, sender, app.home, app.store, OWNER, app=app)
    args = {"chat": chat, "text": text, "reason": "Owner asked me to confirm lunch", **extra}
    return await execute_tool_call({"function": {"name": "message_chat", "arguments": json.dumps(args)}}, offered, ctx)


def enable(app):
    app.config = app.config.model_copy(update={"cross_chat_auto_send": True})


async def test_a_clean_owner_relay_to_a_group_goes_out_without_a_card(make_app, client):
    app = make_app()
    enable(app)
    await approve_chat(app, GROUP, "Book club")
    use_jev(app, client, 0.1)
    reply = await relay(app)
    assert "without an approval card" in reply
    assert await app.proposals.pending() == []
    await process_ready(app)
    assert [m[2] for m in app.bot.of("send", GROUP)] == ["lunch at 2, see you there"]
    [item] = await app.store.cross_chat_items()
    assert item["status"] == "sent"
    [settled] = await app.proposals.settled()
    assert settled["status"] == "approved" and settled["source"] == AUTO_SENT_SOURCE
    assert not app.bot.of("send", OWNER)  # no approval card or notice


async def test_the_setting_is_off_by_default(make_app, client):
    app = make_app()
    await approve_chat(app, GROUP)
    use_jev(app, client, 0.0)
    assert (await relay(app)).startswith("Waiting for the owner's OK")
    assert len(await app.proposals.pending()) == 1


@pytest.mark.parametrize("score", [0.5, 1.5, 3.0])
async def test_a_raised_leak_score_keeps_the_card(make_app, client, score):
    app = make_app()
    enable(app)
    await approve_chat(app, GROUP)
    use_jev(app, client, score)
    assert (await relay(app)).startswith("Waiting for the owner's OK")
    assert len(await app.proposals.pending()) == 1


async def test_no_leak_score_keeps_the_card(make_app):
    app = make_app()
    enable(app)
    await approve_chat(app, GROUP)
    app.dispatch.jev = None
    assert (await relay(app)).startswith("Waiting for the owner's OK")
    assert len(await app.proposals.pending()) == 1


async def test_a_friends_dm_keeps_its_card_because_it_is_never_scored(make_app, client):
    app = make_app()
    enable(app)
    await approve_chat(app, FRIEND, "Sam")
    use_jev(app, client, 0.0)
    assert (await relay(app, chat=FRIEND)).startswith("Waiting for the owner's OK")
    assert len(await app.proposals.pending()) == 1


async def test_a_message_dom_thought_of_himself_keeps_its_card(make_app, client):
    app = make_app()
    enable(app)
    await approve_chat(app, GROUP)
    use_jev(app, client, 0.0)
    assert (await relay(app, sender=None)).startswith("Waiting for the owner's OK")  # no owner message in this turn
    assert len(await app.proposals.pending()) == 1


async def test_a_noticing_follow_up_keeps_its_card(make_app, client):
    app = make_app()
    enable(app)
    await approve_chat(app, GROUP, "Book club")
    use_jev(app, client, 0.0)
    result = await app.dispatch.cross_chat.message_chat(OWNER, GROUP, "shall we meet?", "A noticing")
    assert result.startswith("Waiting for the owner's OK")
    assert len(await app.proposals.pending()) == 1


async def test_the_local_private_text_check_still_refuses(make_app, client):
    app = make_app()
    enable(app)
    await approve_chat(app, GROUP)
    use_jev(app, client, 0.0)
    app.home.scoped(allow_private=True).memory_write("private/USER.md", "add", "Secretly planning a surprise trip to Lisbon")
    reply = await relay(app, text="Secretly planning a surprise trip to Lisbon")
    assert reply.startswith("error") and "private" in reply
    assert await app.proposals.pending() == []
    assert await app.store.cross_chat_items() == []


async def test_the_daily_limit_still_applies_to_an_auto_send(make_app, client):
    app = make_app()
    enable(app)
    await approve_chat(app, GROUP)
    use_jev(app, client, 0.0)
    for index in range(10):
        assert "without an approval card" in await relay(app, text=f"message {index}")
        await process_ready(app)
    assert len(app.bot.of("send", GROUP)) == 10
    assert "daily limit" in await relay(app, text="one too many")


async def test_the_owner_turns_it_on_from_what_dom_may_do(make_app, browser):
    app = make_app()
    (app.home.root / "config.toml").write_text('owner_id = 111\n[models.chat]\nbase_url = "https://llm.test/v1"\nmodel = "m"\n')
    async with browser(app) as client:
        permissions = (await client.get("/api/permissions")).json()
        assert {item["id"]: item["enabled"] for item in permissions["items"]}["cross_chat_auto_send"] is False
        on = await client.post("/api/permissions", headers=POST_HEADERS, json={
            "revision": permissions["revision"], "id": "cross_chat_auto_send", "enabled": True,
        })
        assert on.status_code == 200 and app.config.cross_chat_auto_send is True
