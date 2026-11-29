"""The Carried history (spec §6.7, owner decision 3): an owner-only record of every status line a chat heard.

Its readers take no requester: they are called only from the `carried_history` tool's handler (which refuses unless
`ctx.is_owner_dm()`) and from the dashboard API (the owner's session). It is never an input to a view, the read call,
the drafter, the knowledge index, reflection or the memory pass (I11).
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, tzinfo
from typing import TYPE_CHECKING

from dom.active_context import db, render
from dom.active_context import words as W

if TYPE_CHECKING:
    from dom.tools import TurnCtx

MAX_LINES = 30
ENDED_WORDS = {
    "expired": "expired", "replaced": "replaced", "done": "you said you were done", "stopped": "stopped by Dom",
    "withdrawn": "withdrawn",
}
HOW_WORDS = {
    "undo": "Undo", "too_much": "Too much", "less": "Say less", "wrong": "That's wrong", "clear": "Clear",
    "pause": "Pause", "chat_off": "turning the chat off", "withdraw": "Withdraw",
}
VIA_WORDS = {"note": "from the note", "words": "in your words", "dashboard": "from here", "asked": "you confirmed Dom's question",
             "unapproved": "when it left your approved chats"}


def statuses(
    conn: sqlite3.Connection, now: datetime, *, chat: str | None = None, ended: str = "any", days: int | None = 30,
    start: datetime | None = None, end: datetime | None = None, query: str = "", cursor: int | None = None,
    limit: int = 20,
) -> list[dict]:
    """Statuses newest first, each with its heard rows and reply counts. `chat` is a chat id, `groups` or `friends`."""
    where, args = ["1 = 1"], []
    since = start or (now - timedelta(days=days) if days else None)
    if since is not None:
        where.append("COALESCE(s.ended_at, ?) >= ?")
        args += [db.iso(now), db.iso(since)]
    if end is not None:
        where.append("s.started_at <= ?")
        args.append(db.iso(end))
    if ended == "live":
        where.append("s.ended_at IS NULL")
    elif ended == "ended":
        where.append("s.ended_at IS NOT NULL AND s.ended != 'withdrawn'")
    elif ended == "withdrawn":
        where.append("(s.ended = 'withdrawn' OR EXISTS (SELECT 1 FROM pac_heard w WHERE w.history_id = s.id "
                     "AND w.ended = 'withdrawn'))")
    if cursor:
        where.append("s.id < ?")
        args.append(cursor)
    rows = [dict(r) for r in conn.execute(
        f"SELECT s.* FROM pac_history s WHERE {' AND '.join(where)} ORDER BY s.id DESC LIMIT ?", (*args, limit * 4),
    )]
    out = []
    stems = W.normalise(query) if query.strip() else frozenset()
    for row in rows:
        if stems and not any(stems & W.normalise(text or "") for text in (row["specific"], row["general"])):
            continue
        heard = [dict(h) for h in conn.execute(
            "SELECT h.*, c.title FROM pac_heard h LEFT JOIN chats c ON c.chat_id = CAST(h.chat_id AS TEXT) "
            "WHERE h.history_id = ? ORDER BY h.from_at, h.id", (row["id"],),
        )]
        heard = [h for h in heard if (db.parse(h["from_at"]) or now) <= now]  # a held line no one heard yet
        if chat:
            if chat in ("groups", "friends"):
                heard_match = [h for h in heard if db.chat_class(h["chat_id"]) == chat]
            else:
                heard_match = [h for h in heard if str(h["chat_id"]) == str(chat)]
            if not heard_match:
                continue
        if not heard:
            continue
        for item in heard:
            counts = conn.execute(
                "SELECT m.pac_seen, COUNT(*) FROM pac_reply_heard l JOIN messages m ON m.id = l.message_id "
                "WHERE l.heard_id = ? GROUP BY m.pac_seen", (item["id"],),
            ).fetchall()
            item["replies"] = {("hidden" if seen == 2 else "searchable"): count for seen, count in counts}
        row["heard"] = heard
        out.append(row)
        if len(out) >= limit:
            break
    return out


def line_for(row: dict, heard: dict, tz: tzinfo) -> str:
    at = db.parse(heard["from_at"]) or datetime.now().astimezone()
    return render.history_sentence(row, heard["rendering"], at, tz)


def describe(row: dict, tz: tzinfo, now: datetime) -> str:
    """One tool line: "#41 Trivia Night heard 'The owner is out to eat tonight' Sat 19:02-22:00, ended (expired)."""
    parts = []
    for heard in row["heard"]:
        title = heard.get("title") or str(heard["chat_id"])
        start = db.parse(heard["from_at"])
        stop = db.parse(heard["until_at"])
        span = f"{start.astimezone(tz):%a %H:%M}" if start else ""
        span += f"-{stop.astimezone(tz):%H:%M}" if stop else ", still live"
        how = heard["ended"] or ""
        if how == "withdrawn" and heard.get("withdrawn_how"):
            how = f"withdrawn: {HOW_WORDS.get(heard['withdrawn_how'], heard['withdrawn_how'])}"
        parts.append(f"{title} heard '{line_for(row, heard, tz)}' {span}" + (f", ended ({how})" if how else ""))
    return f"#{row['id']} " + "; ".join(parts)


async def tool(args: dict, ctx: TurnCtx) -> str:
    """`carried_history`: owner-DM only. `action: withdraw` only sends a confirm card; Dom never withdraws by himself
    (withdrawal is final, I12), so an injected instruction can't destroy searchability without a tap."""
    if not ctx.is_owner_dm() or ctx.app is None:
        return "error: carried_history is available only in the owner's DM"
    ac = ctx.app.active_context
    now = ac.now()
    action = args.get("action", "list")
    if action == "withdraw":
        ids = [int(i) for i in args.get("ids") or [] if isinstance(i, int) or str(i).isdigit()][:8]
        if not ids:
            return "error: withdraw needs ids from a list"
        heard = await ctx.store.pac_read(_heard_for_statuses, ids)
        if not heard:
            return "error: no such status"
        await ac.notes._confirm_withdraw(heard, "Withdraw what chats heard?", asked=True)
        return "Asked the owner to confirm."
    days = args.get("days", 7)
    days = days if isinstance(days, int) and 1 <= days <= 365 else 7
    chat = args.get("chat")
    chat_key = None
    if isinstance(chat, str) and chat:
        if chat in ("groups", "friends"):
            chat_key = chat
        else:
            from dom.active_context.reading import chat_candidates

            titles = await ctx.store.pac_read(lambda c: [(int(r["chat_id"]), r["title"]) for r in c.execute(
                "SELECT chat_id, title FROM chats WHERE title != ''")])
            found = chat_candidates(chat, titles)
            if not found:
                return f"No chat matches '{chat[:40]}'."
            chat_key = str(found[0][0])
    ended = args.get("ended", "any")
    ended = ended if ended in ("any", "live", "ended", "withdrawn") else "any"
    query = str(args.get("query") or "")[:80]
    rows = await ctx.store.pac_read(lambda c: statuses(c, now, chat=chat_key, ended=ended, days=days, query=query,
                                                       limit=MAX_LINES))
    if not rows:
        return "Nothing in the Carried history matches." + (" Try without a query." if query else "")
    return "\n".join(describe(row, ac.tz, now) for row in rows[:MAX_LINES])


def _heard_for_statuses(conn: sqlite3.Connection, history_ids: list[int]) -> list[int]:
    marks = ",".join("?" * len(history_ids))
    return [r[0] for r in conn.execute(
        f"SELECT id FROM pac_heard WHERE history_id IN ({marks}) AND ended IS NOT NULL AND ended != 'withdrawn'",
        history_ids,
    )]


def delete(conn: sqlite3.Connection, now: datetime, *, history_ids: list[int] | None = None,
           older_than_days: int | None = None, everything: bool = False) -> int:
    """Delete statuses with their heard rows and reply links in one transaction. `messages.pac_seen` is left alone:
    deleting never unmasks a withdrawn reply, and never hides an ended one (§6.7)."""
    if everything:
        ids = [r[0] for r in conn.execute("SELECT id FROM pac_history WHERE ended_at IS NOT NULL")]
    elif older_than_days:
        ids = [r[0] for r in conn.execute(
            "SELECT id FROM pac_history WHERE ended_at IS NOT NULL AND ended_at < ?",
            (db.iso(now - timedelta(days=older_than_days)),),
        )]
    else:
        ids = [r[0] for r in conn.execute(
            f"SELECT id FROM pac_history WHERE ended_at IS NOT NULL AND id IN ({','.join('?' * len(history_ids or []))})",
            history_ids or [],
        )] if history_ids else []
    for start in range(0, len(ids), 500):
        part = ids[start:start + 500]
        marks = ",".join("?" * len(part))
        conn.execute(f"DELETE FROM pac_reply_heard WHERE heard_id IN (SELECT id FROM pac_heard WHERE history_id IN ({marks}))", part)
        conn.execute(f"DELETE FROM pac_heard WHERE history_id IN ({marks})", part)
        conn.execute(f"DELETE FROM pac_history WHERE id IN ({marks})", part)
    if ids:
        db.event(conn, "history_delete", now, stage=str(len(ids)))
    return len(ids)


TOOL_DESCRIPTION = (
    "The owner's Carried history: which chats heard which status line about the owner, from when until when, and how "
    "it ended. Owner's DM only; call it only when the owner asks who heard what. It returns the approved sentences and "
    "times, never your replies. action=withdraw with ids only asks the owner to confirm; you never withdraw yourself."
)
TOOL_SCHEMA = {
    "type": "object",
    "properties": {
        "days": {"type": "integer", "minimum": 1, "maximum": 365, "default": 7},
        "chat": {"type": "string", "description": "A chat's title, or groups or friends."},
        "ended": {"type": "string", "enum": ["any", "live", "ended", "withdrawn"], "default": "any"},
        "query": {"type": "string", "description": "Words of the sentence, e.g. eat."},
        "action": {"type": "string", "enum": ["list", "withdraw"], "default": "list"},
        "ids": {"type": "array", "items": {"type": "integer"}, "description": "Status ids (#41) to withdraw."},
    },
}


def as_json(rows: list[dict], tz: tzinfo, gates: list[dict]) -> list[dict]:
    """The dashboard's page model: codes rendered as words, never owner text."""
    out = []
    for row in rows:
        start = db.parse(row["started_at"])
        stop = db.parse(row["ended_at"])
        heard = []
        for item in row["heard"]:
            h_from, h_until = db.parse(item["from_at"]), db.parse(item["until_at"])
            overlap = any(
                (db.parse(g["from"]) or h_from) <= (h_until or datetime.max.replace(tzinfo=h_from.tzinfo))
                and (db.parse(g.get("until")) or datetime.max.replace(tzinfo=h_from.tzinfo)) >= h_from
                for g in gates
            ) if h_from else False
            heard.append({
                "id": item["id"], "chat_id": item["chat_id"], "title": item.get("title") or str(item["chat_id"]),
                "rendering": item["rendering"], "sentence": line_for(row, item, tz),
                "from": item["from_at"], "until": item["until_at"], "ended": item["ended"],
                "ended_words": ENDED_WORDS.get(item["ended"] or "", "live"),
                "withdrawn_how": HOW_WORDS.get(item.get("withdrawn_how") or "", None),
                "withdrawn_via": VIA_WORDS.get(item.get("withdrawn_via") or "", None),
                "event_id": item["event_id"], "replies": item.get("replies", {}), "gated": overlap,
            })
        out.append({
            "id": row["id"], "position": row["position"], "specific": row["specific"], "general": row["general"],
            "cover": row["cover"], "state": json.loads(row["state_json"]) if row["state_json"] else None,
            "source_msg": row["source_msg"], "started": row["started_at"], "ended_at": row["ended_at"],
            "ended": row["ended"], "ended_words": ENDED_WORDS.get(row["ended"] or "", "live"),
            "live": stop is None, "heard": heard,
            "started_local": f"{start.astimezone(tz):%a %d %b %H:%M}" if start else "",
        })
    return out
