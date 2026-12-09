"""`dom eval tone` and `dom eval pairs`: how Dom's replies read against the people in his chats (W1).

Both open state.db read-only (SQLite's `mode=ro`): they write nothing to it, need no running bot and no settings, and
work on an install that runs an older release (only columns every schema since v0.9.1 has are read). `tone` prints
numbers only, never a message, a name or an id, so it is safe to run anywhere. `pairs` writes a page of real messages
for the owner's blind check, and only inside the home it reads."""

from __future__ import annotations

import json
import math
import os
import random
import sqlite3
import tempfile
from collections.abc import Callable, Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path

from dom.actions import asks_for_media
from dom.store.store import style_lines
from dom.style import SLANG, Line, energy_label, tells, top_emoji, turns

STYLE_STEP = "Style put back"  # the turn-log step run_turn records for a style put-back
NUDGE_STEP = "Media nudge"  # the turn-log step a turn records when its note named a good moment for media (v0.9.5)
STUDIO_KINDS = ("voice", "video_note", "photo")  # studio media; stickers and GIFs are not studio items
ASK_LOOKBACK = timedelta(minutes=15)  # media counts as asked for when someone asked for it this soon before the message it answers


def connect(home: Path) -> sqlite3.Connection:
    """A read-only connection to the home's state.db. Raises FileNotFoundError when there is none."""
    path = Path(home) / "state.db"
    if not path.is_file():
        raise FileNotFoundError(f"no database at {path}")
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def _since(days: float, now: datetime) -> str:
    return (now - timedelta(days=days)).astimezone(timezone.utc).isoformat()


def put_back_rate(conn: sqlite3.Connection, since: str, chat_id: str | None = None) -> float | None:
    """The share of answered turns since `since` whose reply was put back for style."""
    where, args = "at >= ?", [since]
    if chat_id is not None:
        where += " AND chat_id = ?"
        args.append(chat_id)
    try:
        answered, restyled = conn.execute(
            f"SELECT SUM(trace LIKE '%\"final\"%'), SUM(trace LIKE '%\"{STYLE_STEP}\"%') FROM turns WHERE {where}",
            args,
        ).fetchone()
    except sqlite3.Error:  # an install without the turn log
        return None
    return (restyled or 0) / answered if answered else None


def _instant(value: str) -> datetime:
    instant = datetime.fromisoformat(value)
    return instant if instant.tzinfo else instant.replace(tzinfo=timezone.utc)


def media_days(
    conn: sqlite3.Connection, days: float, now: datetime, chat_id: str | None = None,
) -> list[dict[str, int]] | None:
    """Studio media Dom sent (voice notes, photos, video notes; never stickers or GIFs) in each 24 hours back from
    `now`, newest first: how many were asked for, how many he sent unprompted, and how many turns heard a good-moment
    nudge. An item is asked for when it answers a message and that message's sender asked for media (actions.
    asks_for_media) in the same chat and forum topic, after Dom last spoke in that topic and in the ASK_LOOKBACK up to
    it; an item answering nothing (an opener) is unprompted. A word match, so the split is an estimate. None when the
    database has no record of what a message answers."""
    buckets = [{"asked": 0, "unprompted": 0, "nudges": 0} for _ in range(max(1, math.ceil(days)))]

    def bucket(at: str) -> dict[str, int] | None:
        try:
            index = int((now - _instant(at)) // timedelta(days=1))
        except (TypeError, ValueError):
            return None
        return buckets[index] if 0 <= index < len(buckets) else None

    since = _since(len(buckets), now)
    where, args = "", [since]
    if chat_id is not None:
        where, args = " AND m.chat_id = ?", [since, chat_id]
    kinds = ", ".join(f"'{kind}'" for kind in STUDIO_KINDS)
    try:
        columns = {column[1] for column in conn.execute("PRAGMA table_info(messages)")}
        no_cmd = " AND is_command = 0" if "is_command" in columns else ""
        no_cmd_m = " AND m.is_command = 0" if "is_command" in columns else ""
        rows = conn.execute(
            "SELECT m.chat_id, m.created_at, t.created_at, t.sender_user_id, t.thread_id FROM messages m "
            "LEFT JOIN messages t ON t.chat_id = m.chat_id AND t.msg_id = m.reply_to_msg_id "
            "AND m.reply_to_msg_id IS NOT NULL "
            f"WHERE m.role = 'assistant' AND m.is_deleted = 0{no_cmd_m} AND m.created_at >= ? AND json_valid(m.media_json) "
            f"AND json_extract(m.media_json, '$.kind') IN ({kinds}){where}",
            args,
        ).fetchall()
    except sqlite3.Error:  # a stripped-down or very old messages table
        return None
    for chat, at, trigger_at, sender, topic in rows:
        if (slot := bucket(at)) is None:
            continue
        asked = False
        if trigger_at is not None:
            try:
                start = (_instant(trigger_at) - ASK_LOOKBACK).isoformat()
            except (TypeError, ValueError):
                start = trigger_at
            # What the reply answered: what the trigger's sender said in its topic since Dom last spoke there, within
            # the lookback. Another person's request, or one in another topic, is not this item's.
            asked = any(asks_for_media(text or "") for (text,) in conn.execute(
                "SELECT text FROM messages WHERE chat_id = ? AND thread_id IS ? AND sender_user_id IS ? "
                f"AND role = 'user' AND is_bot = 0 AND is_deleted = 0{no_cmd} "
                "AND julianday(created_at) >= julianday(?) AND julianday(created_at) <= julianday(?) "
                "AND julianday(created_at) > julianday(COALESCE((SELECT max(created_at) FROM messages WHERE chat_id = ? "
                f"AND thread_id IS ? AND role = 'assistant'{no_cmd} AND julianday(created_at) < julianday(?)), '0001-01-01'))",
                (chat, topic, sender, start, trigger_at, chat, topic, trigger_at),
            ))
        slot["asked" if asked else "unprompted"] += 1
    try:
        nudged = conn.execute(
            f"SELECT at FROM turns WHERE at >= ? AND trace LIKE '%\"{NUDGE_STEP}\"%'"
            + (" AND chat_id = ?" if chat_id is not None else ""),
            args,
        ).fetchall()
    except sqlite3.Error:  # an install without the turn log
        nudged = []
    for (at,) in nudged:
        if (slot := bucket(at)) is not None:
            slot["nudges"] += 1
    return buckets


def _media_block(buckets: list[dict[str, int]] | None) -> list[str]:
    out = ["studio media by Dom per day (voice notes, photos, video notes; stickers excluded)"]
    if buckets is None:
        return [*out, "  not available on this database"]
    minutes = int(ASK_LOOKBACK.total_seconds() // 60)
    out += [
        f"  asked vs unprompted is a {minutes}-minute word-match estimate",
        f"  {'24 hours':46} {'asked':>8} {'unprompted':>11} {'nudges':>8}",
    ]
    for n, slot in enumerate(buckets):
        label = "the last 24 hours" if n == 0 else f"{n * 24}-{(n + 1) * 24} hours ago"
        out.append(f"  {label:46} {slot['asked']:>8} {slot['unprompted']:>11} {slot['nudges']:>8}")
    return out


def _pct(value: float | None) -> str:
    return "-" if value is None else f"{100 * value:.1f}%"


def _num(value: float | None, unit: str = "") -> str:
    return "-" if value is None else f"{value:.2f}{unit}" if isinstance(value, float) else f"{value}{unit}"


def _chars(value: float | None) -> str:
    return "-" if value is None else f"{value:.0f} chars"


def _points(value: float | None) -> str:
    return "-" if value is None else f"{100 * value:+.1f} points"


def _seconds(value: float | None) -> str:
    return "-" if value is None else f"{value:.0f} s"


def _energy(value: float | None) -> str:
    return "-" if value is None else f"{value:.2f}x ({energy_label(value)})"


Row = tuple[str, str | None, str | None, Callable[[float | None], str], str]
# label, Dom's key, the room's key, format, target (the plan's, for the reader to compare)
ROWS: tuple[Row, ...] = (
    ("messages", "dom_messages", "room_messages", _num, ""),
    ("em or en dash", "dom_dash_rate", "room_dash_rate", _pct, "0%"),
    ("bubbles per reply (room: messages per turn)", "dom_messages_per_turn", "room_messages_per_turn", _num, "<= 1.6"),
    ("one-message turns", "dom_single_share", "room_single_share", _pct, ""),
    ("median message length", "dom_median_length", "room_median_length", _chars, ""),
    ("median reply / message answered", "median_reply_ratio", None, lambda v: _num(v, "x"), "<= 1.5x"),
    ("length correlation, answered vs reply", "length_correlation", None, _num, ">= 0.25"),
    ("median reply to a message of <= 20 chars", "median_reply_to_short", None, _chars, "<= 35"),
    ("lowercase start", "dom_lowercase_start", "room_lowercase_start", _pct, ""),
    ("lowercase start, Dom minus room", "lowercase_start_delta", None, _points, "within 20 points"),
    ("trailing skull", "dom_trailing_skull", "room_trailing_skull", _pct, "<= 1%"),
    ("'not X, Y' contrasts", "dom_not_x_y", "room_not_x_y", _pct, ""),
    ("laughs: lol", "dom_laugh_lol", "room_laugh_lol", _pct, ""),
    ("laughs: lmao", "dom_laugh_lmao", "room_laugh_lmao", _pct, ""),
    ("laughs: haha", "dom_laugh_haha", "room_laugh_haha", _pct, ""),
    ("laughs: crying-laughing emoji", "dom_laugh_😂", "room_laugh_😂", _pct, ""),
    ("laughs: skull", "dom_laugh_💀", "room_laugh_💀", _pct, ""),
    ("particles per 100 messages", "dom_particles_per_100", "room_particles_per_100", _num, ""),
    ("particles, Dom minus room", "particles_delta", None, _num, "within 1 (W7)"),
    ("replies with an everyday local reference", "local_reference_rate", None, _pct, "5% to 10% (W7)"),
    ("bubbles reusing a recent phrase", "recycled_rate", None, _pct, ""),
    ("most-used phrase on the worst day", "top_phrase_per_day", None, _num, "<= 3"),
    ("style put-backs (of answered turns)", "put_backs", None, _pct, "<= 15%"),
    # Room style (Stage 2): how the room texts, Dom against it, and how much of the talking he does.
    ("90th percentile message length", "dom_p90_length", "room_p90_length", _chars, ""),
    ("ends with a full stop", "dom_full_stop", "room_full_stop", _pct, ""),
    ("asks a question", "dom_question", "room_question", _pct, ""),
    ("has '!!'", "dom_double_bang", "room_double_bang", _pct, ""),
    ("has '...'", "dom_ellipsis", "room_ellipsis", _pct, ""),
    ("messages with an emoji", "dom_emoji_share", "room_emoji_share", _pct, "within 10 points"),
    ("emoji-only messages", "dom_emoji_only", "room_emoji_only", _pct, ""),
    *((f"slang: {family}", f"dom_slang_{family}", f"room_slang_{family}", _pct, "") for family in SLANG),
    ("stickers (of all messages)", None, "room_sticker_share", _pct, ""),
    ("GIFs (of all messages)", None, "room_gif_share", _pct, ""),
    ("messages per active hour", None, "room_messages_per_active_hour", _num, ""),
    ("median gap inside a burst", None, "room_burst_gap", _seconds, ""),
    ("within a minute of the one before", None, "room_quick_share", _pct, ""),
    ("energy now (last 15 minutes / usual)", None, "room_energy_ratio", _energy, ""),
    ("Dom's share of the last 50 messages", "dom_share_last_50", None, _pct, ""),
    ("Dom's share of the last hour", "dom_share_hour", None, _pct, "<= 1.5x fair"),
    ("a fair share of the last hour", "fair_share_hour", None, _pct, ""),
    ("Dom's turns answered within 10 minutes", "dom_reach", None, _pct, ""),
)


def _block(title: str, scores: dict[str, float | None], emoji: tuple[list[str], list[str]] = ([], [])) -> list[str]:
    out = [title, f"  {'':46} {'Dom':>14} {'room':>14}   target"]
    for label, mine, theirs, fmt, target in ROWS:
        dom = fmt(scores.get(mine)) if mine else ""
        room = fmt(scores.get(theirs)) if theirs else ""
        out.append(f"  {label:46} {dom:>14} {room:>14}   {target}".rstrip())
    mine, theirs = (" ".join(found) or "-" for found in emoji)
    out.append(f"  {'most used emoji':46} {mine:>14} {theirs:>14}")
    return out


def _emoji(lines: Sequence[Line]) -> tuple[list[str], list[str]]:
    """Dom's and the room's three most used emoji: symbols only, never the messages around them."""
    return (top_emoji(line.text for line in lines if line.who == "dom"),
            top_emoji(line.text for line in lines if line.who == "human"))


def tone_report(home: Path, *, days: float = 3, chat: str | None = None, now: datetime | None = None) -> str:
    """The tell scores over the last `days`, overall and per chat, as text holding numbers only. Chats are numbered
    by how much was said in them, so no id or name appears."""
    now = now or datetime.now(timezone.utc)
    since = _since(days, now)
    conn = connect(home)
    try:
        lines = style_lines(conn, chat_id=chat, since=since, media=True)
        overall = {**tells(lines, now), "put_backs": put_back_rate(conn, since, chat)}
        by_chat: dict[str, list[Line]] = {}
        for line in lines:
            by_chat.setdefault(line.chat, []).append(line)
        ranked = sorted(by_chat.items(), key=lambda item: len(item[1]), reverse=True)
        per_chat = [
            (n, "group" if key.startswith("-") else "dm", said,
             {**tells(said, now), "put_backs": put_back_rate(conn, since, key)})
            for n, (key, said) in enumerate(ranked, start=1)
        ]
        media = media_days(conn, days, now, chat)
    finally:
        conn.close()
    out = [f"dom eval tone: the last {days:g} days, {len(by_chat)} chat{'' if len(by_chat) == 1 else 's'}", ""]
    out += _block("overall", overall, _emoji(lines))
    out += ["", *_media_block(media)]
    for n, kind, said, scores in per_chat:
        out += ["", *_block(f"chat {n} ({kind})", scores, _emoji(said))]
    return "\n".join(out)


# --- The owner's blind pairs -------------------------------------------------------------------------------------

def _replies(lines: Sequence[Line]) -> dict[str, dict[str, list[tuple[str, str]]]]:
    """Per chat, the replies that directly answer someone else, by who wrote them: (the message answered, the reply)."""
    found: dict[str, dict[str, list[tuple[str, str]]]] = {}
    previous: dict[str, list[Line]] = {}
    for turn in turns(lines):
        before = previous.get(turn[0].chat)
        previous[turn[0].chat] = turn
        if before is None or turn[0].who == "bot" or before[0].who == "bot":
            continue
        if before[0].who == turn[0].who and before[0].sender == turn[0].sender:
            continue
        asked = before[-1].text.strip()
        said = "\n".join(line.text.strip() for line in turn if line.text.strip())
        if asked and said:
            found.setdefault(turn[0].chat, {}).setdefault(turn[0].who, []).append((asked, said))
    return found


def pick_pairs(lines: Sequence[Line], count: int, rng: random.Random) -> list[dict]:
    """Up to `count` pairs, each a person's reply and Dom's reply from the same chat, the two in a random order."""
    pairs = []
    for found in _replies(lines).values():
        human, dom = list(found.get("human", [])), list(found.get("dom", []))
        rng.shuffle(human)
        rng.shuffle(dom)
        for person, bot in zip(human, dom):
            sides = [("person", person), ("dom", bot)]
            rng.shuffle(sides)
            pairs.append({"sides": [{"who": who, "asked": asked, "said": said} for who, (asked, said) in sides]})
    rng.shuffle(pairs)
    return pairs[:count]


_PAGE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Which one is the person?</title>
<style>
body{{font:16px/1.45 system-ui,sans-serif;max-width:860px;margin:2rem auto;padding:0 1rem;color:#1d1d1f;background:#fafafa}}
h1{{font-size:1.4rem}} .pair{{background:#fff;border:1px solid #ddd;border-radius:12px;padding:1rem;margin:1rem 0}}
.sides{{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,380px),1fr));gap:1rem}}
.asked{{color:#666;font-size:.9rem;white-space:pre-wrap;border-left:3px solid #ccc;padding-left:.5rem;margin-bottom:.5rem}}
.said{{white-space:pre-wrap;margin-bottom:.75rem}} button{{font:inherit;padding:.4rem .9rem;border-radius:8px;border:1px solid #888;background:#fff;cursor:pointer}}
button[aria-pressed=true]{{background:#1d1d1f;color:#fff}} #score{{font-weight:600}}
</style></head><body>
<h1>Which one is the person?</h1>
<p>Each pair is two replies from the same chat: one a person wrote, one Dom wrote. Pick the person. Names and times are
left out. This page stays on this machine; delete it when you are done.</p>
<div id="pairs"></div>
<p><button id="done" type="button">Show the score</button> <span id="score" role="status"></span></p>
<script>
const PAIRS = {data};
const picks = new Array(PAIRS.length).fill(null);
const root = document.getElementById("pairs");
PAIRS.forEach((pair, i) => {{
  const box = document.createElement("section"); box.className = "pair";
  box.innerHTML = `<h2 style="font-size:1rem">Pair ${{i + 1}}</h2><div class="sides"></div>`;
  pair.sides.forEach((side, j) => {{
    const col = document.createElement("div");
    const asked = document.createElement("div"); asked.className = "asked"; asked.textContent = side.asked;
    const said = document.createElement("div"); said.className = "said"; said.textContent = side.said;
    const pick = document.createElement("button"); pick.type = "button"; pick.textContent = "This is the person";
    pick.setAttribute("aria-pressed", "false");
    pick.addEventListener("click", () => {{
      picks[i] = j;
      box.querySelectorAll("button").forEach((b, k) => b.setAttribute("aria-pressed", String(k === j)));
    }});
    col.append(asked, said, pick); box.querySelector(".sides").append(col);
  }});
  root.append(box);
}});
document.getElementById("done").addEventListener("click", () => {{
  const answered = picks.filter(p => p !== null).length;
  const fooled = picks.filter((p, i) => p !== null && PAIRS[i].sides[p].who === "dom").length;
  document.getElementById("score").textContent =
    `Dom picked as the person in ${{fooled}} of ${{answered}} answered pairs (${{answered ? Math.round(100 * fooled / answered) : 0}}%).`;
}});
</script></body></html>
"""


def pairs_page(pairs: list[dict]) -> str:
    data = json.dumps(pairs, ensure_ascii=False).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
    return _PAGE.format(data=data)


def write_pairs(home: Path, out: Path, *, days: float = 14, count: int = 40, seed: int | None = None) -> int:
    """Write the blind-pairs page to `out`, a file inside `home` readable by its owner only; returns how many pairs it
    holds."""
    home, out = Path(home).resolve(), Path(out).resolve()
    if not out.is_relative_to(home):
        raise ValueError(f"the page holds real messages, so it is written only inside the home ({home})")
    if out.is_dir():
        raise ValueError(f"{out} is a directory: give the page's file name")
    conn = connect(home)
    try:
        lines = style_lines(conn, since=_since(days, datetime.now(timezone.utc)))
    finally:
        conn.close()
    pairs = pick_pairs(lines, count, random.Random(seed))
    out.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=f".{out.name}.", suffix=".tmp", dir=out.parent)  # created 0600
    temp = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as page:
            page.write(pairs_page(pairs))
        os.chmod(temp, 0o600)
        os.replace(temp, out)
    finally:
        temp.unlink(missing_ok=True)
    return len(pairs)
