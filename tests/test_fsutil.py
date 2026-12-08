import os
import stat
from pathlib import Path

import pytest

from dom import fsutil
from dom.fsutil import write_atomic


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def test_creates_a_private_file(tmp_path):
    target = tmp_path / "note.txt"
    write_atomic(target, "hello")
    assert target.read_text() == "hello"
    assert _mode(target) == 0o600


def test_writes_bytes_unchanged(tmp_path):
    target = tmp_path / "blob.bin"
    write_atomic(target, b"\x00\xff\x10")
    assert target.read_bytes() == b"\x00\xff\x10"


def test_text_is_utf8(tmp_path):
    target = tmp_path / "t.txt"
    write_atomic(target, "café ☕")
    assert target.read_bytes() == "café ☕".encode("utf-8")


def test_replaces_an_existing_file_and_applies_the_mode(tmp_path):
    target = tmp_path / "config.toml"
    target.write_text("old")
    target.chmod(0o644)
    write_atomic(target, "new", mode=0o640)
    assert target.read_text() == "new"
    assert _mode(target) == 0o640


def test_the_temp_file_is_private_before_any_data_is_written(tmp_path, monkeypatch):
    seen = []
    real = os.fsync

    def spy(fd):
        seen.append(_mode(next(p for p in tmp_path.iterdir() if p.name != "target")))
        return real(fd)

    monkeypatch.setattr(fsutil.os, "fsync", spy)
    write_atomic(tmp_path / "target", "secret", mode=0o600)
    assert seen == [0o600]


def test_syncs_the_file_to_disk_before_the_swap(tmp_path, monkeypatch):
    calls = []
    real_fsync, real_replace = os.fsync, os.replace
    monkeypatch.setattr(fsutil.os, "fsync", lambda fd: (calls.append("fsync"), real_fsync(fd))[1])
    monkeypatch.setattr(fsutil.os, "replace", lambda a, b: (calls.append("replace"), real_replace(a, b))[1])
    write_atomic(tmp_path / "target", "x")
    assert calls == ["fsync", "replace"]


def test_a_failed_write_leaves_the_old_file_and_no_temp_file(tmp_path, monkeypatch):
    target = tmp_path / "target"
    target.write_text("old")

    def boom(*_):
        raise OSError("disk full")

    monkeypatch.setattr(fsutil.os, "replace", boom)
    with pytest.raises(OSError):
        write_atomic(target, "new")
    assert target.read_text() == "old"
    assert [p.name for p in tmp_path.iterdir()] == ["target"]


def test_a_link_at_the_path_is_replaced_not_written_through(tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("keep me")
    target = tmp_path / "target"
    target.symlink_to(outside)
    write_atomic(target, "new")
    assert outside.read_text() == "keep me"
    assert not target.is_symlink() and target.read_text() == "new"


def test_a_missing_folder_is_an_error(tmp_path):
    with pytest.raises(FileNotFoundError):
        write_atomic(tmp_path / "nope" / "file", "x")
