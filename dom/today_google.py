"""Open Google Tasks and the shared calendars the owner chose, for the Today page (0.21). Read only and dashboard only:
no tool, turn note, model or database sees any of it, and Dom's other calendar flows never read these calendars.

`status` answers from local state. `read` asks Google for a bounded amount, keeps the answer in memory for a minute, and
checks the switches, the connection and the choice of calendars again after each wait: what was read under settings that
have since changed is thrown away. Only titles and dates are asked for, never notes, descriptions, places or guests.
The routes that call this are owner-only; nothing here authorizes a caller.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import date, datetime, time as dtime, timedelta
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

from dom.google import CALENDAR_API, FOREGROUND_SECONDS, STALE, SWITCHES, GoogleError, GoogleIntegration, Ticket
from dom.google_tools import _event_time, _events_url

if TYPE_CHECKING:
    from dom.telegram.handlers import App

log = logging.getLogger(__name__)

TASKS_API = "https://tasks.googleapis.com/tasks/v1"
MAX_ITEMS = 15  # rows a source shows
MAX_TASK_LISTS = 10
TASK_PAGES, TASKS_PER_PAGE = 2, 100  # per list
CALENDAR_PAGES, CALENDARS_PER_PAGE = 2, 250
MAX_CHOSEN = 10  # shared calendars read at once
EVENT_PAGES, EVENTS_PER_PAGE = 2, 25  # per calendar
MAX_BYTES = 1_000_000  # one answer from Google
CACHE_SECONDS = 60
TITLE_LIMIT, NAME_LIMIT = 200, 80
READABLE_ROLES = ("reader", "writerWithoutPrivateAccess", "writer", "owner")  # not free/busy only

# The switches each source needs. Events on a chosen calendar are read under Calendar: read events.
SOURCES = {"tasks": ("tasks_read",), "calendars": ("calendar_list", "calendar_read")}
SWITCH_NAMES = {
    "tasks_read": "Google Tasks", "calendar_list": "Shared calendars", "calendar_read": "Calendar: read events",
    "gmail_read": "Gmail: search and read mail",
}
WHERE = "Settings → Services → Google"
CHOOSE = f"Choose calendars to show in {WHERE}."
CHANGED = "Google settings changed while this was being read. Refresh to try again."
FAILED = {
    "tasks": "Couldn't read Google Tasks. Check that the Tasks API is enabled for your Google client, or try again.",
    "calendars": "Couldn't read your shared calendars. Try again.",
}
PARTIAL = {"tasks": "Some tasks couldn't be read.", "calendars": "Some shared calendar events couldn't be read."}


@dataclass(frozen=True)
class _Gate:
    """What a read is allowed under: a ticket per switch and, for calendars, the chosen ids. Equal only while nothing moved."""

    tickets: tuple[Ticket, ...]
    chosen: tuple[str, ...] = ()


@dataclass(frozen=True)
class _Fetched:
    status: str  # ok, partial or failed
    detail: str = ""
    rows: tuple[dict[str, Any], ...] = ()


# ---- the contract ------------------------------------------------------------------------------------------------


async def status(app: App, key: str) -> dict:
    """Whether a source is switched on (`enabled`) and has what it needs (`configured`). Never asks Google."""
    names = _switches(key)
    g = app.google
    state = await g.state()
    connected = state["status"] == "connected"
    configured = connected and all(SWITCHES[name][0] in state["scopes"] for name in names)
    detail = why_not(state, names)
    if key == "calendars" and configured and not await g.shared_calendars():
        configured, detail = False, detail or CHOOSE
    return {"enabled": all(state["switches"][name] for name in names), "configured": configured, "detail": detail}


async def read(app: App, key: str, before_read: Callable[[], Awaitable[None]] | None = None) -> dict:
    """Up to MAX_ITEMS rows of a source: open tasks, or what is left of today and tomorrow on the chosen calendars.

    `before_read` runs before every request and again before anything read is kept; it raises to stop the read."""
    _switches(key)
    g = app.google
    zone = ZoneInfo(app.config.timezone)
    async with g.today_locks.setdefault(key, asyncio.Lock()):  # open tabs share one read of Google
        gate = await _gate(g, key)
        if isinstance(gate, dict):
            g.today_cache.pop(key, None)
            return gate
        now = app.dispatch.now().astimezone(zone)
        stamp = (gate, now.date())
        cached = g.today_cache.get(key)
        if cached is not None and cached[0] == stamp and g.clock() - cached[1] < CACHE_SECONDS:
            fetched = cached[2]
        else:
            fetched = await _fetch(g, key, gate, now, before_read)
            if before_read is not None:
                await before_read()  # a failed request may have been this refusing it
            after = await _gate(g, key)
            if after != gate:
                g.today_cache.pop(key, None)
                return after if isinstance(after, dict) else _result("failed", CHANGED)
            if fetched.status != "failed":
                g.today_cache[key] = (stamp, g.clock(), fetched)
            now = app.dispatch.now().astimezone(zone)
    return _render(key, fetched, now)


# ---- choosing shared calendars (Settings) ------------------------------------------------------------------------


async def choices(app: App) -> dict:
    """The calendars that can be chosen, each by an opaque key, and which are chosen. Asks Google."""
    g = app.google
    ticket, listed, more = await _discover(g)
    chosen = set(await g.shared_calendars())
    if await g.permits(ticket):
        raise GoogleError(STALE)
    return _choices(listed, chosen, more)


async def choose(app: App, keys: list[str]) -> dict:
    """Keep the owner's choice. Only a calendar that is on their list right now can be chosen."""
    g = app.google
    ticket, listed, more = await _discover(g)
    by_key = {_opaque("calendar", calendar_id): calendar_id for calendar_id in listed}
    if any(key not in by_key for key in keys):
        raise GoogleError("One of those calendars is no longer on your list. Reload and choose again.")
    ids = list(dict.fromkeys(by_key[key] for key in keys))
    if len(ids) > MAX_CHOSEN:
        raise GoogleError(f"Choose at most {MAX_CHOSEN} calendars.")
    await g.choose_shared_calendars(ids, ticket)
    g.today_cache.pop("calendars", None)
    return _choices(listed, set(ids), more)


async def _discover(g: GoogleIntegration) -> tuple[Ticket, dict[str, str], bool]:
    if not await g.available("calendar_list"):
        raise GoogleError("Turn on Shared calendars first.")
    ticket = await g.ticket("calendar_list")
    if await g.permits(ticket):
        raise GoogleError(STALE)
    with g.budget(FOREGROUND_SECONDS):
        listed, more = await _listed(g, ticket)
    if await g.permits(ticket):
        raise GoogleError(STALE)
    return ticket, listed, more


def _choices(listed: dict[str, str], chosen: set[str], more: bool) -> dict:
    rows = [
        {"id": _opaque("calendar", calendar_id), "name": name, "selected": calendar_id in chosen}
        for calendar_id, name in sorted(listed.items(), key=lambda item: item[1].casefold())
    ]
    return {"calendars": rows, "more": more, "max": MAX_CHOSEN}


# ---- permission --------------------------------------------------------------------------------------------------


def _switches(key: str) -> tuple[str, ...]:
    if key not in SOURCES:
        raise ValueError("unknown source")
    return SOURCES[key]


def _disconnected(state: dict[str, Any]) -> str:
    return "Google needs you to reconnect." if state["status"] == "needs_reconnect" else "Google is not connected."


def why_not(state: dict[str, Any], names: tuple[str, ...]) -> str:
    """Why Google does not serve these switches now, or "" when it does."""
    return _disconnected(state) if state["status"] != "connected" else _missing(state, names)


def _missing(state: dict[str, Any], names: tuple[str, ...]) -> str:
    """What the owner has to do before a connected Google serves these switches, or "" when nothing."""
    for name in names:
        if SWITCHES[name][0] not in state["scopes"]:
            return f"Press Reconnect to allow for {SWITCH_NAMES[name]} in {WHERE}."
        if not state["switches"][name]:
            return f"Turn on {SWITCH_NAMES[name]} in {WHERE}."
    return ""


async def _gate(g: GoogleIntegration, key: str) -> _Gate | dict:
    """What this source may be read under now, or the answer that says why it may not."""
    names = SOURCES[key]
    state = await g.state()
    if state["status"] != "connected":
        return _result("disconnected", _disconnected(state))
    if missing := _missing(state, names):
        return _result("off", missing)
    tickets = tuple([await g.ticket(name) for name in names])
    chosen = tuple(await g.shared_calendars()) if key == "calendars" else ()
    for ticket in tickets:
        if await g.permits(ticket):
            return _result("failed", CHANGED)
    if key == "calendars" and not chosen:
        return _result("off", CHOOSE)
    return _Gate(tickets, chosen)


# ---- reading Google ----------------------------------------------------------------------------------------------


async def _fetch(
    g: GoogleIntegration, key: str, gate: _Gate, now: datetime, before_read: Callable[[], Awaitable[None]] | None,
) -> _Fetched:
    gate = replace(gate, tickets=tuple(replace(ticket, before_read=before_read) for ticket in gate.tickets))
    try:
        with g.budget(FOREGROUND_SECONDS):
            return await (_tasks(g, gate.tickets[0]) if key == "tasks" else _calendars(g, gate, now))
    except Exception as exc:  # the type only: an exception's text could quote what was read
        log.warning("Today %s unavailable (%s)", key, type(exc).__name__)
        return _Fetched("failed", FAILED[key])


async def _page(g: GoogleIntegration, url: str, params: dict[str, str], ticket: Ticket) -> tuple[list[dict], str | None]:
    data = await g.call("GET", url, params=params, ticket=ticket, max_bytes=MAX_BYTES)
    if not isinstance(data, dict) or not isinstance(data.get("items", []), list):
        raise GoogleError("Google sent an answer Dom could not read.")
    token = data.get("nextPageToken")
    return [item for item in data.get("items", []) if isinstance(item, dict)], token if isinstance(token, str) else None


async def _pages(g: GoogleIntegration, url: str, params: dict[str, str], ticket: Ticket, pages: int) -> tuple[list[dict], bool]:
    """Up to `pages` pages, and whether there was more."""
    items: list[dict] = []
    token = None
    for _ in range(pages):
        page, token = await _page(g, url, {**params, "pageToken": token} if token else params, ticket)
        items += page
        if not token:
            break
    return items, bool(token)


async def _tasks(g: GoogleIntegration, ticket: Ticket) -> _Fetched:
    lists, more_lists = await _pages(
        g, f"{TASKS_API}/users/@me/lists", {"maxResults": str(MAX_TASK_LISTS), "fields": "nextPageToken,items(id,title)"},
        ticket, 1,
    )

    async def open_tasks(entry: dict) -> tuple[list[dict], bool] | None:
        list_id, name = entry.get("id"), _words(entry.get("title"), NAME_LIMIT)
        if not isinstance(list_id, str) or not list_id:
            return None
        try:
            items, more = await _pages(g, f"{TASKS_API}/lists/{quote(list_id, safe='')}/tasks", {
                "maxResults": str(TASKS_PER_PAGE), "showCompleted": "false", "showDeleted": "false", "showHidden": "false",
                "showAssigned": "true", "fields": "nextPageToken,items(id,title,status,due,webViewLink,deleted,hidden)",
            }, ticket, TASK_PAGES)
        except Exception as exc:
            log.info("Today task list skipped (%s)", type(exc).__name__)
            return None
        rows = []
        for item in items:
            if item.get("status") == "completed" or item.get("deleted") or item.get("hidden"):
                continue
            due = item.get("due")
            try:
                # Google keeps only the date of `due`: taken as written, since converting its midnight UTC could move a day.
                day = date.fromisoformat(due[:10]) if due else None
            except (TypeError, ValueError):
                more = True  # a row with a date Dom can't read is left out rather than shown as undated
                continue
            rows.append({
                "id": _opaque("task", list_id, str(item.get("id"))), "title": _words(item.get("title"), TITLE_LIMIT) or "(no title)",
                "list": name, "due": day, "href": _href(item.get("webViewLink")),
            })
        return rows, more

    groups = await asyncio.gather(*(open_tasks(entry) for entry in lists[:MAX_TASK_LISTS]))
    read_ = [group for group in groups if group is not None]
    if groups and not read_:
        return _Fetched("failed", FAILED["tasks"])
    partial = more_lists or len(lists) > MAX_TASK_LISTS or len(read_) < len(groups) or any(more for _, more in read_)
    return _Fetched(
        "partial" if partial else "ok", PARTIAL["tasks"] if partial else "", tuple(row for rows, _ in read_ for row in rows),
    )


async def _listed(g: GoogleIntegration, ticket: Ticket) -> tuple[dict[str, str], bool]:
    """The calendars on the owner's list that may be chosen (id to name), and whether the list went on. Never the
    primary calendar or one Dom made: those are already read elsewhere."""
    mine = {item["id"] for item in await g.own_calendars()}
    entries, more = await _pages(g, f"{CALENDAR_API}/users/me/calendarList", {
        "minAccessRole": "reader", "maxResults": str(CALENDARS_PER_PAGE),
        "fields": "nextPageToken,items(id,summary,summaryOverride,primary,deleted,accessRole)",
    }, ticket, CALENDAR_PAGES)
    return {
        entry["id"]: _words(entry.get("summaryOverride") or entry.get("summary"), NAME_LIMIT) or "Unnamed calendar"
        for entry in entries
        if isinstance(entry.get("id"), str) and entry["id"] and entry["id"] not in mine
        and not entry.get("primary") and not entry.get("deleted") and entry.get("accessRole") in READABLE_ROLES
    }, more


async def _calendars(g: GoogleIntegration, gate: _Gate, now: datetime) -> _Fetched:
    listing, events = gate.tickets
    listed, _ = await _listed(g, listing)
    if await _gate(g, "calendars") != gate:  # nothing is asked of a calendar the settings no longer name
        return _Fetched("failed", CHANGED)
    chosen = [calendar_id for calendar_id in gate.chosen if calendar_id in listed]
    zone = now.tzinfo
    end = datetime.combine(now.date() + timedelta(days=2), dtime.min, zone)

    async def upcoming(calendar_id: str) -> tuple[list[dict], bool] | None:
        try:
            items, more = await _pages(g, _events_url(calendar_id), {
                "singleEvents": "true", "orderBy": "startTime", "timeMin": now.isoformat(), "timeMax": end.isoformat(),
                "maxResults": str(EVENTS_PER_PAGE),
                "fields": "nextPageToken,items(id,iCalUID,summary,start,end,status,htmlLink,attendees(self,responseStatus))",
            }, events, EVENT_PAGES)
        except Exception as exc:
            log.info("Today shared calendar skipped (%s)", type(exc).__name__)
            return None
        rows = []
        for item in items:
            guests = item.get("attendees")
            declined = isinstance(guests, list) and any(
                isinstance(guest, dict) and guest.get("self") and guest.get("responseStatus") == "declined" for guest in guests
            )
            if item.get("status") == "cancelled" or declined:
                continue
            try:
                start, all_day = _event_time(item.get("start"), zone)
                finish, _all_day = _event_time(item.get("end"), zone)
            except (TypeError, ValueError, OverflowError):
                more = True
                continue
            if start < end:
                row = {
                    "id": _opaque("event", str(item.get("id"))),
                    # A private event on someone else's calendar comes without its title.
                    "title": _words(item.get("summary"), TITLE_LIMIT) or "Busy", "calendar": listed[calendar_id],
                    "start": start, "end": finish, "all_day": all_day, "href": _href(item.get("htmlLink")),
                }
                uid = item.get("iCalUID")
                if isinstance(uid, str) and uid:  # the same across calendars and accounts; only its hash is kept
                    row["occurrence_key"] = hashlib.sha256(uid.encode()).hexdigest()[:24]
                rows.append(row)
        return rows, more

    groups = await asyncio.gather(*(upcoming(calendar_id) for calendar_id in chosen))
    read_ = [group for group in groups if group is not None]
    if groups and not read_:
        return _Fetched("failed", FAILED["calendars"])
    partial = len(chosen) < len(gate.chosen) or len(read_) < len(groups) or any(more for _, more in read_)
    return _Fetched("partial" if partial else "ok", PARTIAL["calendars"] if partial else "", _once([row for rows, _ in read_ for row in rows]))


def _once(rows: list[dict]) -> tuple[dict, ...]:
    """One occurrence invited to two chosen calendars shows once. A copy that has its title is kept over a private one."""
    kept: list[dict] = []
    seen: set[object] = set()
    for row in sorted(rows, key=lambda row: row["title"] == "Busy"):
        marks: set[object] = {row["id"]}
        if "occurrence_key" in row:  # with the times: the instances of a repeating event share one UID
            marks.add((row["occurrence_key"], row["start"], row["end"]))
        if not marks & seen:
            kept.append(row)
        seen |= marks
    return tuple(kept)


# ---- the rows ----------------------------------------------------------------------------------------------------


def _result(status_: str, detail: str = "", items: list[dict] | None = None) -> dict:
    return {"status": status_, "detail": detail, "items": items or []}


def _render(key: str, fetched: _Fetched, now: datetime) -> dict:
    """Rows as they stand now: a kept answer still moves from upcoming to now, and drops what has ended."""
    if key == "tasks":
        ordered = sorted(fetched.rows, key=lambda row: _task_order(row["due"], now.date()))
        items = [_task_item(row, now) for row in ordered]
    else:
        ordered = sorted(fetched.rows, key=lambda row: (row["start"], row["title"]))
        items = [_event_item(row, now) for row in ordered if row["end"] > now]
    detail = fetched.detail or (f"Showing {MAX_ITEMS} of {len(items)}." if len(items) > MAX_ITEMS else "")
    return _result(fetched.status, detail, items[:MAX_ITEMS])


def _task_order(due: date | None, today: date) -> tuple[int, int]:
    """Due today and tomorrow first, so a backlog can't push them off the list; then overdue (newest first), later dates
    and undated."""
    if due is None:
        return 3, 0
    days = (due - today).days
    if days < 0:
        return 1, -days
    return (0, days) if days <= 1 else (2, days)


def _task_item(row: dict, now: datetime) -> dict:
    due, today = row["due"], now.date()
    if due is None:
        state, words = "normal", "No due date"
    elif due < today:
        state, words = "overdue", f"Overdue, due {due.strftime('%a %d %b')}"
    elif due == today:
        state, words = "now", "Due today"
    else:
        state, words = "upcoming", "Due tomorrow" if due == today + timedelta(days=1) else f"Due {due.strftime('%a %d %b')}"
    return {
        "id": row["id"], "title": row["title"], "detail": " · ".join(part for part in (words, row["list"]) if part),
        "at": None if due is None else datetime.combine(due, dtime.min, now.tzinfo).isoformat(), "end": None,
        "all_day": due is not None, "href": row["href"], "state": state,
    }


def _event_item(row: dict, now: datetime) -> dict:
    item = {
        "id": row["id"], "title": row["title"], "detail": row["calendar"], "at": row["start"].isoformat(),
        "end": row["end"].isoformat(), "all_day": row["all_day"], "href": row["href"],
        "state": "now" if row["start"] <= now else "upcoming",
    }
    if "occurrence_key" in row:  # for matching against the same occurrence from another source
        item["occurrence_key"] = row["occurrence_key"]
    return item


def _words(value: object, limit: int) -> str:
    return " ".join(value.split())[:limit] if isinstance(value, str) else ""


def _opaque(*parts: str) -> str:
    """A stable id for a row or a choice that does not carry Google's own."""
    return hashlib.sha256("\0".join(parts).encode("utf-8")).hexdigest()[:24]


def _href(value: object) -> str:
    """An https link to Google Tasks or Google Calendar, or ""."""
    if not isinstance(value, str) or len(value) > 2048:
        return ""
    try:
        parts = urlsplit(value)
    except ValueError:
        return ""
    if parts.netloc == "www.google.com" and parts.path.startswith("/calendar/"):  # the older form of an event's link
        parts = parts._replace(netloc="calendar.google.com")
    if parts.scheme != "https" or parts.netloc not in ("tasks.google.com", "calendar.google.com"):
        return ""
    return urlunsplit(parts)
