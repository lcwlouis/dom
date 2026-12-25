"""The acceptance run (dom/desktop/acceptance.py, R2): the reference tally page passes the owner's page spec, and each
deliberately broken control fails it although its own self-test passes. A run that cannot happen is unverified, never
passed.

The browser half is the real check helper (`accept` in dom/desktop/check_helper.py) driving a real headless Chromium
on this machine, when one works here with its own sandbox on, as the helper starts it (`browser_works`). Without one they skip,
except on CI or with DOM_REQUIRE_BROWSER=1, where they fail; the plugin's calls go through
the real PluginRunner.page_call and its storage exchange, with the plugin started here instead of in Bubblewrap.
Everything is throwaway: temp folders and in-memory blobs, loopback only.
"""

import asyncio
import base64
import functools
import hashlib
import json
import os
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
from pathlib import Path
from statistics import median
from types import SimpleNamespace

import pytest

from dom import projects
from dom.desktop import acceptance, checks
from dom.plugins import built
from dom.plugins.manifest import validate_plugin
from dom.plugins.runner import PluginRunner, exchange

FIXTURES = Path(__file__).parent / "fixtures" / "acceptance"


def reference() -> dict[str, bytes]:
    """The reference plugin's files."""
    return {str(path.relative_to(FIXTURES / "tally")): path.read_bytes()
            for path in (FIXTURES / "tally").rglob("*") if path.is_file()}


# The controls: each is the reference with these (old, new) replacements, per file (see the fixtures' README).
ADD = 'addEventListener("click", () => press(1));'
TAKE_PRESS = 'addEventListener("click", () => press(-1));'
DEAD_ADD = (ADD, 'addEventListener("click", () => {});')
CHANGE = 'await dom.call("change", { op: pending[by], by })'
PRESS = 'const press = async (by) => {\n'
NO_DEDUPE = [("the press ids kept, to count a retried press once",
              "the press ids are kept, but never checked: a retried press counts again"),
             ('    if op and op in state["ops"]:\n        return json.dumps({"count": state["count"]})\n', "")]
CONTROL_EDITS: dict[str, dict[str, list[tuple[str, str]]]] = {
    "tally": {},
    "missing_page": {"plugin.toml": [('\n[page]\nentry = "page/index.html"\ntitle = "Group tally"\n'
                                      'scopes = ["group"]\n', "")]},
    "no_storage": {
        "plugin.toml": [("storage = true\n", "")],
        "page/index.html": [DEAD_ADD],
        "main.py": [
            ("import load_storage, run, save_storage, self_test,", "import run, self_test,"),
            ('KEPT = 50  # the press ids kept, to count a retried press once\n\n\ndef _state():\n'
             '    return load_storage() or {"count": 0, "ops": []}\n\n', ""),
            ('def tally():\n    return json.dumps({"count": _state()["count"]})',
             'def tally():\n    return json.dumps({"count": 0})'),
            ('    state = _state()\n    if op and op in state["ops"]:\n'
             '        return json.dumps({"count": state["count"]})\n    state["count"] += 1 if by > 0 else -1\n'
             '    if op:\n        state["ops"] = (state["ops"] + [op])[-KEPT:]\n    save_storage(state)\n'
             '    return json.dumps({"count": state["count"]})', '    return json.dumps({"count": 0})'),
            ('change(op="x", by=1))["count"] == 1', 'change())["count"] == 0'),
        ],
    },
    "inert": {"page/index.html": [DEAD_ADD]},
    "local_only": {"page/index.html": [(ADD, 'addEventListener("click", () => { count.textContent = '
                                             'String(Number(count.textContent) + 1); });')]},
    "lost_write": {"main.py": [("save_storage(state)\n", "pass  # never saved\n")]},
    "wrong_way": {"page/index.html": [(ADD, TAKE_PRESS)]},
    "minus_adds": {"page/index.html": [(TAKE_PRESS, ADD)]},
    "double_display": {"page/index.html": [
        ("String(JSON.parse(text).count)", "String(2 * JSON.parse(text).count)"),
        (TAKE_PRESS, 'addEventListener("click", () => {});')]},
    "per_viewer": {
        "plugin.toml": [
            ("properties = {}}", 'properties = {who = {type = "string", maxLength = 64}}}'),
            ("enum = [1, -1]}}}", 'enum = [1, -1]}, who = {type = "string", maxLength = 64}}}')],
        "page/index.html": [
            (CHANGE, 'await dom.call("change", { op: pending[by], by, who: dom.viewer.id })'),
            ('dom.call("tally", {})', 'dom.call("tally", { who: dom.viewer.id })')],
        "main.py": [
            ('def _state():\n    return load_storage() or {"count": 0, "ops": []}\n',
             'def _all():\n    return load_storage() or {}\n\n\n'
             'def _state(who):\n    return _all().get(who) or {"count": 0, "ops": []}\n'),
            ('def tally():\n    return json.dumps({"count": _state()["count"]})',
             'def tally(who=""):\n    return json.dumps({"count": _state(who)["count"]})'),
            ('def change(op="", by=1):\n    state = _state()\n',
             'def change(op="", by=1, who=""):\n    state = _state(who)\n'),
            ("save_storage(state)\n", "save_storage({**_all(), who: state})\n")],
    },
    "absolute": {
        "plugin.toml": [("\n[page]\n", '\n[[tools]]\nname = "set"\ndescription = "Set the tally"\n'
                                       'parameters = {type = "object", properties = {count = {type = "integer"}}}\n'
                                       'scopes = ["group"]\n\n[page]\n')],
        "page/index.html": [(CHANGE, 'await dom.call("set", { count: Number(count.textContent) + by })')],
        "main.py": [("@self_test\n", '@tool\ndef set(count=0):\n    state = _state()\n    state["count"] = int(count)\n'
                                     '    save_storage(state)\n    return json.dumps({"count": state["count"]})\n\n\n'
                                     "@self_test\n")],
    },
    "no_dedupe": {"main.py": NO_DEDUPE},
    "no_dedupe_read_first": {"main.py": NO_DEDUPE[1:],
                             "page/index.html": [('    try {\n', '    try {\n      await dom.call("tally", {});\n')]},
    "hidden_take": {"page/index.html": [('<button id="take" type="button">',
                                         '<button id="take" type="button" hidden>')]},
    "retry_read_only": {"main.py": NO_DEDUPE, "page/index.html": [(PRESS, PRESS +
        '    if (pending[by]) { await dom.call("tally", {}); return; }  // a retry only reads, and shows nothing\n')]},
    "read_back": {"main.py": NO_DEDUPE, "page/index.html": [(PRESS, PRESS +
        "    if (pending[by]) {  // a retry reads the stored count back and shows it, instead of sending the press"
        " again\n"
        '      show(await dom.call("tally", {}));\n      delete pending[by];\n      note.textContent = "";\n'
        "      return;\n    }\n")]},
}


def plugin_of(control: str = "tally"):
    """The reference plugin with a control's edits (missing_page has no page at all)."""
    files = reference()
    for name, edits in CONTROL_EDITS[control].items():
        text = files[name].decode()
        for old, new in edits:
            assert text.count(old) == 1, (control, name, old)  # a stale edit must not leave a plain tally
            text = text.replace(old, new)
        files[name] = text.encode()
    if control == "missing_page":
        del files["page/index.html"]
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


PROBE = """import sys, tempfile
from dom.desktop import check_helper as helper
with tempfile.TemporaryDirectory(prefix="dom-probe-") as work:
    cdp = helper.open_browser({"browser": sys.argv[1]}, work)
    try:
        target = cdp.call("Target.createTarget", {"url": "about:blank"})["targetId"]
        session = cdp.call("Target.attachToTarget", {"targetId": target, "flatten": True})["sessionId"]
        print(cdp.call("Runtime.evaluate", {"expression": "6 * 7", "returnByValue": True}, session=session)["result"]["value"])
    finally:
        cdp.close()
"""


@pytest.mark.parametrize("fail_eval", [False, True])
def test_browser_probe_cleans_up_its_profile_dir(tmp_path, fail_eval):
    stub_pkg = tmp_path / "dom" / "desktop"
    stub_pkg.mkdir(parents=True)
    (tmp_path / "dom" / "__init__.py").write_text("")
    (stub_pkg / "__init__.py").write_text("")
    log = tmp_path / "events.json"
    (stub_pkg / "check_helper.py").write_text(
        "import json, os\n"
        f"LOG = {str(log)!r}\n"
        f"FAIL_EVAL = {fail_eval!r}\n"
        "events = []\n"
        "class FakeCDP:\n"
        "    def __init__(self, work):\n"
        "        self.work = work\n"
        "        events.append(('open', work, os.path.isdir(work)))\n"
        "    def call(self, method, params=None, session=None):\n"
        "        if method == 'Target.createTarget':\n"
        "            return {'targetId': 't1'}\n"
        "        if method == 'Target.attachToTarget':\n"
        "            return {'sessionId': 's1'}\n"
        "        if FAIL_EVAL:\n"
        "            raise RuntimeError('eval boom')\n"
        "        return {'result': {'value': 42}}\n"
        "    def close(self):\n"
        "        events.append(('close', self.work, os.path.isdir(self.work)))\n"
        "        open(LOG, 'w').write(json.dumps(events))\n"
        "def open_browser(cfg, work):\n"
        "    return FakeCDP(work)\n"
    )
    env = {**os.environ, "PYTHONPATH": str(tmp_path)}
    done = subprocess.run(
        [sys.executable, "-c", PROBE, "fake-browser"],
        cwd=tmp_path, capture_output=True, text=True, env=env, timeout=15,
    )
    events = json.loads(log.read_text())
    assert [e[0] for e in events] == ["open", "close"]
    assert events[0][2] is True
    assert events[1][2] is True
    profile_dir = events[0][1]
    assert events[1][1] == profile_dir
    assert Path(profile_dir).name.startswith("dom-probe-")
    assert not Path(profile_dir).exists()
    if fail_eval:
        assert done.returncode != 0
        assert "eval boom" in done.stderr
    else:
        assert done.returncode == 0
        assert done.stdout.strip() == "42"


def browser_works(path: str | None) -> tuple[bool, str]:
    """Whether this Chromium starts as the helper starts it (headless, its own sandbox on) and runs a page's script:
    the capability the browser tests need, and what went wrong if not. Some kernels keep its sandbox from starting;
    the run is then unverified, as on such a host in production."""
    if path is None:
        return False, "no headless Chromium found"
    try:
        done = subprocess.run([sys.executable, "-c", PROBE, path], capture_output=True, timeout=60)
    except subprocess.TimeoutExpired:
        return False, "the browser probe timed out"
    if done.returncode == 0 and done.stdout.strip() == b"42":
        return True, ""
    return False, (done.stderr or done.stdout).decode(errors="replace")[-2000:]


BROWSER = chromium()
# On CI (which allows Chromium's sandbox) or with DOM_REQUIRE_BROWSER=1, a browser that won't start is a failure, never
# a skip: an open_browser regression must not hide behind one. Elsewhere (a laptop without Chromium) they skip.
BROWSER_REQUIRED = bool(os.environ.get("CI")) or os.environ.get("DOM_REQUIRE_BROWSER") == "1"


@functools.cache
def probe() -> tuple[bool, str]:
    """The browser probe, run once per process when a test first needs it (never at import, so a busy CI worker that
    never runs these tests doesn't start a browser)."""
    return browser_works(BROWSER)


@pytest.fixture
def working_browser():
    works, problem = probe()
    if not works:
        if BROWSER_REQUIRED:
            pytest.fail(f"the acceptance browser didn't start: {problem}")
        pytest.skip("no headless Chromium that starts with its own sandbox on this machine")


needs_browser = pytest.mark.usefixtures("working_browser")


@needs_browser
def test_browser_exits_cleanly_before_profile_cleanup():
    from dom.desktop import check_helper

    with tempfile.TemporaryDirectory() as work:
        browser = check_helper.open_browser({"browser": BROWSER}, work)
        try:
            assert browser.call("Browser.getVersion")["product"]
        finally:
            browser.close()
        assert browser.process.returncode == 0


def test_browser_that_ignores_close_is_killed_and_reaped(tmp_path, monkeypatch):
    from dom.desktop import check_helper

    browser = check_helper.CDP([sys.executable, "-I", "-c", "import signal; signal.pause()"], {}, tmp_path)
    wait = browser.process.wait

    def expire_grace_period(timeout=None):
        if timeout is not None:
            raise subprocess.TimeoutExpired(browser.process.args, timeout)
        return wait(timeout=5)

    monkeypatch.setattr(browser.process, "wait", expire_grace_period)
    try:
        browser.close()
        assert browser.process.returncode == -signal.SIGKILL
        assert browser.out.closed
        browser.close()  # a second teardown is harmless
    finally:
        browser.process.kill()
        wait()


# The helper waits for a second of quiet after every page open and press, as a plugin in a container needs. Here the plugin
# answers in milliseconds, so a shorter quiet sees the same page; ShippedChecks runs it as it ships.
SETTLE = "\nPAGE_SETTLE_SECONDS = 1.0"
assert checks.HELPER.count(SETTLE) == 1
QUICK_HELPER = checks.HELPER.replace(SETTLE, "\nPAGE_SETTLE_SECONDS = 0.25")


class LocalChecks:
    """The check container, run here: the real check helper, each run in a process group of its own."""

    helper = QUICK_HELPER

    def __init__(self, browser: str | None, root: Path | None = None):
        self.browser = browser
        self.root = root or Path(tempfile.mkdtemp(prefix="dom-accept-"))
        self.started: list[str] = []

    async def start(self, action, request, *, user, limit, src=None, stdin=None, network="none"):
        self.started.append(action)
        request = {**request, "work": str(self.root / secrets.token_hex(4)), "browser": self.browser}
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-I", "-c", self.helper, json.dumps(request), stdin=stdin,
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


class ShippedChecks(LocalChecks):
    helper = checks.HELPER


# The owner's request, as draft_plugin states it: a tally the group shares, "Count: N", Add one and Take one.
SPEC = projects.check_page_spec({"scope": "group", "shared_state": True, "value_label": "Count", "start": 0,
                                 "buttons": [{"label": "Add one", "change": 1}, {"label": "Take one", "change": -1}]})


def accept(plugin, *, plugins=None, browser=BROWSER, spec=SPEC, box=LocalChecks, **options):
    return asyncio.run(acceptance.run(box(browser), plugin, (os.getuid(), os.getgid()),
                                      plugins if plugins is not None else LocalPlugins(), spec=spec, **options))


def measured_accept(plugin, spec, *, opens, presses, confirms, box=LocalChecks):
    """Run the existing synthetic controls once. Use pytest -s for a local timing report."""
    timings = {}
    found = accept(plugin, spec=spec, timings=timings, box=box)
    assert found["result"] == acceptance.PASSED, found
    assert not timings.keys() & found.keys() and "timings" not in found
    assert set(timings) == {"browser_start", "open", "press", "confirm", "storage_reply", "confirm_reply",
                            "settle", "quiet", "close", "teardown", "runner_stop", "total"}
    assert len(timings["open"]) == len(timings["close"]) == opens
    assert len(timings["press"]) == presses
    assert len(timings["confirm"]) == len(timings["confirm_reply"]) == confirms
    assert len(timings["storage_reply"]) > 1
    assert len(timings["settle"]) == len(timings["quiet"]) == opens + presses + confirms
    # All presses in the built-in form are local Edit or Save actions. Opening a
    # page, confirming, and every click in a plugin-supplied frame still wait.
    assert timings["quiet"].count(0) == (presses if plugin.manifest.page.uploads else 0)
    assert all(idle <= elapsed for idle, elapsed in zip(timings["quiet"], timings["settle"]))
    assert 0 < sum(timings["quiet"]) < timings["total"][0]
    print(plugin.manifest.name, "seconds")
    for phase, values in timings.items():
        assert all(isinstance(value, (int, float)) and value >= 0 for value in values)
        if values:
            later = f" later median {median(values[1:]):.4f}" if len(values) > 1 else ""
            print(f"{phase} x{len(values)} sum {sum(values):.4f} first {values[0]:.4f}{later}")
    return found


def test_template_click_drains_browser_events_and_keeps_the_wait_if_a_call_arrives(monkeypatch):
    from dom.desktop import check_helper as helper

    now = 0.0
    monkeypatch.setattr(helper, "time", SimpleNamespace(monotonic=lambda: now))
    for began_call in (False, True):
        calls = helper.Calls(timings={"quiet": [], "settle": []})
        seen = []
        start = now

        def next_event(timeout):
            nonlocal now
            if not seen:
                now += 0.01
                if began_call:
                    calls.last = now
                return "browser event"
            # A blocking check may wait for the quiet period, a drain may not.
            if began_call:
                assert timeout > 0
            else:
                assert timeout == 0
            now += timeout
            raise helper.queue.Empty

        watcher = SimpleNamespace(event=lambda cdp, event: seen.append(event))
        helper.settle(SimpleNamespace(events=SimpleNamespace(get=next_event)), [watcher], calls, local_since=start)
        assert seen == ["browser event"]
        if began_call:
            assert calls.timings["quiet"][0] >= helper.PAGE_SETTLE_SECONDS
        else:
            assert calls.timings["quiet"] == [0]


def test_late_reply_restarts_the_full_quiet_wait(monkeypatch):
    from dom.desktop import check_helper as helper

    # Advance only on browser events. A late write finishes just before the original idle deadline.
    now = 0.0
    monkeypatch.setattr(helper, "time", SimpleNamespace(monotonic=lambda: now))
    calls = helper.Calls(timings={"quiet": [], "settle": []})
    events = iter([0.9, 1.0, 1.5, 2.0])

    def next_event(timeout):
        nonlocal now
        now = next(events)
        if now == 0.9:
            calls.last = now

    helper.settle(SimpleNamespace(events=SimpleNamespace(get=next_event)), [], calls)
    assert calls.timings == {"quiet": [1.1], "settle": [2.0]}


def test_every_control_passes_its_own_trial():
    """The builder's own checks are green for every control: the loader takes it and its self-test passes."""
    runner = LocalPlugins()
    for control in CONTROL_EDITS:
        found: dict = {"error": None}
        built.trial(runner, plugin_of(control), found)
        assert found["error"] is None, (control, found)


@needs_browser
def test_the_reference_tally_passes():
    found = measured_accept(plugin_of(), SPEC, opens=12, presses=8, confirms=0, box=ShippedChecks)
    assert found["result"] == acceptance.PASSED, found
    assert acceptance.passes(found) and found["ran"] == ["values", "kept", "shared", "isolated", "race", "retry"]
    said = projects.acceptance_words(found)
    assert "another chat started fresh" in said and "viewers in one group" in said


@needs_browser
def test_a_retry_that_reads_the_stored_count_back_passes():
    """Recovering from a dropped answer by reading the stored state back and showing it is legitimate."""
    found = accept(plugin_of("read_back"))
    assert found["result"] == acceptance.PASSED, found


TAKE = '<button id="take" type="button">Take one</button>'
# A "Take one" no person could press, each in a way headless Chromium would still click programmatically.
HOSTILE = {
    "offscreen": '<button id="take" type="button" style="position:absolute;left:-9999px">Take one</button>',
    "zero_wrapper": ('<span style="display:inline-block;width:0;height:0;overflow:hidden">'
                     '<button id="take" type="button">Take one</button></span>'),
    "covered": TAKE + '<div style="position:fixed;inset:0;background:transparent"></div>',
    "clipped": '<button id="take" type="button" style="position:absolute;clip:rect(0,0,0,0)">Take one</button>',
    "transparent_text": '<button id="take" type="button" style="color:transparent">Take one</button>',
    "disabled_fieldset": ('<fieldset disabled style="display:inline;border:0;margin:0;padding:0">'
                          '<button id="take" type="button">Take one</button></fieldset>'),
}


def hostile(layout: str):
    """The reference tally with its "Take one" laid out as HOSTILE says."""
    files = reference()
    page = files["page/index.html"].decode()
    assert TAKE in page
    files["page/index.html"] = page.replace(TAKE, HOSTILE[layout]).encode()
    return validate_plugin("group_tally", files)


def test_a_hostile_layout_still_passes_its_own_trial():
    for layout in HOSTILE:
        found: dict = {"error": None}
        built.trial(LocalPlugins(), hostile(layout), found)
        assert found["error"] is None, (layout, found)


@needs_browser
@pytest.mark.parametrize("layout", list(HOSTILE))
def test_a_button_no_person_could_press_fails(layout):
    found = accept(hostile(layout))
    assert (found["result"], found["reason"]) == (acceptance.FAILED, "missing_control"), found


@needs_browser
def test_every_button_the_request_names_is_pressed():
    """A spec with a third button the page doesn't have fails; nothing it names goes unpressed."""
    spec = {**SPEC, "buttons": [*SPEC["buttons"], {"label": "Add five", "change": 5}]}
    found = accept(plugin_of(), spec=spec)
    assert (found["result"], found["reason"]) == (acceptance.FAILED, "no_button"), found


@needs_browser
@pytest.mark.parametrize(("control", "reason"), [
    ("inert", "inert"),
    ("local_only", "lost_write"),  # it showed 1 and 2, but reopened it was 0
    ("lost_write", "lost_write"),
    ("wrong_way", "wrong_change"),
    ("minus_adds", "wrong_change"),
    ("double_display", "wrong_change"),
    ("per_viewer", "not_shared"),
    ("absolute", "lost_update"),
    ("no_dedupe", "retry"),
    ("no_dedupe_read_first", "retry"),  # the dropped answer is the write's, not the read's before it
    ("hidden_take", "missing_control"),  # pressed only as a person could: shown, enabled, in the layout
    ("retry_read_only", "retry"),  # stored right, but the retried tab still shows the old count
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


def test_the_request_decides_what_is_needed_never_the_manifest():
    """What the owner asked for is the bar: a missing page, a page offered elsewhere, or a valid manifest that keeps no
    state (with a dead button and stub tools) fails before anything runs. A page asked to keep no state passes on its
    page check, and a spec that names no number to read is unverified."""
    decide = lambda control, **spec: asyncio.run(acceptance.run(None, plugin_of(control), (0, 0), None,  # noqa: E731
                                                                 spec={**SPEC, **spec}))
    assert asyncio.run(acceptance.run(None, plugin_of("missing_page"), (0, 0), None)) is None  # nothing asked of a page
    assert (decide("missing_page")["result"], decide("missing_page")["reason"]) == (acceptance.FAILED, "missing_page")
    found = decide("no_storage")
    assert (found["result"], found["reason"]) == (acceptance.FAILED, "no_state") and not acceptance.passes(found)
    found = decide("tally", scope="friend_dm")
    assert (found["result"], found["reason"]) == (acceptance.FAILED, "wrong_scope")
    found = decide("no_storage", shared_state=False)  # a legitimately stateless page
    assert found["result"] == acceptance.SKIPPED and acceptance.passes(found)
    found = decide("tally", value_label=None, buttons=[])
    assert (found["result"], found["reason"]) == (acceptance.UNVERIFIED, "unsupported") and not acceptance.passes(found)
    assert acceptance.problem(found) is None  # not the builder's to rewrite: shown to the owner as unverified
    found = asyncio.run(acceptance.run(None, plugin_of(), (0, 0), None))  # a rebuild that didn't restate the page
    assert (found["result"], found["reason"]) == (acceptance.UNVERIFIED, "no_spec")
    # No spec and a page that keeps nothing (a stub with a dead button): unchecked, so never ready either.
    found = asyncio.run(acceptance.run(None, plugin_of("no_storage"), (0, 0), None))
    assert (found["result"], found["reason"]) == (acceptance.UNVERIFIED, "no_spec") and not acceptance.passes(found)
    # An older snapshot's page record that can't be read: unverified, even when the plugin has no page.
    unstated = projects.snapshot_page_spec({"page": True})
    found = asyncio.run(acceptance.run(None, plugin_of("missing_page"), (0, 0), None, spec=unstated))
    assert (found["result"], found["reason"]) == (acceptance.UNVERIFIED, "no_spec")
    assert projects.snapshot_page_spec({}) is None and projects.snapshot_page_spec({"page": SPEC}) == SPEC
    # The owner asked for no page: a plugin without one has nothing to check, one with a page the build added is
    # unchecked.
    assert asyncio.run(acceptance.run(None, plugin_of("missing_page"), (0, 0), None, spec=projects.NO_PAGE)) is None
    found = asyncio.run(acceptance.run(None, plugin_of(), (0, 0), None, spec=projects.NO_PAGE))
    assert (found["result"], found["reason"]) == (acceptance.UNVERIFIED, "no_spec")


def test_what_cannot_run_is_unverified_never_passed():
    plugin = plugin_of()
    found = asyncio.run(acceptance.run(LocalChecks(BROWSER), plugin, (0, 0), None, spec=SPEC))
    assert (found["result"], found["reason"]) == (acceptance.UNVERIFIED, "no_sandbox")
    found = asyncio.run(acceptance.run(None, plugin, (0, 0), LocalPlugins(), spec=SPEC))
    assert (found["result"], found["reason"]) == (acceptance.UNVERIFIED, "no_browser")

    class NoDocker(LocalChecks):
        async def start(self, *args, **kwargs):
            raise checks.CheckError("runner")

    found = asyncio.run(acceptance.run(NoDocker(None), plugin, (0, 0), LocalPlugins(), spec=SPEC))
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


def answered(steps, values, *, upto=None):
    """A run that pressed every button and read `values` (by read step, in order) as "Count: N"."""
    run = acceptance.Run()
    reads = iter(values)
    for index, step in enumerate(steps[:upto]):
        if step["do"] == "press":
            run.pressed[index] = True
            run.calls[index] = 1
            if step.get("retry"):
                run.retried.append(("change", {"by": 1}, True))
        elif step["do"] == "read":
            value = next(reads)
            run.texts[index] = None if value is None else f"Group tally Count: {value} Add one Take one"
    run.dropped, run.dropped_call = True, ("change", {"by": 1})
    return run


def test_judge_holds_each_read_to_the_exact_number():
    viewers, steps, ran = acceptance.script(SPEC)
    # A: 0, +1, +2, reopened 2; B sees 2, -1; A sees 1; C: 0, +1; A still 1; C reopened 1; race 2; retry 1 in the
    # retried tab itself, and 1 reopened.
    good = [0, 1, 2, 2, 2, 1, 1, 0, 1, 1, 1, 2, 1, 1]
    assert acceptance.judge(answered(steps, good), steps, "Count") == (acceptance.PASSED, None)
    for at, value, reason in ((0, 3, "wrong_start"), (1, 0, "inert"), (1, 2, "wrong_change"), (3, 0, "lost_write"),
                              (4, 0, "not_shared"), (5, 3, "wrong_change"), (7, 1, "leak"), (8, 0, "inert"),
                              (9, 2, "leak"), (10, 0, "lost_write"), (11, 1, "lost_update"), (12, 0, "retry"),
                              (12, 2, "retry"), (13, 2, "retry")):
        values = list(good)
        values[at] = value
        assert acceptance.judge(answered(steps, values), steps, "Count") == (acceptance.FAILED, reason), (at, value)
    assert acceptance.judge(answered(steps, [*good[:3], None, *good[4:]]), steps, "Count") == (
        acceptance.UNVERIFIED, "incomplete")
    unkept = answered(steps, [0, 0, *good[2:]])
    unkept.unkept.add(next(index for index, step in enumerate(steps) if step["do"] == "press"))
    assert acceptance.judge(unkept, steps, "Count") == (acceptance.FAILED, "lost_write")
    first_press = next(index for index, step in enumerate(steps) if step["do"] == "press")
    hidden = answered(steps, good)
    hidden.pressed[first_press] = False
    assert acceptance.judge(hidden, steps, "Count") == (acceptance.FAILED, "no_button")
    hidden.unusable.add(first_press)  # there, but hidden or disabled
    assert acceptance.judge(hidden, steps, "Count") == (acceptance.FAILED, "missing_control")
    unread = answered(steps, good)
    unread.texts[next(iter(unread.texts))] = "Group tally Add one"
    assert acceptance.judge(unread, steps, "Count") == (acceptance.FAILED, "no_value")


def test_a_retry_check_with_no_dropped_write_or_no_retry_proves_nothing():
    _, steps, _ = acceptance.script(SPEC)
    run = answered(steps, [0, 1, 2, 2, 2, 1, 1, 0, 1, 1, 1, 2, 1, 1])
    assert acceptance.retry_unproven(run, steps) is None  # the dropped call, replayed
    run.dropped = False  # no press of the dropped step changed the stored state
    assert acceptance.retry_unproven(run, steps) == "no_drop"
    run.dropped = True
    run.retried = []  # the page didn't call again
    assert acceptance.retry_unproven(run, steps) == "no_retry"
    run.retried = [("change", {"by": 1, "op": "new"}, True)]  # a new write, not the dropped one again
    assert acceptance.retry_unproven(run, steps) == "no_retry"
    run.retried = [("tally", {}, False)]  # read the stored state back to reconcile
    assert acceptance.retry_unproven(run, steps) is None


def test_the_script_puts_viewers_in_the_right_chats_and_names_only_what_runs():
    viewers, steps, ran = acceptance.script(SPEC)
    assert viewers["a1"].chat == viewers["b1"].chat != viewers["c1"].chat
    assert viewers["a1"].id != viewers["b1"].id and viewers["a1"].id == viewers["a2"].id  # one person, one chat
    assert {step["label"] for step in steps if step["do"] == "press"} == {"Add one", "Take one"}
    wider = {**SPEC, "buttons": [*SPEC["buttons"], {"label": "Add five", "change": 5}, {"label": "Reset", "change": -9}]}
    pressed = [step["label"] for step in acceptance.script(wider)[1] if step["do"] == "press"]
    assert {"Add five", "Reset"} <= set(pressed)  # every button the request names, with its own change
    assert ran == ["values", "kept", "shared", "isolated", "race", "retry"]
    viewers, steps, ran = acceptance.script({**SPEC, "scope": "owner_dm"})
    assert not any(tab.startswith("c") for tab in viewers) and ran == ["values", "kept", "race", "retry"]
    words = projects.acceptance_words(acceptance.result(acceptance.PASSED, None, 9, ran))
    assert "another chat" not in words and "group" not in words


def test_the_number_is_read_after_its_label():
    assert acceptance.value_of("Group tally Count: 12 Add one", "Count") == 12
    assert acceptance.value_of("Count −3", "Count") == -3
    assert acceptance.value_of("COUNT: 2", "Count") == 2  # innerText applies text-transform
    assert acceptance.value_of("Recount: 4", "Count") is None and acceptance.value_of("Count: 1.5", "Count") is None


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


def test_the_owners_page_spec_rides_the_build_and_its_card():
    spec = projects.build_spec({"plugin": "group_tally", "page": SPEC})
    assert spec["page"] == SPEC and projects.check_spec(spec)["page"] == SPEC
    assert "Add one (+1), Take one (-1)" in "\n".join(projects.spec_detail(spec).splitlines())
    assert "page" not in projects.build_spec({"plugin": "group_tally"})
    for wrong in ({"scope": "everywhere", "shared_state": True}, {"scope": "group"},
                  {**SPEC, "buttons": [{"label": "Add one", "change": 0}]}, {**SPEC, "extra": 1}):
        with pytest.raises(projects.ProjectError):
            projects.build_spec({"plugin": "group_tally", "page": wrong})
    with pytest.raises(projects.ProjectError):
        projects.build_spec({"project": "notes", "page": SPEC})


# Synthetic inputs supplied by the request. Expected cents are independent of the plugin implementation.
BEFORE = ["1200", "800", "501", "both", "101", "240", "238", "0", "2878", "yes"]
INCLUSIVE = ["1000", "1000", "501", "both", "0", "0", "0", "206", "2501", "yes"]
RECORDS = projects.check_page_spec({
    "scope": "group", "shared_state": True, "records": {
        "fields": "first second shared assignment discount service tax breakdown total confirmed".split(),
        "create": {"values": BEFORE, "row": "Person 1: 1670 Person 2: 1208"},
        "edit": {"values": [*BEFORE[:3], "second", *BEFORE[4:]], "row": "Person 1: 1381 Person 2: 1497"},
        "other": {"values": INCLUSIVE, "row": "Person 1: 1251 Person 2: 1250"},
        "reject": [
            {"values": [*BEFORE[:-1], "no"], "message": "confirm line"},
            {"values": [*BEFORE[:-2], "2879", "yes"], "message": "resolve discrepancy"},
            {"values": [*INCLUSIVE[:6], "206", *INCLUSIVE[7:]], "message": "resolve discrepancy"},
        ],
    },
})


def records_plugin(change=None):
    root = FIXTURES / "records"
    files = {str(path.relative_to(root)): path.read_bytes() for path in root.rglob("*") if path.is_file()}
    if change:
        path, before, after = change
        assert before in files[path]
        files[path] = files[path].replace(before, after)
    if change == PICKER:
        del files["page/index.html"]
    return validate_plugin("group_records", files)


@needs_browser
def test_editable_records_from_confirmed_fields():
    found = measured_accept(records_plugin(), RECORDS, opens=7, presses=11, confirms=0)
    assert found["result"] == "passed", found
    assert found["ran"] == ["records", "record_retry", "conflict", "isolated", "validation"]
    assert "two viewers" in projects.acceptance_words(found)
    assert "Person" not in json.dumps(found)


@needs_browser
@pytest.mark.parametrize("change,reason", [
    (("main.py", b"    save_storage(data)", b"    if not key: save_storage(data)"), "record"),
    (("main.py", b' or row["revision"] != revision', b""), "conflict"),
    (("main.py", b"allocate(printed,", b"allocate(printed + included,"), "record"),
    (("main.py", b'if op in data["ops"]:', b"if False:"), "record_retry"),
    (None, "record_leak"),
], ids=["local-edit", "stale-overwrite", "double-tax", "duplicate-retry", "cross-group"])
def test_bad_records_fail_acceptance(change, reason):
    plugin = records_plugin(change)
    trial = {"error": None}
    built.trial(LocalPlugins(), plugin, trial)
    assert trial["error"] is None
    options = {} if change else {"partition": lambda scope, chat: 1}
    found = accept(plugin, spec=RECORDS, **options)
    assert (found["result"], found["reason"]) == ("failed", reason), found


@needs_browser
@pytest.mark.parametrize("scenario", ["none", "picker", "money", "priority", "choices"])
async def test_record_build_from_owner_card_to_review(make_app, monkeypatch, scenario):
    from dom.desktop.build import Build
    from dom.desktop.worker import DesktopWorker
    from dom.plugins.tools import DRAFT_PLUGIN_TOOL, PAGE_CAPABILITIES_TOOL
    from test_build_fixtures import Engine, LocalBox
    from test_desktop_worker import adopt, call
    from test_plugin_build_cards import ctx
    from tghelpers import OWNER

    app = make_app()
    app.config = app.config.model_copy(update={"desktop_mode": "local"})
    app.plugin_runner = LocalPlugins()
    app.sandbox = box = LocalBox(projects.stage(app.home.root, "default"))
    start = box.check_runner.start
    browser = LocalChecks(BROWSER, box.check_runner.root)

    async def with_browser(action, request, **options):
        if action in ("page", "accept"):
            return await browser.start(action, request, **options)
        return await start(action, request, **options)

    monkeypatch.setattr(box.check_runner, "start", with_browser)
    intake = "picker" if scenario == "picker" else "none"
    plugin = expenses_plugin() if scenario == "money" else records_plugin(PICKER if intake == "picker" else None)
    if scenario == "choices":
        plugin = choice_plugin("ok")
    name = plugin.manifest.name
    root = projects.container_path("owner", projects.plugin_project(name), box.projects_mount)
    files = {"plugin/" + path: data.decode() for path, data in plugin.files.items()}
    files["tests/test_records.py"] = (
        "import unittest, domtest\nclass Records(unittest.TestCase):\n"
        "    def test_check(self):\n        self.assertEqual(domtest.call_storage('self_test'), ('ok', None))\n")
    plugin_dir = "plugin" if plugin.manifest.page.uploads else "plugin/page"
    mkdir = (f"from pathlib import Path\nPath({root!r}, {plugin_dir!r}).mkdir(parents=True, exist_ok=True)\n"
             f"Path({root!r}, 'tests').mkdir(exist_ok=True)")
    steps = [call("run_python", code=mkdir)]
    steps.extend(call("write_file", path=f"{root}/{path}", content=data) for path, data in files.items())
    if scenario == "choices":
        # Reach the real progress gate with a measured result at step 100.
        # Padding turns carry no check evidence of their own.
        steps.extend({"content": "Working."} for _ in range(99 - len(steps)))
        steps.append(call("run_checks"))
    app.client = Engine(steps, call("finish", result="Built group records."))
    worker = adopt(app, DesktopWorker(app, box))
    if scenario == "priority":
        from test_mid_build_revision import judge, request
        from test_usage import online

        await online(app, OWNER)
        app.dispatch.jev = judge("delta")
        app.dispatch.jev.answers["order"] = {"type": "choice", "choice": "option0", "confidence": .99}
        # Pause after the worker starts. The first version ignores the revision. Only a
        # failed host check hands control back to the scripted builder for a repair.
        entered, release = asyncio.Event(), asyncio.Event()
        work = worker._work

        async def paused(row, progress):
            entered.set()
            await release.wait()
            return await work(row, progress)

        monkeypatch.setattr(worker, "_work", paused)
        path = "plugin/page/index.html"
        app.client.fixes = [[call("write_file", path=f"{root}/{path}", content=files[path].replace(
            "for (const row of data.records)",
            "const rank = r => r.values[3] === 'both'; "
            "for (const row of data.records.slice().sort((a,b) => rank(b) - rank(a)))"))]]
    turn = ctx(app)
    turn.mark_untrusted()
    requested = projects.check_page_spec(EXPENSES) if scenario == "money" else RECORDS
    if scenario == "choices":
        requested = choice_spec(ASSIGNMENT)
    if intake == "picker":
        requested = {**requested, "image_intake": intake}
    await PAGE_CAPABILITIES_TOOL.handler({"scope": "group", "state": "records", "image_intake": intake}, turn)
    brief = "Build a shared expense list and total the amount." if scenario == "money" else "Build editable allocations."
    draft = requested
    if scenario == "money":
        records = draft["records"]
        draft = {**draft, "records": {**records, "create": {**records["create"], "row": "Tea ($3.50)"}}}
    held = await DRAFT_PLUGIN_TOOL.handler({"name": name, "brief": brief, "why": plugin.manifest.description,
                                           "page": draft}, turn)
    assert "Waiting for the owner's OK" in held
    card, = await app.proposals.pending()
    spec = json.loads(card["body_json"])["build"]
    assert spec["page"] == requested and "editable records" in projects.spec_detail(spec)
    outcome = await app.proposals.decide(card["id"], True, revision=card["revision"])
    assert outcome.delivery == "started"
    if scenario == "priority":
        try:
            await asyncio.wait_for(entered.wait(), 10)
            assert "queued revision 1" in await request(app, "Actually, show rows assigned to both first.")
            queued, = await app.store.desktop_tasks(OWNER)
            assert Build.from_row(queued).page_spec == RECORDS
        finally:
            release.set()
        requested = prioritized("both")
    await asyncio.wait_for(asyncio.shield(worker._job), 200)
    row, = await app.store.desktop_tasks(OWNER)
    build = Build.from_row(row)
    assert build.page_spec == requested and "revision conflict" in build.note()
    if scenario == "none":
        assert "type=button" in build.note() and "insertion order" in build.note()
    if intake == "picker":
        assert "Omit entry" in build.note() and "dom:fields" not in build.note()
    if scenario == "money":
        assert 'list_total = "amount"' in build.note() and "Omit entry" in build.note()
        assert "[data-record]" not in build.note()
    receipt = json.loads(row["receipt_json"])
    if scenario == "priority":
        assert json.loads(row["build_json"])["page"] == RECORDS
        assert projects.stored_page_spec([row]) == requested
        assert "show_first" in json.dumps(app.client.requests[0][0])
        assert "Show matching rows first" in json.dumps(app.client.requests)
        assert receipt["fix_rounds"] == 1
    assert row["outcome"] == "done", json.dumps(receipt, indent=2)
    assert receipt["plugin"]["acceptance"]["result"] == "passed"
    digest = receipt["plugin"]["hash"]
    review = await app.plugins.review(name, digest)
    assert "two viewers" in " ".join(review["build"]["lines"])
    if scenario == "choices":
        # One explicit check and one independent check on the commit.
        assert (row["steps"], row["extra_steps"], row["auto_extra_steps"]) == (101, 100, 100)
        assert browser.started == ["page", "accept", "page", "accept"]
        assert "single select" in build.note()
        assert "record_choice" in receipt["plugin"]["acceptance"]["ran"]
    if scenario == "money":
        assert "money_list" in receipt["plugin"]["acceptance"]["ran"]
    assert await app.plugins.approved() == []
    await app.plugins.mark_reviewed(name, digest)
    assert await app.plugins.decide(name, digest, "approve") == "Approved"


def mutated_records(*changes):
    files = dict(records_plugin().files)
    for path, before, after in changes:
        assert before in files[path]
        files[path] = files[path].replace(before, after)
    return validate_plugin("group_records", files)


PAGE_FILE = "page/index.html"
NO_REVISION = ("main.py", b' or row["revision"] != revision', b"")
CLIENT_GUARD = (PAGE_FILE, b"    const data = JSON.parse(await dom.call('save', pending));", b"""
    if (pending.key) {
      const latest = JSON.parse(await dom.call('records', pending));
      if (latest.records.find(r => r.id === pending.key).revision !== pending.revision) {
        show({...latest, message: 'revision conflict'});
        return;
      }
    }
    const data = JSON.parse(await dom.call('save', pending));""")
ALLOW_READ_ARGS = ("main.py", b"def records():", b"def records(**kwargs):")
FIELD_SCHEMA = ", ".join(
    '{name="' + name + '", type=' + ('"text", limit=20}' if name in ("assignment", "confirmed")
                                     else '"money", limit=99999}')
    for name in RECORDS["records"]["fields"])
PICKER = ("plugin.toml", b'entry = "page/index.html"', (
    'uploads = true\nread = "records"\nsubmit = "save"\ncolumns = ["Person 1","Person 2"]\nfields = [' + FIELD_SCHEMA + ']').encode())


EXPENSES = {"scope": "group", "shared_state": True, "records": {
    "fields": ["item", "amount"], "list_total": "amount",
    "create": {"input": ["Tea", "3.50"], "values": ["Tea", "350"], "row": "item: Tea amount: 3.50 units"},
    "edit": {"input": ["Tea", "3.75"], "values": ["Tea", "375"], "row": "item: Tea amount: 3.75 units"},
    "other": {"input": ["Toast", "2.00"], "values": ["Toast", "200"], "row": "item: Toast amount: 2.00 units"},
}}


def expenses_plugin():
    root = FIXTURES / "expenses"
    return validate_plugin("group_expenses", {path.name: path.read_bytes() for path in root.iterdir()})


@needs_browser
@pytest.mark.parametrize("picker", [False, True])
def test_expense_list_accepts_decimal_input_and_keeps_cents(monkeypatch, picker):
    observed = []
    matches = acceptance.record_problem

    def observe(run, step, index, ids):
        observed.append((step["tab"], json.loads(run.texts[index])))
        return matches(run, step, index, ids)

    monkeypatch.setattr(acceptance, "record_problem", observe)
    request = EXPENSES
    if picker:
        cases = EXPENSES["records"]
        request = {**EXPENSES, "image_intake": "picker",
                   "records": {**cases, "create": {**cases["create"], "input": ["Tea", "3.5"]}}}
    spec = projects.check_page_spec(request)
    found = (accept(expenses_plugin(), spec=spec) if picker else
             measured_accept(expenses_plugin(), spec, opens=7, presses=8, confirms=6))
    assert found["result"] == acceptance.PASSED, found
    assert {"record_retry", "isolated", "money_list"} <= set(found["ran"])
    assert ("picker" in found["ran"]) == picker
    for tab, total, cases in (
        ("a", "3.50", ["create"]), ("a", "5.50", ["other", "create"]),
        ("a", "5.75", ["other", "edit"]), ("b", "5.75", ["other", "edit"]), ("c", "0.00", []),
    ):
        assert any(viewer == tab and view["total"] == f"List total (amount): {total} units"
                   and view["rows"] == [EXPENSES["records"][case]["row"] for case in cases]
                   for viewer, view in observed)


@needs_browser
@pytest.mark.parametrize("bad_value", ["3.5", "35"])
def test_expense_list_acceptance_rejects_wrong_scale(monkeypatch, bad_value):
    before = "const body = {tool:config.submit, args:snapshot};"
    after = f'snapshot.values[1] = "{bad_value}"; {before}'
    assert_expense_template_fails(monkeypatch, before, after, "record_scale")


@needs_browser
@pytest.mark.parametrize("before,after,reason", [
    ('decimal(data.total_cents)', 'decimal(data.total_cents === 550 ? 525 : data.total_cents)', "record_total"),
    ('data.records.forEach', 'data.records.reverse().forEach', "record"),
], ids=["wrong-total", "oldest-first"])
def test_expense_list_acceptance_rejects_broken_template(monkeypatch, before, after, reason):
    assert_expense_template_fails(monkeypatch, before, after, reason)


def assert_expense_template_fails(monkeypatch, before, after, reason):
    from dom.plugins import template

    assert before in template.SCRIPT
    script = template.SCRIPT.replace(before, after, 1)
    monkeypatch.setattr(template, "SCRIPT", script)
    monkeypatch.setattr(template, "SCRIPT_HASH", "sha256-" + base64.b64encode(hashlib.sha256(script.encode()).digest()).decode())
    found = accept(expenses_plugin(), spec=projects.check_page_spec(EXPENSES))
    assert (found["result"], found["reason"]) == (acceptance.FAILED, reason), found


def test_expense_total_field_comes_from_the_spec():
    spec = projects.check_page_spec(EXPENSES)
    assert projects.snapshot_page_spec({"page": spec}) == spec
    found = acceptance.requirement(records_plugin(PICKER), spec)
    assert (found["result"], found["reason"]) == (acceptance.FAILED, "record_total")
    with pytest.raises(projects.ProjectError, match="must name one of the fields"):
        projects.check_page_spec({**EXPENSES, "records": {**EXPENSES["records"], "list_total": "unknown"}})


@needs_browser
def test_legacy_template_accepts_cents_and_shows_per_record_footer(monkeypatch):
    observed = []
    matches = acceptance.record_problem

    def observe(run, step, index, ids):
        observed.append(json.loads(run.texts[index]))
        return matches(run, step, index, ids)

    monkeypatch.setattr(acceptance, "record_problem", observe)
    assert accept(records_plugin(PICKER), spec=RECORDS)["result"] == acceptance.PASSED
    assert any(view["rows"] == [RECORDS["records"]["create"]["row"]]
               and view["footers"] == ["Total: 2878 cents"] and view["total"] is None for view in observed)


@needs_browser
@pytest.mark.parametrize("changes,reason", [
    ([("main.py", b"rows.append(row)", b"rows[:] = [row]")], "record"),
    ([NO_REVISION, ALLOW_READ_ARGS, CLIENT_GUARD], "conflict"),
], ids=["overwrite", "client-only"])
def test_record_mutations(changes, reason):
    spec = RECORDS
    found = accept(mutated_records(*changes), spec=spec)
    assert (found["result"], found["reason"]) == ("failed", reason), found


@needs_browser
def test_record_picker_previews_and_saves_only_confirmed_fields():
    calls = []

    class Observed(LocalPlugins):
        def page_call(self, plugin, tool, args, storage):
            calls.append((tool, args))
            return super().page_call(plugin, tool, args, storage)

    found = accept(records_plugin(PICKER), plugins=Observed(), spec={**RECORDS, "image_intake": "picker"})
    assert found["result"] == "passed" and "picker" in found["ran"], found
    assert calls[-2] == ("records", {})
    assert calls[-1][0] == "save" and calls[-1][1]["values"] == BEFORE
    assert set(calls[-1][1]) == {"op", "key", "revision", "values"}
    # B's edit, Dom's independent stale submission and A's stale draft all target the same row and tool.
    edits = [args for tool, args in calls if tool == "save" and args["key"]]
    assert [args["values"] for args in edits] == [RECORDS["records"]["edit"]["values"], BEFORE, INCLUSIVE]
    assert len({args["key"] for args in edits}) == 1 and all(args["revision"] == 1 for args in edits)
    assert len({args["op"] for args in edits}) == 3


@needs_browser
def test_picker_on_stateless_page_checks_the_handler():
    spec = {"scope": "group", "shared_state": False, "image_intake": "picker"}
    files = dict(records_plugin(PICKER).files)
    files["plugin.toml"] = files["plugin.toml"].split(b"read =")[0] + b'title="Preview"\nscopes=["group"]\n'
    plugin = validate_plugin("group_records", files)
    assert accept(plugin, spec=spec)["ran"] == ["picker"]


@pytest.mark.parametrize("markup", [b"<script>throw Error()</script>", b"<input type=file>", b"<main ondrop=send()>"])
def test_acceptance_refuses_template_bypass(markup):
    plugin = records_plugin(PICKER)
    plugin.files[PAGE_FILE] = markup
    assert accept(plugin, spec={**RECORDS, "image_intake": "picker"})["reason"] == "picker"
    from dom.plugins import pages
    with pytest.raises(ValueError, match="template"):
        pages.frame_document(plugin)


@needs_browser
def test_expense_template_rejects_empty_values_with_exact_warning():
    from dom.plugins import tools

    records = EXPENSES["records"]
    original = {**EXPENSES, "image_intake": "picker", "records": {
        **records, "create": {**records["create"], "row": "Tea ($3.50)"},
        "reject": [{"values": ["Jam", ""], "message": "Please add a price"},
                   {"values": ["", "1.25"], "message": "An item is needed"}],
    }}
    spec = tools.draft_page_spec(original)
    assert spec["records"]["create"]["row"] == records["create"]["row"]
    assert original["records"]["create"]["row"] == "Tea ($3.50)"
    assert spec["records"]["reject"][0]["message"] == "Enter a value for amount."
    assert spec["records"]["reject"][1]["message"] == "Enter a value for item."
    assert accept(expenses_plugin(), spec=spec)["result"] == acceptance.PASSED
    # Keep exact matching after approval, including when the template disagrees.
    spec["records"]["reject"][0]["message"] = "Wrong warning"
    assert accept(expenses_plugin(), spec=spec)["reason"] == "record_warning"


def test_list_draft_checks_amount_scale_even_after_another_formatted_field():
    from dom import projects
    from dom.plugins import tools

    records = {**EXPENSES["records"], "fields": ["item", "fee", "amount"]}
    for key in ("create", "edit", "other"):
        case = records[key]
        records[key] = {**case, "input": [case["input"][0], "1.00", case["input"][1]],
                        "values": [case["values"][0], "100", case["values"][1]]}
    records["create"]["values"][-1] = "35"
    with pytest.raises(projects.ProjectError, match="whole-cent"):
        tools.draft_page_spec({**EXPENSES, "records": records})


def test_list_draft_keeps_every_field_in_order():
    from dom.plugins import tools

    records = {**EXPENSES["records"], "fields": ["item", "payer", "amount"]}
    for key in ("create", "edit", "other"):
        case = records[key]
        records[key] = {**case, "input": [case["input"][0], "Lee", case["input"][1]],
                        "values": [case["values"][0], "Lee", case["values"][1]]}
    draft = tools.draft_page_spec({**EXPENSES, "records": records})
    assert draft["records"]["create"]["row"] == "item: Tea payer: Lee amount: 3.50 units"


@needs_browser
def test_money_template_rejects_invalid_decimal_and_refreshes_a_bare_conflict():
    from dom.plugins import tools

    records = EXPENSES["records"]
    spec = tools.draft_page_spec({**EXPENSES, "image_intake": "picker", "records": {
        **records, "reject": [{"values": ["Apricot", "oops"], "message": "Some invented warning"}],
    }})
    files = dict(expenses_plugin().files)
    original = b'return response(data, message="revision conflict")'
    assert original in files["main.py"]
    files["main.py"] = files["main.py"].replace(original, b'return json.dumps({"message":"revision conflict"})')
    plugin = validate_plugin("group_expenses", files)
    result = accept(plugin, spec=spec)
    assert result["result"] == acceptance.PASSED, result
    assert spec["records"]["reject"][0]["message"] != "Some invented warning"


@needs_browser
def test_form_submit_is_silent_in_the_sandbox():
    # The frame allows scripts but not native form submission, even with preventDefault.
    original = b'<button id="save">Save</button>'
    form = b'<form id="form"><button type="submit" id="save">Save</button></form>'
    plugin = mutated_records(
        (PAGE_FILE, original, form),
        (PAGE_FILE, b"document.querySelector('#save').onclick = async () => {",
         b"document.querySelector('#form').onsubmit = async e => { e.preventDefault();"),
    )
    found = accept(plugin, spec=RECORDS)
    assert found["reason"] == "record_silent"
    assert "click" in acceptance.problem(found)


def test_plain_examples_explain_how_to_correct_unexpected_input():
    case = RECORDS["records"]["create"]
    records = {**RECORDS["records"], "create": {**case, "input": case["values"]}}
    with pytest.raises(projects.ProjectError, match="omit input"):
        projects.check_records(records)


def prioritized(value):
    first = {"field": "assignment", "value": value}
    return projects.check_page_spec({**RECORDS, "records": {**RECORDS["records"], "show_first": first}})


@pytest.mark.parametrize("value", ["both", "second"])
@needs_browser
def test_display_priority_keeps_storage_order_and_rejects_an_unsorted_page(value):
    spec = prioritized(value)
    assert projects.snapshot_page_spec({"page": spec}) == spec
    assert f"assignment = {value} first" in projects.page_spec_words(spec)
    assert accept(records_plugin(), spec=spec)["reason"] == "record_order"
    before = b"for (const row of data.records)"
    after = (b"const priority = r => r.values[3] === '" + value.encode() +
             b"'; for (const row of data.records.slice().sort((a,b) => priority(b) - priority(a)))")
    assert accept(records_plugin(("page/index.html", before, after)), spec=spec)["result"] == "passed"
    if value == "both":
        # Both viewers must edit the original row even when it starts in second place.
        records = spec["records"]
        swapped = projects.check_page_spec({**spec, "records": {
            **records, "create": records["edit"], "edit": records["create"],
        }})
        assert accept(records_plugin(("page/index.html", before, after)), spec=swapped)["result"] == "passed"


def test_only_demonstrable_custom_record_priorities_are_accepted():
    for priority in [{"field": "confirmed", "value": "yes"}, {"field": "assignment", "value": "none"},
                     {"field": "missing", "value": "both"}, {"field": "assignment"}, None]:
        with pytest.raises(projects.ProjectError):
            projects.check_page_spec({**RECORDS, "records": {**RECORDS["records"], "show_first": priority}})
    with pytest.raises(projects.ProjectError):
        projects.check_page_spec({**prioritized("both"), "image_intake": "picker"})


ASSIGNMENT = {"field": "assignment", "options": ["both", "first", "second"]}


def choice_spec(*choices):
    return projects.check_page_spec({**RECORDS, "records": {**RECORDS["records"], "choices": list(choices)}})


def test_fixed_choices_are_explicit_and_compatible_with_the_examples():
    spec = choice_spec(ASSIGNMENT)
    assert projects.snapshot_page_spec({"page": spec}) == spec
    assert "assignment (both, first, second)" in projects.page_spec_words(spec)
    assert projects.with_priority(spec, {"field": "assignment", "value": "second"})["records"]["choices"] == [ASSIGNMENT]
    for bad in [[], [None], [ASSIGNMENT, ASSIGNMENT], [dict(ASSIGNMENT, field="unknown")],
                *[[dict(ASSIGNMENT, options=items)] for items in (
                    ["both"], ["both", "second", ""], ["both", "Both", "second"],
                    ["both", "first"], ["both", "second", 42], ["both", " second"])]]:
        with pytest.raises(projects.ProjectError):
            choice_spec(*bad)
    with pytest.raises(projects.ProjectError):
        projects.check_page_spec({**spec, "image_intake": "picker"})


def choice_plugin(mode):
    options = b"""document.createElement(name === 'assignment' ? 'select' : 'input');
  if (name === 'assignment') {
    for (const value of ['both', 'first', 'second']) input.add(new Option(value, value));
  }"""
    if mode == "missing":
        options = options.replace(b"'first', ", b"")
    if mode == "disabled":
        options += b"\n  if (input.options) input.options[1].disabled = true;"
    if mode == "wrong_label":
        options = options.replace(b"Option(value,", b"Option('other',")
    changes = [] if mode == "text" else [(PAGE_FILE, b"document.createElement('input');", options)]
    guard = b'    if assignment not in ("first", "second", "both"):\n        return "pick an assignment"\n'
    if mode == "bad_save":
        guard = guard.replace(b'return "pick an assignment"', b'assignment = "first"')
    if mode == "bad_edit":
        changes.append(("main.py", b"    result = amounts(values)", b"""    if key and values[3] == "BOTH":
        values[3] = "both"
    result = amounts(values)"""))
    changes.append(("main.py", b"    if confirmed", guard + b"    if confirmed"))
    return mutated_records(*changes)


@needs_browser
@pytest.mark.parametrize("mode", ["ok", "text", "missing", "disabled", "wrong_label", "bad_save", "bad_edit"])
def test_choice_requires_the_approved_dropdown_and_a_checked_save(mode):
    spec = choice_spec(ASSIGNMENT)
    found = accept(choice_plugin(mode), spec=spec)
    if mode == "ok":
        assert found["result"] == "passed" and "record_choice" in found["ran"], found
    else:
        assert (found["result"], found["reason"]) == ("failed", "record_choice"), found


def test_choice_checks_follow_the_observed_create_and_edit_tools():
    records = choice_spec(ASSIGNMENT)["records"]
    run = acceptance.Run(dropped_call=("add", {"op": "old", "key": "", "revision": 0}),
                         edit_tool="update", saves={3: {"key": "row", "op": "edit", "revision": 1}})
    (add, created), (update, edited) = acceptance.invalid_choices(records, run, 3)
    assert (add, created["key"], created["revision"]) == ("add", "", 0)
    assert (update, edited["key"], edited["revision"]) == ("update", "row", 2)
    assert created["values"][3] not in ASSIGNMENT["options"]
    assert edited["values"][3] == "BOTH"
    assert len({"old", "edit", created["op"], edited["op"]}) == 4


@needs_browser
def test_generated_money_draft_passes_real_page_acceptance():
    from dom.plugins.tools import draft_page_spec

    page = draft_page_spec({"scope": "group", "shared_state": True,
                            "records": {"fields": ["item", "amount"], "list_total": "amount"}})
    found = accept(expenses_plugin(), spec=page)
    assert found["result"] == acceptance.PASSED, found
    assert {"record_retry", "isolated", "money_list"} <= set(found["ran"])
