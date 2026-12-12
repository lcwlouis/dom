"""`dom memory requeue-import` and staging an approved import fact in the same transaction as its approval."""

import asyncio
import json

from dom.cli import main as cli_main
from dom.memory_import import STAGED_KEY, requeue_import
from dom.review import SERVER
from test_traits import put
from tghelpers import OWNER

FACTS = {
    "there": "Prefers black coffee",  # USER.md holds it reworded
    "reminder": "Dentist on 2026-12-05 at 10:00",  # a reminder holds it, with its time
    "partly": "Sister Mia lives in Berlin",  # NOTES.md holds half of it
    "lost": "Allergic to penicillin",  # no note holds it
    "lost_too": "Collects vintage maps",
    "left_out": "Dom can browse the web",  # states Dom's abilities: the organizer never files it
    "queued": "Plays the cello",  # still in the queue
}


async def approved_home(app):
    """Every fact of FACTS imported and approved, then the queue emptied but for one, as the organizer left the Pi."""
    await app.memory_import.run("claude", "\n".join(f"- {fact}" for fact in FACTS.values()))
    for row in await app.proposals.pending():
        assert await app.proposals.decide(row["id"], True, revision=SERVER) == "Approved"
    items = [item for item in await app.memory_import.staged() if item["text"] == FACTS["queued"]]
    await app.store.kv_set(STAGED_KEY, json.dumps(items))
    put(app.home, "private/USER.md", "- Coffee: black")
    put(app.home, "private/NOTES.md", "- Sister is called Mia")
    await app.dispatch.reminders.create("2026-12-05T10:00", "Dentist", source="import:claude")


async def requeue(app, **flags):
    flags = {"apply": False, **flags}
    return await requeue_import(app.store, app.home, OWNER, "UTC", at="2026-11-30T00:00:00+00:00", **flags)


ESTIMATE = {"there": 2, "partly": 1, "lost": 2, "staged": 1, "done": 0, "left_out": 1}


async def test_the_dry_run_counts_each_class_and_changes_nothing(make_app):
    app = make_app()
    await approved_home(app)
    before = await app.store.kv_get(STAGED_KEY)
    result = await requeue(app)
    assert result == {"total": 7, "classes": ESTIMATE, "sources": {"import:claude": ESTIMATE}, "staged": 0}
    assert await app.store.kv_get(STAGED_KEY) == before


async def test_apply_stages_every_fact_no_organize_confirmed_and_is_idempotent(make_app):
    """The word check only estimates: "in a note by the word check" is queued too, for the organizer to decide."""
    app = make_app()
    await approved_home(app)
    assert (await requeue(app, apply=True))["staged"] == 5
    texts = [item["text"] for item in await app.memory_import.staged()]
    assert texts == [FACTS["queued"], FACTS["there"], FACTS["reminder"], FACTS["partly"], FACTS["lost"], FACTS["lost_too"]]
    assert all(item["source"] == "import:claude" for item in await app.memory_import.staged())
    again = await requeue(app, apply=True)
    assert again["staged"] == 0 and again["classes"]["staged"] == 6 and again["classes"]["lost"] == 0


async def test_a_fact_an_organize_placed_or_confirmed_is_never_queued_again(make_app):
    from dom.memory_import import DONE_KEY, fact_id
    from test_memory_import import downtime

    app = make_app()
    await downtime(app)
    await app.memory_import.run("claude", "- Likes tea\n- Has a dog named Rex\n- Plays chess\n")
    for row in await app.proposals.pending():
        assert await app.proposals.decide(row["id"], True, revision=SERVER) == "Approved"
    put(app.home, "private/NOTES.md", "- Has a dog")
    app.script.contents = [json.dumps({
        "notes_add": [{"text": "Likes tea", "facts": [1]}], "known": [{"fact": 2, "line": "- Has a dog"}],
    })]
    await app.memory_import.tick()
    assert await app.memory_import.decide_disputed(fact_id("Has a dog named Rex"), True)  # the owner: "It's there"
    assert set(json.loads(await app.store.kv_get(DONE_KEY))) == {"likes tea", "has a dog named rex"}
    await app.store.kv_set(STAGED_KEY, "")  # as if "Plays chess" had been lost before this release
    result = await requeue(app, apply=True)
    assert (result["classes"]["done"], result["staged"]) == (2, 1)
    assert [item["text"] for item in await app.memory_import.staged()] == ["Plays chess"]


def write_config(app):
    (app.home.root / "config.toml").write_text(
        f'owner_id = {OWNER}\ntimezone = "UTC"\n[models.chat]\nbase_url = "http://localhost:8000/v1"\nmodel = "m"\n'
    )


async def test_the_command_prints_counts_never_a_fact(make_app, capsys):
    app = make_app()
    await approved_home(app)
    write_config(app)
    assert await asyncio.to_thread(cli_main, ["memory", "requeue-import", str(app.home.root)]) == 0
    out = capsys.readouterr().out
    assert ("Approved imported facts: 7 (in a note by the word check 2, partly in a note by the word check 1, in no "
            "note by the word check 2, already queued 1, left out") in out
    assert "  import:claude: in a note by the word check 2" in out and "Dry run, nothing changed." in out
    assert "--apply queues all 5 and the organizer decides each one (about 1 model calls in downtime)" in out
    assert not any(word in out for fact in FACTS.values() for word in fact.split() if len(word) > 4)


async def test_apply_backs_up_first_and_refuses_while_dom_runs(make_app, capsys, monkeypatch):
    from dom import cli

    app = make_app()
    await approved_home(app)
    write_config(app)
    backups = []
    monkeypatch.setattr(cli, "_running_bot_pid", lambda home: 4242)
    assert await asyncio.to_thread(cli_main, ["memory", "requeue-import", str(app.home.root), "--apply"]) == 1
    assert "Dom appears to be running" in capsys.readouterr().out
    monkeypatch.setattr(cli, "_running_bot_pid", lambda home: None)

    def failing_backup(home, kind):
        raise OSError("disk full")

    monkeypatch.setattr(cli, "backup_before", failing_backup)
    assert await asyncio.to_thread(cli_main, ["memory", "requeue-import", str(app.home.root), "--apply"]) == 1
    assert "could not back up state.db first" in capsys.readouterr().out
    assert len(await app.memory_import.staged()) == 1  # nothing staged without a backup

    def recording_backup(home, kind):
        backups.append((home, kind))
        return home / "backup.tar.gz"

    monkeypatch.setattr(cli, "backup_before", recording_backup)
    assert await asyncio.to_thread(cli_main, ["memory", "requeue-import", str(app.home.root), "--apply"]) == 0
    assert backups == [(app.home.root, "pre-memory")] and "Queued 5 fact(s) again" in capsys.readouterr().out
    assert len(await app.memory_import.staged()) == 6


async def test_the_dry_run_reads_the_database_without_migrating_it(make_app, capsys):
    import sqlite3

    from dom.store.store import TARGET_VERSION

    app = make_app()
    await approved_home(app)
    write_config(app)
    db = app.home.root / "state.db"
    snapshots = set(app.home.root.glob("state.db.v*.bak"))
    assert await asyncio.to_thread(cli_main, ["memory", "requeue-import", str(app.home.root)]) == 0
    capsys.readouterr()
    # An older database: the dry run says so and stops, leaving it at its version, with no snapshot.
    with sqlite3.connect(db) as conn:
        conn.execute(f"PRAGMA user_version = {TARGET_VERSION - 1}")
    assert await asyncio.to_thread(cli_main, ["memory", "requeue-import", str(app.home.root)]) == 1
    out = capsys.readouterr().out
    assert f"schema version {TARGET_VERSION - 1}, older than this release's {TARGET_VERSION}" in out and "--apply" in out
    with sqlite3.connect(db) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == TARGET_VERSION - 1
    assert set(app.home.root.glob("state.db.v*.bak")) == snapshots


def test_a_read_only_store_refuses_writes(tmp_path):
    import sqlite3

    import pytest

    from dom.store import Store

    Store(tmp_path, None).close()
    store = Store.read_only(tmp_path, None)
    try:
        assert asyncio.run(store.kv_get("anything")) is None
        with pytest.raises(sqlite3.OperationalError):
            asyncio.run(store.kv_set("anything", "1"))
    finally:
        store.close()
    with pytest.raises(FileNotFoundError):
        Store.read_only(tmp_path / "missing", None)


async def test_approving_an_imported_fact_stages_it_in_the_same_transaction(make_app, monkeypatch):
    """A failure between the two (here, writing the queue) leaves the fact pending and unqueued, never approved and
    lost: the approval rolls back with it."""
    app = make_app()
    await app.memory_import.run("claude", "- Likes tea\n- Plays chess\n")
    first, second = [row["id"] for row in await app.proposals.pending()]
    real = app.store._write_kv

    def failing(conn, values):
        if STAGED_KEY in values:
            raise OSError("disk full")
        return real(conn, values)

    monkeypatch.setattr(app.store, "_write_kv", failing)
    try:
        await app.proposals.decide(first, True, revision=SERVER)
    except OSError:
        pass  # a crash at that point
    row = await app.store.get_proposal(first)
    assert row["status"] == "pending" and await app.memory_import.staged() == []
    monkeypatch.setattr(app.store, "_write_kv", real)
    assert await app.proposals.decide(first, True, revision=SERVER) == "Approved"
    assert await app.proposals.decide(second, True, revision=SERVER) == "Approved"
    assert [item["text"] for item in await app.memory_import.staged()] == ["Likes tea", "Plays chess"]
    assert (await app.store.get_proposal(first))["status"] == "approved"
    assert await app.proposals.decide(first, True, revision=SERVER) == "already handled"
    assert len(await app.memory_import.staged()) == 2
