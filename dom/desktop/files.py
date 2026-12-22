"""Transfer owner documents through the desktop inbox and sandbox file API."""

from __future__ import annotations

import asyncio
import csv
import logging
import os
import re
import shutil
import stat
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from io import BytesIO, TextIOWrapper
from pathlib import Path, PurePosixPath
from tempfile import NamedTemporaryFile

from dom.actions import SendFile
from dom.desktop.client import SandboxClient, SandboxError
from dom.desktop.navigation import DownloadCheck

MAX_FILE_BYTES = 20_000_000
MAX_RESULT_FILES = 5
MAX_INBOX_FILES = 5
MAX_INBOX_BYTES = 50_000_000
OUTBOX_DIR = "/home/gem/outbox"
log = logging.getLogger(__name__)


def inbox_dir(task_ref: str) -> str:
    """Where one task's documents go in the sandbox: a fresh directory per task, named by its public id."""
    return f"/home/gem/inbox-{task_ref}"


def safe_filename(raw: str | None) -> str:
    basename = PurePosixPath((raw or "").replace("\\", "/")).name
    return re.sub(r"[^a-zA-Z0-9._-]+", "_", basename).strip("._-")[:120] or "document"


class BoundedFile(BytesIO):
    def write(self, data: bytes) -> int:
        if self.tell() + len(data) > MAX_FILE_BYTES:
            raise ValueError("Desktop documents can be at most 20 MB.")
        return super().write(data)


def _inbox(home: Path) -> Path:
    directory = home.resolve().parent / "desktop-inbox"
    if directory.is_symlink() or directory == home.resolve():
        raise ValueError("The desktop inbox must be a regular directory beside DOM_HOME.")
    return directory


def stage_inbox(home: Path, name: str | None, content: bytes) -> str:
    if len(content) > MAX_FILE_BYTES:
        raise ValueError("Desktop documents can be at most 20 MB.")
    directory = _inbox(home)
    directory.mkdir(mode=0o700, exist_ok=True)
    pending = [path.stat().st_size for path in directory.iterdir() if path.is_file() and not path.name.startswith(".")]
    if len(pending) >= MAX_INBOX_FILES or sum(pending) + len(content) > MAX_INBOX_BYTES:
        raise ValueError("Inbox full")
    filename = safe_filename(name)
    basename, suffix = Path(filename).stem, Path(filename).suffix
    with NamedTemporaryFile(dir=directory, prefix=".incoming-") as temporary:
        temporary.write(content)
        temporary.flush()
        candidate = directory / filename
        number = 2
        while True:
            try:
                candidate.hardlink_to(temporary.name)
            except FileExistsError:
                tail = f"-{number}{suffix}"
                candidate = directory / (basename[:120 - len(tail)] + tail)
                number += 1
            else:
                return candidate.name


def bind_inbox(home: Path, task_id: int) -> None:
    """Hand every document staged so far to this task. Documents staged later belong to the next one."""
    directory = _inbox(home)
    if not directory.is_dir():
        return
    pending = [path for path in directory.iterdir() if path.is_file() and not path.is_symlink() and not path.name.startswith(".")]
    if not pending:
        return
    bound = directory / f"task-{task_id}"
    bound.mkdir(mode=0o700)
    for path in pending:
        path.rename(bound / path.name)


def discard_bound(home: Path, task_id: int) -> None:
    try:
        shutil.rmtree(_inbox(home) / f"task-{task_id}", ignore_errors=True)
    except ValueError:
        pass


def drop_stale(home: Path, keep: set[int]) -> None:
    """Remove documents bound to tasks that will never run, e.g. after a crash."""
    try:
        directory = _inbox(home)
        kept = {f"task-{task_id}" for task_id in keep}
        stale = [path for path in directory.glob("task-*") if path.name not in kept] if directory.is_dir() else []
    except (OSError, ValueError):
        return
    for path in stale:
        shutil.rmtree(path, ignore_errors=True)


@contextmanager
def _task_folder(home: Path, task_id: int) -> Iterator[int]:
    """Open both directories without following replacements. FDs stay in one worker."""
    flags = os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW
    inbox = os.open(_inbox(home), flags)
    try:
        folder = os.open(f"task-{task_id}", flags, dir_fd=inbox)
        try:
            yield folder
        finally:
            os.close(folder)
    finally:
        os.close(inbox)


def _attachments(home: Path, task_id: int) -> list[tuple[str, os.stat_result]]:
    entries = []
    if not (_inbox(home) / f"task-{task_id}").is_dir():
        return []
    with _task_folder(home, task_id) as folder:
        for name in sorted(os.listdir(folder)):
            if safe_filename(name) != name:
                continue
            info = os.stat(name, dir_fd=folder, follow_symlinks=False)
            if stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                entries.append((name, info))
    return entries


def _read_attachment(home: Path, task_id: int, name: str, expected: os.stat_result) -> bytes:
    def verify(info: os.stat_result) -> None:
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not os.path.samestat(info, expected)
                or info.st_size != expected.st_size or info.st_mtime_ns != expected.st_mtime_ns):
            raise ValueError("attachment changed")

    with _task_folder(home, task_id) as folder:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
        with os.fdopen(fd, "rb") as staged:
            verify(os.fstat(fd))
            data = staged.read(MAX_FILE_BYTES + 1)
            verify(os.fstat(fd))
    if len(data) > MAX_FILE_BYTES or len(data) != expected.st_size:
        raise ValueError("invalid attachment size")
    return data


async def upload_inbox(
    home: Path, client: SandboxClient, task_id: int, task_ref: str, *, allowed: Callable[[], Awaitable[bool]] | None = None,
) -> list[str]:
    """Upload one bound document at a time, dropping the local copies even on failure."""
    uploaded = []
    try:
        for name, info in await asyncio.to_thread(_attachments, home, task_id):
            data = await asyncio.to_thread(_read_attachment, home, task_id, name, info)
            if allowed is not None and not await allowed():
                raise SandboxError("upload permission changed")
            result = await client.upload_file(f"{inbox_dir(task_ref)}/{name}", data)
            del data  # never hold the preceding document while reading the next one
            if not isinstance(result, dict) or result.get("success") is not True:
                raise SandboxError("sandbox did not confirm the file upload")
            uploaded.append(name)
    except Exception:
        raise SandboxError("the attached documents could not be uploaded and were dropped") from None
    finally:
        await asyncio.to_thread(discard_bound, home, task_id)
    return uploaded


class EmptyExport(SandboxError):
    """The file API answered, but a requested export had no content."""


class InvalidExport(SandboxError):
    """The downloaded bytes are insufficient evidence. Never echo a page or a data row."""


def _verify_table(data: bytes, delimiter: str, populated: bool) -> None:
    """Check the downloaded table once, including the last record. No site interaction."""
    encoding = "utf-16" if data.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
    try:
        _read_table(data, delimiter, populated, encoding)
    except UnicodeDecodeError as exc:
        # A cut-off multibyte character is evidence of truncation. Some
        # spreadsheet exports use Windows Western text instead of UTF-8.
        if encoding != "utf-8-sig" or exc.reason == "unexpected end of data":
            raise InvalidExport from None
        try:
            _read_table(data, delimiter, populated, "cp1252")
        except UnicodeDecodeError:
            raise InvalidExport from None


def _read_table(data: bytes, delimiter: str, populated: bool, encoding: str) -> None:
    with TextIOWrapper(BytesIO(data), encoding=encoding, newline="") as stream:
        # Bound a single record before csv.reader allocates a list of cells. Quoted fields can span lines.
        remaining = 0

        def lines():
            nonlocal remaining
            while line := stream.readline(remaining + 1):
                remaining -= len(line)
                if remaining < 0 or "\x00" in line:
                    raise InvalidExport
                yield line

        # Recognise a regional CSV separator from the header alone. Decimal
        # commas in the data must not change the delimiter.
        header = stream.readline(256 * 1024 + 1)
        if re.match(r"(?i)^account:\s+[^,;\t]+$", header.strip()):
            header_start = stream.tell()
            header = stream.readline(256 * 1024 + 1)
            stream.seek(header_start)
        else:
            stream.seek(0)
        if delimiter == "," and ";" in header and "," not in header:
            delimiter = ";"
        rows = csv.reader(lines(), delimiter=delimiter, strict=True)
        width = None
        has_data = footer = False
        try:
            while True:
                remaining = 256 * 1024
                row = next(rows, None)
                if row is None:
                    break
                if not row:
                    continue
                if footer:
                    raise InvalidExport
                if width is None:
                    first = row[0].lstrip()
                    if (not any(cell.strip() for cell in row) or first.startswith(("<", "{"))
                            or first.startswith("[") and not re.fullmatch(r"\[[A-Za-z_]\w*\]", first)):
                        raise InvalidExport
                    # Plain login errors and a table using the wrong separator can parse as one column.
                    if len(row) == 1 and (
                        ("\t" if delimiter != "\t" else ",") in first
                        or re.match(r"(?:please\s+)?(?:sign in|log in|access denied|unauthorized|error(?! code$)|forbidden)\b", first, re.I)
                    ):
                        raise InvalidExport
                    width = len(row)
                elif len(row) != width:
                    # Some reports end with a short summary, never a data row.
                    if not (has_data and 1 < len(row) < width and row[0].strip().casefold() == "total"):
                        raise InvalidExport
                    footer = True
                elif any(cell.strip() for cell in row):
                    has_data = True
        except csv.Error:
            raise InvalidExport from None
        if width is None or (populated and not has_data):
            raise InvalidExport


async def download_results(
    client: SandboxClient, paths: list[str], *, requires_content: Callable[[str], DownloadCheck | bool] | None = None,
) -> list[SendFile]:
    if len(paths) > MAX_RESULT_FILES:
        raise ValueError("finish can send at most 5 files")
    if any(not isinstance(path, str) or not PurePosixPath(path).name for path in paths):
        raise ValueError("result files must be sandbox paths")
    result = []
    for path in paths:
        data = await client.download_file(path, max_bytes=MAX_FILE_BYTES)
        check = requires_content(path) if requires_content else False
        if check and not data:
            raise EmptyExport
        suffix = PurePosixPath(path).suffix.lower()
        if check and suffix in {".csv", ".tsv"}:
            delimiter = "," if suffix == ".csv" else "\t"
            await asyncio.to_thread(_verify_table, data, delimiter, check == DownloadCheck.POPULATED)
        result.append(SendFile(safe_filename(path), data))
    return result
