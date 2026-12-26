"""Tests for 0.21: Google Tasks and chosen shared calendars for the Today page. No network: Google is the httpx
MockTransport of test_google.py, with the Tasks and calendar list endpoints added."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from datetime import timedelta
from urllib.parse import parse_qs, unquote, urlsplit

import httpx
import pytest

from dom import capabilities, today_google
from dom.google import BASE_SCOPES, SCOPE_CALENDAR_LIST, SCOPE_TASKS_READ, SCOPES
from dom.tools import enabled_tools
from test_google import (  # noqa: F401  (setup is a fixture)
    DOM_CAL, FakeGoogle, HEADERS, OWNER, connect, database_text, event, names, ready, setup,
)

PARTNER, HOLIDAYS, BUSY_ONLY = "partner.person@example.org", "en.holidays#holiday@group.v.calendar.example.org", "freebusy@example.org"
NOTE = "NOTES-CANARY-never-shown"
PREFIX = "/api/integrations/google/shared-calendars"
BOTH = ("tasks_read", "calendar_list", "calendar_read")


class TodayGoogle(FakeGoogle):
    """FakeGoogle with task lists, the calendar list and events per calendar."""

    def __init__(self) -> None:
        super().__init__()
        self.task_lists: dict[str, tuple[str, list[dict]]] = {}  # id -> (title, tasks)
        self.listed: list[dict] = [
            {"id": "owner@example.org", "summary": "owner@example.org", "primary": True, "accessRole": "owner"},
            {"id": PARTNER, "summary": PARTNER, "summaryOverride": "Partner", "accessRole": "reader"},
            {"id": HOLIDAYS, "summary": "Holidays", "accessRole": "reader"},
            {"id": BUSY_ONLY, "summary": "Busy only", "accessRole": "freeBusyReader"},
            {"id": DOM_CAL, "summary": "Dom - Test", "accessRole": "owner"},
        ]
        self.events_by: dict[str, list[dict]] = {}
        self.broken: set[str] = set()  # a task list or calendar id that answers 403
        self.pauses: dict[str, tuple[asyncio.Event, asyncio.Event]] = {}  # path ending -> (arrived, release)

    async def handle(self, request: httpx.Request) -> httpx.Response:
        response = await super().handle(request)
        for ending in list(self.pauses):
            if request.url.path.endswith(ending):
                arrived, release = self.pauses.pop(ending)
                arrived.set()
                await release.wait()
        return response

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = unquote(request.url.path)
        if request.url.host == "tasks.googleapis.com":
            self.requests.append(request)
            if path.endswith("/users/@me/lists"):
                return httpx.Response(200, json={"items": [{"id": key, "title": title} for key, (title, _) in self.task_lists.items()]})
            list_id = path.split("/lists/")[1].split("/")[0]
            if list_id in self.broken:
                return httpx.Response(403, json={"error": {"message": NOTE}})
            return httpx.Response(200, json={"items": self.task_lists[list_id][1]})
        if path.endswith("/users/me/calendarList"):
            self.requests.append(request)
            return httpx.Response(200, json={"items": self.listed})
        if request.method == "GET" and path.endswith("/events"):
            calendar_id = path.split("/calendars/")[1].removesuffix("/events")
            if calendar_id in self.events_by or calendar_id in self.broken:
                self.requests.append(request)
                if calendar_id in self.broken:
                    return httpx.Response(403, json={"error": {"message": NOTE}})
                return httpx.Response(200, json={"items": self.events_by[calendar_id]})
        return super().__call__(request)

    def to(self, host_or_path: str) -> list[httpx.Request]:
        return [request for request in self.requests if host_or_path in unquote(str(request.url))]


@pytest.fixture(autouse=True)
def today_fake(monkeypatch):
    monkeypatch.setattr("test_google.FakeGoogle", TodayGoogle)


def task(task_id: str, title: str, due: str | None = None, **extra) -> dict:
    return {"id": task_id, "title": title, "status": "needsAction", "notes": NOTE, **({"due": f"{due}T00:00:00.000Z"} if due else {}), **extra}


async def opened(setup, *on: str):
    return await ready(setup, *on, scope=" ".join(SCOPES))


async def chosen(setup, *ids: str):
    app, fake, client = await opened(setup, *BOTH)
    listed = await today_google.choices(app)
    keys = {row["name"]: row["id"] for row in listed["calendars"]}
    await today_google.choose(app, [keys[{PARTNER: "Partner", HOLIDAYS: "Holidays"}[item]] for item in ids])
    fake.requests.clear()
    return app, fake, client


def later(app, seconds: float = today_google.CACHE_SECONDS + 1) -> None:
    moment = app.google.clock() + seconds
    app.google.clock = lambda: moment


# ---- the scopes are optional -------------------------------------------------------------------------------------


async def test_the_new_scopes_are_asked_for_only_by_name_and_granting_turns_nothing_on(setup):
    app, fake, client = setup()

    async def asked(also: list[str]) -> set[str]:
        url = (await client.post("/api/integrations/google/connect", headers=HEADERS, json={"also": also})).json()["url"]
        return set(parse_qs(urlsplit(url).query)["scope"][0].split())

    assert SCOPE_TASKS_READ == "https://www.googleapis.com/auth/tasks.readonly"
    assert SCOPE_CALENDAR_LIST == "https://www.googleapis.com/auth/calendar.calendarlist.readonly"
    assert await asked([]) == set(BASE_SCOPES) and not {SCOPE_TASKS_READ, SCOPE_CALENDAR_LIST} & set(BASE_SCOPES)
    assert await asked(["tasks_read"]) == {*BASE_SCOPES, SCOPE_TASKS_READ}
    assert await asked(["calendar_list"]) == {*BASE_SCOPES, SCOPE_CALENDAR_LIST}
    app, fake, client = await opened(setup)
    view = await app.google.view()
    rows = {row["id"]: row for row in view["switches"]}
    assert all(rows[name]["granted"] and rows[name]["extra"] and not rows[name]["on"] for name in ("tasks_read", "calendar_list"))
    for key in ("tasks", "calendars"):
        assert (await today_google.read(app, key))["status"] == "off"
    assert not fake.to("tasks.googleapis.com") and not fake.to("calendarList") and not fake.to("/events")


async def test_an_existing_connection_keeps_everything_and_is_only_offered_a_reconnect(setup):
    app, fake, client = await ready(setup, "calendar_read", "gmail_read")  # the base scopes only, as before 0.21
    assert await app.google.available("calendar_read") and await app.google.available("gmail_read")
    for key in ("tasks", "calendars"):
        state = await today_google.status(app, key)
        assert state["enabled"] is False and state["configured"] is False and "Reconnect to allow" in state["detail"]
        assert (await today_google.read(app, key))["status"] == "off"
    for name in ("tasks_read", "calendar_list"):
        with pytest.raises(ValueError):
            await app.google.set_switch(name, True)
    assert not fake.to("tasks.googleapis.com") and not fake.to("calendarList")
    assert (await app.google.state())["status"] == "connected"


async def test_status_never_asks_google_and_says_what_is_missing(setup):
    app, fake, client = setup()
    assert await today_google.status(app, "tasks") == {"enabled": False, "configured": False, "detail": "Google is not connected."}
    assert await today_google.read(app, "tasks") == {"status": "disconnected", "detail": "Google is not connected.", "items": []}
    app, fake, client = await opened(setup, *BOTH)
    before = len(fake.requests)
    assert await today_google.status(app, "tasks") == {"enabled": True, "configured": True, "detail": ""}
    state = await today_google.status(app, "calendars")
    assert state["enabled"] is True and state["configured"] is False and "Choose calendars" in state["detail"]
    assert len(fake.requests) == before
    with pytest.raises(ValueError):
        await today_google.status(app, "mail")
    with pytest.raises(ValueError):
        await today_google.read(app, "mail")


# ---- tasks -------------------------------------------------------------------------------------------------------


async def test_open_tasks_keep_their_date_in_any_timezone_and_carry_no_private_text(setup):
    app, fake, client = await opened(setup, "tasks_read")
    app.config = app.config.model_copy(update={"timezone": "America/Los_Angeles"})  # 2026-01-01 04:00 there
    fake.task_lists = {"list-private-id": ("Home", [
        task("t-none", "Someday", webViewLink="https://evil.example.org/x"),
        task("t-next", "Later", "2026-01-05"),
        task("t-today", "  Water\n plants ", "2026-01-01", webViewLink="https://tasks.google.com/task/abc",
             links=[{"type": "email", "link": "https://mail.example.org/" + NOTE}]),
        task("t-old", "Renew pass", "2025-12-30", webViewLink="http://tasks.google.com/task/def"),
        task("t-done", "Done", "2026-01-01", status="completed"),
        task("t-hidden", "Cleared", "2026-01-01", hidden=True),
        task("t-gone", "Deleted", "2026-01-01", deleted=True),
    ])}
    result = await today_google.read(app, "tasks")
    assert result["status"] == "ok" and result["detail"] == ""
    assert [(row["title"], row["state"], row["at"], row["all_day"]) for row in result["items"]] == [
        ("Water plants", "now", "2026-01-01T00:00:00-08:00", True),
        ("Renew pass", "overdue", "2025-12-30T00:00:00-08:00", True),
        ("Later", "upcoming", "2026-01-05T00:00:00-08:00", True),
        ("Someday", "normal", None, False),
    ]
    assert [row["href"] for row in result["items"]] == ["https://tasks.google.com/task/abc", "", "", ""]
    assert result["items"][0]["detail"] == "Due today · Home" and result["items"][0]["end"] is None
    text = json.dumps(result)
    assert NOTE not in text and "t-today" not in text and "list-private-id" not in text
    assert len({row["id"] for row in result["items"]}) == 4
    asked = fake.to("/tasks?")[0]
    assert asked.url.params["showCompleted"] == "false" and asked.url.params["showHidden"] == "false"
    assert "notes" not in asked.url.params["fields"] and "links" not in asked.url.params["fields"].replace("webViewLink", "")
    assert all(request.method == "GET" for request in fake.to("tasks.googleapis.com"))
    assert NOTE not in database_text(app) and "Water plants" not in database_text(app)


async def test_tasks_are_capped_and_a_list_that_fails_makes_the_answer_partial(setup, caplog):
    app, fake, client = await opened(setup, "tasks_read")
    fake.task_lists = {"a": ("A", [task(f"t{n}", f"Task {n}", "2026-01-02") for n in range(20)])}
    full = await today_google.read(app, "tasks")
    assert full["status"] == "ok" and len(full["items"]) == 15 and full["detail"] == "Showing 15 of 20."
    fake.task_lists["b"] = ("B", [task("u", "Other")])
    fake.broken = {"b"}
    later(app)
    partial = await today_google.read(app, "tasks")
    assert partial["status"] == "partial" and len(partial["items"]) == 15 and NOTE not in json.dumps(partial)
    fake.broken = {"a", "b"}
    later(app)
    failed = await today_google.read(app, "tasks")
    assert failed["status"] == "failed" and failed["items"] == [] and NOTE not in json.dumps(failed)
    assert NOTE not in caplog.text and "Task 1" not in caplog.text
    fake.broken = set()
    assert (await today_google.read(app, "tasks"))["status"] == "ok"  # a failure is not kept


async def test_a_backlog_of_overdue_tasks_never_hides_today_or_tomorrow(setup):
    app, fake, client = await opened(setup, "tasks_read")
    backlog = [task(f"old{n}", f"Old {n}", f"2025-12-{n:02d}") for n in range(1, 21)]
    fake.task_lists = {"a": ("A", [
        *backlog, task("none", "Undated"), task("far", "Next week", "2026-01-08"), task("tomorrow", "Tomorrow", "2026-01-02"),
        task("today", "Today", "2026-01-01"),
    ])}
    result = await today_google.read(app, "tasks")
    titles = [row["title"] for row in result["items"]]
    assert titles == ["Today", "Tomorrow", *(f"Old {n}" for n in range(20, 7, -1))]  # then overdue, newest first
    assert result["status"] == "ok" and result["detail"] == "Showing 15 of 24."
    fake.task_lists = {"a": ("A", [backlog[0], task("none", "Undated"), task("far", "Next week", "2026-01-08"), backlog[1]])}
    later(app)
    result = await today_google.read(app, "tasks")
    assert [row["title"] for row in result["items"]] == ["Old 2", "Old 1", "Next week", "Undated"] and result["detail"] == ""


# ---- shared calendars: choosing ----------------------------------------------------------------------------------


async def test_only_listed_shared_calendars_can_be_chosen_and_the_choice_is_encrypted(setup):
    app, fake, client = await opened(setup, *BOTH)
    await app.google.keep_calendar(DOM_CAL, "Dom - Test")
    assert (await client.get(PREFIX)).status_code == 403 and (await client.post(PREFIX, json={"ids": []})).status_code == 403
    listed = (await client.get(PREFIX, headers=HEADERS)).json()
    assert [(row["name"], row["selected"]) for row in listed["calendars"]] == [("Holidays", False), ("Partner", False)]
    assert PARTNER not in json.dumps(listed) and listed["max"] == 10 and listed["more"] is False
    assert fake.to("calendarList")[0].url.params["minAccessRole"] == "reader"
    assert (await today_google.read(app, "calendars"))["status"] == "off"  # listing chooses nothing
    keys = {row["name"]: row["id"] for row in listed["calendars"]}
    for bad in ({"ids": ["primary"]}, {"ids": [PARTNER]}, {"ids": [keys["Partner"]], "more": 1}, {"ids": ["x"] * 11}):
        assert (await client.post(PREFIX, headers=HEADERS, json=bad)).status_code in (400, 409, 422)
    assert await app.google.shared_calendars() == []
    saved = (await client.post(PREFIX, headers=HEADERS, json={"ids": [keys["Partner"]]})).json()
    assert [row["selected"] for row in saved["calendars"]] == [False, True]
    assert await app.google.shared_calendars() == [PARTNER] and PARTNER not in database_text(app)
    assert (await today_google.status(app, "calendars"))["configured"] is True


async def test_choosing_needs_the_switch_and_is_refused_if_it_moves_while_google_is_asked(setup):
    app, fake, client = await opened(setup, "calendar_read")
    assert (await client.get(PREFIX, headers=HEADERS)).status_code == 409 and not fake.to("calendarList")
    await app.google.set_switch("calendar_list", True)
    key = (await today_google.choices(app))["calendars"][0]["id"]
    arrived, release = fake.pauses["/calendarList"] = (asyncio.Event(), asyncio.Event())
    saving = asyncio.create_task(today_google.choose(app, [key]))
    await arrived.wait()
    await app.google.set_switch("calendar_list", False)
    release.set()
    with pytest.raises(Exception, match="switched off"):
        await saving
    assert await app.google.shared_calendars() == []


# ---- shared calendars: reading -----------------------------------------------------------------------------------


async def test_today_and_tomorrow_on_the_chosen_calendars_only(setup):
    app, fake, client = await chosen(setup, PARTNER)
    fake.events_by = {PARTNER: [
        event("running", "Workshop", "2026-01-01T11:00:00Z", "2026-01-01T13:00:00Z",
              htmlLink="https://www.google.com/calendar/event?eid=abc", description=NOTE, location=NOTE),
        {"id": "trip", "start": {"date": "2026-01-02"}, "end": {"date": "2026-01-03"}, "htmlLink": "javascript:alert(1)"},
        event("over", "Ended", "2026-01-01T09:00:00Z", "2026-01-01T10:00:00Z"),
        event("beyond", "Day after", "2026-01-03T00:00:00Z", "2026-01-03T01:00:00Z"),
        event("gone", "Cancelled", "2026-01-01T15:00:00Z", "2026-01-01T16:00:00Z", status="cancelled"),
        event("no", "Declined", "2026-01-01T15:00:00Z", "2026-01-01T16:00:00Z", attendees=()) | {
            "attendees": [{"self": True, "responseStatus": "declined"}]},
    ], HOLIDAYS: [event("h", "Not chosen", "2026-01-01T15:00:00Z", "2026-01-01T16:00:00Z")]}
    result = await today_google.read(app, "calendars")
    assert result["status"] == "ok"
    assert [(row["title"], row["detail"], row["state"], row["at"], row["end"], row["all_day"]) for row in result["items"]] == [
        ("Workshop", "Partner", "now", "2026-01-01T11:00:00+00:00", "2026-01-01T13:00:00+00:00", False),
        ("Busy", "Partner", "upcoming", "2026-01-02T00:00:00+00:00", "2026-01-03T00:00:00+00:00", True),
    ]
    assert [row["href"] for row in result["items"]] == ["https://calendar.google.com/calendar/event?eid=abc", ""]
    text = json.dumps(result)
    assert NOTE not in text and PARTNER not in text and '"running"' not in text
    [read] = fake.to("/events")
    assert read.method == "GET" and f"/calendars/{PARTNER}/" in unquote(str(read.url))
    assert read.url.params["timeMin"] == "2026-01-01T12:00:00+00:00" and read.url.params["timeMax"] == "2026-01-03T00:00:00+00:00"
    assert "description" not in read.url.params["fields"] and "location" not in read.url.params["fields"]
    assert "Workshop" not in database_text(app)


async def test_an_occurrence_on_two_chosen_calendars_shows_once_and_its_uid_stays_private(setup):
    app, fake, client = await chosen(setup, PARTNER, HOLIDAYS)
    uid, private = "meeting-uid-canary@example.org", "private-uid-canary@example.org"
    fake.events_by = {
        PARTNER: [
            event("mine", "Planning", "2026-01-01T15:00:00Z", "2026-01-01T16:00:00Z", iCalUID=uid),
            event("week1", "Weekly", "2026-01-01T17:00:00Z", "2026-01-01T18:00:00Z", iCalUID="weekly"),
            {"id": "hidden", "iCalUID": private, "start": {"dateTime": "2026-01-01T19:00:00Z"},
             "end": {"dateTime": "2026-01-01T20:00:00Z"}},
            event("plain", "No UID", "2026-01-01T21:00:00Z", "2026-01-01T22:00:00Z"),
        ],
        HOLIDAYS: [
            event("theirs", "Planning", "2026-01-01T23:00:00+08:00", "2026-01-02T00:00:00+08:00", iCalUID=uid),
            event("week2", "Weekly", "2026-01-02T17:00:00Z", "2026-01-02T18:00:00Z", iCalUID="weekly"),
            event("shown", "Review", "2026-01-01T19:00:00Z", "2026-01-01T20:00:00Z", iCalUID=private),
        ],
    }
    result = await today_google.read(app, "calendars")
    assert [row["title"] for row in result["items"]] == ["Planning", "Weekly", "Review", "No UID", "Weekly"]
    assert result["items"][0]["occurrence_key"] == hashlib.sha256(uid.encode()).hexdigest()[:24]
    assert result["items"][1]["occurrence_key"] == result["items"][4]["occurrence_key"]
    assert "occurrence_key" not in result["items"][3]
    assert "uid-canary" not in json.dumps(result) and "uid-canary" not in repr(app.google.today_cache)
    assert "iCalUID" in fake.to("/events")[0].url.params["fields"]


async def test_a_calendar_that_left_the_list_or_fails_is_partial_and_its_id_stays_out_of_the_log(setup, caplog):
    app, fake, client = await chosen(setup, PARTNER, HOLIDAYS)
    caplog.set_level(logging.DEBUG, logger="dom")
    fake.events_by = {HOLIDAYS: [event("h", "Holiday", "2026-01-02T00:00:00Z", "2026-01-02T23:00:00Z")]}
    fake.broken = {PARTNER}
    result = await today_google.read(app, "calendars")
    assert result["status"] == "partial" and [row["title"] for row in result["items"]] == ["Holiday"]
    assert "partner.person" not in caplog.text and "/calendars/*/events" in caplog.text and NOTE not in caplog.text
    fake.broken = set()
    fake.listed = [row for row in fake.listed if row["id"] != PARTNER]
    fake.requests.clear()
    later(app)
    result = await today_google.read(app, "calendars")
    assert result["status"] == "partial" and not fake.to(PARTNER)


async def test_dom_s_own_calendar_reads_never_touch_the_chosen_calendars(setup):
    app, fake, client = await chosen(setup, PARTNER, HOLIDAYS)
    await app.google.keep_calendar(DOM_CAL, "Dom - Test")
    assert (await client.get("/api/home/calendar", headers=HEADERS)).status_code == 200
    await app.google.turn_note("owner_dm", OWNER)
    await app.google._agenda_refresh
    assert fake.to("/events") and not fake.to(PARTNER) and not fake.to("holidays") and not fake.to("calendarList")


# ---- nothing model-facing -----------------------------------------------------------------------------------------


async def test_no_tool_prompt_line_or_owner_event_knows_about_the_new_permissions(setup):
    app, fake, client = await opened(setup)
    before = names(await enabled_tools(app, "owner_dm"))
    for name in ("tasks_read", "calendar_list"):
        await app.google.set_switch(name, True)
    assert names(await enabled_tools(app, "owner_dm")) == before
    line = await capabilities.google_line(app)
    assert "task" not in line.lower() and "shared" not in line.lower()
    events = [m.text for m in await app.store.get_recent_chat_window(str(OWNER), 20) if m.role == "event"]
    assert len(events) == 1 and events[0].startswith("Connected Google (")  # the two switches recorded nothing
    assert "tasks" not in events[0] and "calendarlist" not in events[0] and "calendar.events" in events[0]
    await app.google.set_switch("gmail_read", True)  # the other switches still record theirs
    assert "gmail_read" in (await app.store.get_recent_chat_window(str(OWNER), 1))[0].text


# ---- what moves while Google is being read ------------------------------------------------------------------------


@pytest.mark.parametrize("change, expected", [
    ("switch off", "off"), ("off and on", "failed"), ("disconnect", "disconnected"), ("another account", "off"),
    ("same account again", "failed"),
])
async def test_tasks_read_under_settings_that_moved_are_thrown_away(setup, change, expected):
    app, fake, client = await opened(setup, "tasks_read")
    fake.task_lists = {"a": ("A", [task("t", "Secret errand")])}
    arrived, release = fake.pauses["/lists/a/tasks"] = (asyncio.Event(), asyncio.Event())
    reading = asyncio.create_task(today_google.read(app, "tasks"))
    await arrived.wait()
    if change in ("switch off", "off and on"):
        await app.google.set_switch("tasks_read", False)
        if change == "off and on":
            await app.google.set_switch("tasks_read", True)
    elif change == "disconnect":
        await app.google.disconnect()
    else:
        fake.sub = "account-b" if change == "another account" else fake.sub
        await connect(app, fake, client)
    release.set()
    result = await reading
    assert result["status"] == expected and result["items"] == [] and "Secret errand" not in json.dumps(result)
    assert "tasks" not in app.google.today_cache


@pytest.mark.parametrize("path", ["/calendarList", "/events"])
@pytest.mark.parametrize("switch", ["calendar_read", "calendar_list"])
async def test_shared_calendar_rows_are_thrown_away_when_a_switch_goes_off(setup, path, switch):
    app, fake, client = await chosen(setup, PARTNER)
    fake.events_by = {PARTNER: [event("e", "Secret dinner", "2026-01-01T15:00:00Z", "2026-01-01T16:00:00Z")]}
    arrived, release = fake.pauses[path] = (asyncio.Event(), asyncio.Event())
    reading = asyncio.create_task(today_google.read(app, "calendars"))
    await arrived.wait()
    await app.google.set_switch(switch, False)
    release.set()
    result = await reading
    assert result["status"] == "off" and result["items"] == []
    if path == "/calendarList":
        assert not fake.to("/events")  # nothing was asked of the calendar after the switch went off


async def test_a_new_choice_during_a_read_discards_it_and_the_next_read_follows_the_choice(setup):
    app, fake, client = await chosen(setup, PARTNER)
    fake.events_by = {
        PARTNER: [event("p", "Partner thing", "2026-01-01T15:00:00Z", "2026-01-01T16:00:00Z")],
        HOLIDAYS: [event("h", "Holiday thing", "2026-01-01T15:00:00Z", "2026-01-01T16:00:00Z")],
    }
    keys = {row["name"]: row["id"] for row in (await today_google.choices(app))["calendars"]}
    arrived, release = fake.pauses["/events"] = (asyncio.Event(), asyncio.Event())
    reading = asyncio.create_task(today_google.read(app, "calendars"))
    await arrived.wait()
    await today_google.choose(app, [keys["Holidays"]])
    release.set()
    assert (await reading)["items"] == []
    assert [row["title"] for row in (await today_google.read(app, "calendars"))["items"]] == ["Holiday thing"]
    await today_google.choose(app, [])
    assert (await today_google.read(app, "calendars"))["status"] == "off"


async def test_one_read_is_shared_for_a_minute_and_rows_still_move_with_the_clock(setup, monkeypatch):
    app, fake, client = await chosen(setup, PARTNER)
    start = app.dispatch.now()
    now = [start]
    monkeypatch.setattr(app.dispatch, "now", lambda: now[0])
    clock = [1000.0]
    app.google.clock = lambda: clock[0]
    fake.events_by = {PARTNER: [event("e", "Soon", "2026-01-01T12:00:20Z", "2026-01-01T12:00:40Z")]}

    async def states() -> list[str]:
        return [row["state"] for row in (await today_google.read(app, "calendars"))["items"]]

    assert await asyncio.gather(states(), states(), states()) == [["upcoming"]] * 3
    assert len(fake.to("/events")) == 1
    clock[0], now[0] = clock[0] + 30, start + timedelta(seconds=30)
    assert await states() == ["now"]
    clock[0], now[0] = clock[0] + 20, start + timedelta(seconds=50)
    assert await states() == [] and len(fake.to("/events")) == 1
    clock[0] += 20
    await states()
    assert len(fake.to("/events")) == 2


async def test_the_choice_belongs_to_its_account_and_another_account_starts_with_both_off(setup):
    app, fake, client = await chosen(setup, PARTNER)
    await app.google.set_switch("tasks_read", True)
    await connect(app, fake, client)  # the same account again
    assert await app.google.available("tasks_read") and await app.google.shared_calendars() == [PARTNER]
    fake.sub = "account-b"
    await connect(app, fake, client)
    assert not await app.google.available("tasks_read") and not await app.google.available("calendar_list")
    assert await app.google.available("calendar_read")  # the switches from before 0.21 behave as they did
    await app.google.set_switch("calendar_list", True)
    assert await app.google.shared_calendars() == []
    assert (await today_google.read(app, "calendars"))["status"] == "off"
    fake.sub = "account-a"
    await connect(app, fake, client)
    assert await app.google.shared_calendars() == [PARTNER] and not await app.google.available("calendar_list")
