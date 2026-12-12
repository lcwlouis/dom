import asyncio
import json
import os
import re
from datetime import time, timedelta
from types import SimpleNamespace

import pytest

from dom.memory_doctor import SOURCE, STATE_KEY
from dom.models import StoredMessage
from dom.presence import read_habits
from dom.store import store as storage
from dom.web import api
from dom.web.api import APP_INDEX, activity

from tghelpers import FRIEND, GROUP, OWNER


async def reply(app, chat_id, text, msg_id, at):
    await app.store.record_new_message(StoredMessage(
        chat_id=str(chat_id), role="assistant", text=text, msg_id=msg_id, is_bot=True,
        created_at=at.isoformat(), visibility_scope=app.store.visibility_for(chat_id),
    ))


async def test_home_api_needs_the_dashboard_auth(make_app, browser):
    app = make_app()
    async with browser(app) as client:
        response = await client.get("/api/home", headers={"Authorization": ""})
    assert response.status_code == 403


async def test_home_api_before_the_owner_claims_dom(make_app, browser):
    async with browser(make_app(owner_id=None)) as client:
        response = await client.get("/api/home")
    assert response.json() == {"setup": True}


async def test_home_api_flags_an_estimate_in_todays_spend(make_app, browser):
    app = make_app()
    now = app.dispatch.now()
    await app.store.record_usage((now - timedelta(days=1)).isoformat(), "chat", "unpriced-model", "example.org", GROUP, 2, 3, 0.3, 0, True)
    await app.store.record_usage(now.isoformat(), "chat", "example-model", "example.org", GROUP, 2, 3, 0.25, 0)
    async with browser(app) as client:
        assert (await client.get("/api/home")).json()["today"]["spend_estimated"] is False  # yesterday's estimate is not today's
        await app.store.record_usage(now.isoformat(), "memory", "unpriced-model", "example.org", GROUP, 2, 3, 0.3, 0, True)
        today = (await client.get("/api/home")).json()["today"]
    assert today["spend_estimated"] is True and today["spend"] == pytest.approx(0.55)


async def test_home_api_reads_presence_vibe_waiting_today_and_recent_replies(make_app, browser):
    app = make_app()
    app.home.write_habits_line(time(23), time(7))
    app.home.write_preset("classic", "---\ntitle: Classic\ndescription: Easy and warm.\ntraits:\n  humor: 0.8\n---\n")
    await app.store.set_chat_auth_status(GROUP, "approved", title="Book Club")
    await app.store.set_chat_auth_status(FRIEND, "approved", title="Reader")
    await app.store.set_chat_auth_status(-2002, "ignored", title="Strangers")
    await app.dispatch.presence.wake(GROUP, read_habits(app.home))
    now = app.dispatch.now()
    app.home._write_regular("SOUL.md", "One old line")
    await app.proposals.create("soul_edit", "Add a line about tea", {"old": "One old line", "new": "Tea"}, "reflection")
    await app.store.record_usage(now.isoformat(), "chat", "example-model", "example.org", GROUP, 2, 3, 0.25, 1)
    await app.store.record_turn(now, GROUP, "group", 1, [], "m", False, 5, "Replied in 1 bubble")
    await app.store.record_turn(now, GROUP, "group", 1, [], "m", False, 5, "Stayed quiet")
    await app.dispatch.reminders.create((now + timedelta(hours=1)).replace(tzinfo=None).isoformat(), "Water the plants")
    await reply(app, GROUP, "An older reply", 1, now - timedelta(minutes=9))
    await reply(app, GROUP, "See you all at eight.", 2, now - timedelta(minutes=5))
    await reply(app, FRIEND, "Take your time.", 3, now - timedelta(minutes=7))
    await reply(app, -2002, "Not approved, never shown", 4, now)

    async with browser(app) as client:
        response = await client.get("/api/home")
    assert response.status_code == 200
    assert "default-src 'self'" in response.headers["Content-Security-Policy"]
    assert response.headers["Cache-Control"] == "no-store"
    body = response.json()
    assert body["setup"] is False
    assert body["presence"]["state"] == "online"
    assert body["presence"]["title"] == "Online in Book Club"
    # Awake in one chat is not awake in the DM: Talk, which is the DM, reads its own presence.
    assert body["dm_presence"]["state"] != "online" and "Book Club" not in body["dm_presence"]["title"]
    assert body["activity"] == "idle"
    assert body["vibe"]["mode"] in ("auto", "none", "locked")
    assert body["waiting"]["count"] == 1
    [item] = body["waiting"]["items"]  # the old label and detail stay; the typed fields are added
    assert (item["label"], item["detail"]) == ("Soul edit, suggested in reflection", "Add a line about tea")
    assert item["mode"] == "requires_decision" and item["target"]["type"] == "proposal"
    assert (body["waiting"]["decisions"], body["waiting"]["automatic_sends"]) == (1, 0)
    today = body["today"]
    assert (today["turns"], today["replies"], today["spend"]) == (2, 1, 0.25)
    assert today["spend_estimated"] is False
    assert today["cap"] == app.config.daily_spend_cap_usd
    assert len(today["hourly"]) == 24
    assert today["next_reminder"]["text"] == "Water the plants"
    assert [(row["chat"], row["text"]) for row in body["recent"]] == [
        ("Book Club", "See you all at eight."), ("DM with Reader", "Take your time."),
    ]
    assert body["desktop"] == {"enabled": False, "task": None}
    # Dom's own clock, with seconds and its UTC offset, so the page can keep it ticking in Dom's time zone.
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d[+-]\d\d:\d\d", body["now"]["iso"])

    async with browser(app) as client:
        shell = (await client.get("/api/shell")).json()
        assert shell["waiting"] == 1
        assert shell["session"] is False  # a token, not the sign-in link's cookie: nothing for Sign out to end
        assert re.fullmatch(r"v\d+\.\d+\.\d+(?: pre-release)?(?: · [0-9a-f]{4,40})?", shell["version"]), shell["version"]
        assert (await client.get("/api/shell", headers={"Authorization": ""})).status_code == 403


@pytest.mark.parametrize(("replying", "desktop_task", "job", "presence", "expected"), [
    (True, True, True, "asleep", "replying"),
    (False, True, True, "online", "desktop"),
    (False, False, True, "asleep", "job"),
    (False, False, False, "asleep", "asleep"),
    (False, False, False, "online", "idle"),
    (False, False, False, "offline", "idle"),
])
def test_orbit_activity_prefers_a_turn_then_a_desktop_task_then_a_job_then_sleep(replying, desktop_task, job, presence, expected):
    assert activity(replying=replying, desktop_task=desktop_task, presence=presence, job=job) == expected


async def test_shell_status_says_what_dom_is_doing_in_his_words(make_app, browser):
    """The pill on every page: work first, then what waits for the owner, then presence, all from live state."""
    app = make_app()
    app.home.write_habits_line(time(23), time(7))
    habits = read_habits(app.home)
    await app.store.set_chat_auth_status(GROUP, "approved", title="Book Club")
    await app.dispatch.presence.sleep(OWNER, habits)
    await app.dispatch.presence.sleep(GROUP, habits)

    async def now() -> dict:
        async with browser(app) as client:
            return (await client.get("/api/shell")).json()["status"]

    asleep = await now()
    assert (asleep["activity"], asleep["presence"], asleep["tone"], asleep["href"]) == ("asleep", "asleep", "rest", "/app/today")
    assert re.fullmatch(r"asleep till \d\d:\d\d", asleep["line"])

    await app.dispatch.presence.wake(GROUP, habits)
    online = await now()
    assert (online["activity"], online["tone"]) == ("idle", "idle") and re.fullmatch(r"online till \d\d:\d\d", online["line"])

    async with app.dispatch._turn_slot(GROUP):
        assert {k: v for k, v in (await now()).items() if k != "presence"} == {
            "activity": "replying", "line": "replying in Book Club", "tone": "live", "href": f"/app?chat={GROUP}",
        }
    async with app.dispatch._turn_slot(OWNER):
        assert ((typing := await now())["line"], typing["href"]) == ("typing…", "/app")

    app.scheduled.current = "Morning fares"
    try:
        assert {k: (await now())[k] for k in ("activity", "line", "tone", "href")} == {
            "activity": "job", "line": "running a job · Morning fares", "tone": "live", "href": "/app/work/jobs",
        }
    finally:
        app.scheduled.current = None

    app.home._write_regular("SOUL.md", "One old line")
    await app.proposals.create("soul_edit", "Add a line about tea", {"old": "One old line", "new": "Tea"}, "reflection")
    waiting = await now()
    assert (waiting["activity"], waiting["line"], waiting["tone"], waiting["href"]) == ("idle", "1 thing needs you", "waiting", "/app/waiting")

    async with browser(make_app(owner_id=None)) as client:
        assert (await client.get("/api/shell")).json()["status"] is None


async def test_shell_status_names_the_desktop_task_and_says_when_it_needs_the_owner(make_app, browser):
    app = make_app()
    # Only the worker's presence matters here: the task rows are the store's.
    app.desktop_worker = SimpleNamespace(close=lambda: asyncio.sleep(0))
    task = await app.store.enqueue_desktop_task(OWNER, "Find a train from Central to Harbor after 6 pm.")
    async with browser(app) as client:
        status = (await client.get("/api/shell")).json()["status"]
    assert (status["activity"], status["line"], status["tone"], status["href"]) == (
        "desktop", "on the desktop · Find a train from Central to Harbor after 6 pm.", "live", "/app/work",
    )
    await app.store.update_desktop_task(task, OWNER, ("queued",), "waiting_owner", error="Sign in to continue.")
    async with browser(app) as client:
        status = (await client.get("/api/shell")).json()["status"]
    assert (status["activity"], status["line"], status["tone"]) == ("desktop", "the desktop task needs you", "waiting")


async def test_a_scheduled_job_names_itself_only_while_it_runs(make_app):
    app = make_app()
    seen = []

    async def run_claimed(job, owner, run, *, due):
        seen.append(app.scheduled.current)
        raise RuntimeError("broke")

    async def settle(job, owner, run, exc):
        return None

    app.scheduled._run_claimed = run_claimed
    app.scheduled._settle_broken = settle
    await app.scheduled._run({"title": "Morning fares"}, OWNER, {"id": 1}, due=None)
    assert seen == ["Morning fares"] and app.scheduled.current is None


# The build is not in git (release tags carry it); CI builds web/ first, so there a missing build fails these.
needs_build = pytest.mark.skipif(
    not APP_INDEX.is_file() and not os.environ.get("CI"), reason="run `npm ci && npm run build` in web/ first",
)


@pytest.mark.parametrize("path", ["/app", "/app/", "/app/work/reminders", "/app/gallery"])
async def test_every_app_path_serves_the_built_page_under_the_csp(make_app, browser, path, tmp_path, monkeypatch):
    page = tmp_path / "index.html"
    page.write_text('<!doctype html><script type="module" src="/static/app/assets/index.js"></script>')
    monkeypatch.setattr(api, "APP_INDEX", page)
    async with browser(make_app()) as client:
        response = await client.get(path)
    assert response.status_code == 200
    assert response.headers["Content-Type"].startswith("text/html")
    assert response.headers["Content-Security-Policy"].startswith("default-src 'self'")
    assert response.text == page.read_text()


async def test_a_checkout_without_the_build_says_how_to_build_it(make_app, browser, tmp_path, monkeypatch):
    monkeypatch.setattr(api, "APP_INDEX", tmp_path / "missing" / "index.html")
    async with browser(make_app()) as client:
        response = await client.get("/app/work")
    assert response.status_code == 503
    assert response.headers["Content-Type"].startswith("text/html")
    assert response.headers["Content-Security-Policy"].startswith("default-src 'self'")
    assert "Dashboard not built" in response.text and "npm run build" in response.text and "web/" in response.text
    assert "<script" not in response.text and "<style" not in response.text and " style=" not in response.text


@needs_build
def test_built_page_has_no_inline_script_style_or_external_host():
    page = APP_INDEX.read_text()
    assert "<style" not in page and " style=" not in page
    scripts = re.findall(r"<script\b[^>]*>", page)
    assert scripts and all(re.search(r'\bsrc="/static/app/', tag) for tag in scripts)
    assert not re.search(r'(?:src|href)="(?:https?:)?//', page)


@needs_build
def test_built_app_files_name_no_external_host():
    assets = APP_INDEX.parent / "assets"
    for path in assets.iterdir():
        if path.suffix in (".js", ".css"):
            text = path.read_text()
            assert not re.search(r"url\((?:['\"])?(?:https?:)?//", text), path.name
            assert "data:font" not in text and "data:image" not in text, path.name



def test_a_recent_reply_is_a_one_line_preview():
    from dom.web.api import _preview

    assert _preview("See you\n  all at eight.") == "See you all at eight."
    long = _preview("word " * 60)
    assert len(long) == 120 and long.endswith("…")


async def test_a_missing_file_under_app_is_a_404_not_the_page(make_app, browser, tmp_path, monkeypatch):
    page = tmp_path / "index.html"
    page.write_text("<!doctype html>")
    monkeypatch.setattr(api, "APP_INDEX", page)
    async with browser(make_app()) as client:
        missing = await client.get("/app/assets/missing.js")
        head = await client.head("/app/gallery")
    assert missing.status_code == 404
    assert head.status_code == 200


async def test_home_api_reports_the_dm_awake_only_when_dom_is_awake_in_the_dm(make_app, browser):
    app = make_app()
    app.home.write_habits_line(time(23), time(7))
    habits = read_habits(app.home)
    await app.store.set_chat_auth_status(GROUP, "approved", title="Book Club")
    await app.dispatch.presence.wake(GROUP, habits)
    async with browser(app) as client:
        body = (await client.get("/api/home")).json()
    assert body["presence"]["state"] == "online" and body["dm_presence"]["state"] != "online"
    await app.dispatch.presence.sleep(GROUP, habits)
    await app.dispatch.presence.wake(OWNER, habits)
    async with browser(app) as client:
        body = (await client.get("/api/home")).json()
    assert body["dm_presence"]["state"] == "online" and body["dm_presence"]["title"] == "Online in your DM"


async def test_home_api_reads_the_dm_activity_from_the_dm_alone(make_app, browser):
    """Talk is the owner's DM: a turn running in a group, or Dom awake there, says nothing about the DM's own activity."""
    app = make_app()
    app.home.write_habits_line(time(23), time(7))
    habits = read_habits(app.home)
    await app.store.set_chat_auth_status(GROUP, "approved", title="Book Club")
    await app.dispatch.presence.sleep(OWNER, habits)
    await app.dispatch.presence.wake(GROUP, habits)
    async with app.dispatch._turn_slot(GROUP):
        async with browser(app) as client:
            body = (await client.get("/api/home")).json()
        assert body["activity"] == "replying" and body["dm_activity"] == "asleep"
    async with app.dispatch._turn_slot(OWNER):
        async with browser(app) as client:
            body = (await client.get("/api/home")).json()
        assert body["dm_activity"] == "replying"
    async with browser(app) as client:
        body = (await client.get("/api/home")).json()
    assert body["dm_activity"] == "asleep" and body["activity"] == "idle"


async def test_home_presence_uses_relevant_sources_and_keeps_other_chat_content_out(make_app, browser):
    app = make_app()
    now = app.dispatch.now()
    app.config = app.config.model_copy(update={"daily_spend_cap_usd": 1.0})
    await app.store.set_chat_auth_status(GROUP, "approved", title="Book Club")
    await app.store.set_chat_auth_status(FRIEND, "ignored", title="Hidden chat")
    async with browser(app) as client:
        assert (await client.get("/api/home")).json()["surfacing"] == []
        assert (await client.get("/api/home", headers={"Sec-Fetch-Site": "same-site"})).status_code == 403

        await reply(app, OWNER, "Keep this DM reply", 1, now - timedelta(minutes=20))
        await reply(app, GROUP, "Omit this group reply", 2, now - timedelta(minutes=15))
        await reply(app, FRIEND, "Omit this chat", 3, now - timedelta(minutes=10))
        await reply(app, OWNER, "Omit yesterday", 4, now - timedelta(days=1))
        await reply(app, OWNER, "Omit future", 5, now + timedelta(minutes=1))
        for chat_id, kind, msg_id in ((OWNER, "photo", 6), (GROUP, "voice", 7)):
            await app.store.record_new_message(StoredMessage(
                chat_id=str(chat_id), role="assistant", text="Omit the media script", msg_id=msg_id, is_bot=True,
                created_at=(now - timedelta(minutes=2)).isoformat(), visibility_scope=app.store.visibility_for(chat_id),
                media_json=json.dumps({"kind": kind, "file": "example.png", "scene": "Omit the scene"}),
            ))
        await app.dispatch.reminders.create((now + timedelta(minutes=30)).isoformat(), "Water the plants")
        await app.dispatch.reminders.create((now + timedelta(days=4)).isoformat(), "Outside the window")
        await app.goals.create("Practice scales", check_in_rhythm="daily")
        await app.goals.create("Read monthly", check_in_rhythm="monthly")
        await app.store.kv_set(STATE_KEY, json.dumps({
            "last_run": now.isoformat(),
            "near_full": [{"file": "memory/NOTES.md", "used": 87, "limit": 100}],
        }))
        await app.store.record_usage(now.isoformat(), "chat", "example-model", "example.org", GROUP, 2, 3, 0.70, 0)
        async with app.dispatch._turn_slot(GROUP):
            body = (await client.get("/api/home")).json()
        items = {item["id"]: item for item in body["surfacing"]}
        assert list(items) == ["now", "coming", "today", "memory", "media", "spend"]
        assert items["now"]["head"] == "Replying in Book Club"
        assert [(row["kind"], row["text"]) for row in items["coming"]["rows"]] == [
            ("reminder", "Water the plants"), ("checkin", "Practice scales"),
        ]
        assert items["today"]["count"] == 4
        assert {event["text"] for event in items["today"]["events"]} == {
            "Keep this DM reply", "Replied in Book Club", "Sent a photo to you", "Sent a voice note in Book Club",
        }
        assert items["memory"]["meter"] == {"file": "NOTES.md", "percent": 87}
        assert [(row["kind"], row["src"]) for row in items["media"]["tiles"]] == [
            ("voice", None), ("photo", f"/api/media/files/{OWNER}/6"),
        ]
        assert items["spend"]["top"] == "Replies" and items["spend"]["amount"] == .7


async def test_home_presence_keeps_failures_and_reached_caps_out_of_rotation(make_app, browser):
    app = make_app()
    app.config = app.config.model_copy(update={"daily_spend_cap_usd": 1.0})
    now = app.dispatch.now()
    await app.store.kv_set(STATE_KEY, json.dumps({"failure": "internal details"}))
    await app.store.record_usage(now.isoformat(), "chat", "example-model", "example.org", OWNER, 1, 1, .69, 0)
    async with browser(app) as client:
        first = (await client.get("/api/home")).json()
        assert first["memory_failed"] and not first["daily_cap_reached"]
        assert first["surfacing"] == [] and "internal details" not in json.dumps(first)
        await app.store.record_usage(now.isoformat(), "chat", "example-model", "example.org", OWNER, 1, 1, .31, 0)
        second = (await client.get("/api/home")).json()
        assert second["daily_cap_reached"] and second["surfacing"] == []


async def test_home_day_track_merges_quiet_turns_deliveries_imports_and_checkins(make_app, browser):
    app = make_app()
    now = app.dispatch.now()
    await app.store.set_chat_auth_status(GROUP, "approved", title="Book Club")
    await app.store.set_chat_auth_status(FRIEND, "approved", title="Reader")
    await app.store.record_turn(now - timedelta(minutes=6), GROUP, "group", 1, [], "m", False, 5, "Stayed quiet")
    await app.store.record_turn(now - timedelta(minutes=4), GROUP, "group", 1, [], "m", False, 5, "Stayed quiet")
    await app.store.record_turn(now - timedelta(minutes=5), FRIEND, "friend_dm", 1, [], "m", False, 5, "Stayed quiet")
    async with browser(app) as client:
        before = (await client.get("/api/home")).json()
    assert before["today"]["turns"] == 3 and not before["surfacing"]
    await app.dispatch.reminders.create((now + timedelta(minutes=1)).isoformat(), "Water the plants")
    reminder = (await app.dispatch.reminders.active())[0]
    await app.store.finish_reminder(reminder["id"], (now - timedelta(minutes=3)).isoformat(), None)
    await app.store.record_new_message(StoredMessage(
        chat_id=str(OWNER), role="event", text="Filed 4 imported facts into your notes during downtime. Updated: private/NOTES.md.",
        created_at=(now - timedelta(minutes=2)).isoformat(), visibility_scope=app.store.visibility_for(OWNER),
    ))
    goal = await app.goals.create("Practice scales")
    await app.goals.record_checkin(goal["id"], now - timedelta(minutes=1))
    async with browser(app) as client:
        items = (await client.get("/api/home")).json()["surfacing"]
    today = next(item for item in items if item["id"] == "today")
    assert today["count"] == 3
    assert [(event["kind"], event["text"]) for event in today["events"]] == [
        ("checkin", "Checked in: Practice scales"),
        ("import", "Filed 4 imported facts"),
        ("reminder", "Reminded you: Water the plants"),
        ("quiet", "Read messages in Book Club · 2 quiet turns"),
        ("quiet", "Read messages in DM with Reader · 1 quiet turn"),
    ]
    assert today["events"][3]["at"] == (now - timedelta(minutes=4)).isoformat()


@pytest.mark.parametrize(("source", "pane"), [
    ("sleep habits", "today"), ("carried history", "now"), ("memory health", "memory"),
])
async def test_home_presence_keeps_other_panes_when_a_source_fails(make_app, browser, monkeypatch, caplog, source, pane):
    app = make_app()
    now = app.dispatch.now()
    await reply(app, OWNER, "A reply", 1, now - timedelta(minutes=2))
    await app.store.record_new_message(StoredMessage(
        chat_id=str(OWNER), role="assistant", text="", msg_id=2, is_bot=True, created_at=now.isoformat(),
        visibility_scope=app.store.visibility_for(OWNER), media_json=json.dumps({"kind": "photo", "file": "example.png"}),
    ))
    await app.dispatch.reminders.create((now + timedelta(minutes=30)).isoformat(), "Water the plants")
    await app.store.kv_set(STATE_KEY, json.dumps({"near_full": [{"file": "private/NOTES.md", "used": 87, "limit": 100}]}))

    async def fail(*_args, **_kwargs):
        raise OSError("internal details")

    async with app.dispatch._turn_slot(OWNER), browser(app) as client:
        initial = await client.get("/api/home")
        expected = ["now", "coming", "today", "memory", "media"]
        assert [item["id"] for item in initial.json()["surfacing"]] == expected
        if source == "sleep habits":
            # The same underlying read used by the day track and by the core presence summary.
            view = type(app.home.scoped(allow_private=False))
            read = view.read

            def read_failing_habits(self, rel):
                if rel == "memory/HABITS.md":
                    raise OSError("internal details")
                return read(self, rel)

            monkeypatch.setattr(view, "read", read_failing_habits)
        elif source == "carried history":
            monkeypatch.setattr(app.store, "pac_read", fail)
        else:
            monkeypatch.setattr(app.memory_doctor, "summary", fail)
        response = await client.get("/api/home")

    assert response.status_code == 200
    assert [item["id"] for item in response.json()["surfacing"]] == [key for key in expected if key != pane]
    assert response.json()["activity"] == "replying"
    assert f"Home {source} unavailable (OSError)" in caplog.text
    assert "internal details" not in caplog.text


async def test_home_memory_fixes_only_count_in_waiting(make_app, browser):
    app = make_app()
    await app.proposals.create(
        "memory_edit", "Tidy a note", {"file": "private/NOTES.md", "new": "- A tidier note", "reason": "Tidy duplicate wording"},
        SOURCE, notify=False,
    )
    async with browser(app) as client:
        body = (await client.get("/api/home")).json()
        assert body["waiting"]["count"] == 1
        assert not any(item["id"] == "memory" for item in body["surfacing"])
        await app.store.kv_set(STATE_KEY, json.dumps({"near_full": [{"file": "private/NOTES.md", "used": 87, "limit": 100}]}))
        body = (await client.get("/api/home")).json()
    memory = next(item for item in body["surfacing"] if item["id"] == "memory")
    assert memory["head"] == "A note is nearly full" and body["waiting"]["count"] == 1


async def test_home_upcoming_ignores_overdue_reminders_and_checkins_after_two_hours(make_app, browser):
    app = make_app()
    now = app.dispatch.now()
    for text, hours in (("Old reminder", -3), ("Recent reminder", -2), ("Future reminder", 1)):
        due = now + timedelta(hours=hours)
        await app.store.create_reminder(OWNER, text, due.isoformat(), "normal", "", now.isoformat(), 10)
    for text, hours in (("Old check-in", -27), ("Recent check-in", -25)):
        created = now + timedelta(hours=hours)
        await app.store.create_goal(text, "", None, "daily", created.isoformat(), 10)
    async with browser(app) as client:
        items = (await client.get("/api/home")).json()["surfacing"]
    coming = next(item for item in items if item["id"] == "coming")
    assert [(row["text"], row["when"], row["kind"]) for row in coming["rows"]] == [
        ("Recent reminder", "Due now", "reminder"),
        ("Recent check-in", "Due now", "checkin"),
        ("Future reminder", "13:00", "reminder"),
    ]


async def test_goal_checkin_index_migration_preserves_history_and_serves_the_day_range(tmp_path, monkeypatch):
    with monkeypatch.context() as before:
        before.setattr(storage, "MIGRATIONS", [entry for entry in storage.MIGRATIONS if entry[0] <= 49])
        before.setattr(storage, "TARGET_VERSION", 49)
        old = storage.Store(tmp_path, owner_id=OWNER)
        goal = await old.create_goal("Practise scales", "", None, "daily", "2026-01-01T09:00:00+00:00", 10)
        await old.mark_goal_checkin(goal["id"], "2026-01-02T09:00:00+00:00")
        old.close()
    upgraded = storage.Store(tmp_path, owner_id=OWNER)
    try:
        query = ("SELECT h.created_at, g.text FROM goal_history h JOIN goals g ON h.goal_id = g.id "
                 "WHERE h.kind = 'checkin' AND h.created_at BETWEEN ? AND ?")
        bounds = ("2026-01-02T00:00:00+00:00", "2026-01-02T12:00:00+00:00")
        plan = upgraded._conn.execute("EXPLAIN QUERY PLAN " + query, bounds).fetchall()
        assert any("idx_goal_history_checkin_at" in row[3] for row in plan)
        assert [tuple(row) for row in upgraded._conn.execute(query, bounds)] == [
            ("2026-01-02T09:00:00+00:00", "Practise scales"),
        ]
        assert storage.migrate_database(upgraded.db_path) == storage.TARGET_VERSION
        assert upgraded.db_path.with_name("state.db.v49.bak").exists()
    finally:
        upgraded.close()
