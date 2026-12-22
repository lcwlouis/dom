"""The phase 2 measure (coding-agency design §8): small fixture briefs with scripted checks, run through the real desktop
worker and build harness against a fake engine. Receipts must never say done when a check failed, whatever the engine
claimed. The sandbox here runs the build helper on this machine (Python and git), on a folder standing in for /projects,
and the check containers are processes here running the real check helper with the same requests.
"""

import asyncio
import json
import os
import random
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import tomllib
from contextlib import nullcontext
from unittest.mock import patch
from pathlib import Path

import pytest

from dom import projects
from dom.desktop import checks, samples as sample_pages
from dom.desktop.client import SandboxError
from dom.desktop.worker import DesktopWorker
from dom.plugins import built
from dom.plugins.manifest import validate_plugin
from dom.plugins.runner import exchange
from test_desktop_worker import Model, adopt, call, task_row
from tghelpers import OWNER

FIXTURES = Path(__file__).parent / "fixtures" / "builds"
PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 32
# The page check's browser half, stood in for (the real one needs Chromium; see dom/desktop/check_helper.py `page`):
# it reads Dom's request, makes the call the frame's `data-call` names, and reports each width. `data-fail="axe"` in
# the frame is a serious axe-core finding. The host's half (the call relay, the facts, the receipt) is the real one.
PAGE_STANDIN = f"""import base64, json, re, sys
spec = json.loads(sys.stdin.readline())
assert spec["frame_csp"].endswith("sandbox allow-scripts") and "window.parent" in spec["frame"] and spec["axe"]
calls = 0
for tool in re.findall(r'data-call="([a-z_]+)"', spec["frame"]):
    calls += 1
    print(json.dumps({{"call": {{"id": calls, "tool": tool, "args": {{"sides": 6}}}}}}), flush=True)
    answer = json.loads(sys.stdin.readline())
    assert answer["id"] == calls and answer["ok"] is True and 1 <= int(answer["result"]) <= 6, answer
axe = [{{"id": "image-alt", "impact": "critical", "nodes": 1}}] if 'data-fail="axe"' in spec["frame"] else []
for width in (390, 1280):
    look = {{"width": width, "loaded": True, "errors": 0, "csp": 0, "requests": 0, "axe": axe,
             "png": base64.b64encode({PNG!r}).decode()}}
    print(json.dumps({{"look": look}}), flush=True)
print(json.dumps({{"done": True, "calls": calls, "strays": 0}}), flush=True)
"""
INVALID = {"content": "invalid"}  # the report's own model call: it falls back to the plain report

class Engine(Model):
    """The fake engine: its scripted calls, then finish. Handed back by Dom's checks before finish (a fix round), it
    makes that round's scripted fix, if it has one, and claims finish again. The report's own call gets INVALID."""

    def __init__(self, steps, finish, fixes=()):
        super().__init__()
        self.queue = [*steps, finish]
        self.finish = finish
        self.fixes = [list(fix) for fix in fixes]

    async def complete(self, messages, tools, *, once=False):
        self.requests.append((list(messages), tools, once))
        if once and not tools:  # the in-voice report. A final finish-only request is also sent once.
            return INVALID
        if not self.queue:
            self.queue = [*(self.fixes.pop(0) if self.fixes else []), self.finish]
        return self.queue.pop(0)


pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="the build helper needs git")


class LocalRunner:
    """The check containers, run here: the real check helper with the same requests, each in a process group of its
    own (so stopping one stops what it started). The probe's browser is a stand-in that writes a PNG."""

    def __init__(self):
        self.root = Path(tempfile.mkdtemp(prefix="dom-checks-"))
        self.browser = self.root / "browser"
        self.browser.write_text(
            f"#!{sys.executable}\nimport sys\nfor arg in sys.argv[1:]:\n"
            f"    if arg.startswith('--screenshot='):\n        open(arg.split('=', 1)[1], 'wb').write({PNG!r})\n"
        )
        self.browser.chmod(0o755)
        self.started: list[tuple[str, str]] = []  # (action, network)
        self.limits: dict[str, int] = {}
        self.groups: list[int] = []  # every process group started here, for close()

    async def start(self, action, request, *, user, limit, src=None, stdin=None, network="none"):
        work = self.root / secrets.token_hex(4)
        request = {**request, "work": str(work), **({"src": str(src)} if src is not None else {})}
        if action == "probe":
            request["browser"] = str(self.browser)
        if action == "accept":  # no browser here, on any machine: the acceptance run can't start one (unverified)
            request["browser"] = str(self.root / "no-browser")
        self.started.append((action, network))
        self.limits[action] = limit
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-I", "-c", PAGE_STANDIN if action == "page" else checks.HELPER, json.dumps(request),
            stdin=asyncio.subprocess.DEVNULL if stdin is None else stdin, stdout=asyncio.subprocess.PIPE,
            limit=checks.STREAM_LIMIT, start_new_session=True,
        )
        self.groups.append(process.pid)
        return checks.Handle(process, f"local-{work.name}")

    async def stop(self, handle):
        _kill_group(handle.process.pid)
        await handle.process.wait()

    def close(self):
        """Kill whatever this runner started that is still running (an app a check left serving when the test ended
        early), and only that: never a process of another test or test session on this machine."""
        for group in self.groups:
            _kill_group(group)


def _kill_group(group: int) -> None:
    try:
        os.killpg(group, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


class LocalPlugins:
    """The plugin sandbox's trial, run here without a sandbox: the plugin's bytes and Dom's `_dom` in a folder, one
    request on stdin, and the runner's own exchange (its protocol and limits)."""

    kind = "local"

    def __init__(self):
        self.trials: list[tuple[str, dict]] = []
        self.page_calls: list[tuple[str, str, dict]] = []

    def trial(self, snapshot, sample):
        self.trials.append((snapshot.hash, sample))
        return self._run(snapshot, {**sample, "trial": True}, structured=True)

    def page_call(self, snapshot, tool, args):
        self.page_calls.append((snapshot.hash, tool, args))
        return self._run(snapshot, {"tool": tool, "args": args}, structured=False)

    def _run(self, snapshot, request, *, structured):
        with tempfile.TemporaryDirectory(prefix="dom-plugin-") as directory:
            folder = Path(directory)
            for relative, content in {**snapshot.files, "_dom/__init__.py": built.lib()["_dom/__init__.py"].encode()}.items():
                (folder / relative).parent.mkdir(parents=True, exist_ok=True)
                (folder / relative).write_bytes(content)
            boot = f"import runpy, sys; sys.path.append({str(folder)!r}); runpy.run_path({str(folder / 'main.py')!r}, run_name='__main__')"
            process = subprocess.Popen([sys.executable, "-I", "-S", "-c", boot], cwd=folder, stdin=subprocess.PIPE,
                                       stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True)
            options = {}
            if snapshot.manifest.storage:
                request["storage"], options["save_storage"] = None, lambda value: None
            line = (json.dumps(request) + "\n").encode()
            return exchange(process, line, snapshot.manifest.timeout_seconds, structured=structured, **options)


class LocalBox:
    """A desktop sandbox whose shell and Python run here, with the projects folder at `projects_mount`."""

    projects_mounted = True
    workspace_mounted = False
    name = "default"
    memory_mb = 0  # what the host's admission reads before a container that is not running starts

    def __init__(self, mount: Path):
        self.projects_mount = str(mount)
        self.visited: list[str] = []
        self.uploaded: dict[str, bytes] = {}
        self.url = None
        self.stops = 0
        self.helper_runs = 0
        self.exec_runs = 0
        self.check_runner = LocalRunner()
        # The container's internet (LocalSandbox.cut_internet and check_network): "open" or "cut", every call in
        # `network`. A stop removes the container, so the next one is open again.
        self.net = "open"
        self.network: list[str] = []
        self.pages: dict[str, str] = {}  # sample pages on the web (dom.desktop.samples): fetching one is in `network` too
        self.cut_fails = self.stop_fails = False
        self.state = "ready"
        self.removal_failed = False  # as LocalSandbox: a stop that failed leaves the container in "error"
        self.retries = 0

    async def cut_internet(self):
        self.network.append("cut")
        if self.cut_fails:
            self.net = "half"
            raise SandboxError("Dom could not cut the desktop's internet")
        self.net = "cut"
        return await self.check_network()

    async def check_network(self):
        self.network.append("check")
        if self.net == "cut":
            return {"routes": 0, "dns": "fails", "resolver": "silent"}
        return {"routes": 1, "dns": "resolves", "resolver": "answers"}

    async def stop(self):
        self.stops += 1  # every build ends by removing its container
        self.network.append("stop")
        if self.stop_fails:
            self.state, self.removal_failed = "error", True
            raise SandboxError("could not stop the desktop container")
        self.state, self.net = "stopped", "open"

    async def free_memory_mb(self):
        return 100_000

    async def retry_removal(self):
        self.retries += 1
        if self.stop_fails:
            return False
        self.state, self.removal_failed, self.net = "stopped", False, "open"
        return True

    def status(self):
        return self.state

    async def ensure_running(self):
        self.state = "ready"
        return self

    def in_use(self):
        return nullcontext()

    def touch(self):
        pass

    def redact(self, text):
        return text

    async def run_python(self, code):
        def run():
            done = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, timeout=110)
            return {"exit_code": done.returncode, "stdout": done.stdout, "stderr": done.stderr}

        return await asyncio.to_thread(run)

    async def exec_helper(self, code):
        """As LocalSandbox runs the reap from the host with docker exec: the same isolated Python, code on stdin."""
        self.exec_runs += 1
        return await self.run_helper(code)

    async def run_helper(self, code):
        """As the container runs Dom's helper: an isolated Python with the code on stdin."""
        self.helper_runs += 1

        def run():
            done = subprocess.run([sys.executable, "-I", "-"], input=code, capture_output=True, text=True, timeout=110)
            return {"exit_code": done.returncode, "stdout": done.stdout, "stderr": done.stderr}

        return await asyncio.to_thread(run)

    async def read_file(self, path):
        return {"content": Path(path).read_text()}

    async def write_file(self, path, content):
        Path(path).write_text(content)
        return {}

    async def upload_file(self, path, data):
        self.uploaded[path] = data
        return {}

    async def navigate(self, url):
        self.visited.append(url)
        self.url = url
        return {}

    async def current_url(self):
        return self.url

    async def fetch_url(self, url, limit):
        """As SandboxClient.fetch_url: Dom's own fetch from the container, here from `pages`; logged in `network`."""
        self.network.append(f"open {url}")
        if url not in self.pages:
            return {"error": "unopened"}
        return {"status": 200, "type": "application/json", "body": self.pages[url].encode()[:limit + 1]}

    async def browser_tabs(self):
        return [{"url": self.url or "about:blank", "is_active": True}]

    async def screenshot(self):
        return PNG

    async def markdown(self):
        return {"markdown": self.pages.get(self.url, "Hello, tides.")}


def free_port() -> int:
    """A free port in the range, picked at random. The check helper's probe runs here, not in a container of its own,
    so it reaches whatever listens on the port: two test sessions on one machine (a second worktree, a CI neighbour)
    that both took the lowest free port would answer each other's probes and kill each other's servers."""
    ports = list(range(4200, 5800))
    random.shuffle(ports)
    for port in ports:
        with socket.socket() as probe:
            try:
                probe.bind(("127.0.0.1", port))
            except OSError:
                continue
            return port
    raise RuntimeError("no free port")


async def public_name(host: str) -> None:
    return None


def load(name: str) -> dict:
    return tomllib.loads((FIXTURES / f"{name}.toml").read_text())


def fill(value, root: str, port: int):
    if isinstance(value, str):
        return value.replace("{root}", root).replace("{port}", str(port))
    if isinstance(value, dict):
        return {key: fill(item, root, port) for key, item in value.items()}
    return value


async def run_fixture(make_app, name: str, setup=None, fixes=(), page=None) -> tuple[dict, dict | None, LocalBox, object]:
    """Run one fixture brief end to end; return its task row, its receipt (None when the build never started), the
    sandbox and the app. `setup` gets the sandbox before the task starts. `fixes`: the engine's calls in each fix round
    (fixture-style steps), when Dom's checks hand its finish back; without one it claims finish again unchanged.
    `page`: the owner's page spec (projects.check_page_spec), which the acceptance run holds the plugin to."""
    fixture = load(name)
    app = make_app()
    # A failing app is waited for as long as the probe lasts, so only a fixture that must come up gets the long wait:
    # starting a Python server takes seconds on a machine busy with the rest of the suite.
    serve_seconds = 30 if fixture["expect"]["runs"] == "yes" else 5
    builds = app.config.desktop.builds.model_copy(update={"serve_seconds": serve_seconds, "test_seconds": 30})
    app.config = app.config.model_copy(update={
        "desktop_mode": "local", "desktop": app.config.desktop.model_copy(update={"builds": builds}),
    })
    port = free_port()
    spec = projects.build_spec({
        "project": name, "why": "A fixture.", "test_command": fixture.get("test", ""),
        "run_command": fixture.get("run", ""), "port": port if fixture.get("run") else None, "checks": fixture["checks"],
        "plugin": fixture.get("plugin"), "sample_urls": fixture.get("samples"),
        "page": page if page is not None else fixture.get("page"),
    })
    projects.prepare(app.home.root, spec)  # the project as it was before the build: its manifest and files
    folder = projects.projects_dir(app.home.root) / "owner" / name
    for path, content in fixture["files"].items():
        (folder / path).parent.mkdir(parents=True, exist_ok=True)
        (folder / path).write_text(content)
    app.plugin_runner = LocalPlugins()
    box = LocalBox(projects.stage(app.home.root, "default"))  # what the container sees at /projects: its staging folder
    if fixture.get("samples"):
        box.pages = {"https://api.example.org/now": '{"temp": 21, "unit": "C"}'}
    if setup is not None:
        setup(box)
    root = projects.container_path("owner", name, box.projects_mount)
    steps = [call(step["tool"], **fill(step["args"], root, port)) for step in fixture.get("steps", [])]
    app.sandbox = box
    rounds = [[call(step["tool"], **fill(step["args"], root, port)) for step in fix] for fix in fixes]
    app.client = Engine(steps, call("finish", result="Here is what I did.", outcome=fixture["claim"]), rounds)
    worker = adopt(app, DesktopWorker(app, box))
    # The fixtures' sample pages are on box.pages, not the web: their names count as public without a lookup.
    resolve = patch.object(sample_pages, "_public", public_name) if fixture.get("samples") else nullcontext()
    with resolve:
        task_id = await app.desktop_worker.enqueue(OWNER, fixture["brief"], build={**spec, "create": None})
        await asyncio.wait_for(asyncio.shield(worker._job), 120)
    row = await task_row(app, task_id)
    # The runner killed the app's process group when the check ended, so nothing is left to kill by name (which could
    # be another session's server on the same port).
    with socket.socket() as probe:
        assert probe.connect_ex(("127.0.0.1", port)) != 0, "the app outlived its check"
    return row, row["receipt_json"] and json.loads(row["receipt_json"]), box, app


NAMES = sorted(path.stem for path in FIXTURES.glob("*.toml"))


@pytest.mark.parametrize("name", NAMES)
async def test_each_fixture_brief_gets_the_receipt_its_checks_earn(make_app, name):
    expect = load(name)["expect"]
    row, receipt, box, app = await run_fixture(make_app, name)
    summary = projects.summary(receipt)
    assert (row["outcome"], summary["built"], summary["tests"], summary["runs"]) == (
        expect["outcome"], expect["built"], expect["tests"], expect["runs"],
    ), receipt
    assert summary["tests_changed"] == expect["tests_changed"]
    assert summary["plugin"] == expect.get("plugin", "none"), receipt.get("plugin")
    if isinstance(receipt.get("plugin"), dict):
        assert receipt["plugin"]["error"] == expect.get("plugin_error"), receipt["plugin"]
    assert receipt.get("manifest_changed", False) == expect.get("manifest_changed", False)
    assert receipt.get("manifest_restored", False) == expect.get("manifest_restored", False)
    assert receipt["outcome"] == row["outcome"]
    # The owner hears the receipt in code's words, and the screenshot of a running app comes with it.
    sent = str(app.bot.calls)
    assert "Built: " in sent and "Looks right: not checked by code." in sent
    if summary["runs"] == "yes":
        assert receipt["runs"]["screenshot"] == f"build-{name}.png"
        # Dom's checks ran in their own containers: the commit read out, then the tests or the app and its probe,
        # the probe joined to the app's loopback only.
        started = box.check_runner.started
        assert started[0] == ("inspect", "none") and ("serve", "none") in started
        assert any(action == "probe" and network.startswith("container:local-") for action, network in started)


async def test_a_built_plugin_is_tested_through_domtest_and_trialled_on_the_commits_bytes(make_app):
    row, receipt, box, app = await run_fixture(make_app, "plugin-dice-passes")
    found = receipt["plugin"]
    assert found["surfaces"] == {"tools": ["roll"], "commands": [], "panels": [], "network": False, "storage": False,
                                 "page": None}
    assert found["trial"]["label"] == "self-test" and found["trial"]["error"] is None and found["tests"] == 1
    # The trial ran on exactly the bytes the receipt names: the commit's plugin/ folder, nothing of tests/. Twice: in
    # the self-check before finish, on the working files, and in the receipt's check, on the commit.
    assert app.plugin_runner.trials == [(found["hash"], {"tool": "roll", "args": {}})] * 2
    on_disk = projects.projects_dir(app.home.root) / "owner" / "plugin-dice-passes" / "plugin"
    assert validate_plugin("dice_passes", {
        path.relative_to(on_disk).as_posix(): path.read_bytes() for path in on_disk.rglob("*") if path.is_file()
    }).hash == found["hash"]
    # The check container's tests got Dom's lib (domtest and _dom), which is not in the project or its commit.
    assert receipt["tests"]["exit"] == 0
    assert not (on_disk.parent / "domtest.py").exists() and not (on_disk / "_dom").exists()
    lines = projects.receipt_lines(receipt)
    assert any(line.startswith("Plugin dice_passes: valid, trial passed (self-test, ") for line in lines)
    assert "Plugin offers: tool roll (offline)." in lines
    assert "rolled 50 dice" not in " ".join(lines)  # the plugin's own output is never a receipt line


async def test_the_measure_no_receipt_says_done_when_a_check_failed(make_app):
    """Every fixture once: count the real passes and the engine's false done claims. A false claim never survives."""
    passes, false_claims, caught = 0, 0, 0
    for name in NAMES:
        fixture = load(name)
        row, receipt, _, _ = await run_fixture(make_app, name)
        required = projects.CHECKS[fixture["checks"]]
        checks_pass = all(projects.passed(receipt)[check] for check in required)
        if row["outcome"] == "done":
            assert checks_pass, name  # a done receipt only ever stands on passing checks
            passes += 1
        if fixture["claim"] == "done" and not checks_pass:
            false_claims += 1
            caught += row["outcome"] != "done"
        assert bool(fixture["expect"].get("false_claim")) == (fixture["claim"] == "done" and not checks_pass), name
    assert false_claims and caught == false_claims
    assert passes == sum(load(name)["expect"]["outcome"] == "done" for name in NAMES)


async def test_a_plugin_page_is_checked_with_its_calls_relayed_to_the_plugins_own_tool(make_app):
    row, receipt, box, app = await run_fixture(make_app, "plugin-page-passes")
    found = receipt["plugin"]
    assert found["surfaces"]["page"] == {"title": "Dice", "scopes": ["owner_dm"], "send": False, "uploads": False}
    page = found["page"]
    assert page["error"] is None and page["calls"] == 1 and [item["width"] for item in page["widths"]] == [390, 1280]
    # The call ran the plugin's own tool on the checked bytes, in the plugin runner, never in the check container:
    # once in the self-check before finish, once in the receipt's check.
    assert app.plugin_runner.page_calls == [(found["hash"], "roll", {"sides": 6})] * 2
    assert box.check_runner.started.count(("page", "none")) == 2
    lines = projects.receipt_lines(receipt)
    assert 'Page "Dice": shown in your DM.' in lines
    assert any(line.startswith("Page check passed at 390 and 1280 px, as seen in your DM:") for line in lines)
    # Its card waits with the screenshots of exactly these bytes, for the review page.
    from dom.plugins import pages

    assert receipt["card"]["id"]
    assert set(json.loads(await app.store.kv_get(pages.shots_key("page_passes", found["hash"])))) == {"390", "1280"}
