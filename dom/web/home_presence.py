"""Owner-only data for the six panes on Today's Presence card."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from dom.active_context import db, history
from dom.goals import next_checkin
from dom.presence import Habits, read_habits
from dom.web.shared import KINDS

if TYPE_CHECKING:
    from dom.telegram.handlers import App

MEDIA = {"photo": "photo", "voice": "voice note", "video_note": "video note"}
OVERDUE_WINDOW = timedelta(hours=2)
log = logging.getLogger(__name__)


@contextmanager
def _optional_source(name: str) -> Iterator[None]:
    try:
        yield
    except Exception as exc:
        log.warning("Home %s unavailable (%s)", name, type(exc).__name__)


def home_habits(app: App) -> Habits | None:
    with _optional_source("sleep habits"):
        return read_habits(app.home)
    return None


def preview(text: str, limit: int = 120) -> str:
    line = " ".join((text or "").split())
    return line if len(line) <= limit else line[:limit - 1].rstrip() + "…"


def when(at: datetime, now: datetime) -> str:
    return f"{at:%H:%M}" if at.date() == now.date() else f"{at:%a %H:%M}"


def upcoming_row(at: datetime, now: datetime, kind: str, text: str, label: str = "") -> dict:
    local = at.astimezone(now.tzinfo)
    return {"at": local.isoformat(), "when": label or when(local, now), "kind": kind, "text": preview(text)}


def upcoming(now: datetime, reminders: list[dict], goals: list[dict], sending: list[dict]) -> list[dict]:
    now_utc = now.astimezone(timezone.utc)
    earliest, limit = now_utc - OVERDUE_WINDOW, now_utc + timedelta(hours=48)
    rows = []
    for reminder in reminders:
        due = datetime.fromisoformat(reminder["due_at"])
        if earliest <= due < limit:
            rows.append(upcoming_row(due, now, "reminder", reminder["text"], "Due now" if due <= now_utc else ""))
    for goal in goals:
        due = next_checkin(goal)
        if due is not None and earliest <= due < limit:
            rows.append(upcoming_row(due, now, "checkin", goal["text"], "Due now" if due <= now_utc else ""))
    for item in sending:
        if item["seconds_left"] is not None:
            due = now_utc + timedelta(seconds=item["seconds_left"])
            if due < limit:
                rows.append(upcoming_row(due, now, "sending", f"To {item['title']}"))
    return sorted(rows, key=lambda row: datetime.fromisoformat(row["at"]))[:3]


async def right_now(app: App, now: datetime, chats: list[dict], desktop: dict | None, replying: bool) -> dict | None:
    approved = {row["id"] for row in chats}

    def read(conn) -> list[str]:
        rows = history.statuses(conn, now, ended="live", days=None)
        chips = []
        for row in rows:
            live = [
                item for item in row["heard"] if item["chat_id"] in approved and not item["ended"]
                and (not item["until_at"] or (db.parse(item["until_at"]) or now) > now)
            ]
            if live:
                # This is the owner's own status, rendered as the least specific of the live versions.
                item = next((item for item in live if item["rendering"] != "specific"), live[0])
                chip = preview(history.line_for(row, item, now.tzinfo), 90)
                if chip not in chips:
                    chips.append(chip)
            if len(chips) == 3:
                break
        return chips

    carried = await app.store.pac_read(read)
    running = [row for row in chats if app.dispatch.turn_running(row["id"])]
    targets = ["your DM" if row["scope"] == "owner_dm" else row["title"] for row in running]
    if replying:
        head = f"Replying in {targets[0]}" if targets else "Replying"
        if len(targets) > 1:
            head += f" and {len(targets) - 1} more"
        return {"id": "now", "head": head, "detail": preview(desktop["brief"]) if desktop else "", "chips": carried,
                "link": {"label": "Open the chat", "href": (
                    f"/app?chat={running[0]['id']}" if running and running[0]["scope"] != "owner_dm" else "/app"
                )}}
    if desktop:
        return {"id": "now", "head": "Working on a desktop task", "detail": preview(desktop["brief"]), "chips": carried,
                "link": {"label": "Tasks", "href": "/app/work"}}
    if carried:
        return {"id": "now", "head": "On his mind", "detail": "", "chips": carried,
                "link": {"label": "Carried", "href": "/app/memory/carried"}}
    return None


def _minute(at: datetime) -> int:
    return at.hour * 60 + at.minute


def _event(row: dict, tz: ZoneInfo, titles: dict[str, str], owner: str) -> dict:
    kind = row["kind"]
    is_owner = row["chat_id"] == owner
    chat = "your DM" if is_owner else titles.get(row["chat_id"], "a chat")
    if kind in MEDIA:
        text = f"Sent a {MEDIA[kind]} {'to you' if is_owner else 'in ' + chat}"
    elif kind == "reply":
        text = preview(row["text"]) or f"Replied in {chat}"
    elif kind == "quiet":
        count = row["quiet_count"]
        text = f"Read messages in {chat} · {count} quiet turn{'s' if count != 1 else ''}"
    elif kind == "reminder":
        text = f"Reminded you: {preview(row['text'])}"
    elif kind == "checkin":
        text = f"Checked in: {preview(row['text'])}"
    else:
        text = preview(row["text"].partition(" into your notes")[0])
    at = datetime.fromisoformat(row["at"]).astimezone(tz)
    return {"at": at.isoformat(), "when": f"{at:%H:%M}", "minute": _minute(at), "kind": kind, "text": text}


def _today(rows: list[dict], events: list[dict], habits: Habits | None, now: datetime) -> dict | None:
    if habits is None or not rows or rows[0]["day_count"] < 2:
        return None
    sleep_start, sleep_end = (value.hour * 60 + value.minute for value in (habits.sleep_start, habits.sleep_end))
    sleep = [[sleep_start, sleep_end]] if sleep_start < sleep_end else [[0, sleep_end], [sleep_start, 1440]]
    return {
        "id": "today", "events": [event for row, event in zip(rows, events) if row["day_rank"] <= 96],
        "count": rows[0]["day_count"], "now": _minute(now), "clock": f"{now:%H:%M}", "sleep": sleep,
        "sleep_label": f"Usual sleep {habits.sleep_start:%H:%M} to {habits.sleep_end:%H:%M}",
    }


def _memory(summary: dict, now: datetime) -> dict | None:
    full = [row for row in summary["near_full"] if row.get("limit")]
    fullest = max(full, key=lambda row: row["used"] / row["limit"], default=None)
    questions, needs_look = summary["questions"], len(summary["needs_look"])
    if not (questions or needs_look or fullest):
        return None
    headline = [f"{n} {name if n == 1 else plural}" for n, name, plural in (
        (questions, "question", "questions"),
        (needs_look, "note needs a look", "notes need a look"),
    ) if n]
    meter = {"file": fullest["file"].rsplit("/", 1)[-1], "percent": round(100 * fullest["used"] / fullest["limit"])} if fullest else None
    return {"id": "memory", "head": " · ".join(headline) or "A note is nearly full",
            "when": when(datetime.fromisoformat(summary["last_run"]).astimezone(now.tzinfo), now) if summary["last_run"] else "",
            "meter": meter}


def _media(rows: list[dict], events: list[dict], owner: str) -> dict | None:
    tiles = []
    count = 0
    for row, event in zip(rows, events):
        if not row["is_media"] or row["kind_rank"] > 3:
            continue
        count = row["kind_count"]
        src = None
        if row["chat_id"] == owner:
            path = f"/api/media/files/{owner}/{row['msg_id']}"
            if row["kind"] == "photo" and row["kept"]:
                src = path
            elif row["kind"] == "video_note" and row["still"]:
                src = path + "?still=true"
        tiles.append({"kind": row["kind"], "when": event["when"], "label": event["text"], "src": src})
    if not count:
        return None
    return {"id": "media", "tiles": tiles, "count": count}


async def surfacing(
    app: App, start: datetime, now: datetime, chats: list[dict], desktop: dict | None, replying: bool,
    reminders: list[dict], goals: list[dict], sending: list[dict], spent: float, estimated: bool, habits: Habits | None,
) -> tuple[list[dict], bool]:
    tz = ZoneInfo(app.config.timezone)
    owner_id = app.owner_id
    present = memory = media = None
    rows, events, soon = [], [], []
    memory_failed = False
    with _optional_source("carried history"):
        present = await right_now(app, now, chats, desktop, replying)
    with _optional_source("upcoming activity"):
        soon = upcoming(now, reminders, goals, sending)
    with _optional_source("day timeline"):
        timeline = await app.store.today_timeline(owner_id, start, now)
        titles = {str(row["id"]): row["title"] for row in chats}
        events = [_event(row, tz, titles, str(owner_id)) for row in timeline]
        rows = timeline
    daily = _today(rows, events, habits, now)
    with _optional_source("memory health"):
        health = await app.memory_doctor.summary(include_archives=False)
        memory_failed = bool(health["failure"])
        memory = _memory(health, now)
    with _optional_source("sent media"):
        media = _media(rows, events, str(owner_id))
    items = [present, {"id": "coming", "rows": soon} if soon else None, daily, memory, media]
    cap = app.config.daily_spend_cap_usd
    if cap and .7 * cap <= spent < cap:
        with _optional_source("spend breakdown"):
            costs = await app.store.usage_cost_by_kind(
                start.astimezone(timezone.utc).isoformat(), (start + timedelta(days=1)).astimezone(timezone.utc).isoformat(),
            )
            top = max(costs, key=costs.get, default="")
            items.append({"id": "spend", "amount": spent, "cap": cap, "estimated": estimated,
                          "top": KINDS.get(top, top)})
    return [item for item in items if item is not None], memory_failed
