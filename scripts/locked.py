"""Run a command while holding a shared lock, so builders working side by side run one test suite at a time.

    uv run python scripts/locked.py [--lock PATH] -- uv run pytest tests/test_x.py -n 4

The lock is an fcntl lock on ~/.cache/dom-bench-tests.lock (created 0600); it is released when the command ends,
or when this process dies. Exits with the command's exit code."""

from __future__ import annotations

import fcntl
import os
import subprocess
import sys
from pathlib import Path

DEFAULT_LOCK = Path("~/.cache/dom-bench-tests.lock")
USAGE = "usage: locked.py [--lock PATH] -- CMD ..."


def main(argv: list[str]) -> int:
    lock = DEFAULT_LOCK
    if argv[:1] == ["--lock"] and len(argv) > 1:
        lock, argv = Path(argv[1]), argv[2:]
    if argv[:1] != ["--"] or len(argv) < 2:
        print(USAGE, file=sys.stderr)
        return 2
    lock = lock.expanduser()
    lock.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        return subprocess.run(argv[1:]).returncode
    finally:
        os.close(fd)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
