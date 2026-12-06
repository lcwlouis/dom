"""The reader's own files on the Mac: its config, the allowlist and the key that hides chat addresses.

Other software running as the same user can write these, so they are read without following links, size-capped
and validated strictly. Anything unreadable or unexpected means "off" or "no chats", never a guess. The Swift reader
reads the same files by the same rules (mac/whatsapp-reader/Sources/WhatsAppReader/Settings.swift).
"""

from __future__ import annotations

import json
import os
import secrets
import stat
import tempfile
import tomllib
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from dom.whatsapp.paths import Paths

DEFAULT_WINDOW_DAYS = 14
MAX_WINDOW_DAYS = 90
MAX_CHATS = 100
MAX_LABEL = 40
LEVELS = ("full", "activity")
KINDS = ("direct", "group")
MAX_FILE = 256 * 1024
CONFIG_TEMPLATE = """# Dom's read-only WhatsApp reader. Nothing is opened while enabled is false.
enabled = false
# How many days of messages to look at, counted from each message's time.
window_days = 14
"""


class SettingsError(Exception):
    """A reader file that cannot be trusted as written. Messages name the file, never its content."""


@dataclass(frozen=True)
class Config:
    enabled: bool = False
    window_days: int = DEFAULT_WINDOW_DAYS


@dataclass(frozen=True)
class AllowedChat:
    id: str  # the chat key: a keyed hash of the chat's WhatsApp address
    label: str  # the owner's own name for it
    kind: str
    level: str = "full"


def ensure_dir(path: Path) -> None:
    """Make `path` a real folder of ours with mode 0700."""
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise SettingsError(f"{path.name} is not a folder of yours")
    if stat.S_IMODE(info.st_mode) != 0o700:
        path.chmod(0o700)


def read_private(path: Path, limit: int = MAX_FILE) -> bytes | None:
    """The bytes of a regular file of ours, or None when there is none."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError as error:
        raise SettingsError(f"{path.name} cannot be opened") from error
    with os.fdopen(descriptor, "rb") as file:
        info = os.fstat(file.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_size > limit:
            raise SettingsError(f"{path.name} is not a plain file of yours within {limit} bytes")
        return file.read(limit)


def write_private(path: Path, data: bytes) -> None:
    """Replace `path` atomically with a 0600 file. A link at `path` is replaced, never written through."""
    descriptor, temporary = tempfile.mkstemp(prefix=".new-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as file:
            file.write(data)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def load_config(paths: Paths) -> Config:
    data = read_private(paths.config)
    if data is None:
        return Config()
    try:
        table = tomllib.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        raise SettingsError("config.toml is not valid TOML") from error
    enabled = table.pop("enabled", False)
    days = table.pop("window_days", DEFAULT_WINDOW_DAYS)
    if table or type(enabled) is not bool or type(days) is not int or not 1 <= days <= MAX_WINDOW_DAYS:
        raise SettingsError(f"config.toml takes enabled (true or false) and window_days (1 to {MAX_WINDOW_DAYS})")
    return Config(enabled, days)


def printable(value: object, limit: int) -> str:
    """One line without control, format or unassigned characters (which could redraw a terminal or hide text)."""
    if not isinstance(value, str):
        return ""
    kept = "".join(" " if c.isspace() else c for c in value if c.isspace() or unicodedata.category(c)[0] != "C")
    return " ".join(kept.split())[:limit]


def valid_label(label: object) -> bool:
    return isinstance(label, str) and bool(label) and printable(label, MAX_LABEL) == label


def valid_id(value: object) -> bool:
    return isinstance(value, str) and len(value) == 24 and all(c in "0123456789abcdef" for c in value)


def load_allowlist(paths: Paths) -> tuple[AllowedChat, ...]:
    data = read_private(paths.allowlist)
    if data is None:
        return ()
    try:
        table = json.loads(data)
        chats = tuple(AllowedChat(**entry) for entry in table["chats"])
        ok = (
            table["v"] == 1 and len(chats) <= MAX_CHATS
            and all(valid_id(c.id) and valid_label(c.label) and c.kind in KINDS and c.level in LEVELS for c in chats)
            and len({c.id for c in chats}) == len(chats)
            and len({c.label.casefold() for c in chats}) == len(chats)
        )
    except (ValueError, KeyError, TypeError) as error:
        raise SettingsError("allowlist.json is damaged") from error
    if not ok:
        raise SettingsError("allowlist.json is damaged")
    return chats


def save_allowlist(paths: Paths, chats: tuple[AllowedChat, ...]) -> None:
    ensure_dir(paths.support)
    body = {"v": 1, "chats": [vars(chat) for chat in chats]}
    write_private(paths.allowlist, json.dumps(body, ensure_ascii=False, indent=1).encode())


def load_key(paths: Paths) -> bytes:
    """The Mac-only secret behind chat ids. `dom-wa setup` makes it; the reader only reads it."""
    data = read_private(paths.key)
    if data is None:
        ensure_dir(paths.support)
        data = secrets.token_hex(32).encode()
        write_private(paths.key, data)
    try:
        key = bytes.fromhex(data.decode("ascii").strip())
    except (UnicodeDecodeError, ValueError) as error:
        raise SettingsError("the key file is damaged") from error
    if len(key) != 32:
        raise SettingsError("the key file is damaged")
    return key
