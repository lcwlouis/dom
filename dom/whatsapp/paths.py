"""The reader's fixed locations. The Swift reader has the same ones compiled in."""

from __future__ import annotations

import os
import pwd
from dataclasses import dataclass
from pathlib import Path

SUPPORT = "Library/Application Support/DomWhatsApp"
AGENT_LABEL = "io.github.lcwlouis.dom.whatsapp-reader"
BUNDLE_NAME = "DomWhatsAppReader"


def user_home() -> Path:
    """The home folder from the password database, which `HOME` cannot override."""
    return Path(pwd.getpwuid(os.getuid()).pw_dir)


@dataclass(frozen=True)
class Paths:
    support: Path

    @classmethod
    def for_user(cls) -> Paths:
        return cls(user_home() / SUPPORT)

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
