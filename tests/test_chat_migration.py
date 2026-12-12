"""A group upgraded to a supergroup keeps what belongs to it: every chat-keyed row and `chat:<id>` audience moves to
the new id in the migration's one transaction, and a destination that only holds an untouched pending row merges."""

from __future__ import annotations

import asyncio
import json
import re
from datetime import datetime, timedelta, timezone

import pytest
from aiogram.exceptions import TelegramForbiddenError, TelegramMigrateToChat, TelegramNetworkError
from aiogram.methods import GetChat
from aiogram.types import Chat
from test_telegram import membership
from tghelpers import FRIEND, OWNER, tg

from dom.memory import db, engine
from dom.memory import prompt as layered
from dom.models import StoredMessage
from dom.store import Store
from dom.store import chats
from dom.store.chats import CHAT_COLUMNS, CHAT_KEYS_ELSEWHERE, UPGRADE_LEFT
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



def test_chat_ids_inside_json_and_kv_keys_are_listed_by_hand():
    """No schema shows these, so the column check cannot find them: a new one must be added here and to the map."""
    assert set(CHAT_KEYS_ELSEWHERE) == {
        "memory_inbox.payload_json $.chat_id",
        "proposals.body_json $.target_chat_id",
        "kv pending_era:<chat>",
        "kv era_suspect:<chat>",
        f"kv {UPGRADE_LEFT}<chat>",
    }


def test_upgrade_moves_an_inbox_cards_chat(store):
    def card(conn):
        unit = engine.open_unit(conn, "memory_pass", "test", chat_id=str(OLD))
        unit.inbox_create("unfiled", "someone is moving", "who said it?", payload=json.dumps({"chat_id": str(OLD)}))
    tx(store, card)
    store._migrate_chat(str(OLD), str(NEW), "Book Club")
    assert json.loads(one(store, "SELECT payload_json FROM memory_inbox")[0]) == {"chat_id": str(NEW)}


def recorded_upgrade(store):
    """An upgrade an older release recorded: only the alias and the supergroup's row."""
    store._conn.execute("INSERT INTO chat_migrations (old_chat_id, new_chat_id, migrated_at) VALUES (?, ?, ?)",
                        (str(OLD), str(NEW), NOW))


def test_start_up_never_overwrites_what_the_supergroup_already_has(store, tmp_path):
    seed(store, tmp_path)
    recorded_upgrade(store)
    store._set_chat_auth_status(str(NEW), "approved", "Book Club", None, None)
    store._conn.execute("INSERT INTO plugin_chat_storage (name, chat_id, value_json) VALUES ('tally', ?, "
                        "'{\"count\": 99}')", (str(NEW),))
    for chat in (OLD, NEW):
        store._conn.execute("INSERT INTO video_watched (chat_id, url, at) VALUES (?, 'https://v.test/1', ?)",
                            (str(chat), NOW))
    store.close()
    reopened = Store(tmp_path, owner_id=OWNER)
    try:
        kept = dict(reopened._conn.execute("SELECT chat_id, value_json FROM plugin_chat_storage").fetchall())
        assert kept == {str(NEW): '{"count": 99}', str(OLD): '{"count": 3}'}  # newer wins; the old stays put
        assert one(reopened, "SELECT COUNT(*) FROM video_watched WHERE chat_id = ?", str(NEW))[0] == 1
        assert one(reopened, "SELECT chat_id FROM mind_rules WHERE scope = 'chat'")[0] == NEW  # the rest still moved
    finally:
        reopened.close()


def test_start_up_skips_a_supergroup_the_owner_forgot(store, tmp_path):
    seed(store, tmp_path)  # an open online session would need the supergroup's chat row
    recorded_upgrade(store)
    store.close()
    reopened = Store(tmp_path, owner_id=OWNER)
    try:
        assert one(reopened, "SELECT chat_id FROM online_sessions")[0] == str(OLD)
        assert one(reopened, "SELECT chat_id FROM mind_rules WHERE scope = 'chat'")[0] == OLD  # nothing comes back
    finally:
        reopened.close()


def test_a_failing_start_up_repair_never_keeps_dom_from_starting(store, tmp_path, monkeypatch, caplog):
    recorded_upgrade(store)
    store._set_chat_auth_status(str(NEW), "approved", "Book Club", None, None)
    store.close()

    def broken(*args):
        raise RuntimeError("disk on fire")

    monkeypatch.setattr(chats.ChatsMixin, "_move_chat_rows", staticmethod(broken))
    reopened = Store(tmp_path, owner_id=OWNER)
    reopened.close()
    assert "could not finish moving group" in caplog.text


async def test_a_transient_telegram_error_is_asked_again(make_app):
    app = make_app()
    await app.store.set_chat_auth_status(OLD, "approved", title="Book Club")
    answers = [TelegramNetworkError(method=GetChat(chat_id=OLD), message="timeout"),
               TelegramMigrateToChat(method=GetChat(chat_id=OLD), message="upgraded", migrate_to_chat_id=NEW)]

    async def get_chat(chat_id, **kw):
        raise answers.pop(0)

    app.bot.get_chat = get_chat
    update = membership("left", chat_id=OLD, title="Book Club").model_copy(
        update={"chat": Chat(id=OLD, type="group", title="Book Club")})
    await handlers.handle_my_chat_member(app, update)
    assert answers == []
    assert (await app.store.get_chat_auth_status(NEW))["authorization_status"] == "approved"


@pytest.mark.parametrize(("minutes_ago", "expected"), [(1, "approved"), (30, "left")])
def test_a_group_marked_left_just_before_its_upgrade_keeps_its_status(store, minutes_ago, expected):
    """Telegram could not say the group was upgraded, so the "left" went through; the upgrade's own message moments
    later still carries the approval, not "left". A group that left long ago stays left."""
    store._set_chat_auth_status(str(OLD), "left", None, None, None)
    at = (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).isoformat()
    store._conn.execute("UPDATE kv SET value = ? WHERE key = ?",
                        (json.dumps({"status": "approved", "at": at}), UPGRADE_LEFT + str(OLD)))
    assert store._migrate_chat(str(OLD), str(NEW), "")[0] == "migrated"
    assert store._read_chat_auth(store._conn, str(NEW))["authorization_status"] == expected
    assert one(store, "SELECT COUNT(*) FROM kv WHERE key = ?", UPGRADE_LEFT + str(OLD))[0] == 0


async def test_the_owner_hears_when_an_upgrade_cannot_carry_the_group(make_app):
    app = make_app()
    await app.store.set_chat_auth_status(OLD, "approved", title="Book Club")
    await app.store.set_chat_auth_status(NEW, "approved", title="Book Club")
    assert await app.dispatch.migrate_chat(OLD, NEW, "Book Club") == "conflict"
    [sent] = [c[2] for c in app.bot.of("send", OWNER)]
    assert "Book Club became a supergroup" in sent


FORGET_TABLES = {
    "plugin_chat_storage": "chat_id", "plugin_shares": "chat_id", "plugin_uploads": "chat_id", "pac_heard": "chat_id",
    "mind": "source_chat_id", "pac_views": "chat_id", "pac_evidence": "chat_id", "pac_card_state": "chat_id",
    "messages": "chat_id", "side_threads": "chat_id",
}


def chat_data(store, chat):
    """A row for `chat` in every table forgetting a chat clears, and a transcript."""
    run, key = store._conn.execute, str(chat)
    run("INSERT OR IGNORE INTO plugins (name, status, hash, manifest_json, updated_at) "
        "VALUES ('tally', 'approved', 'h', '{}', ?)", (NOW,))
    run("INSERT INTO plugin_chat_storage (name, chat_id, value_json) VALUES ('tally', ?, '{}')", (key,))
    run("INSERT INTO plugin_shares (id, plugin, chat_id, scope, posted_by, created_at, expires_at) "
        "VALUES (?, 'tally', ?, 'group', 'owner', ?, ?)", (f"share{key}", key, NOW, LATER))
    run("INSERT INTO plugin_uploads (id, plugin, chat_id, viewer, kind, size, created_at) "
        "VALUES (?, 'tally', ?, 'v', 'png', 3, ?)", (f"up{key}", key, NOW))
    history = run("INSERT INTO pac_history (position, event_id, started_at, ended_at) VALUES ('activity', 1, ?, ?)",
                  (NOW, NOW)).lastrowid
    heard = run("INSERT INTO pac_heard (history_id, chat_id, rendering, from_at) VALUES (?, ?, 'general', ?)",
                (history, chat, NOW)).lastrowid
    run("INSERT INTO pac_reply_heard (message_id, heard_id) VALUES (?, ?)", (abs(chat), heard))
    run("INSERT INTO mind (kind, source_chat_id, source_scope, gist, created_at, updated_at, expires_at) "
        "VALUES ('happening', ?, 'group', 'gist', ?, ?, ?)", (chat, NOW, NOW, LATER))
    run("INSERT INTO pac_views (chat_id) VALUES (?)", (chat,))
    run("INSERT INTO pac_evidence (entry_id, chat_id) VALUES (1, ?)", (chat,))
    run("INSERT INTO pac_card_state (entry_id, chat_id) VALUES (1, ?)", (chat,))
    run("INSERT INTO pac_levels (subject, audience, level, origin, changed_at) VALUES ('f:x', ?, 'general', 'tap', ?)",
        (f"chat:{chat}", NOW))
    run("INSERT INTO messages (chat_id, role, visibility_scope, text, created_at) VALUES (?, 'user', 'group', 'hi', ?)",
        (key, NOW))
    run("INSERT INTO side_threads (chat_id, thread_id, kind, title, origin, created_at) "
        "VALUES (?, 1, 'topic', 'T', 'dashboard', ?)", (key, NOW))
    transcript = store.home / "transcripts" / f"{key}.jsonl"
    transcript.parent.mkdir(parents=True, exist_ok=True)
    transcript.write_text("{}\n")


def held_by(store, chat):
    """How many rows of `chat` each table holds, and whether its transcript is still there."""
    counts = {table: one(store, f"SELECT COUNT(*) FROM {table} WHERE {column} = ?", chat)[0]
              for table, column in FORGET_TABLES.items()}
    counts["pac_levels"] = one(store, "SELECT COUNT(*) FROM pac_levels WHERE audience = ?", f"chat:{chat}")[0]
    counts["transcript"] = int((store.home / "transcripts" / f"{chat}.jsonl").exists())
    return counts


def upgraded_with_data(store):
    assert store._migrate_chat(str(OLD), str(NEW), "Book Club")[0] == "migrated"
    store._conn.execute("DELETE FROM messages")  # the upgrade's own event line
    store._conn.execute("DELETE FROM pac_history")
    for chat in (OLD, NEW):
        chat_data(store, chat)


def test_forgetting_the_old_group_never_touches_its_supergroup(store):
    """The old group's row is `left` after the upgrade, so the owner can forget it: that reaches the old id only."""
    upgraded_with_data(store)
    before = held_by(store, NEW)
    assert set(before.values()) == {1}

    assert store._forget_chat(str(OLD), delete_history=True)

    assert held_by(store, NEW) == before
    assert set(held_by(store, OLD).values()) == {0}
    assert one(store, "SELECT authorization_status FROM chats WHERE chat_id = ?", str(NEW))[0] == "approved"
    assert store._resolve_chat_id(str(OLD)) == str(NEW)  # a late update from the old id still finds the supergroup


def test_forgetting_the_supergroup_takes_the_old_groups_leftovers(store):
    upgraded_with_data(store)
    store._conn.execute("UPDATE chats SET authorization_status = 'left' WHERE chat_id = ?", (str(NEW),))

    assert store._forget_chat(str(NEW), delete_history=True)

    for chat in (OLD, NEW):
        assert set(held_by(store, chat).values()) == {0}, chat
    assert one(store, "SELECT COUNT(*) FROM chat_migrations")[0] == 0


def test_forgetting_the_old_group_drops_its_upgrade_record_when_the_supergroup_is_gone_even_beside_a_null_chat_id(store):
    """`chats.chat_id` is a text primary key, which SQLite lets hold NULL: a NULL beside the others must not keep the record."""
    upgraded_with_data(store)
    store._conn.execute("DELETE FROM chats WHERE chat_id = ?", (str(NEW),))
    store._conn.execute("INSERT INTO chats (chat_id, chat_type, visibility_scope, updated_at) VALUES (NULL, 'group', 'group', ?)", (NOW,))
    assert one(store, "SELECT COUNT(*) FROM chats WHERE chat_id IS NULL")[0] == 1

    assert store._forget_chat(str(OLD), delete_history=True)

    assert one(store, "SELECT COUNT(*) FROM chat_migrations")[0] == 0


def test_a_mind_item_keeps_the_chat_its_message_is_in(store):
    """`mind.source_chat_id` follows the group; the message it rests on stays in the old chat, numbered as it was."""
    item = store._conn.execute(
        "INSERT INTO mind (kind, source_chat_id, source_msg_chat_id, source_scope, source_msg_id, gist, created_at, "
        "updated_at, expires_at) VALUES ('news', ?, ?, 'group', 5, 'quiz moved', ?, ?, ?) RETURNING id",
        (OLD, OLD, NOW, NOW, LATER),
    ).fetchone()[0]
    store._migrate_chat(str(OLD), str(NEW), "Book Club")
    assert tuple(one(store, "SELECT source_chat_id, source_msg_chat_id FROM mind WHERE id = ?", item)) == (NEW, OLD)


def test_a_mind_item_an_earlier_build_moved_finds_its_message_in_the_old_chat(store, tmp_path):
    """Dominic Dev ran an upgrade with a build that moved `mind.source_chat_id` and had no message chat: an item noted
    before the upgrade rests on a message in the old chat, one noted after it on the supergroup's own."""
    store._conn.execute("INSERT INTO chat_migrations (old_chat_id, new_chat_id, migrated_at) VALUES (?, ?, ?)",
                        (str(OLD), str(NEW), NOW))
    store._set_chat_auth_status(str(NEW), "approved", "Book Club", None, None)
    before, after = "2026-12-10T07:00:00+00:00", "2026-12-10T09:00:00+00:00"
    for created in (before, after):
        store._conn.execute(
            "INSERT INTO mind (kind, source_chat_id, source_msg_chat_id, source_scope, source_msg_id, gist, "
            "created_at, updated_at, expires_at) VALUES ('news', ?, ?, 'group', 5, 'quiz moved', ?, ?, ?)",
            (NEW, NEW, created, created, LATER),
        )
    store._conn.execute("ALTER TABLE mind DROP COLUMN source_msg_chat_id")
    store._conn.execute("PRAGMA user_version = 76")
    store.close()
    reopened = Store(tmp_path, owner_id=OWNER)
    try:
        rows = reopened._conn.execute("SELECT source_chat_id, source_msg_chat_id FROM mind ORDER BY id").fetchall()
        assert [tuple(row) for row in rows] == [(NEW, OLD), (NEW, NEW)]
    finally:
        reopened.close()


async def test_the_pass_on_switch_follows_the_group_to_its_supergroup(store):
    store._migrate_chat(str(OLD), str(NEW), "Book Club")
    assert await store.may_pass_on(OLD) and await store.may_pass_on(NEW)
    assert await store.set_may_pass_on(OLD, False)  # the old id, from a page or card made before the upgrade
    assert not await store.may_pass_on(NEW) and not await store.may_pass_on(OLD)
    assert await store.set_may_pass_on(NEW, True)
    assert await store.may_pass_on(OLD)


async def test_a_chat_dom_has_no_row_for_passes_nothing_on(store):
    assert not await store.may_pass_on(-777)
    assert not await store.set_may_pass_on(-777, True)


async def test_an_ask_on_the_supergroups_own_message_is_noted_after_the_upgrade(store):
    """An ask noted on the old group's message 5 is not the supergroup's message 5: that one gets its own item."""
    at = datetime.fromisoformat(NOW)
    ask = {"source_scope": "group", "gist": "needs the owner", "expires_at": at + timedelta(days=1), "source_msg_id": 5}
    assert await store.add_mind_ask(OLD, at, dict(ask)) is not None
    store._migrate_chat(str(OLD), str(NEW), "Book Club")
    await store.add_owner_delivery("alert", NEW, "Ping", "", at, sender=FRIEND, msg_id=5, ask=dict(ask))
    rows = store._conn.execute("SELECT source_chat_id, source_msg_chat_id FROM mind ORDER BY id").fetchall()
    assert [tuple(row) for row in rows] == [(NEW, OLD), (NEW, NEW)]
