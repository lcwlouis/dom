"""A zip of everything Dom remembers, for the owner: SOUL, memory/, private/, skills and presets.

It is a whitelist of folders, so `.env`, `state.db`, backups and transcripts can never be swept in; `dom backup`
is the full copy. It runs in a thread (callers use `asyncio.to_thread`) and stops at a size cap.
"""

from __future__ import annotations

import io
import os
import stat
import zipfile
from datetime import datetime
from pathlib import Path

MAX_EXPORT_BYTES = 20 * 1024 * 1024  # of file content, before compression; Telegram accepts documents up to 50 MB
ROOT_FILES = ("SOUL.md",)
ROOT_FOLDERS = ("memory", "private", "skills", "presets")
SKIPPED_DIRS = ("backups", "_pre_redesign_backup")  # copies, not memory: `dom backup` and the layered-memory move


class ExportTooLarge(Exception):
    pass


def export_name(now: datetime) -> str:
    return f"dom-memory-{now:%Y%m%d-%H%M%S}.zip"


NOTE_SUFFIXES = (".md", ".txt")  # Dom's notes, skills and presets are text files; nothing else is memory


def _skip_file(name: str) -> bool:
    """An allowlist, not a denylist: a renamed database copy or a stray archive is never swept in."""
    lower = name.lower()
    return not lower.endswith(NOTE_SUFFIXES) or lower.startswith(".") or ".bak" in lower


def _files(home: Path) -> list[Path]:
    """Regular text-note files only: no symlinks, secrets, databases, archives or backups, wherever they sit."""
    found = [home / name for name in ROOT_FILES]
    for folder in ROOT_FOLDERS:
        base = home / folder
        if base.is_symlink() or not base.is_dir():
            continue
        for root, dirs, names in os.walk(base, followlinks=False):
            dirs[:] = sorted(d for d in dirs if d.lower() not in SKIPPED_DIRS and not (Path(root) / d).is_symlink())
            found.extend(Path(root) / name for name in sorted(names) if not _skip_file(name))
    return [path for path in found if _regular(path)]


def _regular(path: Path) -> bool:
    try:
        return stat.S_ISREG(path.lstat().st_mode)
    except OSError:
        return False


def build_export(home: Path, max_bytes: int = MAX_EXPORT_BYTES, extra: dict[str, bytes] | None = None) -> bytes:
    """The zip's bytes. Raises ExportTooLarge when the files add up to more than `max_bytes`. `extra`: generated files
    (layered memory's pages and facts.json, `dom.memory.service.export_pages`) added under their own names."""
    home = home.resolve()
    out = io.BytesIO()
    total = 0
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in _files(home):
            try:
                with path.open("rb") as handle:
                    data = handle.read(max_bytes - total + 1)  # never more than the budget left, plus one byte to notice
            except OSError:
                continue  # a live writer may have removed it
            total += len(data)
            if total > max_bytes:
                raise ExportTooLarge(f"Dom's memory is over {max_bytes // (1024 * 1024)} MB; use `dom backup` for a full copy.")
            archive.writestr(path.relative_to(home).as_posix(), data)
        for name, data in sorted((extra or {}).items()):
            total += len(data)
            if total > max_bytes:
                raise ExportTooLarge(f"Dom's memory is over {max_bytes // (1024 * 1024)} MB; use `dom backup` for a full copy.")
            archive.writestr(name, data)
    return out.getvalue()
