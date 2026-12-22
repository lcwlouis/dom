"""Job history reads: a fixed number of store calls for the jobs page, and which runs it and `latest_job_runs` show."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest

from test_scheduled import NOW, create, ready
from test_web_api_jobs import SAME_SITE

TODAY = NOW.date().isoformat()
YESTERDAY = (NOW - timedelta(days=1)).date().isoformat()


def add_run(app, job, slot, state="sent", **values):
    row = {"job_id": job["id"], "slot": slot, "state": state, "started_at": NOW.isoformat(), **values}
    return app.store._conn.execute(
        f"INSERT INTO job_runs ({', '.join(row)}) VALUES ({', '.join('?' for _ in row)})", tuple(row.values()),
    ).lastrowid


def add_previews(app, job, count, **values):
    for n in range(count):
        add_run(app, job, f"preview:{(NOW + timedelta(seconds=n)).isoformat()}", "preview", **values)


def add_card(app, job, body_json):
    card = app.store._conn.execute(
        "INSERT INTO proposals (kind, title, body_json, source, status, created_at) "
        "VALUES ('job', 'Card', ?, 'dm', 'approved', ?)",
        (body_json, NOW.isoformat()),
    ).lastrowid
    app.store._conn.execute("UPDATE jobs SET proposal_id = ? WHERE id = ?", (card, job["id"]))


async def page(browser, app):
    async with browser(app) as client:
        response = await client.get("/api/work/jobs", headers=SAME_SITE)
    assert response.status_code == 200, response.text
    return {job["title"]: job for job in response.json()["jobs"]}


async def test_the_page_makes_the_same_number_of_store_calls_however_many_jobs_there_are(make_app, browser, monkeypatch):
    app = await ready(make_app, active_limit="unlimited")
    calls = []
    run = app.store._run

    async def counted(fn, *args):
        calls.append(fn)
        return await run(fn, *args)

    async def count():
        calls.clear()
        shown = await page(browser, app)
        return len(shown), len(calls)

    monkeypatch.setattr(app.store, "_run", counted)
    counts = [await count()]
    for size in (1, 9):  # each has a card and no run today, the costliest shape for a read per job
        for n in range(size):
            job = await create(app, title=f"Job {size}-{n}")
            add_card(app, job, "{}")
            add_run(app, job, YESTERDAY)
        counts.append(await count())
    assert [jobs for jobs, _ in counts] == [0, 1, 10]
    assert len({made for _, made in counts}) == 1, f"(jobs, store calls): {counts}"


async def test_todays_and_the_last_scheduled_run_outlive_more_previews_than_the_page_reads(make_app, browser):
    app = await ready(make_app)
    done, earlier, previewed, retrying = [
        await create(app, title=title, days=127) for title in ("Done", "Earlier", "Previewed", "Retrying")
    ]
    app.dispatch.now.at = NOW + timedelta(minutes=5)  # past 08:00, so only the retry time is still ahead today
    last = add_run(app, done, TODAY, output="Today's brief", cost_usd=0.5, finished_at=NOW.isoformat())
    add_run(app, earlier, YESTERDAY, "failed", detail="search failed")
    retry = NOW + timedelta(minutes=20)
    add_run(app, retrying, TODAY, "deferred", retry_at=retry.isoformat())
    for job in (done, earlier, previewed, retrying):
        add_previews(app, job, 25, cost_usd=0.02)

    jobs = await page(browser, app)
    assert (jobs["Done"]["today_slot_done"], jobs["Done"]["today_slot_state"]) == (True, "sent")
    assert (jobs["Done"]["last_run"]["id"], jobs["Done"]["last_run"]["output"]) == (last, "Today's brief")
    assert jobs["Done"]["next_run"].startswith("Tomorrow")
    assert (jobs["Earlier"]["today_slot_done"], jobs["Earlier"]["last_run"]["slot"]) == (False, YESTERDAY)
    assert jobs["Earlier"]["last_run"]["state"] == "failed" and jobs["Earlier"]["last_run"]["is_preview"] is False
    assert jobs["Previewed"]["last_run"] is None and jobs["Previewed"]["today_slot_done"] is False
    assert jobs["Retrying"]["next_run_iso"] is not None and jobs["Retrying"]["last_run"]["state"] == "deferred"
    assert jobs["Retrying"]["next_run"] == f"Today {jobs['Retrying']['last_run']['retry_at']}"
    # The cost estimate still reads only the recent runs, so an older priced run does not come back into it.
    assert {job["avg_cost"] for job in jobs.values()} == {0.02}


async def test_run_summaries_are_bounded_newest_first_and_never_mix_jobs(make_app):
    app = await ready(make_app)
    first, second, unused = [await create(app, title=title) for title in ("First", "Second", "Unused")]
    for n in range(8):  # interleaved, so neither job's runs sit together by id
        for job in (first, second):
            add_run(app, job, (NOW - timedelta(days=n)).date().isoformat(), cost_usd=job["id"] + n / 10)
    app.store._conn.execute(
        "INSERT INTO job_runs (job_id, slot, state, started_at) VALUES (NULL, 'preview:card', 'preview', ?)", (NOW.isoformat(),),
    )

    found = await app.store.job_run_summaries(TODAY, limit=3)
    assert set(found) == {first["id"], second["id"], unused["id"]}
    for job in (first, second):
        expected = await app.store.job_runs(job["id"], limit=3)
        assert found[job["id"]]["recent"] == [
            {key: run[key] for key in ("job_id", "slot", "state", "cost_usd")} for run in expected
        ]
        assert found[job["id"]]["today"]["slot"] == TODAY
        assert found[job["id"]]["latest"]["id"] == expected[0]["id"]
    assert found[unused["id"]] == {"recent": [], "today": None, "latest": None}


async def test_latest_job_runs_takes_the_highest_id_and_ignores_previews(make_app):
    app = await ready(make_app)
    assert await app.store.latest_job_runs() == {}
    ran, previewed, unused = [await create(app, title=title) for title in ("Ran", "Previewed", "Unused")]
    add_run(app, ran, TODAY, started_at=(NOW + timedelta(days=1)).isoformat())
    add_run(app, ran, YESTERDAY, "held")  # an older slot and start, but recorded last
    for job in (ran, previewed):
        add_previews(app, job, 25)

    assert await app.store.latest_job_runs() == {ran["id"]: {"slot": YESTERDAY, "state": "held"}}
    found = await app.store.job_run_summaries(TODAY)
    assert (found[ran["id"]]["latest"]["slot"], found[ran["id"]]["today"]["state"]) == (YESTERDAY, "sent")
    assert unused["id"] not in await app.store.latest_job_runs()


@pytest.mark.parametrize(("body", "mark"), [
    (json.dumps({"outside_content": "imported"}), "imported"),
    (json.dumps({"outside_content": "held"}), "held"),
    (json.dumps({"outside_content": "read"}), "read"),
    (json.dumps({"outside_content": True}), "read"),
    (json.dumps({"outside_content": "a new kind"}), "read"),
    (json.dumps({"outside_content": ""}), ""),
    (json.dumps({"outside_content": {}}), ""),
    ("{}", ""),
    ("{not json", ""),
])
async def test_each_job_shows_only_its_own_cards_outside_mark(make_app, browser, body, mark):
    app = await ready(make_app)
    carded, own = await create(app, title="Carded"), await create(app, title="Own")
    add_card(app, carded, body)
    jobs = await page(browser, app)
    assert (jobs["Carded"]["outside_content"], jobs["Own"]["outside_content"]) == (mark, "")


async def test_job_tool_gets_actual_runs_in_one_query_and_never_returns_run_content(make_app):
    from dom.tools import JOBS_TOOL
    from test_scheduled_cards import _ctx

    app = await ready(make_app, active_limit="unlimited")
    for n in range(9):
        job = await create(app, title=f"Job {n}")
        add_run(app, job, YESTERDAY, output="sensitive report")
        add_previews(app, job, 26, output="sensitive preview")
    queries = []
    app.store._conn.set_trace_callback(queries.append)
    try:
        answer = await JOBS_TOOL.handler({"action": "list"}, _ctx(app))
    finally:
        app.store._conn.set_trace_callback(None)
    results = json.loads(answer)
    assert len(results) == 9 and "sensitive" not in answer
    assert all(row["last_run"] == {"date": YESTERDAY, "state": "sent"} for row in results)
    assert len([q for q in queries if "FROM job_runs" in q]) == 1
