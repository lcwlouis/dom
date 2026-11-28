"""What a guest desktop task leaves behind for the owner: the PNG screenshots it sent to its chat.

A guest task runs in a container that is removed when it ends, so without this the owner could never look at what a
chat was sent. The pictures are kept in `guest-desktop/` beside DOM_HOME: never inside the workspace, never mounted into
any container, and not in backups. One folder per task (`task-<id>`), pictures only, so nothing here can be run or
confused with the owner's own files. Names are checked against a fixed pattern and every file is opened without
following links; old tasks are dropped after `[desktop.guest] keep_artifacts_days` and by a total size cap."""

from __future__ import annotations

import logging
import os
import re
import shutil
import stat
import time
from collections.abc import Sequence
from pathlib import Path

from dom.actions import SendFile
from dom.desktop.files import safe_filename

log = logging.getLogger(__name__)
FOLDER = "guest-desktop"
PNG = b"\x89PNG\r\n\x1a\n"
MAX_FILE_BYTES = 10_000_000
MAX_TOTAL_BYTES = 200_000_000  # when the pictures of all tasks pass this, the oldest tasks go first
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,119}\.png")
TASK = re.compile(r"task-(\d{1,12})")


class GuestFileError(ValueError):
    """A request the store refuses: not found, or not a picture it keeps."""


def root(home: Path) -> Path:
    """The folder of every guest task's pictures, beside DOM_HOME. It is created on first use."""
    folder = home.resolve().parent / FOLDER
    if folder.is_symlink() or folder == home.resolve():
        raise GuestFileError("The guest desktop folder must be a regular directory beside DOM_HOME.")
    return folder


def _task_folder(home: Path, task_id: int) -> Path:
    if not isinstance(task_id, int) or isinstance(task_id, bool) or task_id < 1:
        raise GuestFileError("Not found.")
    return root(home) / f"task-{task_id}"


def save(home: Path, task_id: int, files: Sequence[SendFile], *, keep_days: int, max_total: int = MAX_TOTAL_BYTES) -> list[str]:
    """Keep the pictures a task sent, and drop what is past its time. Each is written to a temporary name and moved into
    place, so a restart never leaves half a picture. Returns the names kept; nothing is kept when `keep_days` is 0."""
    if keep_days <= 0 or not files:
        return []
    folder = _task_folder(home, task_id)
    kept = []
    for index, file in enumerate(files, 1):
        if not file.data.startswith(PNG) or len(file.data) > MAX_FILE_BYTES:
            continue  # only a real picture of a sane size: a guest task may send nothing else
        stem = Path(safe_filename(file.filename)).stem[:100] or "screenshot"
        name = f"{index}-{stem}.png"
        if not NAME.fullmatch(name):
            continue
        folder.parent.mkdir(mode=0o700, exist_ok=True)  # made when there is something to keep, never empty
        folder.mkdir(mode=0o700, exist_ok=True)
        temporary = folder / f".incoming-{os.urandom(6).hex()}"
        try:
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "wb") as handle:
                handle.write(file.data)
            os.replace(temporary, folder / name)
        finally:
            temporary.unlink(missing_ok=True)
        kept.append(name)
    prune(home, keep_days, max_total=max_total)
    return kept


def tasks(home: Path) -> dict[int, list[dict]]:
    """Every task that has pictures: its id, newest first, with each picture's name, size and time."""
    try:
        folder = root(home)
        entries = [item for item in folder.iterdir() if TASK.fullmatch(item.name) and item.is_dir() and not item.is_symlink()]
    except (OSError, GuestFileError):
        return {}
    found = {}
    for item in entries:
        files = _pictures(item)
        if files:
            found[int(item.name[5:])] = files
    return dict(sorted(found.items(), reverse=True))


def _pictures(folder: Path) -> list[dict]:
    pictures = []
    try:
        names = sorted(os.listdir(folder))
    except OSError:
        return []
    for name in names:
        if not NAME.fullmatch(name):
            continue
        try:
            info = os.lstat(folder / name)
        except OSError:
            continue
        if stat.S_ISREG(info.st_mode):
            pictures.append({"name": name, "size": info.st_size, "modified": info.st_mtime})
    return pictures


def read(home: Path, task_id: int, name: str) -> bytes:
    """One picture's bytes. The name must be one this store wrote, and it is opened without following a link."""
    if not isinstance(name, str) or not NAME.fullmatch(name):
        raise GuestFileError("Not found.")
    path = _task_folder(home, task_id) / name
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        raise GuestFileError("Not found.") from None
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise GuestFileError("Not found.")
        return handle.read(MAX_FILE_BYTES + 1)[:MAX_FILE_BYTES]


def delete(home: Path, task_id: int, name: str | None = None) -> int:
    """Delete one picture, or every picture of a task (its folder with it). Returns how many were removed."""
    folder = _task_folder(home, task_id)
    if name is not None:
        if not NAME.fullmatch(name) or not any(item["name"] == name for item in _pictures(folder)):
            raise GuestFileError("Not found.")
        (folder / name).unlink()
        _drop_if_empty(folder)
        return 1
    if folder.is_symlink() or not folder.is_dir():
        raise GuestFileError("Not found.")
    count = len(_pictures(folder))
    shutil.rmtree(folder, ignore_errors=True)
    return count


def _drop_if_empty(folder: Path) -> None:
    if not _pictures(folder):
        shutil.rmtree(folder, ignore_errors=True)


def prune(home: Path, keep_days: int, *, max_total: int = MAX_TOTAL_BYTES, now: float | None = None) -> int:
    """Drop the pictures older than `keep_days`, then the oldest tasks while the total is over `max_total`. Returns how
    many pictures went."""
    removed = 0
    cutoff = (time.time() if now is None else now) - max(keep_days, 0) * 86400
    kept: list[tuple[float, int, list[dict]]] = []
    for task_id, files in tasks(home).items():
        folder = _task_folder(home, task_id)
        for file in [item for item in files if item["modified"] < cutoff]:
            (folder / file["name"]).unlink(missing_ok=True)
            removed += 1
        left = [item for item in files if item["modified"] >= cutoff]
        if left:
            kept.append((max(item["modified"] for item in left), task_id, left))
        else:
            _drop_if_empty(folder)
    total = sum(item["size"] for _, _, files in kept for item in files)
    for _, task_id, files in sorted(kept):  # oldest first
        if total <= max_total:
            break
        total -= sum(item["size"] for item in files)
        removed += len(files)
        shutil.rmtree(_task_folder(home, task_id), ignore_errors=True)
    return removed


def total_bytes(listing: dict[int, list[dict]]) -> int:
    return sum(item["size"] for files in listing.values() for item in files)
