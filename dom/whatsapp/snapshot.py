"""A throwaway clone of WhatsApp's database. The live files are never opened with SQLite and never written."""

from __future__ import annotations

import ctypes
import os
import shutil
import sqlite3
import stat
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from dom.whatsapp.paths import Paths
from dom.whatsapp.schema import REQUIRED
from dom.whatsapp.settings import ensure_dir

ATTEMPTS = 5
WAL_HEADER = 32  # magic, version, page size, checkpoint sequence, two salts, two checksums
CLONE_NOFOLLOW = 0x0001
Cloner = Callable[[Path, Path], None]


class SnapshotError(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code  # db_missing, no_access, snapshot_busy or corrupt_clone


@dataclass(frozen=True)
class Snapshot:
    connection: sqlite3.Connection
    attempts: int
    seconds: float
    db_bytes: int
    wal_bytes: int


def clonefile(source: Path, target: Path) -> None:
    """APFS `clonefile`: an instant copy-on-write copy. It fails rather than fall back to anything else."""
    if sys.platform != "darwin":
        raise OSError("clonefile needs macOS")
    libc = ctypes.CDLL(None, use_errno=True)
    libc.clonefile.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint32]
    if libc.clonefile(os.fsencode(source), os.fsencode(target), CLONE_NOFOLLOW):
        number = ctypes.get_errno()
        raise OSError(number, os.strerror(number))


def _wal(database: Path) -> Path:
    return database.with_name(database.name + "-wal")


def _fingerprint(database: Path) -> tuple[tuple[int, int, int], bytes | None]:
    """What changes when a checkpoint or a log reset runs. Appends to the log change neither."""
    info = database.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise SnapshotError("db_missing")
    try:
        descriptor = os.open(_wal(database), os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        header = None
    else:
        with os.fdopen(descriptor, "rb") as file:
            header = file.read(WAL_HEADER)
    return (info.st_ino, info.st_size, info.st_mtime_ns), header


def remove_leftovers(clones: Path) -> None:
    """Delete clones a crashed run left behind."""
    if not os.path.lexists(clones):
        return
    ensure_dir(clones)
    for entry in clones.iterdir():
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry)
        else:
            entry.unlink()


def _clone(database: Path, clones: Path, cloner: Cloner) -> tuple[Path, int]:
    for attempt in range(1, ATTEMPTS + 1):
        folder = Path(tempfile.mkdtemp(prefix="clone-", dir=clones))
        keep = False
        try:
            before = _fingerprint(database)
            copy = folder / database.name
            cloner(database, copy)  # never the -shm: it is a rebuildable index, and a stale one can break recovery
            if before[1] is not None:
                cloner(_wal(database), _wal(copy))
            keep = _fingerprint(database) == before
        except FileNotFoundError:
            if not database.exists():
                raise SnapshotError("db_missing") from None
            # the log went away between the two clones: try again
        except PermissionError:
            raise SnapshotError("no_access") from None
        finally:
            if not keep:
                shutil.rmtree(folder, ignore_errors=True)
        if keep:
            return folder, attempt
        time.sleep(0.05 * attempt)
    raise SnapshotError("snapshot_busy")


def _check(connection: sqlite3.Connection) -> None:
    connection.execute("PRAGMA trusted_schema=OFF")
    connection.execute("PRAGMA temp_store=MEMORY")  # sorting must not spill message text into a temporary file
    tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    for table in sorted(tables & set(REQUIRED)):  # names from our own list
        if connection.execute(f"PRAGMA quick_check({table})").fetchall() != [("ok",)]:
            raise SnapshotError("corrupt_clone")
    connection.execute("PRAGMA query_only=ON")


@contextmanager
def snapshot(paths: Paths, cloner: Cloner = clonefile) -> Iterator[Snapshot]:
    """Clone, verify and open the database; the clone is deleted when the block ends, however it ends."""
    ensure_dir(paths.clones)
    started = time.monotonic()
    folder, attempts = _clone(paths.database, paths.clones, cloner)
    try:
        copy = folder / paths.database.name
        seconds = time.monotonic() - started
        db_bytes = copy.stat().st_size
        wal_bytes = _wal(copy).stat().st_size if _wal(copy).exists() else 0
        connection = None
        try:
            try:
                connection = sqlite3.connect(copy)  # writable, so log recovery can run on the clone
                # Never let a decoding error carry message bytes into an exception.
                connection.text_factory = lambda raw: raw.decode("utf-8", "replace")
                _check(connection)
            except sqlite3.DatabaseError:
                raise SnapshotError("corrupt_clone") from None
            yield Snapshot(connection, attempts, seconds, db_bytes, wal_bytes)
        finally:
            if connection is not None:
                connection.close()
    finally:
        shutil.rmtree(folder, ignore_errors=True)
