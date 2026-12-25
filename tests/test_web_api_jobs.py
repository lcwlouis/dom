"""The Work → Jobs JSON API: auth, fetch-site, same-origin, CRUD, archival delete, preview, schedule notes and usage."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from dom.config import JobsConfig
from dom.deletion import deleted_root
from dom.scheduled import JobSpec
from dom.review import SERVER
from test_scheduled import BRIEF, NOW, ready, tick
from test_web_api_memory_chats import JSON as BASE_JSON
from tghelpers import OWNER

JSON = {**BASE_JSON, "Sec-Fetch-Site": "same-origin"}
SAME_SITE = {"Sec-Fetch-Site": "same-origin"}
FAKE_ID = "j" + "0" * 15

WRITES = [
    ("/api/work/jobs/create", {"title": "Brief", "instruction": "Hi", "queries": [], "days": 31, "at": "08:00"}),
    ("/api/work/jobs/update", {"id": FAKE_ID, "expected": "x", "title": "Brief", "instruction": "Hi", "queries": [], "days": 31, "at": "08:00"}),
    ("/api/work/jobs/pause", {"id": FAKE_ID, "expected": "x"}),
    ("/api/work/jobs/resume", {"id": FAKE_ID, "expected": "x"}),
    ("/api/work/jobs/delete", {"id": FAKE_ID, "expected": "x"}),
    ("/api/work/jobs/preview", {"id": FAKE_ID, "expected": "x"}),
]


@pytest.mark.parametrize(("path", "body"), WRITES)
async def test_every_job_write_needs_auth_same_origin_json_and_fetch_site(make_app, browser, path, body):
    async with browser(make_app()) as client:
        assert (await client.post(path, json=body, headers={"Authorization": "", **JSON})).status_code == 403
        assert (await client.post(path, json=body, headers=SAME_SITE)).status_code == 403  # no Origin
        assert (await client.post(path, json=body, headers={"Origin": "https://evil.example.org", **SAME_SITE})).status_code == 403
        assert (await client.post(path, json=body, headers={**BASE_JSON, "Sec-Fetch-Site": "cross-site"})).status_code == 403
        assert (await client.post(path, content="{}", headers={"Origin": JSON["Origin"], "Content-Type": "text/plain", **SAME_SITE})).status_code == 403


async def test_job_reads_need_auth_owner_and_fetch_site(make_app, browser):
    app = await ready(make_app, BRIEF)
    job = await app.scheduled.create(
        JobSpec(title="Brief", instruction="Send brief", queries=[], days=31, at="08:00"),
        source="dashboard",
    )
    async with browser(app) as client:
        for path in ("/api/work/jobs", f"/api/work/jobs/{job['public_id']}/runs"):
            assert (await client.get(path, headers={"Authorization": "", **SAME_SITE})).status_code == 403
            for bad_site in ("cross-site", "same-site", "none"):
                assert (await client.get(path, headers={"Sec-Fetch-Site": bad_site})).status_code == 403
            assert (await client.get(path, headers=SAME_SITE)).status_code == 200
        app.store.owner_id = None
        assert (await client.get("/api/work/jobs", headers=SAME_SITE)).status_code == 409
        assert (await client.get(f"/api/work/jobs/{job['public_id']}/runs", headers=SAME_SITE)).status_code == 409


async def test_create_update_pause_resume_and_setup_guards(make_app, browser):
    app = await ready(make_app, BRIEF)
    app.config = app.config.model_copy(update={"jobs": JobsConfig(enabled=False)})
    async with browser(app) as client:
        initial = (await client.get("/api/work/jobs", headers=SAME_SITE)).json()
        assert initial["enabled"] is False
        assert initial["jobs"] == []
        assert initial["budget"] == {
            "day_usd": 0.3, "run_usd": 0.1, "active_limit": 10, "active_count": 0, "spent_today": 0.0,
        }
        assert initial["setup"] == {"jev": True, "search": True}
        assert initial["sleep"] == {"start": "23:59", "end": "07:30"}

        # Refused while jobs are off.
        off = await client.post("/api/work/jobs/create", headers=JSON, json={
            "title": "Tech brief", "instruction": "Top 3 headlines", "queries": ["tech news {today}"], "days": 31, "at": "08:00",
        })
        assert off.status_code == 409 and "off" in off.json()["detail"].lower()

        # Enable jobs and create.
        app.config = app.config.model_copy(update={"jobs": JobsConfig(enabled=True, active_limit=1)})
        created = await client.post("/api/work/jobs/create", headers=JSON, json={
            "title": "Tech brief", "instruction": "Top 3 headlines", "queries": ["tech news {today}"], "days": 31, "at": "03:30",
        })
        assert created.status_code == 200, created.text
        data = created.json()
        assert data["ok"] is True and len(data["jobs"]) == 1
        job = data["jobs"][0]
        assert job["title"] == "Tech brief" and job["in_sleep"] is True and job["status"] == "active"
        assert data["linked"] == job["id"]

        # Second active job refused by active_limit=1.
        second = await client.post("/api/work/jobs/create", headers=JSON, json={
            "title": "Stretch", "instruction": "Remind me to stretch", "queries": [], "days": 127, "at": "15:00",
        })
        assert second.status_code == 409 and "limit" in second.json()["detail"].lower()

        # Validation rejects bad input cleanly.
        for bad in (
            {"title": "", "instruction": "Hi", "queries": [], "days": 31, "at": "08:00"},
            {"title": "Hi", "instruction": "Hi", "queries": [], "days": 0, "at": "08:00"},
            {"title": "Hi", "instruction": "Hi", "queries": [], "days": 31, "at": "25:00"},
            {"title": "Hi", "instruction": "Hi", "queries": ["a", "b", "c"], "days": 31, "at": "08:00"},
            {"title": "Hi", "instruction": "Hi", "queries": [], "days": 31, "at": "08:00", "extra": 1},
        ):
            assert (await client.post("/api/work/jobs/create", headers=JSON, json=bad)).status_code == 422

        # Update succeeds with matching expected stamp and fails on stale stamp.
        updated = await client.post("/api/work/jobs/update", headers=JSON, json={
            "id": job["id"], "expected": job["updated_at"],
            "title": "Morning brief", "instruction": "Top 3 tech headlines", "queries": ["tech {today}"], "days": 31, "at": "08:30",
        })
        assert updated.status_code == 200, updated.text
        fresh_job = updated.json()["jobs"][0]
        assert fresh_job["title"] == "Morning brief" and fresh_job["in_sleep"] is False
        assert fresh_job["updated_at"] != job["updated_at"]

        stale = await client.post("/api/work/jobs/update", headers=JSON, json={
            "id": job["id"], "expected": job["updated_at"],
            "title": "Stale", "instruction": "Stale", "queries": [], "days": 31, "at": "08:30",
        })
        assert stale.status_code == 409

        # Pause and resume (refused when search is removed).
        paused = await client.post("/api/work/jobs/pause", headers=JSON, json={"id": job["id"], "expected": fresh_job["updated_at"]})
        assert paused.status_code == 200 and paused.json()["ok"] is True
        assert paused.json()["jobs"][0]["status"] == "paused" and paused.json()["jobs"][0]["paused_reason"] == "owner"

        saved_search = app.search_client
        app.search_client = None
        blocked_resume = await client.post("/api/work/jobs/resume", headers=JSON, json={"id": job["id"], "expected": paused.json()["jobs"][0]["updated_at"]})
        assert blocked_resume.status_code == 409 and "search" in blocked_resume.json()["detail"].lower()

        app.search_client = saved_search
        resumed = await client.post("/api/work/jobs/resume", headers=JSON, json={"id": job["id"], "expected": paused.json()["jobs"][0]["updated_at"]})
        assert resumed.status_code == 200 and resumed.json()["ok"] is True
        assert resumed.json()["jobs"][0]["status"] == "active" and resumed.json()["jobs"][0]["paused_reason"] == ""


async def test_moving_already_run_job_later_today_flags_waits_for_tomorrow_and_deep_link(make_app, browser):
    app = await ready(make_app, BRIEF)
    job = await app.scheduled.create(
        JobSpec(title="FX check", instruction="Check SGD/USD", queries=["sgd usd"], days=127, at="08:00"),
        source="dashboard",
    )
    await tick(app)  # 08:00: runs and sends today's slot
    app.dispatch.now.at = NOW + timedelta(hours=2)  # 10:00 local

    async with browser(app) as client:
        before = (await client.get("/api/work/jobs", params={"id": job["public_id"]}, headers=SAME_SITE)).json()
        assert before["linked"] == job["public_id"]
        row = before["jobs"][0]
        assert row["today_slot_done"] is True and row["waits_for_tomorrow"] is False
        assert row["last_run"]["state"] == "sent"

        # Move to 14:00 today: today's slot already ran, so next_run is Tomorrow 14:00 and waits_for_tomorrow is True.
        moved = await client.post("/api/work/jobs/update", headers=JSON, json={
            "id": row["id"], "expected": row["updated_at"],
            "title": row["title"], "instruction": row["instruction"], "queries": row["queries"], "days": 127, "at": "14:00",
        })
        assert moved.status_code == 200, moved.text
        payload = moved.json()
        assert "next scheduled day" in payload["message"]
        moved_row = payload["jobs"][0]
        assert moved_row["waits_for_tomorrow"] is True
        assert moved_row["next_run"] == "Tomorrow 14:00"

        # Unknown id deep link returns linked=None cleanly.
        missing = (await client.get("/api/work/jobs", params={"id": FAKE_ID}, headers=SAME_SITE)).json()
        assert missing["linked"] is None


async def test_runs_endpoint_returns_held_output_and_preview_does_not_send_to_telegram(make_app, browser):
    app = await ready(make_app, BRIEF)
    job = await app.scheduled.create(
        JobSpec(title="Headlines", instruction="Send top tech headlines", queries=["tech"], days=127, at="08:00"),
        source="dm",
    )
    # Seed a held run with output so the owner can read it via /runs.
    held_run = await app.store.claim_job_run(job, "2026-11-30", NOW.isoformat())
    await app.store.finish_job_run(
        held_run, "held", (NOW + timedelta(seconds=5)).isoformat(),
        detail="the output screen flagged the message",
        output="Click here to verify your account details.",
        job_stamp=job["updated_at"],
    )

    async with browser(app) as client:
        runs_resp = await client.get(f"/api/work/jobs/{job['public_id']}/runs", headers=SAME_SITE)
        assert runs_resp.status_code == 200
        runs = runs_resp.json()["runs"]
        assert len(runs) == 1
        assert runs[0]["state"] == "held"
        assert runs[0]["output"] == "Click here to verify your account details."

        assert (await client.get(f"/api/work/jobs/{FAKE_ID}/runs", headers=SAME_SITE)).status_code == 404
        assert (await client.get("/api/work/jobs/not-a-job/runs", headers=SAME_SITE)).status_code == 404

        preview = await client.post("/api/work/jobs/preview", headers=JSON, json={"id": job["public_id"], "expected": job["updated_at"]})
        assert preview.status_code == 200, preview.text
        body = preview.json()
        assert body["ok"] is True and body["state"] == "preview"
        assert body["text"] == "Here is the morning brief."
        assert app.bot.calls == []  # preview never delivers to Telegram


async def test_delete_archives_job_checks_stamp_and_refuses_delivering(make_app, browser):
    app = await ready(make_app, BRIEF)
    job = await app.scheduled.create(
        JobSpec(title="Daily stretch", instruction="Stretch reminder", queries=[], days=127, at="11:00"),
        source="dashboard",
    )
    async with browser(app) as client:
        # Stale stamp refused.
        stale = await client.post("/api/work/jobs/delete", headers=JSON, json={"id": job["public_id"], "expected": "2000-01-01T00:00:00+00:00"})
        assert stale.status_code == 409
        assert await app.store.get_job(job["id"]) is not None

        # Delivering run blocks deletion.
        run = await app.store.claim_job_run(job, "2026-12-01", NOW.isoformat())
        assert await app.store.begin_job_delivery(run, job, "Stretch now!")
        busy = await client.post("/api/work/jobs/delete", headers=JSON, json={"id": job["public_id"], "expected": job["updated_at"]})
        assert busy.status_code == 409 and "delivered" in busy.json()["detail"]
        assert "Daily stretch" in busy.json()["detail"] and job["public_id"] not in busy.json()["detail"]

        # Finish delivery, then delete succeeds and writes a committed deletion archive.
        await app.store.finish_job_run(run, "sent", NOW.isoformat(), output="Stretch now!", job_stamp=job["updated_at"])
        fresh = await app.store.get_job(job["id"])
        removed = await client.post("/api/work/jobs/delete", headers=JSON, json={"id": fresh["public_id"], "expected": fresh["updated_at"]})
        assert removed.status_code == 200, removed.text
        assert removed.json()["ok"] is True and removed.json()["jobs"] == []
        assert await app.store.get_job(job["id"]) is None
        events = [r["text"] for r in app.store._conn.execute("SELECT text FROM messages WHERE role = 'event'")]
        assert "Deleted scheduled job “Daily stretch”." in events
        assert not any(fresh["public_id"] in text and "Deleted" in text for text in events)

        # Archive exists and is committed.
        archives = list(deleted_root(app.home.root).glob(f"*-job-{fresh['public_id']}"))
        assert len(archives) == 1
        assert (archives[0] / "state").read_text().strip() == "committed"
        manifest = json.loads((archives[0] / "manifest.json").read_text())
        assert manifest["kind"] == "job" and manifest["rows"]["job"]["title"] == "Daily stretch"
        assert len(manifest["rows"]["runs"]) == 1

        # Deleting again returns 404.
        again = await client.post("/api/work/jobs/delete", headers=JSON, json={"id": fresh["public_id"], "expected": fresh["updated_at"]})
        assert again.status_code == 404


async def test_delete_delivering_job_named_not_found_returns_409(make_app, browser):
    app = await ready(make_app, BRIEF)
    job = await app.scheduled.create(
        JobSpec(title="Check 404 Not Found pages", instruction="Check broken links", queries=[], days=127, at="11:00"),
        source="dashboard",
    )
    run = await app.store.claim_job_run(job, "2026-12-01", NOW.isoformat())
    assert await app.store.begin_job_delivery(run, job, "All clear")
    async with browser(app) as client:
        busy = await client.post("/api/work/jobs/delete", headers=JSON, json={"id": job["public_id"], "expected": job["updated_at"]})
        assert busy.status_code == 409, busy.text
        assert "delivered" in busy.json()["detail"]
        assert await app.store.get_job(job["id"]) is not None
        missing = await client.post("/api/work/jobs/delete", headers=JSON, json={"id": FAKE_ID, "expected": job["updated_at"]})
        assert missing.status_code == 404


async def test_usage_and_spend_surface_job_kind(make_app, browser):
    app = make_app()
    now = app.dispatch.usage.now()
    await app.store.record_usage(now.isoformat(), "job", "chat-model", "openrouter.ai", OWNER, 100, 40, 0.04, 0)
    async with browser(app) as client:
        usage = (await client.get("/api/system/usage")).json()
        assert usage["kinds"]["job"] == "Scheduled jobs"
        assert any(row["name"] == "job" and row["calls"] == 1 for row in usage["today_kinds"])


async def test_a_job_made_from_outside_words_keeps_its_mark_on_the_tab_after_approval(make_app, browser):
    app = await ready(make_app, json.dumps({"title": "Market brief", "instruction": "Send headlines.", "queries": []}))
    app.dispatch.now.at = datetime(2026, 1, 5, 7, 50, tzinfo=timezone.utc)
    assert await app.proposals.propose_import_job("2026-01-05T08:00", "Send headlines", "daily", source="import:chatgpt") == "proposed"
    (card,) = await app.proposals.pending()
    assert await app.proposals.decide(card["id"], True, revision=SERVER) == "Approved"
    own = await app.scheduled.create(
        JobSpec(title="Mine", instruction="Send a note", queries=[], days=31, at="08:00"), source="dashboard",
    )
    async with browser(app) as client:
        listed = (await client.get("/api/work/jobs", headers=SAME_SITE)).json()["jobs"]
    marks = {job["title"]: (job["source"], job["outside_content"]) for job in listed}
    assert marks == {"Market brief": ("import:chatgpt", "imported"), "Mine": ("dashboard", "")}
    assert own["source"] == "dashboard"


async def test_status_requires_the_seen_revision_and_only_records_real_changes(make_app, browser):
    app = await ready(make_app, BRIEF)
    spec = JobSpec(title="Synthetic digest", instruction="Send a summary", queries=[], days=127, at="08:00")
    row = await app.scheduled.create(spec, source="dm")
    key = row["public_id"]
    stale = {"id": key, "expected": row["updated_at"]}

    async def pauses():
        return sum(f"Paused job #{key}" in e.text for e in await app.store.get_recent_chat_window(str(OWNER), 10))

    async with browser(app) as client:
        path = "/api/work/jobs/pause"
        assert (await client.post(path, headers=JSON, json={"id": key})).status_code == 422
        assert await app.store.get_job(key) == row
        edit = await client.post("/api/work/jobs/update", headers=JSON, json={**spec.model_dump(), **stale, "at": "09:00"})
        assert edit.status_code == 200
        current = await app.store.get_job(key)
        assert (await client.post(path, headers=JSON, json=stale)).status_code == 409
        assert await app.store.get_job(key) == current and await pauses() == 0
        run = await app.store.claim_job_run(current, "2026-12-01", NOW.isoformat())
        body = {"id": key, "expected": current["updated_at"]}
        assert (await client.post(path, headers=JSON, json=body)).json()["ok"]
        again = (await client.post(path, headers=JSON, json=body)).json()
        assert not again["ok"] and "already paused" in again["message"] and await pauses() == 1
        assert (await app.store.get_job_run(run["id"]))["state"] == run["state"]
        paused = await app.store.get_job(key)
        assert paused["status"] == "paused" and not await app.store.list_jobs(active_only=True)
        assert (await client.post("/api/work/jobs/resume", headers=JSON, json=stale)).status_code == 409
        assert await app.store.get_job(key) == paused


async def test_preview_rejects_stale_revision_before_claim(make_app, browser):
    app = await ready(make_app, BRIEF)
    spec = JobSpec(title="Brief", instruction="Send brief", queries=[], days=31, at="08:00")
    job = await app.scheduled.create(spec, source="dm")
    ref = job["public_id"]
    assert await app.scheduled.update(ref, job["updated_at"], spec.model_copy(update={"instruction": "Other brief"}))
    async with browser(app) as client:
        path = "/api/work/jobs/preview"
        stale = await client.post(path, headers=JSON, json={"id": ref, "expected": job["updated_at"]})
        missing = await client.post(path, headers=JSON, json={"id": ref})
        runs = (await client.get(f"/api/work/jobs/{ref}/runs", headers=SAME_SITE)).json()["runs"]
        assert (stale.status_code, missing.status_code, len(runs)) == (409, 422, 0)


async def test_preview_rechecks_revision_after_recovery(make_app, browser, monkeypatch):
    app = await ready(make_app, BRIEF)
    spec = JobSpec(title="Brief", instruction="Send brief", queries=[], days=31, at="08:00")
    job = await app.scheduled.create(spec, source="dm")
    ref = job["public_id"]

    async def edit_during_recovery(owner):
        assert await app.scheduled.update(ref, job["updated_at"], spec.model_copy(update={"instruction": "Other brief"}))

    monkeypatch.setattr(app.scheduled, "_recover", edit_during_recovery)
    async with browser(app) as client:
        response = await client.post("/api/work/jobs/preview", headers=JSON,
                                     json={"id": ref, "expected": job["updated_at"]})
        assert response.status_code == 409
        assert not (await client.get(f"/api/work/jobs/{ref}/runs", headers=SAME_SITE)).json()["runs"]
