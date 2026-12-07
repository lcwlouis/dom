"""Builds (coding-agency design, phase 2): projects and their manifest, the coding tools' refusals, the localhost
exception, receipts and the claims a reply may make from them, the Files root, backups and pruning."""

import asyncio
import io
import json
import os
import tarfile

import pytest

from dom import projects
from dom.actions import Actions, Bubble
from dom.desktop import build as building, tools
from dom.desktop.build import BuildError, git_args, loopback_port
from dom.desktop.worker import KEEP_RESULTS, PRUNE_STEPS, TRIM_BATCH, _Results
from dom.tools import TurnCtx, core_tools
from dom.turn_ledger import TurnLedger, verify
from test_build_fixtures import LocalBox, run_fixture
from test_desktop_worker import Model, Sandbox, call, task_row, worker_for
from tghelpers import OWNER

INVALID = {"content": "invalid"}


# ---- the manifest and what a build asks for --------------------------------------------------------------------------


def test_a_manifest_round_trips_and_rejects_what_it_should_not_hold():
    manifest = projects.Manifest("tide-chart", 'Draw "the" tides', "python3 -m unittest", "python3 app.py", 4321)
    assert projects.parse_manifest(projects.render_manifest(manifest)) == manifest
    with pytest.raises(projects.ProjectError, match="keys it should not"):
        projects.parse_manifest('name = "x"\nwhy = "y"\nhook = "curl evil"\n')
    with pytest.raises(projects.ProjectError, match="one line"):
        projects.manifest_from({"name": "x", "why": "a\nb"})
    with pytest.raises(projects.ProjectError, match="needs a port"):
        projects.manifest_from({"name": "x", "why": "y", "run": "python3 app.py"})


@pytest.mark.parametrize(("args", "error"), [
    ({"project": "Tide Chart"}, "lowercase"),
    ({"project": "../etc"}, "lowercase"),
    ({"project": "x", "why": "y", "run_command": "a", "port": 80}, "port"),
    ({"project": "x", "why": "y", "run_command": "a", "port": 4096}, "port"),  # the image's own agent port
    ({"project": "x", "checks": "ship_it"}, "checks"),
    ({"why": "no project"}, "only goes with project"),
])
def test_a_build_request_names_what_is_wrong(args, error):
    with pytest.raises(projects.ProjectError, match=error):
        projects.build_spec(args)


def test_a_plain_task_is_no_build_and_a_card_body_is_checked_again():
    assert projects.build_spec({"brief": "x"}) is None
    spec = projects.build_spec({"project": "tides", "why": "Charts", "test_command": "make test"})
    assert spec == {"kind": "owner", "name": "tides", "checks": "build_test",
                    "create": {"name": "tides", "why": "Charts", "test": "make test", "run": "", "port": None}}
    assert projects.check_spec(spec) == spec
    with pytest.raises(projects.ProjectError):
        projects.check_spec({**spec, "kind": "own"})  # Dom's own projects are not built on request


def test_prepare_makes_the_project_once_and_never_follows_a_link(tmp_path):
    spec = projects.build_spec({"project": "tides", "why": "Charts", "test_command": "make test"})
    snapshot = projects.prepare(tmp_path, spec)
    assert snapshot["created"] and snapshot["manifest"]["test"] == "make test"
    folder = tmp_path / "projects" / "owner" / "tides"
    assert projects.parse_manifest((folder / projects.MANIFEST).read_text()).name == "tides"
    # The second build reads the manifest on disk; what a later request says about a new project is not used.
    again = projects.prepare(tmp_path, {**spec, "create": {**spec["create"], "test": "true"}})
    assert not again["created"] and again["manifest"]["test"] == "make test"
    outside = tmp_path / "outside"
    outside.mkdir()
    os.symlink(outside, tmp_path / "projects" / "owner" / "linked")
    with pytest.raises(projects.ProjectError):
        projects.prepare(tmp_path, projects.build_spec({"project": "linked", "why": "x", "test_command": "t"}))
    assert not (outside / projects.MANIFEST).exists()


def test_a_build_that_could_never_be_done_is_refused_before_it_starts(tmp_path):
    with pytest.raises(projects.ProjectError, match="no project ghost yet"):
        projects.precheck(tmp_path, projects.build_spec({"project": "ghost"}))
    spec = projects.build_spec({"project": "page", "why": "A page", "run_command": "x", "port": 4000})
    with pytest.raises(projects.ProjectError, match="no test command"):
        projects.precheck(tmp_path, spec)  # build_test is the default, and there is nothing to test with
    projects.precheck(tmp_path, {**spec, "checks": "build_run"})


# ---- the receipt rules -----------------------------------------------------------------------------------------------


def receipt(*, built=True, exit=0, status=None, checks="build_test"):
    item = {"checks": checks, "built": built, "tests": {"exit": exit, "timed_out": False, "seconds": 1, "tail": ""}}
    if status is not None:
        item["runs"] = {"status": status, "port": 4000, "screenshot": "/home/gem/outbox/x.png"}
    return item


@pytest.mark.parametrize(("item", "engine", "outcome"), [
    (receipt(), "done", "done"),
    (receipt(), "partial", "partial"),  # the checks passing never lifts the engine's own "not finished"
    (receipt(exit=1), "done", "partial"),
    (receipt(exit=1), "blocked", "blocked"),
    (receipt(built=False), "done", "partial"),
    (receipt(exit=None), "done", "partial"),
    (receipt(checks="build_run", status=200), "done", "done"),
    (receipt(checks="build_run", status=500), "done", "partial"),
    (receipt(checks="build_run"), "done", "partial"),  # never started: no run check at all
    (receipt(checks="build_test_run", exit=1, status=200), "done", "partial"),
    (receipt(), None, "partial"),
])
def test_done_only_when_every_required_check_passed(item, engine, outcome):
    assert projects.outcome(item, engine) == outcome


def test_a_timed_out_test_never_passes():
    item = receipt()
    item["tests"].update(timed_out=True)
    assert not projects.tests_pass(item) and projects.outcome(item, "done") == "partial"


@pytest.mark.parametrize(("text", "claims"), [
    ("Built it and all tests pass.", {"built", "tests"}),
    ("The app is running on port 4000.", {"runs"}),
    ("The tests didn't pass yet.", set()),
    ("I looked at the code.", set()),
])
def test_claims_in_a_reply(text, claims):
    assert projects.claimed(text) == claims


def test_a_claim_stands_only_on_its_receipt():
    assert projects.unbacked("tests pass!", receipt(exit=1)) == {"tests"}
    assert projects.unbacked("tests pass!", receipt()) == set()
    assert projects.unbacked("built it", None) == {"built"}


# ---- the coding tools ------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("command", [
    "push origin main", "git fetch", "clone https://example.com/x.git", "remote add o x", "config credential.helper x",
    "pull", "submodule update", "-c core.sshCommand=x status", "ls-remote x",
])
def test_git_refuses_anything_that_reaches_another_computer_by_name(command):
    with pytest.raises(BuildError):
        git_args(command)


def test_git_allows_the_local_subcommands_only():
    assert git_args("git commit -am 'Fix the axis'") == ["commit", "-am", "Fix the axis"]
    assert git_args("log --oneline -5")[0] == "log"
    with pytest.raises(BuildError, match="not one of"):
        git_args("gc --aggressive")
    with pytest.raises(BuildError, match="not allowed"):
        git_args("diff --ext-diff")


def test_coding_tools_are_offered_only_to_builds():
    assert not set(tools.CODING) & set(tools.NAMES)
    assert set(building.NAMES) == {"edit_file", "search_files", "git", "run_tests", "serve", "stop_server"}
    names = {schema["function"]["name"] for schema in tools.schemas()}
    assert set(tools.CODING) <= names


@pytest.mark.parametrize(("url", "port"), [
    ("http://localhost:4000/", 4000), ("http://127.0.0.1:4000/x", 4000), ("http://[::1]:5000/", 5000),
    ("http://0.0.0.0:4000/", 4000), ("http://app.localhost:4000/", 4000), ("http://localhost/", 80),
    ("https://example.com/", None), ("http://198.51.100.2:4000/", None), ("about:blank", None),
])
def test_what_counts_as_the_containers_own_localhost(url, port):
    assert loopback_port(url) == port


async def test_edit_file_names_the_argument_at_fault(make_app, tmp_path):
    box = LocalBox(tmp_path)
    root = tmp_path / "owner" / "p"
    root.mkdir(parents=True)
    (root / "a.py").write_text("x = 1\nx = 1\n")
    build = building.Build("owner", "p", "build_test", projects.Manifest("p", "y", "true"), "dx", str(tmp_path))
    with pytest.raises(BuildError, match="old_text matches 2 places"):
        await building.tool(box, build, "edit_file", {"path": "a.py", "old_text": "x = 1", "new_text": "x = 2"})
    with pytest.raises(BuildError, match="old_text was not found"):
        await building.tool(box, build, "edit_file", {"path": "a.py", "old_text": "y", "new_text": "z"})
    with pytest.raises(BuildError, match="path must be a file in this project"):
        await building.tool(box, build, "edit_file", {"path": "../../etc/passwd", "old_text": "root", "new_text": "x"})
    with pytest.raises(BuildError, match="old_text must be non-empty"):
        await building.tool(box, build, "edit_file", {"path": "a.py", "old_text": "", "new_text": "x"})
    assert await building.tool(box, build, "edit_file", {"path": "a.py", "old_text": "x = 1\nx", "new_text": "x = 1\ny"})
    assert (root / "a.py").read_text() == "x = 1\ny = 1\n"


# ---- the build in the worker -----------------------------------------------------------------------------------------


async def test_a_build_browser_may_open_only_its_own_port_on_localhost(make_app):
    row, receipt_, box, app = await run_fixture(make_app, "serves-the-page")
    port = receipt_["manifest"]["port"]
    request = app.client.requests[3]  # after edit_file, serve and browse
    browsed = [m["content"] for m in request[0] if m["role"] == "tool"][-1]
    assert "Blocked" not in browsed
    worker = app.desktop_worker.lanes["default"].worker
    build = building.Build("owner", "x", "build_run", projects.Manifest("x", "y", "", "true", port), "dx")

    class Run:
        pass

    run = Run()
    run.build = build
    run.guest = False
    box.url = "http://localhost:8080/v1/sandbox"  # the sandbox's own API: a redirect there is closed
    refusal = await worker._landing_refusal(run, box, "click")
    assert refusal.startswith("Blocked: during a build") and box.visited[-1] == "about:blank"


async def test_a_plain_owner_task_offers_no_coding_tools(make_app):
    app = make_app()
    worker = await worker_for(app, call("finish", result="Done."), INVALID)
    await worker.enqueue(OWNER, "Look something up")
    await asyncio.wait_for(asyncio.shield(worker._job), 30)
    offered = {schema["function"]["name"] for schema in app.client.requests[0][1]}
    assert not offered & set(tools.CODING)


async def test_a_build_needs_the_projects_folder_in_its_container(make_app):
    app = make_app()
    worker = await worker_for(app, INVALID)  # the plain Sandbox has no projects folder
    spec = projects.build_spec({"project": "tides", "why": "Charts", "test_command": "true"})
    task_id = await app.desktop_worker.enqueue(OWNER, "Make it", build=spec)
    await asyncio.wait_for(asyncio.shield(worker._job), 30)
    row = await task_row(app, task_id)
    assert row["status"] == "failed" and "projects folder" in row["error"]
    assert row["project"] == "owner/tides" and json.loads(row["build_json"])["manifest"]["test"] == "true"


async def test_builds_start_only_from_the_owners_dm_and_can_be_turned_off(make_app):
    app = make_app()
    worker = await worker_for(app, INVALID)
    tool = next(t for t in core_tools(desktop=app.desktop_worker) if t.name == "start_desktop_task")
    args = {"brief": "Make a tide chart", "project": "tides", "why": "Charts", "test_command": "true"}
    assert tool.scopes == {"owner_dm"}
    ctx = TurnCtx("owner_dm", OWNER, OWNER, app.home, app.store, OWNER, desktop=app.desktop_worker, app=app)
    ctx.mark_untrusted()  # outside content was read: the build waits on a card that shows the project
    held = await tool.handler(args, ctx)
    assert "Waiting for the owner's OK" in held
    [card] = await app.proposals.pending()
    body = json.loads(card["body_json"])
    assert body["build"]["name"] == "tides" and "Project: projects/owner/tides" in str(app.bot.calls)
    assert not (app.home.root / "projects" / "owner" / "tides").exists()  # nothing is made before the OK
    off = app.config.desktop.builds.model_copy(update={"enabled": False})
    app.config = app.config.model_copy(update={"desktop": app.config.desktop.model_copy(update={"builds": off})})
    ctx = TurnCtx("owner_dm", OWNER, OWNER, app.home, app.store, OWNER, desktop=app.desktop_worker, app=app)
    assert "turned off" in await tool.handler(args, ctx)
    assert worker.busy() is False


# ---- what a reply may say --------------------------------------------------------------------------------------------


async def test_a_reply_says_tests_pass_only_when_a_receipt_does(make_app):
    app = make_app()
    failing = {"id": "d1", **projects.summary({**receipt(exit=1), "project": "owner/tides", "outcome": "partial"})}
    ctx = TurnCtx("owner_dm", OWNER, OWNER, app.home, app.store, OWNER, app=app, recent_builds=(failing,))
    answer = await verify(Actions(bubbles=[Bubble(text="built it, and all the tests pass!")]), TurnLedger(), (), ctx, True)
    assert "tests fail" in answer.bubbles[0].text and "pass!" not in answer.bubbles[0].text
    passing = {**failing, "tests": "pass"}
    ctx = TurnCtx("owner_dm", OWNER, OWNER, app.home, app.store, OWNER, app=app, recent_builds=(passing,))
    answer = await verify(Actions(bubbles=[Bubble(text="built it, and all the tests pass!")]), TurnLedger(), (), ctx, True)
    assert answer.bubbles[0].text == "built it, and all the tests pass!"


async def test_a_running_build_is_still_running(make_app):
    app = make_app()
    running = {"id": "d1", "title": "Make a tide chart", "status": "running", "project": "owner/tides"}
    ctx = TurnCtx("owner_dm", OWNER, OWNER, app.home, app.store, OWNER, app=app, active_desktop_tasks=(running,))
    answer = await verify(Actions(bubbles=[Bubble(text="done, the tests pass.")]), TurnLedger(), (), ctx, True)
    assert "still running" in answer.bubbles[0].text


async def test_a_report_that_claims_more_than_its_receipt_goes_out_plain(make_app):
    claims = {"content": '{"bubbles":[{"text":"all done, tests pass and it works great"}]}'}
    row, _, _, app = await run_fixture(make_app, "claims-done-tests-fail")
    assert row["outcome"] == "partial"
    app.client = Model(claims)
    app.bot.calls.clear()
    await app.dispatch.report_desktop_task(row)
    sent = str(app.bot.calls)
    assert "tests pass and it works great" not in sent and "Tests: fail" in sent


async def test_the_receipt_event_is_codes_words_only(make_app):
    row, _, _, app = await run_fixture(make_app, "replaces-the-failing-test")
    events = str(await app.store.get_recent_chat_window(str(OWNER), 40))
    assert "Build on owner/replaces-the-failing-test" in events
    assert "Receipt, checked by Dom" in events and "Test files changed in this build: 1" in events
    assert "test_calc.py" not in events.split("Receipt, checked by Dom")[1].split("Worker result")[0]


# ---- Files, backups, size, pruning -----------------------------------------------------------------------------------


async def test_files_shows_projects_read_only_with_their_commits(make_app, browser):
    row, _, _, app = await run_fixture(make_app, "fix-the-bug")
    async with browser(app) as client:
        top = (await client.get("/api/files/list", params={"area": "projects"})).json()
        assert top["writable"] is False and {e["name"] for e in top["entries"]} == {"own", "owner"}
        listing = (await client.get("/api/files/list", params={"area": "projects", "path": "owner/fix-the-bug"})).json()
        assert {"calc.py", "dom-project.toml"} <= {e["name"] for e in listing["entries"]}
        assert ".git" not in {e["name"] for e in listing["entries"]}
        history = listing["project"]
        assert history["checks"]["tests"] == "pass" and history["build"] == row["public_id"]
        assert [c["subject"] for c in history["commits"]][-1] == "Start fix-the-bug"
        preview = await client.get("/api/files/preview", params={"area": "projects", "path": "owner/fix-the-bug/.git/config"})
        assert preview.status_code in (404, 422)
        assert (await client.get("/api/files/list", params={"area": "projects", "path": "owner"})).json()["project"] is None


def test_backups_keep_projects_without_links_or_dependency_folders(tmp_path):
    from dom.backup import _archive_workspace

    folder = tmp_path / "projects" / "owner" / "app"
    (folder / "node_modules" / "left").mkdir(parents=True)
    (folder / "node_modules" / "left" / "index.js").write_text("x")
    (folder / "main.py").write_text("print(1)")
    os.symlink("/etc/passwd", folder / "passwd")
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        _archive_workspace(tar, tmp_path, "projects")
    buffer.seek(0)
    with tarfile.open(fileobj=buffer) as tar:
        names = tar.getnames()
    assert "projects/owner/app/main.py" in names
    assert not any("node_modules" in name or name.endswith("passwd") for name in names)


def test_a_project_over_its_cap_stops_the_build(tmp_path):
    folder = tmp_path / "projects" / "owner" / "big"
    folder.mkdir(parents=True)
    (folder / "data.bin").write_bytes(b"x" * 2_000_000)
    (folder / "node_modules").mkdir()
    (folder / "node_modules" / "dep.bin").write_bytes(b"x" * 5_000_000)  # dependencies are not counted
    assert projects.size_problem(tmp_path, "owner", "big", project_mb=10, fresh=True) is None
    assert "over its 1 MB cap" in projects.size_problem(tmp_path, "owner", "big", project_mb=1, fresh=True)


def test_old_results_are_pruned_once_a_budget_is_past_fifty_steps():
    results = _Results()
    messages = [{"role": "tool", "content": f"result {n} " + "x" * 2000} for n in range(KEEP_RESULTS + TRIM_BATCH + 1)]
    for index, message in enumerate(messages):
        results.add(index, message["content"], "read_page")
    results.trim(messages, prune=True)
    assert all(m["content"].startswith("(an older read_page result, pruned") for m in messages[:-KEEP_RESULTS])
    assert all("x" * 2000 in m["content"] for m in messages[-KEEP_RESULTS:])
    assert PRUNE_STEPS == 50


async def test_extending_a_budget_past_fifty_prunes_first(make_app, monkeypatch):
    seen = []
    real = _Results.prune

    def spy(self, messages):
        seen.append(len(self.names))
        real(self, messages)

    monkeypatch.setattr(_Results, "prune", spy)
    app = make_app()
    worker = await worker_for(app, *[call("read_page")] * 31, call("finish", result="Read it."), INVALID, max_steps=30)

    class Pages(Sandbox):
        n = 0

        async def markdown(self):
            Pages.n += 1
            return {"markdown": f"page {Pages.n}"}

    app.sandbox.__class__ = Pages
    await worker.enqueue(OWNER, "Read")  # 30 steps run out; the extension to 60 goes past 50, so it prunes first
    await asyncio.wait_for(asyncio.shield(worker._job), 30)
    assert seen == [30]  # pruned once, when the extension took it to 60, with all 30 results seen
