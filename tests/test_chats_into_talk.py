"""Chats merged into Talk (Stage 1, S4): the chat switcher's list with each chat's last line, Send as Dom from a
group's info, the turn behind each of Dom's messages in the DM's conversation, and links that open a chat in Talk."""

from __future__ import annotations

import pytest

from dom import global_search
from dom.models import VISIBILITY_OWNER_PRIVATE, StoredMessage
from dom.web.api_search import _href
from test_cross_chat_auto_send import client, use_jev  # noqa: F401  (client is a fixture)
from test_tracer import JSON, SAME_SITE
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
    assert data["relay"] is True  # the "Send messages to other chats without a card" switch's default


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


async def test_send_as_dom_queues_the_owners_words_for_a_group(chats, browser, client):  # noqa: F811
    app = chats
    use_jev(app, client, 0.1)
    async with browser(app) as web:
        response = await web.post("/api/talk/relay", json={"chat_id": GROUP, "text": "lunch at 2", "confirm": True}, headers=JSON)
    assert response.status_code == 200, response.text
    assert response.json()["message"].startswith("Queued for Weekend crew.")
    [item] = await app.store.cross_chat_items()
    assert int(item["target_chat_id"]) == GROUP and item["text"] == "lunch at 2"


@pytest.mark.parametrize(("body", "status"), [
    ({"chat_id": GROUP, "text": "lunch at 2"}, 422),  # no confirm step
    ({"chat_id": GROUP, "text": "lunch at 2", "confirm": False}, 422),
    ({"chat_id": FRIEND, "text": "hi", "confirm": True}, 409),  # a friend's DM: Dom drafts those
    ({"chat_id": OWNER, "text": "hi", "confirm": True}, 409),
    ({"chat_id": -9999, "text": "hi", "confirm": True}, 409),  # not an approved group
    ({"chat_id": GROUP, "text": "   ", "confirm": True}, 409),
])
async def test_send_as_dom_refuses_anything_but_a_confirmed_message_to_an_approved_group(chats, browser, body, status):
    async with browser(chats) as client:
        response = await client.post("/api/talk/relay", json=body, headers=JSON)
    assert response.status_code == status
    assert await chats.store.cross_chat_items() == []


async def test_send_as_dom_waits_for_the_switch_and_a_clean_leak_check(chats, browser, client):  # noqa: F811
    app = chats
    app.config = app.config.model_copy(update={"cross_chat_auto_send": False})
    body = {"chat_id": GROUP, "text": "lunch at 2", "confirm": True}
    async with browser(app) as web:
        off = await web.post("/api/talk/relay", json=body, headers=JSON)
        assert off.status_code == 409 and "Send messages to other chats without a card" in off.json()["detail"]
        app.config = app.config.model_copy(update={"cross_chat_auto_send": True})
        use_jev(app, client, 0.9)
        raised = await web.post("/api/talk/relay", json=body, headers=JSON)
        assert raised.status_code == 409 and "leak check" in raised.json()["detail"]
        # Owner-only and same-origin, like every dashboard write.
        assert (await web.post("/api/talk/relay", json=body, headers={**JSON, "Authorization": ""})).status_code == 403
        assert (await web.post("/api/talk/relay", json=body, headers={"Content-Type": "application/json"})).status_code == 403
    assert await app.store.cross_chat_items() == []


def test_a_chat_search_hit_opens_that_chat_in_talk():
    hit = global_search.Hit("chat", "Weekend crew", "lunch", str(GROUP))
    assert _href(hit) == f"/app?chat={GROUP}"


async def test_the_status_pill_opens_the_chat_dom_is_replying_in(chats, browser, monkeypatch):
    app = chats
    monkeypatch.setattr(app.dispatch, "turn_running", lambda chat_id=None: chat_id in (None, GROUP))
    async with browser(app) as client:
        status = (await client.get("/api/shell")).json()["status"]
    assert status["line"] == "replying in Weekend crew" and status["href"] == f"/app?chat={GROUP}"

