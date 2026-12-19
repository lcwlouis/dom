"""One offline session, with a new App and Store over the same profile after interruption."""
import asyncio
import json

import httpx
from pytest import MonkeyPatch

from dom import projects
from dom.desktop import inspect_events
from dom.desktop.worker import DesktopWorker
from dom.plugins.tools import SHARE_PAGE_TOOL
from dom.telegram.handlers import handle_message
from dom.tools import TurnCtx
from test_agent import call, reply, said
from test_build_fixtures import LocalBox
from test_desktop_worker import adopt
from test_plugin_chat_storage import MANIFEST
from test_plugin_pages_serve import FILES, approved, call as page_call, client
from test_plugin_pages_share import FRIEND, GROUP, init_data, opened_share, sharing, state_for
from test_turn_effects import Jev, Model, owner_message
from test_usage import chat, online
from tghelpers import OWNER, drain_dispatch

PROJECT = "palette-demo"
PRIVATE_MARKER = "indigo"
GROUP_B = GROUP - 1000
VIEWER_B = FRIEND + 1
BRIEF = "Build the amber swatch. Keep the caption Sample A."


class SessionModel(Model):
    """Route build requests to a separate script. Pause across two real edits and an obsolete finish."""

    def __init__(self, staged):
        super().__init__()
        self.staged = staged
        self.engine_requests = []
        self.edited = asyncio.Event()
        self.release = asyncio.Event()
        self.revised = asyncio.Event()
        self.report_requests = []

    async def __call__(self, request):
        body = json.loads(request.content)
        names = {tool["function"]["name"] for tool in body.get("tools", [])}
        if "finish" in names and "edit_file" in names:
            self.engine_requests.append(body)
            if len(self.engine_requests) == 1:
                return reply(tool_calls=[call("write_file", {
                    "path": str(self.staged / "swatch.txt"), "content": "Sample A: amber\n",
                })])
            if len(self.engine_requests) == 2:
                self.edited.set()
                await self.release.wait()
                return reply(tool_calls=[call("finish", {"result": "obsolete", "outcome": "done"})])
            if len(self.engine_requests) == 3:
                assert PRIVATE_MARKER in json.dumps(body) and BRIEF in json.dumps(body)
                return reply(tool_calls=[call("write_file", {
                    "path": str(self.staged / "swatch.txt"), "content": "Sample A: " + PRIVATE_MARKER + "\n",
                })])
            self.revised.set()
            await asyncio.Future()
        if not names and "Your desktop task" in json.dumps(body):
            self.report_requests.append(body)
            return reply("unstructured")
        return await super().__call__(request)


def deliveries(app, since=0):
    return [item for item in app.bot.calls[since:] if item[0] in {"send", "rich", "document"}]


async def owner_turn(app, script, number, message, *responses):
    assert not script.responses
    script.responses.extend(responses)
    before = len(app.bot.calls)
    await handle_message(app, owner_message(app, number, message))
    await drain_dispatch(app.dispatch)
    assert not script.responses
    outbound = deliveries(app, before)
    assert outbound and all(row[1] == OWNER and row[0] == "send" for row in outbound), outbound
    messages, _ = await app.store.get_recent_chat_messages(OWNER)
    for row in outbound:
        assert sum(message.role == "assistant" and message.text == row[2] for message in messages) == 1
    return outbound


async def inspect(dashboard, ref):
    response = await dashboard.get("/api/work/desk", params={"task": ref, "attempt": 1})
    assert response.status_code == 200
    return response.json()


async def social_turn(app, script, number, text, response, *, busy):
    """The same chat path while idle and while the desktop engine's next request is still blocked."""
    before = len(script.requests)
    sent = await owner_turn(app, script, number, text, reply(said(response)))
    assert [row[2] for row in sent] == [response]
    assert len(script.requests) == before + 1
    latest, = await app.store.recent_turns(str(OWNER), limit=1)
    assert latest["build_active"] == int(busy)
    timing = json.loads(latest["phase_timings"])
    assert timing["tool_calls"] == 0
    assert 0 <= timing["first_useful_response_ms"] <= timing["total_ms"]
    assert not await app.store.turn_effects(OWNER)


async def run_build(app, script, dashboard):
    await social_turn(app, script, 1, "Morning!", "morning, kettle on?", busy=False)
    assert not await app.store.desktop_tasks(OWNER)
    app.dispatch.now.advance(minutes=1)
    initial = await owner_turn(
        app, script, 2, BRIEF,
        reply(tool_calls=[call("start_desktop_task", {
            "brief": BRIEF, "project": PROJECT, "why": "An offline synthetic swatch.",
            "test_command": "true",
        })]),
        reply(said("The amber swatch build has started.")),
    )
    await asyncio.wait_for(script.edited.wait(), 10)
    row, = await app.store.desktop_tasks(OWNER)
    assert row["status"] == "running" and row["brief"] == BRIEF and row["receipt_json"] is None
    assert (script.staged / "swatch.txt").read_text() == "Sample A: amber\n"
    assert len(initial) == 1 and initial[0][2] == "The amber swatch build has started."
    app.dispatch.jev = Jev(revision={"type": "choice", "choice": "delta", "confidence": .99})
    change = await owner_turn(app, script, 3, "Actually, change amber to " + PRIVATE_MARKER + ".")
    assert len(change) == 1 and "queued revision 1" in change[0][2] and row["public_id"] in change[0][2]
    assert not await app.store.turn_effects(OWNER)
    assert (script.staged / "swatch.txt").read_text() == "Sample A: amber\n"
    script.release.set()
    await asyncio.wait_for(script.revised.wait(), 10)
    assert (script.staged / "swatch.txt").read_text() == "Sample A: " + PRIVATE_MARKER + "\n"
    updated, = await app.store.desktop_tasks(OWNER)
    assert updated["steps"] == 2 and updated["brief"] == BRIEF and updated["status"] == "running"
    revision, = json.loads(updated["revisions_json"])
    assert revision["attempt"] == 1 and revision["applied_at"] and PRIVATE_MARKER in revision["delta"]
    app.dispatch.jev = Jev(revision={"type": "choice", "choice": "other", "confidence": .99})
    await social_turn(app, script, 4, "Off for tea. Back in a bit.", "save me a biscuit", busy=True)
    assert (await app.store.get_desktop_task(OWNER, row["id"])) == updated
    assert (script.staged / "swatch.txt").read_text() == "Sample A: " + PRIVATE_MARKER + "\n"
    app.dispatch.now.advance(minutes=12)
    back = await owner_turn(
        app, script, 5, "I'm back. Is the swatch build still running?",
        reply(tool_calls=[call("desktop_task_control", {"action": "status", "id": row["public_id"]})]),
        reply(said("The revised indigo swatch build is still running.")),
    )
    assert len(back) == 1 and "revised indigo swatch build is still running" in back[0][2]
    status = json.loads(next(part["content"] for part in script.requests[-1]["messages"] if part["role"] == "tool"))
    assert status["id"] == row["public_id"] and status["status"] == "running" and "checks" not in status
    assert status["revisions"] == [dict(revision, state="applied to brief")]
    assert len(await app.store.desktop_tasks(OWNER)) == 1
    assert (await app.store.get_desktop_task(OWNER, row["id"]))["status"] == "running"
    before = len(deliveries(app))
    state = await inspect(dashboard, row["public_id"])
    task = state["task"]
    assert task["id"] == row["public_id"] and task["status"] == "running" and task["is_build"]
    assert task["inspect"]["is_active_attempt"] and task["inspect"]["active_attempt"] == 1
    observations = await inspect_events.recent(app.store, row["id"], 1, chat_id=OWNER)
    assert sum(obs.kind == "write" and obs.outcome == "unknown" for obs in observations) == 2
    assert task["inspect"]["changes"] and len(deliveries(app)) == before, task
    assert task["inspect"]["revisions"] == status["revisions"]
    assert sum(obs.kind == "revision" for obs in observations) == 1
    return row


async def recover(app, row, dashboard):
    await app.desktop_worker.recover()
    from dom.desktop.worker import sweep_settled

    await sweep_settled(app)
    found, = await app.store.desktop_tasks(OWNER)
    assert found["id"] == row["id"] and found["status"] == "failed"
    assert found["error"] == "Dom restarted" and not found["receipt_json"], found
    home_file = projects.projects_dir(app.home.root) / "owner" / PROJECT / "swatch.txt"
    assert home_file.read_text() == "Sample A: " + PRIVATE_MARKER + "\n"
    sent = deliveries(app)
    assert len(sent) == 1 and sent[0][1] == OWNER and "Dom restarted" in sent[0][2], sent
    assert "Revision 1" in sent[0][2] and "applied to brief" in sent[0][2]
    state = await inspect(dashboard, row["public_id"])
    [task] = [item for item in state["history"] if item["id"] == row["public_id"]]
    assert task["status"] == "failed" and task["inspect"]["is_active_attempt"]
    await app.desktop_worker.recover()
    await sweep_settled(app)
    assert deliveries(app) == sent and len(await app.store.desktop_tasks(OWNER)) == 1
    saved, _ = await app.store.get_recent_chat_messages(OWNER, include_reports=True)
    reports = [message for message in saved if message.origin == "task-report"]
    assert len(reports) == 1 and "Dom restarted" in reports[0].text, reports


async def group_viewers(app):
    members, _ = sharing(app)
    members[GROUP].add(VIEWER_B)
    members[GROUP_B] = {FRIEND}
    with MonkeyPatch.context() as patch:
        # Fake the plugin subprocess boundary. Its real runner still routes to and persists each partition.
        with MonkeyPatch.context() as approval:
            plugin, _ = await approved(app, approval, MANIFEST, FILES)
        patch.setattr(app.plugin_runner, "self_test", lambda: True)

        def invoke(snapshot, request, network, *, structured, save_storage):
            assert snapshot.hash == plugin["hash"] and request["tool"] == "count"
            assert not network and not structured
            count = (request["storage"] or {"count": 0})["count"]
            if request["args"].get("increment"):
                count += 1
                save_storage(json.dumps({"count": count}))
            return str(count)

        patch.setattr(app.plugin_runner, "_invoke", invoke)
        app.pages, _ = state_for(app)
        shares = {}
        for group in (GROUP, GROUP_B):
            await app.store.set_chat_auth_status(str(group), "approved", title="Synthetic group")
            ctx = TurnCtx("group", group, FRIEND, app.home, app.store, OWNER, app=app)
            before = len(app.bot.calls)
            wording = await SHARE_PAGE_TOOL.handler({"plugin": "tally"}, ctx)
            [send] = deliveries(app, before)
            assert send[1] == group and wording.startswith("Shared: a button that opens Tally is in the chat now.")
            share = send[3]["reply_markup"].inline_keyboard[0][0].url.split("startapp=")[1]
            saved = await app.store.plugin_share(share)
            assert str(saved["chat_id"]) == str(group)
            assert "Opens in Telegram for anyone in this chat." in send[2]
            assert not any(marker in str(send) for marker in (PRIVATE_MARKER, PROJECT, BRIEF))
            shares[group] = share
        live = await app.store.live_plugin_shares("2000-01-01T00:00:00+00:00")
        assert len(live) == 2
        before = len(deliveries(app))
        async with client(app.pages) as http:
            _, viewer_a = await opened_share(http, init_data(shares[GROUP], FRIEND))
            _, viewer_b = await opened_share(http, init_data(shares[GROUP], VIEWER_B))
            _, isolated = await opened_share(http, init_data(shares[GROUP_B], FRIEND, chat_instance="ci-2"))
            viewers = [viewer_a, viewer_b, isolated]
            assert len({view["viewer"]["id"] for view in viewers}) == 3
            assert all(view["viewer"]["scope"] == "group" and not view["viewer"]["owner"] for view in viewers)

            async def counter(view, increment=False):
                response = await page_call(http, view, {"tool": "count", "args": {"increment": increment}})
                data = response.json()
                assert response.status_code == 200 and data["ok"], data
                return data["result"]

            counts = [
                await counter(viewer_a, True), await counter(viewer_b),
                await counter(isolated), await counter(isolated, True),
                await counter(viewer_b, True), await counter(isolated),
            ]
            assert counts == ["1", "1", "0", "1", "2", "1"]
        assert len(deliveries(app)) == before
        partitions = [app.store.read_plugin_storage("tally", plugin["hash"], chat=group)
                      for group in (GROUP, GROUP_B)]
        assert [json.loads(value)["count"] for value in partitions] == [2, 1]
        assert app.store.read_plugin_storage("tally", plugin["hash"]) is None


async def move_unrelated_goal(app, script):
    goal = await app.goals.create("Sort paint chips", target_date="2026-01-08")
    other = await app.goals.create("Count paint chips", target_date="2026-01-09")
    reply_text = "I moved your Sort paint chips goal to Sat 10 Jan."
    sent = await owner_turn(
        app, script, 6, "Move my Sort paint chips goal to January 10.",
        reply(tool_calls=[call("goals", {"action": "update", "goal_id": goal["public_id"],
                                        "target_date": "2026-01-10"})]),
        reply(said(reply_text)),
    )
    dates = {row["public_id"]: row["target_date"] for row in await app.goals.list_all()}
    assert not await app.dispatch.reminders.active()
    assert dates == {goal["public_id"]: "2026-01-10", other["public_id"]: "2026-01-09"}
    assert len(sent) == 1 and sent[0][2] == reply_text, sent
    assert len(await app.store.desktop_tasks(OWNER)) == 1
    for group in (GROUP, GROUP_B):
        messages, _ = await app.store.get_recent_chat_messages(group, include_reports=True)
        assert not any(PRIVATE_MARKER in message.text or "paint chips" in message.text for message in messages)


async def test_continuous_revision_journey(make_app, tmp_path, browser, monkeypatch):
    staged = projects.stage(tmp_path, "default") / "owner" / PROJECT
    box = LocalBox(projects.stage(tmp_path, "default"))
    try:
        app = make_app()
        # Temporary project Git history must not read host identity or config.
        for var, value in {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
                           "GIT_AUTHOR_NAME": "Fixture", "GIT_COMMITTER_NAME": "Fixture",
                           "GIT_AUTHOR_EMAIL": "fixture@example.test",
                           "GIT_COMMITTER_EMAIL": "fixture@example.test"}.items():
            monkeypatch.setenv(var, value)
        # Store timestamps and simulated incoming turns share a clock for the build-at-arrival measurement.
        monkeypatch.setattr("dom.store.tasks._now", lambda: app.dispatch.now().isoformat())
        worker = adopt(app, DesktopWorker(app, box))
        script = SessionModel(staged)
        await online(app, OWNER)
        async with httpx.AsyncClient(transport=httpx.MockTransport(script)) as http:
            app.client = chat(http, app)
            async with browser(app) as dashboard:
                row = await run_build(app, script, dashboard)
            await app.desktop_worker.close()
            assert worker._job.cancelled() and not script.report_requests
            assert len(deliveries(app)) == 5
            assert (await app.store.get_desktop_task(OWNER, row["id"]))["status"] == "running"
            await app.dispatch.close()
            app.store.close()

        restarted = make_app()
        # Restarting Dom doesn't reset Telegram's sequence of message IDs.
        restarted.bot._next_id = app.bot._next_id
        adopt(restarted, DesktopWorker(restarted, box))
        restarted.dispatch.now.advance(minutes=14)
        monkeypatch.setattr("dom.store.tasks._now", lambda: restarted.dispatch.now().isoformat())
        after = SessionModel(staged)
        async with httpx.AsyncClient(transport=httpx.MockTransport(after)) as http:
            restarted.client = chat(http, restarted)
            async with browser(restarted) as dashboard:
                await recover(restarted, row, dashboard)
            assert not after.engine_requests and not after.report_requests
            await group_viewers(restarted)
            await move_unrelated_goal(restarted, after)
    finally:
        box.check_runner.close()
