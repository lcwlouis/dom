"""Turn rows of the cloned database into the records Dom would receive: allowed chats only, media as references.

Every string here was typed by someone else. It is data: nothing is interpreted, followed or fetched. Addresses
and phone numbers stay on the Mac; they leave only as keyed hashes.
"""

from __future__ import annotations

import hashlib
import hmac
import sqlite3
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone

from dom.whatsapp import protocol
from dom.whatsapp.redact import redact
from dom.whatsapp.schema import APPLE_EPOCH, NOT_MESSAGES, TYPES, chat_kind, columns
from dom.whatsapp.settings import AllowedChat, printable

MAX_NAME = 60
CAPTIONED = frozenset({"image", "video", "voice", "document", "poll"})
TIMED = frozenset({"video", "voice"})
WITH_TEXT = frozenset({"text", "link"})


def keyed(key: bytes, *parts: str, length: int = 32) -> str:
    return hmac.new(key, "\0".join(parts).encode("utf-8", "surrogatepass"), hashlib.sha256).hexdigest()[:length]


def chat_id(key: bytes, jid: str) -> str:
    return keyed(key, "chat", jid, length=24)


def iso(apple_seconds: object) -> str:
    if not isinstance(apple_seconds, (int, float)):
        return ""
    try:
        moment = datetime.fromtimestamp(apple_seconds + APPLE_EPOCH, timezone.utc)
    except (OverflowError, OSError, ValueError):
        return ""
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def sender_name(value: object) -> str:
    """A saved or push name that is safe to pass on. A phone number or address is not a name."""
    name = printable(value, MAX_NAME)
    return "" if "@" in name or sum(c.isdigit() for c in name) >= 5 else name


@dataclass(frozen=True)
class Session:
    pk: int
    jid: str
    kind: str
    name: str
    last: object


def sessions(connection: sqlite3.Connection, key: bytes) -> dict[str, list[Session]]:
    """Every session by chat id. One that is not a direct chat or group has an empty kind."""
    found: dict[str, list[Session]] = {}
    for pk, jid, session_type, name, last in connection.execute(
        "SELECT Z_PK, ZCONTACTJID, ZSESSIONTYPE, ZPARTNERNAME, ZLASTMESSAGEDATE FROM ZWACHATSESSION"
    ):
        kind = chat_kind(session_type, jid)
        if isinstance(jid, str):
            # A refused session is still indexed, so an allowed chat whose kind changed is noticed.
            found.setdefault(chat_id(key, jid), []).append(Session(pk, jid, kind or "", printable(name, MAX_NAME), last))
    return found


def member_count(connection: sqlite3.Connection, session: int) -> int:
    return connection.execute(
        "SELECT COUNT(DISTINCT ZMEMBERJID) FROM ZWAGROUPMEMBER WHERE ZCHATSESSION = ?", (session,),
    ).fetchone()[0]


def listing(connection: sqlite3.Connection, key: bytes) -> list[dict]:
    """The chats that can be allowed: names, kind and last activity. No messages are read."""
    chats = []
    for identity, matches in sessions(connection, key).items():
        if len(matches) != 1 or not matches[0].kind:
            continue
        session = matches[0]
        chats.append({
            "id": identity, "name": session.name, "kind": session.kind, "last": iso(session.last),
            "members": member_count(connection, session.pk) if session.kind == "group" else None,
        })
    return sorted(chats, key=lambda chat: (chat["last"], chat["id"]), reverse=True)


def _varint(data: bytes, at: int) -> tuple[int, int]:
    value = 0
    for shift in range(0, 64, 7):
        byte = data[at]
        at += 1
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return value, at
    raise ValueError("varint too long")


def quoted_stanza(metadata: object) -> str:
    """The quoted message's id: protobuf field 5 of a media item's metadata. Empty when it cannot be read."""
    if not isinstance(metadata, bytes) or len(metadata) > 65_536:
        return ""
    at = 0
    try:
        while at < len(metadata):
            tag, at = _varint(metadata, at)
            number, wire = tag >> 3, tag & 7
            if wire == 0:
                _, at = _varint(metadata, at)
            elif wire == 2:
                length, at = _varint(metadata, at)
                if at + length > len(metadata):
                    return ""
                if number == 5:
                    return metadata[at:at + length].decode("ascii") if length <= 128 else ""
                at += length
            elif wire in (1, 5):
                at += 8 if wire == 1 else 4
            else:
                return ""
    except (IndexError, ValueError):
        return ""
    return ""


@dataclass
class Extracted:
    records: list[dict] = field(default_factory=list)
    skipped_types: int = 0
    redactions: int = 0


class _Names:
    """Sender names for one chat. Someone with no usable name is "member N", with N kept across runs."""

    def __init__(self, connection: sqlite3.Connection, numbers: dict[str, int]) -> None:
        self.connection, self.numbers = connection, numbers
        self.saved = "ZCONTACTNAME" in columns(connection, "ZWAGROUPMEMBER")

    def of(self, sender_key: str, session: Session, member: int | None, jid: str) -> str:
        name = ""
        if session.kind == "direct":
            name = sender_name(session.name)
        elif jid:
            if self.saved:
                row = self.connection.execute(
                    "SELECT ZCONTACTNAME FROM ZWAGROUPMEMBER WHERE Z_PK = ?", (member,)).fetchone()
                name = sender_name(row[0]) if row else ""
            if not name:
                row = self.connection.execute(
                    "SELECT ZPUSHNAME FROM ZWAPROFILEPUSHNAME WHERE ZJID = ? LIMIT 1", (jid,)).fetchone()
                name = sender_name(row[0]) if row else ""
        if name:
            return name
        number = self.numbers.setdefault(sender_key, max(self.numbers.values(), default=0) + 1)
        return f"member {number}"


def messages(
    connection: sqlite3.Connection, key: bytes, chat: AllowedChat, session: Session, window_start: float,
    numbers: dict[str, int],
) -> Extracted:
    """The records of one allowed chat inside the window. `numbers` is updated with any new "member N"."""
    result = Extracted()
    rows = connection.execute(
        "SELECT m.Z_PK, m.ZISFROMME, m.ZMESSAGEDATE, m.ZTEXT, m.ZMESSAGETYPE, m.ZSTANZAID, m.ZGROUPMEMBER, "
        "g.ZMEMBERJID, i.ZTITLE, i.ZMOVIEDURATION, i.ZMETADATA FROM ZWAMESSAGE m "
        "LEFT JOIN ZWAGROUPMEMBER g ON g.Z_PK = m.ZGROUPMEMBER AND g.ZCHATSESSION = m.ZCHATSESSION "
        "LEFT JOIN ZWAMEDIAITEM i ON i.Z_PK = m.ZMEDIAITEM "
        "WHERE m.ZCHATSESSION = ? AND m.ZMESSAGEDATE >= ? ORDER BY m.ZMESSAGEDATE, m.Z_PK",
        (session.pk, window_start - APPLE_EPOCH),
    ).fetchall()
    wanted = []
    for row in rows:
        _, from_me, date, _, message_type, stanza, _, member_jid = row[:8]
        if message_type not in TYPES:
            result.skipped_types += message_type not in NOT_MESSAGES
            continue
        if from_me not in (0, 1) or not iso(date):
            continue
        sender = "" if from_me else (session.jid if session.kind == "direct" else member_jid or "")
        base = (stanza or "", str(from_me), sender)
        wanted.append((row, sender, base))
    collisions = Counter(base for _, _, base in wanted)
    names = _Names(connection, numbers)
    keys: dict[str, dict] = {}  # a true duplicate row replaces the earlier one
    stanzas: dict[str, set[str]] = {}
    quotes: dict[str, str] = {}
    for row, sender, base in wanted:
        _, from_me, date, text, message_type, stanza, member, _, title, duration, metadata = row
        kind = TYPES[message_type]
        # The time joins the key only when the stanza id cannot tell two messages apart.
        extra = (repr(float(date)),) if collisions[base] > 1 or not stanza else ()
        message_key = keyed(key, "message", session.jid, *base, *extra)
        sender_key = keyed(key, "sender", session.jid, sender, length=24) if sender else ""
        name = "" if from_me else (names.of(sender_key, session, member, sender) if sender else "unknown")
        record = {
            "chat_key": chat.id, "msg_key": message_key, "at": iso(date), "from_me": bool(from_me),
            "sender_key": sender_key, "sender": name, "kind": kind, "text": "",
        }
        if chat.level == "full":
            if kind in WITH_TEXT and isinstance(text, str):
                record["text"], count = redact(text[:protocol.MAX_TEXT * 2])
                record["text"] = record["text"][:protocol.MAX_TEXT]
                result.redactions += count
            media = {}
            if kind in CAPTIONED and isinstance(title, str) and title and not title.startswith(("/", "Media/", "file:")):
                caption, count = redact(title[:protocol.MAX_TEXT * 2])
                media["caption"] = caption[:protocol.MAX_TEXT]
                result.redactions += count
            if kind in TIMED and isinstance(duration, (int, float)) and 0 < duration < 86_400:
                media["duration"] = int(duration)
            if media:
                record["media"] = media
            if quoted := quoted_stanza(metadata):
                quotes[message_key] = quoted
        keys[message_key] = record
        if stanza:
            stanzas.setdefault(stanza, set()).add(message_key)
    for message_key, quoted in quotes.items():
        targets = stanzas.get(quoted, set()) - {message_key}
        if len(targets) == 1:
            keys[message_key]["reply_to"] = next(iter(targets))
    result.records = list(keys.values())
    return result
