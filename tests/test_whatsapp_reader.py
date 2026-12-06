"""The reader: off by default, only allowed chats, media as references, the schema gate and the throwaway clone."""

import hashlib
import json
import sys
import threading
import time

import pytest

from dom.whatsapp import extract, protocol, reader, schema, settings, snapshot as snapshots, sync
from dom.whatsapp import paths as locations
from dom.whatsapp.redact import MARK, redact
from wa_fixtures import DIRECT, GROUP, LID, FakeWhatsApp, allow, copy, reader_paths

real_user_temp = locations.user_temp  # captured before the autouse fixture points the fixed locations nowhere
SECRET_CHAT = "canary-in-a-chat-nobody-allowed"


@pytest.fixture
def world(tmp_path):
    paths = reader_paths(tmp_path)
    app = FakeWhatsApp(paths.database)
    app.sam = app.chat(f"sam{DIRECT}", 0, "Sam")
    app.family = app.chat(f"family{GROUP}", 1, "Canary Group Subject")
    app.other = app.chat(f"other{DIRECT}", 0, "Canary Other Person")
    app.status = app.chat("status@broadcast", 3, "Canary Status")
    app.odd = app.chat(f"odd{GROUP}", 0, "Canary Mismatch")
    app.robin = app.member(app.family, f"robin{LID}", saved="Robin")
    app.kim = app.member(app.family, f"kim{LID}", push="Kim")
    app.nameless = app.member(app.family, f"nameless{LID}", push="+1 555 010 0100")
    app.message(app.sam, "lunch on friday?")
    app.message(app.family, "who has the keys", member=app.robin)
    app.message(app.family, "me", member=app.kim)
    app.message(app.family, "found them", member=app.nameless)
    app.message(app.other, SECRET_CHAT)
    app.message(app.status, SECRET_CHAT)
    app.message(app.odd, SECRET_CHAT)
    allow(paths, (f"sam{DIRECT}", "Sam", "direct"), (f"family{GROUP}", "Family", "group"))
    yield app, paths
    app.close()


def records(paths):
    """What a sync would upsert once every allowed chat had been approved."""
    with snapshots.snapshot(paths, copy) as taken:
        run, _ = reader._collect(taken, paths, 14, time.time())
    key = settings.load_key(paths)
    manifest = sync.new_manifest()
    for found in run.found:
        manifest["chats"][found.chat.id] = {"approved": True, "members": {}, "messages": {}}
    batches, _ = sync.plan(manifest, run, key, time.time() - 14 * 86_400, time.time())
    return batches


def upserts(paths):
    return [record for batch in records(paths) for record in batch["upserts"]]


def digest(app):
    files = [app.path, app.path.with_name(app.path.name + "-wal")]
    return [(hashlib.sha256(f.read_bytes()).hexdigest(), f.stat().st_mtime_ns) for f in files]


def never(source, target):
    raise AssertionError("WhatsApp's files were touched")


@pytest.mark.parametrize("config", [None, "", "enabled = false\n"])
def test_off_by_default_touches_nothing(tmp_path, config):
    paths = reader_paths(tmp_path)
    if config is None:
        paths.config.unlink()
    else:
        paths.config.write_text(config)
    for command in reader.COMMANDS:
        assert reader.answer(command, paths, never) == {"ok": False, "error": "disabled"}
    assert not paths.clones.exists() and not paths.key.exists()


@pytest.mark.parametrize("config", ['enabled = "yes"\n', "enabled = 1\n", "enabled = true\nwindow_days = 0\n",
                                    "enabled = true\nother = 1\n", "not toml ="])
def test_a_doubtful_config_reads_nothing(tmp_path, config):
    paths = reader_paths(tmp_path)
    paths.config.write_text(config)
    assert reader.answer("doctor", paths, never)["error"] == "settings"


def test_the_listing_offers_direct_chats_and_groups_without_messages(world):
    app, paths = world
    body = reader.answer("chats", paths, copy)
    assert sorted((c["name"], c["kind"], c["members"]) for c in body["chats"]) == [
        ("Canary Group Subject", "group", 3), ("Canary Other Person", "direct", None), ("Sam", "direct", None)]
    text = json.dumps(body)
    assert SECRET_CHAT not in text and "lunch" not in text and "@" not in text


def test_only_allowed_chats_appear_anywhere(world):
    app, paths = world
    batches = records(paths)
    text = json.dumps(batches)
    assert sorted(r["text"] for b in batches for r in b["upserts"]) == ["found them", "lunch on friday?", "me", "who has the keys"]
    for hidden in (SECRET_CHAT, "Canary", "@", "robin", "stanza-", "555"):
        assert hidden not in text
    assert [c["label"] for c in batches[0]["chats"]] == ["Sam", "Family"]


def test_nothing_is_allowed_until_the_owner_adds_it(world):
    app, paths = world
    paths.allowlist.unlink()
    body = reader.answer("dry-run", paths, copy)
    assert body["ok"] and body["chats"] == [] and body["bytes"] > 0
    assert upserts(paths) == []


def test_no_command_writes_to_whatsapp_or_keeps_content(world):
    app, paths = world
    before = digest(app)
    for command in reader.COMMANDS:
        assert reader.answer(command, paths, copy)["ok"]
    assert digest(app) == before
    assert list(paths.clones.iterdir()) == []
    for file in paths.support.iterdir():
        assert b"lunch" not in file.read_bytes() and b"keys" not in file.read_bytes()


def test_dry_run_and_doctor_never_report_content_or_names(world):
    app, paths = world
    dry = reader.answer("dry-run", paths, copy)
    assert {c["label"]: c["messages"] for c in dry["chats"]} == {"Sam": 1, "Family": 3}
    doctor = reader.answer("doctor", paths, copy)
    assert doctor["problems"] == [] and doctor["message_types"] == {"0": 7}
    assert "ZTEXT" in doctor["tables"]["ZWAMESSAGE"]
    assert [a["message_types"] for a in doctor["allowed"]] == [{"0": 1}, {"0": 3}]
    text = json.dumps([dry, doctor])
    for hidden in ("lunch", "keys", SECRET_CHAT, "Canary", "Robin", "Kim", "@", "store-one"):
        assert hidden not in text


def test_senders_are_names_or_numbers_never_addresses(world):
    app, paths = world
    senders = {r["text"]: r["sender"] for r in upserts(paths)}
    assert senders == {"lunch on friday?": "Sam", "who has the keys": "Robin", "me": "Kim", "found them": "member 1"}


def test_member_numbers_stay_with_their_person(world):
    app, paths = world
    session = extract.Session(app.family, f"family{GROUP}", "group", "", 0)
    key = settings.load_key(paths)
    chat = settings.load_allowlist(paths)[1]
    with snapshots.snapshot(paths, copy) as taken:
        numbers = {"someone-who-left": 4}
        extract.messages(taken.connection, key, chat, session, time.time() - 86_400, numbers)
    assert sorted(numbers.values()) == [4, 5]


def test_media_is_references_only(world):
    app, paths = world
    app.db.execute("DELETE FROM ZWAMESSAGE")
    for kind in (1, 2, 3, 4, 5, 7, 8, 15, 46):
        media = app.media(title=f"title {kind}", duration=12)
        app.message(app.sam, f"raw {kind}", kind=kind, media=media)
    app.message(app.sam, None, kind=1, media=app.media(title="/private/canary-path"))
    found = upserts(paths)
    by_kind = {}
    for record in found:
        by_kind.setdefault(record["kind"], (record["text"], record.get("media")))
    assert by_kind == {
        "image": ("", {"caption": "title 1"}), "video": ("", {"caption": "title 2", "duration": 12}),
        "voice": ("", {"caption": "title 3", "duration": 12}), "contact": ("", None), "location": ("", None),
        "link": ("raw 7", None), "document": ("", {"caption": "title 8"}), "sticker": ("", None),
        "poll": ("", {"caption": "title 46"}),
    }
    assert [r.get("media") for r in found if r["kind"] == "image"][1] is None
    text = json.dumps(found)
    for hidden in ("canary", "48.5", "media.example.com", "Media/"):
        assert hidden not in text


def test_activity_level_carries_who_when_and_what_kind_only(world):
    app, paths = world
    app.message(app.sam, None, kind=1, media=app.media(title="canary caption", duration=3))
    allow(paths, (f"sam{DIRECT}", "Sam", "direct", "activity"))
    found = upserts(paths)
    assert sorted(r["kind"] for r in found) == ["image", "text"]
    assert all(r["text"] == "" and "media" not in r and "reply_to" not in r and r["sender"] == "Sam" for r in found)


def test_unknown_types_are_skipped_and_counted(world):
    app, paths = world
    for kind in (6, 10, 14, 28, 59, 99, 123):
        app.message(app.sam, "canary system row", kind=kind)
    body = reader.answer("dry-run", paths, copy)
    assert body["skipped_types"] == 2
    assert "canary" not in json.dumps(upserts(paths))


def test_messages_older_than_the_window_stay_behind(world):
    app, paths = world
    app.message(app.sam, "canary old", ago=15 * 86_400)
    assert "canary old" not in json.dumps(upserts(paths))


def test_a_quoted_reply_points_at_the_quoted_message(world):
    app, paths = world
    app.message(app.sam, "the question", stanza="quoted-one", ago=120)
    metadata = b"\x08\x01" + b"\x2a" + bytes([10]) + b"quoted-one"
    app.message(app.sam, "the answer", media=app.media(metadata=metadata))
    found = {r["text"]: r for r in upserts(paths)}
    assert found["the answer"]["reply_to"] == found["the question"]["msg_key"]
    assert extract.quoted_stanza(b"\x2a\xff") == "" and extract.quoted_stanza(b"\xff" * 20) == ""


@pytest.mark.parametrize("text, gone", [
    ("your verification code is 482913", "482913"),
    ("G-553201 is your code", "553201"),
    ("验证码 7731 请勿告诉他人", "7731"),
    ("card 4111 1111 1111 1111 exp soon", "1111 1111"),
    ("password: hunter-two!", "hunter-two!"),
    ("wifi pwd is opensesame", "opensesame"),
    ("key " + "sk-" + "a" * 24, "a" * 24),
    ("Authorization: Basic Zm9vOmJhcg==", "Zm9vOmJhcg"),
])
def test_redaction(text, gone):
    cleaned, count = redact(text)
    assert gone not in cleaned and MARK in cleaned and count >= 1


@pytest.mark.parametrize("text", ["dinner at 1930 on the 12th", "order 4111 1111 1111 1112", "see you in 2027"])
def test_ordinary_numbers_survive(text):
    assert redact(text) == (text, 0)


def test_redaction_happens_before_a_record_exists(world):
    app, paths = world
    app.message(app.sam, "your login code is 904417")
    app.message(app.sam, None, kind=8, media=app.media(title="pin: 5521"))
    text = json.dumps(records(paths))
    assert "904417" not in text and "5521" not in text and reader.answer("dry-run", paths, copy)["redactions"] == 2


# --- the schema gate ---------------------------------------------------------------------------------------------

def refused(paths):
    body = reader.answer("dry-run", paths, copy)
    assert body["ok"] is False and body["error"] == "schema_changed" and body["problems"]
    assert "chats" not in body and "lunch" not in json.dumps(body)
    return body["problems"]


@pytest.mark.parametrize("table, column", [(t, c) for t, cs in schema.REQUIRED.items() for c in cs])
def test_a_missing_column_stops_the_run(world, table, column):
    app, paths = world
    app.db.execute(f"ALTER TABLE {table} RENAME COLUMN {column} TO ZRENAMED")
    assert f"{table}.{column}: missing" in refused(paths)
    doctor = reader.answer("doctor", paths, copy)
    assert doctor["ok"] and f"{table}.{column}: missing" in doctor["problems"] and "message_types" not in doctor


@pytest.mark.parametrize("table", list(schema.REQUIRED))
def test_a_missing_table_stops_the_run(world, table):
    app, paths = world
    app.db.execute(f"DROP TABLE {table}")
    assert f"{table}: missing" in refused(paths)


def test_a_view_cannot_stand_in_for_a_table(world):
    app, paths = world
    app.db.execute("ALTER TABLE ZWAPROFILEPUSHNAME RENAME TO ZREAL")
    app.db.execute("CREATE VIEW ZWAPROFILEPUSHNAME AS SELECT * FROM ZREAL")
    assert "ZWAPROFILEPUSHNAME: missing" in refused(paths)


def test_a_retyped_column_stops_the_run(world):
    app, paths = world
    app.db.execute("ALTER TABLE ZWAMESSAGE DROP COLUMN ZTEXT")
    app.db.execute("ALTER TABLE ZWAMESSAGE ADD COLUMN ZTEXT BLOB")
    assert "ZWAMESSAGE.ZTEXT: type changed" in refused(paths)


@pytest.mark.parametrize("change", [
    "UPDATE ZWAMESSAGE SET ZISFROMME = 2",
    "UPDATE ZWAMESSAGE SET ZMESSAGEDATE = ZMESSAGEDATE * 1000",
    "UPDATE ZWAMESSAGE SET ZMESSAGEDATE = ZMESSAGEDATE / 1000",  # rows would leave the window: caught, not deleted
    "UPDATE ZWAMESSAGE SET ZTEXT = NULL",
    "UPDATE ZWAMESSAGE SET ZGROUPMEMBER = NULL",
    "UPDATE ZWACHATSESSION SET ZSESSIONTYPE = 2",
    "DELETE FROM Z_METADATA",
])
def test_a_column_that_changed_meaning_stops_the_run(world, change):
    app, paths = world
    app.db.execute(change)
    refused(paths)


def test_a_chat_that_vanished_is_reported_and_the_rest_goes_on(world):
    app, paths = world
    app.db.execute("DELETE FROM ZWACHATSESSION WHERE Z_PK = ?", (app.sam,))
    body = reader.answer("dry-run", paths, copy)
    assert {c["label"]: c["found"] for c in body["chats"]} == {"Family": True, "Sam": False}


def test_two_sessions_for_one_address_are_not_guessed_between(world):
    app, paths = world
    app.message(app.chat(f"sam{DIRECT}", 0, "Sam again"), "canary twin")
    body = reader.answer("dry-run", paths, copy)
    assert {c["label"]: c["found"] for c in body["chats"]} == {"Family": True, "Sam": False}


# --- the clone ----------------------------------------------------------------------------------------------------

def test_the_clone_is_removed_however_the_run_ends(world):
    app, paths = world
    with pytest.raises(RuntimeError):
        with snapshots.snapshot(paths, copy) as taken:
            assert taken.connection.execute("SELECT COUNT(*) FROM ZWAMESSAGE").fetchone() == (7,)
            with pytest.raises(Exception, match="readonly"):
                taken.connection.execute("DELETE FROM ZWAMESSAGE")
            raise RuntimeError
    assert list(paths.clones.iterdir()) == []


def test_leftovers_from_a_crash_are_removed(world, tmp_path):
    app, paths = world
    settings.ensure_dir(paths.clones)
    (paths.clones / "clone-old").mkdir()
    (paths.clones / "clone-old" / "ChatStorage.sqlite").write_text("old")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep").write_text("keep")
    (paths.clones / "link").symlink_to(outside)
    reader.run(paths, copy)
    assert list(paths.clones.iterdir()) == [] and (outside / "keep").exists()


def test_a_checkpoint_during_the_copy_is_retried(world):
    app, paths = world
    calls = []

    def disturbed(source, target):
        copy(source, target)
        calls.append(source.name)
        if len(calls) == 2:  # after the first database and log copy
            app.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    with snapshots.snapshot(paths, disturbed) as taken:
        assert taken.attempts == 2


def test_it_gives_up_rather_than_read_a_torn_copy(world):
    app, paths = world

    def always(source, target):
        copy(source, target)
        app.message(app.sam, "more")
        app.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    assert reader.answer("dry-run", paths, always)["error"] == "snapshot_busy"
    assert list(paths.clones.iterdir()) == []


@pytest.mark.parametrize("error, code", [(PermissionError(1, "no"), "no_access"), (OSError(18, "x"), "failed")])
def test_a_refused_clone_is_reported(world, error, code):
    app, paths = world

    def refuse(source, target):
        raise error

    assert reader.answer("dry-run", paths, refuse)["error"] == code


def test_missing_and_corrupt_databases(tmp_path):
    paths = reader_paths(tmp_path)
    assert reader.answer("doctor", paths, copy) == {"ok": False, "error": "db_missing"}
    paths.database.parent.mkdir()
    paths.database.write_bytes(b"not a database" * 200)
    assert reader.answer("doctor", paths, copy) == {"ok": False, "error": "corrupt_clone"}
    assert list(paths.clones.iterdir()) == []


def test_an_unexpected_error_never_quotes_a_row(world, monkeypatch):
    app, paths = world

    def explode(*args):
        raise ValueError("canary message text")

    monkeypatch.setattr(extract, "messages", explode)
    assert reader.answer("dry-run", paths, copy) == {"ok": False, "error": "failed", "detail": "ValueError"}


@pytest.mark.parametrize("cloner", [copy] + ([snapshots.clonefile] if sys.platform == "darwin" else []))
def test_accepted_clones_hold_only_whole_transactions(tmp_path, cloner):
    paths = reader_paths(tmp_path)
    app = FakeWhatsApp(paths.database)
    chat = app.chat(f"sam{DIRECT}", 0, "Sam")
    stop = threading.Event()

    def write():
        count = 0
        while not stop.is_set():
            app.db.execute("BEGIN")
            app.message(chat, "x" * 900)
            app.message(chat, "y" * 900)
            app.db.execute("COMMIT")
            count += 1
            if count % 7 == 0:
                app.db.execute(f"PRAGMA wal_checkpoint({'TRUNCATE' if count % 14 else 'PASSIVE'})")
            time.sleep(0.004)

    writer = threading.Thread(target=write)
    writer.start()
    accepted, seen = 0, []
    try:
        for _ in range(40):
            try:
                with snapshots.snapshot(paths, cloner) as taken:  # passes quick_check, or raises
                    seen.append(taken.connection.execute("SELECT COUNT(*) FROM ZWAMESSAGE").fetchone()[0])
                    accepted += 1
            except snapshots.SnapshotError as error:
                assert error.code == "snapshot_busy"
    finally:
        stop.set()
        writer.join()
        app.close()
    assert accepted >= 10 and all(count % 2 == 0 for count in seen)


# --- fixed locations ------------------------------------------------------------------------------------------------

def test_locations_ignore_the_environment(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    paths = locations.Paths.for_user()
    assert str(paths.database).startswith("/nonexistent/dom-tests/Library/Group Containers/")
    if sys.platform == "darwin":
        monkeypatch.setenv("TMPDIR", str(tmp_path))
        assert real_user_temp().is_dir() and tmp_path not in real_user_temp().parents


def test_the_batch_contract_refuses_anything_odd(world):
    app, paths = world
    batch = records(paths)[0]
    assert protocol.validate_batch(batch)
    record = batch["upserts"][0]
    bad = [
        {**batch, "extra": 1},
        {**batch, "v": 2},
        {**batch, "upserts": [{**record, "jid": "x"}]},
        {**batch, "upserts": [{**record, "text": "x" * (protocol.MAX_TEXT + 1)}]},
        {**batch, "upserts": [record] * (protocol.MAX_MESSAGES + 1)},
        {**batch, "upserts": [{**record, "msg_key": f"{n:032x}", "text": "é" * 4000} for n in range(300)]},
        {**batch, "upserts": [{**record, "media": {"path": "x"}}]},
        {**batch, "status": {**batch["status"], "state": "schema_changed"}},
        [batch],
    ]
    for wrong in bad:
        with pytest.raises(protocol.ProtocolError):
            protocol.validate_batch(wrong)
