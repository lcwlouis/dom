"""state.db on disk: owner-only files, and a bounded set of pre-migration snapshots."""

import os
import sqlite3
import stat
from contextlib import closing

from dom.store.store import MIGRATIONS, MIGRATIONS_DIR, SNAPSHOTS_KEPT, TARGET_VERSION, Store, migrate_database


def mode(path):
    return stat.S_IMODE(path.stat().st_mode)


def at_version(db, version):
    with closing(sqlite3.connect(db)) as conn:
        for _, filename in [(number, name) for number, name in MIGRATIONS if number <= version]:
            conn.executescript((MIGRATIONS_DIR / filename).read_text())


def test_the_database_its_wal_files_and_snapshots_are_owner_only(tmp_path):
    old = os.umask(0o022)
    try:
        at_version(tmp_path / "state.db", 70)
        os.chmod(tmp_path / "state.db", 0o644)  # made by an older release
        store = Store(tmp_path, owner_id=1)
        try:
            store._conn.execute("CREATE TABLE IF NOT EXISTS probe (x)")
            files = [tmp_path / name for name in ("state.db", "state.db-wal", "state.db-shm", "state.db.v70.bak")]
            assert all(path.exists() for path in files)
            assert {path.name: mode(path) for path in files} == {path.name: 0o600 for path in files}
        finally:
            store.close()
        fresh = tmp_path / "fresh"
        Store(fresh, owner_id=1).close()
        assert mode(fresh / "state.db") == 0o600
    finally:
        os.umask(old)


def test_only_the_newest_snapshots_are_kept_and_never_the_one_just_taken(tmp_path):
    db = tmp_path / "state.db"
    at_version(db, 70)
    for version in (3, 12, 41, 58, 69):
        (tmp_path / f"state.db.v{version}.bak").write_bytes(b"old snapshot")
    keep = [tmp_path / "state.db.bak.notes", tmp_path / "state.db.vx.bak", tmp_path / "other.db.v1.bak"]
    for path in keep:
        path.write_text("not a snapshot")
    assert migrate_database(db) == TARGET_VERSION
    kept = sorted(path.name for path in tmp_path.glob("state.db.v*.bak") if path.name != "state.db.vx.bak")
    assert SNAPSHOTS_KEPT == 3
    assert kept == ["state.db.v58.bak", "state.db.v69.bak", "state.db.v70.bak"]  # v70: taken before this migration
    assert all(path.exists() for path in keep)
    with closing(sqlite3.connect(tmp_path / "state.db.v70.bak")) as snapshot:
        assert snapshot.execute("PRAGMA user_version").fetchone()[0] == 70


def test_correction_index_includes_decided_cards_and_tolerates_legacy_rows(tmp_path):
    from dom.store.proposals import correction_card

    db = tmp_path / "state.db"
    at_version(db, 85)
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.executemany(
            "INSERT INTO proposals(kind,title,body_json,status,created_at,source) "
            "VALUES ('memory_edit','edit',?,'rejected','2026-01-01','chat')",
            [("unreadable",), ("{}",), ('{"request":{"message":47,"key":"47:old"}}',)],
        )
    assert migrate_database(db) == TARGET_VERSION
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        rows = conn.execute(
            "SELECT id FROM proposals INDEXED BY idx_proposals_memory_request "
            "WHERE kind = 'memory_edit' AND json_valid(body_json) AND json_extract(body_json, '$.request.message') IS NOT NULL"
        ).fetchall()
        assert rows == [(3,)]
        assert correction_card(conn, 47, "47:old") == (3, "rejected")
        assert correction_card(conn, 47, "47:new") is None
        assert correction_card(conn, 23, "47:old") is None


def test_active_lookups_upgrade_keeps_main_messages_and_pre_upgrade_snapshot(tmp_path):
    db = tmp_path / "state.db"
    at_version(db, 85)
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.executemany(
            "INSERT INTO proposals(kind,title,body_json,status,created_at,source) "
            "VALUES ('plugin',?,'{}',?,'2026-01-01','test')",
            [("old", "expired"), ("new", "pending")],
        )
        conn.executemany(
            "INSERT INTO messages (chat_id,role,visibility_scope,text,created_at,thread_id) "
            "VALUES ('1','user','chat:1',?,'2026-12-01T00:00:00+00:00',?)",
            [("main", None), ("thread", -1), ("topic", 5)],
        )
    assert migrate_database(db) == migrate_database(db) == TARGET_VERSION
    for path, upgraded in [(db, True), (tmp_path / "state.db.v85.bak", False)]:
        with closing(sqlite3.connect(path)) as conn:
            assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)
            assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
            assert conn.execute("PRAGMA user_version").fetchone()[0] == (TARGET_VERSION if upgraded else 85)
            assert conn.execute("SELECT text FROM messages ORDER BY id").fetchall() == [("main",), ("thread",), ("topic",)]
            assert ("idx_messages_thread" in [r[1] for r in conn.execute("PRAGMA index_list(messages)")]) == upgraded
            indexes = {r[1] for r in conn.execute("PRAGMA index_list(proposals)")}
            assert ("idx_proposals_pending_kind" in indexes) == upgraded
            assert ("idx_proposals_memory_request" in indexes) == upgraded
            for table, name in [("reminders", "idx_reminders_active_due"), ("desktop_tasks", "idx_desktop_active_chat")]:
                partial = {r[1] for r in conn.execute(f"PRAGMA index_list({table})") if r[4]}
                assert (name in partial) == upgraded
            assert conn.execute("SELECT title FROM proposals ORDER BY id").fetchall() == [("old",), ("new",)]
            if upgraded:
                assert conn.execute(
                    "SELECT title FROM proposals INDEXED BY idx_proposals_pending_kind "
                    "WHERE kind = 'plugin' AND status = 'pending'"
                ).fetchall() == [("new",)]
                assert conn.execute(
                    "SELECT text FROM messages INDEXED BY idx_messages_thread WHERE thread_id IS NOT NULL ORDER BY id",
                ).fetchall() == [("thread",), ("topic",)]
