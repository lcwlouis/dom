"""Owner slash commands from the dashboard's Talk page: shared handling, transcript mirroring and isolation."""

from __future__ import annotations

import base64
import json
import sqlite3

from dom import talk
from dom.presence import parse_habits
from dom.store.store import MIGRATIONS, MIGRATIONS_DIR, TARGET_VERSION, migrate_database
from dom.telegram import handlers
from test_plugin_surfaces import SURFACES, approve as approve_plugin, fake_runner
from test_tracer import JSON, SAME_SITE, traced  # noqa: F401
from tghelpers import FRIEND, GROUP, OWNER, drain_dispatch, tg


async def _post(client, text: str, **extra):
    return await client.post("/api/talk/send", json={"text": text, **extra}, headers=JSON)


async def test_wake_and_sleep_from_talk_match_telegram_and_mirror_transcript(traced, browser):
    app, _ = traced()
    app.dispatch.now.at = app.dispatch.now.at.replace(hour=2)  # night: Dom is asleep
    habits = parse_habits("")
    assert (await app.dispatch.presence.state(OWNER, habits))[0] == "asleep"

    async with browser(app) as client:
        wake = await _post(client, "/wake")
        assert wake.status_code == 200, wake.text
        assert wake.json()["command"] is True
        assert await app.dispatch.presence.is_online(OWNER, habits)

        sleep = await _post(client, "/sleep")
        assert sleep.status_code == 200, sleep.text
        assert sleep.json()["command"] is True
        assert (await app.dispatch.presence.state(OWNER, habits))[0] == "asleep"

        page = (await client.get("/api/talk", headers=SAME_SITE)).json()

    assert [(m["who"], m["mine"], m["origin"], m["text"]) for m in page["messages"]] == [
        ("You", False, "dashboard", "/wake"),
        ("Dom", True, None, "Dom is up."),
        ("You", False, "dashboard", "/sleep"),
        ("Dom", True, None, "Dom is asleep."),
    ]
    assert [c[2] for c in app.bot.of("send", OWNER)] == [
        f"{talk.MIRROR} /wake", "Dom is up.", f"{talk.MIRROR} /sleep", "Dom is asleep.",
    ]
    assert app.script.requests == []
    assert await app.store.get_unread(OWNER) == (0, None)
    assert [m for m in await app.store.get_recent_chat_window(OWNER) if m.role != "event"] == []


async def test_wake_from_talk_preserves_earlier_unread_messages(traced, browser):
    app, _ = traced(json.dumps({"no_response": False, "react": None, "bubbles": [{"text": "got it!"}]}))
    app.dispatch.now.at = app.dispatch.now.at.replace(hour=2)
    await handlers.handle_message(app, tg(chat_id=OWNER, sender=OWNER, text="remember this while asleep", msg_id=1))
    await drain_dispatch(app.dispatch)
    assert await app.store.get_unread(OWNER) != (0, None)
    assert app.script.requests == []

    async with browser(app) as client:
        wake = await _post(client, "/wake")
        assert wake.status_code == 200
        await drain_dispatch(app.dispatch)

    assert len(app.script.requests) == 1
    assert await app.store.get_unread(OWNER) == (0, None)
    sent = [c[2] for c in app.bot.of("send", OWNER)]
    assert sent[0] == f"{talk.MIRROR} /wake" and set(sent[1:]) == {"Dom is up.", "got it!"}


async def test_pending_and_bad_wake_args_from_talk(traced, browser):
    app, _ = traced()
    async with browser(app) as client:
        empty_pending = await _post(client, "/pending")
        assert empty_pending.status_code == 200 and empty_pending.json()["command"] is True
        bad_wake = await _post(client, "/wake notanumber")
        assert bad_wake.status_code == 200 and bad_wake.json()["command"] is True
        page = (await client.get("/api/talk", headers=SAME_SITE)).json()
    replies = [m["text"] for m in page["messages"] if m["mine"]]
    assert "No chats waiting for approval." in replies
    assert "Use /wake or /wake <chat_id>." in replies


async def test_commands_with_arguments_work_from_talk(traced, browser):
    app, _ = traced()
    (app.home.root / "config.toml").write_text(
        'owner_id = 111\n[models.chat]\nbase_url = "https://llm.test/v1"\nmodel = "m"\n',
    )
    await app.store.set_chat_auth_status(GROUP, "approved", title="Weekend crew")

    async with browser(app) as client:
        # /wake and /sleep targeting another approved chat (with arguments)
        w = await _post(client, f"/wake {GROUP}")
        assert w.status_code == 200 and await app.dispatch.presence.is_online(GROUP, parse_habits(""))
        s = await _post(client, f"/sleep {GROUP}")
        assert s.status_code == 200 and not await app.dispatch.presence.is_online(GROUP, parse_habits(""))

        # /wake with an unknown chat id replies "unknown chat" as in Telegram
        bad = await _post(client, "/wake 424242")
        assert bad.status_code == 200

        # /assistant with arguments
        on = await _post(client, "/assistant on")
        assert on.status_code == 200 and app.config.assistant.enabled is True
        maybe = await _post(client, "/assistant maybe")
        assert maybe.status_code == 200

        # /fresh and /fresh undo
        fresh = await _post(client, "/fresh")
        assert fresh.status_code == 200
        undo = await _post(client, "/fresh undo")
        assert undo.status_code == 200

        # /status renders view.plain in Talk
        status = await _post(client, "/status")
        assert status.status_code == 200

        page = (await client.get("/api/talk", headers=SAME_SITE)).json()

    replies = [m["text"] for m in page["messages"] if m["mine"]]
    assert "unknown chat" in replies
    assert any("Assistant mode is on." in r for r in replies)
    assert any("Use /assistant on, /assistant off or /assistant status." in r for r in replies)
    assert any("Started your DM fresh." in r for r in replies)
    assert any("earlier messages back" in r for r in replies)
    assert any("Weekend crew" in r for r in replies)
    assert app.script.requests == []


async def test_unknown_command_from_talk_answers_like_telegram(traced, browser):
    app, _ = traced(json.dumps({"no_response": False, "react": None, "bubbles": [{"text": "not sure what /bogus means"}]}))
    await app.dispatch.presence.go_online(OWNER, parse_habits(""))

    async with browser(app) as client:
        res = await _post(client, "/bogus hello")
        assert res.status_code == 200, res.text
        assert res.json()["command"] is False
        await drain_dispatch(app.dispatch)
        page = (await client.get("/api/talk", headers=SAME_SITE)).json()

    assert len(app.script.requests) == 1
    assert [(m["who"], m["origin"], m["text"]) for m in page["messages"]] == [
        ("You", "dashboard", "/bogus hello"),
        ("Dom", None, "not sure what /bogus means"),
    ]
    assert [c[2] for c in app.bot.of("send", OWNER)] == [
        f"{talk.MIRROR} /bogus hello", "not sure what /bogus means",
    ]


async def test_addressed_commands_match_telegram_bot_username(traced, browser):
    app, _ = traced()
    app.dispatch.now.at = app.dispatch.now.at.replace(hour=2)
    habits = parse_habits("")

    async with browser(app) as client:
        # Addressed to this bot -> runs /wake
        ours = await _post(client, "/wake@" + app.bot_username)
        assert ours.status_code == 200 and ours.json()["command"] is True
        assert await app.dispatch.presence.is_online(OWNER, habits)

        # Addressed to another bot -> not a command for Dom, goes through normal chat turn
        theirs = await _post(client, "/sleep@" + "otherbot")
        assert theirs.status_code == 200 and theirs.json()["command"] is False
        assert await app.dispatch.presence.is_online(OWNER, habits)
        await drain_dispatch(app.dispatch)

    assert len(app.script.requests) == 1


async def test_plugin_command_with_arguments_works_from_talk(traced, browser, monkeypatch):
    app, _ = traced()
    await approve_plugin(app, browser, manifest=SURFACES, monkeypatch=monkeypatch)
    calls = fake_runner(app, monkeypatch, result="28C and clear in Tokyo")
    await app.dispatch.presence.go_online(OWNER, parse_habits(""))

    async with browser(app) as client:
        res = await _post(client, "/weather Tokyo")
        assert res.status_code == 200 and res.json()["command"] is True
        page = (await client.get("/api/talk", headers=SAME_SITE)).json()

    assert calls == [{"command": "weather", "args": "Tokyo", "scope": "owner_dm"}]
    assert [(m["who"], m["text"]) for m in page["messages"]] == [
        ("You", "/weather Tokyo"),
        ("Dom", "28C and clear in Tokyo"),
    ]


async def test_relay_and_import_and_export_work_from_talk(traced, browser, monkeypatch):
    app, _ = traced()
    app.config = app.config.model_copy(update={"cross_chat_auto_send": True})
    await app.store.set_chat_auth_status(GROUP, "approved", title="Weekend crew")

    async def fake_document(chat_id, document, **kw):
        app.bot._next_id += 1
        app.bot.calls.append(("document", chat_id, (document.filename, document.data), kw))
        from types import SimpleNamespace
        return SimpleNamespace(message_id=app.bot._next_id)

    monkeypatch.setattr(app.bot, "send_document", fake_document)

    async with browser(app) as client:
        relay = await _post(client, '/relay "Weekend crew" dinner at seven')
        assert relay.status_code == 200 and relay.json()["command"] is True

        bare_import = await _post(client, "/import")
        assert bare_import.status_code == 200 and bare_import.json()["command"] is True

        txt = base64.b64encode(b"- Likes espresso\n").decode()
        file_import = await _post(client, "/import claude", file=txt, name="notes.txt")
        assert file_import.status_code == 200 and file_import.json()["command"] is True

        exported = await _post(client, "/export")
        assert exported.status_code == 200 and exported.json()["command"] is True

        page = (await client.get("/api/talk", headers=SAME_SITE)).json()

    texts = [m["text"] for m in page["messages"] if m["mine"]]
    assert any("Not sent:" in t for t in texts)  # Jev is off in this fixture, exact same refusal as Telegram DM
    assert any("Paste the prompt below" in t for t in texts)
    assert any("Imported from claude" in t or "pending" in t.lower() or "fact" in t.lower() for t in texts)
    assert any("Everything Dom remembers, as a zip." in t for t in texts)
    assert not (app.home.root / "workspace" / "inbox" / "notes.txt").exists()


async def test_talk_commands_stay_owner_only(traced, monkeypatch):
    from httpx import ASGITransport, AsyncClient
    from dom.web.app import create_app
    from dom.web.auth import Auth
    from test_web_auth import ORIGIN, TOKEN

    app, _ = traced()
    monkeypatch.setenv("DOM_TEST_TOKEN", TOKEN)
    config = app.config.model_copy(update={"web": app.config.web.model_copy(update={"dev_token_env": "DOM_TEST_TOKEN"})})
    web = create_app(app, Auth(config))
    # Without owner credentials, /api/talk/send is refused
    async with AsyncClient(transport=ASGITransport(app=web), base_url=ORIGIN) as client:
        res = await client.post("/api/talk/send", json={"text": "/wake"}, headers=JSON)
    assert res.status_code in (401, 403)
    assert app.bot.of("send", OWNER) == []


async def test_telegram_dm_command_appears_in_talk_without_colliding_with_msg_id(traced, browser):
    app, _ = traced(json.dumps({"no_response": False, "react": None, "bubbles": [{"text": "hey!"}]}))
    await handlers.handle_message(app, tg(chat_id=OWNER, sender=OWNER, text="/wake", msg_id=1))
    # A subsequent real Telegram message with default msg_id=1 must NOT be deduplicated against /wake.
    await handlers.handle_message(app, tg(chat_id=OWNER, sender=OWNER, text="hello", msg_id=1))
    await drain_dispatch(app.dispatch)

    async with browser(app) as client:
        page = (await client.get("/api/talk", headers=SAME_SITE)).json()

    assert [(m["who"], m["origin"], m["text"]) for m in page["messages"]] == [
        ("You", None, "/wake"),
        ("Dom", None, "Dom is up."),
        ("You", None, "hello"),
        ("Dom", None, "hey!"),
    ]


def test_command_message_migration_preserves_existing_rows(tmp_path):
    db = tmp_path / "state.db"
    with sqlite3.connect(db) as conn:
        for version, name in MIGRATIONS:
            if version < 50:
                conn.executescript((MIGRATIONS_DIR / name).read_text())
        conn.execute(
            "INSERT INTO chats (chat_id, chat_type, authorization_status, visibility_scope, updated_at) "
            "VALUES ('111', 'private', 'approved', 'owner_private', '2026-01-01T00:00:00+00:00')"
        )
        conn.execute(
            "INSERT INTO messages (chat_id, msg_id, role, visibility_scope, text, created_at) "
            "VALUES ('111', 1, 'user', 'owner_private', 'hi', '2026-01-01T00:00:00+00:00')"
        )
    assert migrate_database(db) == TARGET_VERSION == 50
    with sqlite3.connect(db) as conn:
        row = conn.execute("SELECT text, is_command FROM messages WHERE chat_id = '111'").fetchone()
    assert row == ("hi", 0)
