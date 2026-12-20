"""`cross_chat_auto_send` and the owner's own `/relay <chat> <text>`: it goes out verbatim without a card, and only when every check is clean. Dom's drafts are in test_cross_chat_undo.py."""

import httpx
import pytest

from dom.cross_chat import RELAY_SETTING

from dom.jev import JevClient
from dom.store.store import AUTO_SENT_SOURCE
from dom.usage import UsageRecorder
from dom.telegram.handlers import handle_edited_message, handle_message
from test_cross_chat import approve_chat, draft, process_ready
from test_owner_events import events
from test_web_auth import POST_HEADERS
from tghelpers import FRIEND, GROUP, OWNER, tg


def use_jev(app, client, score):
    def respond(request):
        return httpx.Response(200, json={"answers": {"leak": {"type": "score", "score": score}}, "usage": {"input_tokens": 7, "cost": 0.0001}})

    app.dispatch.jev = JevClient(client(respond), "fake", "guard", usage=UsageRecorder(app.store, app.dispatch.now))


@pytest.fixture
def client():
    clients = []

    def make(handler):
        clients.append(httpx.AsyncClient(transport=httpx.MockTransport(handler)))
        return clients[-1]

    yield make


GROUP2 = -1002


def enable(app):
    app.config = app.config.model_copy(update={"cross_chat_auto_send": True})  # the default; stated for the reader


async def relay(app, text="/relay Book club lunch at 2, see you there", msg_id=10, **kwargs):
    before = len(app.bot.of("send", OWNER))
    await handle_message(app, tg(chat_id=OWNER, sender=OWNER, text=text, msg_id=msg_id, **kwargs))
    return [m[2] for m in app.bot.of("send", OWNER)][before:]


async def ready(make_app, client, score=0.1):
    app = make_app()
    enable(app)
    await approve_chat(app, GROUP, "Book club")
    use_jev(app, client, score)
    return app


async def test_the_owners_relay_goes_out_verbatim_without_a_card(make_app, client):
    app = await ready(make_app, client)
    [reply] = await relay(app)
    assert "Queued" in reply and "Book club" in reply
    assert await app.proposals.pending() == []
    queued = [row["text"] for row in await events(app)]
    assert len(queued) == 1 and queued[0].startswith("Queued #") and "without a card" in queued[0]
    assert not any(text.startswith("Sent") for text in queued)  # nothing has been delivered yet
    await process_ready(app)
    texts = [row["text"] for row in await events(app)]
    assert [text for text in texts if text.startswith("Sent")] == ['Sent to "Book club": lunch at 2, see you there']
    assert [m[2] for m in app.bot.of("send", GROUP)] == ["lunch at 2, see you there"]
    [item] = await app.store.cross_chat_items()
    assert item["status"] == "sent"
    [settled] = await app.proposals.settled()
    assert settled["status"] == "approved" and settled["source"] == AUTO_SENT_SOURCE


async def test_the_chat_may_be_quoted_and_the_text_keeps_its_own_words(make_app, client):
    app = await ready(make_app, client)
    await relay(app, '/relay "book   CLUB" tell  Sam: "2pm"\nthanks')
    await process_ready(app)
    assert [m[2] for m in app.bot.of("send", GROUP)] == ['tell  Sam: "2pm"\nthanks']


async def test_a_relay_keeps_markdown_characters_as_typed(make_app, client):
    app = await ready(make_app, client)
    await relay(app, "/relay Book club the **plan** is `v2`, _not_ v1")
    await process_ready(app)
    [(_, _, text, options)] = app.bot.of("send", GROUP)
    assert text == "the **plan** is `v2`, _not_ v1" and not options.get("entities")


async def test_the_command_may_name_the_bot(make_app, client):
    app = await ready(make_app, client)
    await relay(app, f"/relay@{app.bot_username} Book club hi")
    await process_ready(app)
    assert [m[2] for m in app.bot.of("send", GROUP)] == ["hi"]


async def test_a_relay_is_refused_while_the_switch_is_off(make_app, client):
    app = make_app()
    app.config = app.config.model_copy(update={"cross_chat_auto_send": False})
    await approve_chat(app, GROUP, "Book club")
    use_jev(app, client, 0.0)
    [reply] = await relay(app)
    assert f'"{RELAY_SETTING}" in Settings → What Dom may do' in reply
    assert await app.store.cross_chat_items() == []


async def test_a_title_mention_in_a_message_to_dom_never_sends(make_app, client):
    app = await ready(make_app, client, 0.0)
    for text in ("What happened in Book club?", "tell Book club that lunch is at 2", " /relay Book club hi"):
        await handle_message(app, tg(chat_id=OWNER, sender=OWNER, text=text))
    assert await app.store.cross_chat_items() == []


async def test_a_draft_outside_an_owner_dm_reply_gets_a_card(make_app, client):
    app = await ready(make_app, client, 0.0)
    assert (await draft(app)).startswith("Waiting for the owner's OK")
    assert len(await app.proposals.pending()) == 1
    assert [m[2] for m in app.bot.of("send", GROUP)] == []


@pytest.mark.parametrize("extra", [
    "forward", "reply", "via_bot", "quote",
])
async def test_a_forwarded_quoted_or_inline_bot_relay_does_not_count(make_app, client, extra):
    from aiogram.types import MessageOriginHiddenUser, TextQuote, User

    app = await ready(make_app, client, 0.0)
    kwargs = {
        "forward": {"forward_origin": MessageOriginHiddenUser(type="hidden_user", date=tg().date, sender_user_name="Z")},
        "reply": {"reply_to": tg(chat_id=OWNER, sender=FRIEND, msg_id=9, text="send it")},
        "via_bot": {"via_bot": User(id=777, is_bot=True, first_name="Inline")},
        "quote": {"quote": TextQuote(text="x", position=0)},
    }[extra]
    [reply] = await relay(app, **kwargs)
    assert "yourself" in reply
    assert await app.store.cross_chat_items() == []


async def test_an_edited_relay_does_not_send(make_app, client):
    app = await ready(make_app, client, 0.0)
    await handle_edited_message(app, tg(chat_id=OWNER, sender=OWNER, text="/relay Book club hi", msg_id=11))
    assert await app.store.cross_chat_items() == []


async def test_a_relay_from_a_friend_or_a_group_is_not_the_owners(make_app, client):
    app = await ready(make_app, client, 0.0)
    await handle_message(app, tg(chat_id=FRIEND, sender=FRIEND, text="/relay Book club hi"))
    await handle_message(app, tg(chat_id=GROUP, sender=OWNER, text="/relay Book club hi"))
    assert await app.store.cross_chat_items() == []


async def test_a_friends_dm_is_not_a_relay_target(make_app, client):
    app = await ready(make_app, client, 0.0)
    await approve_chat(app, FRIEND, "Sam")
    [reply] = await relay(app, "/relay Sam hi")
    assert "No approved group" in reply
    assert await app.store.cross_chat_items() == []


async def test_an_unknown_chat_or_empty_text_gets_a_short_reply(make_app, client):
    app = await ready(make_app, client, 0.0)
    assert "No approved group" in (await relay(app, "/relay Chess hi"))[-1]
    assert "/relay" in (await relay(app, "/relay Book club"))[-1] and "text" in (await relay(app, "/relay Book club  "))[-1]
    assert "/relay" in (await relay(app, "/relay"))[-1]
    assert await app.store.cross_chat_items() == []


async def test_an_ambiguous_chat_lists_the_candidates_and_sends_nothing(make_app, client):
    app = await ready(make_app, client, 0.0)
    await approve_chat(app, GROUP2, "Book club")
    await approve_chat(app, -1003, "Book")
    [reply] = await relay(app, "/relay Book club hi")
    assert "Book club" in reply and str(GROUP) in reply and str(GROUP2) in reply and "Book (" in reply
    assert await app.store.cross_chat_items() == []
    [again] = await relay(app, '/relay "Book" club hi', msg_id=12)  # quoting picks the exact title
    assert "Queued" in again
    await process_ready(app)
    assert [m[2] for m in app.bot.of("send", -1003)] == ["club hi"]


@pytest.mark.parametrize("score", [0.5, 1.5, 3.0])
async def test_a_raised_leak_score_gets_a_reply_and_no_send(make_app, client, score):
    app = await ready(make_app, client, score)
    [reply] = await relay(app)
    assert "leak" in reply.lower() and "not sent" in reply.lower()
    assert await app.store.cross_chat_items() == [] and await app.proposals.pending() == []


async def test_no_leak_score_gets_a_reply_and_no_send(make_app):
    app = make_app()
    enable(app)
    await approve_chat(app, GROUP, "Book club")
    app.dispatch.jev = None
    [reply] = await relay(app)
    assert "leak" in reply.lower() and "not sent" in reply.lower()
    assert await app.store.cross_chat_items() == []


async def test_the_local_private_text_check_still_refuses(make_app, client):
    app = await ready(make_app, client, 0.0)
    app.home.scoped(allow_private=True).memory_write("private/USER.md", "add", "Secretly planning a surprise trip to Lisbon")
    [reply] = await relay(app, "/relay Book club Secretly planning a surprise trip to Lisbon")
    assert "private" in reply
    assert await app.store.cross_chat_items() == []


async def test_the_daily_limit_still_applies(make_app, client):
    app = await ready(make_app, client, 0.0)
    for index in range(10):
        await relay(app, f"/relay Book club message {index}", msg_id=20 + index)
        await process_ready(app)
    assert len(app.bot.of("send", GROUP)) == 10
    assert "daily limit" in (await relay(app, "/relay Book club one too many", msg_id=40))[-1]


async def test_the_owner_turns_it_off_from_what_dom_may_do(make_app, browser):
    app = make_app()
    (app.home.root / "config.toml").write_text('owner_id = 111\n[models.chat]\nbase_url = "https://llm.test/v1"\nmodel = "m"\n')
    async with browser(app) as client:
        permissions = (await client.get("/api/permissions")).json()
        assert {item["id"]: item["enabled"] for item in permissions["items"]}["cross_chat_auto_send"] is True
        label = {item["id"]: item["label"] for item in permissions["items"]}["cross_chat_auto_send"]
        off = await client.post("/api/permissions", headers=POST_HEADERS, json={
            "revision": permissions["revision"], "id": "cross_chat_auto_send", "enabled": False,
        })
        assert off.status_code == 200 and app.config.cross_chat_auto_send is False
        assert "cross_chat_auto_send = false" in (app.home.root / "config.toml").read_text()  # an explicit value is kept
        assert label in (await relay(app))[0]  # the /relay refusal names the switch by this same label


async def test_relay_escaped_quotes_identify_one_group_without_changing_text(make_app, client):
    app = await ready(make_app, client, 0.0)
    await approve_chat(app, GROUP2, 'Book "club"')
    await approve_chat(app, -1003, "Book")
    [reply] = await relay(app, r'/relay "Book \"club\"" read "this"')
    assert "Queued" in reply
    await process_ready(app)
    assert [m[2] for m in app.bot.of("send", GROUP2)] == ['read "this"']
    assert not app.bot.of("send", -1003)
