"""Export a room-style test set from a Dom home's state.db, read-only, as JSON lines on stdout (room style §2.1).

Standard library only, so it runs on whatever Python the host has, fed over ssh so nothing is copied to or written on
that host:

    ssh <host> 'cd ~/dom && app/.venv/bin/python - --home ~/dom/home --days 30' < scripts/room_set_export.py

The database is opened with SQLite's read-only mode and `PRAGMA query_only`. Only approved groups with at least
`--min-human` human messages in the window are exported, and any group named with `--exclude` never is. A row is a
message that is not deleted, withdrawn, a command or in the owner's private scopes, from a person or from Dom (other bots
are left out). Each row holds the group's ordinal (g1, g2...), the message's ordinal in its group, a role, the sender
as a per-group ordinal (p1, p2...; Dom is "dom"), the send time, the reply-to link within the set, whether it addresses
Dom (it replies to him or mentions his Telegram username), the text and the media kind. No chat or user id, name, username,
people note, memory, DM or file leaves the host."""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

PRIVATE_SCOPES = ("owner_private", "admin_private")
SCHEMA = 1


def connect(home: Path) -> sqlite3.Connection:
    path = Path(home).expanduser() / "state.db"
    if not path.is_file():
        raise FileNotFoundError(f"no database at {path}")
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    conn.execute("PRAGMA query_only = 1")
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def _kind(media_json: str | None) -> str | None:
    if not media_json:
        return None
    try:
        kind = json.loads(media_json).get("kind")
    except (ValueError, AttributeError):
        return None
    return kind if isinstance(kind, str) else None


def export(
    conn: sqlite3.Connection, *, days: float = 30, min_human: int = 200, exclude: tuple[str, ...] = (),
    bot_username: str = "", now: datetime | None = None,
) -> list[dict]:
    now = now or datetime.now(timezone.utc)
    since = (now - timedelta(days=days)).isoformat()
    columns = {row[1] for row in conn.execute("PRAGMA table_info(messages)")}
    where = [
        "m.is_deleted = 0", "m.role IN ('user', 'assistant')", "NOT (m.role = 'user' AND m.is_bot = 1)",
        "m.created_at >= ?", f"m.visibility_scope NOT IN ({', '.join('?' * len(PRIVATE_SCOPES))})",
        "c.chat_type IN ('group', 'supergroup')", "c.authorization_status = 'approved'",
    ]
    if "pac_seen" in columns:
        where.append("m.pac_seen < 2")
    if "is_command" in columns:
        where.append("m.is_command = 0")
    else:  # before migration 0050 commands were not flagged: leave out anything that looks like one
        where.append("m.text NOT LIKE '/%'")
    args: list = [since, *PRIVATE_SCOPES]
    if exclude:
        where.append(f"m.chat_id NOT IN ({', '.join('?' * len(exclude))})")
        args += list(exclude)
    rows = conn.execute(
        "SELECT m.chat_id, m.msg_id, m.reply_to_msg_id, m.role, m.sender_user_id, m.created_at, m.text, m.media_json, "
        "(SELECT t.role FROM messages t WHERE t.chat_id = m.chat_id AND t.msg_id = m.reply_to_msg_id "
        " AND m.reply_to_msg_id IS NOT NULL ORDER BY t.id LIMIT 1) "
        f"FROM messages m JOIN chats c ON c.chat_id = m.chat_id WHERE {' AND '.join(where)} ORDER BY m.chat_id, m.id",
        args,
    ).fetchall()
    by_chat: dict[str, list[tuple]] = {}
    for row in rows:
        by_chat.setdefault(row[0], []).append(row)
    name = bot_username.strip().lstrip("@")
    mention = re.compile(rf"(?<![\w@])@{re.escape(name)}(?!\w)", re.IGNORECASE) if name else None
    out: list[dict] = []
    kept = [chat for chat, said in by_chat.items() if sum(1 for r in said if r[3] == "user") >= min_human]
    # Ordinals by size, so the order says nothing about the ids.
    kept.sort(key=lambda chat: (-len(by_chat[chat]), by_chat[chat][0][5]))
    for g, chat in enumerate(kept, start=1):
        people: dict[int | None, str] = {}
        index: dict[int, int] = {}
        for n, (_, msg_id, reply_to, role, sender, at, text, media_json, reply_role) in enumerate(by_chat[chat], 1):
            if role == "assistant":
                who = "dom"
            else:
                who = people.setdefault(sender, f"p{len(people) + 1}")
            if msg_id is not None:
                index.setdefault(msg_id, n)
            kind = _kind(media_json)
            text = text or ""
            mentions = bool(mention and mention.search(text))
            if media_json and text.startswith("["):
                text = ""  # a label like "[sticker]", which nobody typed
            out.append({
                "group": f"g{g}", "n": n, "role": "dom" if role == "assistant" else "human", "who": who, "at": at,
                "reply_to": index.get(reply_to) if reply_to is not None else None,
                "to_dom": role == "user" and (reply_role == "assistant" or mentions),
                "text": text, "media": kind,
            })
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--home", type=Path, required=True)
    parser.add_argument("--days", type=float, default=30)
    parser.add_argument("--min-human", type=int, default=200)
    parser.add_argument("--exclude", action="append", default=[], help="a chat id never to export (repeatable)")
    parser.add_argument("--bot-username", default="", help="Dom's Telegram username, to mark messages that mention him")
    args = parser.parse_args(argv)
    try:
        conn = connect(args.home)
    except FileNotFoundError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    try:
        rows = export(conn, days=args.days, min_human=args.min_human, exclude=tuple(args.exclude),
                      bot_username=args.bot_username)
    finally:
        conn.close()
    print(json.dumps({"schema": SCHEMA, "exported_at": datetime.now(timezone.utc).isoformat(), "days": args.days,
                      "min_human": args.min_human}))
    for row in rows:
        print(json.dumps(row, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
