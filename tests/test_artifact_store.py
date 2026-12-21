"""Private drafts, delivery receipts and real schema upgrades on disposable databases."""

import asyncio
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime
from hashlib import sha256

import pytest

from dom import artifacts as a
from dom import backup
from dom.store.store import MIGRATIONS, MIGRATIONS_DIR, TARGET_VERSION, Store, migrate_database
from tghelpers import OWNER, FRIEND


@pytest.fixture
def store(tmp_path):
    with closing(Store(tmp_path, OWNER)) as instance:
        yield instance


@contextmanager
def fails(status):
    with pytest.raises(a.ArtifactError) as error:
        yield
    assert error.value.status == status


async def draft(store, op="create", text="Saturday 🌧", **changes):
    fields = dict(thread_id=7, message_id=51, title="Weekend", kind="markdown", language=None, body=text)
    return await a.create(store, OWNER, operation_id=op, **(fields | changes))


async def test_restart_scope_retry_and_pinned_history(store):
    first = await draft(store)
    key = first["id"]
    assert datetime.fromisoformat(first["created_at"]).tzinfo
    assert first["version"] == first["current_version"] == 1
    assert first["author"] == "dom"
    assert await draft(store) == first
    second = await draft(store, "new", thread_id=9, message_id=52)
    assert first["id"] != second["id"]
    edit = await a.revise(store, OWNER, key, 1, "Sunday", "edit", "owner")
    assert edit["version"] == 2
    with closing(Store(store.home, OWNER)) as other:
        restored = await a.restore(other, OWNER, key, 2, 1, "restore")
        assert restored["body"] == first["body"]
        assert restored["version"] == restored["current_version"] == 3
        assert await a.restore(other, OWNER, key, 2, 1, "restore") == restored
        assert [(v["version"], v["author"]) for v in restored["history"]] == [
            (3, "owner"), (2, "owner"), (1, "dom")
        ]
        assert await draft(other) == await a.get(other, OWNER, key, 1)
        retry = await a.revise(other, OWNER, key, 1, "Sunday", "edit", "owner")
        assert retry["version"] == 2 and retry["current_version"] == 3
        assert retry["body"] == "Sunday"
        assert await a.listing(other, OWNER) == [
            {k: v for k, v in doc.items() if k not in ("body", "history")} for doc in (restored, second)
        ]
        with fails(409):
            await draft(other, text="changed")
        with fails(409):
            await a.revise(other, OWNER, key, 1, "changed", "edit", "owner")
        with fails(409):
            await a.delete(other, OWNER, key, 2)
        with fails(409):
            await a.restore(other, OWNER, key, 2, 1, "old")
        with fails(404):
            await a.restore(other, OWNER, key, 3, 12, "missing")
        with fails(404):
            await a.get(other, FRIEND, key)
    with closing(Store(store.home, FRIEND)) as new_owner:
        assert await a.listing(new_owner, FRIEND) == []
        with fails(404):
            await a.get(new_owner, FRIEND, key)
        with fails(404):
            await a.get(new_owner, OWNER, key)
        with fails(404):
            await a.revise(new_owner, FRIEND, key, 3, "changed", "write", "owner")
        with fails(404):
            await a.delete(new_owner, FRIEND, key, 3)
    assert await a.get(store, OWNER, key) == restored


async def test_concurrent_writers_and_card_claims(store):
    with closing(Store(store.home, OWNER)) as other:
        one, two = await asyncio.gather(draft(store), draft(other))
        assert one == two
        key = one["id"]
        edits = await asyncio.gather(
            a.revise(store, OWNER, key, 1, "manual", "web", "owner"),
            a.revise(other, OWNER, key, 1, "bot", "telegram", "dom"),
            return_exceptions=True,
        )
        assert sum(isinstance(e, a.ArtifactError) and e.status == 409 for e in edits) == 1
        latest = await a.get(store, OWNER, key)
        assert latest in edits and latest["version"] == 2
        assert sorted(await asyncio.gather(
            a.claim_card(store, OWNER, key, 1), a.claim_card(other, OWNER, key, 1)
        )) == [False, True]
    with closing(Store(store.home, OWNER)) as restarted:
        assert not await a.claim_card(restarted, OWNER, key, 1)
        assert await a.card_message(restarted, OWNER, key, 1) is None
        await a.mark_card(restarted, OWNER, key, 1, 81)
        await a.mark_card(restarted, OWNER, key, 1, 81)
        with fails(409):
            await a.mark_card(restarted, OWNER, key, 1, 82)
        with fails(409):
            await a.mark_card(restarted, OWNER, key, 2, 81)
        await a.mark_card(restarted, OWNER, key, 2, 82)
    assert await a.card_message(store, OWNER, key, 1) == 81
    assert await a.card_target(store, OWNER, 81) == (key, 1)
    assert await a.card_target(store, FRIEND, 81) is None
    assert await a.card_metadata(store, FRIEND, [81]) == {}
    assert await a.card_metadata(store, OWNER, [81, 82, 83]) == {
        n: dict(id=key, version=n-80, title="Weekend") for n in (81, 82)
    }
    await store.adopt_bot(123)
    await store.adopt_bot(124)
    assert await a.card_target(store, OWNER, 81) is None
    assert await a.get(store, OWNER, key) == latest


async def test_delete_removes_all_versions_and_receipts_even_after_restart(store):
    key = (await draft(store))["id"]
    await a.mark_card(store, OWNER, key, 1, 67)
    await a.revise(store, OWNER, key, 1, "next", "rev", "dom")
    await a.delete(store, OWNER, key, 2)
    with closing(Store(store.home, OWNER)) as other:
        with fails(404):
            await draft(other)
        with fails(404):
            await a.revise(other, OWNER, key, 1, "next", "rev", "dom")
        with fails(404):
            await a.get(other, OWNER, key, 1)
        assert await a.listing(other, OWNER) == []
        assert await a.card_target(other, OWNER, 67) is None
        for table in ("artifacts", "artifact_versions", "artifact_cards"):
            assert other._conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0


async def test_selection_is_an_exact_version_distinct_from_an_outgoing_card(store):
    key = (await draft(store))["id"]
    await a.revise(store, OWNER, key, 1, "next", "rev", "dom")
    with fails(404):
        await a.select_version(store, OWNER, 42, key, 3)
    await a.select_version(store, OWNER, 42, key, 1)
    await a.select_version(store, OWNER, 42, key, 1)
    with fails(409):
        await a.select_version(store, OWNER, 42, key, 2)
    with closing(Store(store.home, OWNER)) as other:
        assert await a.selected(other, OWNER, 42) == (key, 1)
        assert await a.selected(other, FRIEND, 42) is None
        assert await a.card_target(other, OWNER, 42) is None
        assert await a.card_metadata(other, OWNER, [42]) == {}
    await store.adopt_bot(123)
    await store.adopt_bot(124)
    assert await a.selected(store, OWNER, 42) is None
    await a.select_version(store, OWNER, 42, key, 2)
    await a.delete(store, OWNER, key, 2)
    assert await a.selected(store, OWNER, 42) is None


async def test_utf8_and_quotas_are_atomic_and_include_history(store, monkeypatch):
    assert (a.MAX_BODY_BYTES, a.MAX_OWNER_BYTES, a.MAX_DOCUMENTS, a.MAX_VERSIONS) == (128 * 1024, 32 * 1024 * 1024, 250, 100)
    text = "🌧" * (a.MAX_BODY_BYTES // 4)
    with fails(422):
        await draft(store, text=text + "a")
    assert await a.listing(store, OWNER) == []
    first = await draft(store, text=text, kind="code", language="C++")
    assert first["body"] == text and first["language"] == "C++"
    key = first["id"]
    monkeypatch.setattr(a, "MAX_OWNER_BYTES", a.MAX_BODY_BYTES + 2)
    monkeypatch.setattr(a, "MAX_VERSIONS", 2)
    await a.revise(store, OWNER, key, 1, "é", "rev", "owner")
    with fails(422):
        await draft(store, "new", "a")
    assert len(await a.listing(store, OWNER)) == 1
    monkeypatch.setattr(a, "MAX_OWNER_BYTES", 2 * a.MAX_BODY_BYTES + 2)
    with fails(422):
        await a.restore(store, OWNER, key, 2, 1, "restore")
    monkeypatch.setattr(a, "MAX_VERSIONS", 3)
    monkeypatch.setattr(a, "MAX_DOCUMENTS", 1)
    with fails(422):
        await draft(store, "new", "a")
    assert (await a.restore(store, OWNER, key, 2, 1, "restore"))["body"] == text
    rows = store._conn.execute("SELECT parent,size_bytes,digest FROM artifact_versions ORDER BY version").fetchall()
    assert [r["parent"] for r in rows] == [None, 1, 2]
    assert [r["size_bytes"] for r in rows] == [a.MAX_BODY_BYTES, 2, a.MAX_BODY_BYTES]
    assert rows[0]["digest"] == rows[2]["digest"] == sha256(text.encode()).hexdigest()
    await a.delete(store, OWNER, key, 3)
    assert (await draft(store, "new", "a"))["version"] == 1


async def test_input_validation(store):
    for fields in (
        {"title": "a\nb"}, {"title": "x" * 161}, {"title": " "}, {"text": "  "}, {"text": "\ud800"},
        {"text": "\x00"}, {"text": 3}, {"kind": "html"}, {"kind": "code", "language": "\n"},
        {"kind": "code", "language": "x" * 41}, {"op": ""}, {"message_id": 2**64}, {"thread_id": True},
    ):
        with fails(422):
            await draft(store, **fields)
    first = await draft(store)
    with fails(422):
        await a.get(store, OWNER, first["id"], True)
    with fails(422):
        await a.revise(store, OWNER, first["id"], 1, "x", "edit", "guest")
    with fails(422):
        await a.revise(store, OWNER, first["id"], 1, "x" * (a.MAX_BODY_BYTES + 1), "edit", "owner")
    assert await a.get(store, OWNER, first["id"]) == first


async def test_upgrade_from_84_backup_recovery_and_rollback(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    db = home / "state.db"
    with closing(sqlite3.connect(db, isolation_level=None)) as conn:
        for version, name in MIGRATIONS:
            if version <= 84:
                conn.executescript((MIGRATIONS_DIR / name).read_text())
        conn.execute("INSERT INTO kv(key,value,updated_at) VALUES ('old-data','present','t')")
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 84
    before = backup.backup(home)
    assert migrate_database(db) == migrate_database(db) == TARGET_VERSION
    assert (home / "state.db.v84.bak").is_file()
    with closing(Store(home, OWNER)) as upgraded:
        assert upgraded._conn.execute("SELECT value FROM kv WHERE key='old-data'").fetchone()[0] == "present"
        first = await draft(upgraded)
        await a.mark_card(upgraded, OWNER, first["id"], 1, 60)
        after = backup.backup(home)
        await a.delete(upgraded, OWNER, first["id"], 1)
    recovered = tmp_path / "recovery"
    backup.restore(after, recovered)
    with closing(Store(recovered, OWNER)) as restored:
        assert await a.get(restored, OWNER, first["id"]) == first
        assert await a.card_target(restored, OWNER, 60) == (first["id"], 1)
        assert restored._conn.execute("PRAGMA foreign_key_check").fetchall() == []
    rollback = tmp_path / "rollback"
    backup.restore(before, rollback)
    with closing(sqlite3.connect(rollback / "state.db")) as old:
        assert old.execute("PRAGMA user_version").fetchone()[0] == 84
        assert old.execute("SELECT value FROM kv WHERE key='old-data'").fetchone()[0] == "present"
        assert not old.execute("SELECT 1 FROM sqlite_master WHERE name='artifacts'").fetchone()
        assert old.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
