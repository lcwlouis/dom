"""`dom memory requeue-import` and staging an approved import fact in the same transaction as its approval."""

import asyncio
import json

from dom.cli import main as cli_main
from dom.memory_import import STAGED_KEY, requeue_import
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
        assert await app.proposals.decide(row["id"], True) == "Approved"
    items = [item for item in await app.memory_import.staged() if item["text"] == FACTS["queued"]]
    await app.store.kv_set(STAGED_KEY, json.dumps(items))
    put(app.home, "private/USER.md", "- Coffee: black")
    put(app.home, "private/NOTES.md", "- Sister is called Mia")
    await app.dispatch.reminders.create("2026-12-05T10:00", "Dentist", source="import:claude")


async def requeue(app, **flags):
    flags = {"apply": False, "include_partial": False, **flags}
    return await requeue_import(app.store, app.home, OWNER, "UTC", at="2026-11-30T00:00:00+00:00", **flags)


async def test_the_dry_run_counts_each_class_and_changes_nothing(make_app):
    app = make_app()
    await approved_home(app)
    before = await app.store.kv_get(STAGED_KEY)
    result = await requeue(app)
    classes = {"there": 2, "partly": 1, "lost": 2, "staged": 1, "left_out": 1}
    assert result == {"total": 7, "classes": classes, "sources": {"import:claude": classes}, "staged": 0}
    assert await app.store.kv_get(STAGED_KEY) == before


async def test_apply_stages_only_the_lost_facts_and_is_idempotent(make_app):
    app = make_app()
    await approved_home(app)
    assert (await requeue(app, apply=True))["staged"] == 2
    texts = [item["text"] for item in await app.memory_import.staged()]
    assert texts == [FACTS["queued"], FACTS["lost"], FACTS["lost_too"]]
    assert all(item["source"] == "import:claude" for item in await app.memory_import.staged())
    again = await requeue(app, apply=True)
    assert again["staged"] == 0 and again["classes"]["lost"] == 0 and again["classes"]["staged"] == 3
    # With --include-partial, the partly-there fact too, once.
    assert (await requeue(app, apply=True, include_partial=True))["staged"] == 1
    assert (await requeue(app, apply=True, include_partial=True))["staged"] == 0
    assert FACTS["partly"] in [item["text"] for item in await app.memory_import.staged()]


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
    assert "Approved imported facts: 7 (in a note 2, partly in a note 1, in no note 2, already queued 1, " in out
    assert "  import:claude: in a note 2" in out and "Dry run, nothing changed." in out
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

    def failing_backup(home):
        raise OSError("disk full")

    monkeypatch.setattr(cli, "backup", failing_backup)
    assert await asyncio.to_thread(cli_main, ["memory", "requeue-import", str(app.home.root), "--apply"]) == 1
    assert "could not back up state.db first" in capsys.readouterr().out
    assert len(await app.memory_import.staged()) == 1  # nothing staged without a backup

    def recording_backup(home):
        backups.append(home)
        return home / "backup.tar.gz"

    monkeypatch.setattr(cli, "backup", recording_backup)
    assert await asyncio.to_thread(cli_main, ["memory", "requeue-import", str(app.home.root), "--apply"]) == 0
    assert backups == [app.home.root] and "Queued 2 fact(s) again" in capsys.readouterr().out
    assert len(await app.memory_import.staged()) == 3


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
        await app.proposals.decide(first, True)
    except OSError:
        pass  # a crash at that point
    row = await app.store.get_proposal(first)
    assert row["status"] == "pending" and await app.memory_import.staged() == []
    monkeypatch.setattr(app.store, "_write_kv", real)
    assert await app.proposals.decide(first, True) == "Approved"
    assert await app.proposals.decide(second, True) == "Approved"
    assert [item["text"] for item in await app.memory_import.staged()] == ["Likes tea", "Plays chess"]
    assert (await app.store.get_proposal(first))["status"] == "approved"
    assert await app.proposals.decide(first, True) == "already handled"
    assert len(await app.memory_import.staged()) == 2
