"""The Work JSON API: auth, same-origin, validation and writes through to the store, worker and home."""

import asyncio
from datetime import date, timedelta

import pytest

from dom.briefs import write_brief
from dom.selfwork import task_files
from dom.skills import Skill, is_retired, skill_hash, write_skill

from test_desktop_worker import call, wait_status, wait_task, worker_for
from test_web_api_memory_chats import JSON
from test_web_desktop import two_containers
from tghelpers import OWNER, ref, update_happened

WRITES = [
    ("/api/work/desk/computer", {"action": "start"}),
    ("/api/work/desk/done", {"task_id": 1, "steps": 0}),
    ("/api/work/desk/delete", {"id": 1, "expected": "x"}),
    ("/api/work/desk/cancel", {"id": 1}),
    ("/api/work/own/cancel", {"id": 1}),
    ("/api/work/own/delete", {"id": 1, "expected": "x"}),
    ("/api/work/skills/action", {"name": "notes", "action": "retire"}),
    ("/api/work/reminders/cancel", {"id": 1}),
    ("/api/work/reminders/delete", {"id": 1, "expected": "x"}),
    ("/api/work/reminders/bulk", {"action": "cancel", "items": [{"id": 1, "expected": "x"}]}),
    ("/api/work/reminders/reinstate", {"id": 1, "expected": "x"}),
    ("/api/work/reminders/create", {"text": "x", "date": "2026-01-02", "time": "09:00", "key": "k" * 16}),
]
READS = ["desk", "own", "reminders", "briefs"]


@pytest.mark.parametrize(("path", "body"), WRITES)
async def test_every_write_needs_auth_a_same_origin_json_request(make_app, browser, path, body):
    async with browser(make_app()) as client:
        assert (await client.post(path, json=body, headers={"Authorization": "", **JSON})).status_code == 403
        assert (await client.post(path, json=body)).status_code == 403  # no Origin
        assert (await client.post(path, json=body, headers={"Origin": "https://evil.example.org"})).status_code == 403
        assert (await client.post(path, content="{}", headers={"Origin": JSON["Origin"], "Content-Type": "text/plain"})).status_code == 403


@pytest.mark.parametrize("name", READS)
async def test_reads_need_the_dashboard_auth(make_app, browser, name):
    async with browser(make_app()) as client:
        assert (await client.get(f"/api/work/{name}", headers={"Authorization": ""})).status_code == 403
        assert (await client.get(f"/api/work/{name}")).status_code == 200


async def test_the_desk_is_off_without_a_desktop(make_app, browser):
    async with browser(make_app()) as client:
        desk = (await client.get("/api/work/desk")).json()
        assert desk["enabled"] is False and desk["task"] is None and desk["containers"] == []
        refused = await client.post("/api/work/desk/computer", headers=JSON, json={"action": "start"})
        assert refused.status_code == 409


async def test_desk_shows_containers_and_starts_the_chosen_one(make_app, browser):
    app = make_app()
    fleet, computers = two_containers(app)
    task = await app.store.enqueue_desktop_task(OWNER, "read the shop manuals", "shop")
    async with browser(app) as client:
        main = (await client.get("/api/work/desk")).json()
        assert main["enabled"] and main["container"] == "default" and main["task"] is None and main["on_this_machine"] is False
        assert main["viewer"] == "/desktop/vnc/index.html"
        assert [(c["name"], c["selected"]) for c in main["containers"]] == [("default", True), ("shop", False)]
        shop = (await client.get("/api/work/desk", params={"container": "shop"})).json()
        assert shop["task"]["id"] == ref(app, "d", task) and shop["task"]["brief"] == "read the shop manuals"
        assert shop["viewer"] == "/desktop/vnc/index.html?container=shop" and shop["containers"][1]["selected"] is True
        assert (await client.get("/api/work/desk", params={"container": "nope"})).status_code == 404

        started = await client.post("/api/work/desk/computer", headers=JSON, json={"action": "start", "container": "shop"})
        assert started.status_code == 200 and started.json()["ok"] is True and started.json()["message"] == "Computer ready."
        assert (computers["shop"].started, computers["default"].started) == (1, 0)
        assert started.json()["status"] == "ready" and started.json()["container"] == "shop"
        for bad in ({"action": "reboot"}, {"action": "start", "extra": 1}, {}):
            assert (await client.post("/api/work/desk/computer", headers=JSON, json=bad)).status_code == 422
        assert (await client.post("/api/work/desk/computer", headers=JSON, json={"action": "start", "container": "nope"})).status_code == 404


async def test_stopping_the_computer_waits_for_the_task_and_never_stops_a_remote_one(make_app, browser):
    app = make_app()
    fleet, computers = two_containers(app)
    async with browser(app) as client:
        # The fake computers are not local ones, so Dom refuses to stop them.
        refused = await client.post("/api/work/desk/computer", headers=JSON, json={"action": "stop"})
        assert refused.status_code == 409 and "remote computer" in refused.json()["detail"]


async def test_a_stop_answers_at_once_and_the_dashboard_keeps_serving_while_docker_stops(make_app, browser, monkeypatch):
    import asyncio

    import dom.web.desktop as desktop_web
    from test_web_desktop import Computer

    class SlowStop(Computer):
        """A local computer whose `docker stop` takes as long as the test says."""

        def __init__(self, url):
            super().__init__(url)
            self.release = asyncio.Event()

        async def stop(self):
            await self.release.wait()
            self.state = "stopped"

    app = make_app()
    fleet, computers = two_containers(app)
    slow = computers["default"] = SlowStop("https://main.example.org")
    fleet.lanes.pop("default")
    lane = fleet.lane("default")
    monkeypatch.setattr(desktop_web, "LocalSandbox", SlowStop)
    async with browser(app) as client:
        stopped = await asyncio.wait_for(client.post("/api/work/desk/computer", headers=JSON, json={"action": "stop"}), 2)
        assert stopped.status_code == 200 and stopped.json()["ok"] is True
        assert stopped.json()["message"] == "Stopping the computer." and stopped.json()["status"] == "stopping"
        # Other pages are served while the container is still stopping, and a second stop or a start waits.
        assert (await asyncio.wait_for(client.get("/api/home"), 2)).status_code == 200
        assert (await client.get("/api/work/desk")).json()["status"] == "stopping"
        again = await client.post("/api/work/desk/computer", headers=JSON, json={"action": "start"})
        assert again.json()["message"] == "The computer is still stopping." and slow.started == 0
        slow.release.set()
        await lane.stopping
        assert (await client.get("/api/work/desk")).json()["status"] == "stopped"


async def test_desk_handoff_resumes_through_done_and_a_stale_one_says_so(make_app, browser):
    app = make_app()
    worker = await worker_for(app, call("handoff", reason="Sign in <here>"), call("finish", result="Done"), {"content": "invalid"})
    task_id = await worker.enqueue(OWNER, "Example")
    row = await wait_status(app, task_id, "waiting_owner")
    async with browser(app) as client:
        desk = (await client.get("/api/work/desk")).json()
        assert desk["task"]["status"] == "waiting_owner" and desk["task"]["error"] == "Sign in <here>"
        assert (await client.post("/api/work/desk/done", headers=JSON, json={"task_id": ref(app, "d", task_id)})).status_code == 422
        done = await client.post("/api/work/desk/done", headers=JSON, json={"task_id": ref(app, "d", task_id), "steps": row["steps"]})
        assert done.status_code == 200 and done.json()["ok"] is True and done.json()["message"] == "Task resumed."
        await wait_task(worker)
        again = await client.post("/api/work/desk/done", headers=JSON, json={"task_id": ref(app, "d", task_id), "steps": row["steps"]})
        assert again.json()["ok"] is False and again.json()["message"] == "The handoff has already ended."
    assert any("Resumed desktop task" in e.text for e in await app.store.get_recent_chat_window(str(OWNER), 10))


async def test_desk_history_delete_refuses_active_and_stale_rows(make_app, browser):
    app = make_app()
    active = await app.store.enqueue_desktop_task(OWNER, "Still running")
    done = await app.store.enqueue_desktop_task(OWNER, "Finished task", container="other")
    await app.store.update_desktop_task(done, OWNER, ("queued",), "done", result="All set")
    row = await app.store.get_desktop_task(OWNER, done)
    async with browser(app) as client:
        history = (await client.get("/api/work/desk")).json()["history"]
        assert [item["id"] for item in history] == [ref(app, "d", done)] and history[0]["result"] == "All set"
        assert history[0]["created_at"] == row["created_at"]
        remove = lambda task, expected: client.post("/api/work/desk/delete", headers=JSON, json={"id": ref(app, "d", task) if isinstance(task, int) else task, "expected": expected})  # noqa: E731
        busy = await remove(active, (await app.store.get_desktop_task(OWNER, active))["created_at"])
        assert busy.status_code == 409
        assert (await remove(done, "2000-01-01T00:00:00+00:00")).status_code == 409
        assert (await remove("d" + "f" * 15, "x")).status_code == 404
        assert await app.store.get_desktop_task(OWNER, done) is not None
        ok = await remove(done, row["created_at"])
        assert ok.status_code == 200 and ok.json()["message"] == f"Deleted desktop task #{row['public_id']}." and ok.json()["history"] == []
        assert await app.store.get_desktop_task(OWNER, done) is None


async def planned_tasks(app):
    now = app.dispatch.now()
    return await app.store.add_self_tasks([
        {"goal": "Active plan", "why": "Curious", "tools": ["browse"], "sites": ["example.org"], "minutes": 5, "steps": 10},
        {"goal": "Finished plan", "why": "Done", "tools": ["browse"], "sites": [], "minutes": 5, "steps": 10},
    ], now, now)


async def test_task_history_omits_the_skill_scan_on_request(make_app, browser, monkeypatch):
    from dom.web import api_work

    app = make_app()
    planned, _ = await planned_tasks(app)
    scans = []

    async def inventory(app):
        scans.append(True)
        return {"rows": [dict(name="A", description="", body="secret", hash="h", retired=False)]}

    monkeypatch.setattr(api_work, "_skills", inventory)
    async with browser(app) as client:
        params = {"own": planned["public_id"]}
        reduced = (await client.get("/api/work/own", params={**params, "skills": "false"})).json()
        assert not scans and reduced["skills"] == []
        full = (await client.get("/api/work/own", params=params)).json()
        assert scans == [True] and full["skills"][0]["body"] == "secret"
        assert reduced == {**full, "skills": []}


async def test_own_work_lists_tasks_serves_screenshots_and_cancels(make_app, browser):
    app = make_app()
    planned, finished = await planned_tasks(app)
    await app.store.update_self_task(finished["id"], ("planned",), "done", result="Found notes", files=["shot.png"])
    shots = task_files(app.home.root, finished["public_id"])
    shots.mkdir(parents=True)
    (shots / "shot.png").write_bytes(b"\x89PNG\r\n\x1a\nfake")
    async with browser(app) as client:
        own = (await client.get("/api/work/own")).json()
        assert {t["goal"] for t in own["tasks"]} == {"Active plan", "Finished plan"}
        done = next(t for t in own["tasks"] if t["id"] == finished["public_id"])
        assert done["result"] == "Found notes" and done["files"] == ["shot.png"] and done["tools"] == ["browse"]
        assert "tools_json" not in done and done["build"] is None  # a reading night has no build
        image = await client.get(f"/api/work/own/{finished['public_id']}/files/shot.png")
        assert image.status_code == 200 and image.headers["content-type"] == "image/png"
        assert (await client.get(f"/api/work/own/{finished['public_id']}/files/..%2Fx.png")).status_code == 404
        assert (await client.get(f"/api/work/own/{finished['public_id']}/files/missing.png")).status_code == 404
        (app.home.root / "secret.txt").write_text("not for the browser")
        (shots / "link.png").symlink_to(app.home.root / "secret.txt")  # a link in the task folder is never followed
        assert (await client.get(f"/api/work/own/{finished['public_id']}/files/link.png")).status_code == 404
        assert (await client.get(f"/own-work/{finished['id']}/files/link.png")).status_code == 404

        cancelled = await client.post("/api/work/own/cancel", headers=JSON, json={"id": planned["public_id"]})
        assert cancelled.json()["ok"] is True and cancelled.json()["message"] == f"Cancelled task #{planned['public_id']}."
        assert (await app.store.get_self_task(planned["id"]))["status"] != "planned"
        again = await client.post("/api/work/own/cancel", headers=JSON, json={"id": planned["public_id"]})
        assert again.json()["ok"] is False and "had already finished" in again.json()["message"]
        assert (await client.post("/api/work/own/cancel", headers=JSON, json={"id": 0})).status_code == 422


async def test_own_work_delete_refuses_active_and_stale_and_archives_the_rest(make_app, browser):
    app = make_app()
    planned, finished = await planned_tasks(app)
    await app.store.update_self_task(finished["id"], ("planned",), "done", result="Found notes")
    async with browser(app) as client:
        remove = lambda task, expected: client.post("/api/work/own/delete", headers=JSON, json={"id": task.get("public_id", task["id"]), "expected": expected})  # noqa: E731
        assert (await remove(planned, planned["announced_at"])).status_code == 409
        assert (await remove(finished, "1999-01-01T00:00:00+00:00")).status_code == 409
        assert (await remove({"id": 9999}, "x")).status_code == 404
        ok = await remove(finished, finished["announced_at"])
        assert ok.status_code == 200 and ok.json()["message"] == f"Deleted task #{finished['public_id']}."
        assert await app.store.get_self_task(finished["id"]) is None
        assert [t["id"] for t in ok.json()["tasks"]] == [planned["public_id"]]


async def test_skills_retire_restore_and_delete_with_the_hash(make_app, browser):
    app = make_app()
    write_skill(app.home, Skill("notes", "Take structured notes", "Open the page and write a brief note."), "")
    async with browser(app) as client:
        act = lambda **body: client.post("/api/work/skills/action", headers=JSON, json=body)  # noqa: E731
        listed = (await client.get("/api/work/own")).json()["skills"]
        assert [(s["name"], s["retired"]) for s in listed] == [("notes", False)] and listed[0]["hash"] == skill_hash(app.home, "notes")

        retired = await act(name="notes", action="retire")
        assert retired.status_code == 200 and retired.json()["message"] == "Retired skill notes."
        assert retired.json()["skills"][0]["retired"] is True and is_retired(app.home, "notes")
        assert (await act(name="notes", action="retire")).status_code == 409  # already retired
        restored = await act(name="notes", action="restore")
        assert restored.json()["message"] == "Restored skill notes." and not is_retired(app.home, "notes")

        assert (await act(name="Bad Name", action="delete", expected="x")).status_code == 404
        assert (await act(name="notes", action="delete")).status_code == 409  # no hash
        assert (await act(name="notes", action="delete", expected="0" * 64)).status_code == 409  # stale
        assert (app.home.root / "skills" / "notes" / "SKILL.md").is_file()
        deleted = await act(name="notes", action="delete", expected=skill_hash(app.home, "notes"))
        assert deleted.status_code == 200 and deleted.json()["message"] == "Deleted skill notes." and deleted.json()["skills"] == []
        assert not (app.home.root / "skills" / "notes").exists()
        assert (await act(name="notes", action="restore")).status_code == 404
        assert (await act(name="notes", action="explode")).status_code == 422


async def test_reminders_list_cancel_and_delete_with_the_stamp(make_app, browser):
    app = make_app()
    first = await app.dispatch.reminders.create("2026-06-01T12:00", "First reminder")
    second = await app.dispatch.reminders.create("2026-06-02T09:30", "Second reminder")
    row = await app.store.get_reminder(OWNER, first)
    async with browser(app) as client:
        listed = (await client.get("/api/work/reminders")).json()["reminders"]
        assert {r["id"]: r["text"] for r in listed} == {ref(app, "r", first): "First reminder", ref(app, "r", second): "Second reminder"}
        assert all(r["status"] == "active" and r["due"] for r in listed)

        cancelled = await client.post("/api/work/reminders/cancel", headers=JSON, json={"id": ref(app, "r", first)})
        assert cancelled.json()["ok"] is True and cancelled.json()["message"] == f"Cancelled reminder #{ref(app, 'r', first)}."
        assert next(r for r in cancelled.json()["reminders"] if r["id"] == ref(app, "r", first))["status"] != "active"
        again = await client.post("/api/work/reminders/cancel", headers=JSON, json={"id": ref(app, "r", first)})
        assert again.json()["ok"] is False and "no longer active" in again.json()["message"]

        remove = lambda reminder, expected: client.post("/api/work/reminders/delete", headers=JSON, json={"id": ref(app, "r", reminder) if isinstance(reminder, int) else reminder, "expected": expected})  # noqa: E731
        assert (await remove(ref(app, "r", first), "1999-01-01T00:00:00+00:00")).status_code == 409
        assert (await remove("r" + "f" * 15, "x")).status_code == 404
        ok = await remove(ref(app, "r", first), row["created_at"])
        assert ok.status_code == 200 and [r["id"] for r in ok.json()["reminders"]] == [ref(app, "r", second)]
        assert await app.store.get_reminder(OWNER, first) is None


async def test_briefs_list_their_blocks_and_never_the_private_folder(make_app, browser):
    app = make_app()
    async with browser(app) as client:
        assert (await client.get("/api/work/briefs")).json() == {"briefs": []}
        write_brief(app.home, date(2026, 11, 20), title="Quieter nights", problem="He wakes too often.",
                    proposal="- Sleep later\n- Check the clock", acceptance="1. No wake-ups")
        briefs = (await client.get("/api/work/briefs")).json()["briefs"]
        assert len(briefs) == 1 and briefs[0]["title"] == "Quieter nights"
        assert "He wakes too often." in briefs[0]["markdown"]
        assert {block["kind"] for block in briefs[0]["blocks"]} >= {"heading", "ul"}


async def test_two_stops_at_once_start_one_background_stop_and_a_booting_computer_is_not_stopped(
    make_app, browser, monkeypatch, caplog,
):
    import asyncio

    import dom.web.desktop as desktop_web
    from test_web_desktop import Computer

    class SlowStop(Computer):
        def __init__(self, url, state="ready"):
            super().__init__(url, state)
            self.release = asyncio.Event()
            self.stops = 0

        async def stop(self):
            self.stops += 1
            await self.release.wait()
            raise RuntimeError("docker went away")

    app = make_app()
    fleet, computers = two_containers(app)
    slow = computers["default"] = SlowStop("https://main.example.org")
    fleet.lanes.pop("default")
    lane = fleet.lane("default")
    monkeypatch.setattr(desktop_web, "LocalSandbox", SlowStop)
    async with browser(app) as client:
        slow.state = "starting"
        booting = await client.post("/api/work/desk/computer", headers=JSON, json={"action": "stop"})
        assert booting.json()["message"] == "The computer is still starting." and lane.stopping is None
        slow.state = "ready"

        first, second = await asyncio.gather(*(
            client.post("/api/work/desk/computer", headers=JSON, json={"action": "stop"}) for _ in range(2)
        ))
        assert first.json()["message"] == second.json()["message"] == "Stopping the computer."
        claimed = lane.stopping
        await asyncio.sleep(0)
        assert lane.stopping is claimed and slow.stops == 1
        # An unexpected failure in the background stop is logged, not left for garbage collection.
        slow.release.set()
        await claimed
        assert "background desktop stop failed" in caplog.text


def test_brief_code_blocks_carry_their_fence_language_for_highlighting():
    from dom.briefs import markdown_blocks

    blocks = markdown_blocks("# Title\n\n## Change\n\n```Python extra\nprint('hi')\n```\n\n~~~\nplain\n~~~\n\nText")
    assert blocks == [
        ("heading", ["Change"], ""), ("code", ["print('hi')"], "python"), ("code", ["plain"], ""), ("p", ["Text"], ""),
    ]


async def test_reminders_bulk_cancel_and_delete_report_each_one_they_could_not_do(make_app, browser):
    app = make_app()
    ids = [await app.dispatch.reminders.create(f"2026-06-0{day}T12:00", f"Reminder {day}") for day in (1, 2, 3)]
    stamps = {i: (await app.store.get_reminder(OWNER, i))["created_at"] for i in ids}
    items = lambda *chosen: [{"id": ref(app, "r", i) if i in stamps else i, "expected": stamps.get(i, "x")} for i in chosen]  # noqa: E731
    bulk = lambda action, chosen: client.post(  # noqa: E731
        "/api/work/reminders/bulk", headers=JSON, json={"action": action, "items": chosen},
    )
    async with browser(app) as client:
        for bad in ({"action": "snooze", "items": items(ids[0])}, {"action": "cancel", "items": []},
                    {"action": "cancel", "items": items(*range(1, 102))}, {"action": "cancel", "items": [{"id": 0, "expected": "x"}]},
                    {"action": "cancel", "items": items(ids[0]), "extra": 1}):
            assert (await client.post("/api/work/reminders/bulk", headers=JSON, json=bad)).status_code == 422, bad

        cancelled = (await bulk("cancel", items(ids[0], ids[1], ids[0]))).json()
        assert cancelled["ok"] is True and cancelled["message"] == "Cancelled 2 reminders."
        public = [ref(app, "r", key) for key in ids]
        assert {r["id"]: r["status"] for r in cancelled["reminders"]}[public[2]] == "active"
        assert {r["id"]: r["status"] == "active" for r in cancelled["reminders"]} == {public[0]: False, public[1]: False, public[2]: True}

        again = (await bulk("cancel", items(ids[0], ids[2]))).json()
        assert again["ok"] is False
        assert again["message"] == f"Cancelled 1 of 2 reminders. Reminder #{ref(app, 'r', ids[0])} is no longer active or has changed."

        stale = items(*ids)
        stale[1]["expected"] = "1999-01-01T00:00:00+00:00"
        deleted = (await bulk("delete", stale)).json()
        assert deleted["ok"] is False and deleted["message"].startswith("Deleted 2 of 3 reminders.")
        assert [r["id"] for r in deleted["reminders"]] == [ref(app, "r", ids[1])]  # the changed one stays
        assert await app.store.get_reminder(OWNER, ids[0]) is None and await app.store.get_reminder(OWNER, ids[2]) is None


async def test_a_cancelled_reminder_is_reinstated_and_a_done_one_takes_a_new_time(make_app, browser):
    app = make_app()
    future = await app.dispatch.reminders.create("2026-06-01T12:00", "Water the plants")
    daily = await app.dispatch.reminders.create("2026-01-01T12:30", "Stretch", "normal", "daily")
    once = await app.dispatch.reminders.create("2026-01-01T12:30", "Call the bank")
    await app.dispatch.reminders.cancel(future)
    await app.dispatch.reminders.cancel(daily)
    app.dispatch.now.advance(hours=2)
    await app.store.finish_reminder(once, app.dispatch.now().isoformat(), None)

    async def reinstate(key, **extra):
        stamped = (await app.store.get_reminder(OWNER, key))["created_at"]
        return await client.post("/api/work/reminders/reinstate", headers=JSON, json={"id": ref(app, "r", key), "expected": stamped, **extra})

    async with browser(app) as client:
        listed = {r["id"]: r for r in (await client.get("/api/work/reminders")).json()["reminders"]}
        # Only a settled one-off whose time has passed needs a new time before it can come back.
        assert {r["text"]: r["needs_time"] for r in listed.values()} == {"Water the plants": False, "Stretch": False, "Call the bank": True}

        back = (await reinstate(future)).json()
        assert back["ok"] is True and back["message"] == f"Reinstated reminder #{ref(app, 'r', future)}."
        assert {r["id"]: r["status"] for r in back["reminders"]}[ref(app, "r", future)] == "active"

        assert (await reinstate(daily)).json()["ok"] is True  # a repeating one resumes at its next time
        assert (await app.store.get_reminder(OWNER, daily))["due_at"] == "2026-01-02T12:30:00+00:00"

        refused = await reinstate(once)  # its one time has passed: the owner picks another
        assert refused.status_code == 409 and "time has passed" in refused.json()["detail"]
        assert (await reinstate(once, when="2026-01-01T09:00")).status_code == 409
        assert (await reinstate(once, when="not a time")).status_code == 409
        picked = (await reinstate(once, when="2026-01-05T08:00")).json()
        assert picked["ok"] is True and (await app.store.get_reminder(OWNER, once))["due_at"] == "2026-01-05T08:00:00+00:00"

        gone = await client.post("/api/work/reminders/reinstate", headers=JSON, json={"id": "r" + "f" * 15, "expected": "x"})
        assert gone.status_code == 404
        stale = await client.post("/api/work/reminders/reinstate", headers=JSON, json={
            "id": ref(app, "r", future), "expected": "1999-01-01T00:00:00+00:00",
        })
        assert stale.status_code == 409
        assert (await client.post("/api/work/reminders/reinstate", headers=JSON, json={"id": ref(app, "r", future)})).status_code == 422


async def test_reminders_bulk_reinstate_brings_back_what_it_can_and_reports_the_rest(make_app, browser):
    app = make_app()
    ahead = await app.dispatch.reminders.create("2026-06-01T12:00", "Water the plants")
    past = await app.dispatch.reminders.create("2026-01-01T12:30", "Call the bank")
    live = await app.dispatch.reminders.create("2026-06-02T12:00", "Still going")
    await app.dispatch.reminders.cancel(ahead)
    await app.dispatch.reminders.cancel(past)
    app.dispatch.now.advance(hours=2)  # the second one's time has passed
    items = [{"id": ref(app, "r", key), "expected": (await app.store.get_reminder(OWNER, key))["created_at"]} for key in (ahead, past, live)]
    async with browser(app) as client:
        result = (await client.post("/api/work/reminders/bulk", headers=JSON, json={"action": "reinstate", "items": items})).json()
    assert result["ok"] is False
    assert result["message"].startswith("Reinstated 1 of 3 reminders.")
    assert "time has passed" in result["message"] and "already active" in result["message"]
    statuses = {r["id"]: r["status"] for r in result["reminders"]}
    assert statuses == {ref(app, "r", ahead): "active", ref(app, "r", past): "cancelled", ref(app, "r", live): "active"}

    async with browser(app) as client:
        only = [items[0]]  # already back: nothing left to do, and nothing breaks
        again = (await client.post("/api/work/reminders/bulk", headers=JSON, json={"action": "reinstate", "items": only})).json()
    assert again["ok"] is False and "already active" in again["message"]


async def test_reminders_bulk_cancel_never_cancels_a_new_reminder_that_reused_a_deleted_ones_id(make_app, browser):
    app = make_app()
    first = await app.dispatch.reminders.create("2026-06-01T12:00", "Water the plants")
    stale = (await app.store.get_reminder(OWNER, first))["created_at"]
    await app.store.delete_reminder(OWNER, first, stale, "Deleted in another tab", stale)
    app.dispatch.now.advance(minutes=1)
    reused = await app.dispatch.reminders.create("2026-06-02T12:00", "Call the plumber")
    assert reused > first  # AUTOINCREMENT never reuses the deleted reminder's id
    async with browser(app) as client:
        result = (await client.post(
            "/api/work/reminders/bulk", headers=JSON,
            json={"action": "cancel", "items": [{"id": reused, "expected": stale}]},
        )).json()
    assert result["ok"] is False and "has changed" in result["message"]
    assert (await app.store.get_reminder(OWNER, reused))["status"] == "active"


@pytest.mark.parametrize(("action", "verb", "status"), [
    ("cancel", "Cancelled", "cancelled"),
    ("reinstate", "Reinstated", "active"),
    ("delete", "Deleted", None),
])
async def test_reminders_bulk_counts_each_missing_reminder_separately(make_app, browser, action, verb, status):
    app = make_app()
    live = await app.dispatch.reminders.create("2026-06-01T12:00", "Live reminder")
    app.store._conn.execute("UPDATE id_cutover SET max_id = ? WHERE tbl = 'reminders'", (live,))
    if action == "reinstate":
        assert await app.dispatch.reminders.cancel(live)
    stamp = (await app.store.get_reminder(OWNER, live))["created_at"]
    missing_a, missing_b = "r" + "a" * 15, "r" + "b" * 15

    async with browser(app) as client:
        response = await client.post("/api/work/reminders/bulk", headers=JSON, json={
            "action": action,
            "items": [
                {"id": ref(app, "r", live), "expected": stamp},
                {"id": live, "expected": stamp},  # the legacy and public IDs name the same row
                {"id": missing_a, "expected": "t1"},
                {"id": missing_b, "expected": "t2"},
            ],
        })
        assert response.status_code == 200
        body = response.json()
    assert body["ok"] is False
    assert body["message"].startswith(f"{verb} 1 of 3 reminders.")
    if action == "delete":
        assert body["message"].count("Reminder not found.") == 2
    else:
        assert f"Reminder #{missing_a}" in body["message"]
        assert f"Reminder #{missing_b}" in body["message"]
    row = await app.store.get_reminder(OWNER, live)
    assert (row["status"] if row else None) == status


async def test_desk_cancel_stops_an_active_task_once_and_refuses_without_a_desktop(make_app, browser):
    off = make_app()
    async with browser(off) as client:
        assert (await client.post("/api/work/desk/cancel", headers=JSON, json={"id": 1})).status_code == 409
    app = make_app()
    worker = await worker_for(app, call("handoff", reason="Sign in"), {"content": "invalid"})
    task_id = await worker.enqueue(OWNER, "Example")
    await wait_status(app, task_id, "waiting_owner")
    async with browser(app) as client:
        cancelled = await client.post("/api/work/desk/cancel", headers=JSON, json={"id": ref(app, "d", task_id)})
        assert cancelled.status_code == 200 and cancelled.json()["ok"] is True
        assert cancelled.json()["message"] == f"Cancelled desktop task #{ref(app, 'd', task_id)}." and cancelled.json()["task"] is None
        assert (await app.store.get_desktop_task(OWNER, task_id))["status"] == "cancelled"
        again = await client.post("/api/work/desk/cancel", headers=JSON, json={"id": ref(app, "d", task_id)})
        assert again.json()["ok"] is False and "had already finished" in again.json()["message"]
        assert (await client.post("/api/work/desk/cancel", headers=JSON, json={"id": 0})).status_code == 422


async def test_a_link_to_an_older_task_or_reminder_brings_it_with_the_page(make_app, browser, monkeypatch):
    """Telegram notices link to one item (?task=, ?own=, ?id=): one older than the first page still comes."""
    from dom.web import api_work

    monkeypatch.setattr(api_work, "HISTORY_SHOWN", 25)  # the 26 cancelled reminders below: the oldest is left out
    app = make_app()
    desk_ids = []
    for index in range(22):
        task = await app.store.enqueue_desktop_task(OWNER, f"Task {index}")
        await app.store.update_desktop_task(task, OWNER, ("queued",), "done", result="ok")
        desk_ids.append(task)
    active = await app.store.enqueue_desktop_task(OWNER, "Running now")
    now = app.dispatch.now()
    own = await app.store.add_self_tasks(
        [{"goal": f"Plan {index}", "why": "", "tools": [], "sites": [], "minutes": 5, "steps": 5} for index in range(22)], now, now,
    )
    reminders = [await app.dispatch.reminders.create(f"2030-01-{index + 1:02d}T09:00:00", f"Reminder {index}") for index in range(26)]
    for reminder in reminders:
        await app.dispatch.reminders.cancel(reminder)  # settled ones sort after the active ones, newest first
    for index in range(26):
        await app.dispatch.reminders.create(f"2031-01-{index + 1:02d}T09:00:00", f"Later {index}")
    async with browser(app) as client:
        plain = [row["id"] for row in (await client.get("/api/work/desk")).json()["history"]]
        assert desk_ids[0] not in plain and len(plain) == 19  # the last 20, less the one running
        linked = [row["id"] for row in (await client.get("/api/work/desk", params={"task": ref(app, "d", desk_ids[0])})).json()["history"]]
        assert linked == [*plain, ref(app, "d", desk_ids[0])]
        # The task now is the desk's own; a link to it, or to nothing, adds no row.
        for other in (ref(app, "d", active), "d" + "f" * 15):
            assert [row["id"] for row in (await client.get("/api/work/desk", params={"task": other})).json()["history"]] == plain
        assert (await client.get("/api/work/desk", params={"task": 0})).status_code == 422

        first = own[0]["public_id"]
        assert first not in [t["id"] for t in (await client.get("/api/work/own")).json()["tasks"]]
        assert first in [t["id"] for t in (await client.get("/api/work/own", params={"own": first})).json()["tasks"]]

        oldest = ref(app, "r", reminders[0])
        assert oldest not in [r["id"] for r in (await client.get("/api/work/reminders")).json()["reminders"]]
        assert oldest in [r["id"] for r in (await client.get("/api/work/reminders", params={"id": oldest})).json()["reminders"]]
        # An old link names a row by its number: still honoured for a row from before the update.
        update_happened(app)
        assert first in [t["id"] for t in (await client.get("/api/work/own", params={"own": own[0]["id"]})).json()["tasks"]]


async def test_reminders_list_every_active_one_and_recent_history_and_say_how_many_there_are(make_app, browser, monkeypatch):
    """At the active cap the old list held no done reminders at all, and nothing said it was cut: every active one
    comes, the newest history after them up to its own limit, and `total` counts them all."""
    from dom.web import api_work

    app = make_app()
    monkeypatch.setattr(api_work, "HISTORY_SHOWN", 2)
    with app.store._tx() as conn:
        for n in range(4):
            conn.execute(
                "INSERT INTO reminders (chat_id, text, due_at, importance, repeat, status, created_at) VALUES (?, ?, ?, 'normal', '', ?, ?)",
                (str(OWNER), f"Old {n}", f"2026-0{n + 1}-01T09:00:00+00:00", "done", f"2026-0{n + 1}-01T08:00:00+00:00"),
            )
    await app.dispatch.reminders.create("2026-06-01T12:00", "Upcoming one")
    async with browser(app) as client:
        listed = (await client.get("/api/work/reminders")).json()
    assert [r["text"] for r in listed["reminders"]] == ["Upcoming one", "Old 3", "Old 2"]
    assert listed["total"] == 5
    assert listed["reminders"][0]["due_at"].startswith("2026-06-01T12:00")


# --- creating a reminder ----------------------------------------------------------------------------------------

CREATE = "/api/work/reminders/create"
FORM = {"text": "Water the plants", "date": "2026-01-02", "time": "09:30"}


def form(n=1, **extra):
    return {**FORM, "key": f"form-{n:016d}", **extra}


async def test_the_preview_shows_the_first_time_and_saves_nothing_then_create_agrees(make_app, browser):
    app = make_app()
    async with browser(app) as client:
        shown = (await client.post(CREATE, headers=JSON, json={**form(), "preview": True})).json()
        assert shown["preview"] is True and shown["timezone"] == "UTC" and shown["next"] == "2026-01-02T09:30:00+00:00"
        assert shown["day"] == "Fri 2 Jan 2026, 09:30" and shown["notes"] == []
        assert await app.dispatch.reminders.active() == []  # nothing saved, and a preview needs no key
        assert (await client.post(CREATE, headers=JSON, json={**FORM, "preview": True})).status_code == 200

        made = (await client.post(CREATE, headers=JSON, json=form())).json()
        assert made["ok"] and made["created"] is True and made["reminder"]["next"] == shown["next"]
        assert made["reminder"]["id"] in [r["id"] for r in made["reminders"]]
    # Stored exactly as one made in Telegram would be.
    row = (await app.dispatch.reminders.active())[0]
    twin = await app.dispatch.reminders.create("2026-01-02T09:30", "Water the plants")
    kept = {key: (await app.store.get_reminder(OWNER, id_))[key] for id_ in (row["id"], twin) for key in ("text", "due_at", "importance", "repeat", "source", "status")}
    assert row["text"] == "Water the plants" and row["due_at"] == "2026-01-02T09:30:00+00:00" and kept["source"] == ""
    assert app.dispatch.reminders.describe(row)["when"] == shown["next"]


async def test_a_reminder_made_here_fires_through_the_normal_scheduler(make_app, browser):
    app = make_app()
    async with browser(app) as client:
        assert (await client.post(CREATE, headers=JSON, json={**form(), "date": "2026-01-01", "time": "12:30"})).status_code == 200
    app.dispatch.now.advance(minutes=31)
    await app.dispatch.tick()
    assert [call[2] for call in app.bot.of("send", OWNER)] == ["hey\n⏰ Water the plants"]
    assert await app.dispatch.reminders.active() == []


async def test_the_same_key_never_makes_two_and_a_retry_after_a_lost_response_finds_the_first(make_app, browser):
    app = make_app()
    async with browser(app) as client:
        three = await asyncio.gather(*(client.post(CREATE, headers=JSON, json=form()) for _ in range(3)))
        assert [r.status_code for r in three] == [200, 200, 200]
        assert sorted(r.json()["created"] for r in three) == [False, False, True]  # one made it; the others say so
        assert len({r.json()["reminder"]["id"] for r in three}) == 1
        assert len(await app.dispatch.reminders.active()) == 1
        # The response never reached the form. The clock has moved past the time; the retry still gives the reminder back.
        app.dispatch.now.advance(days=3)
        retry = (await client.post(CREATE, headers=JSON, json=form())).json()
        assert retry["created"] is False and retry["message"] == "That reminder was set already."
        assert retry["reminder"]["text"] == "Water the plants"
        assert [r["id"] for r in (await client.get("/api/work/reminders")).json()["reminders"]] == [retry["reminder"]["id"]]
        # Another key is another reminder; a deleted one is not made again by the old key.
        app.dispatch.now.advance(days=-3)
        other = (await client.post(CREATE, headers=JSON, json=form(2))).json()
        assert other["created"] is True and other["reminder"]["id"] != retry["reminder"]["id"]
        gone = await app.store.get_reminder(OWNER, await app.store.resolve("r", retry["reminder"]["id"]))
        assert (await client.post("/api/work/reminders/delete", headers=JSON, json={"id": retry["reminder"]["id"], "expected": gone["created_at"]})).status_code == 200
        assert (await client.post(CREATE, headers=JSON, json=form())).status_code == 409
    assert len(await app.dispatch.reminders.list_all()) == 1


async def test_a_key_is_forgotten_after_a_week(make_app, browser, monkeypatch):
    app = make_app()
    async with browser(app) as client:
        first = (await client.post(CREATE, headers=JSON, json=form())).json()
        await app.dispatch.reminders.cancel(await app.store.resolve("r", first["reminder"]["id"]))
        monkeypatch.setattr("dom.store.proposals.REMINDER_KEY_LIFE", timedelta(seconds=-1))
        again = (await client.post(CREATE, headers=JSON, json=form())).json()
        assert again["created"] is True and again["reminder"]["id"] != first["reminder"]["id"]


@pytest.mark.parametrize(("when", "message"), [
    ({"date": "2025-12-31"}, "That day has already gone. Pick today or a later date."),
    ({"date": "2026-01-01", "time": "09:00"}, "That time has already passed. Pick a time later than now."),
])
async def test_a_past_time_is_refused_in_the_owners_words_and_saves_nothing(make_app, browser, when, message):
    app = make_app()
    async with browser(app) as client:
        for preview in (True, False):
            refused = await client.post(CREATE, headers=JSON, json={**form(), **when, "preview": preview})
            assert refused.status_code == 422 and refused.json()["detail"] == message
    assert await app.dispatch.reminders.list_all() == []


async def test_time_zones_gaps_and_overlaps(make_app, browser):
    app = make_app()
    async with browser(app) as client:
        post = lambda **body: client.post(CREATE, headers=JSON, json={**form(), "preview": True, **body})  # noqa: E731
        sg = (await post(timezone="Asia/Singapore", time="21:30")).json()
        assert sg["timezone"] == "Asia/Singapore" and sg["next"] == "2026-01-02T21:30:00+08:00"
        for name in ("Mars/Olympus", "../etc/passwd", "UTC+8"):
            bad = await post(timezone=name)
            assert bad.status_code == 422 and "not a time zone Dom knows" in bad.json()["detail"]
        gap = await post(timezone="America/New_York", date="2026-03-08", time="02:30")  # the clocks skip 02:00-03:00
        assert gap.status_code == 422 and "doesn't exist on 08 Mar 2026 in America/New_York" in gap.json()["detail"]
        overlap = (await post(timezone="America/New_York", date="2026-11-01", time="01:30")).json()
        assert overlap["next"] == "2026-11-01T01:30:00-04:00" and "twice" in overlap["notes"][0]  # the first one
        assert (await post(timezone="America/New_York", date="2026-11-02", time="01:30")).json()["notes"] == []
        saved = (await client.post(CREATE, headers=JSON, json={**form(), "timezone": "Asia/Singapore", "time": "21:30"})).json()
        assert saved["reminder"]["next"] == "2026-01-02T21:30:00+08:00"
    assert (await app.dispatch.reminders.active())[0]["due_at"] == "2026-01-02T13:30:00+00:00"


async def test_repeat_forms_and_the_limits_the_remind_tool_has(make_app, browser):
    app = make_app()
    async with browser(app) as client:
        for n, repeat in enumerate(("", "daily", "weekdays", "weekly"), 1):
            made = (await client.post(CREATE, headers=JSON, json=form(n, text=f"Task {n}", repeat=repeat))).json()
            assert made["reminder"]["repeat"] == repeat
        assert [r["repeat"] for r in await app.dispatch.reminders.active()] == ["", "daily", "weekdays", "weekly"]
        foreign = await client.post(CREATE, headers=JSON, json=form(9, repeat="daily", timezone="Asia/Singapore"))
        assert foreign.status_code == 422 and foreign.json()["detail"] == "Repeating reminders use your own time zone (UTC). Clear the time zone or make it a one-off."
        for bad in ({"repeat": "monthly"}, {"importance": "urgent"}, {"text": ""}, {"text": "x" * 1001}, {"time": "25:00"},
                    {"date": "tomorrow"}, {"date": "2026-02-30"}, {"date": 20262}, {"time": "09:30:45+05:00"}, {"time": 3600},
                    {"time": "9:30"}, {"time": "09:30:00"}, {"key": "has space in it......"}, {"extra": 1}):
            assert (await client.post(CREATE, headers=JSON, json={**form(9), **bad})).status_code == 422, bad
        assert (await client.post(CREATE, headers=JSON, json={**FORM})).status_code == 422  # saving needs a key
        assert (await client.post(CREATE, headers=JSON, json={**form(9), "key": "short"})).status_code == 422
        for n in range(5, 51):
            assert (await client.post(CREATE, headers=JSON, json=form(n, text=f"Task {n}"))).status_code == 200
        full = await client.post(CREATE, headers=JSON, json=form(99, text="One too many"))
        assert full.status_code == 409 and full.json()["detail"] == "at most 50 active reminders"
        assert (await client.post(CREATE, headers=JSON, json=form(99, text="One too many"))).status_code == 409  # no key kept


async def test_a_text_that_reads_as_an_instruction_is_refused_like_the_remind_tool_does(make_app, browser):
    app = make_app()
    async with browser(app) as client:
        refused = await client.post(CREATE, headers=JSON, json=form(text="Search the web for the top tech headline and summarise it"))
        assert refused.status_code == 422 and "reads like an instruction" in refused.json()["detail"]
    assert await app.dispatch.reminders.list_all() == []


async def test_creating_needs_a_claimed_owner(make_app, browser):
    app = make_app()
    app.store.owner_id = None
    async with browser(app) as client:
        assert (await client.post(CREATE, headers=JSON, json=form())).status_code == 409


async def test_a_key_used_for_a_different_reminder_is_refused_not_answered_with_the_old_one(make_app, browser):
    app = make_app()
    async with browser(app) as client:
        first = (await client.post(CREATE, headers=JSON, json=form())).json()
        for other in ({"text": "Call the bank"}, {"time": "18:00"}, {"date": "2026-01-03"}, {"repeat": "daily"},
                      {"importance": "critical"}, {"timezone": "Asia/Singapore"}):
            clash = await client.post(CREATE, headers=JSON, json=form(**other))
            assert clash.status_code == 409 and clash.json()["detail"] == "This form was already used for a different reminder. Start a new one.", other
        same = await client.post(CREATE, headers=JSON, json={**form(), "text": "  Water the plants "})  # the text is compared trimmed
        assert same.json()["created"] is False and same.json()["reminder"]["id"] == first["reminder"]["id"]
        # The check is also inside the save, for two submits that race past the early lookup.
        from dom.store.proposals import ReminderKeyReused
        with pytest.raises(ReminderKeyReused):
            await app.dispatch.reminders.place("2026-01-02T10:00", "Something else", "normal", "", key=form()["key"])
    assert len(await app.dispatch.reminders.list_all()) == 1


async def test_desk_inspect_empty_then_changed_and_budget_extensions(make_app, browser):
    from datetime import datetime, timezone
    from dom.desktop import inspect_events

    app = make_app()
    two_containers(app)
    task_id = await app.store.enqueue_desktop_task(OWNER, "Verify shared group tally")
    assert task_id is not None
    await app.store.update_desktop_task(task_id, OWNER, ("queued",), "running")
    await app.store.set_desktop_budget(task_id, 50, extra_steps=15, auto_extra_steps=15)

    async with browser(app) as client:
        before = (await client.get("/api/work/desk")).json()
        task = before["task"]
        assert task["attempt"] == 1
        assert task["total_steps_budget"] == 65
        assert task["inspect"]["headline"] == "No activity reported yet"
        assert task["inspect"]["summary"] == "No activity reported yet."
        assert task["inspect"]["observations"] == []

        await inspect_events.record(
            app.store,
            chat_id=OWNER,
            task_id=task_id,
            attempt=1,
            kind="accept",
            phase="group_sync",
            outcome="changed",
            artifact_kind="window_a",
            at=datetime.now(timezone.utc),
        )
        after = (await client.get("/api/work/desk")).json()
        inspect_data = after["task"]["inspect"]
        assert inspect_data["headline"] == "Testing group sync · Window A changed"
        assert inspect_data["summary"] == "I recorded “Window A changed” while testing group sync."
        assert inspect_data["last_outcome"] == "changed"
        assert inspect_data["last_result"] == "Window A changed"
        assert inspect_data["age_seconds"] is not None
        assert len(inspect_data["observations"]) == 1


async def test_desk_inspect_isolates_attempts_reused_containers_and_finished_receipts(make_app, browser):
    import json
    from dom.desktop import inspect_events

    app = make_app()
    two_containers(app)
    first_id = await app.store.enqueue_desktop_task(OWNER, "Build tally plugin")
    assert first_id is not None
    await app.store.update_desktop_task(first_id, OWNER, ("queued",), "running")
    await inspect_events.record(
        app.store, chat_id=OWNER, task_id=first_id, attempt=1,
        kind="run_check", phase="unit_tests", outcome="failed", artifact_kind="tests", reason="tests",
    )
    await inspect_events.record(
        app.store, chat_id=OWNER, task_id=first_id, attempt=1,
        kind="retry", phase="fix", outcome="ok", artifact_kind="tests", reason="fix_round",
    )
    receipt = {
        "project": "owner/plugin-tally",
        "outcome": "done",
        "checks": ["tests", "plugin"],
        "manifest": {"test": "pytest -q tests/secret_path.py", "run": "python3 -m app"},
        "tests_changed": ["tests/secret_path.py"],
        "tests": {"status": "pass", "seconds": 1.2},
        "plugin": {"name": "tally", "tests": "pass", "trial": "pass", "page": "pass"},
    }
    app.store._conn.execute(
        "UPDATE desktop_tasks SET project = 'owner/plugin-tally', receipt_json = ? WHERE id = ?",
        (json.dumps(receipt), first_id),
    )
    await app.store.update_desktop_task(first_id, OWNER, ("running",), "done", result="Tally built.")

    # Reuse the same default container for a second task.
    second_id = await app.store.enqueue_desktop_task(OWNER, "Inspect calendar page")
    assert second_id is not None
    await app.store.update_desktop_task(second_id, OWNER, ("queued",), "running")

    async with browser(app) as client:
        # New task on the reused container never inherits the old task's observations.
        desk = (await client.get("/api/work/desk")).json()
        assert desk["task"]["id"] == ref(app, "d", second_id)
        assert desk["task"]["inspect"]["headline"] == "No activity reported yet"
        assert desk["task"]["inspect"]["observations"] == []

        # Mismatched attempt never leaks active attempt's events.
        await inspect_events.record(
            app.store, chat_id=OWNER, task_id=second_id, attempt=1,
            kind="browse", phase="explore", outcome="ok", artifact_kind="page",
        )
        mismatched = (await client.get("/api/work/desk", params={"task": ref(app, "d", second_id), "attempt": 2})).json()
        assert mismatched["task"]["inspect"]["attempt"] == 1
        assert len(mismatched["task"]["inspect"]["observations"]) == 1
        assert mismatched["focused_inspect"]["attempt"] == 2
        assert mismatched["focused_inspect"]["is_active_attempt"] is False
        assert mismatched["focused_inspect"]["observations"] == []

        # Finished task deep link includes receipt lines and attempt observations (including the earlier failed check).
        finished = (await client.get("/api/work/desk", params={"task": ref(app, "d", first_id), "attempt": 1})).json()
        hist = next(row for row in finished["history"] if row["id"] == ref(app, "d", first_id))
        assert hist["attempt"] == 1
        assert hist["receipt_lines"]
        assert all("pytest" not in line and "secret_path.py" not in line for line in hist["receipt_lines"])
        assert [obs["outcome"] for obs in hist["inspect"]["observations"]] == ["ok", "failed"]


async def test_waiting_and_dm_notices_link_to_exact_task_and_attempt(make_app, browser):
    from dom.config import WebConfig
    from dom.desktop import inspect_events

    app = make_app()
    app.config = app.config.model_copy(update={"web": WebConfig(public_url="https://example.org")})
    two_containers(app)
    task_id = await app.store.enqueue_desktop_task(OWNER, "Build helper plugin")
    assert task_id is not None
    app.store._conn.execute(
        "UPDATE desktop_tasks SET project = 'owner/plugin-helper', build_json = '{\"kind\":\"owner\",\"name\":\"plugin-helper\"}' WHERE id = ?",
        (task_id,),
    )
    assert await app.store.bump_desktop_task_attempt(task_id, OWNER) == 2
    await app.store.update_desktop_task(task_id, OWNER, ("queued",), "running")
    await inspect_events.record(
        app.store, chat_id=OWNER, task_id=task_id, attempt=2,
        kind="accept", phase="group_sync", outcome="changed", artifact_kind="window_a",
    )
    req = await app.desktop_permissions.open_request(
        action="visit_site", site="example.org", detail="Open example.org", task_id=task_id,
    )
    task_ref = ref(app, "d", task_id)

    async with browser(app) as client:
        waiting = (await client.get("/api/waiting")).json()
        perm = next(item for item in waiting["desktop_permissions"] if item["id"] == req.id)
        assert perm["task"]["id"] == task_ref and perm["task"]["attempt"] == 2
        build = next(item for item in waiting["active_builds"] if item["id"] == task_ref)
        assert build["attempt"] == 2 and build["headline"] == "Testing group sync · Window A changed"

    await app.dispatch.desktop_budget_ask(task_id, 50, OWNER, 25, "tok", why="steps")
    budget_buttons = [
        button.url for call_item in app.bot.of("send", OWNER)
        for row_buttons in call_item[3]["reply_markup"].inline_keyboard
        for button in row_buttons if button.url
    ]
    assert budget_buttons == [f"https://example.org/app/work?task={task_ref}&attempt=2"]
    async with browser(app) as client:
        desk = (await client.get("/api/work/desk?" + budget_buttons[0].split("?")[1])).json()
        assert desk["task"]["id"] == task_ref
        assert desk["task"]["inspect"]["attempt"] == 2
        assert desk["task"]["inspect"]["last_result"] == "Window A changed"


async def test_desk_active_task_inspect_never_leaks_other_attempt_and_missing_container_does_not_404(make_app, browser):
    from dom.desktop import inspect_events

    app = make_app()
    two_containers(app)
    task_id = await app.store.enqueue_desktop_task(OWNER, "Retryable build")
    assert task_id is not None
    await app.store.update_desktop_task(task_id, OWNER, ("queued",), "running")
    await inspect_events.record(
        app.store, chat_id=OWNER, task_id=task_id, attempt=1,
        kind="run_check", phase="unit_tests", outcome="failed", artifact_kind="tests", reason="tests",
    )
    assert await app.store.bump_desktop_task_attempt(task_id, OWNER) == 2
    task_ref = ref(app, "d", task_id)

    # Second task on a container not present in desktop_worker.lanes (missing container deep link).
    orphan_id = await app.store.enqueue_desktop_task(OWNER, "Orphan container task", "missing_lane")
    assert orphan_id is not None
    await app.store.update_desktop_task(orphan_id, OWNER, ("queued",), "running")
    orphan_ref = ref(app, "d", orphan_id)

    async with browser(app) as client:
        # Requesting attempt=1 while active attempt is 2 must NOT put attempt 1 into task["inspect"].
        res = (await client.get("/api/work/desk", params={"task": task_ref, "attempt": 1})).json()
        assert res["task"]["attempt"] == 2
        assert res["task"]["inspect"]["attempt"] == 2
        assert res["task"]["inspect"]["headline"] == "No activity reported yet"
        assert res["task"]["inspect"]["observations"] == []
        assert res["focused_inspect"]["attempt"] == 1
        assert res["focused_inspect"]["is_active_attempt"] is False
        assert [obs["outcome"] for obs in res["focused_inspect"]["observations"]] == ["failed"]
        assert all("task_id" not in obs for obs in res["focused_inspect"]["observations"])

        # Deep link to a task on a missing container must return 200 (not 404).
        orphan_res = await client.get("/api/work/desk", params={"task": orphan_ref, "attempt": 1})
        assert orphan_res.status_code == 200
        assert orphan_res.json()["container"] == "default"


@pytest.mark.parametrize("outcome", ["done", "cancelled", "waiting_owner"])
async def test_stale_handoff_reports_current_task_without_resuming_again(make_app, browser, outcome):
    app = make_app()
    second = [call("handoff", reason="Second step")] if outcome == "waiting_owner" else []
    # Since R4 a task must check the page again after a handoff before it can finish as done.
    worker = await worker_for(
        app, call("handoff", reason="First step"), *second, call("read_page"), call("finish", result="All set"), {"content": "invalid"},
    )
    task = await worker.enqueue(OWNER, "Synthetic task")
    first = await wait_status(app, task, "waiting_owner")
    if outcome == "cancelled":
        assert await worker.cancel(OWNER, task)
    else:
        assert await worker.resume(OWNER, task, first["steps"])
    if second:
        await wait_status(app, task, "waiting_owner")
    elif outcome == "done":
        await wait_task(worker)
    key = ref(app, "d", task)
    async with browser(app) as client:
        reply = (await client.post("/api/work/desk/done", headers=JSON, json={"task_id": key, "steps": first["steps"]})).json()
        assert not reply["ok"]
        row = reply["task"] or reply["history"][0]
        assert row["id"] == key and row["status"] == outcome
        events = await app.store.get_recent_chat_window(str(OWNER), 20)
        assert sum("Resumed desktop task" in e.text for e in events) == int(outcome != "cancelled")
        if second:
            assert row["steps"] > first["steps"] and await worker.resume(OWNER, task, row["steps"])
            await wait_task(worker)
        if outcome == "done":
            cancel = (await client.post("/api/work/desk/cancel", headers=JSON, json={"id": key})).json()
            assert not cancel["ok"] and "had already finished" in cancel["message"]
            assert cancel["history"][0]["result"] == "All set"


async def test_reminder_owner_clock_preview_and_checked_cancel(make_app, browser):
    app = make_app()
    app.config = app.config.model_copy(update={"timezone": "Asia/Singapore"})
    app.dispatch.now.advance(days=365, hours=-8)
    draft = form(text="Water the sample plant", date="2027-01-04", time="09:00", repeat="weekdays", timezone=app.config.timezone)
    async with browser(app) as client:
        preview = (await client.post(CREATE, headers=JSON, json={**draft, "preview": True})).json()
        assert preview["day"] == "Mon 4 Jan 2027, 09:00" and preview["next"] == "2027-01-04T09:00:00+08:00"
        assert not await app.dispatch.reminders.active()
        made = (await client.post(CREATE, headers=JSON, json=draft)).json()
        assert made["timezone"] == "Asia/Singapore" and made["now"] == app.dispatch.now().isoformat()
        row = made["reminders"][0]
        for stamp, ok in [("2000-01-01T00:00:00+00:00", False), (row["created_at"], True)]:
            reply = (await client.post("/api/work/reminders/cancel", headers=JSON, json={"id": row["id"], "expected": stamp})).json()
            assert reply["ok"] is ok and (reply["reminders"][0]["status"] == "cancelled") is ok
        for day, code in [("2027-10-31", 200), ("2027-03-28", 422)]:
            body = form(date=day, time="01:30", timezone="Europe/London", preview=True)
            result = await client.post(CREATE, headers=JSON, json=body)
            assert result.status_code == code
            if code == 200:
                assert "twice" in result.json()["notes"][0]


async def test_preview_edits_and_a_new_draft_after_reconciling_a_lost_save(make_app, browser):
    app = make_app()
    async with browser(app) as client:
        for time in ("09:00", "10:00"):
            shown = (await client.post(CREATE, headers=JSON, json=form(time=time, preview=True))).json()
            assert time in shown["next"] and not await app.dispatch.reminders.active()
        await client.post(CREATE, headers=JSON, json=form(time="10:00"))
        current = (await client.get("/api/work/reminders")).json()
        assert current["total"] == 1 and current["reminders"][0]["text"] == FORM["text"]
        edited = form(2, text="Water the sample tree", time="10:00")
        assert (await client.post(CREATE, headers=JSON, json={**edited, "preview": True})).json()["preview"]
        saved = (await client.post(CREATE, headers=JSON, json=edited)).json()
        assert saved["created"] and saved["total"] == 2


async def test_desk_inspect_reflects_real_worker_actions_and_empty_history(make_app, browser):
    app = make_app()
    first_done, second_done = asyncio.Event(), asyncio.Event()
    continue_first, continue_second = asyncio.Event(), asyncio.Event()

    async def second_click():
        first_done.set()
        await continue_first.wait()
        return call("click", selector_or_index="#second-fixture-control")

    async def finish():
        second_done.set()
        await continue_second.wait()
        return call("finish", result="Stopped", outcome="partial")

    worker = await worker_for(
        app, call("click", selector_or_index="#first-fixture-control"), second_click, finish,
        {"content": '{"bubbles":[{"text":"done"}]}'},
    )
    outcomes = iter((True, False))

    async def click(selector_or_index):
        return {"success": next(outcomes), "detail": "raw browser response marker"}

    worker.sandbox.click = click
    empty_id = await app.store.enqueue_desktop_task(OWNER, "An older task")
    await app.store.update_desktop_task(empty_id, OWNER, ("queued",), "done")

    async with browser(app) as client:
        empty_ref = ref(app, "d", empty_id)
        history = (await client.get("/api/work/desk", params={"task": empty_ref})).json()["history"]
        empty = next(row["inspect"] for row in history if row["id"] == empty_ref)
        assert empty["headline"] == "No activity reported yet"
        assert empty["observations"] == []

        await worker.enqueue(OWNER, "Use local fixture controls")
        try:
            async with asyncio.timeout(3):
                await first_done.wait()
            before = (await client.get("/api/work/desk")).json()["task"]["inspect"]
            assert before["last_outcome"] == "ok"
            assert before["observations"][0]["kind"] == "click"

            continue_first.set()
            async with asyncio.timeout(3):
                await second_done.wait()
            after = (await client.get("/api/work/desk")).json()["task"]["inspect"]
            assert after["last_outcome"] == "failed"
            assert after["headline"] != before["headline"]
            assert [obs["outcome"] for obs in after["observations"] if obs["kind"] == "click"] == ["failed", "ok"]
            assert "raw browser response marker" not in str(after)
            assert "fixture-control" not in str(after)
        finally:
            continue_first.set()
            continue_second.set()
            await wait_task(worker)


@pytest.mark.parametrize(("engine", "container_status", "task_status", "headless"), [
    ("subscription", "ready", "running", True),
    (None, "starting", "running", False),
    ("subscription", "ready", "done", True),
])
async def test_desk_headless_follows_the_task_not_the_container(
    make_app, browser, monkeypatch, engine, container_status, task_status, headless,
):
    app = make_app()
    worker = await worker_for(app)
    monkeypatch.setattr(worker.sandbox, "status", lambda: container_status)
    build = {"kind": "owner", "name": "fixture", "engine": engine} if engine else None
    task_id = await app.store.enqueue_desktop_task(OWNER, "Run the fixture", build=build)
    await app.store.update_desktop_task(task_id, OWNER, ("queued",), task_status)
    async with browser(app) as client:
        desk = (await client.get("/api/work/desk")).json()
        assert desk["status"] == container_status
        if task_status == "done":
            task = next(row for row in desk["history"] if row["id"] == ref(app, "d", task_id))
        else:
            task = desk["task"]
        assert task["headless"] is headless


async def test_inspector_retry_keeps_failures_separate_from_current_checks(make_app, browser):
    from dom.desktop import inspect_events

    app = make_app()
    two_containers(app)
    task_id = await app.store.enqueue_desktop_task(OWNER, "Check draft")
    await app.store.update_desktop_task(task_id, OWNER, ("queued",), "running")
    app.store._conn.execute("UPDATE desktop_tasks SET project='draft' WHERE id=?", (task_id,))

    async def observe(attempt, kind, phase, outcome, artifact):
        await inspect_events.record(app.store, chat_id=OWNER, task_id=task_id, attempt=attempt,
                                    kind=kind, phase=phase, outcome=outcome, artifact_kind=artifact)

    await observe(1, "run_tests", "unit_tests", "failed", "tests")
    await app.store.bump_desktop_task_attempt(task_id, OWNER)
    await observe(2, "read", "explore", "ok", "file")
    await observe(2, "edit", "edit", "unknown", "code")
    await observe(2, "run_tests", "unit_tests", "ok", "tests")
    await observe(2, "run_check", "plugin_load", "failed", "plugin")
    async with browser(app) as client:
        data = (await client.get("/api/work/desk")).json()["task"]["inspect"]
        assert [(o["attempt"], o["outcome"]) for o in data["prior_failures"]] == [(1, "failed")]
        assert all(o["attempt"] == 2 for o in data["observations"])
        assert data["changes"] == [
            {"name": "Plugin", "state": "Failed"}, {"name": "Tests", "state": "Passed"},
            {"name": "Project code", "state": "Unconfirmed"},
        ]


async def test_inspector_screen_only_after_verified_owner_capture(make_app, browser, monkeypatch):
    import base64
    from types import SimpleNamespace
    from dom.desktop import inspection

    app = make_app()
    worker = await worker_for(app)
    sandbox = worker.sandbox
    sandbox.url = "https://example.org/private?token=hidden"
    task_id = await app.store.enqueue_desktop_task(OWNER, "Inspect page")
    await app.store.update_desktop_task(task_id, OWNER, ("queued",), "running")
    row = await app.store.get_desktop_task(OWNER, task_id)
    run = SimpleNamespace(task_id=task_id, chat_id=OWNER, sites={"example.org"}, guest=False, is_own=False,
                          build=None, navigation=None, secret_pages=None, typed_secret=False, redactions=set(),
                          screenshots={})
    version = 1
    change = False
    png = b"\x89PNG\r\n\x1a\nfixture"
    captures = []

    async def identity(url):
        return (url, version)

    async def capture():
        nonlocal version
        captures.append(version)
        version += int(change)
        return png

    async def upload(*args):
        pass

    sandbox.document_identity, sandbox.screenshot, sandbox.upload_file = identity, capture, upload
    params = {"task": ref(app, "d", task_id), "attempt": 1, "screen": "true"}
    async with browser(app) as client:
        async def screen(**overrides):
            response = await client.get("/api/work/desk", params={**params, **overrides})
            assert response.status_code == 200
            return response.json().get("screen")

        with inspection.task(app.store, row):
            await worker._owner_tool(run, sandbox, "save_screenshot", {})

            async def unexpected_action(*args, **kwargs):
                pytest.fail("Reading evidence must not navigate, recapture or ask for permission")

            with monkeypatch.context() as guard:
                guard.setattr(sandbox, "navigate", unexpected_action, raising=False)
                guard.setattr(sandbox, "screenshot", unexpected_action)
                guard.setattr(app.desktop_permissions, "request_approval", unexpected_action)
                shot = await screen()
                assert shot and shot["host"] == "example.org" and "hidden" not in str(shot)
                assert base64.b64decode(shot["png"]) == png
                assert len(shot["key"]) == 32
                with monkeypatch.context() as scoped:
                    scoped.setattr(inspection, "_encode_png", lambda data: pytest.fail("already delivered"))
                    same = await screen(screen_key=shot["key"])
                    assert same == {**{k: v for k, v in shot.items() if k != "png"}, "unchanged": True}
                assert await screen(screen_key="0" * 32) == shot
                assert await screen(attempt=2) is None
                assert await screen(screen="false") is None
                await app.desktop_permissions.set_site_rule("example.org", "visit_site", "never")
                assert await screen(screen_key=shot["key"]) is None
                assert await screen() is None
                # Re-enabling access cannot resurrect the discarded capture.
                await app.desktop_permissions.set_site_rule("example.org", "visit_site", "allow")
                assert await screen() is None
            await app.desktop_permissions.set_site_rule("example.org", "visit_site", "never")
            assert "Blocked" in await worker._owner_tool(run, sandbox, "save_screenshot", {})
            assert len(captures) == 1
            assert await screen() is None
            await app.desktop_permissions.set_site_rule("example.org", "visit_site", "allow")
            sandbox.url = "https://example.org/"
            change = True
            assert "discarded" in await worker._owner_tool(run, sandbox, "save_screenshot", {})
            assert await screen() is None
            change = False
            await worker._owner_tool(run, sandbox, "save_screenshot", {})
            assert await screen()
            run.typed_secret = True
            await worker._owner_tool(run, sandbox, "save_screenshot", {})
            assert await screen() is None
            run.typed_secret = False
            await worker._owner_tool(run, sandbox, "save_screenshot", {})
            assert await screen()
        assert await screen() is None


@pytest.mark.parametrize("action", ["replace", "block", "retry", "finish", "clear"])
async def test_screen_revalidates_after_encoding(make_app, browser, monkeypatch, action):
    import threading
    from datetime import datetime, timezone
    from dom.desktop import inspection

    app = make_app()
    await worker_for(app)
    task_id = await app.store.enqueue_desktop_task(OWNER, "Test evidence")
    await app.store.update_desktop_task(task_id, OWNER, ("queued",), "running")
    row = await app.store.get_desktop_task(OWNER, task_id)
    params = {"task": row["public_id"], "attempt": 1, "screen": "true"}
    loop_thread = threading.current_thread()
    encoding = threading.Event()
    done = threading.Event()
    encode = inspection._encode_png

    def delayed(data):
        assert threading.current_thread() is not loop_thread
        encoding.set()
        assert done.wait(5)
        return encode(data)

    monkeypatch.setattr(inspection, "_encode_png", delayed)
    stamp = datetime.now(timezone.utc)
    async with browser(app) as client:
        with inspection.task(app.store, row) as current:
            current.screen = inspection.Screen("example.org", "example.org", stamp, b"first")
            original = current.screen
            request = asyncio.create_task(client.get("/api/work/desk", params=params))
            try:
                assert await asyncio.to_thread(encoding.wait, 3)
                if action == "replace":
                    current.screen = inspection.Screen("example.org", "example.org", stamp, b"second")
                elif action == "block":
                    await app.desktop_permissions.set_site_rule("example.org", "visit_site", "never")
                elif action == "retry":
                    await current.retry("prepare", "recovered")
                elif action == "finish":
                    await app.store.update_desktop_task(task_id, OWNER, ("running",), "done")
                else:
                    inspection.clear_screen()
            finally:
                done.set()
            response = await request
            assert response.status_code == 200 and "screen" not in response.json()
            if action == "replace":
                next_shot = (await client.get("/api/work/desk", params={**params, "screen_key": original.key})).json()["screen"]
                assert next_shot["key"] != original.key and "png" in next_shot
            if action == "block":
                assert current.screen is None


async def test_inspector_drops_idle_capture_without_read_or_tool(make_app, monkeypatch):
    import weakref
    from types import SimpleNamespace
    from dom.desktop import inspection

    app = make_app()
    run = SimpleNamespace(task_id=1, chat_id=OWNER, sites={"example.org"}, guest=False, is_own=False,
                          secret_pages=None, typed_secret=False, redactions=set())
    client = SimpleNamespace(document_identity=lambda: None)
    timers = []
    with inspection.task(app.store, {"id": 1, "chat_id": OWNER}) as current:
        monkeypatch.setattr(asyncio.get_running_loop(), "call_later",
                            lambda delay, callback, **kwargs: timers.append((delay, callback)))
        for suffix in (b"one", b"two"):
            inspection.permitted_screen(run, client, "https://example.org", b"\x89PNG\r\n\x1a\n" + suffix,
                                        lambda client, host, run: host)
            assert current.screen is not None
            if suffix == b"one":
                first = weakref.ref(current.screen)
        assert [delay for delay, _ in timers] == [60, 60]
        assert first() is None  # the old timer must not retain the old capture
        timers[0][1]()
        assert current.screen.png.endswith(b"two")
        latest = weakref.ref(current.screen)
        timers[1][1]()
        assert current.screen is None and latest() is None


@pytest.mark.parametrize(("result", "ran", "verified"), [
    ("passed", ["record_order"], True),
    ("passed", ["records"], False),
    ("failed", ["record_order"], False),
    ("unverified", ["record_order"], False),
    ("skipped", [], False),
])
def test_inspect_only_reports_verified_order_from_completed_checks(result, ran, verified):
    import json
    from dom.web.api_work import _receipt_fields

    receipt = {
        "tests": {"exit": 0},
        "plugin": {"name": "catalog", "hash": "a" * 64, "acceptance": {"result": result, "ran": ran}},
    }
    fields = _receipt_fields({"project": "owner/catalog", "receipt_json": json.dumps(receipt)})
    assert fields["final_checks"] == [
        "Tests passed", f"Acceptance {result}", *(["List order verified"] if verified else []),
    ]
    assert _receipt_fields({"project": "owner/catalog"}) == {"receipt_lines": []}
