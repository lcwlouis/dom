"""`day` on /api/home: the owner's timeline, what is handed to them and what is broken; and the calendar's event keys."""
import asyncio
import hashlib
import re
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

from dom.google_tools import event_key
from dom.memory_doctor import STATE_KEY
from test_cross_chat import process_ready
from test_cross_chat_undo import client, draft, ready as cross_chat_ready  # noqa: F401  (client is a fixture)
from test_google import DOM_CAL, HEADERS, event, ready, setup  # noqa: F401  (setup is a fixture)
from tghelpers import FRIEND, GROUP, OWNER


def zoned(app, name):
    app.config = app.config.model_copy(update={"timezone": name})


def desktop(app):
    app.desktop_worker = SimpleNamespace(close=lambda: asyncio.sleep(0), lanes={})


async def home(app, browser) -> dict:
    async with browser(app) as web:
        response = await web.get("/api/home")
    assert response.status_code == 200, response.text
    return response.json()


async def remind(app, text, due_at, chat=OWNER, importance="normal") -> str:
    """A stored reminder, whatever its time."""
    ident, _ = await app.store.create_reminder(chat, text, due_at, importance, "", app.dispatch.now().isoformat(), 1000)
    return await app.store.public_id("r", ident)


async def test_an_empty_day(make_app, browser):
    day = (await home(make_app(), browser))["day"]
    assert day == {"zone": "UTC", "weather": "", "items": [], "handoffs": [], "attention": []}


async def test_the_timeline_runs_to_the_end_of_tomorrow_in_the_owners_timezone(make_app, browser):
    app = make_app()
    zoned(app, "Asia/Singapore")  # the clock is 2026-01-01T12:00Z: 20:00 on the 1st there
    late = await remind(app, "Call the bank", "2025-12-01T09:00:00+00:00")
    tonight = await remind(app, "Water the plants", "2026-01-01T13:00:00+00:00")
    last = await remind(app, "Pack", "2026-01-02T15:59:00+00:00")  # 23:59 tomorrow
    await remind(app, "Too far", "2026-01-02T16:00:00+00:00")  # midnight: the day after tomorrow
    await remind(app, "A group's own", "2026-01-01T13:00:00+00:00", chat=GROUP)
    past = await app.store.create_goal("File the form", "", "2025-12-31", "", "2025-12-01T00:00:00+00:00", 50)
    today = await app.store.create_goal("Book flights", "", "2026-01-01", "daily", "2025-12-31T01:00:00+00:00", 50)
    tomorrow = await app.store.create_goal("Send the card", "", "2026-01-02", "", "2025-12-31T01:00:00+00:00", 50)
    await app.store.create_goal("Much later", "", "2026-01-03", "monthly", "2026-01-01T00:00:00+00:00", 50)

    body = await home(app, browser)
    items = body["day"]["items"]
    assert [(row["id"], row["state"], row["at"]) for row in items] == [
        (f"reminder:{late}", "overdue", "2025-12-01T17:00:00+08:00"),
        (f"target:{past['public_id']}", "overdue", "2025-12-31T00:00:00+08:00"),
        (f"target:{today['public_id']}", "now", "2026-01-01T00:00:00+08:00"),
        (f"checkin:{today['public_id']}", "overdue", "2026-01-01T09:00:00+08:00"),
        (f"reminder:{tonight}", "upcoming", "2026-01-01T21:00:00+08:00"),
        (f"target:{tomorrow['public_id']}", "upcoming", "2026-01-02T00:00:00+08:00"),
        (f"reminder:{last}", "upcoming", "2026-01-02T23:59:00+08:00"),
    ]
    assert items[0]["href"] == f"/app/work/reminders?id={late}" and items[0]["kind"] == "reminder" and not items[0]["all_day"]
    target = items[2]
    assert (target["all_day"], target["end"], target["href"]) == (True, "2026-01-02T00:00:00+08:00", "/app/today#goals-title")
    assert "end" not in items[0] and "event_key" not in items[0]
    assert body["day"]["zone"] == "Asia/Singapore"
    # The old fields count the same overdue reminder.
    assert body["today"]["overdue"] == sum(row["kind"] == "reminder" and row["state"] == "overdue" for row in items) == 1


async def test_a_long_overdue_backlog_is_capped_and_says_so(make_app, browser, monkeypatch):
    app = make_app()
    monkeypatch.setattr("dom.web.day.MAX_REMINDERS", 2)
    for index in range(4):
        await remind(app, f"Late {index}", f"2025-12-0{index + 1}T09:00:00+00:00")
    day = (await home(app, browser))["day"]
    assert [row["title"] for row in day["items"]] == ["Late 2", "Late 3"]  # the latest are kept
    assert day["attention"] == [{"label": "Some reminders aren't listed", "detail": "Your day holds too many to show.",
                                 "href": "/app/work/reminders"}]


async def test_a_send_is_timed_only_once_its_preview_reached_the_owner(make_app, browser, client):
    app = await cross_chat_ready(make_app, client)
    await draft(app, text="A private message")
    before = await home(app, browser)
    assert before["waiting"]["automatic_sends"] == 1 and before["day"]["items"] == before["day"]["handoffs"] == []
    await process_ready(app)
    body = await home(app, browser)
    [item] = body["day"]["items"]
    assert (item["kind"], item["title"], item["state"]) == ("sending", "Message to Book club", "upcoming")
    assert re.fullmatch(r"sending:p[0-9a-f]{15}", item["id"])
    assert item["href"] == f"/app/waiting?proposal={item['id'].partition(':')[2]}"
    assert "A private message" not in str(body["day"]) and body["day"]["handoffs"] == []
    assert "sending" not in body["waiting"] and "handoffs" not in body["waiting"]
    app.dispatch.now.advance(minutes=10)
    assert (await home(app, browser))["day"]["items"][0]["state"] == "now"


async def test_handoffs_name_what_waits_without_its_words_and_match_the_queue(make_app, browser):
    app = make_app()
    desktop(app)
    now = app.dispatch.now().isoformat()
    older = await app.store.enqueue_desktop_task(OWNER, "Sign in to the library", container="first")
    await app.store.update_desktop_task(older, OWNER, ("queued",), "waiting_owner", error="Sign in.")
    guest = await app.store.enqueue_desktop_task(
        OWNER, "A friend's private errand", container="guest", guest=(FRIEND, "Secret Club", "Robin"),
    )
    await app.store.update_desktop_task(guest, OWNER, ("queued",), "waiting_owner", error="Sign in.")
    asking = await app.store.enqueue_desktop_task(OWNER, "Submit the claim", container="asking")
    await app.store.update_desktop_task(asking, OWNER, ("queued",), "waiting_owner", error="Permission needed")
    for index in range(12):  # newer background work, more than one default read holds
        await app.store.enqueue_desktop_task(OWNER, f"Background {index}", container=f"lane{index}")
    await app.store.create_desktop_permission_request(
        action="download", site="private.example.org", detail="private detail", token_hash="t", created_at=now,
        task_id=asking,
    )
    secret = await app.store.create_secret_request(
        label="Private credential", reason="private reason", target="env", target_key="KEY", token_hash="s",
        created_at=now, expires_at=(app.dispatch.now() + timedelta(hours=1)).isoformat(),
    )
    await app.memory_import.run("chatgpt", "- Likes tea\n- Likes books")
    await app.store.set_chat_auth_status(FRIEND, "pending_approval", title="A private name")

    body = await home(app, browser)
    handoffs = body["day"]["handoffs"]
    refs = {key: await app.store.public_id("d", key) for key in (older, guest, asking)}
    assert [(row["id"].partition(":")[0], row["title"]) for row in handoffs] == [
        ("task", "A task for another chat"),
        ("task", "Sign in to the library"),
        ("permission", "Permission: Download files from desktop"),
        ("secret", "Secret requested"),
        ("proposal", "Memory imported from ChatGPT (2 facts)"),
        ("chat", "Stranger DM approval"),
    ]
    assert handoffs[0]["href"] == f"/app/work?task={refs[guest]}" and handoffs[1]["href"] == f"/app/work?task={refs[older]}"
    assert handoffs[2]["href"] == handoffs[3]["href"] == handoffs[5]["href"] == "/app/waiting"
    assert handoffs[3]["id"] == f"secret:{await app.store.public_id('k', secret)}"
    assert re.fullmatch(r"/app/waiting\?proposal=p[0-9a-f]{15}", handoffs[4]["href"])
    assert len({row["id"] for row in handoffs}) == len(handoffs) and all(set(row) == {"id", "title", "href"} for row in handoffs)
    text = str(body["day"])
    for private in ("private", "Secret Club", "Robin", "errand", "Likes tea", "A private name"):
        assert private not in text
    assert not re.search(rf"\b{FRIEND}\b", text)  # as a whole: a random public id may hold the same digits
    # The queue's decisions are the permission, the secret, the two facts and the chat: nothing twice, tasks apart.
    assert body["waiting"]["decisions"] == 5
    assert len(body["waiting"]["items"]) == 3 and not any("ref" in row for row in body["waiting"]["items"])
    # A waiting task comes before the newer queued ones, on the status pill and the DM panel too.
    async with browser(app) as web:
        status = (await web.get("/api/shell")).json()["status"]
    assert (status["line"], status["href"]) == ("the desktop task needs you", "/app/work")
    assert body["desktop"]["task"]["status"] == "waiting_owner"


async def test_attention_reports_only_faults_dom_already_knows(make_app, browser, monkeypatch):
    app = make_app()
    desktop(app)
    ref = await remind(app, "Take the tablets", "2026-01-01T09:00:00+00:00", importance="critical")
    await app.store.set_reminder_undeliverable((await app.store.resolve("r", ref)), True)
    await app.store.kv_set(STATE_KEY, '{"failed_at": "2026-01-01T09:00:00+00:00", "failure": "private path"}')
    monkeypatch.setattr(app.google, "state", AsyncMock(return_value={"status": "needs_reconnect"}))
    monkeypatch.setattr(app.store, "desktop_tasks", AsyncMock(side_effect=OSError("private database detail")))
    monkeypatch.setattr("dom.web.api.day.live_desktop_tasks", AsyncMock(side_effect=OSError("private")))
    monkeypatch.setattr(app.world, "line", lambda: "Weather where you are: clear.")
    monkeypatch.setattr("dom.web.api.chat_summary", AsyncMock(return_value={"desktop": {"task": None}, "vibe": {}}))
    day = (await home(app, browser))["day"]
    assert day["weather"] == "Weather where you are: clear."
    assert [(row["label"], row["href"]) for row in day["attention"]] == [
        ("Google needs reconnecting", "/app/system?section=services"),
        ("The memory check failed", "/app/memory"),
        ("A critical reminder can't be delivered", f"/app/work/reminders?id={ref}"),
        ("Desktop tasks couldn't be read", "/app/work"),
    ]
    assert day["attention"][2]["detail"] == "Take the tablets"
    assert "private" not in str(day["attention"])
    assert not app.script.requests  # no model was asked


async def test_a_calendar_event_and_its_nudge_share_a_key_and_nothing_else_does(setup):  # noqa: F811
    app, fake, web = await ready(setup, "calendar_read", "calendar_write")
    fake.events = [
        event("ongoing", "Workshop", "2026-01-01T11:00:00Z", "2026-01-01T13:00:00Z"),
        event("later", "Dentist", "2026-01-01T15:00:00Z", "2026-01-01T16:00:00Z"),
        event("evening", "Dinner", "2026-01-01T19:00:00Z", "2026-01-01T20:00:00Z"),
        {"id": "days", "summary": "Trip", "start": {"date": "2025-12-31"}, "end": {"date": "2026-01-03"}},
    ]
    fake.events[1]["iCalUID"] = "invitation@example.org"
    nudge = await remind(app, "Coming up: Dentist", "2026-01-01T14:30:00+00:00")
    await remind(app, "Dentist", "2026-01-01T15:00:00+00:00")  # the same words are no link
    key = await app.store.resolve("r", nudge)
    await app.google.edit_book(lambda book: book["nudges"].update({f"{DOM_CAL}/later": {"reminder": key, "minutes": 30}}))
    fake.requests.clear()

    day = (await web.get("/api/home", headers=HEADERS)).json()["day"]
    assert not fake.requests  # Home never asks Google
    assert [(row["title"], row.get("event_key")) for row in day["items"]] == [
        ("Coming up: Dentist", event_key(f"{DOM_CAL}/later")), ("Dentist", None),
    ]
    assert DOM_CAL not in str(day) and "later" not in day["items"][0]["event_key"]

    calendar = (await web.get("/api/home/calendar?limit=20", headers=HEADERS)).json()
    # The fake answers every calendar alike: an event on both is listed once, as Dom's calendar has it.
    rows = {row["text"]: row for row in calendar["events"]}
    assert set(rows) == {"Trip", "Workshop", "Dentist", "Dinner"} and calendar["more"] is False
    assert rows["Dentist"]["event_key"] == day["items"][0]["event_key"]
    assert rows["Dentist"]["occurrence_key"] == hashlib.sha256(b"invitation@example.org").hexdigest()[:24]
    assert "invitation@example.org" not in str(calendar) and "occurrence_key" not in rows["Dinner"]
    assert rows["Workshop"]["event_key"] != rows["Dentist"]["event_key"]
    assert rows["Trip"]["all_day"] and rows["Trip"]["when"] == "Today · all day"
    short = (await web.get("/api/home/calendar", headers=HEADERS)).json()
    # The short list, as before, leaves out what already started, an all-day event of an earlier day included.
    assert [row["text"] for row in short["events"]] == ["Dentist", "Dinner"] and short["more"] is False
    assert (await web.get("/api/home/calendar?limit=1", headers=HEADERS)).json()["more"] is True

    await app.google.set_switch("calendar_read", False)
    off = (await web.get("/api/home/calendar", headers=HEADERS)).json()
    assert (off["status"], off["events"], off["more"]) == ("off", [], False)
    assert await app.google.disconnect()
    assert (await web.get("/api/home/calendar", headers=HEADERS)).json()["status"] == "disconnected"
    after = (await web.get("/api/home", headers=HEADERS)).json()["day"]
    assert [row["title"] for row in after["items"]] == ["Coming up: Dentist", "Dentist"]
    assert not any("event_key" in row for row in after["items"])
