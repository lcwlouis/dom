"""The dashboard app (served at /app) and the JSON API for its Home page. Every route sits behind the dashboard's auth
middleware in app.py; each other page has its own api_*.py."""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
import subprocess
import tomllib
from datetime import datetime, time, timedelta
from functools import cache
from html import escape
from importlib.metadata import PackageNotFoundError, version as package_version
from pathlib import Path
from typing import TYPE_CHECKING, Literal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, Response

from dom import traits
from dom.google_tools import event_key, next_calendar_events
from dom.models import media_label
from dom.presence import parse_habits
from dom.web import APP_INDEX, NOT_BUILT
from dom.web.assets import page_hint
from dom.web.home_presence import home_habits, preview as _preview, surfacing, upcoming_row, when as _when
from dom.noticings import format_card
from dom.review import noticing_revision
from dom.web.shared import owner_app, presence_line, presence_rows
from dom.web import day, owner_queue

if TYPE_CHECKING:
    from dom.telegram.handlers import App

router = APIRouter()
log = logging.getLogger(__name__)
GUARDED_GETS = {"/api/home", "/api/home/calendar"}
NOT_BUILT_PAGE = (  # no inline style or script: Dom's CSP allows 'self' only
    '<!doctype html><html lang="en"><meta charset="utf-8"><title>Dashboard not built</title>'
    f"<h1>Dashboard not built</h1><p>{escape(NOT_BUILT)}</p></html>"
)
Activity = Literal["idle", "replying", "desktop", "job", "asleep"]
Tone = Literal["live", "waiting", "idle", "rest"]


def _greeting(now: datetime) -> str:
    if 5 <= now.hour < 12:
        return "Good morning"
    if 12 <= now.hour < 18:
        return "Good afternoon"
    return "Good evening"


def _local(stamp: str, tz: ZoneInfo) -> datetime:
    return datetime.fromisoformat(stamp).astimezone(tz)


def activity(*, replying: bool, desktop_task: bool, presence: str, job: bool = False) -> Activity:
    """What the Orbit's pose shows, on Home and in the shell: a turn in flight wins, then a desktop task, then a
    scheduled job, then sleep. Every input is live state (the dispatcher's turn slots, the active desktop tasks, the
    job generating now, presence), never a timer, so a crash can't leave the pose claiming work."""
    if replying:
        return "replying"
    if desktop_task:
        return "desktop"
    if job:
        return "job"
    return "asleep" if presence == "asleep" else "idle"


async def status(app: App, waiting: int, automatic: int = 0) -> dict:
    """Dom right now, for the status pill and the Orbit pose on every page (`/api/shell`), in Dom's words.

    `activity` is the pose, `line` what the pill says, `tone` how it looks (live work, something waiting for the
    owner, idle and awake, or resting: asleep or away), `href` where a tap goes. Work wins over waiting, and waiting
    over presence; the pose adds its own amber dot for waiting, so neither hides the other. Presence is Dom's across
    his chats, as on Home (`presence_rows`, `presence_line`)."""
    tz = ZoneInfo(app.config.timezone)
    now = app.dispatch.now().astimezone(tz)
    habits = home_habits(app)
    rows = await presence_rows(app, habits=habits if habits is not None else parse_habits(""))
    state, _, _ = presence_line(rows, now)
    desktop_tasks = await day.live_desktop_tasks(app)
    job = app.scheduled.current
    pose = activity(replying=app.dispatch.turn_running(), desktop_task=bool(desktop_tasks), presence=state, job=job is not None)
    line: str
    tone: Tone
    if pose == "replying":
        chat = next((row for row in rows if app.dispatch.turn_running(row["id"])), None)
        dm = chat is not None and chat["scope"] == "owner_dm"
        line, tone = "typing…" if dm else f"replying in {chat['title']}" if chat else "replying…", "live"
        href = f"/app?chat={chat['id']}" if chat is not None and not dm else "/app"  # the chat itself, in Chat
    elif pose == "desktop":
        task = desktop_tasks[0]
        if task["status"] == "waiting_owner":
            line, tone = "the desktop task needs you", "waiting"
        else:
            line, tone = f"on the desktop · {_preview(task['brief'], 60)}", "live"
        href = "/app/work"
    elif pose == "job":
        line, tone, href = f"running a job · {_preview(job or '', 60)}", "live", "/app/work/jobs"
    elif waiting:
        line, tone, href = owner_queue.describe(waiting, automatic), "waiting", "/app/waiting"  # a send that goes by itself asks for nothing
    elif automatic:
        line, tone, href = owner_queue.describe(0, automatic), "idle", "/app/waiting"
    else:
        # The same chat presence_line names: the first one online, else the soonest to wake or come back.
        timed = [row for row in rows if row["state"] == state and row["until"]]
        until = (timed[0] if state == "online" else min(timed, key=lambda row: row["until"]))["when"] if timed else ""
        word = {"online": "online", "asleep": "asleep", "offline": "away"}[state]
        line = f"{word} till {until}" if until else word
        tone, href = ("idle" if state == "online" else "rest"), "/app/today"
    return {"activity": pose, "presence": state, "line": line, "tone": tone, "href": href}


async def chat_summary(app: App, rows: list[dict], now: datetime, *, queue: dict, vibe: traits.Vibe) -> dict:
    """The DM panel, also part of Today. Only a turn in the owner's DM counts as replying here."""
    state, title, detail = presence_line([row for row in rows if row["scope"] == "owner_dm"], now)
    tasks = await day.live_desktop_tasks(app)
    task = {"brief": tasks[0]["brief"], "status": tasks[0]["status"]} if tasks else None
    return {
        "dm_presence": {"state": state, "title": title, "detail": detail},
        "dm_activity": activity(
            replying=app.dispatch.turn_running(app.owner_id), desktop_task=bool(tasks),
            presence=state, job=app.scheduled.current is not None,
        ),
        "vibe": {"mode": vibe.mode, "title": vibe.preset.title if vibe.preset else ""},
        "desktop": {"enabled": app.desktop_worker is not None, "task": task},
        "waiting": queue,
    }


async def home(app: App) -> dict:
    tz = ZoneInfo(app.config.timezone)
    now = app.dispatch.now().astimezone(tz)
    habits = home_habits(app)
    rows = await presence_rows(app, habits=habits if habits is not None else parse_habits(""))
    state, title, detail = presence_line(rows, now)
    vibe = await traits.vibe(app.home, app.store, now)
    start = datetime.combine(now.date(), time.min, tz)
    turns, replies = await app.store.turn_counts(start, start + timedelta(days=1))
    _, spent = await app.dispatch.usage.today(tz)
    active = await app.dispatch.reminders.active()
    reminders = [row for row in active if not row.get("undeliverable")]
    titles = {str(row["id"]): row["title"] for row in rows}
    pending_noticings = await app.noticings.pending(limit=None)  # all: the count is true and older nights fold open
    active_goals = await app.goals.active()
    queue = await owner_queue.read(app, summaries=True, handoffs=True)
    sending, waiting_on = queue.pop("sending"), queue.pop("handoffs")
    summary = await chat_summary(app, rows, now, queue=queue, vibe=vibe)
    desktop = summary["desktop"]["task"]
    replying = app.dispatch.turn_running()
    job = app.scheduled.current is not None
    estimated = await app.dispatch.usage.today_estimated(tz)
    items, memory_failed = await surfacing(
        app, start, now, rows, desktop, replying, reminders, active_goals, sending, spent, estimated, habits,
    )
    return {
        "now": {"greeting": _greeting(now), "date": f"{now:%A} {now.day} {now:%b}", "clock": f"{now:%H:%M}", "iso": now.isoformat(timespec="seconds")},
        "presence": {"state": state, "title": title, "detail": detail},
        **summary,
        "provider_budget": await app.dispatch.provider_budget_status(),
        "activity": activity(replying=replying, desktop_task=bool(desktop), presence=state, job=job),
        "surfacing": items,
        "memory_failed": memory_failed,
        "daily_cap_reached": 0 < app.config.daily_spend_cap_usd <= spent,
        "vibe": {
            **summary["vibe"],
            "description": vibe.preset.description if vibe.preset else "",
            "reason": vibe.reason,
            "since": _when(vibe.since.astimezone(tz), now) if vibe.since else "",
            # the last week's picks; today's is the card's headline, so it is not repeated in the strip
            "history": [
                {"day": f"{at:%a} {at.day}", "title": pick["title"], "mood": pick["mood"], "source": pick["source"]}
                for pick in await traits.pick_history(app.home, app.store, now)
                if (at := pick["since"].astimezone(tz)) and not (vibe.mode == "auto" and pick["since"] == vibe.since)
            ],
            "notice": (
                "Your Classic preset lists no moods, so Dom picks it when nothing else suits and now and then at random. "
                "One tap adds a moods line (calm, content, relaxed, thoughtful) and leaves the rest of the file as it is."
            ) if vibe.mode == "auto" and traits.classic_without_moods(app.home) else "",
        },
        "today": {
            # Match Agenda, including active reminders whose previous delivery failed.
            "overdue": sum(datetime.fromisoformat(row["due_at"]) < now for row in active),
            "turns": turns, "replies": replies, "spend": round(spent, 4), "spend_estimated": estimated, "cap": app.config.daily_spend_cap_usd,
            "hourly": await app.store.hourly_message_counts(tz=tz, now=now),
            "next_reminder": {
                "when": _when(_local(reminders[0]["due_at"], tz), now), "text": reminders[0]["text"],
            } if reminders else None,
        },
        "recent": [
            {"chat": titles[row["chat_id"]], "at": _when(_local(row["created_at"], tz), now),
             # the owner's DM in full; another chat's media Dom made as its kind only, never its script (as Chats and Talk)
             "text": _preview(row["text"]) if row["chat_id"] == str(app.owner_id) else _line(SimpleNamespace(**row))}
            for row in await app.store.recent_replies(3) if row["chat_id"] in titles
        ],
        "for_you": {
            "count": len(pending_noticings),
            "items": [
                {
                    "id": item["public_id"], "kind": item["kind"], "title": item["title"], "revision": noticing_revision(item),
                    "body": format_card(item), "source_label": item["source_label"], "created_at": item["created_at"],
                }
                for item in pending_noticings  # newest first: the card shows the latest night and folds the rest
            ],
        },
        "goals": {"active_count": len(active_goals)},
        "day": await day.read(
            app, now, reminders=active, goals=active_goals, sending=sending, waiting_on=waiting_on, memory_failed=memory_failed,
        ),
    }


def _line(row) -> str:
    """A message in a chat that isn't the owner's DM, as one line (Chats, Talk opened on another chat, Home and search).
    Media Dom made shows only its kind (`[voice]`), never its script or scene."""
    return media_label(row.role, row.media_json) or _preview(row.text)


@router.get("/api/home")
async def home_api(request: Request) -> dict:
    app: App = request.app.state.dom
    if app.owner_id is None:
        return {"setup": True}
    return {"setup": False, **await home(app)}


@router.get("/api/home/calendar")
async def home_calendar_api(request: Request, limit: int = Query(3, ge=1, le=20)) -> dict:
    """Separate from Home's local refresh so Google cannot hold up the page."""
    app = owner_app(request)
    now = app.dispatch.now().astimezone(ZoneInfo(app.config.timezone))
    try:
        result = await next_calendar_events(app.google, now, limit)
    except Exception as exc:
        log.warning("Home calendar unavailable (%s)", type(exc).__name__)
        result = {"status": "failed", "items": [], "failed": 1}
    status = result["status"]
    reasons = {
        "ok": "", "off": "Calendar Read is off.", "disconnected": "Google Calendar is disconnected.",
        "failed": "Couldn't read Google Calendar.",
        "partial": "One calendar couldn't be read." if result["failed"] == 1 else (
            "Some calendars couldn't be read." if result["failed"] else "Calendar results are incomplete."
        ),
    }
    events = []
    for item in result["items"]:
        row = upcoming_row(
            item["start"], now, "calendar", item["title"],
            ("Today" if item["start"].date() <= now.date() else "Tomorrow") + " · all day" if item["all_day"] else "",
        ) | {"end": item["end"].isoformat(), "all_day": item["all_day"]}
        if isinstance(item["id"], str) and item["id"]:
            row["event_key"] = event_key(f"{item['calendar_id']}/{item['id']}")
        if "occurrence_key" in item:
            row["occurrence_key"] = item["occurrence_key"]
        events.append(row)
    return {
        "status": status, "reason": reasons[status], "scope": "primary + Dom's calendars", "days": 2,
        "now": now.isoformat(), "timezone": app.config.timezone, "more": result.get("more", False), "events": events,
    }


@cache
def running_version() -> str:
    """The release Dom runs. A git checkout (a development copy) reads the version being built from pyproject.toml,
    marks it a pre-release unless HEAD carries that release's tag, and adds the commit. Read once."""
    try:
        release = f"v{package_version('dom')}"
    except PackageNotFoundError:
        release = "unknown version"
    root = Path(__file__).resolve().parents[2]
    if not (root / ".git").exists():
        return release
    try:
        release = f"v{tomllib.loads((root / 'pyproject.toml').read_text())['project']['version']}"
    except (OSError, ValueError, KeyError, TypeError):
        pass

    def git(*args: str) -> str:
        try:
            return subprocess.run(
                ["git", "-C", str(root), *args], capture_output=True, text=True, timeout=2, check=True,
            ).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            return ""

    if release.startswith("v") and release not in git("tag", "--points-at", "HEAD").split():
        release += " pre-release"
    commit = git("rev-parse", "--short", "HEAD")
    return f"{release} · {commit}" if commit else release


@router.get("/api/shell")
async def shell_api(request: Request) -> dict:
    """What the navigation shows on every page: how many things wait for the owner's yes or no, Dom's status for the
    pill and the Orbit's pose (`status`; null before Dom is claimed), and the version. Owner-only, like every route."""
    app: App = request.app.state.dom
    auth = request.app.state.auth
    waiting_count = 0
    now = None
    if app.owner_id is not None:
        queue = await owner_queue.read(app)
        waiting_count = queue["count"]
        now = await status(app, queue["decisions"], queue["automatic_sends"])
    else:
        queue = {"count": 0, "decisions": 0, "automatic_sends": 0, "as_of": None}
    from dom.memory.service import ready as memory_layered

    return {
        "waiting": waiting_count,
        "queue": queue,
        "memory_layered": app.owner_id is not None and await memory_layered(app),
        "carried": app.owner_id is not None and (
            app.config.active_context.mode != "off"
            or await app.store.pac_read(lambda conn: conn.execute("SELECT 1 FROM pac_history LIMIT 1").fetchone() is not None)
        ),
        # Signed in with a sign-in link's cookie this dashboard still takes: the Access page offers Sign out.
        "session": auth is not None and await auth.signed_in(request),
        "status": now,
        "version": await asyncio.to_thread(running_version),
    }


@router.api_route("/app", methods=["GET", "HEAD"])
@router.api_route("/app/{path:path}", methods=["GET", "HEAD"])
async def new_app(path: str = "") -> Response:
    """The Svelte app routes in the browser; every /app page path gets the same built page. A missing file
    (a path ending in an extension) is a 404, not the page, so a broken asset link fails plainly. A checkout
    without the build gets a plain page that says how to build it."""
    if "." in path.rsplit("/", 1)[-1]:
        raise HTTPException(status_code=404)
    if not APP_INDEX.is_file():
        return HTMLResponse(NOT_BUILT_PAGE, status_code=503)
    return FileResponse(APP_INDEX, media_type="text/html", headers=await asyncio.to_thread(page_hint, APP_INDEX, path))
