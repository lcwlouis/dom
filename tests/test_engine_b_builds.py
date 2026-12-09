"""Engine B wired into builds (coding-agency phase 4): the per-run card, the switch, the fleet's gate, and a whole
build through a fake `sbx` and a fake coding agent to the receipt Dom's own checks write. No real sandbox, agent or
subscription is used."""

import asyncio
import json
import sys

import pytest

from dom import acp, projects
from dom.desktop import build as building
from dom.desktop.worker import DesktopWorker
from dom.tools import TurnCtx, core_tools
from dom.turn_ledger import HELD_SUBSCRIPTION_RESULT, HELD_TASK_RESULT, TurnLedger
from test_build_fixtures import LocalBox
from test_desktop_worker import adopt, task_row, worker_for
from test_engine_b import FIXTURES, AGENT, calls, lines
from tghelpers import OWNER

INVALID = {"content": "invalid"}
LIMITS = {"minutes": 20, "steps": 50}
TEST = ("import pathlib, unittest\n\n\nclass App(unittest.TestCase):\n    def test_made(self):\n"
        "        self.assertEqual(pathlib.Path('app.py').read_text(), \"print('hi')\\n\")\n")


@pytest.fixture(autouse=True)
def quick_stops(monkeypatch):
    monkeypatch.setattr(acp, "CANCEL_GRACE", 0.3)
    monkeypatch.setattr(acp, "STOP_GRACE", 0.5)


def switch(app, tmp_path, mode="ok", agent_mode="build", **settings):
    """Turn engine B on, with the fake sbx and agent; returns the sbx and agent logs."""
    sbx_log, agent_log = tmp_path / "sbx.jsonl", tmp_path / "agent.jsonl"
    script = tmp_path / "sbx"
    script.write_text(f"#!/bin/sh\nexec {sys.executable} {FIXTURES / 'fake_sbx.py'} {mode} {sbx_log} \"$@\"\n")
    script.chmod(0o755)
    builds = app.config.desktop.builds
    sub = builds.subscription.model_copy(update={
        "enabled": True, "sbx": str(script), "command": [sys.executable, AGENT, agent_mode, str(agent_log)], **settings})
    app.config = app.config.model_copy(update={"desktop_mode": "local", "desktop": app.config.desktop.model_copy(
        update={"builds": builds.model_copy(update={"subscription": sub, "test_seconds": 30})})})
    return sbx_log, agent_log


def owner_ctx(app, *, tainted=False):
    ctx = TurnCtx("owner_dm", OWNER, OWNER, app.home, app.store, OWNER, desktop=app.desktop_worker, app=app)
    if tainted:
        ctx.mark_untrusted()
    return ctx


def start_tool(app):
    return next(t for t in core_tools(desktop=app.desktop_worker) if t.name == "start_desktop_task")


ARGS = {"brief": "Make the app print hi", "project": "hello", "why": "A greeting", "test_command": "python3 -m unittest",
        "engine": "subscription"}


# ---- what a build asks for ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("args", "error"), [
    ({"engine": "subscription"}, "engine only goes with project"),
    ({"project": "x", "engine": "cloud"}, "engine must be one of"),
    ({"plugin": "weather", "why": "w", "engine": "subscription"}, "never on the subscription"),
    ({"project": "x", "engine": "subscription", "limits": {"minutes": 0, "steps": 50}}, "limits"),
    ({"project": "x", "engine": "subscription", "limits": {"minutes": 20, "steps": 50, "more": 1}}, "limits"),
])
def test_a_subscription_build_request_names_what_is_wrong(args, error):
    with pytest.raises(projects.ProjectError, match=error):
        projects.build_spec(args)


def test_engine_a_stays_the_default_and_a_card_keeps_engine_b_and_its_limits():
    assert "engine" not in projects.build_spec({"project": "x"})
    spec = projects.build_spec({"project": "x", "engine": "subscription", "limits": LIMITS})
    assert spec["engine"] == "subscription" and spec["limits"] == LIMITS
    assert projects.check_spec(spec) == spec
    with pytest.raises(projects.ProjectError):  # a stored card without its limits is refused, not run unbounded
        projects.check_spec({**spec, "limits": None})


def test_a_build_reads_its_engine_and_limits_from_its_row():
    snapshot = {"kind": "owner", "name": "x", "checks": "build_test", "manifest": {"name": "x", "why": "y"},
                "engine": "subscription", "limits": LIMITS}
    build = building.Build.from_row({"build_json": json.dumps(snapshot), "public_id": "d1"})
    assert (build.engine, build.limits) == ("subscription", LIMITS)
    plain = building.Build.from_row({"build_json": json.dumps({**snapshot, "engine": None}), "public_id": "d1"})
    assert plain.engine == "dom"


# ---- every run asks first ----------------------------------------------------------------------------------------------


async def test_every_subscription_build_waits_on_a_card_with_its_brief_and_limits(make_app, tmp_path):
    app = make_app()
    worker = await worker_for(app, INVALID)
    switch(app, tmp_path, minutes=15, max_steps=40)
    held = await start_tool(app).handler(dict(ARGS), owner_ctx(app))  # no outside content read: it still asks
    assert held == HELD_SUBSCRIPTION_RESULT and held != HELD_TASK_RESULT
    [card] = await app.proposals.pending()
    body = json.loads(card["body_json"])
    assert card["title"] == "Build on your subscription"
    assert body["build"]["engine"] == "subscription" and body["build"]["limits"] == {"minutes": 15, "steps": 40}
    sent = str(app.bot.calls)
    assert "up to 15 minutes and 40 tool calls" in sent and "Make the app print hi" in sent
    assert "every run waits for your OK" in sent and "outside content" not in sent
    assert worker.busy() is False and not (app.home.root / "projects" / "owner" / "hello").exists()
    ledger = TurnLedger()
    entry = ledger.record({"name": "start_desktop_task", "arguments": json.dumps(ARGS)}, held, ("c", "1", 0))
    assert entry.outcome == "pending" and ledger.held_task() and ledger.queued_tasks() == []


async def test_the_web_card_says_it_is_a_subscription_build(make_app, tmp_path):
    from dom.proposals import desktop_task_detail
    from dom.web.shared import _proposals

    app = make_app()
    await worker_for(app, INVALID)
    switch(app, tmp_path)
    await start_tool(app).handler(dict(ARGS), owner_ctx(app))
    [card] = (await _proposals(app, "desktop_task"))["cards"]
    assert card["label"] == "Build on your subscription, asked for every run"
    assert "Engine: your subscription coding agent" in desktop_task_detail(card["body"])


async def test_subscription_builds_are_off_by_default(make_app):
    app = make_app()
    await worker_for(app, INVALID)
    assert app.config.desktop.builds.subscription.enabled is False
    answer = await start_tool(app).handler(dict(ARGS), owner_ctx(app))
    assert "turned off" in answer and "[desktop.builds.subscription]" in answer
    assert await app.proposals.pending() == []


async def test_the_fleet_starts_one_only_from_a_tap_and_only_while_switched_on(make_app, tmp_path):
    app = make_app()
    await worker_for(app, INVALID)
    spec = projects.build_spec({**ARGS, "limits": LIMITS})
    with pytest.raises(ValueError, match="turned off"):
        await app.desktop_worker.enqueue(OWNER, "Go", build=spec, claim=lambda: asyncio.sleep(0))
    switch(app, tmp_path)
    with pytest.raises(ValueError, match="owner's tap on its card"):
        await app.desktop_worker.enqueue(OWNER, "Go", build=spec)


# ---- a whole build -----------------------------------------------------------------------------------------------------


class Usage:
    def __init__(self):
        self.rows = []

    async def record(self, kind, model, host, usage, chat_id=None, **_):
        self.rows.append((kind, model, host, usage, chat_id))


async def engine_b_build(make_app, tmp_path, agent_mode="build", mode="ok", **settings):
    app = make_app()
    sbx_log, agent_log = switch(app, tmp_path, mode, agent_mode, **settings)
    spec = projects.build_spec({**ARGS, "limits": LIMITS})
    projects.prepare(app.home.root, spec)
    (projects.projects_dir(app.home.root) / "owner" / "hello" / "test_app.py").write_text(TEST)
    box = LocalBox(projects.stage(app.home.root, "default"))
    app.sandbox = box
    worker = adopt(app, DesktopWorker(app, box))
    app.client.usage = Usage()
    taps = []

    async def claim():
        taps.append(1)
        return None

    task_id = await app.desktop_worker.enqueue(OWNER, ARGS["brief"], build={**spec, "create": None}, claim=claim)
    await asyncio.wait_for(asyncio.shield(worker._job), 120)
    row = await task_row(app, task_id)
    assert taps == [1]
    return row, row["receipt_json"] and json.loads(row["receipt_json"]), app, sbx_log, agent_log


async def test_a_subscription_build_runs_in_its_own_sandbox_and_dom_checks_the_result(make_app, tmp_path):
    row, receipt, app, sbx_log, agent_log = await engine_b_build(make_app, tmp_path)
    staged = projects.stage(app.home.root, "default") / "owner" / "hello"
    made = calls(sbx_log)
    create = next(args for args in made if args[0] == "create")
    assert create[-2:] == ["claude", str(staged)]  # the one project, nothing else
    [run] = lines(sbx_log, "exec")
    assert run["folder"] == str(staged) and run["name"].startswith("dom-build-")
    assert made[-1][:2] == ["rm", "--force"]  # removed once the run ended
    assert row["status"] == "done" and row["outcome"] == "done"
    assert receipt["built"] is True and receipt["tests"]["exit"] == 0
    sandbox = receipt["sandbox"]
    assert sandbox["agent"] == "Claude Code" and sandbox["steps"] == 2 and sandbox["refused"] == 1
    assert sandbox["network"] == {"hosts": {"api.anthropic.com:443": 7}, "outside": [], "blocked": 2}
    text = "\n".join(projects.receipt_lines(receipt))
    assert "Typed by: Claude Code on your subscription" in text and "reached api.anthropic.com:443 and nothing else" in text
    assert (app.home.root / "projects" / "owner" / "hello" / "app.py").exists()  # back home after the build
    assert app.client.usage.rows == [("subscription", "Claude Code subscription (build)", "sbx:claude", None, OWNER)]
    assert list((projects.stage(app.home.root, "default") / "owner").iterdir()) == []


async def test_a_sandbox_that_reached_beyond_its_vendor_is_never_done(make_app, tmp_path):
    row, receipt, *_ = await engine_b_build(make_app, tmp_path, mode="leaky")
    assert receipt["tests"]["exit"] == 0 and row["outcome"] == "partial"
    assert any("evil.example, beyond its vendor" in line for line in projects.receipt_lines(receipt))


async def test_a_looping_agent_is_stopped_and_still_gets_a_receipt(make_app, tmp_path):
    row, receipt, app, sbx_log, _ = await engine_b_build(make_app, tmp_path, agent_mode="loop")
    assert receipt["sandbox"]["stopped"] == "loop" and row["outcome"] in ("partial", "blocked")
    assert receipt["outcome"] == "blocked" and receipt["built"] is False
    assert "Stopped by Dom: it kept making the same call." in projects.receipt_lines(receipt)
    assert calls(sbx_log)[-1][:2] == ["rm", "--force"]


async def test_a_sandbox_whose_network_is_too_open_never_runs_the_agent(make_app, tmp_path):
    row, receipt, app, sbx_log, agent_log = await engine_b_build(make_app, tmp_path, mode="balanced")
    assert row["status"] == "failed" and "could reach pypi.org" in row["error"]
    assert not lines(sbx_log, "exec") and not lines(agent_log)
    assert list((projects.stage(app.home.root, "default") / "owner").iterdir()) == []  # the project came back


async def test_a_build_switched_off_after_its_tap_never_starts_a_sandbox(make_app, tmp_path, monkeypatch):
    app_holder = {}
    original = DesktopWorker._engine_b

    async def switched_off(self, client, row, build, progress):
        builds = self.app.config.desktop.builds
        off = builds.subscription.model_copy(update={"enabled": False})
        self.app.config = self.app.config.model_copy(update={"desktop": self.app.config.desktop.model_copy(
            update={"builds": builds.model_copy(update={"subscription": off})})})
        app_holder["app"] = self.app
        return await original(self, client, row, build, progress)

    monkeypatch.setattr(DesktopWorker, "_engine_b", switched_off)
    row, receipt, app, sbx_log, _ = await engine_b_build(make_app, tmp_path)
    assert row["status"] == "failed" and "turned off" in row["error"]
    assert not any(args[0] == "create" for args in calls(sbx_log))
