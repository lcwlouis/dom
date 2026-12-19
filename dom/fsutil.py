"""Small file helpers shared across Dom."""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

ICLOUD_PARTS = ("Mobile Documents", "CloudDocs", "iCloud Drive", "CloudStorage")
# Folders iCloud's "Desktop & Documents" sync can carry off, under the home.
SYNCED_HOME_FOLDERS = ("Desktop", "Documents")


def write_atomic(path: str | Path, data: bytes | str, *, mode: int = 0o600) -> None:
    """Replace `path` with `data` so a reader sees the old file or the new one, never half of one.

    The data goes to a hidden file in the same folder, which has `mode` (whatever the umask) before anything is written
    to it, and is synced to disk before it is moved over `path`. The result always has `mode`, even if the file it
    replaces had another one. The folder must exist. A link at `path` is replaced, never written through. A failure
    leaves `path` as it was and removes the hidden file. A string is written as UTF-8. After a power cut the old file may
    come back (the folder entry is not synced), but never half of the new one.
    """
    path = Path(path)
    payload = data.encode("utf-8") if isinstance(data, str) else data
    descriptor, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name[:100]}.")
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "wb") as file:
            os.fchmod(file.fileno(), mode)
            file.write(payload)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


class UnsafeTarget(ValueError):
    pass


def check_target(root: Path) -> None:
    """Refuse a place private files could leak from: a git work tree, iCloud Drive, or a folder others can read."""
    root = root.expanduser().resolve()
    for place in (root, *root.parents):
        if (place / ".git").exists():
            raise UnsafeTarget(f"{root} is inside a git work tree ({place})")
    text = str(root)
    if any(part in text for part in ICLOUD_PARTS):
        raise UnsafeTarget(f"{root} is inside iCloud Drive or another synced folder")
    home = Path.home().resolve()
    if any(root.is_relative_to(home / folder) for folder in SYNCED_HOME_FOLDERS):
        raise UnsafeTarget(f"{root} is in a folder iCloud can sync (Desktop or Documents)")
    if root.exists() and stat.S_IMODE(root.stat().st_mode) & 0o077:
        raise UnsafeTarget(f"{root} is readable by others: chmod 700 it first")


def prepare(root: Path) -> Path:
    """Check `root` (check_target), then make it a 0700 folder; returns it resolved."""
    root = root.expanduser().resolve()
    check_target(root)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(root, 0o700)
    return root


def private_tree(root: Path, *parts: str) -> Path:
    """Make `root/part1/part2/...`, each level a 0700 folder (an existing level is tightened); returns the last one."""
    folder = root
    for part in parts:
        folder = folder / part
        folder.mkdir(mode=0o700, exist_ok=True)
        os.chmod(folder, 0o700)
    return folder


def exclude_from_backups(root: Path) -> None:
    """Keep `root` out of Time Machine. Only on macOS, and only once."""
    if sys.platform != "darwin" or not shutil.which("tmutil"):
        return
    check = subprocess.run(["tmutil", "isexcluded", str(root)], capture_output=True, text=True)
    if "[Excluded]" not in check.stdout:
        subprocess.run(["tmutil", "addexclusion", str(root)], check=True, capture_output=True)


def write_private(path: Path, data: bytes) -> None:
    """Write a new 0600 file; an existing file at `path` is an error (O_EXCL), never overwritten."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as out:
        out.write(data)


def write_private_json(path: Path, value: object) -> None:
    """write_private, with `value` as indented JSON."""
    write_private(path, json.dumps(value, indent=2).encode())


def replace_private(path: Path, data: bytes) -> None:
    """Replace `path` (or create it) with a 0600 file, atomically: for a file rewritten in place, like a manifest."""
    write_atomic(path, data, mode=0o600)
