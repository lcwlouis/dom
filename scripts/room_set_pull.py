"""Pull a room-style test set from a Dom host onto this Mac (room style §2.1). Prints counts only.

    uv run python scripts/room_set_pull.py --ssh "ssh <options> <host>" --remote "cd ~/dom && app/.venv/bin/python"

It feeds scripts/room_set_export.py to the host's Python over ssh (nothing is copied to or written on the host) and
writes what comes back to `<root>/<date>/raw.jsonl` (0600, in a 0700 folder) with a `manifest.json` beside it. The
root defaults to ~/.local/share/dom-room-style. It refuses a root inside a git work tree, inside iCloud Drive, or
readable by anyone else; it excludes the root from Time Machine; and it deletes sets older than 30 days first."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shlex
import shutil
import stat
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

DEFAULT_ROOT = Path("~/.local/share/dom-room-style")
EXPORT = Path(__file__).resolve().with_name("room_set_export.py")
KEEP = timedelta(days=30)
ICLOUD_PARTS = ("Mobile Documents", "CloudDocs", "iCloud Drive", "CloudStorage")
# Folders iCloud's "Desktop & Documents" sync can carry off, under the home.
SYNCED_HOME_FOLDERS = ("Desktop", "Documents")
SET_NAME = "%Y-%m-%dT%H%M%SZ"  # a set's folder name: when it was pulled, in UTC


class UnsafeTarget(ValueError):
    pass


def check_target(root: Path) -> None:
    """Refuse a place the set could leak from: a git work tree, iCloud Drive, or a folder others can read."""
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
    root = root.expanduser().resolve()
    check_target(root)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(root, 0o700)
    return root


def exclude_from_backups(root: Path) -> None:
    """Keep the set out of Time Machine (owner decision 1). Only on macOS, and only once."""
    if sys.platform != "darwin" or not shutil.which("tmutil"):
        return
    check = subprocess.run(["tmutil", "isexcluded", str(root)], capture_output=True, text=True)
    if "[Excluded]" not in check.stdout:
        subprocess.run(["tmutil", "addexclusion", str(root)], check=True, capture_output=True)


def expire(root: Path, now: datetime) -> int:
    """Delete every set pulled more than KEEP ago; returns how many. Only folders this script made are touched: a
    dated name (SET_NAME) holding a raw.jsonl or a manifest.json. Anything else in the root is left alone."""
    gone = 0
    for folder in root.iterdir():
        try:
            at = datetime.strptime(folder.name, SET_NAME).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        if not folder.is_dir() or folder.is_symlink():
            continue
        if not ((folder / "raw.jsonl").is_file() or (folder / "manifest.json").is_file()):
            continue
        if now - at > KEEP:
            shutil.rmtree(folder)
            gone += 1
    return gone


def write_private(path: Path, data: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as out:
        out.write(data)


def save(root: Path, raw: bytes, now: datetime) -> tuple[Path, dict]:
    """Write a pulled set into a new dated folder; returns the folder and its manifest (counts only)."""
    lines = raw.decode("utf-8").splitlines()
    header = json.loads(lines[0])
    rows = [json.loads(line) for line in lines[1:] if line.strip()]
    folder = root / now.strftime(SET_NAME)
    folder.mkdir(mode=0o700)
    write_private(folder / "raw.jsonl", raw)
    groups: dict[str, dict[str, int]] = {}
    for row in rows:
        counts = groups.setdefault(row["group"], {"rows": 0, "human": 0, "dom": 0})
        counts["rows"] += 1
        counts[row["role"]] += 1
    manifest = {
        "schema": header.get("schema"), "exported_at": header.get("exported_at"), "pulled_at": now.isoformat(),
        "days": header.get("days"), "rows": len(rows), "groups": len(groups), "per_group": groups,
        "sha256": hashlib.sha256(raw).hexdigest(),
    }
    write_private(folder / "manifest.json", json.dumps(manifest, indent=2).encode())
    return folder, manifest


def pull(ssh: list[str], remote: str, home: str, days: float, extra: list[str]) -> bytes:
    command = f"{remote} - --home {shlex.quote(home)} --days {days:g} {' '.join(map(shlex.quote, extra))}".strip()
    with EXPORT.open("rb") as script:
        done = subprocess.run([*ssh, command], stdin=script, capture_output=True, timeout=300)
    if done.returncode != 0:
        raise RuntimeError(f"the export failed on the host (exit {done.returncode})")
    return done.stdout


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--ssh", required=True, help="the ssh command to reach the host, quoted as one argument")
    parser.add_argument("--remote", default="python3", help="the command that runs Python on the host")
    parser.add_argument("--home", default="~/dom/home", help="Dom's home on the host")
    parser.add_argument("--days", type=float, default=30)
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    parser.add_argument("--exclude", action="append", default=[], help="a chat id never to pull (repeatable)")
    parser.add_argument("--bot-username", default="")
    args = parser.parse_args(argv)
    now = datetime.now(timezone.utc)
    try:
        root = prepare(args.root)
    except UnsafeTarget as exc:
        print(f"refused: {exc}")
        return 1
    exclude_from_backups(root)
    expired = expire(root, now)
    extra = [x for chat in args.exclude for x in ("--exclude", chat)]
    if args.bot_username:
        extra += ["--bot-username", args.bot_username]
    try:
        raw = pull(shlex.split(args.ssh), args.remote, args.home, args.days, extra)
    except (RuntimeError, subprocess.TimeoutExpired) as exc:
        print(f"pull failed: {exc}")
        return 1
    folder, manifest = save(root, raw, now)
    print(f"set {folder.name}: {manifest['rows']} rows in {manifest['groups']} groups; {expired} old set(s) deleted")
    for group, counts in manifest["per_group"].items():
        print(f"  {group}: {counts['human']} human, {counts['dom']} Dom")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
