"""Engine B wired into builds (coding-agency phase 4): the per-run card, the switch, the fleet's gate, and a whole
build through a fake `sbx` and a fake coding agent to the receipt Dom's own checks write. No real sandbox, agent or
subscription is used."""

import asyncio
import json
import sys
import threading
from types import SimpleNamespace

import pytest

from dom import acp, projects
from dom.desktop import build as building, subscription, worker as worker_module
from dom.desktop.client import SandboxError
from dom.desktop.worker import DesktopWorker
from dom.tools import TurnCtx, core_tools
from dom.turn_ledger import HELD_SUBSCRIPTION_RESULT, HELD_TASK_RESULT, TurnLedger
from test_build_fixtures import LocalBox
from test_desktop_worker import adopt, call, task_row, worker_for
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
    assert body["build"]["policy"] == app.config.desktop.builds.subscription.policy()
    assert body["build"]["policy"]["agent"] == "claude"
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
    assert "Engine: Claude Code on your subscription" in desktop_task_detail(card["body"])
    assert "reaching only api.anthropic.com" in desktop_task_detail(card["body"])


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


RECORDED = object()


async def engine_b_build(make_app, tmp_path, agent_mode="build", mode="ok", policy=RECORDED, **settings):
    """A whole build from the owner's tap. `policy` is the agent and rules the tap approved: by default the ones
    configured, as a card records them; None for a task from before they were recorded."""
    app = make_app()
    sbx_log, agent_log = switch(app, tmp_path, mode, agent_mode, **settings)
    spec = projects.build_spec({**ARGS, "limits": LIMITS})
    if policy is RECORDED:
        spec["policy"] = app.config.desktop.builds.subscription.policy()
    elif policy is not None:
        spec["policy"] = policy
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


# ---- the agent the owner approved is the one that runs -----------------------------------------------------------------


def reconfigure(app, **update):
    """The owner changes [desktop.builds.subscription] (the settings page, or an edit and a restart)."""
    builds = app.config.desktop.builds
    sub = builds.subscription.model_copy(update=update)
    app.config = app.config.model_copy(update={"desktop": app.config.desktop.model_copy(
        update={"builds": builds.model_copy(update={"subscription": sub})})})


def to_codex(app):
    reconfigure(app, agent="codex")


async def card_app(make_app, tmp_path, *, tainted=False):
    """Engine B on, a desktop that can run it, and a card waiting for the owner's tap."""
    app = make_app()
    sbx_log, _ = switch(app, tmp_path)
    box = LocalBox(projects.stage(app.home.root, "default"))
    app.sandbox = box
    worker = adopt(app, DesktopWorker(app, box))
    app.client.usage = Usage()
    assert await start_tool(app).handler(dict(ARGS), owner_ctx(app, tainted=tainted)) == HELD_SUBSCRIPTION_RESULT
    [card] = await app.proposals.pending()
    return app, worker, card, sbx_log


def status_of(app, proposal_id):
    return app.store._conn.execute("SELECT status, body_json FROM proposals WHERE id = ?", (proposal_id,)).fetchone()


async def asked_again(app, old_id, agent):
    """The old card closed as superseded and one fresh card waits, under the agent configured now."""
    old = status_of(app, old_id)
    assert old[0] == "expired" and json.loads(old[1])["closed"] == "superseded"
    [fresh] = await app.proposals.pending()
    body = json.loads(fresh["body_json"])
    assert fresh["id"] != old_id and fresh["title"] == "Build on your subscription"
    assert body["brief"] == ARGS["brief"] and body["build"]["name"] == "hello"
    assert body["build"]["policy"] == app.config.desktop.builds.subscription.policy()
    assert body["build"]["policy"]["agent"] == agent
    return fresh


async def test_an_agent_changed_between_card_and_tap_starts_nothing_and_asks_again(make_app, tmp_path):
    app, worker, card, sbx_log = await card_app(make_app, tmp_path)
    to_codex(app)
    outcome = await app.proposals.decide(card["id"], True, revision=card["revision"])
    assert outcome.approval == "closed"
    assert "The coding agent changed since you approved this (Claude Code → Codex)" in outcome.message
    assert "approve again" in outcome.message and "A fresh card is waiting" in outcome.message
    assert await app.store.desktop_tasks(OWNER) == [] and worker.busy() is False  # nothing claimed, nothing queued
    assert not sbx_log.exists() or not any(args[0] == "create" for args in calls(sbx_log))
    fresh = await asked_again(app, card["id"], "codex")
    assert "Engine: Codex on your subscription" in str(app.bot.calls)
    assert any("(Claude Code → Codex)" in event for event in owner_events(app, "did not start"))
    assert fresh["revision"] != card["revision"]


async def test_a_card_from_before_the_agent_was_recorded_asks_again_on_its_tap(make_app, tmp_path):
    app, worker, card, _ = await card_app(make_app, tmp_path)
    body = json.loads(card["body_json"])
    del body["build"]["policy"]  # filed by a Dom that did not record the agent
    app.store._conn.execute("UPDATE proposals SET body_json = ? WHERE id = ?", (json.dumps(body), card["id"]))
    [card] = await app.proposals.pending()
    outcome = await app.proposals.decide(card["id"], True, revision=card["revision"])
    assert outcome.approval == "closed" and "before Dom recorded which coding agent" in outcome.message
    assert await app.store.desktop_tasks(OWNER) == []
    await asked_again(app, card["id"], "claude")


async def test_other_rules_changed_since_the_card_also_ask_again(make_app, tmp_path):
    app, _, card, _ = await card_app(make_app, tmp_path)
    reconfigure(app, hosts=["api.anthropic.com", "example.com"])
    outcome = await app.proposals.decide(card["id"], True, revision=card["revision"])
    assert outcome.approval == "closed" and "Claude Code settings changed" in outcome.message
    assert "hosts it may reach" in outcome.message
    assert await app.store.desktop_tasks(OWNER) == []


async def test_an_unchanged_agent_runs_from_the_tap_as_before(make_app, tmp_path):
    app, worker, card, sbx_log = await card_app(make_app, tmp_path)
    (projects.projects_dir(app.home.root) / "owner").mkdir(parents=True, exist_ok=True)
    outcome = await app.proposals.decide(card["id"], True, revision=card["revision"])
    assert (outcome.approval, outcome.delivery) == ("approved", "started")
    await asyncio.wait_for(asyncio.shield(worker._job), 120)
    [task] = await app.store.desktop_tasks(OWNER)
    assert json.loads(task["build_json"])["policy"] == app.config.desktop.builds.subscription.policy()
    assert any(args[0] == "create" for args in calls(sbx_log))  # the sandbox ran the approved agent
    assert task["status"] in ("done", "failed") and "approve again" not in (task["error"] or "")
    assert await app.proposals.pending() == []


async def test_an_agent_changed_between_tap_and_run_never_runs_and_asks_again(make_app, tmp_path, monkeypatch):
    original = DesktopWorker._engine_b

    async def changed_meanwhile(self, client, row, build, progress):
        to_codex(self.app)  # a reload or a restart between the tap and the run
        return await original(self, client, row, build, progress)

    monkeypatch.setattr(DesktopWorker, "_engine_b", changed_meanwhile)
    row, receipt, app, sbx_log, agent_log = await engine_b_build(make_app, tmp_path)
    assert row["status"] == "failed"
    assert "The coding agent changed since you approved this (Claude Code → Codex)" in row["error"]
    assert "A fresh card is waiting for your OK" in row["error"]
    assert not any(args[0] == "create" for args in calls(sbx_log)) and not lines(agent_log)
    assert app.client.usage.rows == []
    assert (app.home.root / "projects" / "owner" / "hello").exists()  # the project came back home
    [fresh] = await app.proposals.pending()
    body = json.loads(fresh["body_json"])
    assert body["build"]["policy"]["agent"] == "codex" and body["build"]["create"] is None
    assert body["build"]["shown"]["test"] == ARGS["test_command"] and body["brief"] == ARGS["brief"]


async def asked_again_after_the_tap(make_app, tmp_path, monkeypatch, *, tainted):
    """The owner taps a card, then the agent changes before the run starts: the fresh card's body, and the snapshot."""
    original = DesktopWorker._engine_b

    async def changed_meanwhile(self, client, row, build, progress):
        to_codex(self.app)
        return await original(self, client, row, build, progress)

    monkeypatch.setattr(DesktopWorker, "_engine_b", changed_meanwhile)
    app, worker, card, _ = await card_app(make_app, tmp_path, tainted=tainted)
    assert json.loads(card["body_json"]).get("outside_content") is (True if tainted else None)
    (projects.projects_dir(app.home.root) / "owner").mkdir(parents=True, exist_ok=True)
    outcome = await app.proposals.decide(card["id"], True, revision=card["revision"])
    assert (outcome.approval, outcome.delivery) == ("approved", "started")
    await asyncio.wait_for(asyncio.shield(worker._job), 120)
    [task] = await app.store.desktop_tasks(OWNER)
    [fresh] = await app.proposals.pending()
    return json.loads(task["build_json"]), json.loads(fresh["body_json"])


async def test_a_re_ask_at_run_time_keeps_the_outside_content_warning(make_app, tmp_path, monkeypatch):
    snapshot, fresh = await asked_again_after_the_tap(make_app, tmp_path, monkeypatch, tainted=True)
    assert snapshot["outside_content"] is True and fresh["outside_content"] is True


async def test_a_re_ask_at_run_time_adds_no_warning_the_card_did_not_have(make_app, tmp_path, monkeypatch):
    snapshot, fresh = await asked_again_after_the_tap(make_app, tmp_path, monkeypatch, tainted=False)
    assert snapshot["outside_content"] is False and "outside_content" not in fresh


@pytest.mark.parametrize("records", [False, True])
async def test_a_re_ask_at_run_time_keeps_page_spec_and_samples_across_reapproval(make_app, tmp_path, monkeypatch, records):
    """Bug 4: a subscription plugin build asked again at run time keeps its stated page spec and samples."""
    from dom.desktop import acceptance
    from test_plugin_acceptance import RECORDS, SPEC, plugin_of

    page = RECORDS if records else SPEC

    sample_urls = ["https://example.com/sample.json"]
    app = make_app()
    switch(app, tmp_path)
    box = LocalBox(projects.stage(app.home.root, "default"))
    app.sandbox = box
    worker = adopt(app, DesktopWorker(app, box))
    app.client.usage = Usage()

    project_name = projects.plugin_project("group_tally")
    project_dir = projects.projects_dir(app.home.root) / "owner" / project_name
    (project_dir / "tests").mkdir(parents=True, exist_ok=True)
    manifest = projects.Manifest(
        name=project_name, why="Group tally", test=projects.PLUGIN_TEST, plugin="group_tally",
    )
    (project_dir / projects.MANIFEST).write_text(projects.render_manifest(manifest))
    (project_dir / "tests" / "test_app.py").write_text(TEST)

    args = {
        "brief": "Update the group tally plugin",
        "project": project_name,
        "checks": projects.PLUGIN_CHECKS,
        "page": page,
        "sample_urls": sample_urls,
        "engine": projects.SUBSCRIPTION,
    }
    assert await start_tool(app).handler(args, owner_ctx(app)) == HELD_SUBSCRIPTION_RESULT
    [card] = await app.proposals.pending()

    # Drift before the run starts so DesktopWorker._ask_again files a fresh card.
    original_engine_b = DesktopWorker._engine_b

    async def drift_once(self, client, row, build, progress):
        monkeypatch.setattr(DesktopWorker, "_engine_b", original_engine_b)
        to_codex(self.app)
        return await original_engine_b(self, client, row, build, progress)

    monkeypatch.setattr(DesktopWorker, "_engine_b", drift_once)
    outcome = await app.proposals.decide(card["id"], True, revision=card["revision"])
    assert (outcome.approval, outcome.delivery) == ("approved", "started")
    await asyncio.wait_for(asyncio.shield(worker._job), 120)

    [first_task] = await app.store.desktop_tasks(OWNER)
    original_build = building.Build.from_row(first_task)
    assert original_build.page_spec == page
    assert original_build.samples == sample_urls

    [fresh] = await app.proposals.pending()
    fresh_body = json.loads(fresh["body_json"])
    assert fresh_body["build"].get("page") == page
    assert fresh_body["build"].get("samples") == sample_urls

    # Re-approve the fresh card; verify the stored snapshot and loaded Build preserve page_spec and acceptance bar.
    reapproved = await app.proposals.decide(fresh["id"], True, revision=fresh["revision"])
    assert (reapproved.approval, reapproved.delivery) == ("approved", "started")
    await asyncio.wait_for(asyncio.shield(worker._job), 120)

    tasks = await app.store.desktop_tasks(OWNER)
    second_task = max(tasks, key=lambda item: item["id"])
    assert second_task["id"] != first_task["id"]
    reloaded = building.Build.from_row(second_task)
    assert reloaded.page_spec == original_build.page_spec
    assert reloaded.samples == original_build.samples
    plugin = plugin_of("tally")
    assert acceptance.requirement(plugin, reloaded.page_spec) == acceptance.requirement(plugin, original_build.page_spec)
    assert acceptance.requirement(plugin, reloaded.page_spec) is None


def test_a_snapshot_from_before_the_warning_was_recorded_shows_it():
    row = {"public_id": "d1", "build_json": json.dumps({
        "kind": "owner", "name": "hello", "checks": "tests", "engine": projects.SUBSCRIPTION, "limits": LIMITS,
        "manifest": {"name": "hello", "why": "a test"}})}
    assert building.Build.from_row(row).outside_content is True


async def test_a_task_from_before_the_agent_was_recorded_never_runs(make_app, tmp_path):
    row, receipt, app, sbx_log, agent_log = await engine_b_build(make_app, tmp_path, policy=None)
    assert row["status"] == "failed" and "before Dom recorded which coding agent" in row["error"]
    assert not any(args[0] == "create" for args in calls(sbx_log)) and not lines(agent_log)
    [fresh] = await app.proposals.pending()
    assert json.loads(fresh["body_json"])["build"]["policy"]["agent"] == "claude"


def test_a_policy_change_names_what_changed():
    claude = {"agent": "claude", "command": ["a"], "template": "", "hosts": ["api.anthropic.com"], "sbx": "sbx"}
    assert projects.policy_change(claude, dict(claude)) is None
    assert "(Claude Code → Codex)" in projects.policy_change(claude, {**claude, "agent": "codex"})
    assert "sandbox template" in projects.policy_change(claude, {**claude, "template": "other"})
    assert "before Dom recorded" in projects.policy_change(None, claude)
    with pytest.raises(projects.ProjectError):
        projects.check_policy({**claude, "agent": "gemini"})
    assert projects.check_policy(claude) == claude


# ---- security review fixes (9 Dec) -------------------------------------------------------------------------------------


def owner_events(app, fragment):
    return [row["text"] for row in app.store._conn.execute("SELECT chat_id, text FROM messages WHERE role = 'event'")
            if row["chat_id"] == str(OWNER) and fragment in row["text"]]


async def test_a_sandbox_that_will_not_go_quarantines_the_project_and_is_never_done(make_app, tmp_path, monkeypatch):
    monkeypatch.setattr(subscription, "REMOVE_PAUSE", 0)
    row, receipt, app, sbx_log, _ = await engine_b_build(make_app, tmp_path, mode="rm_fails")
    removals = [args for args in calls(sbx_log) if args[0] == "rm"]
    assert len(removals) == subscription.REMOVE_TRIES  # retried
    assert row["status"] == "failed" and "quarantined" in row["error"] and row["outcome"] != "done"
    assert receipt["sandbox"]["removed"] is False and receipt["outcome"] != "done" and receipt["error"] == "sandbox"
    assert "built" not in receipt or receipt["built"] is False  # not committed or checked
    home = projects.projects_dir(app.home.root)
    assert not (home / "owner" / "hello").exists()  # not moved home while the sandbox may hold it
    assert any(path.name.endswith("hello") for path in (home / projects.QUARANTINE).iterdir())
    assert "could not remove its Docker sandbox" in str(app.bot.calls)
    assert owner_events(app, "could not remove its Docker sandbox")
    assert any("quarantined" in line for line in projects.receipt_lines(receipt))


async def test_a_teardown_that_hangs_is_cut_off_and_treated_as_not_removed(make_app, tmp_path, monkeypatch):
    monkeypatch.setattr(subscription, "TEARDOWN_SECONDS", 1)
    row, receipt, app, sbx_log, _ = await engine_b_build(make_app, tmp_path, mode="rm_hangs")
    assert receipt["sandbox"]["removed"] is False and row["outcome"] != "done"


async def test_a_setup_that_hangs_is_cut_off_and_the_sandbox_removed(make_app, tmp_path, monkeypatch):
    monkeypatch.setattr(subscription, "SETUP_SECONDS", 1)
    row, receipt, app, sbx_log, agent_log = await engine_b_build(make_app, tmp_path, mode="create_hangs")
    assert row["status"] == "failed" and "not ready within 1 s" in row["error"]
    assert calls(sbx_log)[-1][:2] == ["rm", "--force"] and not lines(agent_log)


@pytest.mark.parametrize("mode", ["no_log", "odd_log"])
async def test_a_build_whose_network_log_was_not_read_in_full_is_never_done(make_app, tmp_path, mode):
    row, receipt, *_ = await engine_b_build(make_app, tmp_path, mode=mode)
    assert receipt["tests"]["exit"] == 0 and "error" in receipt["sandbox"]["network"]
    assert row["outcome"] == "partial" and receipt["outcome"] == "partial"
    assert any("could not be read in full, so this build is not done" in line for line in projects.receipt_lines(receipt))


def test_done_needs_a_positively_read_network_log():
    clean = {"sandbox": {"removed": True, "network": {"hosts": {"api.anthropic.com:443": 1}, "outside": [], "blocked": 0}}}
    assert projects.sandbox_unproven(clean) is False
    assert projects.sandbox_unproven({}) is False  # engine A
    for found in ({"network": {"error": "x"}}, {"network": {}}, {}, None, {**clean["sandbox"], "removed": False}):
        assert projects.sandbox_unproven({"sandbox": found}) is True


def leave(app, sbx_log, *refs):
    """Sandboxes a crashed build left: this Dom's (by task), the Dev instance's, and one not Dom's."""
    mine = [subscription.sandbox_name(app.home.root, ref) for ref in refs]
    other = subscription.prefix(app.home.root / "elsewhere") + "d9"
    sbx_log.with_name(sbx_log.name + ".state").write_text(json.dumps([*mine, other, "someone-else"]))
    return mine


async def test_a_restart_removes_the_sandboxes_a_build_left_and_only_those(make_app, tmp_path):
    app = make_app()
    await worker_for(app, INVALID)
    sbx_log, _ = switch(app, tmp_path, "leftovers")
    mine = leave(app, sbx_log, "d9")
    await app.desktop_worker.recover()
    await settled(app)
    removed = [args[2] for args in calls(sbx_log) if args[0] == "rm"]
    assert removed == mine


async def test_a_restart_that_cannot_list_sandboxes_tells_the_owner(make_app, tmp_path):
    app = make_app()
    await worker_for(app, INVALID)
    switch(app, tmp_path, "ls_fails")
    await app.desktop_worker.recover()
    await settled(app)
    assert owner_events(app, "could not read the list of Docker sandboxes")
    assert "could not read the list of Docker sandboxes" in str(app.bot.calls)


async def test_a_lone_worker_sweeps_sandboxes_when_it_starts(make_app, tmp_path):
    app = make_app()
    worker = await worker_for(app, INVALID)
    sbx_log, _ = switch(app, tmp_path, "leftovers")
    mine = leave(app, sbx_log, "d9")
    await worker.recover()
    await settled(app)
    assert [args[2] for args in calls(sbx_log) if args[0] == "rm"] == mine


# ---- re-check fixes (9 Dec): a project never goes home while its sandbox may live ---------------------------------------


async def crashed(app, engine=projects.SUBSCRIPTION):
    """A build that was running when Dom stopped: its row, and its project still in the staging folder."""
    args = {**ARGS, "limits": LIMITS} if engine == projects.SUBSCRIPTION else {
        key: value for key, value in ARGS.items() if key != "engine"}
    spec = projects.build_spec(args)
    snapshot = projects.prepare(app.home.root, {**spec, "approved": True})
    task_id = await app.store.enqueue_desktop_task(OWNER, "Go", "default", build=snapshot)
    await app.store.update_desktop_task(task_id, OWNER, ("queued",), "running")
    projects.check_out(app.home.root, "default", "owner", "hello")
    return task_id


def home_of(app):
    return projects.projects_dir(app.home.root) / "owner" / "hello"


def quarantined(app):
    folder = projects.projects_dir(app.home.root) / projects.QUARANTINE
    return folder.is_dir() and any(path.name.endswith("hello") for path in folder.iterdir())


@pytest.mark.parametrize("enabled", [True, False])
async def test_a_restart_that_cannot_list_sandboxes_quarantines_a_staged_subscription_project(make_app, tmp_path, enabled):
    app = make_app()
    await worker_for(app, INVALID)
    switch(app, tmp_path, "ls_fails", enabled=enabled)  # switched off after the crash: still never sent home
    await crashed(app)
    await app.desktop_worker.recover()
    await settled(app)
    assert not home_of(app).exists() and quarantined(app)
    assert "projects/.quarantine" in str(app.bot.calls)


async def test_a_restart_with_engine_b_switched_off_still_removes_its_sandbox_before_the_project_goes_home(
        make_app, tmp_path):
    app = make_app()
    await worker_for(app, INVALID)
    sbx_log, _ = switch(app, tmp_path, "leftovers", enabled=False)
    task_id = await crashed(app)
    ref = (await task_row(app, task_id))["public_id"]
    mine = leave(app, sbx_log, ref)
    await app.desktop_worker.recover()
    await settled(app)
    assert [args[2] for args in calls(sbx_log) if args[0] == "rm"] == mine
    assert home_of(app).is_dir() and not quarantined(app)


async def test_an_engine_a_build_without_sbx_goes_home_after_a_restart_with_no_alert(make_app, tmp_path):
    app = make_app()
    await worker_for(app, INVALID)
    switch(app, tmp_path, enabled=False, sbx=str(tmp_path / "no-sbx"))
    await crashed(app, engine="dom")
    await app.desktop_worker.recover()
    await settled(app)
    assert home_of(app).is_dir() and not quarantined(app)
    assert "sandbox" not in str(app.bot.calls)


async def test_a_project_that_could_not_be_quarantined_is_held_until_its_sandbox_is_gone(make_app, tmp_path, monkeypatch):
    monkeypatch.setattr(subscription, "REMOVE_PAUSE", 0)
    monkeypatch.setattr(projects, "quarantine", lambda *args: False)
    row, receipt, app, sbx_log, _ = await engine_b_build(make_app, tmp_path, mode="rm_fails")
    staged = projects.stage(app.home.root, "default") / "owner" / "hello"
    assert row["status"] == "failed" and staged.is_dir() and not home_of(app).exists()
    assert "held in its staging folder" in row["error"] and projects.held(app.home.root, "default")
    assert "held" in str(app.bot.calls) and owner_events(app, "held")
    worker = app.desktop_worker.lanes[app.desktop_worker.default].worker
    with pytest.raises(ValueError, match="held"):  # the next task never clears the staging folder under it
        await app.desktop_worker.enqueue(OWNER, "Look at something")
    with pytest.raises(SandboxError, match="held"):
        await worker._recover_staging()
    assert staged.is_dir() and not home_of(app).exists()
    # A restart that still cannot prove the sandbox gone keeps it held.
    await app.desktop_worker.recover()
    await settled(app)
    assert staged.is_dir() and not home_of(app).exists() and projects.held(app.home.root, "default")
    # One that removes it releases the project, which goes home.
    switch(app, tmp_path, "ok")
    await app.desktop_worker.recover()
    await settled(app)
    assert home_of(app).is_dir() and not projects.held(app.home.root, "default")


async def test_a_cancel_while_the_sandbox_is_being_removed_never_sends_the_project_home(make_app, tmp_path, monkeypatch):
    original = subscription.discard
    removing = asyncio.Event()

    async def slow(settings, name):
        removing.set()
        await asyncio.sleep(1)
        return await original(settings, name)

    monkeypatch.setattr(subscription, "discard", slow)
    app = make_app()
    switch(app, tmp_path)
    spec = projects.build_spec({**ARGS, "limits": LIMITS, "policy": app.config.desktop.builds.subscription.policy()})
    projects.prepare(app.home.root, spec)
    box = LocalBox(projects.stage(app.home.root, "default"))
    app.sandbox = box
    worker = adopt(app, DesktopWorker(app, box))
    app.client.usage = Usage()
    await app.desktop_worker.enqueue(OWNER, ARGS["brief"], build={**spec, "create": None}, claim=lambda: asyncio.sleep(0))
    await asyncio.wait_for(removing.wait(), 60)
    await worker.close()  # cancels the build while its sandbox is still being removed
    assert not home_of(app).exists() and quarantined(app)


def test_no_return_inside_a_finally_in_the_desktop_worker():
    import ast
    import inspect

    from dom.desktop import worker as module

    tree = ast.parse(inspect.getsource(module))
    for node in ast.walk(tree):
        if isinstance(node, ast.Try):
            for inner in node.finalbody:
                assert not any(isinstance(n, ast.Return) for n in ast.walk(inner)), "a return in a finally"


async def test_a_subscription_card_after_outside_content_keeps_both_warnings(make_app, tmp_path):
    from dom.web.shared import _proposals

    app = make_app()
    await worker_for(app, INVALID)
    switch(app, tmp_path)
    held = await start_tool(app).handler(dict(ARGS), owner_ctx(app, tainted=True))
    assert held == HELD_SUBSCRIPTION_RESULT
    sent = str(app.bot.calls)
    assert "every run waits for your OK" in sent and "Dom read outside content before asking for this" in sent
    [card] = (await _proposals(app, "desktop_task"))["cards"]
    assert card["label"].endswith("drafted after Dom read outside content")


async def test_the_desktop_itself_refuses_a_subscription_build_without_the_owners_tap(make_app, tmp_path):
    app = make_app()
    worker = await worker_for(app, INVALID)
    switch(app, tmp_path)
    spec = projects.build_spec({**ARGS, "limits": LIMITS})
    with pytest.raises(ValueError, match="owner's tap on its card"):
        await worker.enqueue(OWNER, "Go", build=spec)  # straight to the worker, past the fleet's gate
    assert not (projects.projects_dir(app.home.root) / "owner" / "hello").exists() or worker.busy() is False


async def test_a_build_row_without_the_recorded_tap_never_starts_a_sandbox(make_app, tmp_path, monkeypatch):
    original = building.Build.from_row

    def untapped(row, *args, **kwargs):
        build = original(row, *args, **kwargs)
        build.approved = False
        return build

    monkeypatch.setattr(building.Build, "from_row", staticmethod(untapped))
    row, receipt, app, sbx_log, _ = await engine_b_build(make_app, tmp_path)
    assert row["status"] == "failed" and "owner's tap" in row["error"]
    assert not any(args[0] == "create" for args in calls(sbx_log))


# ---- hold hardening (9 Dec, second re-check of #346) -------------------------------------------------------------------


async def settled(app):
    """The startup sweep runs in the background: wait for it, the staging folders it clears, and its alert to finish."""
    await worker_module.sweep_settled(app)
    await alerted(app)


async def alerted(app):
    """The owner alert a sweep sends once it has ended, apart from the sweep itself."""
    await asyncio.sleep(0)  # the sweep's done callback starts the alert
    if (alert := app.sandbox_alert) is not None:
        await asyncio.wait_for(asyncio.gather(alert, return_exceptions=True), 30)


def listing(sbx_log, *names):
    sbx_log.with_name(sbx_log.name + ".state").write_text(json.dumps(list(names)))


async def test_a_hold_stays_while_the_sandbox_it_names_is_listed_even_under_another_home(make_app, tmp_path):
    app = make_app()
    await worker_for(app, INVALID)
    sbx_log, _ = switch(app, tmp_path)
    await crashed(app)
    old = subscription.prefix(tmp_path / "old-home") + "d9"  # Dom's home folder moved: its prefix changed
    listing(sbx_log, old)
    projects.hold(app.home.root, "default", "owner/hello may still be mounted", sandbox=old)
    await app.desktop_worker.recover()
    await settled(app)
    assert not home_of(app).exists() and projects.held(app.home.root, "default")
    assert old in str(app.bot.calls) and owner_events(app, old)
    listing(sbx_log)  # the owner removed it
    await app.desktop_worker.recover()
    await settled(app)
    assert home_of(app).is_dir() and not projects.held(app.home.root, "default")


async def test_a_cancel_during_the_quarantine_still_leaves_the_project_held(make_app, monkeypatch):
    app = make_app()
    worker = await worker_for(app, INVALID)
    started, go = threading.Event(), threading.Event()

    def slow(*args):
        started.set()
        go.wait(10)
        return False

    monkeypatch.setattr(projects, "quarantine", slow)
    build = SimpleNamespace(home=app.home.root, kind="owner", name="hello", ref="d1", project="owner/hello")
    task = asyncio.create_task(worker._keep_out(build))
    await asyncio.to_thread(started.wait, 10)
    task.cancel()  # a second cancel, while the project is being quarantined
    with pytest.raises(asyncio.CancelledError):
        await task
    go.set()
    assert worker._held() is not None


async def broken_store(app, monkeypatch):
    async def broken(container):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(app.store, "last_container_build", broken)


async def test_a_store_that_cannot_be_read_holds_only_a_folder_with_a_project_and_says_why(make_app, tmp_path, monkeypatch):
    app = make_app()
    await worker_for(app, INVALID)
    switch(app, tmp_path, "ls_fails", enabled=False)
    await crashed(app)
    projects.stage(app.home.root, "work")  # nothing staged there: nothing can go home from it
    await broken_store(app, monkeypatch)
    await app.desktop_worker.recover()
    await settled(app)
    assert projects.held(app.home.root, "default") and not projects.held(app.home.root, "work")
    assert not home_of(app).exists()
    assert "could not read its record of builds" in str(app.bot.calls)


async def test_an_engine_a_user_with_nothing_staged_is_not_held_when_the_store_cannot_be_read(make_app, tmp_path, monkeypatch):
    app = make_app()
    await worker_for(app, INVALID)
    switch(app, tmp_path, enabled=False, sbx=str(tmp_path / "no-sbx"))
    projects.stage(app.home.root, "default")
    await broken_store(app, monkeypatch)
    await app.desktop_worker.recover()
    await settled(app)
    assert not projects.held(app.home.root, "default") and "sandbox" not in str(app.bot.calls)


async def test_startup_does_not_wait_for_the_sweep_and_nothing_goes_home_before_it_ends(make_app, tmp_path, monkeypatch):
    app = make_app()
    worker = await worker_for(app, call("finish", result="Done."), INVALID)
    switch(app, tmp_path, enabled=False)
    await crashed(app)
    gate = asyncio.Event()
    original = subscription.listed

    async def slow(settings):
        await gate.wait()
        return await original(settings)

    monkeypatch.setattr(subscription, "listed", slow)
    await asyncio.wait_for(app.desktop_worker.recover(), 5)  # returns with the sweep still running
    assert not home_of(app).exists()
    with pytest.raises(ValueError, match="still checking"):
        await app.desktop_worker.enqueue(OWNER, "Look something else up")
    gate.set()
    await settled(app)
    assert home_of(app).is_dir()
    assert await app.desktop_worker.enqueue(OWNER, "Look something up")  # held no longer
    await asyncio.wait_for(asyncio.shield(worker._job), 30)


async def test_a_task_restarted_while_the_sweep_runs_waits_for_it_instead_of_failing(make_app, tmp_path, monkeypatch):
    app = make_app()
    worker = await worker_for(app, call("finish", result="Done."), INVALID)
    switch(app, tmp_path, enabled=False)
    crash = await crashed(app, engine="dom")
    await app.store.update_desktop_task(crash, OWNER, ("running",), "failed", error="crashed")
    queued = await app.store.enqueue_desktop_task(OWNER, "Look something up", "default")
    gate = asyncio.Event()
    original = subscription.listed

    async def slow(settings):
        await gate.wait()
        return await original(settings)

    monkeypatch.setattr(subscription, "listed", slow)
    await asyncio.wait_for(app.desktop_worker.recover(), 5)
    await asyncio.sleep(0.2)
    assert not home_of(app).exists() and not worker._job.done()  # the restarted task waits on the sweep
    gate.set()
    await asyncio.wait_for(asyncio.shield(worker._job), 30)
    row = await task_row(app, queued)
    assert "held" not in (row["error"] or "") and "checking" not in (row["error"] or "")
    assert home_of(app).is_dir()  # cleared once the sweep ended, before the task touched /projects


# ---- hold hardening review (9 Dec, #356): a hold no marker could record, and a sweep that never ended well --------------


def unmovable(monkeypatch):
    """Neither the quarantine nor the hold marker can be written."""
    monkeypatch.setattr(projects, "quarantine", lambda *args: False)
    monkeypatch.setattr(projects, "hold", lambda *args, **kwargs: False)


async def refuses(app):
    """Every desktop is held: no task is queued, and the staging folder is never cleared."""
    worker = app.desktop_worker.lanes[app.desktop_worker.default].worker
    with pytest.raises(ValueError, match="held"):
        await app.desktop_worker.enqueue(OWNER, "Look something up")
    with pytest.raises(SandboxError):
        await worker._recover_staging()
    assert not home_of(app).exists()


async def test_a_startup_hold_whose_marker_failed_still_keeps_the_project_from_home(make_app, tmp_path, monkeypatch):
    app = make_app()
    await worker_for(app, INVALID)
    switch(app, tmp_path, "ls_fails")
    await crashed(app)
    unmovable(monkeypatch)
    await app.desktop_worker.recover()
    await settled(app)
    await refuses(app)
    assert "held" in str(app.bot.calls)


async def test_a_startup_hold_whose_marker_failed_with_the_store_unread_still_keeps_the_project_from_home(
        make_app, tmp_path, monkeypatch):
    app = make_app()
    await worker_for(app, INVALID)
    switch(app, tmp_path, "ls_fails")
    await crashed(app)
    await broken_store(app, monkeypatch)
    unmovable(monkeypatch)
    await app.desktop_worker.recover()
    await settled(app)
    monkeypatch.undo()  # the store reads again; the hold still stands
    await refuses(app)


async def test_a_hold_in_memory_outlives_its_idle_container(make_app, monkeypatch):
    app = make_app()
    await worker_for(app, INVALID)
    fleet = app.desktop_worker
    unmovable(monkeypatch)
    lane = fleet.lane("work")
    build = SimpleNamespace(home=app.home.root, kind="owner", name="hello", ref="d1", project="owner/hello")
    await lane.worker._keep_out(build)
    lane.sandbox = SimpleNamespace(status=lambda: "stopped")  # its container stopped: an idle lane, dropped
    await fleet.drop_idle()
    assert "work" not in fleet.lanes
    assert fleet.lane("work").worker._held() is not None


async def gated_sweep(app, tmp_path, monkeypatch):
    """A restart whose sandbox sweep waits on the returned gate."""
    await worker_for(app, INVALID)
    switch(app, tmp_path, enabled=False)
    await crashed(app)
    gate = asyncio.Event()
    original = subscription.listed

    async def slow(settings):
        await gate.wait()
        return await original(settings)

    monkeypatch.setattr(subscription, "listed", slow)
    return gate


async def test_a_cancelled_sweep_holds_every_desktop_and_tells_the_owner_once(make_app, tmp_path, monkeypatch, caplog):
    app = make_app()
    await gated_sweep(app, tmp_path, monkeypatch)
    await app.desktop_worker.recover()
    app.sandbox_sweep.cancel()
    await asyncio.gather(app.sandbox_sweep, return_exceptions=True)
    await alerted(app)
    await refuses(app)
    assert [r for r in caplog.records if r.levelname == "ERROR" and "sweep" in r.getMessage()]
    assert str(app.bot.calls).count("held until Dom restarts") == 1


async def test_a_failed_sweep_holds_every_desktop_and_tells_the_owner(make_app, tmp_path, monkeypatch, caplog):
    app = make_app()
    await worker_for(app, INVALID)
    switch(app, tmp_path, enabled=False)
    await crashed(app)

    async def broken(*args):
        raise RuntimeError("boom")

    monkeypatch.setattr(worker_module, "sweep_sandboxes", broken)
    await app.desktop_worker.recover()
    await asyncio.gather(app.sandbox_sweep, return_exceptions=True)
    await alerted(app)
    await refuses(app)
    assert [r for r in caplog.records if r.levelname == "ERROR" and "RuntimeError" in r.getMessage()]
    assert "held until Dom restarts" in str(app.bot.calls)


async def test_a_sweep_stopped_at_shutdown_holds_every_desktop_without_an_alert(make_app, tmp_path, monkeypatch):
    app = make_app()
    await gated_sweep(app, tmp_path, monkeypatch)
    await app.desktop_worker.recover()
    await worker_module.stop_sweep(app)
    await alerted(app)
    await refuses(app)
    assert "held until Dom restarts" not in str(app.bot.calls)


async def test_a_recovery_that_fails_partway_leaves_every_desktop_held(make_app, tmp_path, monkeypatch):
    app = make_app()
    await gated_sweep(app, tmp_path, monkeypatch)

    async def broken():
        raise RuntimeError("docker went away")

    monkeypatch.setattr(app.desktop_worker, "_recover_lanes", broken)
    with pytest.raises(RuntimeError):
        await app.desktop_worker.recover()
    await asyncio.gather(app.sandbox_sweep, return_exceptions=True)
    await alerted(app)
    await refuses(app)
    assert "held until Dom restarts" in str(app.bot.calls)


async def test_a_stalled_owner_alert_never_keeps_the_desktops_checking(make_app, tmp_path, monkeypatch):
    app = make_app()
    await worker_for(app, call("finish", result="Done."), INVALID)
    switch(app, tmp_path, "ls_fails", enabled=False)
    projects.stage(app.home.root, "default")
    stalled = asyncio.Event()

    async def stall(*args, **kwargs):
        await stalled.wait()

    monkeypatch.setattr(worker_module, "send_text", stall)
    await app.desktop_worker.recover()
    await asyncio.wait_for(worker_module.sweep_settled(app), 5)  # the sweep ends though its alert hangs
    assert worker_module.sweep_holds(app) is None
    stalled.set()
    await alerted(app)
