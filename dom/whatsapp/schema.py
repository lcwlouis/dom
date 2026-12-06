"""The schema gate. Everything here was learned from public readers, not from WhatsApp, so each run proves it again
before any content is read, and stops when it no longer holds."""

from __future__ import annotations

import sqlite3

APPLE_EPOCH = 978_307_200  # 2001-01-01 UTC, in Unix seconds
EARLIEST = 8 * 365 * 86_400  # about 2009, in Apple seconds: before WhatsApp existed
SAMPLE = 500  # newest rows per chat checked even when they are older than the window
BAD_ROWS = 0.01
UNRESOLVED_MEMBERS = 0.5  # "incoming group rows mostly resolve to a member"

# The kinds Dom understands. Any other type is skipped and counted, never guessed.
TYPES = {
    0: "text", 1: "image", 2: "video", 3: "voice", 4: "contact", 5: "location", 7: "link", 8: "document",
    15: "sticker", 46: "poll",
}
NOT_MESSAGES = frozenset({6, 10, 14, 28, 59})  # group event, system, deleted, disappearing notice, video call

REQUIRED: dict[str, dict[str, str]] = {
    "ZWACHATSESSION": {
        "Z_PK": "int", "ZCONTACTJID": "text", "ZPARTNERNAME": "text", "ZSESSIONTYPE": "int",
        "ZLASTMESSAGEDATE": "number",
    },
    "ZWAMESSAGE": {
        "Z_PK": "int", "ZCHATSESSION": "int", "ZISFROMME": "int", "ZMESSAGEDATE": "number", "ZTEXT": "text",
        "ZMESSAGETYPE": "int", "ZSTANZAID": "text", "ZFROMJID": "text", "ZGROUPMEMBER": "int", "ZMEDIAITEM": "int",
    },
    "ZWAMEDIAITEM": {"Z_PK": "int", "ZTITLE": "text", "ZMOVIEDURATION": "number", "ZMETADATA": "blob"},
    "ZWAGROUPMEMBER": {"Z_PK": "int", "ZCHATSESSION": "int", "ZMEMBERJID": "text"},
    "ZWAPROFILEPUSHNAME": {"ZJID": "text", "ZPUSHNAME": "text"},
    "Z_METADATA": {"Z_VERSION": "int", "Z_UUID": "text"},
}
_AFFINITY = {
    "int": ("INT",),
    "text": ("CHAR", "CLOB", "TEXT"),
    "number": ("INT", "REAL", "FLOA", "DOUB", "TIMESTAMP", "NUMERIC", "DECIMAL"),
    "blob": ("BLOB",),
}


def columns(connection: sqlite3.Connection, table: str) -> dict[str, str]:
    rows = connection.execute("SELECT name, type FROM pragma_table_info(?)", (table,))
    return {name: str(declared).upper() for name, declared in rows}


def structure_problems(connection: sqlite3.Connection) -> list[str]:
    """Missing or retyped tables and columns, by name."""
    tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    problems = []
    for table, wanted in REQUIRED.items():
        if table not in tables:
            problems.append(f"{table}: missing")
            continue
        found = columns(connection, table)
        for column, category in wanted.items():
            if column not in found:
                problems.append(f"{table}.{column}: missing")
            elif not any(word in found[column] for word in _AFFINITY[category]):
                problems.append(f"{table}.{column}: type changed")
    return problems


def chat_kind(session_type: object, jid: object) -> str | None:
    """`direct` or `group` when the session type and the address agree; anything else is not a chat Dom reads."""
    if not isinstance(jid, str):
        return None
    if session_type == 0 and jid.endswith(("@s.whatsapp.net", "@lid")):
        return "direct"
    if session_type == 1 and jid.endswith("@g.us"):
        return "group"
    return None


def meaning_problems(
    connection: sqlite3.Connection, chats: list[tuple[int, str]], window_start: float, now: float,
) -> list[str]:
    """Check that columns still mean what we think, on the chats the owner allowed (`(Z_PK, kind)` pairs)."""
    rows = bad_flag = bad_date = bad_text = incoming = unresolved = 0
    latest = now - APPLE_EPOCH + 86_400
    for session, kind in chats:
        query = (
            "SELECT m.ZISFROMME, m.ZMESSAGEDATE, m.ZMESSAGETYPE, m.ZTEXT, g.ZMEMBERJID FROM ZWAMESSAGE m "
            "LEFT JOIN ZWAGROUPMEMBER g ON g.Z_PK = m.ZGROUPMEMBER AND g.ZCHATSESSION = m.ZCHATSESSION "
            "WHERE m.ZCHATSESSION = ? AND (m.ZMESSAGEDATE >= ? OR m.Z_PK IN "
            "(SELECT Z_PK FROM ZWAMESSAGE WHERE ZCHATSESSION = ? ORDER BY Z_PK DESC LIMIT ?))"
        )
        for from_me, date, message_type, text, member in connection.execute(
            query, (session, window_start - APPLE_EPOCH, session, SAMPLE),
        ):
            rows += 1
            bad_flag += from_me not in (0, 1) or not isinstance(message_type, int)
            bad_date += not isinstance(date, (int, float)) or not EARLIEST <= date <= latest
            bad_text += message_type == 0 and not isinstance(text, str)
            if kind == "group" and from_me == 0 and message_type in TYPES:
                incoming += 1
                unresolved += not member
    problems = [
        name for name, count in (
            ("ZWAMESSAGE.ZISFROMME or ZMESSAGETYPE: unexpected values", bad_flag),
            ("ZWAMESSAGE.ZMESSAGEDATE: not a date we understand", bad_date),
            ("ZWAMESSAGE.ZTEXT: text messages without text", bad_text),
        ) if count > rows * BAD_ROWS
    ]
    if unresolved > incoming * UNRESOLVED_MEMBERS:
        problems.append("ZWAMESSAGE.ZGROUPMEMBER: group senders no longer resolve")
    return problems
