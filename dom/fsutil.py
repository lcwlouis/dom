"""Small file helpers shared across Dom."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path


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
