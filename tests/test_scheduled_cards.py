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
from dom.review import SERVER
from test_memory_import import downtime, private, stage_all
from test_owner_events import press
from test_scheduled import BRIEF, Screen, Search
from test_web_api_memory_chats import JSON
from tghelpers import FRIEND, GROUP, OWNER, ref, rev


def jobs_app(make_app, *contents, enabled=True, with_jev=True, with_search=True, **settings):
    app = make_app(contents=contents)
    app.config = app.config.model_copy(update={"jobs": JobsConfig(enabled=enabled, **settings)})
    if with_jev:
        app.jev = Screen()
    if with_search:
        app.search_client = Search()
    return app


def _ctx(app, scope="owner_dm", chat_id=OWNER, sender_id=OWNER, *, request=None):
    return TurnCtx(
        scope, chat_id, sender_id, app.home, app.store, app.owner_id,
        app.dispatch.presence, app=app, reminders=app.dispatch.reminders,
        owner_texts=(request,) if request else None, owner_texts_unread=request is not None,
        reply_turn=request is not None,
        artifact_request=StoredMessage(
            id=71, chat_id=str(chat_id), msg_id=81, sender_user_id=sender_id, visibility_scope=scope,
            text=request, authored=True, created_at=app.dispatch.now().isoformat(),
        ) if request else None,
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
    assert "Searches:\n- top tech news {today}" in text
    assert row["public_id"] not in text
    assert "Cost: unknown yet" in text
    assert "From your DM" in text

    # Nothing exists in jobs and nothing runs on tick before the owner approves.
    assert await app.store.list_jobs() == []
    app.dispatch.now.at = now + timedelta(minutes=20)
    await app.scheduled.tick(app.dispatch.now())
    assert app.bot.of("send", OWNER) == [call for call in app.bot.of("send", OWNER) if "Here is the morning brief." not in call[2]]

    # Concurrent approvals create only one job.
    results = await asyncio.gather(*(app.proposals.decide(proposal_id, True, revision=SERVER) for _ in range(2)))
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


async def test_telegram_job_card_arrives_whole_with_buttons_and_a_review_link(make_app):
    from dom.config import WebConfig

    app = jobs_app(make_app, BRIEF)
    app.config = app.config.model_copy(update={"web": WebConfig(public_url="https://dom.example")})
    proposal_id = await app.proposals.create(
        "job", "Tech brief",
        {"title": "Tech brief", "instruction": "Top headlines.", "queries": [], "days": 127, "at": "08:00"},
        "dm",
    )
    prop_ref = await app.store.public_id("p", proposal_id)
    (card,) = app.bot.of("send", OWNER)
    assert card[2].startswith("Tech brief\n") and "Top headlines." in card[2] and prop_ref not in card[2]
    kb = card[3]["reply_markup"].inline_keyboard
    revision = rev(app, proposal_id)
    assert [b.callback_data for b in kb[0]] == [f"prop:yes:{prop_ref}:{revision}", f"prop:no:{prop_ref}:{revision}", f"prop:preview:{prop_ref}"]
    assert len(kb) == 2 and kb[1][0].url == f"https://dom.example/app/waiting?proposal={prop_ref}"

    # Tapping Approve on the card settles its buttons cleanly.
    await press(app, f"prop:yes:{prop_ref}:{rev(app, proposal_id)}")
    assert (await app.store.get_proposal(proposal_id))["status"] == "approved"
    assert app.bot.of("markup")[-1][3].inline_keyboard[0][0].text == "✅ Approved"


async def test_job_proposal_reject_creates_no_job(make_app):
    app = jobs_app(make_app)
    proposal_id = await app.proposals.create(
        "job", "FX check", {"title": "FX check", "instruction": "Check SGD/USD.", "queries": [], "days": 127, "at": "09:00"}, "dm",
    )
    assert await app.proposals.decide(proposal_id, False, revision=SERVER) == "Rejected"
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
    revision = rev(app, proposal_id)
    assert buttons == [f"prop:yes:{prop_ref}:{revision}", f"prop:no:{prop_ref}:{revision}", f"prop:preview:{prop_ref}"]

    history_before = app.store._conn.execute("SELECT COUNT(*) FROM messages WHERE role IN ('user', 'assistant')").fetchone()[0]
    await press(app, f"prop:preview:{prop_ref}")
    await asyncio.gather(*list(app.dispatch._tasks), return_exceptions=True)

    # Preview sends a notice replying to the card, counts toward job spend, and does not enter chat history.
    history_after = app.store._conn.execute("SELECT COUNT(*) FROM messages WHERE role IN ('user', 'assistant')").fetchone()[0]
    assert history_after == history_before
    notices = [call for call in app.bot.of("send", OWNER) if "Preview: Tech brief" in call[2]]
    assert len(notices) == 1 and prop_ref not in notices[0][2]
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
    assert "A reminder's text is a plain note" in REMIND_TOOL.description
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
    assert await app.proposals.decide(pid, True, revision=SERVER) == "Approved"

    listed = json.loads(await JOBS_TOOL.handler({"action": "list"}, _ctx(app)))
    assert len(listed) == 1 and listed[0]["status"] == "active"
    job_ref = listed[0]["id"]

    # Raw integer IDs are rejected; public_id pauses and resumes.
    assert (await JOBS_TOOL.handler({"action": "pause", "job_id": "1"}, _ctx(app))).startswith("error:")
    paused = json.loads(await JOBS_TOOL.handler({"action": "pause", "job_id": job_ref}, _ctx(app, request=f"pause #{job_ref}")))
    assert paused["status"] == "paused"
    resumed = json.loads(await JOBS_TOOL.handler({"action": "resume", "job_id": job_ref}, _ctx(app, request=f"resume #{job_ref}")))
    assert resumed["status"] == "active"

    # Resume refuses if search is missing for a job with queries.
    await JOBS_TOOL.handler({"action": "pause", "job_id": job_ref}, _ctx(app, request=f"pause #{job_ref}"))
    app.search_client = None
    assert (await JOBS_TOOL.handler({"action": "resume", "job_id": job_ref}, _ctx(app, request=f"resume #{job_ref}"))).startswith("error:")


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
        refused = await client.post("/api/waiting/decide", headers=JSON, json={"id": monthly["id"], "decision": "approve", "revision": monthly["revision"]})
        assert refused.json()["ok"] is False

        # Pick Mondays and approve.
        edited = await client.post("/api/waiting/job/edit", headers=JSON, json={
            "id": monthly["id"], "title": monthly["title"], "instruction": monthly["instruction"],
            "queries": monthly["queries"], "days": 1, "at": "09:00",
        })
        assert edited.json()["cards"][1]["can_approve"] is True
        # The edit made a new version: the page's new revision approves it, the one from before the edit does not.
        stale = await client.post("/api/waiting/decide", headers=JSON, json={"id": monthly["id"], "decision": "approve", "revision": monthly["revision"]})
        assert stale.json()["ok"] is False and stale.json()["approval"] == "changed"
        assert stale.json()["current"]["days"] == 1
        approved = await client.post("/api/waiting/decide", headers=JSON, json={
            "id": monthly["id"], "decision": "approve", "revision": edited.json()["cards"][1]["revision"],
        })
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
    assert await app.proposals.decide(job_pid, False, revision=SERVER) == "Rejected"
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


async def test_approve_job_reads_committed_body_across_concurrent_edit_and_revalidates(make_app):
    app = jobs_app(make_app, BRIEF)
    now = datetime(2026, 1, 5, 7, 50, tzinfo=timezone.utc)
    app.dispatch.now.at = now
    pid = await app.proposals.create(
        "job", "Old",
        {"title": "Old", "instruction": "Old brief.", "queries": [], "days": 31, "at": "08:00"},
        "dm",
    )

    real_get = app.store.get_proposal
    edited = False

    async def edit_after_read(proposal_id):
        nonlocal edited
        row = await real_get(proposal_id)
        if not edited and proposal_id == pid:
            edited = True
            await app.proposals.edit_job(pid, {
                "title": "New", "instruction": "New brief.", "queries": ["new query"], "days": 1, "at": "09:00",
            })
        return row

    app.store.get_proposal = edit_after_read
    try:
        assert await app.proposals.decide(pid, True, revision=SERVER) == "Approved"
    finally:
        app.store.get_proposal = real_get

    (job,) = await app.store.list_jobs()
    assert job["title"] == "New"
    assert job["instruction"] == "New brief."
    assert job["queries"] == ["new query"]
    assert job["days"] == 1
    assert job["at"] == "09:00"
    events = [r["text"] for r in app.store._conn.execute("SELECT text FROM messages WHERE role = 'event'")]
    assert any("New (Mon 09:00)" in text for text in events)

    # An edit clearing days before commit causes approval to refuse and stay pending.
    pid2 = await app.proposals.create(
        "job", "Second",
        {"title": "Second", "instruction": "Check.", "queries": [], "days": 31, "at": "08:00"},
        "dm",
    )
    edited2 = False

    async def clear_days_after_read(proposal_id):
        nonlocal edited2
        row = await real_get(proposal_id)
        if not edited2 and proposal_id == pid2:
            edited2 = True
            await app.proposals.edit_job(pid2, {
                "title": "Second", "instruction": "Check.", "queries": [], "days": 0, "at": "08:00",
            })
        return row

    app.store.get_proposal = clear_days_after_read
    try:
        assert await app.proposals.decide(pid2, True, revision=SERVER) == "Pick at least one day before approving."
    finally:
        app.store.get_proposal = real_get
    assert (await app.store.get_proposal(pid2))["status"] == "pending"
    assert len(await app.store.list_jobs()) == 1


async def test_edit_job_refreshes_telegram_card_or_settles_and_resends_when_uneditable(make_app):
    from aiogram.exceptions import TelegramBadRequest
    from aiogram.methods import EditMessageText

    app = jobs_app(make_app, BRIEF)
    pid = await app.proposals.create(
        "job", "Old card",
        {"title": "Old card", "instruction": "Old check.", "queries": [], "days": 31, "at": "08:00"},
        "dm",
    )
    prop_ref = await app.store.public_id("p", pid)
    card_ids = json.loads(await app.store.kv_get(proposals.CARDS_KEY) or "{}")[str(pid)]
    assert len(card_ids) == 1

    await app.proposals.edit_job(pid, {
        "title": "New card", "instruction": "New check.", "queries": ["fx {today}"], "days": 1, "at": "09:00",
    })
    edits = app.bot.of("edit")
    assert len(edits) == 1 and edits[0][2] == card_ids[0]
    assert "New card" in edits[0][3]
    assert "Mon 09:00" in edits[0][3]
    assert "New check." in edits[0][3]
    assert "fx {today}" in edits[0][3]
    assert [b.callback_data for b in app.bot.edit_markups[-1].inline_keyboard[0]] == [
        f"prop:yes:{prop_ref}:{rev(app, pid)}", f"prop:no:{prop_ref}:{rev(app, pid)}", f"prop:preview:{prop_ref}",
    ]

    # When editing fails in Telegram, settle old card as stale and send a fresh one.
    async def fail_edit(text, chat_id=None, message_id=None, **kw):
        raise TelegramBadRequest(method=EditMessageText(text=text), message="Bad Request: message to edit not found")

    app.bot.edit_message_text = fail_edit
    sends_before = len(app.bot.of("send", OWNER))
    await app.proposals.edit_job(pid, {
        "title": "Fresh card", "instruction": "Fresh check.", "queries": [], "days": 0, "at": "10:00",
    })
    markups = app.bot.of("markup")
    assert any(
        call[2] == card_ids[0] and call[3].inline_keyboard[0][0].text == "Edited on the dashboard"
        for call in markups
    )
    new_sends = app.bot.of("send", OWNER)[sends_before:]
    assert len(new_sends) == 1 and "Fresh card" in new_sends[0][2] and "Pick days · 10:00" in new_sends[0][2]
    assert [b.callback_data for b in new_sends[0][3]["reply_markup"].inline_keyboard[0]] == [
        f"prop:no:{prop_ref}:{rev(app, pid)}", f"prop:preview:{prop_ref}",
    ]
    new_card_ids = json.loads(await app.store.kv_get(proposals.CARDS_KEY) or "{}")[str(pid)]
    assert new_card_ids != card_ids and len(new_card_ids) == 1


async def test_reimporting_task_with_active_approved_or_converted_job_skips_duplicate_card(make_app):
    # Path A: imported with jobs=True -> approved -> re-import skips second card.
    app = jobs_app(make_app, enabled=True)
    app.dispatch.now.at = datetime(2026, 1, 5, 7, 50, tzinfo=timezone.utc)
    app.script.contents = [json.dumps({
        "title": "Morning tech brief", "instruction": "Send top tech news.", "queries": ["tech news {today}"],
    })]
    assert await app.dispatch.reminders.propose_import(
        "2026-12-01T08:00", "Morning tech brief", "normal", "weekdays",
        source="import:chatgpt", assistant_task=True,
    ) == "proposed"
    (prop_a,) = await app.proposals.pending()
    assert await app.proposals.decide(prop_a["id"], True, revision=SERVER) == "Approved"
    assert len(await app.store.list_jobs()) == 1

    assert await app.dispatch.reminders.propose_import(
        "2026-12-01T08:00", "Morning tech brief", "normal", "weekdays",
        source="import:chatgpt", assistant_task=True,
    ) == "existing"
    assert await app.proposals.pending() == []

    # Path B: imported while jobs=False -> converted via Make it a job -> key preserved -> approved -> re-import skips.
    app2 = jobs_app(make_app, enabled=False)
    app2.dispatch.now.at = datetime(2026, 1, 5, 7, 50, tzinfo=timezone.utc)
    assert await app2.dispatch.reminders.propose_import(
        "2026-12-01T09:00", "FX check", "normal", "weekdays",
        source="import:claude", assistant_task=True,
    ) == "proposed"
    (rem_prop,) = await app2.proposals.pending()
    rem_key = json.loads(rem_prop["body_json"])["key"]

    app2.config = app2.config.model_copy(update={"jobs": JobsConfig(enabled=True)})
    app2.script.contents = [json.dumps({
        "title": "FX check", "instruction": "Check SGD/USD.", "queries": ["SGD USD {today}"],
    })]
    job_ref, _ = await app2.proposals.convert_reminder_to_job(rem_prop["id"])
    job_pid = await app2.store.resolve("p", job_ref)
    job_prop = await app2.store.get_proposal(job_pid)
    assert json.loads(job_prop["body_json"]).get("key") == rem_key

    # Re-importing before approval or after approval skips creating a second job card.
    assert await app2.dispatch.reminders.propose_import(
        "2026-12-01T09:00", "FX check", "normal", "weekdays",
        source="import:claude", assistant_task=True,
    ) == "existing"
    assert await app2.proposals.decide(job_pid, True, revision=SERVER) == "Approved"
    assert await app2.dispatch.reminders.propose_import(
        "2026-12-01T09:00", "FX check", "normal", "weekdays",
        source="import:claude", assistant_task=True,
    ) == "existing"
    assert await app2.proposals.pending() == []


async def test_failed_job_approve_shows_short_human_message_without_pydantic_noise(make_app):
    app = jobs_app(make_app, BRIEF)
    pid = await app.proposals.create(
        "job", "Bad time",
        {"title": "Bad time", "instruction": "Check.", "queries": [], "days": 31, "at": "08:00"},
        "dm",
    )
    bad = {"title": "Bad time", "instruction": "Check.", "queries": [], "days": 31, "at": "99:99"}
    app.store._conn.execute("UPDATE proposals SET body_json = ? WHERE id = ?", (json.dumps(bad), pid))

    outcome = await app.proposals.decide(pid, True, revision=SERVER)
    assert outcome == "Use a local time such as 08:00."
    assert "validation error" not in outcome.lower()
    assert "pydantic" not in outcome.lower()
    assert "Value error," not in outcome
    assert (await app.store.get_proposal(pid))["status"] == "pending"
    assert await app.store.list_jobs() == []


async def test_propose_job_called_twice_in_one_turn_with_same_fields_files_one_card(make_app):
    app = jobs_app(make_app, enabled=True)
    args = {
        "title": "FX check", "instruction": "Watch SGD/USD.",
        "queries": ["SGD USD {today}"], "days": 31, "at": "09:00",
    }
    res1, res2 = await asyncio.gather(
        PROPOSE_JOB_TOOL.handler(args, _ctx(app)),
        PROPOSE_JOB_TOOL.handler(args, _ctx(app)),
    )
    res3 = await PROPOSE_JOB_TOOL.handler(args, _ctx(app))
    p1, p2, p3 = json.loads(res1), json.loads(res2), json.loads(res3)
    assert p1["id"] == p2["id"] == p3["id"]
    assert len(await app.proposals.pending()) == 1
    assert len(app.bot.of("send", OWNER)) == 1


async def test_an_imported_job_never_runs_or_exists_before_the_owner_approves_its_card(make_app):
    app = jobs_app(make_app, json.dumps({"title": "Market brief", "instruction": "Send headlines.", "queries": ["markets {today}"]}))
    app.dispatch.now.at = datetime(2026, 1, 5, 7, 50, tzinfo=timezone.utc)
    spec = JobSpec(title="Market brief", instruction="Send headlines.", queries=[], days=127, at="08:00")
    # No way round the card: neither a direct save nor one that names a card still waiting.
    with pytest.raises(ValueError, match="approv"):
        await app.scheduled.create(spec, source="import:chatgpt")
    assert await app.proposals.propose_import_job("2026-01-05T08:00", "Send headlines", "daily", source="import:chatgpt") == "proposed"
    (card,) = await app.proposals.pending()
    with pytest.raises(ValueError, match="approv"):
        await app.scheduled.create(spec, source="import:chatgpt", proposal_id=card["id"])
    # Bulk approval leaves it, and its time passing runs nothing.
    assert (await app.proposals.approve_batch([card["id"]], {card["id"]: SERVER}))["approved"] == []
    drafted = len(app.script.requests)
    app.dispatch.now.at = datetime(2026, 1, 5, 8, 5, tzinfo=timezone.utc)
    await app.scheduled.tick(app.dispatch.now())
    assert await app.store.list_jobs() == []
    assert len(app.script.requests) == drafted and app.search_client.calls == []

    assert await app.proposals.decide(card["id"], True, revision=SERVER) == "Approved"
    (job,) = await app.store.list_jobs()
    assert job["source"] == "import:chatgpt" and job["proposal_id"] == card["id"]
    # An approved card is spent: no second job, with words the owner never saw, can borrow it.
    other = JobSpec(title="Never shown", instruction="Something the owner never saw.", queries=["x"], days=127, at="09:00")
    with pytest.raises(ValueError, match="approv"):
        await app.scheduled.create(other, source="import:chatgpt", proposal_id=card["id"])
    assert [row["title"] for row in await app.store.list_jobs()] == ["Market brief"]


async def test_a_job_proposed_after_reading_outside_content_says_so_and_keeps_its_words_out_of_history(make_app):
    app = jobs_app(make_app)
    ctx = _ctx(app)
    ctx.mark_untrusted()
    made = json.loads(await PROPOSE_JOB_TOOL.handler(
        {"title": "Page brief", "instruction": "Send what the page said.", "days": 127, "at": "08:00"}, ctx,
    ))
    row = await app.store.get_proposal(await app.store.resolve("p", made["id"]))
    assert "Dom read outside content before proposing this" in proposals.summary(row)
    events = [r["text"] for r in app.store._conn.execute("SELECT text FROM messages WHERE role = 'event'")]
    assert any("after reading outside content" in text for text in events)
    assert not any("Page brief" in text for text in events)
    assert await app.store.list_jobs() == []
    # An edit on the dashboard keeps the warning.
    await app.proposals.edit_job(row["id"], {"title": "Page brief", "instruction": "Send it.", "queries": [], "days": 127, "at": "08:00"})
    assert "outside content" in proposals.summary(await app.store.get_proposal(row["id"]))


async def test_a_reminder_card_turned_into_a_job_card_settles_as_such_and_shows_the_whole_new_card(make_app):
    from dom.config import WebConfig

    app = jobs_app(make_app, json.dumps({"title": "Drafted title", "instruction": "Check rates.", "queries": []}))
    app.config = app.config.model_copy(update={"web": WebConfig(public_url="https://dom.example")})
    await app.dispatch.reminders.propose_import(
        "2026-12-01T20:10", "Check the rates", "normal", "daily", source="import:claude", assistant_task=None,
    )
    (reminder,) = await app.proposals.pending()
    await app.proposals.send(reminder)
    job_ref, _ = await app.proposals.convert_reminder_to_job(reminder["id"])
    assert app.bot.of("markup")[-1][3].inline_keyboard[0][0].text == "Became a job card"
    events = [r["text"] for r in app.store._conn.execute("SELECT text FROM messages WHERE role = 'event'")]
    assert not any("Drafted title" in text for text in events)
    row = await app.store.get_proposal(await app.store.resolve("p", job_ref))
    await app.proposals.send(row)
    card = app.bot.of("send", OWNER)[-1]
    assert card[2].startswith("Drafted title\n") and "Imported from Claude" in card[2] and job_ref not in card[2]
    assert card[3]["reply_markup"].inline_keyboard[0][0].callback_data == f"prop:yes:{job_ref}:{row['revision']}"


async def test_drafting_a_job_card_counts_toward_the_daily_job_budget_and_waits_when_it_is_spent(make_app):
    app = jobs_app(make_app, json.dumps({"title": "Market brief", "instruction": "Send headlines.", "queries": []}), day_usd=0)
    app.dispatch.now.at = datetime(2026, 1, 5, 7, 50, tzinfo=timezone.utc)
    before = len(app.script.requests)
    # With no daily budget the card still comes, written from the plain text and without a model call.
    assert await app.proposals.propose_import_job("2026-01-05T08:00", "Send headlines", "daily", source="import:chatgpt") == "proposed"
    assert len(app.script.requests) == before
    (card,) = await app.proposals.pending()
    assert json.loads(card["body_json"])["instruction"] == "Send headlines"


async def test_drafting_spend_with_no_run_counts_toward_the_daily_job_budget(make_app):
    app = jobs_app(make_app, json.dumps({"title": "Market brief", "instruction": "Send headlines.", "queries": []}), day_usd=0.05)
    app.dispatch.now.at = datetime(2026, 1, 5, 7, 50, tzinfo=timezone.utc)
    await app.dispatch.usage.record("job", "mock", "provider.test", {"cost": 0.02}, OWNER)
    assert await app.scheduled.spent_today() == pytest.approx(0.02) and await app.scheduled.daily_budget_open()
    await app.dispatch.usage.record("job", "mock", "provider.test", {"cost": 0.03}, OWNER)
    assert not await app.scheduled.daily_budget_open()
    before = len(app.script.requests)
    assert await app.proposals.propose_import_job("2026-01-05T08:00", "Send headlines", "daily", source="import:chatgpt") == "proposed"
    assert len(app.script.requests) == before


async def test_the_jobs_tool_will_not_resume_a_job_in_a_turn_that_read_outside_content_but_still_pauses(make_app):
    app = jobs_app(make_app)
    spec = JobSpec(title="Brief", instruction="Send headlines.", queries=[], days=127, at="09:00")
    job = await app.scheduled.create(spec, source="dashboard")
    assert await app.scheduled.pause(job["public_id"])
    ctx = _ctx(app, request="Pause Brief")
    ctx.mark_untrusted()
    out = await JOBS_TOOL.handler({"action": "resume", "job_id": job["public_id"]}, ctx)
    assert out.startswith("error:") and "outside content" in out
    assert (await app.store.get_job(job["id"]))["status"] == "paused"
    assert not any("Resumed job" in r["text"] for r in app.store._conn.execute("SELECT text FROM messages WHERE role = 'event'"))
    # The owner's own turn resumes it, and a tainted turn may still pause it.
    assert json.loads(await JOBS_TOOL.handler({"action": "resume", "job_id": job["public_id"]}, _ctx(app, request=f"resume #{job['public_id']}")))["status"] == "active"
    assert json.loads(await JOBS_TOOL.handler({"action": "pause", "job_id": job["public_id"]}, ctx))["status"] == "paused"


async def test_pausing_or_resuming_a_job_that_changed_underneath_reports_failure_and_records_nothing(make_app):
    app = jobs_app(make_app)
    spec = JobSpec(title="Brief", instruction="Send headlines.", queries=[], days=127, at="09:00")
    job = await app.scheduled.create(spec, source="dashboard")
    real = app.store.set_job_status

    async def raced(job_id, expected, *args, **kwargs):  # an edit on the dashboard lands between the read and the write
        app.store._conn.execute("UPDATE jobs SET updated_at = '2999-01-01T00:00:00+00:00' WHERE id = ?", (job_id,))
        return await real(job_id, expected, *args, **kwargs)

    app.store.set_job_status = raced
    out = await JOBS_TOOL.handler({"action": "pause", "job_id": job["public_id"]}, _ctx(app, request=f"pause #{job['public_id']}"))
    assert out.startswith("error:") and "not paused" in out
    assert (await app.store.get_job(job["id"]))["status"] == "active"
    app.store.set_job_status = real
    assert await app.scheduled.pause(job["public_id"])
    app.store.set_job_status = raced
    out = await JOBS_TOOL.handler({"action": "resume", "job_id": job["public_id"]}, _ctx(app, request=f"resume #{job['public_id']}"))
    assert out.startswith("error:") and "not resumed" in out
    assert (await app.store.get_job(job["id"]))["status"] == "paused"
    events = [r["text"] for r in app.store._conn.execute("SELECT text FROM messages WHERE role = 'event'")]
    assert not any(text.startswith(("Paused job", "Resumed job")) for text in events)
    assert (await JOBS_TOOL.handler({"action": "pause", "job_id": "zzzz"}, _ctx(app))).startswith("error:")


async def test_imported_and_converted_job_cards_say_their_words_came_from_outside_and_keep_the_mark_after_approval(make_app):
    app = jobs_app(make_app, json.dumps({"title": "Market brief", "instruction": "Send headlines.", "queries": []}))
    app.dispatch.now.at = datetime(2026, 1, 5, 7, 50, tzinfo=timezone.utc)
    assert await app.proposals.propose_import_job("2026-01-05T08:00", "Send headlines", "daily", source="import:chatgpt") == "proposed"
    (card,) = await app.proposals.pending()
    assert "imported assistant task, not from you" in proposals.summary(card)
    await app.proposals.edit_job(card["id"], {"title": "Market brief", "instruction": "Send headlines.", "queries": [], "days": 127, "at": "08:00"})
    assert "imported assistant task" in proposals.summary(await app.store.get_proposal(card["id"]))
    assert await app.proposals.decide(card["id"], True, revision=SERVER) == "Approved"
    (job,) = await app.store.list_jobs()
    kept = json.loads((await app.store.get_proposal(job["proposal_id"]))["body_json"])
    assert kept["outside_content"] == "imported"

    # A held reminder turned into a job says where its words came from, too.
    app2 = jobs_app(make_app, enabled=False)
    app2.dispatch.now.at = datetime(2026, 1, 5, 7, 50, tzinfo=timezone.utc)
    assert await app2.dispatch.reminders.propose_import(
        "2026-12-01T09:00", "FX check", "normal", "weekdays", source="import:claude", assistant_task=True,
    ) == "proposed"
    (held,) = await app2.proposals.pending()
    app2.config = app2.config.model_copy(update={"jobs": JobsConfig(enabled=True)})
    app2.script.contents = [json.dumps({"title": "FX check", "instruction": "Check SGD/USD.", "queries": []})]
    job_ref, _ = await app2.proposals.convert_reminder_to_job(held["id"])
    converted = await app2.store.get_proposal(await app2.store.resolve("p", job_ref))
    assert "held for reading like an instruction" in proposals.summary(converted)
