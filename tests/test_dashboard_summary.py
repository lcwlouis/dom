"""The Chat list and Today polls only read the data they display."""

from datetime import timedelta

from dom.web import owner_queue
from tghelpers import GROUP, OWNER


async def test_chat_list_has_dms_summary_without_loading_today(make_app, browser, monkeypatch):
    app = make_app()
    await app.store.set_chat_auth_status(OWNER, "approved")
    await app.store.set_chat_auth_status(GROUP, "approved", title="Film club")
    app.home._write_regular("SOUL.md", "Water")
    await app.proposals.create("soul_edit", "A line about tea", {"old": "Water", "new": "Tea"}, "reflection")
    monkeypatch.setattr(app.dispatch, "turn_running", lambda chat_id=None: chat_id in (None, GROUP))
    async with browser(app) as client:
        home = (await client.get("/api/home")).json()
        assert home["activity"] == "replying" and home["dm_activity"] != "replying"

        async def unexpected(*args, **kwargs):
            raise AssertionError("unrelated read")

        monkeypatch.setattr(app.store, "turn_counts", unexpected)
        monkeypatch.setattr(app.dispatch.reminders, "active", unexpected)
        assert (await client.get("/api/chats/list?panel=false")).json()["summary"] is None
        result = (await client.get("/api/chats/list")).json()
        summary = result["summary"]
        assert summary == {
            **{key: home[key] for key in ("dm_presence", "dm_activity", "desktop", "waiting")},
            "vibe": {key: home["vibe"][key] for key in ("mode", "title")},
        }
        assert next(row for row in result["chats"] if row["id"] == GROUP)["typing"]

        # An unavailable side panel cannot prevent a revoked room disappearing.
        monkeypatch.setattr(owner_queue, "read", unexpected)
        await app.store.set_chat_auth_status(GROUP, "ignored")
        fresh = (await client.get("/api/chats/list")).json()
        assert fresh["summary"] is None
        assert [row["id"] for row in fresh["chats"]] == [OWNER]


async def test_today_counts_all_overdue_without_loading_chat_details(make_app, browser, monkeypatch):
    app = make_app()
    await app.store.set_chat_auth_status(GROUP, "approved")
    now = app.dispatch.now()
    for hours in (-24, -1, 0, 1):
        due = now + timedelta(hours=hours)
        await app.store.create_reminder(OWNER, f"Reminder {hours}", due.isoformat(), "normal", "", now.isoformat(), 10)

    async def unexpected(*args, **kwargs):
        raise AssertionError("Today does not show unread counts")

    monkeypatch.setattr(app.store, "get_unread", unexpected)
    async with browser(app) as client:
        today = (await client.get("/api/home")).json()["today"]
        assert today["overdue"] == 2
