"""The move from Markdown notes to layered memory (spec §3): nothing lost, every line on the right page with the
audience it had, pins kept, private notes kept private, idempotent, and an untouched backup first."""

import json
import os
import stat
from datetime import date

import pytest

from dom.memory import db, migrate
from dom.memory import visibility as vis
from dom.store import Store

OWNER = 7
TODAY = date(2026, 12, 9)

NOTES = {
    "private/USER.md": "# About you\n- Allergic to peanuts {core owner 2026-11-25}\n- Works as a nurse (as of 2026-11)\n",
    "private/NOTES.md": (
        "- Wants a unit converter page\n"
        "- Haircut booked (until 2026-12-01)\n"
        "- Trip to Japan (until 2027-04-30) {core dom 2026-11-25: talks about it a lot}\n"
        "- Climbs with Mei {entities person:42|place:boulder-gym}\n"
        "this line lost its bullet in an old bug\n"
        "- \n"
    ),
    "private/NOTES.former.md": "- Owns a red kettle [former 2026-12-07: removed]\n",
    "memory/MEMORY.md": "## About Dom\n- Dom is learning the ukulele\n## Friends\n- The climbing group meets Thursdays\n- Secret plan for Mei's birthday {chat -1001}\n",
    "memory/people/42.md": "- Vegetarian {any}\n- Moving to Oslo {chat 42}\n- Likes cats\n",
    "memory/chats/-1001.md": "- Group dinners are on Fridays {any}\n",
    "memory/chats/42.md": "- Mei prefers voice notes\n",
    "memory/places/boulder-gym.md": "- Open till 11pm\n- Has a cafe {any}\n",
    "memory/places/boulder-gym.former.md": "- Had a sauna once [former 2026-10-01: archived]\n- Was closed in June [former 2026-07-01: expired]\n",
}


@pytest.fixture
def home(tmp_path):
    for rel, text in NOTES.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    os.chmod(tmp_path / "private/USER.md", 0o600)
    return tmp_path


@pytest.fixture
def store(home):
    s = Store(home, owner_id=OWNER)
    s._conn.execute(
        "INSERT INTO kv (key, value, updated_at) VALUES ('import:staged', ?, 'now')",
        (json.dumps([
            {"text": "Has two sisters", "source": "import:chatgpt", "attempts": 3, "reason": "the organizer failed"},
            {"text": "Lives in Tampines", "source": "import:chatgpt", "disputed": "- Lives in the east"},
            {"text": "Plays chess", "source": "import:chatgpt", "errors": 1, "retry_at": "2026-12-09T10:00:00+00:00"},
        ]),),
    )
    s._conn.execute("INSERT INTO people_identities (person_key, telegram_user_id, preferred_name, profile_path, "
                    "updated_at) VALUES ('p42', 42, 'Mei', 'memory/people/42.md', 'now')")
    yield s
    s.close()


def facts(store):
    return db.facts(store._conn, layers=db.LAYERS, statuses=db.STATUSES)


def by_text(store):
    return {f["text"]: f for f in facts(store)}


def run(home, store, budget=2000):
    return migrate.run(home, store, OWNER, today=TODAY, hot_budget=budget)


def test_the_dry_run_changes_nothing_and_loses_nothing(home, store):
    before = {rel: (home / rel).read_bytes() for rel in NOTES}
    store._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    result = migrate.dry_run(home, OWNER, today=TODAY, hot_budget=2000)
    counts = result.counts()
    assert counts["lost"] == 0
    assert counts["not_filed"] == 1
    assert counts["dom_own"] == 1
    assert counts["import_queue"] == 3
    assert counts["owner_pins"] == counts["owner_pins_ask"] == 1
    assert counts["private_total"] == counts["private_owner_dm"]
    assert {rel: (home / rel).read_bytes() for rel in NOTES} == before
    assert not (home / migrate.BACKUP_DIR).exists()
    assert store._conn.execute("SELECT COUNT(*) FROM memory_facts").fetchone()[0] == 0
    text = migrate.report(result)
    assert "lines lost" in text and "peanuts" not in text and "Mei" not in text


def test_the_dry_run_reads_an_older_database(home, tmp_path):
    """Dev's database may be at an older version: the dry run opens it read-only and never migrates it."""
    import sqlite3

    sqlite3.connect(home / "state.db").execute("PRAGMA user_version = 58").connection.close()
    result = migrate.dry_run(home, OWNER, today=TODAY, hot_budget=2000)
    assert result.counts()["lost"] == 0
    assert sqlite3.connect(home / "state.db").execute("PRAGMA user_version").fetchone()[0] == 58


def test_every_line_lands_where_the_spec_says(home, store):
    run(home, store)
    f = by_text(store)
    peanuts = f["Allergic to peanuts"]
    assert (peanuts["entity_kind"], peanuts["layer"], peanuts["demote_policy"], peanuts["confirmed_by_owner"]) == (
        "owner", "hot", "ask", 1)
    assert peanuts["visibility_override"] == vis.OWNER_DM
    nurse = f["Works as a nurse"]
    assert (nurse["valid_from"], nurse["layer"]) == ("2026-11", "hot")
    haircut = f["Haircut booked"]
    assert (haircut["kind"], haircut["status"], haircut["layer"], haircut["valid_until"]) == ("plan", "past", "warm", "2026-12-01")
    japan = f["Trip to Japan"]
    assert (japan["layer"], japan["demote_policy"], japan["confirmed_by_owner"], japan["status"]) == ("hot", "auto", 0, "current")
    kettle = f["Owns a red kettle"]
    assert (kettle["layer"], kettle["status"]) == ("cold", "replaced")
    climbs = f["Climbs with Mei"]
    linked = {store._conn.execute("SELECT kind FROM memory_entities WHERE id = ?", (e,)).fetchone()[0]
              for e in db.links(store._conn, climbs["id"])}
    assert linked == {"person", "place"}
    assert f["The climbing group meets Thursdays"]["visibility_override"] == vis.ANY
    assert f["The climbing group meets Thursdays"]["entity_label"] == "Shared notes"
    assert f["Secret plan for Mei's birthday"]["visibility_override"] == "chat:-1001"
    assert f["Vegetarian"]["visibility_override"] == vis.ANY and f["Vegetarian"]["entity_label"] == "Mei"
    assert f["Moving to Oslo"]["visibility_override"] == "chat:42"
    assert f["Likes cats"]["visibility_override"] == vis.ANY  # untagged person lines were shared before
    assert f["Group dinners are on Fridays"]["visibility_override"] == "chat:-1001"  # a chat note never widens
    assert f["Group dinners are on Fridays"]["entity_kind"] == "group"
    assert f["Mei prefers voice notes"]["entity_label"] == "Mei"
    assert f["Mei prefers voice notes"]["visibility_override"] == "chat:42"
    assert f["Open till 11pm"]["visibility_override"] == vis.OWNER_DM  # untagged place lines are the owner's
    assert f["Has a cafe"]["visibility_override"] == vis.ANY
    assert (f["Had a sauna once"]["layer"], f["Had a sauna once"]["status"]) == ("warm", "current")
    assert (f["Was closed in June"]["layer"], f["Was closed in June"]["status"]) == ("cold", "past")
    assert "Dom is learning the ukulele" not in f
    assert store._conn.execute("SELECT text FROM dom_reflections").fetchall()[0][0] == "Dom is learning the ukulele"


def test_overflow_goes_to_recalled_never_dropped(home, store):
    run(home, store, budget=0)
    f = by_text(store)
    assert f["Wants a unit converter page"]["layer"] == "warm"
    assert f["Allergic to peanuts"]["layer"] == "hot"  # USER.md and pins stay in mind


def test_prose_lines_and_the_import_queue_land_in_the_inbox(home, store):
    run(home, store)
    rows = store._conn.execute("SELECT kind, state, proposed_text, attempts FROM memory_inbox ORDER BY id").fetchall()
    by = {r[2]: tuple(r) for r in rows}
    assert by["this line lost its bullet in an old bug"][:2] == ("unfiled", "needs_owner")
    assert by["Has two sisters"][:2] == ("import_fact", "needs_owner") and by["Has two sisters"][3] == 3
    assert by["Lives in Tampines"][:2] == ("disputed", "needs_owner")
    assert by["Plays chess"][:2] == ("import_fact", "waiting")
    assert store._conn.execute("SELECT value FROM kv WHERE key = 'import:staged'").fetchone()[0] == "[]"


def test_it_runs_once_as_one_unit_and_backs_up_first(home, store):
    first = run(home, store)
    count = store._conn.execute("SELECT COUNT(*) FROM memory_facts").fetchone()[0]
    assert run(home, store) == {}
    assert store._conn.execute("SELECT COUNT(*) FROM memory_facts").fetchone()[0] == count
    assert [tuple(r) for r in store._conn.execute("SELECT actor FROM memory_change_units")] == [("migration",)]
    backup = home / first["backup"]
    for rel, text in NOTES.items():
        assert (backup / rel).read_text(encoding="utf-8") == text
        assert (home / rel).read_text(encoding="utf-8") == text  # the notes themselves are untouched
    assert stat.S_IMODE((backup / "private/USER.md").stat().st_mode) == 0o600
    assert first["lost"] == 0


def test_the_doctor_first_seen_day_dates_a_fact(home, store):
    from dom import notes

    key = notes.seen_key("private/NOTES.md", "Wants a unit converter page")
    store._conn.execute("INSERT INTO kv (key, value, updated_at) VALUES ('memory-doctor', ?, 'now')",
                        (json.dumps({"seen": {key: "2026-10-02"}}),))
    run(home, store)
    assert by_text(store)["Wants a unit converter page"]["created_at"].startswith("2026-10-02")


def test_an_empty_home_migrates_to_nothing(tmp_path):
    s = Store(tmp_path, owner_id=OWNER)
    try:
        result = migrate.run(tmp_path, s, OWNER, today=TODAY, hot_budget=2000)
        assert result["facts"] == 0 and result["lost"] == 0
        assert migrate.migrated(s._conn)
    finally:
        s.close()


def test_export_carries_readable_pages_and_facts_json(home, store):
    import io
    import zipfile

    from dom import memory_export
    from dom.memory import service

    run(home, store)
    extra = service.export_pages(store._conn, OWNER)
    data = memory_export.build_export(home, extra=extra)
    names = set(zipfile.ZipFile(io.BytesIO(data)).namelist())
    assert {"memory/pages/always-in-mind.md", "memory/pages/you.md", "memory/pages/people/mei.md",
            "memory/facts.json"} <= names
    assert not any("_pre_redesign_backup" in name for name in names)
    assert "private/USER.md" in names  # the notes themselves still travel
    page = zipfile.ZipFile(io.BytesIO(data)).read("memory/pages/you.md").decode()
    assert "- Allergic to peanuts (only your DM)" in page
    facts = json.loads(zipfile.ZipFile(io.BytesIO(data)).read("memory/facts.json"))
    assert len(facts) == store._conn.execute("SELECT COUNT(*) FROM memory_facts").fetchone()[0]


async def test_the_first_start_with_layered_memory_moves_the_notes_once(make_app, tmp_path):
    from dom.memory import service

    for rel, text in NOTES.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text, encoding="utf-8")
    app = make_app()
    await service.start(app)  # off by default: nothing moves
    assert not migrate.migrated(app.store._conn)
    app.config = app.config.model_copy(update={"memory": app.config.memory.model_copy(update={"layered": True})})
    await service.start(app)
    assert migrate.migrated(app.store._conn)
    count = app.store._conn.execute("SELECT COUNT(*) FROM memory_facts").fetchone()[0]
    assert count > 10
    await service.start(app)
    assert app.store._conn.execute("SELECT COUNT(*) FROM memory_facts").fetchone()[0] == count
    assert (await service.export_extra(app))["memory/facts.json"]


def test_the_cli_dry_run_prints_counts_only(home, store, capsys, monkeypatch):
    from dom import cli

    store._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    monkeypatch.setattr(cli, "load_config", lambda h: type("C", (), {
        "owner_id": OWNER, "timezone": "UTC",
        "memory": type("M", (), {"always_in_mind_tokens": 2000})(),
    })())
    assert cli.cmd_memory_migrate(home, apply=False) == 0
    out = capsys.readouterr().out
    assert "lines lost" in out and "Dry run" in out
    assert "peanuts" not in out
    assert not migrate.migrated(store._conn)
