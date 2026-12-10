"""Backup and restore through the CLI using a temporary synthetic home."""

import io
import os
import re
import sqlite3
import stat
import tarfile
from contextlib import closing

import pytest

from dom import release
from dom.backup import DATABASE_FILES, backup, backup_before
from dom.cli import main


@pytest.fixture
def source(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    with closing(sqlite3.connect(home / "state.db")) as conn, conn:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("CREATE TABLE sample (name TEXT)")
        conn.execute("INSERT INTO sample VALUES ('committed')")
    return home


def create_fixture_files(home):
    (home / "memory").mkdir()
    for name, text in {
        "SOUL.md": "A synthetic soul",
        "memory/MEMORY.md": "A synthetic note",
        ".env": "# Synthetic fixture with no secrets",
        "state.db.v41.bak": "excluded",
        "state.db.v41.bak.0123abcd.tmp": "excluded",
        ".claim": "excluded",
        "traces.db": "excluded",
        "traces.db-wal": "excluded",
    }.items():
        (home / name).write_text(text)


def test_backup_contains_home_files_and_a_private_sqlite_snapshot(source, capsys):
    create_fixture_files(source)
    with closing(sqlite3.connect(source / "state.db")) as writer:
        writer.execute("INSERT INTO sample VALUES ('second committed row')")
        writer.commit()
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("INSERT INTO sample VALUES ('not committed')")

        assert main(["backup", str(source)]) == 0

        (archive,) = (source.parent / "backups").glob("*.tar.gz")
        assert re.fullmatch(r"dom-\d{8}-\d{6}\.tar\.gz", archive.name)
        assert stat.S_IMODE(archive.stat().st_mode) == 0o600
        output = capsys.readouterr().out
        assert str(archive) in output and str(archive.stat().st_size) in output
        with tarfile.open(archive) as tar:
            assert {member.name for member in tar if member.isfile()} == {
                "SOUL.md", "memory/MEMORY.md", ".env", "state.db",
            }
            snapshot = source.parent / "snapshot.db"
            snapshot.write_bytes(tar.extractfile("state.db").read())
        with closing(sqlite3.connect(snapshot)) as copied:
            assert copied.execute("PRAGMA integrity_check").fetchone() == ("ok",)
            assert copied.execute("SELECT COUNT(*) FROM sample").fetchone() == (2,)


def test_backup_rotation_only_removes_matching_old_archives(source, tmp_path):
    dest = tmp_path / "custom"
    dest.mkdir()
    old = dest / "dom-20000101-010101.tar.gz"
    unrelated = dest / "dom-20000101.tar.gz"
    other = dest / "weekly.tar.gz"
    for path in (old, unrelated, other):
        path.touch()

    for _ in range(3):
        assert main(["backup", str(source), "--keep", "2", "--to", str(dest)]) == 0

    assert not old.exists()
    assert unrelated.exists() and other.exists()
    assert len(list(dest.glob("dom-????????-??????.tar.gz"))) == 2


def test_backup_failure_exits_1_and_leaves_no_archive(tmp_path):
    home = tmp_path / "empty"
    home.mkdir()
    assert main(["backup", str(home)]) == 1
    assert not list((tmp_path / "backups").glob("*.tar.gz"))


def test_restore_round_trip_then_refuses_the_nonempty_home(source, tmp_path):
    create_fixture_files(source)
    assert main(["backup", str(source)]) == 0
    (archive,) = (tmp_path / "backups").glob("*.tar.gz")

    restored = tmp_path / "restored"
    restored.mkdir()
    assert main(["restore", str(archive), str(restored)]) == 0
    assert (restored / "SOUL.md").read_text() == "A synthetic soul"
    assert (restored / "memory/MEMORY.md").read_text() == "A synthetic note"
    assert (restored / ".env").read_text() == "# Synthetic fixture with no secrets"
    assert not (restored / ".claim").exists()
    with closing(sqlite3.connect(restored / "state.db")) as conn:
        assert conn.execute("SELECT name FROM sample").fetchall() == [("committed",)]

    (restored / "SOUL.md").write_text("Keep this")
    assert main(["restore", str(archive), str(restored)]) == 1
    assert (restored / "SOUL.md").read_text() == "Keep this"


@pytest.mark.parametrize(("name", "kind"), [
    ("../outside", tarfile.REGTYPE),
    ("memory/../../outside", tarfile.REGTYPE),
    ("/outside", tarfile.REGTYPE),
    ("link", tarfile.SYMTYPE),
    ("link", tarfile.LNKTYPE),
    ("fifo", tarfile.FIFOTYPE),
])
def test_restore_refuses_unsafe_members_without_installing_any_files(tmp_path, name, kind):
    archive = tmp_path / "unsafe.tar.gz"
    home = tmp_path / "restored"
    home.mkdir()
    with tarfile.open(archive, "w:gz") as tar:
        valid = tarfile.TarInfo("SOUL.md")
        valid.size = 4
        tar.addfile(valid, io.BytesIO(b"test"))
        unsafe = tarfile.TarInfo(name)
        unsafe.type = kind
        unsafe.linkname = "SOUL.md"
        tar.addfile(unsafe)

    assert main(["restore", str(archive), str(home)]) == 1
    assert list(home.iterdir()) == []
    assert not (tmp_path / "outside").exists()


def test_backup_rotation_never_deletes_the_archive_just_created(source, tmp_path):
    dest = tmp_path / "custom"
    dest.mkdir()
    for name in ("dom-29990101-000000.tar.gz", "dom-29990102-000000.tar.gz"):
        (dest / name).touch()

    archive = backup(source, keep=2, destination=dest)

    assert archive.exists()
    assert sorted(path.name for path in dest.glob("dom-*.tar.gz")) == sorted(
        ["dom-29990102-000000.tar.gz", archive.name]
    )



def test_backup_falls_back_when_hard_links_are_unsupported(source, tmp_path, monkeypatch):
    def no_link(*args, **kwargs):
        raise PermissionError("hard links unsupported")

    monkeypatch.setattr(os, "link", no_link)

    archive = backup(source, destination=tmp_path / "custom")

    assert archive.is_file()
    with tarfile.open(archive) as tar:
        assert "state.db" in tar.getnames()


def test_backup_keeps_the_owner_place_photos_and_leaves_out_the_other_media(source, tmp_path):
    (source / "media" / "places").mkdir(parents=True)
    (source / "media" / "places" / "cafe.jpg").write_bytes(b"photo")
    (source / "media" / "7").mkdir()
    (source / "media" / "7" / "note.ogg").write_bytes(b"voice")
    assert main(["backup", str(source)]) == 0
    (archive,) = (tmp_path / "backups").glob("*.tar.gz")
    with tarfile.open(archive) as tar:
        assert {member.name for member in tar if member.isfile()} == {"state.db", "media/places/cafe.jpg"}
    restored = tmp_path / "restored"
    assert main(["restore", str(archive), str(restored)]) == 0
    assert (restored / "media" / "places" / "cafe.jpg").read_bytes() == b"photo"
    assert not (restored / "media" / "7").exists()


def test_backup_never_follows_a_media_link_out_of_the_home(source, tmp_path):
    outside = tmp_path / "outside"
    (outside / "places").mkdir(parents=True)
    (outside / "places" / "secret.jpg").write_bytes(b"not dom's")
    (source / "media").symlink_to(outside, target_is_directory=True)
    try:
        code = main(["backup", str(source)])
    except ValueError:
        code = 1
    assert code != 0
    for archive in (tmp_path / "backups").glob("*.tar.gz"):
        with tarfile.open(archive) as tar:
            assert "media/places/secret.jpg" not in tar.getnames()


def test_a_restored_backup_brings_back_no_update_or_process_bookkeeping(source, tmp_path):
    """The pre-update archive is taken while the deploy's state says pending: restoring it must not make the next
    start wait for a deploy that is not running, or carry the old process's ready marker, codes and locks."""
    release.write_state(source, {"status": "pending", "tag": "v0.10.0"})
    release.mark_ready(source, base=tmp_path, pid=4242)
    for name in (".dashboard-login", ".dashboard-login.lock", ".env.lock", ".config.lock", ".setup-listening"):
        (source / name).write_text("{}")
    (source / "SOUL.md").write_text("A synthetic soul")
    archive = backup(source)
    with tarfile.open(archive) as tar:
        assert {member.name for member in tar if member.isfile()} == {"state.db", "SOUL.md"}


def test_only_doms_own_database_files_at_the_top_of_the_home_are_left_out(source):
    (source / "skills").mkdir()
    kept = {
        "skills/keep.md", "skills/notes.bak.md", "skills/state.db-notes.md", "skills/state.db",
        "memory.bak", "state.db-notes.md", "config.toml.bak",
    }
    for name in [*kept, "state.db.v7.bak", "state.db.v7.bak.0123abcd.tmp"]:
        (source / name).write_text("x")
    with tarfile.open(backup(source)) as tar:
        assert {member.name for member in tar if member.isfile()} == {"state.db", *kept}
    assert all(DATABASE_FILES.fullmatch(name) for name in ("state.db-wal", "state.db-shm", "state.db-journal"))


def test_archives_before_an_update_or_a_memory_change_keep_their_own_count(source, tmp_path, monkeypatch):
    nightly = tmp_path / "backups"
    nightly.mkdir()
    for day in range(1, 8):
        (nightly / f"dom-2026120{day}-040000.tar.gz").touch()
    archives = []
    for second in range(5):
        monkeypatch.setattr("dom.backup.datetime", _clock(second))
        archives.append(backup_before(source, "pre-update"))
    assert len(list(nightly.glob("dom-*.tar.gz"))) == 7  # the nightly history is untouched
    folder = nightly / "pre-update"
    assert sorted(folder.glob("dom-*.tar.gz")) == archives[-3:]
    assert backup_before(source, "pre-memory").parent == nightly / "pre-memory"
    assert release._backup(source).parent == folder  # the update's own backup


def _clock(second):
    from datetime import datetime, timezone

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 10, 4, 0, second, tzinfo=timezone.utc)

    return Clock
