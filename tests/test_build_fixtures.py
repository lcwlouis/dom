"""The phase 2 measure (coding-agency design §8): small fixture briefs with scripted checks, run through the real desktop
worker and build harness against a fake engine. Receipts must never say done when a check failed, whatever the engine
claimed. The sandbox here runs the build helper on this machine (Python and git), on a folder standing in for /projects.
"""

import asyncio
import json
import shutil
import socket
import subprocess
import sys
import tomllib
from contextlib import nullcontext
from pathlib import Path

import pytest

from dom import projects
from dom.desktop.worker import DesktopWorker
from test_desktop_worker import Model, adopt, call, task_row
from tghelpers import OWNER

FIXTURES = Path(__file__).parent / "fixtures" / "builds"
PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 32
INVALID = {"content": "invalid"}  # the report's own model call: it falls back to the plain report

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="the build helper needs git")


class LocalBox:
    """A desktop sandbox whose shell and Python run here, with the projects folder at `projects_mount`."""

    projects_mounted = True
    workspace_mounted = False

    def __init__(self, mount: Path):
        self.projects_mount = str(mount)
        self.visited: list[str] = []
        self.uploaded: dict[str, bytes] = {}
        self.url = None
        self.stops = 0

    async def stop(self):
        self.stops += 1  # a build whose leftover processes could not be proven gone stops the container

    def status(self):
        return "ready"

    async def ensure_running(self):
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


async def run_fixture(make_app, name: str) -> tuple[dict, dict, LocalBox, object]:
    """Run one fixture brief end to end; return its task row, its receipt, the sandbox and the app."""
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
    return row, json.loads(row["receipt_json"]), box, app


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
    assert receipt["outcome"] == row["outcome"]
    # The owner hears the receipt in code's words, and the screenshot of a running app comes with it.
    sent = str(app.bot.calls)
    assert "Built: " in sent and "Looks right: not checked by code." in sent
    if summary["runs"] == "yes":
        assert box.uploaded and any(name.endswith(".png") for name in box.uploaded)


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
