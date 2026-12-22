"""Dashboard query costs and equivalence on fictional histories."""

import json
from types import SimpleNamespace

import pytest

from dom import context_view, global_search, window
from dom.home import Home
from dom.knowledge import KnowledgeIndex
from dom.store import Store
from dom.store.store import REMOVED_REPLY

AT = "2026-12-21T12:00:00+00:00"
PHOTO = '{"file":"picture.jpg","kind":"photo"}'


@pytest.fixture
def store(tmp_path):
    db = Store(tmp_path, owner_id=111)
    yield db
    db.close()


def messages(store, chat, rows):
    with store._tx() as conn:
        conn.executemany(
            "INSERT INTO messages (chat_id, msg_id, role, text, visibility_scope, created_at, thread_id, media_json, "
            "is_deleted, is_command, pac_seen) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            ((str(chat), n, opts.get("role", "assistant"), f"tea {n}", opts.get("scope", f"chat:{chat}"),
              opts.get("at", AT), opts.get("topic"), opts.get("media"), opts.get("deleted", 0),
              opts.get("command", 0), opts.get("pac", 0)) for n, opts in rows),
        )


async def steps(store, call):
    count = 0

    def progress():
        nonlocal count
        count += 100
        return 0

    store._conn.set_progress_handler(progress, 100)
    try:
        return await call(), count
    finally:
        store._conn.set_progress_handler(None, 0)


async def test_home_seeks_last_sent_row_per_approved_chat(store):
    for chat in (111, -11, -12, -13):
        await store.set_chat_auth_status(chat, "approved")
    messages(store, 111, [(n, {}) for n in range(1, 3001)])
    messages(store, -11, [(1, {}), (2, {"pac": 2, "media": PHOTO}), (3, {"deleted": 1}),
                          (4, {"command": 1}), (5, {"role": "user"}), (None, {})])
    messages(store, -12, [(23, {}), (8, {"at": "2026-12-20"})])
    await store.set_chat_auth_status(-14, "pending_approval")
    messages(store, -14, [(1, {})])
    rows, work = await steps(store, store.recent_replies)
    assert [(row["chat_id"], row["text"], row["media_json"]) for row in rows] == [
        ("-11", REMOVED_REPLY, None), ("111", "tea 3000", None), ("-12", "tea 8", None),
    ]
    assert await store.recent_replies(1) == rows[:1]
    assert work < 2000  # the latest row is close in every approved chat


async def test_media_paging_ties_and_kept_files_remain_distinct(store):
    messages(store, 111, [(1, {}), (2, {"media": PHOTO}), (3, {"media": "invalid"}),
                          (4, {"media": '{"file_id":"remote"}'}), (5, {"media": PHOTO, "pac": 2})])
    messages(store, -12, [(1, {"role": "user", "media": '{"strips":["a"]}'}), (2, {"media": PHOTO}),
                          (3, {"media": PHOTO, "deleted": 1})])
    first = await store.media_library(limit=2)
    assert [(row["chat_id"], row["msg_id"]) for row in first] == [("-12", 2), ("111", 4)]
    assert [row["msg_id"] for row in await store.media_library(before=(AT, first[-1]["id"]))] == [2]
    assert [row["msg_id"] for row in await store.media_library(chat_id=111)] == [4, 2]
    assert [row["msg_id"] for row in await store.kept_media(oldest_first=True)] == [2, 5, 1, 2, 3]


@pytest.mark.parametrize("mode", ["meaning", "entity"])
async def test_index_only_search_keeps_other_kinds_and_skips_discarded_reads(store, tmp_path, monkeypatch, mode):
    home = Home(tmp_path)
    home._write_regular("briefs/2026-11-01-a-brief.md", "# A brief\n\n## Problem\n\ntea problem\n")
    home._write_regular("skills/tea/SKILL.md", "---\nname: tea\ndescription: brew\n---\nsteep tea")
    messages(store, 111, [(1, {"role": "user"})])
    index = KnowledgeIndex(store, home)
    await index.refresh()
    plain = await global_search.search_all(store, home, "tea", mode=mode)
    assert plain["chat"] and plain["brief"] and plain["skill"]

    def discarded(*args, **kwargs):
        pytest.fail("index-only mode repeated a keyword search it would discard")

    monkeypatch.setattr(store, "search_chat_history", discarded)
    monkeypatch.setattr(global_search, "_search_memory", discarded)
    monkeypatch.setattr(global_search, "_search_archive", discarded)
    found = await global_search.search_all(store, home, "tea", mode=mode, knowledge=index)
    assert found["brief"] == plain["brief"] and found["skill"] == plain["skill"]
    # Without a vector provider, meaning still falls back to the index's own keyword hits.
    assert [hit.text for hit in found["chat"]] == (["tea 1"] if mode == "meaning" else [])


async def test_many_topic_context_matches_individual_previews_without_rescanning_each_history(store):
    await store.set_chat_auth_status(-12, "approved")
    config = SimpleNamespace(window_size=20, window_budget_tokens=6400, window_keep_tokens=6100, group_own_history=3)
    app = SimpleNamespace(store=store, config=config)
    topics = [-3, 0, *range(1, 23)]
    messages(store, -12, [(n, {"topic": topics[n % 24], "role": "user" if n % 5 else "assistant"})
                          for n in range(1, 4001)])
    messages(store, -12, [(4001, {"role": "event"}), (4002, {"topic": -3, "pac": 2, "media": PHOTO}),
                          (4003, {"topic": 24, "deleted": 1}), (4004, {"topic": 25, "command": 1}),
                          (4005, {"topic": 26, "scope": "owner_private"}), (4006, {"role": "user"})])
    await store.kv_set("window:-12:-3", json.dumps({"id": 3850, "at": AT, "fixed": 6500, "trims": 4}))
    for cursor in (0, 4006):
        if cursor:
            await window.start_fresh(store, -12, 3700, AT)
        await store.advance_memory_cursor(-12, cursor)

        async def individual():
            return [await context_view._window(app, -12, t, f"Topic {t}" if t is not None else "General")
                    for t in [None, *await store.chat_topics(-12)]]

        expected, original = await steps(store, individual)
        shown, work = await steps(store, lambda: context_view._windows(app, -12))
        assert shown == expected
        assert shown[1]["trim_blocked"] == (cursor == 0)
        assert work < original * 0.7


async def test_context_drops_its_row_hint_after_a_write_or_undo(store):
    await store.set_chat_auth_status(-12, "approved")
    messages(store, -12, [(1, {"topic": 7}), (2, {"topic": 7}), (3, {"topic": 7})])
    hints = await store.topic_rows(-12, [7], 3, (2, AT))

    async def preview(start):
        rows = await store.get_window_from(-12, start, 3, thread_id=7, filter_thread=True, topic_rows=hints)
        return [m.msg_id for m in rows]

    assert await preview((2, AT)) == [2, 3]
    assert await preview(None) == [1, 2, 3]
    messages(store, -12, [(4, {"topic": 7})])
    assert await preview((2, AT)) == [2, 3, 4]


async def test_context_rechecks_the_hint_after_a_concurrent_commit(store, monkeypatch):
    import sqlite3

    messages(store, -12, [(1, {"topic": 7})])
    hints = await store.topic_rows(-12, [7], 3, None)
    path = store._conn.execute("PRAGMA database_list").fetchone()[2]
    original = store._window_version

    def interleaved():
        before = original()
        monkeypatch.setattr(store, "_window_version", original)
        writer = sqlite3.connect(path)
        try:
            with writer:
                writer.execute("UPDATE messages SET id=9, msg_id=9 WHERE msg_id=1")
        finally:
            writer.close()
        return before

    monkeypatch.setattr(store, "_window_version", interleaved)
    rows = await store.get_window_from(-12, None, 3, thread_id=7, filter_thread=True, topic_rows=hints)
    assert [row.msg_id for row in rows] == [9]
