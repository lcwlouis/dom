"""The owner's day, as `/api/home` sends it in `day`: what is timed, what is handed to the owner and what is broken.

Everything comes from what Dom already holds, for the owner alone. Nothing here calls a model or a service, sends or
writes anything, and nothing is stored again. Google Calendar is not read here: `/api/home/calendar` keeps its own
request so Google cannot hold up the page, and an event and its nudge reminder share an `event_key`.
"""
from __future__ import annotations

import hashlib
import logging
from datetime import date, datetime, time, timedelta, timezone
from typing import TYPE_CHECKING

from dom.goals import next_checkin
from dom.google_tools import nudge_event_keys
from dom.web.home_presence import preview

if TYPE_CHECKING:
    from dom.telegram.handlers import App

log = logging.getLogger(__name__)

MAX_REMINDERS = 100  # each way: the latest overdue ones and the soonest ahead
MAX_TASKS = 200  # live desktop tasks read, so a waiting one behind newer queued ones is still found
GOALS_HREF = "/app/today#goals-title"
WAITING_HREF = "/app/waiting"
REMINDERS_HREF = "/app/work/reminders"
WORK_HREF = "/app/work"
SERVICES_HREF = "/app/system?section=services"


async def live_desktop_tasks(app: App) -> list[dict]:
    """The owner's live desktop tasks, the ones waiting for the owner first and newest first within each."""
    if app.desktop_worker is None or app.owner_id is None:
        return []
    rows = await app.store.desktop_tasks(app.owner_id, active=True, limit=MAX_TASKS)
    return sorted(rows, key=lambda row: row["status"] != "waiting_owner")


def _opaque(kind: str, value: object) -> str:
    return f"{kind}:{hashlib.sha256(f'{kind}:{value}'.encode()).hexdigest()[:16]}"


def _item(
    ident: str, kind: str, at: datetime, now: datetime, title: str, href: str, *, all_day: bool = False,
    end: datetime | None = None, state: str = "",
) -> dict:
    if not state:
        # Instants, not wall times: two times in one zone would otherwise compare wrong when its clocks go back.
        instant, present = at.astimezone(timezone.utc), now.astimezone(timezone.utc)
        state = "overdue" if instant < present else "upcoming" if instant > present else "now"
    row = {
        "id": ident, "kind": kind, "at": at.astimezone(now.tzinfo).isoformat(timespec="seconds"), "all_day": all_day,
        "title": preview(title), "href": href, "state": state,
    }
    if end is not None:
        row["end"] = end.astimezone(now.tzinfo).isoformat(timespec="seconds")
    return row


def _reminder_href(row: dict) -> str:
    return f"{REMINDERS_HREF}?id={row['public_id']}"


def _reminders(rows: list[dict], now: datetime, horizon: datetime, events: dict[int, str]) -> tuple[list[dict], bool]:
    """Every overdue reminder and those due before `horizon`, and whether the cap left some out."""
    present = now.astimezone(timezone.utc)
    due = sorted(((datetime.fromisoformat(row["due_at"]), row) for row in rows), key=lambda pair: pair[0])
    late = [pair for pair in due if pair[0] < present]
    ahead = [pair for pair in due if present <= pair[0] < horizon]
    items = []
    for at, row in [*late[-MAX_REMINDERS:], *ahead[:MAX_REMINDERS]]:
        item = _item(f"reminder:{row['public_id']}", "reminder", at, now, row["text"], _reminder_href(row))
        if key := events.get(row["id"]):
            item["event_key"] = key
        items.append(item)
    return items, len(late) > MAX_REMINDERS or len(ahead) > MAX_REMINDERS


def _goals(goals: list[dict], now: datetime, horizon: datetime) -> list[dict]:
    """Target dates up to tomorrow (past ones are overdue) and Dom's check-ins due before `horizon`."""
    zone, today = now.tzinfo, now.date()
    items = []
    for goal in goals:
        ref = goal["public_id"]
        try:
            target = date.fromisoformat(goal["target_date"]) if goal.get("target_date") else None
        except ValueError:
            target = None
        if target is not None and target <= today + timedelta(days=1):
            start = datetime.combine(target, time.min, zone)
            items.append(_item(
                f"target:{ref}", "target", start, now, goal["text"], GOALS_HREF, all_day=True,
                end=datetime.combine(target + timedelta(days=1), time.min, zone),
                state="overdue" if target < today else "now" if target == today else "upcoming",
            ))
        due = next_checkin(goal)
        if due is not None and due < horizon:
            items.append(_item(f"checkin:{ref}", "checkin", due, now, goal["text"], GOALS_HREF))
    return items


def _sends(sending: list[dict], now: datetime, horizon: datetime) -> list[dict]:
    """Messages with a real send time. One whose preview has not reached the DM has none yet: it shows on Waiting only."""
    items = []
    for send in sending:
        if send["send_after"] is None:
            continue
        at = datetime.fromisoformat(send["send_after"])
        if at >= horizon:
            continue
        ident = f"sending:{send['public_id']}" if send["public_id"] else _opaque("sending", send["id"])
        href = f"{WAITING_HREF}?proposal={send['public_id']}" if send["public_id"] else WAITING_HREF
        items.append(_item(
            ident, "sending", at, now, f"Message to {send['title']}", href,
            state="upcoming" if at > now.astimezone(timezone.utc) else "now",
        ))
    return items


def _handoffs(tasks: list[dict], waiting_on: list[dict]) -> list[dict]:
    """Desktop tasks stopped for the owner, then everything in the owner's queue that needs a decision. A task stopped
    for a permission is listed once, as that permission: Waiting is where it is allowed, not the task's page."""
    asked = {entry["task_id"] for entry in waiting_on if entry["kind"] == "permission" and entry["task_id"]}
    found = [
        {
            "id": f"task:{task['public_id']}",
            # a task a group or a friend asked for is named without their words
            "title": "A task for a chat needs you" if task.get("guest_chat_id") is not None
                     else preview(f"Desktop task needs you: {task['brief']}"),
            "href": f"{WORK_HREF}?task={task['public_id']}",
        }
        for task in tasks if task["status"] == "waiting_owner" and task["id"] not in asked
    ]
    found += [
        {
            "id": f"{entry['kind']}:{entry['ref']}" if entry["public"] else _opaque(entry["kind"], entry["ref"]),
            "title": entry["title"], "href": entry["href"],
        }
        for entry in waiting_on
    ]
    return found


async def _google_fault(app: App) -> list[dict]:
    try:
        status = (await app.google.state())["status"]
    except Exception as exc:
        log.warning("Home Google state unavailable (%s)", type(exc).__name__)
        return []
    if status != "needs_reconnect":
        return []
    return [{"label": "Google needs reconnecting", "detail": "Its access expired or was revoked.", "href": SERVICES_HREF}]


async def read(
    app: App, now: datetime, *, reminders: list[dict], goals: list[dict], sending: list[dict], waiting_on: list[dict],
    memory_failed: bool,
) -> dict:
    """`reminders` are all the owner's active ones, `goals` the active ones, `sending` and `waiting_on` the owner queue's
    (`owner_queue.read(handoffs=True)`). `now` is in the owner's timezone."""
    horizon = datetime.combine(now.date() + timedelta(days=2), time.min, now.tzinfo)
    events: dict[int, str] = {}
    try:
        events = await nudge_event_keys(app.google)
    except Exception as exc:
        log.warning("Home event links unavailable (%s)", type(exc).__name__)
    items, cut = _reminders(reminders, now, horizon, events)
    items += _goals(goals, now, horizon) + _sends(sending, now, horizon)
    items.sort(key=lambda item: (datetime.fromisoformat(item["at"]).astimezone(timezone.utc), item["kind"], item["id"]))

    attention = await _google_fault(app)
    if memory_failed:
        attention.append({"label": "The memory check failed", "detail": "Dom will try again.", "href": "/app/memory"})
    stuck = [row for row in reminders if row.get("undeliverable")]
    if stuck:
        attention.append({
            "label": "A critical reminder can't be delivered" if len(stuck) == 1
                     else f"{len(stuck)} critical reminders can't be delivered",
            "detail": preview(stuck[0]["text"]), "href": _reminder_href(stuck[0]),
        })
    if cut:
        attention.append({"label": "Some reminders aren't listed", "detail": "Your day holds too many to show.", "href": REMINDERS_HREF})
    tasks: list[dict] = []
    try:
        tasks = await live_desktop_tasks(app)
    except Exception as exc:
        log.warning("Home desktop tasks unavailable (%s)", type(exc).__name__)
        attention.append({"label": "Desktop tasks couldn't be read", "detail": "One may be waiting for you.", "href": WORK_HREF})
    return {
        "zone": app.config.timezone,
        "weather": app.world.line(),
        "items": items,
        "handoffs": _handoffs(tasks, waiting_on),
        "attention": attention,
    }
