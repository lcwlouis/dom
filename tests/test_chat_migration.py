"""A group upgraded to a supergroup keeps what belongs to it: every chat-keyed row and `chat:<id>` audience moves to
the new id in the migration's one transaction, and a destination that only holds an untouched pending row merges."""

from __future__ import annotations

import asyncio
import re

import pytest
from aiogram.exceptions import TelegramForbiddenError, TelegramMigrateToChat
from aiogram.methods import GetChat
from aiogram.types import Chat
from test_telegram import membership
from tghelpers import FRIEND, OWNER, tg

from dom.memory import db, engine
from dom.memory import prompt as layered
from dom.models import StoredMessage
from dom.store import Store
from dom.store.chats import CHAT_COLUMNS
from dom.telegram import handlers

OLD, NEW = -4242, -1004242
NOW = "2026-12-10T08:00:00+00:00"
LATER = "2099-01-01T00:00:00+00:00"

# Columns whose name says they hold a bare chat id, plus those that hold a `chat:<id>` key.
KEY_COLUMNS = {"audience", "target", "visibility_override", "visibility_scope", "entity_key"}


def test_every_chat_column_is_handled_by_migration(tmp_path):
    """A new column holding a chat id must say what an upgrade does with it (`dom.store.chats.CHAT_COLUMNS`)."""
    store = Store(tmp_path, owner_id=OWNER)
    found = {
        (table, column)
        for (table,) in store._conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        for (_, column, *_rest) in store._conn.execute(f"PRAGMA table_info('{table}')")
        if re.search(r"chat(_id)?$", column) or column in KEY_COLUMNS
    }
    store.close()
    assert found - CHAT_COLUMNS.keys() == set(), "say in CHAT_COLUMNS whether these move on a group upgrade"
    assert CHAT_COLUMNS.keys() - found == set(), "CHAT_COLUMNS names columns the schema no longer has"


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path, owner_id=OWNER)
    s._set_chat_auth_status(str(OLD), "approved", "Book Club", None, None)
    yield s
    s.close()


def tx(store, fn):
    with store._tx() as conn:
        return fn(conn)


def one(store, sql, *args):
    return store._conn.execute(sql, args).fetchone()


def seed(store, root):
    """Something in every table an upgrade moves, on the old id."""
    def layered_memory(conn):
        unit = engine.open_unit(conn, "owner", "test", chat_id=str(OLD))
        group = db.group_entity(conn, OWNER, OLD, "Book Club")
        unit.add(group, "GROUP-PAGE meets on Fridays", voice="inferred", source_kind="chat",
                 source_chat_id=str(OLD), layer="warm")  # on the group's page
        friend = db.person_entity(conn, OWNER, FRIEND, "Fran")
        unit.add(friend, "FRIEND-NARROWED reading Dune", voice="inferred", source_kind="owner",
                 layer="hot", override=f"chat:{OLD}")
    tx(store, layered_memory)
    run = store._conn.execute
    run("INSERT INTO mind_rules (scope, chat_id, effect, created_at) VALUES ('chat', ?, 'never', ?)", (OLD, NOW))
    run("INSERT INTO mind_rules (scope, chat_id, target_chat_id, effect, created_at) VALUES ('pair', ?, ?, 'ask', ?)",
        (FRIEND, OLD, NOW))
    run("INSERT INTO booking_offers (chat_id, scope, minutes, slots, state, created_at, expires_at) "
        "VALUES (?, 'group', 30, '[]', 'offered', ?, ?)", (OLD, NOW, LATER))
    run("INSERT INTO reminders (chat_id, text, due_at, importance, repeat, created_at) "
        "VALUES (?, 'bring the book', ?, 'normal', '', ?)", (str(OLD), LATER, NOW))
    run("INSERT INTO reminders (chat_id, text, due_at, importance, repeat, status, created_at, fired_at) "
        "VALUES (?, 'old news', ?, 'normal', '', 'done', ?, ?)", (str(OLD), NOW, NOW, NOW))
    run("INSERT INTO scheduled_jobs (job_id, job_kind, importance, target_chat_id, visibility_scope, schedule_expr, "
        "prompt_or_script, created_at) VALUES ('j1', 'cron', 'normal', ?, ?, '0 9 * * *', 'hi', ?)",
        (str(OLD), f"chat:{OLD}", NOW))
    run("INSERT INTO online_sessions (chat_id, started_at, ends_at) VALUES (?, ?, ?)", (str(OLD), NOW, LATER))
    run("INSERT INTO plugins (name, status, hash, manifest_json, updated_at) VALUES ('tally', 'approved', 'h', '{}', ?)",
        (NOW,))
    run("INSERT INTO plugin_chat_storage (name, chat_id, value_json) VALUES ('tally', ?, '{\"count\": 3}')", (str(OLD),))
    run("INSERT INTO plugin_shares (id, plugin, chat_id, scope, posted_by, created_at, expires_at) "
        "VALUES ('share1', 'tally', ?, 'group', 'owner', ?, ?)", (str(OLD), NOW, LATER))
    run("INSERT INTO plugin_uploads (id, plugin, chat_id, viewer, kind, size, created_at) "
        "VALUES ('up1', 'tally', ?, 'v', 'png', 3, ?)", (str(OLD), NOW))
    upload = root / "plugin-uploads" / "tally" / str(OLD) / "up1.png"
    upload.parent.mkdir(parents=True)
    upload.write_bytes(b"png")


def shown_in(store, chat_id):
    """What the group's prompt holds of layered memory."""
    views = tx(store, lambda conn: layered.render(conn, OWNER, "group", chat_id, []))
    return "\n".join((views.shared, *views.notes.values()))


def test_upgrade_moves_memory_rules_and_page_data(store, tmp_path):
    seed(store, tmp_path)
    assert "GROUP-PAGE" in shown_in(store, OLD)

    assert store._migrate_chat(str(OLD), str(NEW), "Book Club") == ("migrated", "Book Club")

    shown = shown_in(store, NEW)  # CC1: the group's facts and a fact narrowed to it follow the upgrade
    assert "GROUP-PAGE meets on Fridays" in shown and "FRIEND-NARROWED reading Dune" in shown
    group = one(store, "SELECT entity_key, telegram_chat_id FROM memory_entities WHERE kind = 'group'")
    assert tuple(group) == (str(NEW), str(NEW))
    assert one(store, "SELECT COUNT(*) FROM memory_facts WHERE source_chat_id = ? OR visibility_override = ?",
               str(OLD), f"chat:{OLD}")[0] == 0
    # CC4: the owner's per-chat rules
    assert [tuple(r) for r in store._conn.execute("SELECT scope, chat_id, target_chat_id FROM mind_rules ORDER BY id")] \
        == [("chat", NEW, None), ("pair", FRIEND, NEW)]
    assert one(store, "SELECT chat_id FROM booking_offers")[0] == NEW
    reminders = dict(store._conn.execute("SELECT text, chat_id FROM reminders").fetchall())
    assert reminders == {"bring the book": str(NEW), "old news": str(OLD)}  # what already fired stays with history
    assert tuple(one(store, "SELECT target_chat_id, visibility_scope FROM scheduled_jobs")) == (str(NEW), f"chat:{NEW}")
    assert one(store, "SELECT chat_id FROM online_sessions")[0] == str(NEW)
    # PL6: plugin page data, shares and uploads, with the upload's file
    for table in ("plugin_chat_storage", "plugin_shares", "plugin_uploads"):
        assert one(store, f"SELECT chat_id FROM {table}")[0] == str(NEW), table
    assert (tmp_path / "plugin-uploads" / "tally" / str(NEW) / "up1.png").read_bytes() == b"png"
    assert not (tmp_path / "plugin-uploads" / "tally" / str(OLD)).exists()
    # History stays where it was said.
    assert one(store, "SELECT chat_id FROM memory_change_units")[0] == str(OLD)


def test_replaying_an_upgrade_changes_nothing(store, tmp_path):
    seed(store, tmp_path)
    store._migrate_chat(str(OLD), str(NEW), "Book Club")
    before = store._conn.execute("SELECT * FROM memory_facts ORDER BY id").fetchall()
    assert store._migrate_chat(str(OLD), str(NEW), "Book Club") == ("already", "")
    store.close()
    reopened = Store(tmp_path, owner_id=OWNER)  # the start-up repair finds nothing left to move
    try:
        assert [tuple(r) for r in reopened._conn.execute("SELECT * FROM memory_facts ORDER BY id")] \
            == [tuple(r) for r in before]
        assert (tmp_path / "plugin-uploads" / "tally" / str(NEW) / "up1.png").is_file()
    finally:
        reopened.close()


def test_start_up_moves_what_an_older_release_left_behind(store, tmp_path):
    """An upgrade recorded before this release moved only the chat row: the rest moves on the next start."""
    seed(store, tmp_path)
    store._conn.execute("INSERT INTO chat_migrations (old_chat_id, new_chat_id, migrated_at) VALUES (?, ?, ?)",
                        (str(OLD), str(NEW), NOW))
    store._set_chat_auth_status(str(NEW), "approved", "Book Club", None, None)
    store.close()
    reopened = Store(tmp_path, owner_id=OWNER)
    try:
        assert "GROUP-PAGE meets on Fridays" in shown_in(reopened, NEW)
        assert one(reopened, "SELECT chat_id FROM mind_rules WHERE scope = 'chat'")[0] == NEW
        assert (tmp_path / "plugin-uploads" / "tally" / str(NEW) / "up1.png").is_file()
    finally:
        reopened.close()


def test_upgrade_merges_into_an_untouched_pending_destination(store):
    """CC5: the supergroup's first message (or Dom's own membership update) made a pending row before the upgrade
    could run. That row is merged, not a reason to refuse for good."""
    store._set_chat_preset(str(OLD), "classic")
    store._set_chat_auth_status(str(NEW), "pending_approval", "Book Club", "@fran", True)
    with store._tx() as conn:
        store._insert_message(conn, StoredMessage(chat_id=str(NEW), msg_id=1, role="user", text="anyone here?",
                                                  visibility_scope=f"chat:{NEW}", created_at=NOW))

    assert store._migrate_chat(str(OLD), str(NEW), "") == ("migrated", "Book Club")
    auth = store._read_chat_auth(store._conn, str(NEW))
    assert auth["authorization_status"] == "approved"
    assert store._get_chat_personality(str(NEW))[0] == "classic"
    assert store._resolve_chat_id(str(OLD)) == str(NEW)
    assert [m["text"] for m in store._conn.execute("SELECT text FROM messages WHERE chat_id = ? ORDER BY id",
                                                   (str(NEW),))][0] == "anyone here?"


def test_merge_keeps_a_group_page_the_destination_already_had(store):
    with store._tx() as conn:
        db.group_entity(conn, OWNER, OLD, "Book Club")
        db.group_entity(conn, OWNER, NEW, "Book Club")
    store._set_chat_auth_status(str(NEW), "pending_approval", "Book Club", None, None)
    assert store._migrate_chat(str(OLD), str(NEW), "")[0] == "migrated"
    with store._tx() as conn:
        page = db.find_entity(conn, "group", str(NEW))
        assert page is not None and page["telegram_chat_id"] == str(NEW)
        assert db.find_entity(conn, "group", str(OLD))["id"] == page["id"]


async def test_a_supergroup_message_stored_while_the_upgrade_waits_for_a_turn(make_app):
    """CC5 as reported: a turn holds the old group when the upgrade arrives; the supergroup's first message is stored
    while the migration waits for it."""
    app = make_app()
    await app.store.set_chat_auth_status(OLD, "approved", title="Book Club")
    entered, release = asyncio.Event(), asyncio.Event()

    async def turn():
        async with app.dispatch._dispatch_slot(OLD, wait_media=False):
            entered.set()
            await release.wait()

    running = asyncio.create_task(turn())
    await entered.wait()
    migration = asyncio.create_task(app.dispatch.migrate_chat(OLD, NEW, "Book Club"))
    await asyncio.sleep(0)
    await handlers.handle_message(app, tg(NEW, FRIEND, text="anyone here?", msg_id=1, chat_type="supergroup"))
    assert (await app.store.get_chat_auth_status(NEW))["authorization_status"] == "pending_approval"
    release.set()
    assert await asyncio.wait_for(migration, timeout=5) == "migrated"
    await running
    assert (await app.store.get_chat_auth_status(NEW))["authorization_status"] == "approved"
    assert await app.store.resolve_chat_id(OLD) == str(NEW)


@pytest.mark.parametrize("status", ["approved", "ignored", "blocked"])
def test_a_destination_the_owner_already_decided_still_refuses(store, status):
    store._set_chat_auth_status(str(NEW), status, "Elsewhere", None, None)
    assert store._migrate_chat(str(OLD), str(NEW), "")[0] == "conflict"
    assert store._resolve_chat_id(str(OLD)) == str(OLD)


async def test_removed_from_a_group_being_upgraded_migrates_instead(make_app):
    """Suspected order: the old group's "left" can come before the upgrade's service message. Telegram says the old
    id moved, so Dom carries the group over instead of telling the owner he was removed."""
    app = make_app()
    await app.store.set_chat_auth_status(OLD, "approved", title="Book Club")
    asked = []

    async def get_chat(chat_id, **kw):
        asked.append(chat_id)
        raise TelegramMigrateToChat(method=GetChat(chat_id=chat_id), message="upgraded", migrate_to_chat_id=NEW)

    app.bot.get_chat = get_chat
    update = membership("left", chat_id=OLD, title="Book Club").model_copy(
        update={"chat": Chat(id=OLD, type="group", title="Book Club")})
    await handlers.handle_my_chat_member(app, update)
    assert asked == [OLD]
    assert await app.store.resolve_chat_id(OLD) == str(NEW)
    assert (await app.store.get_chat_auth_status(NEW))["authorization_status"] == "approved"
    assert not [c for c in app.bot.of("send", OWNER) if "removed" in c[2]]


async def test_removed_from_a_basic_group_still_says_so(make_app):
    app = make_app()
    await app.store.set_chat_auth_status(OLD, "approved", title="Book Club")

    async def get_chat(chat_id, **kw):
        raise TelegramForbiddenError(method=GetChat(chat_id=chat_id), message="bot was kicked")

    app.bot.get_chat = get_chat
    update = membership("kicked", chat_id=OLD, title="Book Club").model_copy(
        update={"chat": Chat(id=OLD, type="group", title="Book Club")})
    await handlers.handle_my_chat_member(app, update)
    assert (await app.store.get_chat_auth_status(OLD))["authorization_status"] == "left"
    assert [c[2] for c in app.bot.of("send", OWNER)] == ["Dom was removed from Book Club"]

