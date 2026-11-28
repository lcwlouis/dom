"""What a guest desktop task leaves behind for the owner: the PNG screenshots it sent to its chat.

A guest task runs in a container that is removed when it ends, so without this the owner could never look at what a
chat was sent. The pictures are kept in `guest-desktop/` beside DOM_HOME: never inside the workspace, never mounted into
any container, and not in backups. Each instance has a folder of its own there (homes that sit side by side never share
one), and each task has a folder named by the random token stored with its row, not by its number, so a number that is
used again can never show another task's pictures. Folders hold pictures only, so nothing here can be run or confused
with the owner's own files.

Every step starts from a directory descriptor and opens each folder without following links (`O_NOFOLLOW`,
`O_DIRECTORY`), then reads, writes and deletes relative to that descriptor (`dir_fd`). A link planted anywhere under the
store, in place of the store itself, an instance folder or a task folder, is therefore refused, and a link swapped in
after a check changes nothing. Names are checked against a fixed pattern; a picture must be a real, decodable PNG of a
sane size; old pictures are dropped after `[desktop.guest] keep_artifacts_days`, are refused on read once that has
passed, and a total size cap drops the oldest tasks first.

A task the owner deletes from the Work page is moved to `.deleted/` inside the store, not into the deletion archive under
`backups/`: it leaves the Files view at once and expires on the same schedule as any other picture."""

from __future__ import annotations

import hashlib
import io
import logging
import os
import re
import shutil
import stat
import struct
import threading
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path

from PIL import Image

from dom.actions import SendFile
from dom.desktop.files import safe_filename

log = logging.getLogger(__name__)
FOLDER = "guest-desktop"
ASIDE = ".deleted"  # tasks the owner deleted, until their pictures expire
PNG = b"\x89PNG\r\n\x1a\n"
MAX_FILE_BYTES = 10_000_000
MAX_SIDE = 8000  # pixels, either way: a real screenshot is a few thousand at most
MAX_PIXELS = 16_000_000  # decoded in memory to check it, so the area is bounded too
MAX_TOTAL_BYTES = 200_000_000  # when the pictures of all tasks pass this, the oldest tasks go first
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,119}\.png")
TOKEN = re.compile(r"[0-9a-f]{16}")
_FOLDER = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
_WRITING = threading.Lock()  # one change to the store at a time: a save, a sweep and a delete never interleave


class GuestFileError(ValueError):
    """A request the store refuses: not found, or not a picture it keeps."""


def _instance(home: Path) -> str:
    real = home.resolve()
    return f"{re.sub(r'[^A-Za-z0-9]+', '-', real.name).strip('-')[:24] or 'dom'}-{hashlib.sha256(os.fsencode(real)).hexdigest()[:10]}"


def root(home: Path) -> Path:
    """This instance's folder of every guest task's pictures, beside DOM_HOME. It is created on first use."""
    return home.resolve().parent / FOLDER / _instance(home)


def _token(token: object) -> str:
    if not isinstance(token, str) or not TOKEN.fullmatch(token):
        raise GuestFileError("Not found.")
    return token


def valid_png(data: bytes) -> bool:
    """A decodable PNG of a sane size. The signature alone proves nothing, so the header is read first (its size is
    bounded before anything is decoded) and then the whole picture is decoded."""
    if len(data) > MAX_FILE_BYTES or not data.startswith(PNG) or data[8:16] != b"\x00\x00\x00\x0dIHDR":
        return False
    width, height = struct.unpack(">II", data[16:24])
    if not (0 < width <= MAX_SIDE and 0 < height <= MAX_SIDE and width * height <= MAX_PIXELS):
        return False
    try:
        with Image.open(io.BytesIO(data)) as image:
            if image.format != "PNG" or image.size != (width, height):
                return False
            image.load()
    except Exception:  # truncated, corrupt, a decompression bomb: whatever Pillow objects to
        return False
    return True


# ---- folders, always from a descriptor ----------------------------------------------------------------------------------


def _enter(parent: int, name: str, *, create: bool = False) -> int:
    """The folder `name` of the open folder `parent`, opened without following a link. OSError when it is missing, is a
    link or is not a folder."""
    try:
        return os.open(name, _FOLDER, dir_fd=parent)
    except FileNotFoundError:
        if not create:
            raise
    try:
        os.mkdir(name, 0o700, dir_fd=parent)
    except FileExistsError:
        pass
    return os.open(name, _FOLDER, dir_fd=parent)


@contextmanager
def _open(home: Path, *path: str, create: bool = False) -> Iterator[int]:
    """The descriptor of `guest-desktop/<instance>/<path...>`, every folder on the way entered without following links.
    GuestFileError when any of them is missing, a link or not a folder."""
    opened: list[int] = []
    try:
        try:
            opened.append(os.open(home.resolve().parent, os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_CLOEXEC", 0)))
            for part in (FOLDER, _instance(home), *path):
                opened.append(_enter(opened[-1], part, create=create))
        except OSError:
            raise GuestFileError("Not found.") from None
        yield opened[-1]
    finally:
        for descriptor in reversed(opened):
            os.close(descriptor)


def _pictures(folder: int) -> list[dict]:
    pictures = []
    try:
        names = sorted(os.listdir(folder))
    except OSError:
        return []
    for name in names:
        if not NAME.fullmatch(name):
            continue
        try:
            info = os.stat(name, dir_fd=folder, follow_symlinks=False)
        except OSError:
            continue
        if stat.S_ISREG(info.st_mode):
            pictures.append({"name": name, "size": info.st_size, "modified": info.st_mtime})
    return pictures


def _scan(place: int) -> dict[str, list[dict]]:
    """Every task folder in `place` that holds pictures. A link, or anything that is not a folder, is skipped."""
    found = {}
    try:
        names = os.listdir(place)
    except OSError:
        return {}
    for name in names:
        if not TOKEN.fullmatch(name):
            continue
        try:
            folder = _enter(place, name)
        except OSError:
            continue
        try:
            if files := _pictures(folder):
                found[name] = files
        finally:
            os.close(folder)
    return found


def _remove(place: int, token: str) -> None:
    shutil.rmtree(token, ignore_errors=True, dir_fd=place)


# ---- the store -----------------------------------------------------------------------------------------------------------


def save(
    home: Path, token: str, files: Sequence[SendFile], *, keep_days: int, max_total: int = MAX_TOTAL_BYTES,
) -> list[str]:
    """Keep the pictures a task sent, and drop what is past its time. Each is written to a temporary name and moved into
    place, so a restart never leaves half a picture. Returns the names kept; nothing is kept when `keep_days` is 0 and a
    file that is not a real PNG is skipped."""
    token = _token(token)
    if keep_days <= 0 or not files:
        return []
    wanted = []
    for index, file in enumerate(files, 1):
        stem = Path(safe_filename(file.filename)).stem[:100] or "screenshot"
        if NAME.fullmatch(name := f"{index}-{stem}.png") and valid_png(file.data):
            wanted.append((name, file.data))
    kept = []
    if wanted:
        with _WRITING, _open(home, create=True) as place:
            try:
                folder = _enter(place, token, create=True)
            except OSError:  # a link, or something that is not a folder, where the task's folder should be
                raise GuestFileError("The guest desktop folder of this task is not a regular directory.") from None
            try:
                for name, data in wanted:
                    temporary = f".incoming-{os.urandom(6).hex()}"
                    try:
                        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=folder)
                        with os.fdopen(fd, "wb") as handle:
                            handle.write(data)
                        os.replace(temporary, name, src_dir_fd=folder, dst_dir_fd=folder)
                    finally:
                        try:
                            os.unlink(temporary, dir_fd=folder)
                        except FileNotFoundError:
                            pass
                    kept.append(name)
            finally:
                os.close(folder)
    prune(home, keep_days, max_total=max_total)
    return kept


def tasks(home: Path) -> dict[str, list[dict]]:
    """Every task that has pictures, newest first: its token, with each picture's name, size and time."""
    try:
        with _open(home) as place:
            found = _scan(place)
    except GuestFileError:
        return {}
    return dict(sorted(found.items(), key=lambda item: max(file["modified"] for file in item[1]), reverse=True))


def _expired(modified: float, keep_days: int, now: float | None) -> bool:
    return keep_days <= 0 or modified <= (time.time() if now is None else now) - keep_days * 86400


def read(home: Path, token: str, name: str, *, keep_days: int, now: float | None = None) -> bytes:
    """One picture's bytes. The name must be one this store wrote, it is opened without following a link, and a picture
    past its retention is refused even if no sweep has removed it yet."""
    token = _token(token)
    if not isinstance(name, str) or not NAME.fullmatch(name):
        raise GuestFileError("Not found.")
    with _open(home, token) as folder:
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0), dir_fd=folder)
        except OSError:
            raise GuestFileError("Not found.") from None
        with os.fdopen(fd, "rb") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or _expired(info.st_mtime, keep_days, now):
                raise GuestFileError("Not found.")
            return handle.read(MAX_FILE_BYTES + 1)[:MAX_FILE_BYTES]


def delete(home: Path, token: str, name: str | None = None) -> int:
    """Delete one picture, or every picture of a task (its folder with it). Returns how many were removed."""
    token = _token(token)
    if name is not None and not NAME.fullmatch(name):
        raise GuestFileError("Not found.")
    with _WRITING, _open(home) as place:
        try:
            folder = _enter(place, token)
        except OSError:
            raise GuestFileError("Not found.") from None
        try:
            pictures = _pictures(folder)
            if name is not None:
                if not any(item["name"] == name for item in pictures):
                    raise GuestFileError("Not found.")
                os.unlink(name, dir_fd=folder)
                count, empty = 1, len(pictures) == 1
            else:
                count, empty = len(pictures), True
        finally:
            os.close(folder)
        if empty:
            _remove(place, token)
        return count


def retire(home: Path, token: str) -> bool:
    """Set a deleted task's pictures aside, still inside the store, so they leave the Files view now and expire on the
    same schedule as the rest. False when there was nothing to set aside."""
    token = _token(token)
    try:
        with _WRITING, _open(home) as place:
            try:
                os.close(_enter(place, token))  # a folder, not a link
            except OSError:
                return False
            aside = _enter(place, ASIDE, create=True)
            try:
                _remove(aside, token)
                os.rename(token, token, src_dir_fd=place, dst_dir_fd=aside)
            finally:
                os.close(aside)
            return True
    except (GuestFileError, OSError) as error:
        log.warning("could not set the screenshots of a deleted guest task aside (%s)", type(error).__name__)
        return False


def prune(home: Path, keep_days: int, *, max_total: int = MAX_TOTAL_BYTES, now: float | None = None) -> int:
    """Drop the pictures older than `keep_days` (the tasks set aside too), then the oldest tasks while the total is over
    `max_total`, the ones set aside first. Returns how many pictures went."""
    removed = 0
    kept: list[tuple[bool, float, int, str, int]] = []  # live, newest picture, place, task, bytes
    try:
        with _WRITING, _open(home) as place:
            places = [(place, True)]
            try:
                places.append((_enter(place, ASIDE), False))
            except OSError:
                pass
            try:
                for where, live in places:
                    for token, files in _scan(where).items():
                        folder = _enter(where, token)
                        try:
                            for file in files:
                                if _expired(file["modified"], keep_days, now):
                                    os.unlink(file["name"], dir_fd=folder)
                                    removed += 1
                        finally:
                            os.close(folder)
                        left = [file for file in files if not _expired(file["modified"], keep_days, now)]
                        if left:
                            kept.append((live, max(file["modified"] for file in left), where, token, sum(file["size"] for file in left)))
                        else:
                            _remove(where, token)
                total = sum(item[4] for item in kept)
                for live, _, where, token, size in sorted(kept):  # set aside first, then oldest first
                    if total <= max_total:
                        break
                    total -= size
                    removed += len(_scan_one(where, token))
                    _remove(where, token)
            finally:
                for where, live in places[1:]:
                    os.close(where)
    except GuestFileError:
        return removed
    return removed


def _scan_one(place: int, token: str) -> list[dict]:
    try:
        folder = _enter(place, token)
    except OSError:
        return []
    try:
        return _pictures(folder)
    finally:
        os.close(folder)


def total_bytes(listing: dict[str, list[dict]]) -> int:
    return sum(item["size"] for files in listing.values() for item in files)
