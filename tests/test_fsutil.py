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


def test_the_mode_is_applied_whatever_the_umask(tmp_path):
    old = os.umask(0o077)
    try:
        write_atomic(tmp_path / "shared", "x", mode=0o644)
    finally:
        os.umask(old)
    assert _mode(tmp_path / "shared") == 0o644


def test_the_mode_is_set_before_any_data_is_written(tmp_path, monkeypatch):
    order = []
    real_fchmod, real_fdopen = os.fchmod, os.fdopen

    def fchmod(fd, mode):
        order.append("fchmod")
        return real_fchmod(fd, mode)

    def fdopen(fd, *args, **kwargs):
        file = real_fdopen(fd, *args, **kwargs)
        real_write = file.write
        file.write = lambda data: (order.append("write"), real_write(data))[1]
        return file

    monkeypatch.setattr(fsutil.os, "fchmod", fchmod)
    monkeypatch.setattr(fsutil.os, "fdopen", fdopen)
    write_atomic(tmp_path / "target", "secret")
    assert order == ["fchmod", "write"]


def test_a_long_name_still_writes(tmp_path):
    name = "n" * 250
    write_atomic(tmp_path / name, "x")
    assert (tmp_path / name).read_text() == "x"


def test_syncs_the_file_to_disk_before_the_swap(tmp_path, monkeypatch):
    calls = []
    real_fsync, real_replace = os.fsync, os.replace
    monkeypatch.setattr(fsutil.os, "fsync", lambda fd: (calls.append("fsync"), real_fsync(fd))[1])
    monkeypatch.setattr(fsutil.os, "replace", lambda a, b: (calls.append("replace"), real_replace(a, b))[1])
    write_atomic(tmp_path / "target", "x")
    assert calls == ["fsync", "replace"]


@pytest.mark.parametrize("failing", ["replace", "fsync", "fchmod"])
def test_a_failed_write_leaves_the_old_file_and_no_temp_file(tmp_path, monkeypatch, failing):
    target = tmp_path / "target"
    target.write_text("old")

    def boom(*_):
        raise OSError("disk full")

    monkeypatch.setattr(fsutil.os, failing, boom)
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
