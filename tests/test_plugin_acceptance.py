"""The acceptance run (dom/desktop/acceptance.py, R2): the reference tally page passes, and each deliberately broken
control fails it although its own self-test passes. A run that cannot happen is unverified, never passed.

The browser half is the real check helper (`accept` in dom/desktop/check_helper.py) driving a real headless Chromium
on this machine, when there is one (DOM_TEST_CHROMIUM, or Playwright's headless shell); the plugin's calls go through
the real PluginRunner.page_call and its storage exchange, with the plugin started here instead of in Bubblewrap.
Everything is throwaway: temp folders and in-memory blobs, loopback only.
"""

import asyncio
import json
import os
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from dom import projects
from dom.desktop import acceptance, checks
from dom.plugins import built
from dom.plugins.manifest import validate_plugin
from dom.plugins.runner import PluginRunner, exchange

FIXTURES = Path(__file__).parent / "fixtures" / "acceptance"


def plugin_of(control: str = "tally"):
    """The reference plugin, with a control's files over it (missing_page has no page at all)."""
    files = {str(path.relative_to(FIXTURES / "tally")): path.read_bytes()
             for path in (FIXTURES / "tally").rglob("*") if path.is_file()}
    if control == "missing_page":
        files = {name: data for name, data in files.items() if not name.startswith("page/")}
    if control != "tally":
        for path in (FIXTURES / control).rglob("*"):
            if path.is_file():
                files[str(path.relative_to(FIXTURES / control))] = path.read_bytes()
    return validate_plugin("group_tally", files)


class LocalPlugins(PluginRunner):
    """PluginRunner with the plugin started here instead of in Bubblewrap (which needs Linux): its page_call, request
    and storage exchange are the real ones."""

    kind = "local"

    def __init__(self):
        super().__init__(home=Path(tempfile.mkdtemp(prefix="dom-plugin-home-")))

    def self_test(self) -> bool:
        return True

    def _execute_locked(self, snapshot, request, network, *, structured=False, save_storage=None):
        with tempfile.TemporaryDirectory(prefix="dom-plugin-") as directory:
            folder = Path(directory)
            for relative, content in {**snapshot.files, "_dom/__init__.py": built.lib()["_dom/__init__.py"].encode()}.items():
                (folder / relative).parent.mkdir(parents=True, exist_ok=True)
                (folder / relative).write_bytes(content)
            boot = (f"import runpy, sys; sys.path.append({str(folder)!r}); "
                    f"runpy.run_path({str(folder / 'main.py')!r}, run_name='__main__')")
            process = subprocess.Popen([sys.executable, "-I", "-S", "-c", boot], cwd=folder, stdin=subprocess.PIPE,
                                       stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True)
            options = {"save_storage": save_storage} if save_storage is not None else {}
            return exchange(process, request, snapshot.manifest.timeout_seconds, structured=structured, **options)


def chromium() -> str | None:
    """A headless Chromium on this machine, or None."""
    if found := os.environ.get("DOM_TEST_CHROMIUM"):
        return found if Path(found).is_file() else None
    for cache in (Path.home() / "Library/Caches/ms-playwright", Path.home() / ".cache/ms-playwright"):
        for path in sorted(cache.glob("chromium_headless_shell-*/chrome-headless-shell-*/chrome-headless-shell"),
                           reverse=True):
            return str(path)
    return shutil.which("chromium") or shutil.which("chromium-browser")


BROWSER = chromium()
needs_browser = pytest.mark.skipif(BROWSER is None, reason="no headless Chromium on this machine")


class LocalChecks:
    """The check container, run here: the real check helper, each run in a process group of its own."""

    def __init__(self, browser: str | None):
        self.browser = browser
        self.root = Path(tempfile.mkdtemp(prefix="dom-accept-"))
        self.started: list[str] = []

    async def start(self, action, request, *, user, limit, src=None, stdin=None, network="none"):
        self.started.append(action)
        request = {**request, "work": str(self.root / secrets.token_hex(4)), "browser": self.browser}
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-I", "-c", checks.HELPER, json.dumps(request), stdin=stdin,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, limit=checks.STREAM_LIMIT,
            start_new_session=True,
        )
        return checks.Handle(process, "local")

    async def stop(self, handle):
        try:
            os.killpg(handle.process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        await handle.process.wait()
        shutil.rmtree(self.root, ignore_errors=True)


def accept(plugin, *, plugins=None, browser=BROWSER, **options):
    return asyncio.run(acceptance.run(LocalChecks(browser), plugin, (os.getuid(), os.getgid()),
                                      plugins if plugins is not None else LocalPlugins(), **options))


def test_every_control_passes_its_own_trial():
    """The builder's own checks are green for every control: the loader takes it and its self-test passes."""
    runner = LocalPlugins()
    for control in ("tally", "missing_page", "inert", "lost_write", "per_viewer", "absolute", "no_dedupe"):
        found: dict = {"error": None}
        built.trial(runner, plugin_of(control), found)
        assert found["error"] is None, (control, found)


@needs_browser
def test_the_reference_tally_passes():
    found = accept(plugin_of())
    assert found["result"] == acceptance.PASSED, found
    assert acceptance.passes(found)


@needs_browser
@pytest.mark.parametrize(("control", "reason"), [
    ("inert", "inert"),
    ("lost_write", "lost_write"),
    ("per_viewer", "not_shared"),
    ("absolute", "lost_update"),
    ("no_dedupe", "retry"),
])
def test_a_broken_control_fails(control, reason):
    found = accept(plugin_of(control))
    assert (found["result"], found["reason"]) == (acceptance.FAILED, reason), found
    assert not acceptance.passes(found)
    assert reason in projects.ACCEPTANCE_REASONS and acceptance.problem(found)


@needs_browser
def test_a_chat_that_sees_another_chats_state_fails():
    """The other wrong partition: Dom's storage rule giving every chat one blob. Only Dom's code could do it, so the
    run takes the rule live calls use, and a broken one fails."""
    found = accept(plugin_of(), partition=lambda scope, chat: None)
    assert (found["result"], found["reason"]) == (acceptance.FAILED, "leak"), found


def test_a_missing_page_fails_when_one_was_asked_for():
    plugin = plugin_of("missing_page")
    assert asyncio.run(acceptance.run(None, plugin, (0, 0), None)) is None  # nothing to accept, nothing claimed
    found = asyncio.run(acceptance.run(None, plugin, (0, 0), None, wants_page=True))
    assert (found["result"], found["reason"]) == (acceptance.FAILED, "missing_page")


def test_what_cannot_run_is_unverified_never_passed():
    plugin = plugin_of()
    found = asyncio.run(acceptance.run(LocalChecks(BROWSER), plugin, (0, 0), None))
    assert (found["result"], found["reason"]) == (acceptance.UNVERIFIED, "no_sandbox")
    found = asyncio.run(acceptance.run(None, plugin, (0, 0), LocalPlugins()))
    assert (found["result"], found["reason"]) == (acceptance.UNVERIFIED, "no_browser")

    class NoDocker(LocalChecks):
        async def start(self, *args, **kwargs):
            raise checks.CheckError("runner")

    found = asyncio.run(acceptance.run(NoDocker(None), plugin, (0, 0), LocalPlugins()))
    assert (found["result"], found["reason"]) == (acceptance.UNVERIFIED, "no_browser")
    found = accept(plugin, browser=str(Path(tempfile.gettempdir()) / "no-such-browser"))  # the helper can't start it
    assert (found["result"], found["reason"]) == (acceptance.UNVERIFIED, "incomplete")
    assert not acceptance.passes(found)


@needs_browser
def test_a_plugin_sandbox_that_will_not_run_is_unverified(tmp_path):
    """The real runner where Bubblewrap can't run (or can't be verified): every call is refused, and the run says so."""
    class Unproven(PluginRunner):
        def self_test(self) -> bool:
            return False

    found = accept(plugin_of(), plugins=Unproven(home=tmp_path))
    assert (found["result"], found["reason"]) == (acceptance.UNVERIFIED, "no_sandbox"), found


def test_judge_takes_the_first_step_that_failed():
    reads = {"a0": "0", "b0": "0", "c0": "0", "a_pressed": "1", "a1": "1", "b1": "1", "a2": "2", "c1": "0",
             "a2_after_c": "2", "race": "2", "retry": "1"}
    ok = dict(pressed={"press_a": True}, oks={"press_a": 1}, writes={"press_a": 1})
    assert acceptance.judge(acceptance.Run(reads=reads, **ok), isolated=True) == (acceptance.PASSED, None)
    assert acceptance.judge(acceptance.Run(reads={**reads, "c1": "1"}, **ok), isolated=True)[1] == "leak"
    assert acceptance.judge(acceptance.Run(reads={**reads, "c1": "1"}, **ok), isolated=False)[0] == acceptance.PASSED
    assert acceptance.judge(acceptance.Run(reads={**reads, "race": "1"}, **ok), isolated=True)[1] == "lost_update"
    assert acceptance.judge(acceptance.Run(reads={**reads, "retry": "2"}, **ok), isolated=True)[1] == "retry"
    assert acceptance.judge(acceptance.Run(reads={**reads, "a1": None}, **ok), isolated=True) == (
        acceptance.UNVERIFIED, "incomplete")
    assert acceptance.judge(acceptance.Run(reads=reads, **ok, gap="no_sandbox"), isolated=True) == (
        acceptance.UNVERIFIED, "no_sandbox")


def test_the_script_puts_viewers_in_the_right_chats():
    scope, viewers, steps = acceptance.script(plugin_of())
    assert scope == "group"
    assert viewers["a1"].chat == viewers["b1"].chat != viewers["c1"].chat
    assert viewers["a1"].id != viewers["b1"].id and viewers["a1"].id == viewers["a2"].id  # one person, one chat
    assert {viewer.world for viewer in viewers.values()} == {1, 2, 3}
    assert [step for step in steps if step.get("drop")] == [{"do": "press", "tab": "a3", "name": "dropped", "drop": True}]


# ---- the result reaches the receipt and what Dom may say ----------------------------------------------------------


def receipt_with(accepted: dict, error: str | None) -> dict:
    found = {"name": "group_tally", "hash": "a" * 64, "error": error, "runner": "Bubblewrap",
             "trial": {"label": "self-test", "error": None, "elapsed_ms": 5},
             "surfaces": {"tools": ["tally", "add"], "page": {"scopes": ["group"]}, "storage": True},
             "acceptance": accepted}
    receipt = {"project": "owner/plugin-group_tally", "checks": projects.PLUGIN_CHECKS, "built": True,
               "tests": {"exit": 0, "passed": True}, "plugin": found, "engine": "done", "offline": {"held": True}}
    receipt["outcome"] = projects.outcome(receipt, "done")
    return receipt


def test_a_failed_or_unverified_run_is_never_ready():
    for accepted, error, said in (
        (acceptance.result(acceptance.FAILED, "lost_update"), "acceptance",
         "isn't ready: acceptance failed (two viewers pressing at once lost one of the presses)"),
        (acceptance.result(acceptance.UNVERIFIED, "no_browser"), "unverified",
         "isn't ready: acceptance is unverified (the check container with its browser could not start here)"),
    ):
        receipt = receipt_with(accepted, error)
        assert receipt["outcome"] != "done" and not projects.plugin_made(receipt)
        summary = {"id": "d1", **projects.summary(receipt)}
        assert summary["plugin"] == "fail" and summary["acceptance"] == accepted["result"]
        assert said in projects.status_line(summary, [summary])
        assert projects.ACCEPTANCE_REASONS[accepted["reason"]] in summary["plugin_check"]
        assert any(line.startswith("Acceptance: ") for line in projects.receipt_lines(receipt))


def test_the_owners_ask_for_a_page_rides_the_build():
    spec = projects.build_spec({"plugin": "group_tally", "page": True})
    assert spec["page"] is True and projects.check_spec(spec)["page"] is True
    assert "page" not in projects.build_spec({"plugin": "group_tally"})
    with pytest.raises(projects.ProjectError):
        projects.build_spec({"project": "notes", "page": True})
