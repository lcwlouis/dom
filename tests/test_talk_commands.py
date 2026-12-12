"""Owner slash commands from the dashboard's Talk page: shared handling, transcript mirroring and isolation."""

from __future__ import annotations

import asyncio
import base64
import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from dom import eval_tone, talk
from dom.notice import send_notice
from dom.presence import parse_habits
from dom.store.store import MIGRATIONS, MIGRATIONS_DIR, TARGET_VERSION, migrate_database, style_lines
from dom.telegram import handlers
from dom.telegram.executor import send_text
from test_plugin_surfaces import SURFACES, approve as approve_plugin, fake_runner
from test_tracer import JSON, SAME_SITE, traced  # noqa: F401
from tghelpers import GROUP, OWNER, drain_dispatch, tg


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
        await drain_dispatch(app.dispatch)
        assert await app.dispatch.presence.is_online(OWNER, habits)

        sleep = await _post(client, "/sleep")
        assert sleep.status_code == 200, sleep.text
        assert sleep.json()["command"] is True
        await drain_dispatch(app.dispatch)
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
    assert sent == [f"{talk.MIRROR} /wake", "Dom is up.", "got it!"]


@pytest.mark.parametrize("from_talk", [False, True], ids=["telegram", "talk"])
async def test_wake_records_ack_before_catchup_without_capturing_turn_replies(traced, browser, monkeypatch, from_talk):
    app, _ = traced(json.dumps({"no_response": False, "react": None, "bubbles": [{"text": "awake reply"}]}))
    app.dispatch.now.at = app.dispatch.now.at.replace(hour=2)
    await handlers.handle_message(app, tg(chat_id=OWNER, sender=OWNER, text="unread before wake", msg_id=1))
    await drain_dispatch(app.dispatch)

    real_guarded = app.dispatch._guarded_dispatch
    spawned: list[asyncio.Task] = []

    async def leaky_turn(chat_id, habits, waits, *, catch_up=False):
        assert app.bot.of("send", OWNER)[-1][2] == "Dom is up."
        rows = await app.store._run(
            lambda: app.store._conn.execute(
                "SELECT role, text, msg_id, reply_to_msg_id FROM messages "
                "WHERE chat_id = ? AND is_command = 1 ORDER BY id", (str(OWNER),),
            ).fetchall()
        )
        command, acknowledgement = rows
        assert (command["role"], command["text"]) == ("user", "/wake")
        assert command["msg_id"] is not None
        assert tuple(acknowledgement) == ("assistant", "Dom is up.", None, command["msg_id"])
        # Simulate both a direct send_text/send_notice_to during the catch-up turn and a spawned background task.
        await send_text(app.bot, OWNER, "Turn fallback text", sleep=app.sleep)
        await send_notice(app, OWNER, "Tool notice", ["detail"])
        spawned.append(asyncio.create_task(send_text(app.bot, OWNER, "Spawned task text", sleep=app.sleep)))
        await real_guarded(chat_id, habits, waits, catch_up=catch_up)

    monkeypatch.setattr(app.dispatch, "_guarded_dispatch", leaky_turn)

    async with browser(app) as client:
        if from_talk:
            wake = await _post(client, "/wake")
            assert wake.status_code == 200
        else:
            await handlers.handle_message(app, tg(OWNER, OWNER, "/wake", msg_id=2))
        await drain_dispatch(app.dispatch)
        await asyncio.gather(*spawned)
        page = (await client.get("/api/talk", headers=SAME_SITE)).json()

    rows = await app.store._run(
        lambda: app.store._conn.execute(
            "SELECT role, text, is_command FROM messages WHERE chat_id = ? ORDER BY id", (str(OWNER),),
        ).fetchall()
    )
    command_replies = [r["text"] for r in rows if r["role"] == "assistant" and r["is_command"]]
    assert command_replies == ["Dom is up."]
    # Also none of the turn/spawned notices leaked into Talk's command replies.
    assert [m["text"] for m in page["messages"] if m["mine"]] == ["Dom is up.", "awake reply"]


async def test_talk_reminders_records_readable_card_and_sends_numbered_actions(traced, browser):
    app, _ = traced()
    app.config = app.config.model_copy(update={"timezone": "Asia/Singapore"})
    app.dispatch.now.at = datetime(2026, 12, 1, 18, tzinfo=timezone.utc)
    await app.dispatch.reminders.create("2026-12-03T01:45+00:00", "Walk <the> *dog*", repeat="daily")

    async with browser(app) as client:
        response = await _post(client, "/reminders")
        assert response.status_code == 200 and response.json()["command"] is True
        await drain_dispatch(app.dispatch)
        page = (await client.get("/api/talk", headers=SAME_SITE)).json()

    _, _, text, options = app.bot.of("send", OWNER)[-1]
    assert text == "1. Walk <the> *dog*\n    Tomorrow 9:45am · daily"
    assert [b.text for b in options["reply_markup"].inline_keyboard[0]] == ["Cancel 1", "Delete 1"]
    assert [m["text"] for m in page["messages"]] == ["/reminders", text]


@pytest.mark.parametrize("length", [4001, 4100, 4101, 9000])
async def test_a_message_over_the_limit_gets_one_plain_refusal(traced, browser, length):
    from dom import talk
    app, _ = traced()
    async with browser(app) as client:
        res = await _post(client, "x" * length)
    assert res.status_code == 400 and res.json()["detail"] == f"A message can be {talk.MAX_TEXT} characters at most."


async def test_help_on_talk_leaves_out_telegram_only_commands(traced, browser):
    app, _ = traced()
    async with browser(app) as client:
        assert (await _post(client, "/help")).json()["command"] is True
        await drain_dispatch(app.dispatch)
        page = (await client.get("/api/talk", headers=SAME_SITE)).json()
    [listing] = [m["text"] for m in page["messages"] if m["mine"] and m["text"].startswith("Your commands:")]
    assert "/status - " in listing and "/side - " not in listing
    assert "/import - " in listing  # Talk imports an attached file too


async def test_pending_and_bad_wake_args_from_talk(traced, browser):
    app, _ = traced()
    async with browser(app) as client:
        empty_pending = await _post(client, "/pending")
        assert empty_pending.status_code == 200 and empty_pending.json()["command"] is True
        bad_wake = await _post(client, "/wake notanumber")
        assert bad_wake.status_code == 200 and bad_wake.json()["command"] is True
        await drain_dispatch(app.dispatch)
        page = (await client.get("/api/talk", headers=SAME_SITE)).json()
    replies = [m["text"] for m in page["messages"] if m["mine"]]
    assert "Nothing is waiting for you." in replies
    assert "Use /wake or /wake <chat_id>." in replies


async def test_pending_reports_failure_when_prompts_wait_but_all_resends_fail(traced, browser, monkeypatch):
    """Failing on c5471c2b: if chats are pending but every resend fails, /pending must not say none are waiting."""
    app, _ = traced()
    await handlers.handle_message(app, tg(chat_id=GROUP, sender=222, text="let me in", msg_id=1))
    real_send = app.bot.send_message

    async def fail_prompt(chat_id, text, **kw):
        if "Approve?" in text:
            raise RuntimeError("telegram error")
        return await real_send(chat_id, text, **kw)

    monkeypatch.setattr(app.bot, "send_message", fail_prompt)

    async with browser(app) as client:
        res = await _post(client, "/pending")
        assert res.status_code == 200
        await drain_dispatch(app.dispatch)
        page = (await client.get("/api/talk", headers=SAME_SITE)).json()

    replies = [m["text"] for m in page["messages"] if m["mine"]]
    assert replies == ["Couldn't resend the pending approval prompts in Telegram.", "1 thing needs you."]


async def test_commands_with_arguments_work_from_talk(traced, browser):
    app, _ = traced()
    (app.home.root / "config.toml").write_text(
        'owner_id = 111\n[models.chat]\nbase_url = "https://llm.test/v1"\nmodel = "m"\n',
    )
    await app.store.set_chat_auth_status(GROUP, "approved", title="Weekend crew")

    async with browser(app) as client:
        w = await _post(client, f"/wake {GROUP}")
        assert w.status_code == 200
        await drain_dispatch(app.dispatch)
        assert await app.dispatch.presence.is_online(GROUP, parse_habits(""))

        s = await _post(client, f"/sleep {GROUP}")
        assert s.status_code == 200
        await drain_dispatch(app.dispatch)
        assert not await app.dispatch.presence.is_online(GROUP, parse_habits(""))

        bad = await _post(client, "/wake 424242")
        assert bad.status_code == 200

        on = await _post(client, "/assistant on")
        assert on.status_code == 200
        await drain_dispatch(app.dispatch)
        assert app.config.assistant.enabled is True

        maybe = await _post(client, "/assistant maybe")
        assert maybe.status_code == 200

        fresh = await _post(client, "/fresh")
        assert fresh.status_code == 200
        await drain_dispatch(app.dispatch)

        undo = await _post(client, "/fresh undo")
        assert undo.status_code == 200

        status = await _post(client, "/status")
        assert status.status_code == 200
        await drain_dispatch(app.dispatch)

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
        ours = await _post(client, "/wake@" + app.bot_username)
        assert ours.status_code == 200 and ours.json()["command"] is True
        await drain_dispatch(app.dispatch)
        assert await app.dispatch.presence.is_online(OWNER, habits)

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
        await drain_dispatch(app.dispatch)
        page = (await client.get("/api/talk", headers=SAME_SITE)).json()

    assert calls == [{"command": "weather", "args": "Tokyo", "scope": "owner_dm"}]
    assert [(m["who"], m["text"]) for m in page["messages"]] == [
        ("You", "/weather Tokyo"),
        ("Dom", "28C and clear in Tokyo"),
    ]


async def test_unapproved_plugin_command_falls_back_to_ordinary_message_on_talk(traced, browser, monkeypatch):
    """Failing on c5471c2b: if a plugin stops being approved between lookup and run, Talk falls back to Dom's turn."""
    app, _ = traced(json.dumps({"no_response": False, "react": None, "bubbles": [{"text": "fallback answer"}]}))
    await approve_plugin(app, browser, manifest=SURFACES, monkeypatch=monkeypatch)
    await app.dispatch.presence.go_online(OWNER, parse_habits(""))

    from dom.plugins import surfaces

    async def rejected(*args, **kwargs):
        return False

    monkeypatch.setattr(surfaces, "handle_command", rejected)

    async with browser(app) as client:
        res = await _post(client, "/weather Tokyo")
        assert res.status_code == 200
        await drain_dispatch(app.dispatch)
        page = (await client.get("/api/talk", headers=SAME_SITE)).json()

    assert len(app.script.requests) == 1
    assert [(m["who"], m["origin"], m["text"]) for m in page["messages"]] == [
        ("You", "dashboard", "/weather Tokyo"),
        ("Dom", None, "fallback answer"),
    ]


async def test_talk_command_runs_in_background_and_surfaces_failure(traced, browser, monkeypatch):
    """Failing on c5471c2b: slow commands must not block HTTP POST /api/talk/send; failures surface in transcript."""
    app, _ = traced()
    entered = asyncio.Event()
    release = asyncio.Event()

    async def slow_override(chat_id, command, *, before_catch_up=None):
        entered.set()
        await release.wait()
        if before_catch_up is not None:
            await before_catch_up()
        return True

    monkeypatch.setattr(app.dispatch, "override", slow_override)

    async with browser(app) as client:
        res = await _post(client, "/wake")
        assert res.status_code == 200 and res.json()["command"] is True
        await asyncio.wait_for(entered.wait(), timeout=5)
        assert app.talk_commands_running == 1
        assert (await client.get("/api/talk", headers=SAME_SITE)).json()["typing"] is True
        release.set()
        await drain_dispatch(app.dispatch)
        assert app.talk_commands_running == 0
        assert (await client.get("/api/talk", headers=SAME_SITE)).json()["typing"] is False

        async def broken_override(chat_id, command, *, before_catch_up=None):
            raise RuntimeError("boom secret detail")

        monkeypatch.setattr(app.dispatch, "override", broken_override)
        failed = await _post(client, "/sleep")
        assert failed.status_code == 200
        await drain_dispatch(app.dispatch)
        page = (await client.get("/api/talk", headers=SAME_SITE)).json()

    replies = [m["text"] for m in page["messages"] if m["mine"]]
    assert "That command didn't finish: check the logs and try again." in replies
    assert not any("boom secret detail" in r for r in replies)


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

        await drain_dispatch(app.dispatch)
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


async def test_telegram_dm_command_recorded_before_reply_and_dedupes_redelivery(traced, browser):
    """Failing on c5471c2b: Telegram command rows keep msg.msg_id, precede their reply, and dedupe redeliveries."""
    app, _ = traced(json.dumps({"no_response": False, "react": None, "bubbles": [{"text": "hey!"}]}))
    await handlers.handle_message(app, tg(chat_id=OWNER, sender=OWNER, text="/wake", msg_id=42))
    # Redelivered update with the same msg_id=42 must dedupe in messages.
    await handlers.handle_message(app, tg(chat_id=OWNER, sender=OWNER, text="/wake", msg_id=42))
    await handlers.handle_message(app, tg(chat_id=OWNER, sender=OWNER, text="hello", msg_id=43))
    await drain_dispatch(app.dispatch)

    async with browser(app) as client:
        page = (await client.get("/api/talk", headers=SAME_SITE)).json()

    user_wakes = [m for m in page["messages"] if not m["mine"] and m["text"] == "/wake"]
    assert len(user_wakes) == 1 and user_wakes[0]["msg_id"] == 42
    assert [(m["who"], m["text"]) for m in page["messages"][:2]] == [("You", "/wake"), ("Dom", "Dom is up.")]
    assert page["messages"][-2]["text"] == "hello" and page["messages"][-1]["text"] == "hey!"
    assert not await app.store.has_message(OWNER, 42)
    assert await app.store.has_message(OWNER, 43)


async def test_room_style_and_eval_tone_skip_command_rows_and_handle_old_schemas(traced, tmp_path):
    """Failing on c5471c2b: room_lines/style_lines and eval_tone must ignore is_command rows and handle old schemas."""
    app, _ = traced()
    await app.dispatch.presence.go_online(OWNER, parse_habits(""))
    await handlers.handle_message(app, tg(chat_id=OWNER, sender=OWNER, text="normal hello", msg_id=1))
    await drain_dispatch(app.dispatch)
    await handlers.handle_message(app, tg(chat_id=OWNER, sender=OWNER, text="/wake", msg_id=2))
    await handlers.handle_message(app, tg(chat_id=OWNER, sender=OWNER, text="/status", msg_id=3))

    lines = await app.store.room_lines(OWNER, private=True)
    assert [line.text for line in lines] == ["normal hello", "hey"]

    now = datetime.now(timezone.utc)
    at_cmd = (now - timedelta(minutes=10)).isoformat()
    at_media = (now - timedelta(minutes=5)).isoformat()
    conn = app.store._conn
    conn.execute(
        "INSERT INTO messages (chat_id, msg_id, sender_user_id, is_bot, role, visibility_scope, text, created_at, is_command) "
        "VALUES (?, ?, ?, 0, 'user', 'owner_private', 'send me a voice note', ?, 1)",
        (str(OWNER), 90, OWNER, at_cmd),
    )
    conn.execute(
        "INSERT INTO messages (chat_id, msg_id, reply_to_msg_id, is_bot, role, visibility_scope, text, media_json, created_at) "
        "VALUES (?, ?, ?, 1, 'assistant', 'owner_private', '[voice] hi', '{\"kind\": \"voice\"}', ?)",
        (str(OWNER), 91, 90, at_media),
    )
    conn.commit()
    days = eval_tone.media_days(conn, 1, now, str(OWNER))
    assert days is not None and days[0]["asked"] == 0 and days[0]["unprompted"] == 1

    # Older schema without is_command column still works in style_lines and eval_tone.
    old_db = tmp_path / "old.db"
    with sqlite3.connect(old_db) as old:
        for version, name in MIGRATIONS:
            if version < 51:
                old.executescript((MIGRATIONS_DIR / name).read_text())
        old.execute(
            "INSERT INTO chats (chat_id, chat_type, authorization_status, visibility_scope, updated_at) "
            "VALUES ('111', 'private', 'approved', 'owner_private', ?)",
            (now.isoformat(),),
        )
        old.execute(
            "INSERT INTO messages (chat_id, msg_id, role, visibility_scope, text, created_at) "
            "VALUES ('111', 1, 'user', 'owner_private', 'hi from old schema', ?)",
            (now.isoformat(),),
        )
        assert [line.text for line in style_lines(old, chat_id="111")] == ["hi from old schema"]
        assert eval_tone.media_days(old, 1, now, "111") == [{"asked": 0, "unprompted": 0, "nudges": 0}]


def test_command_message_migration_preserves_existing_rows(tmp_path):
    db = tmp_path / "state.db"
    with sqlite3.connect(db) as conn:
        for version, name in MIGRATIONS:
            if version < 51:
                conn.executescript((MIGRATIONS_DIR / name).read_text())
        conn.execute(
            "INSERT INTO chats (chat_id, chat_type, authorization_status, visibility_scope, updated_at) "
            "VALUES ('111', 'private', 'approved', 'owner_private', '2026-01-01T00:00:00+00:00')"
        )
        conn.execute(
            "INSERT INTO messages (chat_id, msg_id, role, visibility_scope, text, created_at) "
            "VALUES ('111', 1, 'user', 'owner_private', 'hi', '2026-01-01T00:00:00+00:00')"
        )
    assert migrate_database(db) == TARGET_VERSION
    with sqlite3.connect(db) as conn:
        row = conn.execute("SELECT text, is_command FROM messages WHERE chat_id = '111'").fetchone()
    assert row == ("hi", 0)
