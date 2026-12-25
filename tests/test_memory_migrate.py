"""The move from Markdown notes to layered memory (spec §3): nothing lost, every line on the right page with the
audience it had, pins kept, private notes kept private, idempotent, and an untouched backup first."""

import json
import os
import stat
from datetime import date
from pathlib import Path

import pytest

from dom.memory import db, engine, migrate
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
    # "About Dom" lines were in every chat's prompt: they stay shared notes, so nothing leaves the prompt.
    ukulele = f["Dom is learning the ukulele"]
    assert (ukulele["entity_label"], ukulele["visibility_override"], ukulele["layer"]) == ("Shared notes", vis.ANY, "hot")
    assert store._conn.execute("SELECT COUNT(*) FROM dom_reflections").fetchone()[0] == 0


def test_overflow_goes_to_recalled_never_dropped(home, store):
    run(home, store, budget=0)
    f = by_text(store)
    assert f["Wants a unit converter page"]["layer"] == "warm"
    assert f["Allergic to peanuts"]["layer"] == "hot"  # USER.md and pins stay in mind


def test_prose_lines_land_in_the_inbox_and_the_import_queue_is_left_alone(home, store):
    """The import queue keeps every field it had (held, reminders, the owner's "Add it"): the layered importer files
    it, so the move neither copies it nor empties it."""
    queue = store._conn.execute("SELECT value FROM kv WHERE key = 'import:staged'").fetchone()[0]
    run(home, store)
    rows = store._conn.execute("SELECT kind, state, proposed_text FROM memory_inbox ORDER BY id").fetchall()
    by = {r[2]: tuple(r) for r in rows}
    assert by["this line lost its bullet in an old bug"][:2] == ("unfiled", "needs_owner")
    assert "Has two sisters" not in by and "Lives in Tampines" not in by
    assert store._conn.execute("SELECT value FROM kv WHERE key = 'import:staged'").fetchone()[0] == queue


def test_it_runs_once_as_one_unit_and_backs_up_first(home, store):
    first = run(home, store)
    count = store._conn.execute("SELECT COUNT(*) FROM memory_facts").fetchone()[0]
    assert run(home, store) == {}
    assert store._conn.execute("SELECT COUNT(*) FROM memory_facts").fetchone()[0] == count
    assert [tuple(r) for r in store._conn.execute("SELECT actor FROM memory_change_units")] == [("migration",)]
    backup = home / first["backup"]
    private = home / first["private_backup"]
    assert private.relative_to(home).parts[0] == "private"  # private notes are backed up on the private side
    for rel, text in NOTES.items():
        copy = private / rel if rel.startswith("private/") else backup / rel
        assert copy.read_text(encoding="utf-8") == text
        assert (home / rel).read_text(encoding="utf-8") == text  # the notes themselves are untouched
    assert not (backup / "private").exists()
    assert stat.S_IMODE((private / "private/USER.md").stat().st_mode) == 0o600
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
    note = tmp_path / "memory/people/42.md"
    note.write_text(note.read_text(encoding="utf-8") + "- Started pottery\n", encoding="utf-8")
    await service.start(app)  # a line written since the move is caught up on the next start
    assert app.store._conn.execute("SELECT COUNT(*) FROM memory_facts").fetchone()[0] == count + 1
    assert (await service.export_extra(app))["memory/facts.json"]


def test_the_cli_dry_run_prints_counts_only(home, store, capsys, monkeypatch):
    from dom import cli

    store._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    monkeypatch.setattr(cli, "load_config", lambda h: type("C", (), {
        "owner_id": OWNER, "timezone": "UTC",
        "memory": type("M", (), {"always_in_mind_tokens": 2000, "layered": False})(),
    })())
    assert cli.cmd_memory_migrate(home, apply=False) == 0
    out = capsys.readouterr().out
    assert "lines lost" in out and "Dry run" in out
    assert "peanuts" not in out
    assert not migrate.migrated(store._conn)


# ---- review findings (PR #293) ---------------------------------------------------------------------------------


def write(home, rel, text):
    (home / rel).parent.mkdir(parents=True, exist_ok=True)
    (home / rel).write_text(text, encoding="utf-8")


def where(scope, chat_id, present=()):
    return vis.Where(chat_id=str(chat_id), scope=scope, present=frozenset(present))


def test_a_shared_line_in_the_owners_people_note_needs_the_owner_in_the_chat(home, store):
    """Before, `people/<owner>.md` was read only where the owner took part, so its shared lines must not reach a
    friend's DM the owner isn't in."""
    write(home, f"memory/people/{OWNER}.md", "- Had surgery last week {any}\n")
    run(home, store)
    fact = by_text(store)["Had surgery last week"]
    assert fact["entity_kind"] == "owner" and fact["visibility_override"] == vis.ANY
    owner_page = fact["about_entity_id"]
    assert not vis.visible(vis.ANY, where("friend_dm", 42), "owner", owner_page)
    assert vis.visible(vis.ANY, where("group", -1001, {owner_page}), "owner", owner_page)


def test_former_lines_of_notes_that_never_reached_a_chat_stay_in_the_owners_dm(home, store):
    write(home, "memory/people/42.former.md", "- Is pregnant {any} [former 2026-11-01: removed]\n"
                                              "- Plays bass [former 2026-11-01: kept from an interrupted change]\n")
    write(home, "memory/MEMORY.former.md", "- Old group joke [former 2026-11-01: replaced]\n")
    run(home, store)
    f = by_text(store)
    for text in ("Is pregnant", "Plays bass", "Old group joke"):
        assert f[text]["visibility_override"] == vis.OWNER_DM, text
    # A place, project or goal archive was searchable before, under the note's own rules: unchanged.
    assert f["Has a cafe"]["visibility_override"] == vis.ANY
    assert f["Had a sauna once"]["visibility_override"] == vis.OWNER_DM


def test_the_same_words_with_different_audiences_stay_two_facts_and_a_pin_is_kept(home, store):
    write(home, "memory/people/42.md", "- Got a new job {chat -100}\n- Got a new job {chat -200}\n- Likes tea {chat -100}\n")
    write(home, "memory/chats/42.md", "- Likes tea\n")
    write(home, "private/NOTES.md", "- Loves tea\n- Loves tea {core owner 2026-11-25}\n")
    run(home, store)
    rows = facts(store)
    job = sorted(f["visibility_override"] for f in rows if f["text"] == "Got a new job")
    assert job == ["chat:-100", "chat:-200"]
    tea = sorted(f["visibility_override"] for f in rows if f["text"] == "Likes tea")
    assert tea == ["chat:-100", "chat:42"]
    loves = [f for f in rows if f["text"] == "Loves tea"]
    assert len(loves) == 1
    assert (loves[0]["confirmed_by_owner"], loves[0]["demote_policy"], loves[0]["layer"]) == (1, "ask", "hot")


def test_the_same_words_with_different_dates_stay_two_facts(home, store):
    """Two plans worded alike used to fold into one that kept only the first end date, so upkeep could age it out before
    the second plan was over; the result still reported no line lost."""
    write(home, "private/NOTES.md", "- Trip to Japan (until 2027-01-01)\n- Trip to Japan (until 2027-04-30)\n"
                                    "- Trip to Japan\n- Works nights (as of 2026-05)\n- Works nights (as of 2026-09)\n"
                                    "- Likes rain (until 2027-02-01)\n- Likes rain (until 2027-02-01)\n")
    assert migrate.dry_run(home, OWNER, today=TODAY, hot_budget=2000).counts()["lost"] == 0
    run(home, store)
    rows = facts(store)
    trips = sorted(((f["valid_until"] or ""), f["kind"]) for f in rows if f["text"] == "Trip to Japan")
    assert trips == [("", "fact"), ("2027-01-01", "plan"), ("2027-04-30", "plan")]
    assert sorted(f["valid_from"] for f in rows if f["text"] == "Works nights") == ["2026-05", "2026-09"]
    assert len([f for f in rows if f["text"] == "Likes rain"]) == 1  # the very same line twice is still one fact


HEADED = "---\nperson_key: uid_42\ntelegram_user_id: null\npreferred_name: Mei\n---\n# Mei\n- Plays bass\n"


def open_cards(store):
    return [r[0] for r in store._conn.execute(
        "SELECT proposed_text FROM memory_inbox WHERE kind = 'unfiled' AND state = 'needs_owner' ORDER BY id")]


def test_a_notes_front_matter_is_never_moved(home, store):
    """People notes' YAML headers were parked line by line as Not filed cards (48 on one home)."""
    write(home, "memory/people/42.md", HEADED)
    assert migrate.dry_run(home, OWNER, today=TODAY, hot_budget=2000).counts()["lost"] == 0
    run(home, store)
    assert "Plays bass" in by_text(store)
    assert not any(t in ("---", "person_key: uid_42", "telegram_user_id: null", "preferred_name: Mei")
                   for t in open_cards(store))


def test_cards_an_earlier_move_made_from_front_matter_close_once(home, store):
    write(home, "memory/people/42.md", HEADED)
    write(home, "memory/people/43.md", "telegram_user_id: null\n- Likes jazz\n")  # no front matter: a real line
    run(home, store)
    before = open_cards(store)
    with store._tx() as conn:  # what the move parked before it skipped front matter
        unit = engine.open_unit(conn, "migration", "old move")
        for text, rel in (("---", "memory/people/42.md"), ("person_key: uid_42", "memory/people/42.md"),
                          ("telegram_user_id: null", "memory/people/42.md"), ("Plays drums", "memory/people/42.md"),
                          ("telegram_user_id: null", "memory/people/43.md"), ("---", "memory/people/missing.md")):
            unit.inbox_create("unfiled", text, "old", payload=json.dumps({"file": rel}))
    with store._tx() as conn:
        assert migrate.dismiss_front_matter(home, conn) == 3
    assert open_cards(store)[len(before):] == ["Plays drums", "telegram_user_id: null", "---"]
    with store._tx() as conn:
        assert migrate.dismiss_front_matter(home, conn) == 0
    unit = store._conn.execute("SELECT id, actor, label FROM memory_change_units ORDER BY id DESC LIMIT 1").fetchone()
    assert tuple(unit)[1:] == ("doctor", migrate.FRONT_MATTER_LABEL)
    with store._tx() as conn:  # the owner undoes it from Recent changes: a later start leaves his choice alone
        engine.undo_unit(conn, unit[0])
    assert len(open_cards(store)) == len(before) + 6
    with store._tx() as conn:
        assert migrate.dismiss_front_matter(home, conn) == 0
    assert len(open_cards(store)) == len(before) + 6


def test_a_chat_note_line_tagged_for_another_chat_narrows_to_the_owners_dm(home, store):
    write(home, "memory/chats/-100.md", "- Secret only for B {chat -200}\n- Group in-joke {any}\n")
    write(home, f"memory/chats/{OWNER}.md", "- Owner's own DM note\n")
    run(home, store)
    f = by_text(store)
    assert f["Secret only for B"]["visibility_override"] == vis.OWNER_DM
    assert f["Group in-joke"]["visibility_override"] == "chat:-100"
    assert f["Owner's own DM note"]["visibility_override"] == vis.OWNER_DM


def test_nothing_is_skipped_without_a_trace(home, store):
    write(home, "memory/chats/oldgroup.md", "- Met at the old club\n")
    write(home, "memory/people/43.former.md", "- Used to live in Leeds [former 2026-01-01: replaced]\n")
    write(home, "private/NOTES.md", "#1 rule: never call him Bob\n# A heading\n")
    (home / "memory/people/archive").mkdir()
    result = migrate.dry_run(home, OWNER, today=TODAY, hot_budget=2000)
    counts = result.counts()
    assert counts["lost"] == 0 and counts["files_skipped"] == 1
    assert "memory/chats/oldgroup.md" in result.files and "memory/people/43.former.md" in result.files
    first = run(home, store)
    inbox = {r[0] for r in store._conn.execute("SELECT proposed_text FROM memory_inbox")}
    assert {"Met at the old club", "#1 rule: never call him Bob"} <= inbox
    assert "Used to live in Leeds" in by_text(store)
    assert (home / first["backup"] / "memory/chats/oldgroup.md").is_file()


def test_the_move_finishes_an_interrupted_note_change_and_waits_for_the_owners_look(home, store):
    from dom import notes

    rel = "memory/places/boulder-gym.md"
    former_before = (home / notes.former_rel(rel)).read_text()
    record = {"note": rel, "archive": notes.former_rel(rel), "before": (home / rel).read_text(),
              "text": "- Has a cafe {any}\n- New climbing wall\n",
              "former_before": former_before, "former": former_before + "- Open till 11pm [former 2026-12-08: archived]\n"}
    write(home, notes.pending_rel(rel), json.dumps(record))
    run(home, store)
    assert "New climbing wall" in by_text(store)


def test_a_note_waiting_for_the_owners_look_stops_the_move(home, store):
    from dom import notes

    write(home, notes.unsettled_rel("memory/places/boulder-gym.md", "20261201T000000Z"), "{}")
    with pytest.raises(migrate.Blocked) as caught:
        run(home, store)
    assert "memory/places/boulder-gym.md" in str(caught.value)
    assert not migrate.migrated(store._conn)
    assert not (home / migrate.BACKUP_DIR).exists()


def test_notes_written_after_the_move_are_caught_up_once_and_a_forgotten_fact_stays_forgotten(home, store):
    from dom.memory import engine

    run(home, store)
    gone = by_text(store)["Likes cats"]["id"]
    with store._tx() as tx:
        engine.forget_fact(tx, gone)
    write(home, "memory/people/42.md", (home / "memory/people/42.md").read_text() + "- Started pottery\n")
    with store._tx() as tx:
        assert migrate.catch_up(home, tx, OWNER, today=TODAY, hot_budget=2000) == 1
    f = by_text(store)
    assert f["Started pottery"]["visibility_override"] == vis.ANY
    assert "Likes cats" not in f
    with store._tx() as tx:
        assert migrate.catch_up(home, tx, OWNER, today=TODAY, hot_budget=2000) == 0
    assert sum(1 for x in facts(store) if x["text"] == "Started pottery") == 1


def test_forget_also_scrubs_the_old_notes_and_their_backup(home, store):
    first = run(home, store)
    fact = by_text(store)["Moving to Oslo"]
    with store._tx() as tx:
        wordings = migrate.wordings_for(tx, fact["id"])
        from dom.memory import engine

        engine.forget_fact(tx, fact["id"])
    migrate.scrub_notes(home, wordings)
    for path in (home / "memory/people/42.md", home / first["backup"] / "memory/people/42.md"):
        text = path.read_text(encoding="utf-8")
        assert "Oslo" not in text and "Vegetarian" in text


@pytest.mark.parametrize("failure", ["read", "write"])
def test_scrub_notes_continues_past_file_errors_and_reports_failures(home, store, monkeypatch, failure):
    write(home, "private/USER.md", "- Secret holiday in Bergen\n- Lives in London\n")
    write(home, "memory/MEMORY.md", "- Secret holiday in Bergen\n- Drinks tea\n")
    first = run(home, store)
    bad = home / "private/USER.md"
    real_read_text = Path.read_text
    real_write_atomic = migrate.write_atomic

    def failing_read(self, *args, **kwargs):
        if self == bad:
            raise PermissionError("denied")
        return real_read_text(self, *args, **kwargs)

    def failing_write(path, *args, **kwargs):
        if path == bad:
            raise PermissionError("denied")
        return real_write_atomic(path, *args, **kwargs)

    if failure == "read":
        monkeypatch.setattr(Path, "read_text", failing_read)
    else:
        monkeypatch.setattr(migrate, "write_atomic", failing_write)
    removed, failed = migrate.scrub_notes(home, {"Secret holiday in Bergen"})
    assert failed == ["private/USER.md"]
    assert removed == 3
    assert "Bergen" in real_read_text(bad, encoding="utf-8")
    assert "Bergen" not in (home / "memory/MEMORY.md").read_text(encoding="utf-8")
    assert "Bergen" not in (home / first["backup"] / "memory/MEMORY.md").read_text(encoding="utf-8")
    assert "Bergen" not in (home / first["private_backup"] / "private/USER.md").read_text(encoding="utf-8")
    assert "Drinks tea" in (home / "memory/MEMORY.md").read_text(encoding="utf-8")


def test_an_impossible_end_date_stays_in_the_words_and_a_heading_is_kept_as_context(home, store):
    write(home, "private/NOTES.md", "## Allergies\n- Shellfish (until 2026-02-30)\n")
    run(home, store)
    fact = by_text(store)["Shellfish (until 2026-02-30)"]
    assert fact["valid_until"] is None
    excerpt = store._conn.execute("SELECT excerpt FROM memory_fact_sources WHERE fact_id = ?", (fact["id"],)).fetchone()[0]
    assert excerpt == "private/NOTES.md › Allergies"


def test_the_cli_moves_only_with_layered_memory_on(home, store, capsys, monkeypatch):
    from dom import cli

    store._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    monkeypatch.setattr(cli, "load_config", lambda h: type("C", (), {
        "owner_id": OWNER, "timezone": "UTC",
        "memory": type("M", (), {"always_in_mind_tokens": 2000, "layered": False})(),
    })())
    assert cli.cmd_memory_migrate(home, apply=True) == 1
    assert "layered = true" in capsys.readouterr().out
    assert not migrate.migrated(store._conn)


async def test_the_export_still_works_when_the_pages_cannot_be_read(make_app, monkeypatch):
    from dom.memory import service

    app = make_app()
    app.config = app.config.model_copy(update={"memory": app.config.memory.model_copy(update={"layered": True})})

    async def broken(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(app.store, "pac_read", broken)
    assert await service.export_extra(app) == {}


# ---- Dom's own places (owner decision F, 9 Dec) ------------------------------------------------------------


def _dom_world(home):
    """Dom's life sheet names his bakery; his harbour cafe has a reference photo. The boulder gym is the owner's."""
    (home / "memory/WORLD.md").write_text(
        "# Dom's world\n- Lives above a bakery {entities place:the-bakery}\n", encoding="utf-8")
    (home / "memory/places/the-bakery.md").write_text("- Open from six {any}\nflour everywhere\n", encoding="utf-8")
    (home / "memory/places/the-bakery.former.md").write_text(
        "- Sold rye on Sundays [former 2026-10-01: archived]\n", encoding="utf-8")
    (home / "memory/places/the-harbour-cafe.md").write_text("- Blue chairs by the water {any}\n", encoding="utf-8")
    (home / "media/places").mkdir(parents=True)
    (home / "media/places/the-harbour-cafe.jpg").write_bytes(b"\xff\xd8")
    (home / "memory/people/42.md").write_text("- Buys bread at the bakery {any} {entities place:the-bakery}\n",
                                               encoding="utf-8")


def test_dom_places_are_his_world_and_photos_not_every_place_note(home):
    _dom_world(home)
    assert migrate.dom_places(home) == {"the-bakery", "the-harbour-cafe"}


def test_dom_places_never_become_your_pages(home, store):
    """His places stay on his life page (the note files, untouched): no page, no fact, no link, no Inbox card. The
    owner's own place (the boulder gym) still moves."""
    _dom_world(home)
    result = run(home, store)
    labels = {r[0] for r in store._conn.execute("SELECT entity_key FROM memory_entities WHERE kind = 'place'")}
    assert labels == {"boulder-gym"}
    texts = by_text(store)
    assert "Open from six" not in texts and "Blue chairs by the water" not in texts and "Sold rye on Sundays" not in texts
    bread = texts["Buys bread at the bakery"]
    assert db.links(store._conn, bread["id"]) == []
    assert "flour everywhere" not in {r[0] for r in store._conn.execute("SELECT proposed_text FROM memory_inbox")}
    assert result["lost"] == 0 and result["dom_places"] == 2
    assert (home / "memory/places/the-bakery.md").read_text(encoding="utf-8").startswith("- Open from six")
    assert "Dom's own places" in migrate.report(migrate.dry_run(home, OWNER, today=TODAY, hot_budget=2000))


def _person(store, uid, preferred="", display=""):
    store._conn.execute(
        "INSERT OR REPLACE INTO people_identities (person_key, telegram_user_id, preferred_name, display_name, "
        "profile_path, updated_at) VALUES (?, ?, ?, ?, ?, 'now')",
        (f"p{uid}", uid, preferred or None, display or None, f"memory/people/{uid}.md"),
    )


def _labels_by_key(store):
    return dict(store._conn.execute("SELECT entity_key, label FROM memory_entities").fetchall())


def test_placeholder_pages_take_the_name_the_people_and_chats_tables_have(home, store):
    """LU02: a page still labelled exactly as Dom made it ("Person <id>", "Group <id>") takes the people or chats
    table's name for that id; a name that is only a number is no name; the run is idempotent."""
    with store._tx() as tx:
        for key, label, kind in (("77", "Person 77", "person"), ("78", "Person 78", "person"), ("-1002", "Group -1002", "group")):
            db.ensure_entity(tx, kind, key, label, str(OWNER))
    _person(store, 77, preferred="Ding")
    _person(store, 78, preferred="1234", display="Ruben")  # a numeric preferred name says nothing: the display name wins
    store._conn.execute("INSERT INTO chats (chat_id, chat_type, visibility_scope, updated_at, title) "
                        "VALUES ('-1002', 'group', 'group', 'now', 'Book Club')")
    with store._tx() as tx:
        assert migrate.relabel_pages(tx) == 3
    labels = _labels_by_key(store)
    assert labels["77"] == "Ding" and labels["78"] == "Ruben" and labels["-1002"] == "Book Club"
    with store._tx() as tx:
        assert migrate.relabel_pages(tx) == 0  # idempotent


def test_only_dom_made_placeholders_are_renamed_and_notes_or_handles_never_name_a_page(home, store):
    """Any label that is not exactly a placeholder is the owner's or real, so it never changes, "@captain" included.
    Notes and handles are no source: a note naming someone, a handle in the people table, or a handle-only page
    change nothing. A page the tables don't name keeps its placeholder and reads "Unnamed person" or "Unnamed group"."""
    from dom.memory import dashboard

    (home / "memory/people/79.md").write_text('---\ntelegram_user_id: 79\npreferred_name: "From A Note"\n---\n# From A Note\n')
    with store._tx() as tx:
        for key, label in (("79", "Person 79"), ("80", "@captain"), ("81", "Bestie"), ("named_handle-captain", "handle_captain")):
            db.ensure_entity(tx, "person", key, label, str(OWNER))
        db.ensure_entity(tx, "group", "-1003", "Group -1003", str(OWNER))
    store._conn.execute(
        "INSERT INTO people_identities (person_key, telegram_user_id, current_handle, profile_path, updated_at) "
        "VALUES ('p79', 79, '@captain', 'memory/people/79.md', 'now')")  # only a handle: not a name
    _person(store, 80, preferred="Somebody")
    _person(store, 81, preferred="Somebody Else")
    with store._tx() as tx:
        assert migrate.relabel_pages(tx) == 0
    labels = _labels_by_key(store)
    assert labels["79"] == "Person 79" and labels["80"] == "@captain" and labels["81"] == "Bestie"
    assert labels["named_handle-captain"] == "handle_captain" and labels["-1003"] == "Group -1003"
    assert dashboard.page_label("person", "Person 79") == "Unnamed person"
    assert dashboard.page_label("person", "handle_captain") == "Unnamed person"
    assert dashboard.page_label("group", "Group -1003") == "Unnamed group"
    assert dashboard.page_label("person", "@captain") == "@captain" and dashboard.page_label("owner", "Louis") == "You"


def test_a_name_the_tables_learn_later_applies_on_the_next_start(home, store):
    with store._tx() as tx:
        db.ensure_entity(tx, "person", "82", "Person 82", str(OWNER))
        assert migrate.relabel_pages(tx) == 0
    _person(store, 82, display="Cap")
    with store._tx() as tx:
        assert migrate.relabel_pages(tx) == 1
    assert _labels_by_key(store)["82"] == "Cap"


def test_placeholder_page_labels_use_stable_internal_page_numbers(home, store):
    from dom.memory import dashboard

    with store._tx() as tx:
        first = db.ensure_entity(tx, "person", "91", "Person 91", str(OWNER))
        second = db.ensure_entity(tx, "person", "92", "handle_private", str(OWNER))
    with store._tx() as tx:
        pages = {p["id"]: p["label"] for p in dashboard.overview(tx, OWNER, 1000)["pages"]}
        assert pages[first] == f"Unnamed person {first}"
        assert pages[second] == f"Unnamed person {second}"
        assert dashboard.page(tx, OWNER, first)["page"]["label"] == pages[first]
        assert dashboard.search(tx, ["unnamed", "person", str(second)])[0]["title"] == pages[second]
