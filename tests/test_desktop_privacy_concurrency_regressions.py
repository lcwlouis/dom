"""Focused offline regression tests for desktop privacy & concurrency fixes:
B012, B013, B015, B017, E001, E003, B055, B058.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import subprocess
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from dom import projects
from dom.config import DesktopConfig, DesktopHost
from dom.desktop import build as building, build_helper, check_helper, subscription
from dom.desktop.client import SandboxClient, SandboxError
from dom.desktop.fleet import DesktopFleet
from dom.desktop.sandbox import container_name
from dom.desktop.worker import DesktopWorker, Run, clear_staging, sweep_sandboxes
from dom.web.desktop import resume_handoff
from test_credentials_and_permissions import FakeVncSocket
from test_desktop_worker import Sandbox, call, wait_task, worker_for
from tghelpers import OWNER

ROOT = Path(__file__).resolve().parent.parent
INVALID = "not a tool call"


# ---- B012: build_helper.edit preserves CRLF line endings -------------------------------------------------------------


def test_b012_edit_file_preserves_crlf_line_endings(tmp_path):
    # Single-line edit on CRLF file must keep CRLF on all untouched lines.
    f1 = tmp_path / "win.txt"
    f1.write_bytes(b"a\r\nb\r\n")
    res = build_helper.edit({"root": str(tmp_path), "path": "win.txt", "old": "a", "new": "c"})
    assert "error" not in res
    assert f1.read_bytes() == b"c\r\nb\r\n"

    # Multi-line edit with LF old/new matches CRLF file and preserves CRLF.
    f2 = tmp_path / "multi.txt"
    f2.write_bytes(b"a\r\nb\r\nc\r\n")
    res2 = build_helper.edit({"root": str(tmp_path), "path": "multi.txt", "old": "a\nb", "new": "x\ny"})
    assert "error" not in res2
    assert f2.read_bytes() == b"x\r\ny\r\nc\r\n"

    # Inserting a newline into a pure-CRLF file keeps CRLF endings.
    f3 = tmp_path / "insert.txt"
    f3.write_bytes(b"a\r\nb\r\n")
    res3 = build_helper.edit({"root": str(tmp_path), "path": "insert.txt", "old": "a", "new": "p\nq"})
    assert "error" not in res3
    assert f3.read_bytes() == b"p\r\nq\r\nb\r\n"

    # Mixed CRLF/LF file keeps every untouched ending intact.
    f4 = tmp_path / "mixed.txt"
    f4.write_bytes(b"a\r\nb\nc\r\n")
    res4 = build_helper.edit({"root": str(tmp_path), "path": "mixed.txt", "old": "a", "new": "z"})
    assert "error" not in res4
    assert f4.read_bytes() == b"z\r\nb\nc\r\n"


# ---- B013: check_helper.changes handles non-ASCII filenames without quoting ------------------------------------------


def test_b013_check_helper_changes_handles_non_ascii_filenames_for_secret_scan(tmp_path):
    projects.ensure_projects(tmp_path)
    repo = projects.projects_dir(tmp_path) / "owner" / "demo"
    repo.mkdir(parents=True)

    def git(*args):
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)

    git("init", "-q", "-b", "main")
    git("config", "user.email", "test@example.invalid")
    git("config", "user.name", "Tester")
    (repo / "init.py").write_text("x = 1\n", encoding="utf-8")
    git("add", "-A")
    git("commit", "-qm", "base")
    base = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()

    secret_line = 'TOKEN = "sk-live-secret-999"\n'
    paths = {"plain.py", "clé.py", "秘密.py", "tab\tand\nnewline.py"}
    for path in sorted(paths):
        (repo / path).write_text(secret_line, encoding="utf-8")
    git("add", "-A")
    git("commit", "-qm", "add files")
    head = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()

    work = tmp_path / "work"
    work.mkdir()
    check_helper.make_home(str(work))
    subprocess.run(["git", "init", "-q", "--bare", str(work / "git")], check=True, capture_output=True)
    env = check_helper.git_env(str(work), str(repo / ".git" / "objects"))

    diff, changed, _ = check_helper.changes(env, base, head)
    assert diff == {"files": 4, "insertions": 4, "deletions": 0}
    assert {path for _, path in changed} == paths

    written = [path for status, path in changed if status != "D"]
    hits = projects.scan_secrets(tmp_path, ("owner", "demo"), written, lambda text: "sk-live-secret-999" in text)
    assert set(hits) == paths


# ---- B015: permissions.ask preserves dashboard decision committed during failed card send ----------------------------


async def test_b015_ask_returns_committed_dashboard_decision_when_send_card_fails(make_app, monkeypatch):
    app = make_app()
    perms = app.desktop_permissions

    # Case 1: Owner approves on dashboard while _send_card is in flight, and _send_card then fails.
    req = await perms.open_request(action="visit_site", site="docs.example.org", detail="Open docs")

    async def approve_then_fail(*args, **kwargs):
        ok, _ = await perms.decide(req.id, "once", via="dashboard")
        assert ok
        return False

    monkeypatch.setattr(perms, "_send_card", approve_then_fail)
    result = await perms.ask(req, "visit_site", "docs.example.org", "Open docs", "default", (), 30.0, False)
    assert result == "allowed_once"
    row = await app.store.get_desktop_permission_request(req.id)
    assert row is not None and row["status"] == "allowed_once"

    # Case 2: Owner rejects on dashboard while _send_card fails -> returns "rejected".
    req2 = await perms.open_request(action="visit_site", site="docs.example.org", detail="Open docs 2")

    async def reject_then_fail(*args, **kwargs):
        ok, _ = await perms.decide(req2.id, "reject", via="dashboard")
        assert ok
        return False

    monkeypatch.setattr(perms, "_send_card", reject_then_fail)
    result2 = await perms.ask(req2, "visit_site", "docs.example.org", "Open docs 2", "default", (), 30.0, False)
    assert result2 == "rejected"

    # Case 3: No decision committed and _send_card fails -> expires cleanly.
    req3 = await perms.open_request(action="visit_site", site="docs.example.org", detail="Open docs 3")

    async def plain_fail(*args, **kwargs):
        return False

    monkeypatch.setattr(perms, "_send_card", plain_fail)
    result3 = await perms.ask(req3, "visit_site", "docs.example.org", "Open docs 3", "default", (), 30.0, False)
    assert result3 == "expired"
    row3 = await app.store.get_desktop_permission_request(req3.id)
    assert row3 is not None and row3["status"] == "expired"


# ---- B017: password focus-theft clearing honesty (both on failure and when keystrokes are unverified) ----------------


async def test_b017_focus_theft_clear_failure_logs_and_reports_honestly(make_app, monkeypatch, caplog):
    app = make_app()
    secret_pw = "CANARY_B017_FAIL_PW_991"
    meta = await app.desktop_permissions.save_login(site="app.example.org", username="", password=secret_pw)
    await app.desktop_permissions.set_site_rule("app.example.org", "fill_login", "allow")

    vnc_calls = 0

    async def fake_vnc_type(client, text, *, clear=True, submit=False, timeout=10.0):
        nonlocal vnc_calls
        vnc_calls += 1
        if vnc_calls > 1:  # typing succeeded, clearing fails!
            raise SandboxError("VNC disconnected during clear")

    monkeypatch.setattr("dom.desktop.worker.vnc_type_text", fake_vnc_type)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/browser/tabs":
            return httpx.Response(200, json={"success": True, "data": [{"url": "https://app.example.org/login", "is_active": True}]})
        if request.url.path == "/v1/browser/page/evaluate":
            expr = json.loads(request.content)["expression"]
            if "sameTarget" in expr:
                return httpx.Response(200, json={
                    "success": True,
                    "data": {"href": "https://app.example.org/login", "hasFocus": True, "topLevel": True, "sameTarget": False},
                })
            if "formAction" in expr:
                return httpx.Response(200, json={
                    "success": True,
                    "data": {"href": "https://app.example.org/login", "hasFocus": True, "topLevel": True, "fieldOk": True, "formAction": None},
                })
            return httpx.Response(200, json={"success": True, "data": True})
        return httpx.Response(200, json={"success": True, "data": {"exit_code": 0}})

    with caplog.at_level(logging.WARNING, logger="dom.desktop.worker"):
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            client = SandboxClient("http://127.0.0.1:18080", "k", http)

            class Sbx(Sandbox):
                async def ensure_running(self):
                    return client

            worker = await worker_for(
                app,
                call("fill_saved_login", login_id=meta["id"]),
                call("finish", result="aborted"),
                {"content": '{"bubbles":[{"text":"stopped"}]}'},
            )
            worker.sandbox = Sbx()
            await worker.enqueue(OWNER, "Login")
            await wait_task(worker)

    # Alert to owner must NOT claim input was cleared, must warn it may still be on the page, and never leak secret.
    dm_texts = " ".join(str(c) for c in app.bot.of("send", OWNER))
    assert "Typed input was cleared" not in dm_texts
    assert "may still be on the page" in dm_texts.lower()
    assert "failed" in dm_texts.lower()
    assert secret_pw not in dm_texts

    # Tool result to model must also NOT claim input was cleared.
    tool_msgs = [
        m["content"]
        for messages, _, _ in app.client.requests
        for m in messages
        if m.get("role") == "tool"
    ]
    joined_tools = " ".join(tool_msgs)
    assert "cleared input" not in joined_tools.lower()
    assert "may still be on the page" in joined_tools.lower()
    assert secret_pw not in joined_tools

    # Warning must be logged on clearing failure.
    assert "could not send clearing keystrokes to the focused field" in caplog.text


async def test_b017_focus_theft_unverified_keystrokes_never_claim_verified_clear(make_app, monkeypatch):
    """Even when VNC clear keystrokes succeed without SandboxError, VNC is unverified: alert & tool reply must stay honest."""
    app = make_app()
    secret_pw = "CANARY_B017_UNVERIFIED_772"
    meta = await app.desktop_permissions.save_login(site="app.example.org", username="", password=secret_pw)
    await app.desktop_permissions.set_site_rule("app.example.org", "fill_login", "allow")

    vnc_sessions: list[FakeVncSocket] = []

    @asynccontextmanager
    async def mock_vnc_connect(url, **kwargs):
        s = FakeVncSocket()
        vnc_sessions.append(s)
        yield s

    monkeypatch.setattr("dom.desktop.vnc_type.connect_vnc", mock_vnc_connect)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/browser/tabs":
            return httpx.Response(200, json={"success": True, "data": [{"url": "https://app.example.org/login", "is_active": True}]})
        if request.url.path == "/v1/browser/page/evaluate":
            expr = json.loads(request.content)["expression"]
            if "sameTarget" in expr:
                return httpx.Response(200, json={
                    "success": True,
                    "data": {"href": "https://app.example.org/login", "hasFocus": True, "topLevel": True, "sameTarget": False},
                })
            if "formAction" in expr:
                return httpx.Response(200, json={
                    "success": True,
                    "data": {"href": "https://app.example.org/login", "hasFocus": True, "topLevel": True, "fieldOk": True, "formAction": None},
                })
            return httpx.Response(200, json={"success": True, "data": True})
        return httpx.Response(200, json={"success": True, "data": {"exit_code": 0}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = SandboxClient("http://127.0.0.1:18080", "k", http)

        class Sbx(Sandbox):
            async def ensure_running(self):
                return client

        worker = await worker_for(
            app,
            call("fill_saved_login", login_id=meta["id"]),
            call("finish", result="aborted"),
            {"content": '{"bubbles":[{"text":"stopped"}]}'},
        )
        worker.sandbox = Sbx()
        await worker.enqueue(OWNER, "Login")
        await wait_task(worker)

    dm_texts = " ".join(str(c) for c in app.bot.of("send", OWNER))
    assert "Typed input was cleared" not in dm_texts
    assert "may still be on the page" in dm_texts.lower()
    assert "verify" in dm_texts.lower() or "unverified" in dm_texts.lower()
    assert secret_pw not in dm_texts

    tool_msgs = " ".join(
        m["content"]
        for messages, _, _ in app.client.requests
        for m in messages
        if m.get("role") == "tool"
    )
    assert "cleared input" not in tool_msgs.lower()
    assert "may still be on the page" in tool_msgs.lower()
    assert secret_pw not in tool_msgs


async def test_b017_clear_login_field_returns_false_on_partial_sandbox_failure(monkeypatch, caplog):
    # First VNC clear succeeds, second step (focus_stamped_login_target) raises SandboxError -> False + warning.
    calls = []

    async def ok_vnc(client, text, *, clear=True, submit=False, timeout=10.0):
        calls.append("vnc")

    monkeypatch.setattr("dom.desktop.worker.vnc_type_text", ok_vnc)

    class FailingRefocus:
        async def focus_stamped_login_target(self):
            raise SandboxError("evaluate timed out")

    with caplog.at_level(logging.WARNING, logger="dom.desktop.worker"):
        ok = await DesktopWorker._clear_login_field(FailingRefocus())
    assert ok is False
    assert calls == ["vnc"]
    assert any(r.levelno >= logging.WARNING for r in caplog.records)


# ---- E001: _close_page reports navigation failures honestly ----------------------------------------------------------


async def test_e001_close_page_failure_logged_and_reflected_in_refusals(make_app, caplog):
    app = make_app()
    worker = await worker_for(app, INVALID)
    await app.desktop_permissions.set_site_rule("blocked.example.net", "visit_site", "never")

    class StuckBrowser:
        def __init__(self, url: str):
            self.url = url

        async def navigate(self, url: str):
            raise SandboxError("navigation timed out")

        async def current_url(self):
            return self.url

        async def click(self, selector_or_index):
            return {"ok": True}

    with caplog.at_level(logging.WARNING, logger="dom.desktop.worker"):
        # Direct helper check
        assert await DesktopWorker._close_page(StuckBrowser("https://blocked.example.net")) is False
        assert any(r.levelno >= logging.WARNING for r in caplog.records)

        # Caller 1: _landing_refusal on Never site
        run = Run(1, OWNER, "t", "p", "b", frozenset(), 5, 1e12, step=None, tool=None)
        msg_never = await worker._landing_refusal(run, StuckBrowser("https://blocked.example.net/"), "click")
        assert msg_never is not None
        assert "so the page was closed" not in msg_never
        assert "could not close" in msg_never.lower() or "may still be open" in msg_never.lower()

        # Caller 2: _landing_refusal on guest unreadable host
        guest_run = Run(2, OWNER, "t", "p", "b", frozenset(), 5, 1e12, step=None, tool=None, guest=True)
        msg_guest = await worker._landing_refusal(guest_run, StuckBrowser(""), "click")
        assert msg_guest is not None
        assert "so it was closed" not in msg_guest
        assert "could not close" in msg_guest.lower() or "may still be open" in msg_guest.lower()

        # Caller 3: _landing_refusal on build wrong local port
        build = building.Build("owner", "demo", "build_test", projects.Manifest("demo", "y", "true", port=8000), "d1")
        build_run = Run(3, OWNER, "t", "p", "b", frozenset(), 5, 1e12, step=None, tool=None, build=build)
        msg_local = await worker._landing_refusal(build_run, StuckBrowser("http://127.0.0.1:9999/"), "click")
        assert msg_local is not None
        assert "The page was closed." not in msg_local
        assert "could not close" in msg_local.lower() or "may still be open" in msg_local.lower()

        # Caller 4: _own_build_tool off-build page
        msg_own = await worker._own_build_tool(
            build_run, StuckBrowser("https://outside.example.org/"), "click", {"selector_or_index": "#x"},
        )
        assert isinstance(msg_own, str)
        assert "The page was closed." not in msg_own
        assert "could not close" in msg_own.lower() or "may still be open" in msg_own.lower()


# ---- E003: _reap inspects verified & left and keeps unreaped projects out of home ------------------------------------


@pytest.mark.parametrize("case,payload", [
    ("unverified", {"stdout": '\n{"verified": false, "killed": [], "left": []}\n'}),
    ("surviving-pids", {"stdout": '\n{"verified": true, "killed": [10], "left": [42]}\n'}),
    ("helper-error", SandboxError("docker exec failed")),
])
async def test_e003_unverified_or_incomplete_reap_warns_and_keeps_project_out(make_app, caplog, case, payload):
    app = make_app()
    worker = await worker_for(app, INVALID)

    async def failing_stop():
        raise SandboxError("could not remove container")

    async def fake_exec_helper(code):
        if isinstance(payload, Exception):
            raise payload
        return payload

    worker.sandbox.stop = failing_stop
    worker.sandbox.exec_helper = fake_exec_helper

    name = f"proj-{case}"
    projects.prepare(app.home.root, projects.build_spec({"project": name, "why": "Test", "test_command": "true"}))
    projects.check_out(app.home.root, "default", "owner", name)
    snapshot = {"kind": "owner", "name": name, "checks": "build_test", "manifest": {}, "created": False}
    task_id = await app.store.enqueue_desktop_task(OWNER, "Build", "default", build=snapshot)
    build = building.Build("owner", name, "build_test", projects.Manifest(name, "y", "true"), "d1",
                           container="default", home=app.home.root)

    with caplog.at_level(logging.WARNING, logger="dom.desktop.worker"):
        await worker._return_build(worker.sandbox, task_id, build)

    # Only a returned project can have a final fingerprint or run the committed checks.
    assert any(r.levelno >= logging.WARNING for r in caplog.records), f"Expected warning for {case}"
    if case == "surviving-pids":
        assert any("42" in r.getMessage() for r in caplog.records)
    assert not (app.home.root / "projects" / "owner" / name).exists(), f"Project must stay out of home for {case}"
    quarantine_dir = projects.projects_dir(app.home.root) / projects.QUARANTINE
    assert quarantine_dir.is_dir() and any(name in p.name for p in quarantine_dir.iterdir())
    row = await app.store.get_desktop_task(OWNER, task_id)
    assert row is not None and row["build_end_json"] is None
    receipt, _ = await building.verify(None, build, "done", is_secret=lambda _: False)
    assert receipt["error"] == "desktop_cleanup" and receipt["outcome"] != "done"


async def test_e003_local_desktop_hold_survives_subscription_sweep(make_app, monkeypatch):
    app = make_app()
    worker = await worker_for(app, INVALID)
    name = "proj-held"
    projects.prepare(app.home.root, projects.build_spec({"project": name, "why": "Test", "test_command": "true"}))
    staged = projects.check_out(app.home.root, "default", "owner", name)
    snapshot = {"kind": "owner", "name": name, "checks": "build_test", "manifest": {}, "created": False}
    task_id = await app.store.enqueue_desktop_task(OWNER, "Build", "default", build=snapshot)
    build = building.Build("owner", name, "build_test", projects.Manifest(name, "y", "true"), "d1",
                           container="default", home=app.home.root)

    async def failing_stop():
        raise SandboxError("could not remove container")

    worker.sandbox.stop = failing_stop
    monkeypatch.setattr(projects, "quarantine", lambda *args: False)
    await worker._return_build(worker.sandbox, task_id, build)
    assert container_name("default") in projects.held(app.home.root, "default")

    projects.release(app.home.root, [], "dom-build-")
    await clear_staging(app, "default")
    assert staged.is_dir()
    assert not (app.home.root / "projects" / "owner" / name).exists()


async def test_e003_verified_clean_reap_checks_project_back_in(make_app):
    app = make_app()
    worker = await worker_for(app, INVALID)

    async def failing_stop():
        raise SandboxError("could not remove container")

    async def clean_exec_helper(code):
        return {"stdout": '\n{"verified": true, "killed": [10], "left": []}\n'}

    worker.sandbox.stop = failing_stop
    worker.sandbox.exec_helper = clean_exec_helper

    name = "proj-clean"
    projects.prepare(app.home.root, projects.build_spec({"project": name, "why": "Test", "test_command": "true"}))
    projects.check_out(app.home.root, "default", "owner", name)
    snapshot = {"kind": "owner", "name": name, "checks": "build_test", "manifest": {}, "created": False}
    task_id = await app.store.enqueue_desktop_task(OWNER, "Build", "default", build=snapshot)
    build = building.Build("owner", name, "build_test", projects.Manifest(name, "y", "true"), "d1",
                           container="default", home=app.home.root)

    await worker._return_build(worker.sandbox, task_id, build)
    assert (app.home.root / "projects" / "owner" / name).is_dir()
    row = await app.store.get_desktop_task(OWNER, task_id)
    assert row is not None and json.loads(row["build_end_json"])["tests"] == {}


# ---- B055: resume_handoff finds task lane beyond the 10 newest tasks -------------------------------------------------


async def test_b055_resume_handoff_resolves_lane_beyond_10_newest_tasks(make_app):
    app = make_app()
    app.config = app.config.model_copy(update={
        "desktop_mode": "local",
        "desktop": DesktopConfig(hosts=[
            DesktopHost(name="local", mode="local"),
        ]),
    })
    fleet = DesktopFleet(app, sandbox_factory=lambda host, name: Sandbox())
    app.desktop_worker = fleet
    work_lane = fleet.lane("work")
    default_lane = fleet.lane("default")

    # Enqueue an older task in the "work" container, then 12 newer tasks in "default".
    work_task_id = await app.store.enqueue_desktop_task(OWNER, "Old work task", "work")
    for i in range(12):
        tid = await app.store.enqueue_desktop_task(OWNER, f"Newer task {i}", "default")
        await app.store.update_desktop_task(tid, OWNER, ("queued",), "done")

    # Sanity check: default desktop_tasks(limit=10) does NOT contain work_task_id.
    recent_ids = [row["id"] for row in await app.store.desktop_tasks(OWNER)]
    assert work_task_id not in recent_ids

    await app.store.update_desktop_task(work_task_id, OWNER, ("queued",), "waiting_owner", steps=1)
    resumed = asyncio.Event()
    work_lane.worker._handoff = (work_task_id, 1, resumed)

    message, lane = await resume_handoff(app, work_task_id, steps=1)
    assert message == "Task resumed." and resumed.is_set()
    assert lane is work_lane and lane is not default_lane


# ---- B058: desktop-viewer.js status poll preserves in-flight Done and Phone mode state -------------------------------


@pytest.mark.parametrize("action", ["done", "phone"])
def test_b058_desktop_viewer_poll_preserves_inflight_buttons(action):
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required to exercise desktop-viewer.js")
    viewer_path = ROOT / "dom" / "web" / "static" / "desktop-viewer.js"
    harness = r"""
const fs = require("fs");
const [path, action] = process.argv.slice(1);
const source = fs.readFileSync(path, "utf8")
  .replace(/^import\s+RFB\s+from\s+["'][^"']+["'];\s*$/m, "")
  .replace(/^import\s+\{\s*initLogging\s*\}\s+from\s+["'][^"']+["'];\s*$/m, "");

function makeEl(id) {
  const attrs = {};
  const listeners = {};
  return {
    id,
    hidden: false,
    disabled: false,
    checked: false,
    value: "",
    textContent: id === "done-btn" ? "Done" : "",
    dataset: {},
    clientWidth: 1000,
    clientHeight: 800,
    style: { setProperty() {} },
    setAttribute(k, v) { attrs[k] = String(v); },
    getAttribute(k) { return k in attrs ? attrs[k] : null; },
    addEventListener(type, fn) { (listeners[type] ||= []).push(fn); },
    click() {
      const fns = listeners.click || [];
      return Promise.all(fns.map((fn) => fn({ preventDefault() {} })));
    },
    replaceChildren() {},
    focus() {},
    scrollIntoView() {},
    querySelectorAll() { return []; },
    closest() { return null; },
  };
}

const elements = new Map();
const getEl = (id) => {
  if (!elements.has(id)) elements.set(id, makeEl(id));
  return elements.get(id);
};

const intervals = [];
global.setInterval = (fn, ms) => { intervals.push({ fn, ms }); return intervals.length; };
global.clearInterval = () => {};
global.setTimeout = (fn) => 1;
global.clearTimeout = () => {};

global.window = {
  location: { protocol: "http:", host: "127.0.0.1:8080", search: "" },
  self: null,
  top: null,
  innerHeight: 800,
  visualViewport: null,
  addEventListener() {},
};
global.window.self = global.window;
global.window.top = global.window;

global.document = {
  body: makeEl("body"),
  documentElement: { style: { setProperty() {} }, requestFullscreen: null },
  fullscreenEnabled: false,
  visibilityState: "visible",
  getElementById: getEl,
  addEventListener() {},
};

class RFB {
  constructor() { this.scaleViewport = false; this.resizeSession = false; this.clipViewport = false; }
  addEventListener() {}
  clipboardPasteFrom() {}
  disconnect() {}
}
function initLogging() {}

function deferred() {
  let resolve, reject;
  const promise = new Promise((res, rej) => { resolve = res; reject = rej; });
  return { promise, resolve, reject };
}

const calls = [];
let statusPayload = {
  live_host: "example.org",
  phone_mode: false,
  can_resize: true,
  handoff: { task_id: "d1", steps: 2, reason: "Log in", remaining_seconds: 120 },
};
let pendingDone = null;
let pendingScreen = null;

global.fetch = (url, opts = {}) => {
  calls.push({ url, method: opts.method || "GET", body: opts.body });
  if (url.startsWith("/desktop/viewer/status")) {
    return Promise.resolve({ ok: true, json: () => Promise.resolve(statusPayload) });
  }
  if (url === "/desktop/viewer/done") {
    pendingDone = deferred();
    return pendingDone.promise;
  }
  if (url.startsWith("/desktop/viewer/screen")) {
    pendingScreen = deferred();
    return pendingScreen.promise;
  }
  return Promise.resolve({ ok: true, json: () => Promise.resolve({}) });
};

const run = new Function("RFB", "initLogging", source);
run(RFB, initLogging);

async function main() {
  const assert = (cond, msg) => { if (!cond) { console.error("FAIL:", msg); process.exit(1); } };
  // Wait for initial boot pollStatus() to settle.
  await new Promise((r) => setImmediate(r));
  await new Promise((r) => setImmediate(r));

  const doneBtn = getEl("done-btn");
  const phoneModeBtn = getEl("phone-mode-btn");
  const pollTick = intervals.find((x) => x.ms === 4000).fn;

  assert(!doneBtn.hidden && !doneBtn.disabled && doneBtn.textContent === "Done", "initial doneBtn ready");
  assert(!phoneModeBtn.disabled && phoneModeBtn.getAttribute("aria-pressed") === "false", "initial phoneModeBtn ready");

  if (action === "done") {
    // 1. Click Done, keep POST in flight, run 4s poll tick.
    const doneClick = doneBtn.click();
    await new Promise((r) => setImmediate(r));
    assert(doneBtn.disabled === true && doneBtn.textContent === "Resuming…", "doneBtn disabled while POST in flight");

    await pollTick();
    assert(doneBtn.disabled === true, "pollStatus must NOT re-enable doneBtn while Done POST is in flight");
    assert(doneBtn.textContent === "Resuming…", "pollStatus must NOT reset doneBtn label while Done POST is in flight");

    // Duplicate click while in flight must not send a second POST.
    const doneBefore = calls.filter((c) => c.url === "/desktop/viewer/done").length;
    await doneBtn.click();
    const doneAfter = calls.filter((c) => c.url === "/desktop/viewer/done").length;
    assert(doneBefore === 1 && doneAfter === 1, "must not send duplicate Done POST while in flight");

    // Finish Done POST with error -> must re-enable and restore "Done".
    pendingDone.resolve({ ok: false, json: () => Promise.resolve({ detail: "boom" }) });
    await doneClick;
    assert(doneBtn.disabled === false && doneBtn.textContent === "Done", "doneBtn restored after failed POST");

    // Click Done again, succeed, and status clears handoff.
    const doneClick2 = doneBtn.click();
    await new Promise((r) => setImmediate(r));
    statusPayload = { ...statusPayload, handoff: null };
    pendingDone.resolve({ ok: true, json: () => Promise.resolve({ message: "Task resumed." }) });
    await doneClick2;
    assert(doneBtn.hidden === true, "doneBtn hidden after successful resume and poll");
  } else {
    // Click Phone mode, keep POST in flight, run 4s poll tick.
    const phoneClick = phoneModeBtn.click();
    await new Promise((r) => setImmediate(r));
    assert(phoneModeBtn.disabled === true, "phoneModeBtn disabled while resize POST in flight");

    await pollTick();
    assert(phoneModeBtn.disabled === true, "pollStatus must NOT re-enable phoneModeBtn while resize POST is in flight");

    // Duplicate click while in flight must not send a second POST.
    const screenBefore = calls.filter((c) => c.url.startsWith("/desktop/viewer/screen")).length;
    await phoneModeBtn.click();
    const screenAfter = calls.filter((c) => c.url.startsWith("/desktop/viewer/screen")).length;
    assert(screenBefore === 1 && screenAfter === 1, "must not send duplicate screen resize POST while in flight");

    // Finish Phone mode POST -> follow-up poll re-enables with updated phone_mode.
    statusPayload = { ...statusPayload, phone_mode: true, can_resize: true };
    pendingScreen.resolve({ ok: true, json: () => Promise.resolve({ phone_mode: true, resolution: "800x600" }) });
    await phoneClick;
    await new Promise((r) => setImmediate(r));
    await new Promise((r) => setImmediate(r));
    assert(phoneModeBtn.disabled === false, "phoneModeBtn re-enabled after resize POST finishes");
    assert(phoneModeBtn.getAttribute("aria-pressed") === "true", "phoneModeBtn reflects new phone_mode");
  }

  console.log("PASS");
}

main().catch((err) => { console.error(err); process.exit(1); });
"""
    done = subprocess.run([node, "-e", harness, str(viewer_path), action], capture_output=True, text=True, timeout=15)
    assert done.returncode == 0, f"desktop-viewer.js harness failed:\nstdout={done.stdout}\nstderr={done.stderr}"
    assert "PASS" in done.stdout


@pytest.mark.parametrize("failure", ["typing", "tab-check", "submit", "post-submit-check", "post-submit-clear"])
async def test_b017_failed_clear_warns_owner_and_model_outside_focus_loss(make_app, monkeypatch, failure):
    app = make_app()
    worker = await worker_for(app, INVALID)
    password = "CANARY_B017_OTHER_PATH"
    login = await app.desktop_permissions.save_login(site="app.example.org", username="", password=password)
    await app.desktop_permissions.set_site_rule("app.example.org", "fill_login", "allow")
    run = Run(1, OWNER, "t", "p", "b", frozenset(), 5, 1e12, step=None, tool=None)
    url = "https://app.example.org/login"
    field = {"href": url, "hasFocus": True, "topLevel": True, "fieldOk": True, "sameTarget": True}
    events = []
    write_event = app.store.record_owner_event

    async def record_event(text):
        await write_event(text)
        events.append(text)

    monkeypatch.setattr(app.store, "record_owner_event", record_event)

    class Browser:
        reads = 0

        async def current_url(self):
            self.reads += 1
            if failure == "tab-check" and self.reads == 3:
                return "https://elsewhere.example.org/"
            return url

        async def focus_login_field(self, *_):
            return True

        async def verify_login_field(self, *_, **__):
            return field

        async def check_login_target_after_typing(self):
            return field

        async def focus_stamped_login_target(self):
            return True

        async def password_field_has_value(self):
            if failure == "post-submit-check":
                raise SandboxError("could not check password field")
            return True

    async def send_keys(client, text, *, clear, submit):
        if failure == "typing" or (submit and failure == "submit") or (clear and not text):
            raise SandboxError("VNC disconnected")

    monkeypatch.setattr("dom.desktop.worker.vnc_type_text", send_keys)
    result = await worker._fill_saved_login(run, Browser(), {"login_id": login["id"]})

    dm = " ".join(str(call) for call in app.bot.of("send", OWNER))
    for message in (result, dm, " ".join(events)):
        assert "Typed input may still be on the page" in message
        assert password not in message
    if failure == "tab-check":
        assert "active browser tab is no longer" in result


async def stage_return_project(make_app):
    app = make_app()
    worker = await worker_for(app, INVALID)
    name = "held-project"
    spec = projects.build_spec({"project": name, "why": "Test", "test_command": "true"})
    projects.prepare(app.home.root, spec)
    staged = projects.check_out(app.home.root, "default", "owner", name)
    task_id = await app.store.enqueue_desktop_task(OWNER, "Build", "default", build=spec)
    await app.store.update_desktop_task(task_id, OWNER, ("queued",), "running")
    build = building.Build("owner", name, "build_test", projects.Manifest(name, "Test", "true"), "d1",
                           container="default", home=app.home.root)

    async def failed_stop():
        raise SandboxError("could not remove container")

    worker.sandbox.stop = failed_stop
    return app, worker, task_id, build, staged


async def test_e003_dual_container_failure_keeps_staging_held(make_app, monkeypatch):
    app, worker, task_id, build, staged = await stage_return_project(make_app)
    build.sandbox["removed"] = False
    monkeypatch.setattr(projects, "quarantine", lambda *args: False)
    await worker._return_build(worker.sandbox, task_id, build)

    agent = subscription.sandbox_name(app.home.root, build.ref)
    _, kept = projects.release(app.home.root, [agent], "dom-build-")
    assert set(kept) == {("default", agent), ("default", container_name("default"))}
    released, kept = projects.release(app.home.root, [], "dom-build-")
    assert released == []
    assert kept == [("default", container_name("default"))]
    await clear_staging(app, "default")
    assert staged.is_dir()


def write_reap_stat(process, state, threads, started):
    # Field 3 is the state, field 20 the thread count, and field 22 the kernel start time.
    fields = [state, *(["0"] * 16), threads, "0", started]
    (process / "stat").write_text(f"{process.name} (worker with ) in its name) " + " ".join(fields))


@pytest.mark.parametrize(
    "state, threads, started, inspection, baseline, verified",
    [
        pytest.param("Z", "1", "101", None, {}, True, id="sole-zombie"),
        pytest.param("Z", "2", "101", None, {"10": "101"}, False, id="unreadable-zombie-leader"),
        pytest.param("Z", "2", "101", False, {}, False, id="readable-zombie-leader"),
        pytest.param("S", "1", "202", None, {"10": "101"}, False, id="reused-live-pid"),
        pytest.param("Z", "bad", "101", None, {"10": "101"}, False, id="malformed-thread-count"),
        pytest.param("Z", "1", "bad", None, {}, False, id="malformed-start-time"),
    ],
)
def test_e003_reap_checks_the_current_process_after_kill(
    tmp_path, monkeypatch, state, threads, started, inspection, baseline, verified,
):
    proc = tmp_path / "proc"
    process = proc / "10"
    process.mkdir(parents=True)
    killed = []
    write_reap_stat(process, "S", "1", "101")

    def inspect(pid, mount, proc):
        return inspection if killed else True

    def kill(pid, signum):
        killed.append(pid)
        write_reap_stat(process, state, threads, started)

    monkeypatch.setattr(build_helper, "_touches", inspect)
    monkeypatch.setattr(build_helper.os, "kill", kill)
    result = build_helper.reap({"mount": "/projects", "proc": str(proc), "baseline": baseline})

    assert killed == [10]
    assert result["killed"] == [10] and result["left"] == []
    assert result["verified"] is verified
    assert set(result["unreadable"]) == (set() if verified else {"10"})


def test_e003_unreadable_process_requires_matching_baseline_identity(tmp_path, monkeypatch):
    proc = tmp_path / "proc"
    process = proc / "10"
    fds = process / "fd"
    fds.mkdir(parents=True)
    (process / "cwd").symlink_to("/tmp")
    listdir = os.listdir

    def inspect_fds(path):
        if path == str(fds):
            raise PermissionError("desktop user cannot inspect the descriptors")
        return listdir(path)

    monkeypatch.setattr(build_helper.os, "listdir", inspect_fds)
    write_reap_stat(process, "S", "1", "101")
    request = {"mount": "/projects", "proc": str(proc), "dry": True}

    assert build_helper.reap(request)["verified"] is False
    baseline = build_helper.reap({**request, "snapshot": True})["unreadable"]
    assert baseline == {"10": "101"}
    assert build_helper.reap({**request, "baseline": baseline})["verified"] is True
    write_reap_stat(process, "S", "1", "202")
    answer = build_helper.reap({**request, "baseline": baseline})
    assert answer["verified"] is False and answer["unreadable"] == {"10": "202"}


async def test_e003_restart_protects_staging_when_desktop_stop_fails(make_app, monkeypatch):
    app, worker, _, _, staged = await stage_return_project(make_app)

    async def sweep(*args):
        return SimpleNamespace(problem=None, names=[])

    monkeypatch.setattr("dom.desktop.worker.subscription.sweep", sweep)
    await worker.recover()
    await app.sandbox_sweep

    assert staged.is_dir()
    assert worker._held() is not None


async def test_e003_reports_legacy_marker_and_desktop_hold_at_startup(make_app, monkeypatch):
    app = make_app()
    worker = await worker_for(app, INVALID)
    legacy = projects.ensure_projects(app.home.root) / "held"
    legacy.mkdir(exist_ok=True)
    (legacy / "default").write_text(f"desktop failed\nsandbox: {container_name('default')}\n")

    async def sweep(*args):
        return SimpleNamespace(problem=None, names=[])

    monkeypatch.setattr("dom.desktop.worker.subscription.sweep", sweep)
    assert "projects/held/default" in worker._held()
    notice = await sweep_sandboxes(app)
    assert notice and "projects/held/default" in notice and container_name("default") in notice
