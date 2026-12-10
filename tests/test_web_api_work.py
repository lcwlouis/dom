"""The Work JSON API: auth, same-origin, validation and writes through to the store, worker and home."""

from datetime import date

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
