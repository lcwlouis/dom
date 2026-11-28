"""Talk beyond the owner DM (v0.9.0 item 14): the page opens any approved chat, as the Chats page shows it (one line per
message in a friend's chat or a group), with that chat's turn traces, and adds a note to that chat's context that Dom
sees on his next turn there."""

from __future__ import annotations

import pytest

from dom import turn_log
from dom.models import StoredMessage
from test_tracer import JSON, SAME_SITE, flush, traced  # noqa: F401  (traced is a fixture)
from tghelpers import OWNER

GROUP = -5001
FRIEND_DM = 2002
LONG = "We could meet at the station at six and then walk over to the market for dinner, unless it rains again tonight, " * 2


async def _record(app, chat_id: int, text: str, msg_id: int, role: str = "user", sender: str = "Alex") -> None:
    await app.store.record_new_message(StoredMessage(
        chat_id=str(chat_id), role=role, text=text, msg_id=msg_id, is_bot=role == "assistant", sender_name=sender,
        created_at=app.dispatch.now().isoformat(), visibility_scope=app.store.visibility_for(chat_id),
    ))


@pytest.fixture
async def chats(traced):  # noqa: F811
    app, writer = traced()
    await app.store.set_chat_auth_status(OWNER, "approved", title="Owner")
    await app.store.set_chat_auth_status(GROUP, "approved", title="Weekend crew")
    await _record(app, OWNER, "hi Dom", 1)
    await _record(app, GROUP, LONG, 1)
    await _record(app, GROUP, "Sounds good to me.", 2, role="assistant")
    return app, writer


async def test_the_first_page_lists_the_approved_chats_with_your_dm_first(chats, browser):
    app, _ = chats
    async with browser(app) as client:
        page = (await client.get("/api/talk", headers=SAME_SITE)).json()
        assert page["chat_id"] == OWNER
        assert page["chats"][0] == {"id": OWNER, "title": "Your DM", "scope": "owner_dm"}
        assert {"id": GROUP, "title": "Weekend crew", "scope": "group"} in page["chats"]
        # A poll carries no list: it is only for the first page.
        assert "chats" not in (await client.get("/api/talk?after=0", headers=SAME_SITE)).json()


async def test_another_chat_reads_one_line_per_message_with_who_wrote_it(chats, browser):
    app, _ = chats
    async with browser(app) as client:
        page = (await client.get(f"/api/talk?chat={GROUP}", headers=SAME_SITE)).json()
    assert page["chat_id"] == GROUP and page["full"] is False
    first, reply = page["messages"]
    # The dashboard is not a place to read friends' chats: a line, enough to recognise it, as Chats shows it.
    assert first["who"] == "Alex" and first["text"].endswith("…") and len(first["text"]) <= 120
    assert first["kind"] == "message" and first["media"] is None
    assert reply["who"] == "Dom" and reply["mine"] is True and reply["text"] == "Sounds good to me."


async def test_another_chats_media_shows_only_its_kind(chats, browser):
    app, _ = chats
    await app.store.record_new_message(StoredMessage(
        chat_id=str(GROUP), role="user", text="", msg_id=3, sender_name="Alex", created_at=app.dispatch.now().isoformat(),
        visibility_scope=app.store.visibility_for(GROUP),
        media_json='{"kind": "photo", "file_id": "x", "description": "A private-looking photo description"}',
    ))
    async with browser(app) as client:
        page = (await client.get(f"/api/talk?chat={GROUP}", headers=SAME_SITE)).json()
    assert page["messages"][-1]["media"] == {"kind": "photo", "url": None, "description": None}


async def test_your_dm_stays_in_full(chats, browser):
    app, _ = chats
    async with browser(app) as client:
        page = (await client.get(f"/api/talk?chat={OWNER}", headers=SAME_SITE)).json()
    assert page["full"] is True and [message["text"] for message in page["messages"]] == ["hi Dom"]


async def test_an_unknown_or_unapproved_chat_is_refused(chats, browser):
    app, _ = chats
    async with browser(app) as client:
        assert (await client.get(f"/api/talk?chat={FRIEND_DM}", headers=SAME_SITE)).status_code == 404
        note = await client.post("/api/talk/note", json={"chat_id": FRIEND_DM, "text": "hello"}, headers=JSON)
        assert note.status_code == 404
    assert await app.store.get_recent_chat_messages(FRIEND_DM) == ([], None)


async def test_another_chats_traces_come_with_it(chats, browser):
    app, writer = chats
    trace = turn_log.TurnTrace(chat_id=GROUP, scope="group", started=app.dispatch.now().timestamp())
    trace.row_id = 7
    trace.add_event("note", {"text": "a group turn"})
    await writer.write(trace)
    async with browser(app) as client:
        page = (await client.get(f"/api/talk?chat={GROUP}&trace=1&after=0&trace_after=0", headers=SAME_SITE)).json()
        assert [part["turn_id"] for part in page["turns"]] == [7]
        mine = (await client.get("/api/talk?trace=1&after=0&trace_after=0", headers=SAME_SITE)).json()
        assert mine["turns"] == []


async def test_a_note_joins_that_chats_context_and_shows_as_an_event(chats, browser):
    app, _ = chats
    async with browser(app) as client:
        response = await client.post("/api/talk/note", json={"chat_id": GROUP, "text": "  Alex's birthday is on Friday.  "}, headers=JSON)
        assert response.status_code == 200, response.text
        assert response.json()["message"] == "Dom will see that note on his next turn in Weekend crew."
        page = (await client.get(f"/api/talk?chat={GROUP}", headers=SAME_SITE)).json()
    event = page["messages"][-1]
    assert event["kind"] == "event" and event["text"] == "The owner added a note on the dashboard: Alex's birthday is on Friday."
    # What Dom reads in that chat: an event in its window, not a message from anyone.
    stored, _ = await app.store.get_recent_chat_messages(GROUP, include_events=True)
    assert stored[0].role == "event" and stored[0].msg_id is None
    # The owner's DM log says what was done, as every dashboard action does.
    dm, _ = await app.store.get_recent_chat_messages(OWNER, include_events=True)
    assert any(row.role == "event" and "added a note for Dom in Weekend crew" in row.text for row in dm)
    # Nothing went to Telegram.
    assert not [call for call in app.bot.calls if call[0] == "send"]


async def test_a_note_is_bounded_redacted_and_not_for_your_dm(chats, browser, monkeypatch):
    app, _ = chats
    monkeypatch.setattr("dom.web.api_talk.redact_secrets", lambda text, config=None: text.replace("sk-hidden", "[redacted]"))
    async with browser(app) as client:
        assert (await client.post("/api/talk/note", json={"chat_id": GROUP, "text": "   "}, headers=JSON)).status_code == 400
        too_long = await client.post("/api/talk/note", json={"chat_id": GROUP, "text": "x" * 501}, headers=JSON)
        assert too_long.status_code == 422
        dm = await client.post("/api/talk/note", json={"chat_id": OWNER, "text": "hello"}, headers=JSON)
        assert dm.status_code == 400 and "DM" in dm.json()["detail"]
        assert (await client.post("/api/talk/note", json={"chat_id": GROUP, "text": "hi"}, headers={"Content-Type": "application/json"})).status_code == 403
        await client.post("/api/talk/note", json={"chat_id": GROUP, "text": "key sk-hidden"}, headers=JSON)
    rows, _ = await app.store.get_recent_chat_messages(GROUP, include_events=True)
    assert rows[0].text == "The owner added a note on the dashboard: key [redacted]"
