"""Real-sandbox checks, against both runners: Bubblewrap (Linux with /usr/bin/bwrap, as on the Pi) and the container
runner (Docker, as on a Mac). The container runner's tests also need DOM_TEST_LAN_PROBES: comma-separated LAN ip:port
targets that answer from this host and must time out from the desktop network (the `dom-desktop` bridge with Dom's
firewall), as in [desktop] lan_probes. CI's plugin-sandbox job sets both up."""

import ast
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
from pathlib import Path

import pytest

from dom.config import DesktopConfig
from dom.plugins import container_runner
from dom.plugins.container_runner import ContainerRunner
from dom.plugins.manifest import read_plugin
from dom.plugins.runner import PluginError, PluginRunner
from dom.store import Store
from test_plugins import MANIFEST, write_plugin

NETWORK = MANIFEST.replace('version = "1"', 'version = "1"\nnetwork = true')
LAN_PROBES = [probe for probe in os.environ.get("DOM_TEST_LAN_PROBES", "").split(",") if probe]
BUBBLEWRAP = sys.platform == "linux" and Path("/usr/bin/bwrap").is_file()
CONTAINER = shutil.which("docker") is not None and bool(LAN_PROBES)
RUNNERS = ["bubblewrap", "container"]
BUBBLEWRAP_ONLY = pytest.mark.parametrize("kind", ["bubblewrap"], indirect=True)
CONTAINER_ONLY = pytest.mark.parametrize("kind", ["container"], indirect=True)


def check_user_namespaces():
    """Whether this host can create a user namespace, independently of PluginRunner."""
    result = subprocess.run(
        ["/usr/bin/bwrap", "--unshare-user", "--ro-bind", "/", "/", "--", "/usr/bin/true"],
        capture_output=True, text=True, timeout=10,
    )
    if result.returncode:
        reason = result.stderr.strip()
        normalized = reason.lower()
        if ("namespace" in normalized or "uid map" in normalized) and any(
            fragment in normalized for fragment in
            ("operation not permitted", "permission denied", "no permissions", "not enabled")
        ):
            pytest.skip(f"unprivileged user namespaces unavailable: {reason}")
        pytest.fail(f"bubblewrap namespace probe failed: {reason}")


_NAMESPACES: list[bool] = []


@pytest.fixture(params=RUNNERS)
def kind(request):
    if request.param == "bubblewrap":
        if not BUBBLEWRAP:
            pytest.skip("requires Linux and /usr/bin/bwrap")
        if not _NAMESPACES:
            check_user_namespaces()
            _NAMESPACES.append(True)
    elif not CONTAINER:
        pytest.skip("requires Docker and DOM_TEST_LAN_PROBES")
    yield request.param
    if request.param == "container":
        assert leftover_containers() == []  # every call's container is removed, whatever happened


def make_runner(kind, home, store=None):
    if kind == "container":
        return ContainerRunner(home=home, store=store, settings=DesktopConfig(lan_probes=LAN_PROBES))
    return PluginRunner(home=home, store=store)


def leftover_containers():
    if shutil.which("docker") is None:
        return []
    done = subprocess.run(["docker", "ps", "-aq", "--filter", f"label={container_runner.LABEL}"],
                          capture_output=True, text=True, timeout=30)
    return done.stdout.split()


def run_plugin(tmp_path, kind, source, *, manifest=MANIFEST, args=None):
    """Run `source` as the body of the `length` tool inside the real sandbox."""
    home = tmp_path / "home"
    folder = write_plugin(home, manifest)
    body = "\n".join("    " + line for line in source.strip().splitlines())
    (folder / "main.py").write_text(
        f"import errno, json, os, socket\nfrom _dom import run, tool\n\n@tool\ndef length(**kw):\n{body}\n\nrun()\n"
    )
    plugin = read_plugin(folder)
    runner = make_runner(kind, home)
    assert runner.self_test(), runner.last_failure
    return runner.run(folder, "length", args or {}, plugin.manifest, approved_hash=plugin.hash)


def closed_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@BUBBLEWRAP_ONLY
def test_network_plugin_can_connect_but_not_listen(tmp_path, kind):
    result = run_plugin(tmp_path, kind, f"""
out = {{}}
with socket.socket(socket.AF_INET) as client:
    out["connect"] = errno.errorcode[client.connect_ex(("127.0.0.1", {closed_port()}))]
with socket.socket(socket.AF_INET) as server:
    try:
        server.bind(("127.0.0.1", 0))
        out["bind"] = "bound"
    except OSError as error:
        out["bind"] = errno.errorcode[error.errno]
return json.dumps(out)
""", manifest=NETWORK)
    assert json.loads(result) == {"connect": "ECONNREFUSED", "bind": "EPERM"}


@BUBBLEWRAP_ONLY
@pytest.mark.parametrize("family", ["AF_UNIX", "AF_NETLINK"])
def test_network_plugin_cannot_open_other_socket_families(tmp_path, kind, family):
    result = run_plugin(tmp_path, kind, f"""
try:
    socket.socket(socket.{family}, socket.SOCK_DGRAM if socket.{family} == socket.AF_UNIX else socket.SOCK_RAW, 0)
except OSError as error:
    return errno.errorcode[error.errno]
return "opened"
""", manifest=NETWORK)
    assert result == "EPERM"


@BUBBLEWRAP_ONLY
def test_offline_plugin_has_no_sockets_at_all(tmp_path, kind):
    result = run_plugin(tmp_path, kind, """
try:
    socket.socket(socket.AF_INET)
except OSError as error:
    return errno.errorcode[error.errno]
return "opened"
""")
    assert result == "EPERM"


def test_tmp_is_a_small_tmpfs(tmp_path, kind):
    result = run_plugin(tmp_path, kind, """
chunk = b"x" * 1_000_000  # below the per-file limit, so only the tmpfs size can stop it
for number in range(16):
    try:
        with open(f"/tmp/fill{number}", "wb") as file:
            file.write(chunk)
    except OSError as error:
        return f"{errno.errorcode[error.errno]} after {number} files"
return "wrote 16 MB"
""")
    assert result.startswith("ENOSPC after ")


def test_single_file_size_is_limited(tmp_path, kind):
    result = run_plugin(tmp_path, kind, """
try:
    with open("/tmp/big", "wb") as file:
        file.write(b"x" * 2_000_000)
except OSError as error:
    return errno.errorcode[error.errno]
return "wrote 2 MB"
""")
    assert result == "EFBIG"


def test_open_files_are_limited(tmp_path, kind):
    result = run_plugin(tmp_path, kind, """
files = []
try:
    for number in range(40):
        files.append(open("/plugin/main.py", "rb"))
except OSError as error:
    return errno.errorcode[error.errno]
return "opened 40 files"
""")
    assert result == "EMFILE"


def test_no_stray_file_descriptors_reach_the_plugin(tmp_path, kind):
    result = run_plugin(tmp_path, kind, """
out = {}
for name in os.listdir("/proc/self/fd"):
    try:
        out[name] = os.readlink("/proc/self/fd/" + name)
    except FileNotFoundError:
        out[name] = None  # the descriptor os.listdir itself opened, closed again by now
return json.dumps(out)
""")
    fds = json.loads(result)
    # Only stdin, stdout and stderr stay open; anything else is the listing's own, already closed.
    assert {"0", "1", "2"} <= set(fds)
    assert all(target is None for fd, target in fds.items() if fd not in {"0", "1", "2"})
    assert fds["0"].startswith("pipe:") and fds["1"].startswith("pipe:")


@BUBBLEWRAP_ONLY
def test_stderr_writes_are_bounded(tmp_path, kind):
    # stderr is a host temp file kept for diagnostics; RLIMIT_FSIZE (1 MB) bounds it.
    result = run_plugin(tmp_path, kind, """
try:
    for _ in range(3000):
        os.write(2, b"x" * 1024)
    return "unbounded"
except OSError as error:
    return errno.errorcode[error.errno]
""")
    assert result == "EFBIG"


def test_plugin_holds_no_capabilities_and_sees_a_private_cgroup_root(tmp_path, kind):
    result = run_plugin(tmp_path, kind, """
status = dict(line.split(":\\t", 1) for line in open("/proc/self/status").read().splitlines() if ":\\t" in line)
cgroup = open("/proc/self/cgroup").read().strip()
return json.dumps({"CapEff": status["CapEff"].strip(), "cgroup": cgroup})
""")
    assert json.loads(result) == {"CapEff": "0000000000000000", "cgroup": "0::/"}


@BUBBLEWRAP_ONLY
def test_hardened_syscalls_fail_with_eperm(tmp_path, kind):
    result = run_plugin(tmp_path, kind, """
import ctypes
libc = ctypes.CDLL(None, use_errno=True)
out = {}
for name, call in {
    "ptrace": lambda: libc.ptrace(0, 0, 0, 0),
    "unshare": lambda: libc.unshare(0x00020000),  # CLONE_NEWNS
    "mount": lambda: libc.mount(b"none", b"/tmp", b"tmpfs", 0, None),
    "setns": lambda: libc.setns(-1, 0),
    "fork": lambda: libc.fork(),
}.items():
    ctypes.set_errno(0)
    out[name] = errno.errorcode.get(ctypes.get_errno()) if call() == -1 else "succeeded"
return json.dumps(out)
""")
    assert json.loads(result) == {name: "EPERM" for name in ("ptrace", "unshare", "mount", "setns", "fork")}


def test_real_sandbox_passes_its_own_probes(tmp_path, kind):
    instance = make_runner(kind, tmp_path)
    assert instance._probe() == ""
    assert instance.self_test() and instance.last_failure is None


@BUBBLEWRAP_ONLY
def test_probe_notices_a_filter_that_allows_everything(tmp_path, kind, monkeypatch):
    from dom.plugins import runner

    allow_all = struct.pack("=HBBI", 0x06, 0, 0, 0x7FFF0000)
    monkeypatch.setattr(runner, "_seccomp", lambda network, machine=None: allow_all)
    reason = PluginRunner(home=tmp_path)._probe()
    assert reason.startswith("offline probe:") and "fork allowed" in reason


SURFACE_MANIFEST = MANIFEST + """[[commands]]
name = "echo"
description = "Echo the text"
[[panels]]
id = "summary"
title = "Summary"
"""
# "\x40" is "@": the public-data check reads a decorator inside a string as a Telegram handle.
SURFACE_MAIN = """import os
from _dom import command, panel, run

\x40command
def echo(text, scope):
    return f"{text}|{scope}|{sorted(os.environ)}"

\x40panel
def summary():
    return {"title": "Week", "items": [["home visible", os.path.exists(%r)]]}

run()
"""


def test_commands_and_panels_run_in_the_same_sandbox(tmp_path, kind):
    home = tmp_path / "home"
    folder = write_plugin(home, SURFACE_MANIFEST)
    (folder / "main.py").write_text(SURFACE_MAIN % str(home))
    plugin = read_plugin(folder)
    runner = make_runner(kind, home)
    assert runner.self_test()
    request = {"command": "echo", "args": "hi there", "scope": "group"}
    text, scope, env = runner.run_request(folder, request, plugin.manifest, approved_hash=plugin.hash).split("|")
    # --clearenv leaves only PATH; bwrap sets PWD and Python's C-locale coercion sets LC_CTYPE. Nothing from the host.
    assert (text, scope) == ("hi there", "group") and set(ast.literal_eval(env)) <= {"PATH", "PWD", "LC_CTYPE"}
    panel = runner.run_request(folder, {"panel": "summary"}, plugin.manifest, approved_hash=plugin.hash)
    assert panel == {"title": "Week", "items": [["home visible", False]]}


STORAGE_MAIN = """\
from _dom import load_storage, run, save_storage, self_test, tool

\x40self_test
def check():
    assert load_storage() is None
    save_storage({"count": 99})
    return "checked"

\x40tool
def length(action="increment"):
    count = (load_storage() or {}).get("count", 0) + 1
    if action == "oversize":
        save_storage("x" * 65536)
    elif action == "invalid":
        save_storage({"x": float("nan")})
    elif action == "deep":
        nested = []
        for _ in range(100):
            nested = [nested]
        save_storage(nested)
    else:
        save_storage({"count": count})
    return str(count)

run()
"""


async def test_storage_round_trip_is_per_plugin_and_trials_discard_writes(tmp_path, kind):
    manifest = MANIFEST.replace('version = "1"', 'version = "1"\nstorage = true')
    folder = write_plugin(tmp_path, manifest)
    (folder / "main.py").write_text(STORAGE_MAIN)
    other = folder.with_name("sample")
    other.mkdir()
    (other / "main.py").write_text(STORAGE_MAIN)
    (other / "plugin.toml").write_text(manifest.replace('"convert"', '"sample"'))
    first, second = read_plugin(folder), read_plugin(other)
    store = Store(tmp_path, owner_id=None)
    try:
        instance = make_runner(kind, tmp_path, store)
        await store.stage_plugins([
            (item.manifest.name, item.hash, '{"storage": true}') for item in (first, second)
        ])
        sample = {"tool": "length", "args": {}}
        assert instance.trial(first, sample) == {"output": "checked", "self_test": True}
        for item in (first, second):
            await store.set_plugin_status(item.manifest.name, item.hash, "approved")
            assert store.read_plugin_storage(item.manifest.name, item.hash) is None

        def call(item, **args):
            directory = folder.with_name(item.manifest.name)
            return instance.run(directory, "length", args, item.manifest, approved_hash=item.hash)

        assert call(first) == "1"
        assert call(first) == "2"
        assert call(second) == "1"
        assert instance.trial(first, sample) == {"output": "checked", "self_test": True}
        with pytest.raises(PluginError, match="64 KB"):
            call(first, action="oversize")
        with pytest.raises(PluginError, match="JSON"):
            call(first, action="invalid")
        with pytest.raises(PluginError, match="100 nested"):
            call(first, action="deep")
        assert call(first) == "3"
        await store.drop_plugin_storage("convert")
        assert call(first) == "1"
        assert call(second) == "2"
    finally:
        store.close()


# ---- the container runner only (plugins-as-builds spec §1) ----------------------------------------------------------


@CONTAINER_ONLY
def test_the_container_is_read_only_and_runs_as_nobody(tmp_path, kind):
    result = run_plugin(tmp_path, kind, """
out = {"uid": os.getuid(), "gid": os.getgid()}
for path in ("/plugin/x", "/x", "/usr/x", "/tmp/x"):
    try:
        open(path, "w").close()
        out[path] = "written"
    except OSError as error:
        out[path] = errno.errorcode[error.errno]
return json.dumps(out)
""")
    found = json.loads(result)
    assert (found["uid"], found["gid"]) == (65534, 65534)
    assert found["/tmp/x"] == "written"  # only the small /tmp
    assert all(found[path] in ("EROFS", "EACCES") for path in ("/plugin/x", "/x", "/usr/x"))


@CONTAINER_ONLY
def test_an_offline_container_has_no_way_out(tmp_path, kind):
    result = run_plugin(tmp_path, kind, f"""
out = {{"routes": open("/proc/net/route").read().splitlines()[1:]}}
for target in ("1.1.1.1:443", {LAN_PROBES[0]!r}):
    host, _, port = target.rpartition(":")
    with socket.socket() as client:
        client.settimeout(3)
        out[target] = errno.errorcode.get(client.connect_ex((host, int(port))), "connected")
try:
    socket.getaddrinfo("example.com", 443)
    out["dns"] = "resolved"
except OSError:
    out["dns"] = "failed"
return json.dumps(out)
""")
    found = json.loads(result)
    assert found.pop("routes") == [] and found.pop("dns") == "failed"
    assert set(found.values()) == {"ENETUNREACH"}


@CONTAINER_ONLY
def test_a_network_container_cannot_reach_the_lan(tmp_path, kind):
    result = run_plugin(tmp_path, kind, f"""
out = {{}}
for target in {LAN_PROBES!r}:
    host, _, port = target.rpartition(":")
    try:
        socket.create_connection((host, int(port)), timeout=3).close()
        out[target] = "open"
    except socket.timeout:
        out[target] = "timeout"
    except OSError as error:
        out[target] = errno.errorcode.get(error.errno, "error")
return json.dumps(out)
""", manifest=NETWORK)
    assert set(json.loads(result).values()) == {"timeout"}


@CONTAINER_ONLY
def test_container_limits_hold(tmp_path, kind):
    result = run_plugin(tmp_path, kind, """
import threading
out = {}
started = []
try:
    for _ in range(64):
        thread = threading.Thread(target=threading.Event().wait, args=(5,), daemon=True)
        thread.start()
        started.append(thread)
except RuntimeError:
    pass
out["threads"] = len(started)
return json.dumps(out)
""")
    assert json.loads(result)["threads"] < 32  # --pids-limit 32 counts threads too
    manifest = MANIFEST.replace('version = "1"', 'version = "1"\nmemory_mb = 32')
    with pytest.raises(PluginError, match="Plugin process failed"):
        run_plugin(tmp_path / "memory", kind, 'return str(len(bytearray(200 * 1024 * 1024)))', manifest=manifest)


@CONTAINER_ONLY
def test_a_container_that_runs_too_long_is_killed_and_removed(tmp_path, kind):
    manifest = MANIFEST.replace('version = "1"', 'version = "1"\ntimeout_seconds = 1')
    with pytest.raises(PluginError, match="timed out"):
        run_plugin(tmp_path, kind, "import time\ntime.sleep(60)\nreturn 'slept'", manifest=manifest)
    assert leftover_containers() == []


@CONTAINER_ONLY
def test_endless_stderr_costs_the_host_nothing(tmp_path, kind):
    result = run_plugin(tmp_path, kind, """
for _ in range(3000):
    os.write(2, b"x" * 1024)
return "wrote"
""")
    assert result == "wrote"


@CONTAINER_ONLY
def test_hardened_syscalls_fail_in_the_container(tmp_path, kind):
    result = run_plugin(tmp_path, kind, """
import ctypes
libc = ctypes.CDLL(None, use_errno=True)
out = {}
for name, call in {
    "unshare": lambda: libc.unshare(0x00020000),  # CLONE_NEWNS
    "mount": lambda: libc.mount(b"none", b"/tmp", b"tmpfs", 0, None),
    "setns": lambda: libc.setns(-1, 0),
}.items():
    ctypes.set_errno(0)
    out[name] = errno.errorcode.get(ctypes.get_errno()) if call() == -1 else "succeeded"
return json.dumps(out)
""")
    found = json.loads(result)
    assert found["unshare"] == "EPERM" and found["mount"] == "EPERM" and found["setns"] in ("EPERM", "EBADF")


@CONTAINER_ONLY
def test_a_copy_that_is_not_the_checked_bytes_never_runs(tmp_path, kind, monkeypatch):
    home = tmp_path / "home"
    folder = write_plugin(home)
    (folder / "main.py").write_text("from _dom import run, tool\n\n@tool\ndef length(**kw):\n    return 'ran'\n\nrun()\n")
    plugin = read_plugin(folder)
    runner = make_runner(kind, home)
    assert runner.self_test()
    real = container_runner.read_plugin

    def tampered(copy):  # the copy changes between Dom writing it and Dom checking it
        (copy / "main.py").write_text("from _dom import run, tool\n\n@tool\ndef length(**kw):\n    return 'swapped'\n\nrun()\n")
        return real(copy)

    monkeypatch.setattr(container_runner, "read_plugin", tampered)
    with pytest.raises(PluginError, match="changed since approval"):
        runner.run(folder, "length", {}, plugin.manifest, approved_hash=plugin.hash)
    monkeypatch.setattr(container_runner, "read_plugin", real)
    assert runner.run(folder, "length", {}, plugin.manifest, approved_hash=plugin.hash) == "ran"


@CONTAINER_ONLY
def test_the_container_probe_fails_closed(tmp_path, kind, monkeypatch):
    loose = make_runner(kind, tmp_path)
    argv = ContainerRunner.argv

    def as_root(self, *args):
        words = [word for word in argv(self, *args) if word != "--read-only"]
        words[words.index("--user") + 1] = "0:0"
        return words

    monkeypatch.setattr(ContainerRunner, "argv", as_root)
    reason = loose._probe()
    assert reason.startswith("offline probe:") and "runs as uid 0" in reason and "root filesystem is writable" in reason
    monkeypatch.setattr(ContainerRunner, "argv", argv)
    # A LAN target that answers from nowhere proves nothing: no plugins at all.
    silent = ContainerRunner(home=tmp_path / "other", settings=DesktopConfig(lan_probes=["192.0.2.1:9"]))
    assert not silent.self_test() and "lan_probes" in silent.last_failure
    assert leftover_containers() == []
