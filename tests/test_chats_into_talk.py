"""Chats merged into Talk (Stage 1, S4): the chat switcher's list with each chat's last line, the turn behind each
of Dom's messages in the DM's conversation, and links that open a chat in Talk."""

from __future__ import annotations

import pytest

from dom import global_search
from dom.models import VISIBILITY_OWNER_PRIVATE, StoredMessage
from dom.web.api_search import _href
from test_tracer import SAME_SITE
from tghelpers import OWNER

GROUP = -5001
NAMELESS = -5002
FRIEND = 2002
LONG = "We could meet at the station at six and then walk over to the market for dinner, unless it rains again tonight, " * 2


async def _record(app, chat_id: int, text: str, msg_id: int, role: str = "user", sender: str = "Alex", **fields) -> None:
    await app.store.record_new_message(StoredMessage(**{
        "chat_id": str(chat_id), "role": role, "text": text, "msg_id": msg_id, "is_bot": role == "assistant",
        "sender_name": sender, "created_at": app.dispatch.now().isoformat(),
        "visibility_scope": app.store.visibility_for(chat_id), **fields,
    }))


@pytest.fixture
async def chats(make_app):
    app = make_app()
    await app.store.set_chat_auth_status(OWNER, "approved", title="Owner")
    await app.store.set_chat_auth_status(GROUP, "approved", title="Weekend crew")
    await app.store.set_chat_auth_status(FRIEND, "approved", title="Sam")
    await _record(app, OWNER, "hi Dom", 1)
    await _record(app, GROUP, LONG, 1)
    await _record(app, GROUP, "Sounds good to me.", 2, role="assistant")
    return app


async def test_the_list_puts_your_dm_first_with_each_chats_last_line(chats, browser):
    async with browser(chats) as client:
        response = await client.get("/api/chats/list", headers=SAME_SITE)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    data = response.json()
    dm, *others = data["chats"]
    assert dm["id"] == OWNER and dm["title"] == "Your DM" and dm["scope"] == "owner_dm"
    assert dm["last"]["who"] == "You" and dm["last"]["text"] == "hi Dom" and dm["unread"] == 0
    group = next(chat for chat in others if chat["id"] == GROUP)
    assert group["title"] == "Weekend crew" and group["last"] == {
        "who": "Dom", "text": "Sounds good to me.", "at": group["last"]["at"],
    }
    assert group["unread"] == 1 and group["typing"] is False
    friend = next(chat for chat in others if chat["id"] == FRIEND)
    assert friend["last"] is None and friend["title"] == "DM with Sam"
    assert data["more"] == {"unreachable": 0, "hidden": 0}


async def test_another_chats_last_line_is_one_line_and_never_a_private_row(chats, browser):
    app = chats
    await _record(app, GROUP, "only the owner may see this", 3, visibility_scope=VISIBILITY_OWNER_PRIVATE)
    await _record(app, FRIEND, LONG, 1, sender="Sam")
    await _record(app, FRIEND, "", 2, role="assistant", media_json='{"kind": "voice", "file": "v.ogg", "description": "a script"}')
    async with browser(app) as client:
        data = (await client.get("/api/chats/list", headers=SAME_SITE)).json()
    group = next(chat for chat in data["chats"] if chat["id"] == GROUP)
    assert group["last"]["text"] == "Sounds good to me."  # the private row is not the group's line
    friend = next(chat for chat in data["chats"] if chat["id"] == FRIEND)
    assert friend["last"]["text"] == "[voice]" and "script" not in str(friend)  # media Dom made: only its kind
    assert data["chats"][1]["id"] == FRIEND  # the newest after your DM


async def test_a_chat_with_no_name_is_never_listed_by_its_id(chats, browser):
    app = chats
    await app.store.set_chat_auth_status(NAMELESS, "approved", title=None)
    async with browser(app) as client:
        data = (await client.get("/api/chats/list", headers=SAME_SITE)).json()
    nameless = next(chat for chat in data["chats"] if chat["id"] == NAMELESS)
    assert nameless["title"] == "A group with no name"
    shown = " ".join(f"{chat['title']} {chat['last'] and chat['last']['text']}" for chat in data["chats"])
    assert str(abs(NAMELESS)) not in shown and str(FRIEND) not in shown and str(OWNER) not in shown


async def test_no_toast_names_a_nameless_chat_by_its_id_or_by_a_member(chats, browser):
    app = chats
    await app.store.set_chat_auth_status(NAMELESS, "approved", title=None)
    await _record(app, NAMELESS, "hello", 1, sender="Robin")
    async with browser(app) as client:
        base = str(client.base_url).rstrip("/")
        for path, body in (
            ("/api/talk/note", {"chat_id": NAMELESS, "text": "be kind"}),
            ("/api/chats/action", {"chat_id": NAMELESS, "action": "wake"}),
            ("/api/chats/action", {"chat_id": NAMELESS, "action": "sleep"}),
            ("/api/chats/traits/reset", {"chat_id": NAMELESS}),
            ("/api/chats/fresh", {"chat_id": NAMELESS}),
            ("/api/chats/action", {"chat_id": NAMELESS, "action": "leave"}),
        ):
            response = await client.post(path, json=body, headers={**SAME_SITE, "Origin": base})
            assert response.status_code == 200, (path, response.text)
            message = response.json()["message"]
            assert "a group with no name" in message, message
            assert str(abs(NAMELESS)) not in message and "Robin" not in message, message


async def test_a_nameless_group_is_never_called_after_a_member_in_another_chat(chats):
    app = chats
    await app.store.set_chat_auth_status(NAMELESS, "approved", title=None)
    await _record(app, NAMELESS, "hello", 1, sender="Robin")
    assert await app.dispatch.cross_chat.resolve_chat(NAMELESS) == (NAMELESS, "a group with no name")


async def test_the_list_counts_chats_dom_cant_reach_and_hidden_ones(chats, browser):
    app = chats
    for chat_id in (-5005, -5006):
        await app.store.set_chat_auth_status(chat_id, "approved", title="Gone")
        await app.store.set_chat_reachable(chat_id, False, "bot was kicked")
    await app.store.hide_chat(-5006, True)
    async with browser(app) as client:
        data = (await client.get("/api/chats/list", headers=SAME_SITE)).json()
    assert data["more"] == {"unreachable": 1, "hidden": 1}
    assert {chat["id"] for chat in data["chats"]} == {OWNER, GROUP, FRIEND}


async def test_the_list_is_owner_only_and_same_site_only(chats, browser):
    async with browser(chats) as client:
        assert (await client.get("/api/chats/list", headers={**SAME_SITE, "Authorization": ""})).status_code == 403
        assert (await client.get("/api/chats/list", headers={"Sec-Fetch-Site": "cross-site"})).status_code == 403


async def test_your_dms_messages_carry_the_turn_that_sent_them(chats, browser):
    app = chats
    start = app.dispatch.now()
    await _record(app, OWNER, "On it.", 2, role="assistant")
    calls = [{"kind": "chat", "model": "example/chat-model", "input_tokens": 100, "output_tokens": 9, "cached_tokens": 50}]
    await app.store.record_turn(start, OWNER, "owner_dm", 1, ["final"], "example/chat-model", False, 1200, "Replied",
                                model_calls=calls, first_bubble_ms=900, last_bubble_ms=1200)
    async with browser(app) as client:
        page = (await client.get("/api/talk", headers=SAME_SITE)).json()
        group = (await client.get(f"/api/talk?chat={GROUP}", headers=SAME_SITE)).json()
    mine, dom = page["messages"]
    assert "turn" not in mine  # the owner's own message
    assert dom["turn"]["model"] == "example/chat-model" and dom["turn"]["input_tokens"] == 100
    assert all("turn" not in message for message in group["messages"])  # only your DM says how a turn ran


def test_a_chat_search_hit_opens_that_chat_in_talk():
    hit = global_search.Hit("chat", "Weekend crew", "lunch", str(GROUP))
    assert _href(hit) == f"/app?chat={GROUP}"


async def test_the_status_pill_opens_the_chat_dom_is_replying_in(chats, browser, monkeypatch):
    app = chats
    monkeypatch.setattr(app.dispatch, "turn_running", lambda chat_id=None: chat_id in (None, GROUP))
    async with browser(app) as client:
        status = (await client.get("/api/shell")).json()["status"]
    assert status["line"] == "replying in Weekend crew" and status["href"] == f"/app?chat={GROUP}"

