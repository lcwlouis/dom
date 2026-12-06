"""A synthetic WhatsApp Mac database: made-up people, addresses without digits, written fresh for these tests."""

import shutil
import sqlite3
import time
from pathlib import Path

from dom.whatsapp.paths import Paths
from dom.whatsapp.schema import APPLE_EPOCH
from dom.whatsapp.settings import AllowedChat, load_key, save_allowlist, write_private, ensure_dir
from dom.whatsapp.extract import chat_id

DIRECT, GROUP, LID = "@s.whatsapp.net", "@g.us", "@lid"
SCHEMA = """
CREATE TABLE ZWACHATSESSION (Z_PK INTEGER PRIMARY KEY, ZCONTACTJID VARCHAR, ZPARTNERNAME VARCHAR,
    ZSESSIONTYPE INTEGER, ZLASTMESSAGEDATE TIMESTAMP);
CREATE TABLE ZWAMESSAGE (Z_PK INTEGER PRIMARY KEY, ZCHATSESSION INTEGER, ZISFROMME INTEGER, ZMESSAGEDATE TIMESTAMP,
    ZTEXT VARCHAR, ZMESSAGETYPE INTEGER, ZSTANZAID VARCHAR, ZFROMJID VARCHAR, ZGROUPMEMBER INTEGER, ZMEDIAITEM INTEGER);
CREATE TABLE ZWAMEDIAITEM (Z_PK INTEGER PRIMARY KEY, ZTITLE VARCHAR, ZMOVIEDURATION INTEGER, ZMETADATA BLOB,
    ZMEDIALOCALPATH VARCHAR, ZMEDIAURL VARCHAR, ZLATITUDE FLOAT);
CREATE TABLE ZWAGROUPMEMBER (Z_PK INTEGER PRIMARY KEY, ZCHATSESSION INTEGER, ZMEMBERJID VARCHAR, ZCONTACTNAME VARCHAR);
CREATE TABLE ZWAPROFILEPUSHNAME (Z_PK INTEGER PRIMARY KEY, ZJID VARCHAR, ZPUSHNAME VARCHAR);
CREATE TABLE Z_METADATA (Z_VERSION INTEGER PRIMARY KEY, Z_UUID VARCHAR(255), Z_PLIST BLOB);
INSERT INTO Z_METADATA (Z_VERSION, Z_UUID) VALUES (1, 'store-one');
"""


def apple(ago_seconds: float = 0) -> float:
    return time.time() - APPLE_EPOCH - ago_seconds


class FakeWhatsApp:
    """A database with its writer connection held open, as the running app holds it, so there is a live log."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.db = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA wal_autocheckpoint=0")
        self.db.executescript(SCHEMA)
        self.stanza = 0

    def run(self, sql: str, *values) -> int:
        return self.db.execute(sql, values).lastrowid

    def chat(self, jid: str, session_type: int, name: str) -> int:
        return self.run("INSERT INTO ZWACHATSESSION (ZCONTACTJID, ZPARTNERNAME, ZSESSIONTYPE, ZLASTMESSAGEDATE) "
                        "VALUES (?, ?, ?, ?)", jid, name, session_type, apple())

    def member(self, chat: int, jid: str, saved: str | None = None, push: str | None = None) -> int:
        if push is not None:
            self.run("INSERT INTO ZWAPROFILEPUSHNAME (ZJID, ZPUSHNAME) VALUES (?, ?)", jid, push)
        return self.run("INSERT INTO ZWAGROUPMEMBER (ZCHATSESSION, ZMEMBERJID, ZCONTACTNAME) VALUES (?, ?, ?)",
                        chat, jid, saved)

    def media(self, title: str | None = None, duration: int | None = None, metadata: bytes | None = None) -> int:
        return self.run(
            "INSERT INTO ZWAMEDIAITEM (ZTITLE, ZMOVIEDURATION, ZMETADATA, ZMEDIALOCALPATH, ZMEDIAURL, ZLATITUDE) "
            "VALUES (?, ?, ?, 'Media/canary-local-path', 'https://media.example.com/canary-media-url', 48.5)",
            title, duration, metadata)

    def message(self, chat: int, text: str | None = "hello", *, kind: int = 0, from_me: int = 0, ago: float = 60,
                stanza: str | None = None, member: int | None = None, media: int | None = None) -> int:
        self.stanza += 1
        return self.run(
            "INSERT INTO ZWAMESSAGE (ZCHATSESSION, ZISFROMME, ZMESSAGEDATE, ZTEXT, ZMESSAGETYPE, ZSTANZAID, "
            "ZGROUPMEMBER, ZMEDIAITEM) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            chat, from_me, apple(ago), text, kind, f"stanza-{self.stanza}" if stanza is None else stanza, member, media)

    def close(self) -> None:
        self.db.close()


def copy(source: Path, target: Path) -> None:
    """Stands in for APFS clonefile, so the same tests run on Linux."""
    shutil.copyfile(source, target)


def reader_paths(root: Path, enabled: bool = True) -> Paths:
    paths = Paths(root / "container" / "ChatStorage.sqlite", root / "support", root / "clones")
    ensure_dir(paths.support)
    write_private(paths.config, f"enabled = {'true' if enabled else 'false'}\n".encode())
    return paths


def allow(paths: Paths, *chats: tuple[str, str, str] | tuple[str, str, str, str]) -> list[AllowedChat]:
    """Allow `(jid, label, kind[, level])` chats."""
    key = load_key(paths)
    allowed = [AllowedChat(chat_id(key, c[0]), c[1], c[2], c[3] if len(c) > 3 else "full") for c in chats]
    save_allowlist(paths, tuple(allowed))
    return allowed
