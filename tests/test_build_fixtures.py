"""The phase 2 measure (coding-agency design §8): small fixture briefs with scripted checks, run through the real desktop
worker and build harness against a fake engine. Receipts must never say done when a check failed, whatever the engine
claimed. The sandbox here runs the build helper on this machine (Python and git), on a folder standing in for /projects,
and the check containers are processes here running the real check helper with the same requests.
"""

import asyncio
import json
import os
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import tomllib
from contextlib import nullcontext
from pathlib import Path

import pytest

from dom import projects
from dom.desktop import checks
from dom.desktop.client import SandboxError
from dom.desktop.worker import DesktopWorker
from test_desktop_worker import Model, adopt, call, task_row
from tghelpers import OWNER

FIXTURES = Path(__file__).parent / "fixtures" / "builds"
PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 32
INVALID = {"content": "invalid"}  # the report's own model call: it falls back to the plain report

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

    async def start(self, action, request, *, user, limit, src=None, stdin=None, network="none"):
        work = self.root / secrets.token_hex(4)
        request = {**request, "work": str(work), **({"src": str(src)} if src is not None else {})}
        if action == "probe":
            request["browser"] = str(self.browser)
        self.started.append((action, network))
        self.limits[action] = limit
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-I", "-c", checks.HELPER, json.dumps(request),
            stdin=asyncio.subprocess.DEVNULL if stdin is None else stdin, stdout=asyncio.subprocess.PIPE,
            limit=checks.STREAM_LIMIT, start_new_session=True,
        )
        return checks.Handle(process, f"local-{work.name}")

    async def stop(self, handle):
        try:
            os.killpg(handle.process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        await handle.process.wait()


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

    async def browser_tabs(self):
        return [{"url": self.url or "about:blank", "is_active": True}]

    async def screenshot(self):
        return PNG

    async def markdown(self):
        return {"markdown": "Hello, tides."}


def free_port() -> int:
    for port in range(4200, 5800):
        with socket.socket() as probe:
            try:
                probe.bind(("127.0.0.1", port))
            except OSError:
                continue
            return port
    raise RuntimeError("no free port")


def load(name: str) -> dict:
    return tomllib.loads((FIXTURES / f"{name}.toml").read_text())


def fill(value, root: str, port: int):
    if isinstance(value, str):
        return value.replace("{root}", root).replace("{port}", str(port))
    if isinstance(value, dict):
        return {key: fill(item, root, port) for key, item in value.items()}
    return value


async def run_fixture(make_app, name: str, setup=None) -> tuple[dict, dict | None, LocalBox, object]:
    """Run one fixture brief end to end; return its task row, its receipt (None when the build never started), the
    sandbox and the app. `setup` gets the sandbox before the task starts."""
    fixture = load(name)
    app = make_app()
    builds = app.config.desktop.builds.model_copy(update={"serve_seconds": 5, "test_seconds": 30})
    app.config = app.config.model_copy(update={
        "desktop_mode": "local", "desktop": app.config.desktop.model_copy(update={"builds": builds}),
    })
    port = free_port()
    spec = projects.build_spec({
        "project": name, "why": "A fixture.", "test_command": fixture.get("test", ""),
        "run_command": fixture.get("run", ""), "port": port if fixture.get("run") else None, "checks": fixture["checks"],
    })
    projects.prepare(app.home.root, spec)  # the project as it was before the build: its manifest and files
    folder = projects.projects_dir(app.home.root) / "owner" / name
    for path, content in fixture["files"].items():
        (folder / path).write_text(content)
    box = LocalBox(projects.stage(app.home.root, "default"))  # what the container sees at /projects: its staging folder
    if setup is not None:
        setup(box)
    root = projects.container_path("owner", name, box.projects_mount)
    steps = [call(step["tool"], **fill(step["args"], root, port)) for step in fixture.get("steps", [])]
    app.sandbox = box
    app.client = Model(*steps, call("finish", result="Here is what I did.", outcome=fixture["claim"]), INVALID)
    worker = adopt(app, DesktopWorker(app, box))
    try:
        task_id = await app.desktop_worker.enqueue(OWNER, fixture["brief"], build={**spec, "create": None})
        await asyncio.wait_for(asyncio.shield(worker._job), 120)
        row = await task_row(app, task_id)
    finally:
        await asyncio.to_thread(subprocess.run, ["pkill", "-f", f"http.server {port}"], capture_output=True)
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
