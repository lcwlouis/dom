import base64
import json
import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest

from dom.plugins import runner
from dom.plugins.manifest import Manifest, read_plugin
from dom.plugins.runner import PluginError, PluginRunner, PluginsUnavailable
from test_plugins import MANIFEST, write_plugin


BOOTSTRAP = 'import runpy, sys; sys.path.append("/plugin"); runpy.run_path("/plugin/main.py", run_name="__main__")'


def test_exact_arguments(monkeypatch):
    prefix = Path("/home/example/.local/share/uv/python/cpython-3.12")
    executable = prefix / "bin/python3.12"
    venv = Path("/home/example/dom/releases/example/.venv/bin/python")
    monkeypatch.setattr(Path, "resolve", lambda path: executable if path == venv else path)
    monkeypatch.setattr(sys, "executable", str(venv))
    monkeypatch.setattr(sys, "base_prefix", str(prefix))
    monkeypatch.setattr(Path, "exists", lambda path: True)
    manifest = Manifest.parse(MANIFEST)
    command = PluginRunner(home=Path("/srv/dom-home")).arguments(Path("/sample/convert"), manifest, filter_fd=3)
    expected = [
        "/usr/bin/bwrap", "--unshare-all", "--unshare-user",
        "--unshare-cgroup", "--die-with-parent", "--new-session", "--clearenv", "--setenv", "PATH", "/usr/bin:/bin",
        "--ro-bind", "/usr", "/usr", "--ro-bind", "/lib", "/lib",
        "--ro-bind", "/lib64", "/lib64", "--ro-bind", "/bin", "/bin",
        "--ro-bind", "/etc/alternatives", "/etc/alternatives",
        "--ro-bind", str(prefix), str(prefix), "--ro-bind", "/sample/convert", "/plugin",
        "--size", str(8 * 1024 * 1024), "--tmpfs", "/tmp", "--proc", "/proc", "--dev", "/dev", "--chdir", "/plugin",
        "--disable-userns", "--assert-userns-disabled", "--cap-drop", "ALL", "--seccomp", "3", "--",
        "/usr/bin/prlimit", f"--as={64 * 1024 * 1024}", "--cpu=10", "--fsize=1048576", "--nofile=32", "--core=0",
        "--", str(executable),
        "-I", "-S", "-c", BOOTSTRAP,
    ]
    assert command == expected


@pytest.mark.parametrize("payload", [
    b'{"ok":true,"result":null}\n', b'{"ok":0,"error":"failed"}\n', b'{"ok":true,"result":"ok"}',
    b'{"ok":true,"result":"ok"}\n\n', b'junk\n', b'[]\n', b'\xff\n',
])
def test_protocol_invalid(payload):
    with pytest.raises(PluginError, match="protocol"):
        runner.parse_output(payload)


def test_protocol_success_and_plugin_error():
    assert runner.parse_output(b'{"ok":true,"result":"done"}\n') == "done"
    with pytest.raises(PluginError, match="problem"):
        runner.parse_output(b'{"ok":false,"error":"problem"}\n')


def test_output_cap_during_read():
    process = subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.stdout.write('x' * 65536)"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, start_new_session=True,
    )
    with pytest.raises(PluginError, match="16 KB"):
        runner.exchange(process, b"{}\n", 5)
    assert process.returncode is not None


def storage_exchange(payload, saved):
    process = subprocess.Popen(
        [sys.executable, "-c", "import base64, sys; sys.stdout.buffer.write(base64.b64decode(sys.argv[1]))",
         base64.b64encode(payload).decode()],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, start_new_session=True,
    )
    return runner.exchange(process, b"{}\n", 5, save_storage=saved.append)


def test_host_accepts_a_full_utf8_storage_blob_with_an_independent_result_limit():
    state = ('"' + "é" * (runner.MAX_STORAGE // 2 - 1) + '"').encode()
    saved = []
    assert storage_exchange(b'{"ok":true,"result":"ok"}\n' + state + b"\n", saved) == "ok"
    assert saved == [state.decode()]


@pytest.mark.parametrize(("payload", "error"), [
    (b'{"ok":true,"result":"ok"}\nNaN\n', "valid JSON"),
    (b'{"ok":true,"result":"ok"}\n{"x":NaN,"x":2}\n', "valid JSON"),
    (b'{"ok":true,"result":"ok"}\n"\\ud800"\n', "valid JSON"),
    (b'{"ok":true,"result":"ok"}\n' + b"[" * 101 + b"0" + b"]" * 101 + b"\n", "100 nested"),
    (b'{"ok":true,"result":"ok"}\nnull\nnull\n', "storage response"),
    (b'{"ok":true,"result":"ok"}\n"' + b"x" * runner.MAX_STORAGE + b'"\n', "storage exceeded 64 KB"),
    (b'{"ok":true,"result":"' + b"x" * runner.MAX_OUTPUT + b'"}\nnull\n', "output exceeded 16 KB"),
    (b'{"ok":false,"error":"failed"}\nnull\n', "failed"),
])
def test_invalid_storage_exchange_cannot_write(payload, error):
    saved = []
    with pytest.raises(PluginError, match=error):
        storage_exchange(payload, saved)
    assert saved == []


def test_timeout_kills_process_group(monkeypatch):
    class FakeProcess:
        pid = 100
        stdin = stdout = None
        returncode = None

        def wait(self, timeout=None):
            if timeout is not None:
                raise subprocess.TimeoutExpired("plugin", timeout)
            self.returncode = -signal.SIGKILL

        def poll(self):
            return self.returncode

    kills = []
    monkeypatch.setattr(os, "killpg", lambda pid, sig: kills.append((pid, sig)))
    with pytest.raises(PluginError, match="timed out"):
        runner.exchange(FakeProcess(), b"{}", 1)
    assert kills == [(100, signal.SIGKILL)]


@pytest.mark.parametrize(("platform", "exists"), [("darwin", True), ("linux", False)])
def test_unavailable(monkeypatch, tmp_path, platform, exists):
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(Path, "is_file", lambda path: exists)
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: pytest.fail("started a process"))
    instance = PluginRunner(home=tmp_path)
    assert instance.self_test() is False
    assert "Linux" in instance.last_failure and "bubblewrap" in instance.last_failure
    with pytest.raises(PluginsUnavailable):
        instance.run(tmp_path / "convert", "length", {}, Manifest.parse(MANIFEST), approved_hash="0" * 64)


def test_failed_self_test_is_cached(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(Path, "is_file", lambda path: True)
    checks = []

    def failed(self):
        checks.append(1)
        raise PluginError("sandbox failed")

    monkeypatch.setattr(PluginRunner, "_probe", failed)
    for _ in range(2):
        assert not PluginRunner(home=tmp_path).self_test()
    assert checks == [1]


def test_failed_self_test_is_retried_after_five_minutes_and_success_is_kept(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(Path, "is_file", lambda path: True)
    clock = [1000.0]
    monkeypatch.setattr(runner, "monotonic", lambda: clock[0])
    outcomes = iter(["offline probe: fork allowed", ""])
    probes = []

    def probe(self):
        probes.append(clock[0])
        return next(outcomes)

    monkeypatch.setattr(PluginRunner, "_probe", probe)
    instance = PluginRunner(home=tmp_path)
    assert not instance.self_test()
    assert instance.last_failure == "offline probe: fork allowed"
    clock[0] += 299
    assert not instance.self_test() and len(probes) == 1
    clock[0] += 2
    assert instance.self_test() and len(probes) == 2
    assert instance.last_failure is None
    clock[0] += 30 * 24 * 3600
    assert instance.self_test() and len(probes) == 2




def test_probe_checks_offline_only(monkeypatch, tmp_path):
    calls = []

    def execute(self, snapshot, request, network, structured=False):
        calls.append((snapshot.manifest.network, network, json.loads(request)["args"]["network"]))
        return "ok"

    monkeypatch.setattr(PluginRunner, "_execute", execute)
    assert PluginRunner(home=tmp_path)._probe() == ""
    assert calls == [(False, False, False)]  # Bubblewrap never runs online, so there is no online probe
    monkeypatch.setattr(PluginRunner, "_execute", lambda self, s, r, network: "fork allowed")
    assert PluginRunner(home=tmp_path)._probe() == "offline probe: fork allowed"


class Online(PluginRunner):
    """The container runner's place on a Bubblewrap host: records what it is handed."""

    def __init__(self, home, ready=True):
        super().__init__(home=home)
        self.online = self
        self.ready = ready
        self.calls = []

    def self_test(self):
        self.last_failure = None if self.ready else "the plugin network reaches the LAN"
        return self.ready

    def run_request(self, plugin_dir, request, manifest, *, approved_hash, chat=None):
        self.calls.append(("run", request, manifest.name, approved_hash, chat))
        return "online"

    def trial(self, snapshot, sample, *, network=False):
        self.calls.append(("trial", sample, network))
        return {"online": True}


def test_a_network_plugin_runs_in_the_online_runner_and_an_offline_one_in_bubblewrap(monkeypatch, tmp_path):
    offline_folder = write_plugin(tmp_path / "offline")
    offline = read_plugin(offline_folder)
    network_folder = write_plugin(tmp_path / "network", MANIFEST.replace('version = "1"', 'version = "1"\nnetwork = true'))
    network = read_plugin(network_folder)
    bubblewrap = []
    monkeypatch.setattr(PluginRunner, "self_test", lambda self: True)
    monkeypatch.setattr(PluginRunner, "_execute_locked",
                        lambda self, snapshot, request, net, structured=False: bubblewrap.append(net) or "bubblewrap")
    instance = PluginRunner(home=tmp_path)
    instance.online = Online(tmp_path)
    assert instance.run(offline_folder, "length", {}, offline.manifest, approved_hash=offline.hash) == "bubblewrap"
    assert instance.run(network_folder, "length", {"a": 1}, network.manifest, approved_hash=network.hash,
                        chat=-5) == "online"
    assert instance.trial(network, {"tool": "length", "args": {}}, network=True) == {"online": True}
    # A network plugin's offline trial is no network call: it stays in Bubblewrap, offline.
    monkeypatch.setattr(PluginRunner, "_execute_locked",
                        lambda self, snapshot, request, net, structured=False: bubblewrap.append(net) or {"ok": 1})
    assert instance.trial(network, {"tool": "length", "args": {}}) == {"ok": 1}
    assert bubblewrap == [False, False]
    assert instance.online.calls == [
        ("run", {"tool": "length", "args": {"a": 1}}, network.manifest.name, network.hash, -5),
        ("trial", {"tool": "length", "args": {}}, True),
    ]


def test_without_an_online_runner_a_network_plugin_is_unavailable_never_on_the_host_network(monkeypatch, tmp_path):
    folder = write_plugin(tmp_path, MANIFEST.replace('version = "1"', 'version = "1"\nnetwork = true'))
    plugin = read_plugin(folder)
    monkeypatch.setattr(PluginRunner, "self_test", lambda self: True)
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("ran on the host network"))
    instance = PluginRunner(home=tmp_path)
    assert instance.online is None
    for call in (lambda: instance.run(folder, "length", {}, plugin.manifest, approved_hash=plugin.hash),
                 lambda: instance.trial(plugin, {"tool": "length", "args": {}}, network=True)):
        with pytest.raises(PluginsUnavailable, match="Docker") as raised:
            call()
        assert "Network plugins" in str(raised.value)
    instance.online = Online(tmp_path, ready=False)
    with pytest.raises(PluginsUnavailable, match="reaches the LAN"):
        instance.run(folder, "length", {}, plugin.manifest, approved_hash=plugin.hash)
    assert instance.online.calls == []
    # Bubblewrap itself refuses an online call, whoever asks: it has no network of its own to give.
    with pytest.raises(PluginsUnavailable, match="Network plugins"):
        instance._execute(plugin, b"{}\n", True)


def test_run_only_passes_requested_arguments_and_revalidates_pin(monkeypatch, tmp_path):
    folder = write_plugin(tmp_path)
    plugin = read_plugin(folder)
    calls = []
    monkeypatch.setattr(PluginRunner, "self_test", lambda self: True)

    def execute(self, snapshot, request, net, structured=False):
        calls.append((snapshot.hash, json.loads(request), net))
        return "converted"

    monkeypatch.setattr(PluginRunner, "_execute_locked", execute)
    instance = PluginRunner(home=tmp_path)
    assert instance.run(folder, "length", {"amount": 2}, plugin.manifest, approved_hash=plugin.hash) == "converted"
    assert calls == [(plugin.hash, {"tool": "length", "args": {"amount": 2}}, False)]
    (folder / "main.py").write_text("print('changed')\n")
    with pytest.raises(PluginError, match="changed"):
        instance.run(folder, "length", {}, plugin.manifest, approved_hash=plugin.hash)


def test_the_approved_hash_and_home_are_required(monkeypatch, tmp_path):
    folder = write_plugin(tmp_path)
    plugin = read_plugin(folder)
    monkeypatch.setattr(PluginRunner, "self_test", lambda self: True)
    monkeypatch.setattr(PluginRunner, "_execute_locked", lambda self, snapshot, request, net, structured=False: str(net))
    instance = PluginRunner(home=tmp_path)
    with pytest.raises(TypeError):
        instance.run(folder, "length", {}, plugin.manifest)
    with pytest.raises(TypeError):
        PluginRunner()
    with pytest.raises(PluginError, match="changed"):
        instance.run(folder, "length", {}, plugin.manifest, approved_hash="0" * 64)
    assert instance.run(folder, "length", {}, plugin.manifest, approved_hash=plugin.hash) == "False"


@pytest.mark.skipif(
    sys.platform != "linux" or not Path("/usr/bin/bwrap").is_file(),
    reason="requires Linux and /usr/bin/bwrap",
)
def test_real_sandbox_refuses_home_reads_and_sockets(tmp_path):
    home = tmp_path / "home"
    folder = write_plugin(home)
    secret = home / "private" / "secret"
    secret.parent.mkdir()
    secret.write_text("private")
    (folder / "main.py").write_text("""
import os
import socket
from _dom import run, tool

@tool
def length(path):
    assert os.environ.get("DOM_HOME") is None
    try:
        with open(path):
            return "readable"
    except OSError:
        pass
    try:
        with socket.socket():
            return "socket opened"
    except OSError:
        return "isolated"

run()
""")
    plugin = read_plugin(folder)
    instance = PluginRunner(home=home)
    assert instance.self_test()
    assert instance.run(folder, "length", {"path": str(secret)}, plugin.manifest, approved_hash=plugin.hash) == "isolated"


def test_busy_sandbox_is_refused_instead_of_queued(monkeypatch, tmp_path):
    folder = write_plugin(tmp_path)
    plugin = read_plugin(folder)
    monkeypatch.setattr(PluginRunner, "self_test", lambda self: True)
    monkeypatch.setattr(PluginRunner, "_execute_locked", lambda *a: pytest.fail("ran while busy"))
    with runner._PROCESS:
        with pytest.raises(PluginError, match="plugin busy, try again"):
            PluginRunner(home=tmp_path).run(folder, "length", {}, plugin.manifest, approved_hash=plugin.hash)


_STAGED_CALLS = {
    "trial": (lambda instance, plugin: instance.trial(plugin, {"tool": "length", "args": {}}),
              "Could not start the plugin test."),
    "page_call": (lambda instance, plugin: instance.page_call(plugin, "length", {}), "Could not start the plugin."),
}


@pytest.mark.parametrize("entry", _STAGED_CALLS)
def test_busy_sandbox_refuses_a_staged_plugin_and_keeps_the_other_calls_lock(monkeypatch, tmp_path, entry):
    plugin = read_plugin(write_plugin(tmp_path))
    monkeypatch.setattr(PluginRunner, "self_test", lambda self: True)
    monkeypatch.setattr(PluginRunner, "_execute_locked", lambda *a, **k: pytest.fail("ran while busy"))
    with runner._PROCESS:
        with pytest.raises(runner.PluginBusy, match="plugin busy, try again"):
            _STAGED_CALLS[entry][0](PluginRunner(home=tmp_path), plugin)
        assert runner._PROCESS.locked()


@pytest.mark.parametrize("entry", _STAGED_CALLS)
def test_a_staged_plugin_that_cannot_start_releases_the_sandbox(monkeypatch, tmp_path, entry):
    plugin = read_plugin(write_plugin(tmp_path))
    monkeypatch.setattr(PluginRunner, "self_test", lambda self: True)

    def cannot_start(*args, **kwargs):
        assert runner._PROCESS.locked()
        raise OSError("no sandbox")

    monkeypatch.setattr(PluginRunner, "_execute_locked", cannot_start)
    call, message = _STAGED_CALLS[entry]
    with pytest.raises(PluginError) as refused:
        call(PluginRunner(home=tmp_path), plugin)
    assert str(refused.value) == message
    assert not runner._PROCESS.locked()


async def test_storage_plugin_preserves_plugins_unavailable(monkeypatch, tmp_path):
    from dom.store.store import Store

    folder = write_plugin(tmp_path, MANIFEST.replace('version = "1"', 'version = "1"\nstorage = true'))
    plugin = read_plugin(folder)
    store = Store(tmp_path / "home", owner_id=1)
    try:
        await store.stage_plugins([(plugin.manifest.name, plugin.hash, '{"storage": true}')])
        await store.set_plugin_status(plugin.manifest.name, plugin.hash, "approved")
        instance = PluginRunner(home=tmp_path / "home", store=store)
        monkeypatch.setattr(instance, "self_test", lambda: True)

        def lost_image(*args, **kwargs):
            raise PluginsUnavailable("The plugin image is missing; Dom fetches it again on the next call.")

        monkeypatch.setattr(instance, "_execute_locked", lost_image)
        with pytest.raises(PluginsUnavailable, match="plugin image is missing"):
            instance.run(folder, "length", {}, plugin.manifest, approved_hash=plugin.hash)
    finally:
        store.close()
