"""The reader's fixed locations. They are compiled in: no argument or environment variable can point it elsewhere."""

from __future__ import annotations

import ctypes
import os
import pwd
import sys
from dataclasses import dataclass
from pathlib import Path

CONTAINER = "Library/Group Containers/group.net.whatsapp.WhatsApp.shared"
DATABASE = "ChatStorage.sqlite"
SUPPORT = "Library/Application Support/DomWhatsApp"
AGENT_LABEL = "io.github.lcwlouis.dom.whatsapp-reader"
BUNDLE_NAME = "DomWhatsAppReader"
_CS_DARWIN_USER_TEMP_DIR = 65537  # <unistd.h>


def user_home() -> Path:
    """The home folder from the password database, which `HOME` cannot override."""
    return Path(pwd.getpwuid(os.getuid()).pw_dir)


def user_temp() -> Path:
    """macOS's per-user temporary folder, asked of the system rather than of `TMPDIR`."""
    if sys.platform != "darwin":
        raise OSError("The WhatsApp reader runs on macOS only.")
    libc = ctypes.CDLL(None, use_errno=True)
    libc.confstr.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_size_t]
    libc.confstr.restype = ctypes.c_size_t
    buffer = ctypes.create_string_buffer(4096)
    length = libc.confstr(_CS_DARWIN_USER_TEMP_DIR, buffer, len(buffer))
    if not 0 < length <= len(buffer):
        raise OSError("macOS gave no per-user temporary folder.")
    return Path(os.fsdecode(buffer.value))


@dataclass(frozen=True)
class Paths:
    database: Path
    support: Path
    clones: Path

    @classmethod
    def for_user(cls) -> Paths:
        home = user_home()
        return cls(home / CONTAINER / DATABASE, home / SUPPORT, user_temp() / "dom-wa-clones")

    @property
    def config(self) -> Path:
        return self.support / "config.toml"

    @property
    def allowlist(self) -> Path:
        return self.support / "allowlist.json"

    @property
    def key(self) -> Path:
        return self.support / "key"

    @property
    def request(self) -> Path:
        return self.support / "request.json"

    @property
    def answer(self) -> Path:
        return self.support / "answer.json"

    @property
    def lock(self) -> Path:
        return self.support / "reader.lock"
