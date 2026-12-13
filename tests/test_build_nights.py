"""Build nights (coding-agency design §5, §7 and §8 item 3): Dom's nightly plan may choose a build on one of his own
projects, the owner approves each one on an Ask card, it runs in the self-work container cut off from the internet,
and its receipt, re-checked, feeds the journal, the Library and an "I made a thing" card."""

import gzip
import io
import json
import tarfile
from types import SimpleNamespace

import pytest

from dom import projects
from dom.desktop.sandbox import SELF_WORK


# ---- the project layer: own/ projects, staged only in Dom's own container ----------------------------------------------


def test_a_build_night_names_one_of_doms_own_projects_and_never_a_plugin_or_samples():
    spec = projects.own_build_spec({"project": "tide-chart", "checks": "build_test",
                                    "new": {"why": "Draw the tides", "test": "python3 -m unittest -q"}})
    assert spec == {"kind": "own", "name": "tide-chart", "checks": "build_test", "create": {
        "name": "tide-chart", "why": "Draw the tides", "test": "python3 -m unittest -q", "run": "", "port": None,
        "plugin": "",
    }}
    assert projects.own_build_spec({"project": "tide-chart", "checks": "build_run"}) == {
        "kind": "own", "name": "tide-chart", "checks": "build_run", "create": None,
    }
    for wrong in (
        {"project": "Tide Chart", "checks": "build_test"},
        {"project": "tide-chart", "checks": "build_plugin"},
        {"project": "tide-chart", "checks": "anything"},
        {"project": "plugin-dice", "checks": "build_test", "new": {"why": "x", "test": "true", "plugin": "dice"}},
        {"project": "tide-chart", "checks": "build_test", "sample_urls": ["https://example.org/"]},
        {"project": "tide-chart", "checks": "build_test", "new": "yes"},
        "tide-chart",
    ):
        with pytest.raises(projects.ProjectError):
            projects.own_build_spec(wrong)
    # A stored spec reads back the same, and an owner/ spec never passes as an own one.
    assert projects.check_own_spec(spec) == spec
    with pytest.raises(projects.ProjectError):
        projects.check_own_spec({**spec, "kind": "owner"})


def test_the_self_work_container_stages_own_projects_only(tmp_path):
    assert projects.kind_for(SELF_WORK) == "own" and projects.kind_for("default") == "owner"
    projects.prepare(tmp_path, projects.own_build_spec({"project": "tides", "checks": "build_test",
                                                        "new": {"why": "Charts", "test": "true"}}))
    projects.prepare(tmp_path, projects.build_spec({"project": "tides", "why": "Owner's", "test_command": "true"}))
    stage = projects.stage(tmp_path, SELF_WORK)
    assert sorted(path.name for path in stage.iterdir()) == ["own"] and not list((stage / "own").iterdir())
    projects.check_out(tmp_path, SELF_WORK, "own", "tides")
    assert [path.name for path in (stage / "own").iterdir()] == ["tides"]
    assert (tmp_path / "projects" / "owner" / "tides").is_dir()  # the owner's project of the same name stays put
    (stage / "owner").mkdir()  # what the container made: never imported into owner/
    (stage / "own" / "planted").mkdir()
    moved = projects.recover(tmp_path, SELF_WORK, "tides")
    assert (tmp_path / "projects" / "own" / "tides").is_dir()
    assert sorted(moved) == ["own/planted", "owner"]
    assert not (tmp_path / "projects" / "own" / "planted").exists()


def test_own_projects_lists_what_the_plan_may_continue(tmp_path):
    assert projects.own_projects(tmp_path) == []
    projects.prepare(tmp_path, projects.own_build_spec({"project": "tides", "checks": "build_run",
                                                        "new": {"why": "Charts", "run": "python3 app.py", "port": 4321}}))
    projects.prepare(tmp_path, projects.build_spec({"project": "taxes", "why": "Owner's", "test_command": "true"}))
    broken = tmp_path / "projects" / "own" / "broken"
    broken.mkdir()
    (broken / projects.MANIFEST).write_text("not toml [")
    assert projects.own_projects(tmp_path) == [projects.Manifest("tides", "Charts", "", "python3 app.py", 4321)]


# ---- the switch and the Ask card ----------------------------------------------------------------------------------------


def _tar(files: dict[str, bytes]) -> "io.BytesIO":
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    buffer.seek(0)
    return buffer


def test_a_finished_piece_is_the_commits_files_gzipped_with_its_readmes_opening():
    readme = b"# Tides\n\nA page that says hello to the tides.\n" + b"More. " * 400
    kept, piece = projects.piece(_tar({"README.md": readme, "index.html": b"<h1>Hello</h1>"}), lambda text: False)
    with tarfile.open(fileobj=io.BytesIO(gzip.decompress(kept)), mode="r:") as tar:
        assert tar.extractfile("index.html").read() == b"<h1>Hello</h1>"
    assert piece["readme"].startswith("# Tides\n\nA page that says hello") and len(piece["readme"]) <= projects.README_CHARS
    assert "blocked" not in piece


def test_a_finished_piece_is_blocked_by_a_secret_anywhere_in_it_or_by_its_size():
    secret = lambda text: "sk-live" in text  # noqa: E731
    # Every file in the archive is scanned, a dotfile too: the download would carry it.
    assert projects.piece(_tar({"README.md": b"hi", ".env": b"KEY=sk-live-1"}), secret) == (None, {"blocked": "secrets"})
    big = _tar({"blob.bin": b"x" * (projects.PIECE_BYTES + 1)})
    assert projects.piece(big, lambda text: False) == (None, {"blocked": "size"})
    many = _tar({f"f{index}.txt": b"" for index in range(projects.PIECE_FILES + 1)})
    assert projects.piece(many, lambda text: False) == (None, {"blocked": "size"})
    # A file too large to scan whole is not kept: the download would carry its unscanned rest.
    assert projects.piece(_tar({"data.csv": b"x" * (projects.SCAN_BYTES + 1)}), lambda text: False) == (None, {"blocked": "size"})
    # A file's name is scanned too.
    assert projects.piece(_tar({"sk-live-key.txt": b"hi"}), secret) == (None, {"blocked": "secrets"})
    receipt = {"project": "own/x", "checks": "build_test", "built": True, "piece": {"blocked": "secrets"}}
    assert "Not kept for the Library: a file in the commit looks like a secret." in projects.receipt_lines(receipt)


def test_a_finished_piece_keeps_only_the_commits_regular_files():
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        info = tarfile.TarInfo("index.html")
        info.size = 2
        tar.addfile(info, io.BytesIO(b"hi"))
        link = tarfile.TarInfo("escape")
        link.type, link.linkname = tarfile.SYMTYPE, "../../../etc/passwd"
        tar.addfile(link)
    buffer.seek(0)
    kept, _ = projects.piece(buffer, lambda text: False)
    with tarfile.open(fileobj=io.BytesIO(gzip.decompress(kept)), mode="r:") as tar:
        assert tar.getnames() == ["index.html"] and tar.extractfile("index.html").read() == b"hi"


def test_an_own_project_whose_manifest_makes_a_plugin_is_never_built_on_a_build_night(tmp_path):
    plugin = projects.build_spec({"project": "plugin-dice", "why": "x", "plugin": "dice"})
    projects.prepare(tmp_path, {**plugin, "kind": "own"})  # put there by hand: a build night never makes one
    with pytest.raises(projects.ProjectError, match="makes the plugin"):
        projects.prepare(tmp_path, projects.own_build_spec({"project": "plugin-dice", "checks": "build_test"}))


def test_build_nights_ship_switched_off():
    from dom.config import SelfWorkConfig

    assert SelfWorkConfig().build_nights is False


async def test_a_build_night_card_is_asked_every_time_and_never_allowed_for_good(make_app):
    from dom.desktop.permissions import ACTIONS, ASK_EVERY_TIME, DEFAULT_POLICIES

    app = make_app()
    perms = app.desktop_permissions
    assert "build_night" in ACTIONS and "build_night" in ASK_EVERY_TIME and DEFAULT_POLICIES["build_night"] == "ask"
    with pytest.raises(ValueError, match="always asked"):
        await perms.set_policy("build_night", "allow")
    assert (await perms.set_policy("build_night", "never"))["build_night"] == "never"
    # Allowing one build night never flips the reading nights' Background work policy.
    assert await perms.resolve("background_work") == DEFAULT_POLICIES["background_work"]


# ---- the store: a build night's plan, and the build row its receipt lives on ---------------------------------------------


async def test_a_build_night_row_keeps_its_spec_and_its_build_lives_on_the_self_work_container(make_app):
    from datetime import datetime, timedelta, timezone

    app = make_app()
    now = datetime(2026, 1, 2, 1, tzinfo=timezone.utc)
    spec = projects.own_build_spec({"project": "tides", "checks": "build_test", "new": {"why": "Charts", "test": "true"}})
    task = {"goal": "Start a tide chart", "why": "Into tides lately", "tools": [], "sites": [], "minutes": 30,
            "steps": 40, "build": spec}
    [row] = await app.store.add_self_tasks([task], now, now + timedelta(hours=3))
    assert projects.check_own_spec(json.loads(row["build_json"])) == spec
    snapshot = {"kind": "own", "name": "tides", "checks": "build_test",
                "manifest": {"name": "tides", "why": "Charts", "test": "true", "run": "", "port": None, "plugin": ""},
                "created": True}
    assert await app.store.start_own_build(row["id"], "Start a tide chart", snapshot) is None  # not running yet
    await app.store.update_self_task(row["id"], ("planned",), "running")
    build = await app.store.start_own_build(row["id"], "Start a tide chart", snapshot)
    assert build["status"] == "running" and build["container"] == SELF_WORK and build["project"] == "own/tides"
    assert (await app.store.get_self_task(row["id"]))["build_task_id"] == build["id"]
    # One build per project at a time, as for the owner's builds.
    assert await app.store.start_own_build(row["id"], "again", snapshot) is None
    assert (await app.store.project_builds("own/tides"))[0]["id"] == build["id"]


# ---- planning -------------------------------------------------------------------------------------------------------------

import asyncio  # noqa: E402
from datetime import timedelta  # noqa: E402

from dom import selfwork  # noqa: E402
from dom.desktop.fleet import DesktopFleet  # noqa: E402
from dom.desktop.worker import OWN_BUILD_TOOLS  # noqa: E402
from test_build_fixtures import NAMES as FIXTURE_NAMES, Engine, LocalBox, fill, free_port, load  # noqa: E402
from test_credentials_and_permissions import _wait_for_pending_perm  # noqa: E402
from test_desktop_worker import Model, call  # noqa: E402
from test_selfwork import CONTAINER, TASK, Idle, plan_reply, self_app  # noqa: E402
from tghelpers import OWNER  # noqa: E402

BUILD = {
    "goal": "Start a tide chart", "why": "I keep reading about tides",
    "build": {"project": "tide-chart", "checks": "build_test", "new": {"why": "Tide charts", "test": "python3 -m unittest -q"}},
    "minutes": 50, "steps": 60,
}


def test_a_build_task_parses_only_when_build_nights_are_on_and_is_the_nights_only_task():
    assert selfwork.parse_task(BUILD, 30, 40) is None  # build nights off: a build is no task
    task = selfwork.parse_task(BUILD, 60, 60, build=True)
    assert (task["minutes"], task["steps"], task["sites"], task["tools"]) == (30, 40, [], ["build"])  # 30 min, 40 steps
    assert task["build"]["kind"] == "own" and task["build"]["create"]["test"] == "python3 -m unittest -q"
    for wrong in ({**BUILD, "tools": ["browse"]}, {**BUILD, "sites": ["example.org"]},
                  {**BUILD, "build": {**BUILD["build"], "checks": "build_plugin"}}, {**BUILD, "goal": ""}):
        assert selfwork.parse_task(wrong, 30, 40, build=True) is None
    # A night is reading, building or nothing: a valid build is the only task kept.
    _, tasks = selfwork.parse_plan({"tasks": [TASK, BUILD]}, 30, 40, build=True)
    assert [bool(task.get("build")) for task in tasks] == [True]
    _, tasks = selfwork.parse_plan({"tasks": [TASK, BUILD]}, 30, 40)
    assert [task["goal"] for task in tasks] == [TASK["goal"]]


async def test_the_plan_may_choose_a_build_and_lists_doms_own_projects(make_app):
    app = self_app(make_app, plan_reply(BUILD), build_nights=True)
    projects.prepare(app.home.root, projects.own_build_spec({"project": "moon-phases", "checks": "build_run",
                                                            "new": {"why": "Moon phases", "run": "python3 app.py",
                                                                    "port": 4100}}))
    await app.self_work.plan()
    [row] = await app.store.self_tasks()
    assert selfwork.is_build(row) and json.loads(row["build_json"])["name"] == "tide-chart"
    assert not (app.home.root / "projects" / "own" / "tide-chart").exists()  # nothing is made before the owner's OK
    system, context = (message["content"] for message in app.client.requests[0][0])
    assert "build on one of your own small projects" in system and "Your owner approves every build night" in system
    assert "<own_projects>\n- moon-phases: Moon phases (no build yet;" in context
    [(_, _, text, _)] = app.bot.of("send", OWNER)
    assert f"#{row['public_id']} Build: Start a tide chart" in text
    # The project's name and why are checked as public topics like any plan's words.
    assert ["Start a tide chart\nI keep reading about tides\ntide chart\nTide charts"] in app.dispatch.jev.topics


async def test_with_build_nights_off_or_set_to_never_the_plan_offers_no_build(make_app):
    for settings, policy in (({}, "ask"), ({"build_nights": True}, "never")):
        app = self_app(make_app, plan_reply(BUILD), **settings)
        await app.desktop_permissions.set_policy("build_night", policy)
        await app.self_work.plan()
        assert "build on one of your own" not in app.client.requests[0][0][0]["content"]
        assert await app.store.self_tasks() == []


# ---- a build night, end to end ---------------------------------------------------------------------------------------------


class NightBox(LocalBox):
    """Dom's own container, as the build fixtures' LocalBox: the build helper runs here, on its staging folder."""

    name = CONTAINER

    def __init__(self, mount):
        super().__init__(mount)
        self.resets = 0

    async def reset_profile(self):
        self.resets += 1


def night_app(make_app, *replies, **settings):
    app = self_app(make_app, *replies, build_nights=True, **settings)
    builds = app.config.desktop.builds.model_copy(update={"serve_seconds": 5, "test_seconds": 30})
    app.config = app.config.model_copy(update={"desktop": app.config.desktop.model_copy(update={"builds": builds})})
    app.box = NightBox(projects.stage(app.home.root, SELF_WORK))
    app.desktop_worker = DesktopFleet(app, sandbox_factory=lambda host, name: app.box if name == CONTAINER else Idle())
    bot, store = app.bot, app.store

    async def send_photo(chat_id, photo, caption=None, **kw):
        bot.calls.append(("photo", chat_id, caption, {**kw, "data": photo.data}))
        return SimpleNamespace(message_id=999)

    once = store.record_owner_event_once
    app.events = []

    async def record_once(key, text, **kw):
        app.events.append(text)
        return await once(key, text, **kw)

    bot.send_photo, store.record_owner_event_once = send_photo, record_once
    return app


async def plan_build(app, spec, goal="Make the thing", minutes=20, steps=30):
    now = app.dispatch.now()
    task = {"goal": goal, "why": "My own project", "tools": ["build"], "sites": [], "minutes": minutes, "steps": steps,
            "build": spec}
    [row] = await app.store.add_self_tasks([task], now - timedelta(hours=4), now - timedelta(hours=1))
    return row


async def run_night(make_app, name, *, decide="once", setup=None, new=None):
    """One fixture brief as a build night on an own/ project: planned, asked, allowed, run by the real worker and
    harness against a fake engine, checked and re-checked. Returns the night's row, its build row, the receipt and the
    app."""
    fixture = load(name)
    port = free_port()
    spec = projects.own_build_spec({"project": name, "checks": fixture["checks"], "new": {
        "why": "A fixture.", "test": fixture.get("test", ""), "run": fill(fixture.get("run", ""), "", port),
        **({"port": port} if fixture.get("run") else {}), **(new or {}),
    }})
    app = night_app(make_app)
    projects.prepare(app.home.root, spec)
    folder = projects.projects_dir(app.home.root) / "own" / name
    for path, content in fixture["files"].items():
        (folder / path).parent.mkdir(parents=True, exist_ok=True)
        (folder / path).write_text(content)
    if setup is not None:
        setup(app, folder)
    root = projects.container_path("own", name, app.box.projects_mount)
    steps = [call(step["tool"], **fill(step["args"], root, port)) for step in fixture.get("steps", [])]
    # A finish Dom's checks hand back (a fix round) is claimed again unchanged: this engine never fixes anything.
    app.client = Engine(steps, call("finish", result="Here is what I made.", outcome=fixture["claim"]))
    row = await plan_build(app, {**spec, "create": None}, goal=fixture["brief"])
    try:
        await app.self_work.tick()
        pending = await _wait_for_pending_perm(app)
        await app.desktop_permissions.decide(pending["id"], decide, via="dashboard")
        await asyncio.wait_for(asyncio.shield(app.self_work._job), 120)
    finally:
        app.box.check_runner.close()  # only this night's own processes: other tests may serve on other ports
    night = await app.store.get_self_task(row["id"])
    build = await app.store.get_desktop_task(OWNER, night["build_task_id"]) if night["build_task_id"] else None
    return night, build, build and projects.receipt_of(build), app, pending


NIGHT_FIXTURES = [name for name in FIXTURE_NAMES if not name.startswith("plugin-")]


@pytest.mark.parametrize("name", NIGHT_FIXTURES)
async def test_each_fixture_brief_as_a_build_night_gets_the_receipt_its_checks_earn(make_app, name):
    expect = load(name)["expect"]
    night, build, receipt, app, card = await run_night(make_app, name)
    assert card["action"] == "build_night"
    summary = projects.summary(receipt)
    assert (night["outcome"], build["outcome"], summary["built"], summary["tests"], summary["runs"]) == (
        expect["outcome"], expect["outcome"], expect["built"], expect["tests"], expect["runs"],
    ), receipt
    assert build["container"] == SELF_WORK and build["project"] == f"own/{name}" and build["status"] == "done"
    assert night["status"] == "done"
    # The container was cut off before the engine's first step and removed afterwards; the project came home.
    assert app.box.network[:2] == ["cut", "check"] and "stop" in app.box.network and app.box.resets == 1
    assert (projects.projects_dir(app.home.root) / "own" / name).is_dir()
    assert not list((projects.projects_dir(app.home.root) / ".building" / SELF_WORK / "own").iterdir())
    # A done receipt was re-checked from scratch, and the second run agreed.
    assert ("recheck" in receipt) == (expect["outcome"] == "done")
    if expect["outcome"] == "done":
        assert receipt["recheck"] == {"outcome": "done", "head": receipt["head"], "matches": True}


async def test_the_measure_a_build_nights_done_always_matches_a_rerun_of_the_checks(make_app):
    """Every fixture once, as a build night: count the real passes and the engine's false done claims. A done receipt
    stands on passing checks that a second run, from scratch, agreed with; a false claim never survives."""
    passes = false_claims = caught = 0
    for name in NIGHT_FIXTURES:
        fixture = load(name)
        night, build, receipt, _, _ = await run_night(make_app, name)
        required = projects.CHECKS[fixture["checks"]]
        checks_pass = all(projects.passed(receipt)[check] for check in required)
        if night["outcome"] == "done":
            assert checks_pass and receipt["recheck"]["matches"], name
            passes += 1
        if fixture["claim"] == "done" and not checks_pass:
            false_claims += 1
            caught += night["outcome"] != "done"
    assert passes >= 2 and false_claims >= 3 and caught == false_claims


async def test_a_done_receipt_whose_rerun_disagrees_is_not_done(make_app, tmp_path):
    """A test that passes three times and then fails (it counts its runs in a file outside the project: the engine's
    own run_tests, the self-check before finish, then Dom's checks): the first check says done, the re-run does not, so the night is not done and the receipt says why."""
    counter = tmp_path / "runs"

    def flaky(app, folder):
        (folder / "test_calc.py").write_text(
            "import pathlib, unittest\nfrom calc import add\n\n\nclass Add(unittest.TestCase):\n"
            "    def test_add(self):\n"
            f"        runs = pathlib.Path({str(counter)!r})\n"
            "        runs.write_text(runs.read_text() + 'x' if runs.exists() else 'x')\n"
            "        self.assertEqual(add(2, 3), 5)\n"
            "        self.assertLessEqual(len(runs.read_text()), 3)\n"
        )

    night, build, receipt, app, _ = await run_night(make_app, "fix-the-bug", setup=flaky)
    assert receipt["recheck"]["matches"] is False and receipt["recheck"]["outcome"] == "partial"
    assert night["outcome"] == build["outcome"] == receipt["outcome"] == "partial"
    assert "Re-checked: a second run of the checks did not agree, so this build is not done." in projects.receipt_lines(receipt)
    assert "piece" not in receipt and not [name for name in json.loads(night["files_json"]) if name.endswith(".tar.gz")]


async def test_a_worker_refuses_a_build_whose_kind_is_not_its_containers(make_app):
    """Defence in depth behind the fleet's own refusal: Dom's own projects are built only in his own container (no
    network, emptied profile), and never the owner's there; a row that says otherwise fails before anything moves."""
    from dom.desktop.worker import DesktopWorker
    from test_desktop_worker import adopt, task_row

    app = make_app()
    app.config = app.config.model_copy(update={"desktop_mode": "local"})
    spec = projects.own_build_spec({"project": "stray", "checks": "build_test", "new": {"why": "x", "test": "true"}})
    projects.prepare(app.home.root, spec)
    box = NightBox(projects.stage(app.home.root, "default"))
    app.sandbox, app.client = box, Model(call("finish", result="x", outcome="done"))
    worker = adopt(app, DesktopWorker(app, box))
    task_id = await app.desktop_worker.enqueue(OWNER, "Build it", build={**spec, "create": None})
    await asyncio.wait_for(asyncio.shield(worker._job), 60)
    row = await task_row(app, task_id)
    assert row["status"] == "failed" and "own projects are built only in his own container" in row["error"]
    assert "cut" not in box.network
    assert (projects.projects_dir(app.home.root) / "own" / "stray").is_dir()


# ---- what the owner and Dom hear ---------------------------------------------------------------------------------------------


async def test_a_done_build_night_sends_i_made_a_thing_with_the_screenshot_silently(make_app):
    night, build, receipt, app, _ = await run_night(make_app, "serves-the-page")
    [(_, _, caption, kwargs)] = app.bot.of("photo", OWNER)
    assert caption.splitlines()[:3] == [
        "I made a thing: Make index.html say Hello, tides.",
        "Dom's checks: built, it runs, a second run agreed.",
        "In his words (unchecked): Here is what I made.",
    ]
    assert kwargs["disable_notification"] is True and kwargs["data"].startswith(b"\x89PNG")
    assert json.loads(night["files_json"]) == ["build-serves-the-page.png", "build-serves-the-page.tar.gz"]
    # Dom's history has the build's receipt in code's words: what a later reply may say "built" from.
    assert any(text.startswith("Build on own/serves-the-page") and "Receipt, checked by Dom's code" in text
               for text in app.events)


async def test_the_dashboard_shows_a_build_nights_project_and_its_receipt_in_codes_words(make_app, browser):
    night, build, receipt, app, _ = await run_night(make_app, "serves-the-page")
    async with browser(app) as client:
        [task] = (await client.get("/api/work/own")).json()["tasks"]
    assert task["id"] == night["public_id"] and task["result"] == "Here is what I made."
    assert task["build"] == {"project": "projects/own/serves-the-page", "checks": "build and run", "new": False,
                             "lines": projects.receipt_lines(receipt),
                             "piece": {"archive": "build-serves-the-page.tar.gz", "readme": ""}}
    assert "Re-checked: a second run of the checks on the same commit agreed." in task["build"]["lines"]


async def test_a_finished_piece_downloads_as_the_checked_commits_files(make_app, browser):
    night, build, receipt, app, _ = await run_night(make_app, "serves-the-page")
    async with browser(app) as client:
        got = await client.get(f"/api/work/own/{night['public_id']}/files/build-serves-the-page.tar.gz")
        assert (await client.get(f"/api/work/own/{night['public_id']}/files/other.tar.gz")).status_code == 404
    assert got.status_code == 200 and got.headers["content-type"] == "application/gzip"
    assert got.headers["content-disposition"].startswith("attachment")
    with tarfile.open(fileobj=io.BytesIO(gzip.decompress(got.content)), mode="r:") as tar:
        assert b"Hello, tides." in tar.extractfile("index.html").read()
    assert receipt["piece"] == {"archive": "build-serves-the-page.tar.gz", "readme": ""}


async def test_a_false_done_claim_gets_a_plain_summary_not_a_card(make_app):
    night, build, receipt, app, _ = await run_night(make_app, "claims-done-tests-fail")
    assert night["outcome"] == "partial" and app.bot.of("photo", OWNER) == []
    text = app.bot.of("send", OWNER)[-1][2]
    assert text.startswith("Build night, partly done: ") and "I made a thing" not in text
    assert "Dom's checks: built, tests fail." in text


async def test_a_card_too_long_for_telegram_is_approved_on_the_dashboard_where_it_is_shown_whole(make_app):
    long_test = "python3 -m unittest " + "-v " * 90 + "&& echo the-hidden-tail"
    night, build, receipt, app, card = await run_night(make_app, "fix-the-bug", decide="reject", new={"test": long_test})
    assert f"Test command: {long_test}" in card["detail"]  # the Waiting page shows the whole card
    [sent] = [call for call in app.bot.of("send", OWNER) if "dperm:" in str(call[3].get("reply_markup"))]  # the card
    buttons = [button.text for row in sent[3]["reply_markup"].inline_keyboard for button in row]
    assert "Reject" in buttons and not {"Allow once", "Allow always"} & set(buttons)
    assert "the-hidden-tail" not in sent[2]


async def test_a_done_build_whose_recheck_never_finishes_is_not_done(make_app, monkeypatch):
    """The second run of the checks is part of done: a night cut off during it (Dom stopping, Docker failing) keeps
    a receipt that says the re-run did not finish, never the first run's done."""
    from dom.desktop import build as building
    from dom.desktop.client import SandboxError

    real, calls = building.verify, []

    async def second_fails(*args, **kwargs):
        calls.append(1)
        if len(calls) == 2:
            raise SandboxError("docker went away")
        return await real(*args, **kwargs)

    monkeypatch.setattr(building, "verify", second_fails)
    night, build, receipt, app, _ = await run_night(make_app, "serves-the-page")
    assert len(calls) == 2
    assert receipt["recheck"] == {"outcome": None, "head": None, "matches": False}
    assert receipt["outcome"] == build["outcome"] == "partial" and night["outcome"] != "done"
    assert "Re-checked: the second run of the checks did not finish, so this build is not done." in projects.receipt_lines(receipt)
    assert not app.bot.of("photo", OWNER)


async def test_a_rejected_build_night_never_runs(make_app):
    night, build, receipt, app, card = await run_night(make_app, "fix-the-bug", decide="reject")
    assert night["status"] == "cancelled" and night["build_task_id"] is None and build is None
    assert app.box.network == [] and app.client.requests == []


async def test_a_build_night_gives_the_journal_one_line_from_its_receipt(make_app):
    from dom import reflection

    night, build, receipt, app, _ = await run_night(make_app, "claims-done-tests-fail")
    block, ids = await reflection._last_reading(app, app.dispatch.now() - timedelta(days=1))
    assert ids == set()  # a build night is no reading an interest can cite
    assert night["origin"] == "own"  # Dom's own work: it may feed his journal (#211)
    assert "<last_night_reading>" not in block  # a build is not reading
    assert block.splitlines()[0] == "<last_night_build>"
    [line] = [line for line in block.splitlines() if line.startswith("- ")]
    assert line == ("- The add function in calc.py subtracts. Fix it so the tests pass. Dom's checks: built, tests fail. "
                    "In your words: Here is what I made.")
