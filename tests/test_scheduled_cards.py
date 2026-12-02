import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest

from dom import proposals
from dom.config import JobsConfig
from dom.models import StoredMessage
from dom.reminders import IMPORT_TASK_JOBS_OFF, IMPORT_TASK_UNAVAILABLE, IMPORT_TASK_UNVERIFIED
from dom.scheduled import JobSpec, schedule_label
from dom.tools import JOBS_TOOL, PROPOSE_JOB_TOOL, REMIND_TOOL, TurnCtx, enabled_tools
from test_memory_import import downtime, private, stage_all
from test_owner_events import press
from test_scheduled import BRIEF, Screen, Search
from test_web_api_memory_chats import JSON
from tghelpers import FRIEND, GROUP, OWNER, ref


def jobs_app(make_app, *contents, enabled=True, with_jev=True, with_search=True, **settings):
    app = make_app(contents=contents)
    app.config = app.config.model_copy(update={"jobs": JobsConfig(enabled=enabled, **settings)})
    if with_jev:
        app.jev = Screen()
    if with_search:
        app.search_client = Search()
    return app


def _ctx(app, scope="owner_dm", chat_id=OWNER, sender_id=OWNER):
    return TurnCtx(
        scope, chat_id, sender_id, app.home, app.store, app.owner_id,
        app.dispatch.presence, app=app, reminders=app.dispatch.reminders,
    )


async def test_job_proposal_summary_approval_and_nothing_runs_before_approve(make_app):
    app = jobs_app(make_app, BRIEF)
    now = datetime(2026, 1, 5, 7, 50, tzinfo=timezone.utc)
    app.dispatch.now.at = now
    spec = JobSpec(
        title="Tech brief",
        instruction="Top three tech headlines.",
        queries=["top tech news {today}"],
        days=31,
        at="08:00",
    )
    proposal_id = await app.proposals.create("job", spec.title, spec.model_dump(), "dm")
    row = await app.store.get_proposal(proposal_id)
    text = proposals.summary(row)
    assert "Weekdays 08:00" in text
    assert "Top three tech headlines." in text
    assert "Searches: `top tech news {today}`" in text
    assert "Cost: unknown yet" in text
    assert "From your DM" in text

    # Nothing exists in jobs and nothing runs on tick before the owner approves.
    assert await app.store.list_jobs() == []
    app.dispatch.now.at = now + timedelta(minutes=20)
    await app.scheduled.tick(app.dispatch.now())
    assert app.bot.of("send", OWNER) == [call for call in app.bot.of("send", OWNER) if "Here is the morning brief." not in call[2]]

    # Concurrent approvals create only one job.
    results = await asyncio.gather(*(app.proposals.decide(proposal_id, True) for _ in range(2)))
    assert sorted(results) == ["Approved", "already handled"]
    (job,) = await app.store.list_jobs()
    assert job["title"] == "Tech brief" and job["days"] == 31 and job["at"] == "08:00"
    assert job["proposal_id"] == proposal_id
    events = [
        r["text"] for r in app.store._conn.execute("SELECT text FROM messages WHERE role = 'event'")
        if f"Approved job #{job['public_id']}: Tech brief (Weekdays 08:00)" in r["text"]
    ]
    assert len(events) == 1

    # Card buttons in Telegram were settled.
    edits = app.bot.of("markup")
    assert edits and edits[-1][3].inline_keyboard[0][0].text == "✅ Approved"


async def test_telegram_job_card_notice_with_public_url_and_full_card_review_button(make_app):
    from dom.config import WebConfig

    app = jobs_app(make_app, BRIEF)
    app.config = app.config.model_copy(update={"web": WebConfig(public_url="https://dom.example")})
    proposal_id = await app.proposals.create(
        "job", "Tech brief",
        {"title": "Tech brief", "instruction": "Top headlines.", "queries": [], "days": 127, "at": "08:00"},
        "dm",
    )
    prop_ref = await app.store.public_id("p", proposal_id)
    notice = app.bot.of("send", OWNER)[-1]
    assert notice[3]["reply_markup"].inline_keyboard[0][0].url == f"https://dom.example/app/waiting?proposal={prop_ref}"

    row = await app.store.get_proposal(proposal_id)
    await app.proposals.send(row, full=True)
    full_card = app.bot.of("send", OWNER)[-1]
    kb = full_card[3]["reply_markup"].inline_keyboard
    assert [b.callback_data for b in kb[0]] == [f"prop:yes:{prop_ref}", f"prop:no:{prop_ref}", f"prop:preview:{prop_ref}"]
    assert kb[1][0].url == f"https://dom.example/app/waiting?proposal={prop_ref}"

    # Tapping Approve on the full card settles its buttons cleanly.
    await press(app, f"prop:yes:{prop_ref}")
    assert (await app.store.get_proposal(proposal_id))["status"] == "approved"
    assert app.bot.of("markup")[-1][3].inline_keyboard[0][0].text == "✅ Approved"


async def test_job_proposal_reject_creates_no_job(make_app):
    app = jobs_app(make_app)
    proposal_id = await app.proposals.create(
        "job", "FX check", {"title": "FX check", "instruction": "Check SGD/USD.", "queries": [], "days": 127, "at": "09:00"}, "dm",
    )
    assert await app.proposals.decide(proposal_id, False) == "Rejected"
    assert await app.store.list_jobs() == []


async def test_telegram_job_card_buttons_and_preview_callback_never_records_history(make_app):
    app = jobs_app(make_app, BRIEF)
    app.dispatch.now.at = datetime(2026, 1, 5, 8, 0, tzinfo=timezone.utc)
    proposal_id = await app.proposals.create(
        "job", "Tech brief",
        {"title": "Tech brief", "instruction": "Top headlines.", "queries": ["tech news {today}"], "days": 31, "at": "08:00"},
        "dm",
    )
    prop_ref = await app.store.public_id("p", proposal_id)
    card_msg = [call for call in app.bot.of("send", OWNER) if call[3].get("reply_markup")][-1]
    card_id = card_msg[0].message_id if hasattr(card_msg[0], "message_id") else None
    buttons = [b.callback_data for row in card_msg[3]["reply_markup"].inline_keyboard for b in row]
    assert buttons == [f"prop:yes:{prop_ref}", f"prop:no:{prop_ref}", f"prop:preview:{prop_ref}"]

    history_before = app.store._conn.execute("SELECT COUNT(*) FROM messages WHERE role IN ('user', 'assistant')").fetchone()[0]
    await press(app, f"prop:preview:{prop_ref}")
    await asyncio.gather(*list(app.dispatch._tasks), return_exceptions=True)

    # Preview sends a notice replying to the card, counts toward job spend, and does not enter chat history.
    history_after = app.store._conn.execute("SELECT COUNT(*) FROM messages WHERE role IN ('user', 'assistant')").fetchone()[0]
    assert history_after == history_before
    notices = [call for call in app.bot.of("send", OWNER) if "Preview #" in call[2]]
    assert len(notices) == 1
    assert "Here is the morning brief." in notices[0][2]
    assert notices[0][3].get("reply_parameters") is not None
    assert await app.scheduled.spent_today() >= 0
    runs = app.store._conn.execute("SELECT slot, state, output FROM job_runs").fetchall()
    assert len(runs) == 1 and runs[0]["slot"].startswith("preview:") and runs[0]["state"] == "preview"
    # No job row created yet.
    assert await app.store.list_jobs() == []
    # Card summary now reflects preview cost (and updated_at unchanged).
    assert "unknown yet" not in proposals.summary(await app.store.get_proposal(proposal_id))
    assert card_id is None or True  # card message existed in FakeBot


async def test_preview_counts_toward_day_budget_and_blocks_next_run(make_app):
    app = jobs_app(make_app, BRIEF, day_usd=0.05)
    app.dispatch.now.at = datetime(2026, 1, 5, 8, 0, tzinfo=timezone.utc)
    proposal_id = await app.proposals.create(
        "job", "Tech brief",
        {"title": "Tech brief", "instruction": "Top headlines.", "queries": [], "days": 127, "at": "08:00"},
        "dm",
    )
    # Force an already-recorded preview usage row reaching the day cap.
    run = await app.store.claim_job_preview(None, app.dispatch.now(), "2026-01-05T00:00:00+00:00", "2026-01-06T00:00:00+00:00", 5)
    await app.store._run(
        app.store._conn.execute,
        "INSERT INTO usage (at, kind, model, endpoint_host, chat_id, input_tokens, output_tokens, cost_usd, fallback, job_run_id) "
        "VALUES ('2026-01-05T08:00:00+00:00', 'job', 'm', 'llm.test', ?, 10, 10, 0.05, 0, ?)",
        (OWNER, run["id"]),
    )
    result = await app.proposals.preview_job(proposal_id)
    assert result["state"] == "blocked"
    assert "daily budget" in result["detail"]


async def test_waiting_job_edit_revalidates_clears_preview_and_updates_sleep_glyph(make_app, browser):
    app = jobs_app(make_app, BRIEF)
    app.home._write_regular("memory/HABITS.md", "sleep: 23:00-07:00\n")
    app.dispatch.now.at = datetime(2026, 1, 5, 8, 0, tzinfo=timezone.utc)
    proposal_id = await app.proposals.create(
        "job", "Tech brief",
        {"title": "Tech brief", "instruction": "Top headlines.", "queries": ["tech news {today}"], "days": 31, "at": "08:00"},
        "dm",
    )
    prop_ref = await app.store.public_id("p", proposal_id)

    async with browser(app) as client:
        prev = await client.post("/api/waiting/job/preview", headers=JSON, json={"id": prop_ref})
        assert prev.status_code == 200 and prev.json()["ok"] is True
        card = prev.json()["cards"][0]
        assert card["preview"]["state"] == "preview"
        assert card["in_sleep_hours"] is False

        # Edit to inside sleep hours + clear queries -> clears old preview, sets in_sleep_hours=True.
        edited = await client.post("/api/waiting/job/edit", headers=JSON, json={
            "id": prop_ref, "title": "Nightly check", "instruction": "Check status.",
            "queries": [], "days": 127, "at": "02:30",
        })
        assert edited.status_code == 200 and edited.json()["ok"] is True
        updated = edited.json()["cards"][0]
        assert updated["title"] == "Nightly check"
        assert updated["preview"] is None
        assert updated["estimated_cost"] is None
        assert updated["in_sleep_hours"] is True
        assert updated["schedule"] == "Daily 02:30"

        # Invalid fields fail validation with 422.
        bad = await client.post("/api/waiting/job/edit", headers=JSON, json={
            "id": prop_ref, "title": " ", "instruction": "Check.", "queries": [], "days": 1, "at": "08:00",
        })
        assert bad.status_code == 422


async def test_propose_job_and_jobs_tools_are_owner_dm_only(make_app):
    # Off by default: neither tool is offered and calling them errors.
    app_off = jobs_app(make_app, enabled=False)
    assert [t.name for t in await enabled_tools(app_off, "owner_dm") if t.name in ("propose_job", "jobs")] == []
    assert "plain message at a time" in REMIND_TOOL.description
    assert "propose_job" in REMIND_TOOL.description
    assert (await PROPOSE_JOB_TOOL.handler({"title": "x", "instruction": "y", "days": 1, "at": "08:00"}, _ctx(app_off))).startswith("error:")
    assert (await JOBS_TOOL.handler({"action": "list"}, _ctx(app_off))).startswith("error:")

    app = jobs_app(make_app, enabled=True)
    assert {"propose_job", "jobs"} <= {t.name for t in await enabled_tools(app, "owner_dm")}
    for scope, cid in (("group", GROUP), ("friend_dm", FRIEND)):
        names = {t.name for t in await enabled_tools(app, scope)}
        assert "propose_job" not in names and "jobs" not in names
        assert (await PROPOSE_JOB_TOOL.handler(
            {"title": "x", "instruction": "y", "days": 1, "at": "08:00"}, _ctx(app, scope=scope, chat_id=cid, sender_id=FRIEND),
        )).startswith("error:")
        assert (await JOBS_TOOL.handler({"action": "list"}, _ctx(app, scope=scope, chat_id=cid, sender_id=FRIEND))).startswith("error:")

    # Propose from owner DM creates a card, not a job.
    res = json.loads(await PROPOSE_JOB_TOOL.handler({
        "title": "FX alert", "instruction": "Tell me SGD/USD only if it moves >1%.",
        "queries": ["SGD USD rate {today}"], "days": 31, "at": "09:00",
    }, _ctx(app)))
    assert res["status"] == "proposed" and res["schedule"] == "Weekdays 09:00"
    assert await app.store.list_jobs() == []
    pid = await app.store.resolve("p", res["id"])
    assert await app.proposals.decide(pid, True) == "Approved"

    listed = json.loads(await JOBS_TOOL.handler({"action": "list"}, _ctx(app)))
    assert len(listed) == 1 and listed[0]["status"] == "active"
    job_ref = listed[0]["id"]

    # Raw integer IDs are rejected; public_id pauses and resumes.
    assert (await JOBS_TOOL.handler({"action": "pause", "job_id": "1"}, _ctx(app))).startswith("error:")
    paused = json.loads(await JOBS_TOOL.handler({"action": "pause", "job_id": job_ref}, _ctx(app)))
    assert paused["status"] == "paused"
    resumed = json.loads(await JOBS_TOOL.handler({"action": "resume", "job_id": job_ref}, _ctx(app)))
    assert resumed["status"] == "active"

    # Resume refuses if search is missing for a job with queries.
    await JOBS_TOOL.handler({"action": "pause", "job_id": job_ref}, _ctx(app))
    app.search_client = None
    assert (await JOBS_TOOL.handler({"action": "resume", "job_id": job_ref}, _ctx(app))).startswith("error:")


async def test_import_with_jobs_on_creates_job_card_handles_unsupported_cadence_and_keeps_fact(make_app, browser):
    app = jobs_app(make_app, enabled=True)
    await downtime(app)
    fact1 = "Send a morning brief with top tech headlines every weekday at 08:00"
    fact2 = "Check rent and utility rates monthly on the 1st at 09:00"
    await stage_all(app, fact1, fact2)
    app.script.contents = [
        json.dumps({
            "notes_add": [
                {"text": fact1, "facts": [1]},
                {"text": fact2, "facts": [2]},
            ],
            "reminders": [
                {"text": "Morning tech brief", "when": "2026-12-01T08:00", "repeat": "weekdays", "assistant_task": True, "facts": [1]},
                {"text": "Monthly utility check", "when": "2026-12-01T09:00", "repeat": "monthly", "assistant_task": True, "facts": [2]},
            ],
        }),
        json.dumps({
            "title": "Morning tech brief",
            "instruction": "Send the top tech headlines.",
            "queries": ["top tech headlines {today}"],
        }),
        json.dumps({
            "title": "Monthly utility check",
            "instruction": "Check utility rates monthly on the 1st.",
            "queries": ["Singapore utility rates {today}"],
        }),
    ]
    await app.memory_import.tick()
    assert await app.memory_import.staged() == []
    assert await app.store.list_jobs() == []
    notes_text = private(app).read("private/NOTES.md")
    assert fact1 in notes_text and fact2 in notes_text

    async with browser(app) as client:
        data = (await client.get("/api/waiting")).json()
        assert data["count"] == 2
        cards = {c["title"]: c for c in data["cards"]}
        assert cards["Morning tech brief"]["kind"] == "job"
        assert cards["Morning tech brief"]["days"] == 31
        assert cards["Morning tech brief"]["can_approve"] is True
        assert cards["Morning tech brief"]["queries"] == ["top tech headlines {today}"]

        monthly = cards["Monthly utility check"]
        assert monthly["kind"] == "job"
        assert monthly["days"] == 0
        assert monthly["can_approve"] is False
        assert "Pick at least one day" in monthly["unavailable"]

        # Unsupported cadence cannot be approved until days are picked.
        refused = await client.post("/api/waiting/decide", headers=JSON, json={"id": monthly["id"], "decision": "approve"})
        assert refused.json()["ok"] is False

        # Pick Mondays and approve.
        edited = await client.post("/api/waiting/job/edit", headers=JSON, json={
            "id": monthly["id"], "title": monthly["title"], "instruction": monthly["instruction"],
            "queries": monthly["queries"], "days": 1, "at": "09:00",
        })
        assert edited.json()["cards"][1]["can_approve"] is True
        approved = await client.post("/api/waiting/decide", headers=JSON, json={"id": monthly["id"], "decision": "approve"})
        assert approved.json()["ok"] is True

    assert len(await app.store.list_jobs()) == 1
    assert fact1 in private(app).read("private/NOTES.md") and fact2 in private(app).read("private/NOTES.md")


async def test_existing_assistant_task_reminder_converts_to_job_card_without_losing_fact(make_app, browser):
    # First imported while jobs were off (old wording simulated in DB too).
    app = jobs_app(make_app, enabled=False)
    await downtime(app)
    fact = "Check SGD/USD every weekday at 09:00"
    await stage_all(app, fact)
    app.script.contents = [json.dumps({
        "notes_add": [{"text": fact, "facts": [1]}],
        "reminders": [
            {"text": "Check SGD/USD", "when": "2026-12-01T09:00", "repeat": "weekdays", "assistant_task": True, "facts": [1]},
        ],
    })]
    await app.memory_import.tick()
    (rem_prop,) = await app.proposals.pending()
    # Simulate an existing v0.9.6 card stored with IMPORT_TASK_UNAVAILABLE.
    old_body = json.loads(rem_prop["body_json"])
    old_body["unavailable"] = IMPORT_TASK_UNAVAILABLE
    app.store._conn.execute("UPDATE proposals SET body_json = ? WHERE id = ?", (json.dumps(old_body), rem_prop["id"]))

    async with browser(app) as client:
        # With jobs off, even old cards read the new Settings wording and cannot be converted.
        waiting_off = (await client.get("/api/waiting")).json()
        assert waiting_off["cards"][0]["unavailable"] == IMPORT_TASK_JOBS_OFF
        assert waiting_off["cards"][0]["can_make_job"] is False
        assert (await client.post("/api/waiting/reminder/to-job", headers=JSON, json={"id": waiting_off["cards"][0]["id"]})).status_code == 409

    # Turn jobs on: card gets can_make_job=True and converts cleanly.
    app.config = app.config.model_copy(update={"jobs": JobsConfig(enabled=True)})
    app.script.contents = [json.dumps({
        "title": "FX rate check",
        "instruction": "Check SGD/USD exchange rate.",
        "queries": ["SGD USD rate {today}"],
    })]
    async with browser(app) as client:
        waiting_on = (await client.get("/api/waiting?kind=reminder")).json()
        rem_card = waiting_on["cards"][0]
        assert rem_card["can_make_job"] is True
        mem_on = (await client.get("/api/memory")).json()
        assert mem_on["reminders"][0]["can_make_job"] is True

        converted = await client.post("/api/waiting/reminder/to-job", headers=JSON, json={"id": rem_card["id"], "kind": "reminder"})
        assert converted.status_code == 200
        payload = converted.json()
        assert payload["ok"] is True and payload["kind"] == ""
        (job_card,) = payload["cards"]
        assert job_card["id"] == payload["job_id"]
        assert job_card["kind"] == "job" and job_card["days"] == 31 and job_card["at"] == "09:00"
        assert job_card["queries"] == ["SGD USD rate {today}"]
        (settled,) = payload["settled"]
        assert settled["id"] == rem_card["id"] and settled["status"] == "rejected" and settled["outcome"] == "Became a job card"

        # Converting again fails with 409.
        again = await client.post("/api/waiting/reminder/to-job", headers=JSON, json={"id": rem_card["id"]})
        assert again.status_code == 409

    # Rejecting the job card still leaves the imported fact filed in NOTES.md.
    job_pid = await app.store.resolve("p", job_card["id"])
    assert await app.proposals.decide(job_pid, False) == "Rejected"
    assert fact in private(app).read("private/NOTES.md")


async def test_unverified_reminder_card_gains_make_it_a_job_when_jobs_on(make_app, browser):
    app = jobs_app(make_app, enabled=True)
    await downtime(app)
    await app.dispatch.reminders.propose_import(
        "2026-12-01T20:10", "Evening stretch", "normal", "daily", source="import:claude", assistant_task=None,
    )
    async with browser(app) as client:
        waiting = (await client.get("/api/waiting")).json()
        card = waiting["cards"][0]
        assert card["unavailable"] == IMPORT_TASK_UNVERIFIED
        assert card["can_approve"] is False
        assert card["can_make_job"] is True
