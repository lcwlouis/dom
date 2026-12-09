"""O5 (docs/superpowers/specs/2026-12-08-stage6-optimisation.md §4.4): the chat window reads through a (chat_id, id)
index, and the search index is rewritten only when a column it holds changes."""
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from dom.models import StoredMessage
from dom.store.store import MIGRATIONS, MIGRATIONS_DIR, TARGET_VERSION, Store, migrate_database

OWNER_ID = 111


def msg(msg_id=1, text="hello", chat_id="-100", **kw) -> StoredMessage:
    return StoredMessage(
        chat_id=chat_id, msg_id=msg_id, text=text, visibility_scope=f"chat:{chat_id}",
        sender_handle="@alan", sender_name="Alan", created_at="2026-11-18T10:00:00+00:00", **kw,
    )


def _plan(conn: sqlite3.Connection, sql: str, args: tuple) -> str:
    return " | ".join(row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + sql, args))


class SearchIndexTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = Store(Path(self._tmp.name), owner_id=OWNER_ID)
        self.addCleanup(self.store.close)
        self.conn = self.store._conn

    def _writes(self, sql: str, args: tuple) -> int:
        """Rows written by one statement, its triggers' search-index writes included."""
        before = self.conn.total_changes
        self.conn.execute(sql, args)
        return self.conn.total_changes - before

    async def test_window_reads_use_the_index_without_a_temporary_sort(self):
        """The store's own window and Talk-page reads, as they run, for the owner's DM and a group."""
        for chat in (str(OWNER_ID), "-100"):
            await self.store.record_new_message(msg(chat_id=chat, text="hi"))
        seen: list[str] = []
        self.conn.set_trace_callback(seen.append)
        try:
            for chat in (str(OWNER_ID), "-100"):
                await self.store.get_recent_chat_window(chat)
                await self.store.get_recent_chat_window(chat, through_id=5, thread_id=3, filter_thread=True)
                await self.store.get_window_from(chat, (1, "t"), 40)
                await self.store.get_recent_chat_messages(chat, before_id=500)
                await self.store.get_chat_messages_after(chat, 0)
        finally:
            self.conn.set_trace_callback(None)
        reads = [q for q in seen if q.lstrip().startswith("SELECT") and "FROM messages WHERE chat_id" in q
                 and "ORDER BY id" in q]
        self.assertEqual(len(reads), 10)
        for query in reads:
            plan = _plan(self.conn, query, ())
            self.assertNotIn("TEMP B-TREE", plan, query)
            self.assertIn("idx_messages_chat_id", plan, query)

    def test_a_lookup_by_message_id_still_uses_an_index(self):
        plan = _plan(self.conn, "SELECT id FROM messages WHERE chat_id = ? AND msg_id = ? AND is_deleted = 0 "
                     "ORDER BY id DESC LIMIT 1", ("-100", 7))
        self.assertIn("idx_messages_chat_msg_unique", plan)
        names = {r[0] for r in self.conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
        self.assertNotIn("idx_messages_chat_msg_id", names)

    async def test_an_update_off_the_search_columns_leaves_the_search_row_alone(self):
        rid = await self.store.record_new_message(msg(text="supper at utown", media_json=json.dumps({"kind": "photo"})))
        self.assertEqual(self._writes("UPDATE messages SET pac_seen = 1 WHERE id = ?", (rid,)), 1)
        self.assertEqual(self._writes("UPDATE messages SET media_json = ?, updated_at = ? WHERE id = ?",
                                      ('{"kind": "photo", "description": "a cat"}', "t", rid)), 1)
        self.assertEqual(self._writes("UPDATE messages SET is_command = 0, authored = 1 WHERE id = ?", (rid,)), 1)
        self.assertEqual(len(await self.store.search_chat_history("utown", "-100")), 1)

    async def test_an_edit_and_a_delete_still_update_the_search_row(self):
        await self.store.record_new_message(msg(msg_id=1, text="supper at utown"))
        await self.store.record_new_message(msg(msg_id=2, text="lunch at the deck"))
        await self.store.record_message_edit("-100", 1, "dinner at clementi")
        self.assertEqual(await self.store.search_chat_history("utown", "-100"), [])
        self.assertEqual(len(await self.store.search_chat_history("clementi", "-100")), 1)
        await self.store.record_message_delete("-100", [2])
        self.assertEqual(await self.store.search_chat_history("deck", "-100"), [])
        self.conn.execute("INSERT INTO messages_fts(messages_fts) VALUES ('integrity-check')")  # raises if out of step

    async def test_a_sender_rename_reaches_the_search_row(self):
        rid = await self.store.record_new_message(msg(text="hi there"))
        self.assertGreater(self._writes("UPDATE messages SET sender_name = 'Bertrand' WHERE id = ?", (rid,)), 1)
        self.conn.execute("INSERT INTO messages_fts(messages_fts) VALUES ('integrity-check')")


def _database_at(path: Path, version: int) -> None:
    conn = sqlite3.connect(path, isolation_level=None)
    for v, name in MIGRATIONS:
        if v > version:
            break
        conn.executescript((MIGRATIONS_DIR / name).read_text())
    assert conn.execute("PRAGMA user_version").fetchone()[0] == version
    conn.close()


class IndexMigrationTests(unittest.TestCase):
    def test_a_database_at_70_takes_the_index_migration_with_a_backup(self):
        self.assertEqual([(v, n) for v, n in MIGRATIONS if v > 70][0], (71, "0070_message_window_index.sql"))
        with tempfile.TemporaryDirectory() as d:
            db = Path(d) / "state.db"
            _database_at(db, 70)
            conn = sqlite3.connect(db, isolation_level=None)
            conn.execute("INSERT INTO messages (chat_id, msg_id, role, visibility_scope, text, created_at) "
                         "VALUES ('c', 1, 'user', 'chat:c', 'old row about utown', 't')")
            conn.close()

            self.assertEqual(migrate_database(db), TARGET_VERSION)
            self.assertTrue((Path(d) / "state.db.v70.bak").exists())
            conn = sqlite3.connect(db, isolation_level=None)
            names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master")}
            self.assertIn("idx_messages_chat_id", names)
            self.assertNotIn("idx_messages_chat_msg_id", names)
            trigger = conn.execute("SELECT sql FROM sqlite_master WHERE name = 'messages_au'").fetchone()[0]
            self.assertIn("AFTER UPDATE OF text", trigger)
            self.assertEqual(conn.execute("SELECT text FROM messages_fts WHERE messages_fts MATCH 'utown'").fetchall(),
                             [("old row about utown",)])
            conn.close()
            self.assertEqual(migrate_database(db), TARGET_VERSION)  # running again changes nothing

    def test_the_migration_runs_twice_without_error(self):
        with tempfile.TemporaryDirectory() as d:
            db = Path(d) / "state.db"
            _database_at(db, 71)
            conn = sqlite3.connect(db, isolation_level=None)
            conn.executescript((MIGRATIONS_DIR / "0070_message_window_index.sql").read_text())
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 71)
            conn.close()
