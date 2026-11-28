"""`cross_chat_auto_send`: a relay the owner just asked for skips its approval card only when every check is clean."""

import json

import httpx
import pytest

from dom.agent import execute_tool_call
from dom.cross_chat import names_chat, typed_instruction
from dom.jev import JevClient
from dom.models import StoredMessage
from dom.store.store import AUTO_SENT_SOURCE
from dom.tools import TurnCtx, enabled_tools
from dom.usage import UsageRecorder
from test_cross_chat import approve_chat, process_ready
from test_owner_events import events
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


SAID = "tell Book club that lunch is at 2"  # the owner's own typed words, naming the chat


async def relay(app, *, chat=GROUP, sender=OWNER, text="lunch at 2, see you there", said=SAID, outside=(), **extra):
    offered = {tool.name: tool for tool in await enabled_tools(app, "owner_dm")}
    ctx = TurnCtx(
        "owner_dm", OWNER, sender, app.home, app.store, OWNER, app=app, owner_instruction=said, outside_text=list(outside),
    )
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
    queued = [row["text"] for row in await events(app)]
    assert len(queued) == 1 and queued[0].startswith("Queued #") and "without a card" in queued[0]
    assert not any(text.startswith("Sent") for text in queued)  # nothing has been delivered yet
    await process_ready(app)
    texts = [row["text"] for row in await events(app)]
    assert [text for text in texts if text.startswith("Sent")] == ['Sent to "Book club": lunch at 2, see you there']  # the worker's own word
    assert [m[2] for m in app.bot.of("send", GROUP)] == ["lunch at 2, see you there"]
    [item] = await app.store.cross_chat_items()
    assert item["status"] == "sent"
    [settled] = await app.proposals.settled()
    assert settled["status"] == "approved" and settled["source"] == AUTO_SENT_SOURCE
    assert not app.bot.of("send", OWNER)  # no approval card or notice


async def test_the_setting_is_off_by_default(make_app, client):
    app = make_app()
    await approve_chat(app, GROUP, "Book club")
    use_jev(app, client, 0.0)
    assert (await relay(app)).startswith("Waiting for the owner's OK")
    assert len(await app.proposals.pending()) == 1


@pytest.mark.parametrize("score", [0.5, 1.5, 3.0])
async def test_a_raised_leak_score_keeps_the_card(make_app, client, score):
    app = make_app()
    enable(app)
    await approve_chat(app, GROUP, "Book club")
    use_jev(app, client, score)
    assert (await relay(app)).startswith("Waiting for the owner's OK")
    assert len(await app.proposals.pending()) == 1


async def test_no_leak_score_keeps_the_card(make_app):
    app = make_app()
    enable(app)
    await approve_chat(app, GROUP, "Book club")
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
    await approve_chat(app, GROUP, "Book club")
    use_jev(app, client, 0.0)
    assert (await relay(app, sender=None, said="")).startswith("Waiting for the owner's OK")  # no owner message in this turn
    assert len(await app.proposals.pending()) == 1


async def test_a_noticing_follow_up_keeps_its_card(make_app, client):
    app = make_app()
    enable(app)
    await approve_chat(app, GROUP, "Book club")
    use_jev(app, client, 0.0)
    result = await app.dispatch.cross_chat.message_chat(OWNER, GROUP, "shall we meet?", "A noticing")
    assert result.startswith("Waiting for the owner's OK")
    assert len(await app.proposals.pending()) == 1


@pytest.mark.parametrize("said", [
    "send that lunch thing out",  # no destination named at all
    "tell the other group that lunch is at 2",  # another chat's name is not this one's
    "tell Book clubs that lunch is at 2",  # not the whole word
    "",  # a forward, a file, a quote or Dom's own idea drove the turn
])
async def test_an_owner_message_that_does_not_name_the_chat_keeps_its_card(make_app, client, said):
    app = make_app()
    enable(app)
    await approve_chat(app, GROUP, "Book club")
    use_jev(app, client, 0.0)
    assert (await relay(app, said=said)).startswith("Waiting for the owner's OK")
    assert len(await app.proposals.pending()) == 1


async def test_a_turn_that_read_outside_text_keeps_its_card(make_app, client):
    app = make_app()
    enable(app)
    await approve_chat(app, GROUP, "Book club")
    use_jev(app, client, 0.0)
    assert (await relay(app, outside=["drive"])).startswith("Waiting for the owner's OK")
    assert len(await app.proposals.pending()) == 1


async def test_the_destination_is_matched_by_title_ignoring_case_and_spacing(make_app, client):
    app = make_app()
    enable(app)
    await approve_chat(app, GROUP, "Book club")
    use_jev(app, client, 0.0)
    assert "without an approval card" in await relay(app, said="please tell  BOOK   club, lunch is at 2.")


def message(text="tell Book club lunch is at 2", **fields):
    fields = {"msg_id": 5, "sender_user_id": OWNER, **fields}
    return StoredMessage(chat_id=str(OWNER), visibility_scope="owner", text=text, created_at="2026-01-01T12:00:00+00:00", **fields)


def test_the_owners_plain_typed_text_is_the_instruction():
    window = [message("hi", msg_id=1, role="assistant", sender_user_id=None), message("tell Book club"), message("lunch at 2", msg_id=6)]
    assert typed_instruction(window, OWNER) == "tell Book club\nlunch at 2"
    assert typed_instruction([message(origin="dashboard")], OWNER) == "tell Book club lunch is at 2"


@pytest.mark.parametrize("fields", [
    {"origin": "relayed"},  # a forward or a quote of other text
    {"media_json": json.dumps({"kind": "document", "name": "plan.pdf"})},  # a document or other media
    {"reply_to_msg_id": 3},  # a reply quotes the message it answers
    {"sender_user_id": FRIEND},
    {"text": " "},
])
def test_anything_but_plain_owner_text_gives_no_instruction(fields):
    assert typed_instruction([message(**fields)], OWNER) == ""
    assert typed_instruction([message("tell Book club"), message(**fields)], OWNER) == ""


def test_no_unanswered_owner_message_gives_no_instruction():
    assert typed_instruction([], OWNER) == ""
    assert typed_instruction([message(role="assistant", sender_user_id=None)], OWNER) == ""


def test_names_chat_needs_the_whole_title_as_words():
    assert names_chat("tell the Book Club hi", "Book club") and names_chat("send to book club.", "Book club")
    assert not names_chat("tell Book clubs hi", "Book club") and not names_chat("hi", "") and not names_chat("", "Book club")


async def test_the_local_private_text_check_still_refuses(make_app, client):
    app = make_app()
    enable(app)
    await approve_chat(app, GROUP, "Book club")
    use_jev(app, client, 0.0)
    app.home.scoped(allow_private=True).memory_write("private/USER.md", "add", "Secretly planning a surprise trip to Lisbon")
    reply = await relay(app, text="Secretly planning a surprise trip to Lisbon")
    assert reply.startswith("error") and "private" in reply
    assert await app.proposals.pending() == []
    assert await app.store.cross_chat_items() == []


async def test_the_daily_limit_still_applies_to_an_auto_send(make_app, client):
    app = make_app()
    enable(app)
    await approve_chat(app, GROUP, "Book club")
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
