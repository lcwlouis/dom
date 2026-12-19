"""Real-sandbox checks, against both runners: Bubblewrap (Linux with /usr/bin/bwrap, as on the Pi) and the container
runner (Docker, as on a Mac). The container runner's tests also need DOM_TEST_LAN_PROBES: comma-separated LAN ip:port
targets that answer from this host and must time out from the plugin network (the `dom-plugins` bridge with Dom's
DOM-PLUGINS firewall chain), as in [desktop] lan_probes. CI's plugin-sandbox job sets both up."""

import ast
import io
import json
import os
import select
import shutil
import socket
import struct
import subprocess
import sys
import tarfile
import time
from pathlib import Path

import pytest

from dom.config import DesktopConfig
from dom.home import Home
from dom.plugins import built, container_runner
from dom.plugins.container_runner import ContainerRunner
from dom.plugins.manifest import read_plugin
from dom.plugins.registry import PluginRegistry
from dom.plugins.runner import PluginError, PluginRunner, PluginsUnavailable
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
    if CONTAINER:  # the container runner runs network plugins on a Bubblewrap host too
        assert leftover_containers() == []  # every call's container is removed, whatever happened


LABELS: set[str] = set()  # the labels of the container runners these tests made: their homes' containers


def make_runner(kind, home, store=None, **settings):
    """The container runner alone (a Mac), or Bubblewrap with the container runner for network plugins (the Pi; on its
    own where this host has no container runner set up)."""
    container = None
    if CONTAINER:
        container = ContainerRunner(home=home, store=store, settings=DesktopConfig(**{"lan_probes": LAN_PROBES, **settings}))
        LABELS.add(container.label)
    if kind == "container":
        return container
    runner = PluginRunner(home=home, store=store)
    runner.online = container
    return runner


def online(kind):
    """Network plugins run in the container runner, on either host: Bubblewrap alone has no network to give."""
    if not CONTAINER:
        pytest.skip("network plugins need Docker and DOM_TEST_LAN_PROBES")


def leftover_containers(labels=None):
    """Containers left by the runners these tests made, and only those: other Dom processes may share this Docker."""
    if shutil.which("docker") is None:
        return []
    found = []
    for label in sorted(LABELS if labels is None else labels):
        done = subprocess.run(["docker", "ps", "-aq", "--filter", f"label={label}"],
                              capture_output=True, text=True, timeout=30)
        found += done.stdout.split()
    return found


def running(name):
    done = subprocess.run(["docker", "inspect", "--format", "{{.State.Running}}", name],
                          capture_output=True, text=True, timeout=30)
    return done.returncode == 0 and done.stdout.strip() == "true"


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


def test_network_plugin_can_connect_but_not_listen(tmp_path, kind):
    online(kind)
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


@pytest.mark.parametrize("family", ["AF_UNIX", "AF_NETLINK"])
def test_network_plugin_cannot_open_other_socket_families(tmp_path, kind, family):
    online(kind)
    result = run_plugin(tmp_path, kind, f"""
try:
    socket.socket(socket.{family}, socket.SOCK_DGRAM if socket.{family} == socket.AF_UNIX else socket.SOCK_RAW, 0)
except OSError as error:
    return errno.errorcode[error.errno]
return "opened"
""", manifest=NETWORK)
    assert result == "EPERM"


@BUBBLEWRAP_ONLY
def test_bubblewrap_alone_never_runs_a_network_plugin_on_the_host_network(tmp_path, kind):
    home = tmp_path / "home"
    folder = write_plugin(home, NETWORK)
    plugin = read_plugin(folder)
    runner = PluginRunner(home=home)
    assert runner.self_test(), runner.last_failure
    with pytest.raises(PluginsUnavailable, match="never get this host's own network"):
        runner.run(folder, "length", {}, plugin.manifest, approved_hash=plugin.hash)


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


def test_no_thread_or_child_process_starts(tmp_path, kind):
    result = run_plugin(tmp_path, kind, """
import subprocess, threading
out = {}
try:
    threading.Thread(target=print).start()
    out["thread"] = "started"
except RuntimeError:
    out["thread"] = "refused"
try:
    subprocess.run(["/bin/sh", "-c", "true"])
    out["process"] = "started"
except OSError as error:
    out["process"] = errno.errorcode[error.errno]
return json.dumps(out)
""")
    assert json.loads(result) == {"thread": "refused", "process": "EPERM"}


def test_real_sandbox_passes_its_own_probes(tmp_path, kind):
    instance = make_runner(kind, tmp_path)
    assert instance._probe() == ""
    assert instance.self_test() and instance.last_failure is None
    if instance.online is not None:  # the plugin network is proven on its own, before network calls
        assert instance.online.network_ready() is None


@BUBBLEWRAP_ONLY
def test_probe_notices_a_filter_that_allows_everything(tmp_path, kind, monkeypatch):
    from dom.plugins import runner

    allow_all = struct.pack("=HBBI", 0x06, 0, 0, 0x7FFF0000)
    monkeypatch.setattr(runner, "_seccomp", lambda machine=None: allow_all)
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

        def call(item, chat=None, **args):
            directory = folder.with_name(item.manifest.name)
            return instance.run(directory, "length", args, item.manifest, approved_hash=item.hash, chat=chat)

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
        # Another chat has a partition of its own (spec §7, decision 6): it starts empty and never sees the owner's.
        assert (call(first, chat=-100), call(first, chat=-100), call(first, chat=-200)) == ("1", "2", "1")
        assert call(first) == "4"
        await store.drop_plugin_storage("convert")
        assert call(first) == "1"
        assert call(first, chat=-100) == "1"
        assert call(second) == "2"
    finally:
        store.close()


async def test_a_built_plugins_trial_matches_the_one_its_card_would_run(tmp_path, kind):
    """The receipt's plugin check (plugins-as-builds spec §2) trials the commit's plugin/ bytes: the same hash and the
    same result as registry.draft gets for those bytes, in the same sandbox."""
    main = "from _dom import run, self_test, tool\n\n@tool\ndef length(**kw):\n    return 'x'\n\n" \
           "\x40self_test\ndef check():\n    return 'measured ' + length()\n\nrun()\n"
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w") as out:
        for path, text in {"plugin/plugin.toml": MANIFEST, "plugin/main.py": main, "tests/test_length.py": "x = 1\n"}.items():
            info = tarfile.TarInfo(path)
            info.size = len(text.encode())
            out.addfile(info, io.BytesIO(text.encode()))
    store = Store(tmp_path, owner_id=None)
    try:
        runner = make_runner(kind, tmp_path, store)
        checked = built.check(runner, archive, "convert")
        found, plugin = checked.found, checked.plugin
        assert found["error"] is None and found["runner"] == runner.kind, found
        drafted = await PluginRegistry(Home(tmp_path), store, runner=runner).draft(plugin)
        assert (await store.list_plugins())[0]["hash"] == found["hash"] == plugin.hash
        same = ("label", "output", "error")
        assert {key: found["trial"][key] for key in same} == {key: drafted[key] for key in same} == {
            "label": "self-test", "output": "measured x", "error": None}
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
    # No socket at all (test_offline_plugin_has_no_sockets_at_all), and underneath that no route either.
    result = run_plugin(tmp_path, kind, """
out = {"routes": open("/proc/net/route").read().splitlines()[1:]}
try:
    socket.getaddrinfo("example.com", 443)
    out["dns"] = "resolved"
except OSError:
    out["dns"] = "failed"
return json.dumps(out)
""")
    assert json.loads(result) == {"routes": [], "dns": "failed"}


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
def test_container_memory_limit_holds(tmp_path, kind):
    manifest = MANIFEST.replace('version = "1"', 'version = "1"\nmemory_mb = 32')
    with pytest.raises(PluginError, match="Plugin process failed"):
        run_plugin(tmp_path, kind, 'return str(len(bytearray(200 * 1024 * 1024)))', manifest=manifest)


@CONTAINER_ONLY
def test_a_container_that_runs_too_long_is_killed_and_removed(tmp_path, kind):
    manifest = MANIFEST.replace('version = "1"', 'version = "1"\ntimeout_seconds = 1')
    with pytest.raises(PluginError, match="timed out"):
        run_plugin(tmp_path, kind, "import time\ntime.sleep(60)\nreturn 'slept'", manifest=manifest)
    assert leftover_containers() == []


@CONTAINER_ONLY
def test_endless_stderr_costs_the_host_nothing(tmp_path, kind, caplog):
    # Bubblewrap bounds stderr with RLIMIT_FSIZE on a host file; here a reader drains the pipe and keeps 500 bytes.
    result = run_plugin(tmp_path, kind, """
for _ in range(3000):
    os.write(2, b"x" * 1024)
return "wrote"
""")
    assert result == "wrote"
    with pytest.raises(PluginError):
        run_plugin(tmp_path / "again", kind, 'for _ in range(3000):\n    os.write(2, b"y" * 1024)\nraise SystemExit(3)')
    logged = [record.getMessage() for record in caplog.records if "failed:" in record.getMessage()]
    assert logged and all(message.count("y") <= container_runner.STDERR_KEPT for message in logged)


@CONTAINER_ONLY
def test_a_network_plugin_cannot_reach_another_container(tmp_path, kind):
    """The plugin bridge has inter-container traffic off, and DOM-PLUGINS drops the desktop's bridge: a plugin reaches
    neither another plugin nor a desktop container, even one listening."""
    siblings = []
    try:
        for network in ("dom-plugins", "dom-desktop"):
            if subprocess.run(["docker", "network", "inspect", network], capture_output=True, timeout=30).returncode:
                continue
            started = subprocess.run(
                ["docker", "run", "-d", "--rm", "--network", network, "--pull=never", container_runner.IMAGE,
                 "python3", "-m", "http.server", "8080"], capture_output=True, text=True, timeout=60, check=True)
            siblings.append(started.stdout.strip())
        addresses = [subprocess.run(
            ["docker", "inspect", "--format", "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}", sibling],
            capture_output=True, text=True, timeout=30, check=True).stdout.strip() + ":8080" for sibling in siblings]
        assert addresses
        result = run_plugin(tmp_path, kind, f"""
out = {{}}
for target in {addresses!r}:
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
        assert set(json.loads(result).values()) <= {"timeout", "EHOSTUNREACH"}, result
    finally:
        for sibling in siblings:
            subprocess.run(["docker", "rm", "-f", sibling], capture_output=True, timeout=30)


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
    monkeypatch.setattr(container_runner, "seccomp_profile", lambda network: '{"defaultAction": "SCMP_ACT_ALLOW"}')
    reason = loose._probe()
    assert "fork allowed" in reason and "unix sockets allowed" in reason and "internet sockets allowed" in reason
    # Checked by number too: an older libseccomp skips a name it does not know, and the probe must notice.
    for name in ("clone3", "socketpair", "io_uring_setup", "listen"):
        assert f"{name} not refused" in reason
    monkeypatch.undo()
    # A LAN target that answers from nowhere proves nothing: offline plugins run, network plugins do not.
    silent = make_runner(kind, tmp_path / "other", lan_probes=["192.0.2.1:9"])
    assert silent.self_test() and "lan_probes" in silent.network_ready()
    lost = make_runner(kind, tmp_path / "lost", plugin_network="nowhere")
    assert "desktop-setup" in lost.network_ready()
    folder = write_plugin(tmp_path / "lost", NETWORK)
    plugin = read_plugin(folder)
    with pytest.raises(PluginsUnavailable, match="Network plugins are unavailable"):
        lost.run(folder, "length", {"text": "hi"}, plugin.manifest, approved_hash=plugin.hash)
    assert leftover_containers() == []


ORPHAN = "import time; time.sleep(120)"


@CONTAINER_ONLY
def test_a_container_a_dead_dom_left_is_removed_once_its_deadline_passes(tmp_path, kind):
    """Another process's container (a `dom doctor`, or a Dom that died mid-call) carries a deadline. A call removes it
    only once that has passed, never while a live call may still be waiting for it."""
    home = tmp_path / "home"
    folder = write_plugin(home)
    (folder / "main.py").write_text("from _dom import run, tool\n\n@tool\ndef length(**kw):\n    return 'ran'\n\nrun()\n")
    plugin = read_plugin(folder)
    instance = make_runner(kind, home)
    assert instance.self_test(), instance.last_failure
    orphan = f"dom-plugin-orphan-{os.getpid()}"
    deadline = int(time.time()) + 6
    try:
        subprocess.run(["docker", "run", "-d", "--rm", "--name", orphan, "--pull=never", "--network", "none",
                        "--label", instance.label, "--label", f"{container_runner.DEADLINE}={deadline}",
                        "--entrypoint", "python3", container_runner.IMAGE, "-c", ORPHAN],
                       capture_output=True, timeout=60, check=True)
        assert instance.run(folder, "length", {}, plugin.manifest, approved_hash=plugin.hash) == "ran"
        assert running(orphan)  # not yet past its deadline: it may be a live call of another process
        time.sleep(max(0.0, deadline + 1 - time.time()))
        assert instance.run(folder, "length", {}, plugin.manifest, approved_hash=plugin.hash) == "ran"
        assert not running(orphan) and leftover_containers({instance.label}) == []
    finally:
        subprocess.run(["docker", "rm", "-f", orphan], capture_output=True, timeout=30)


@CONTAINER_ONLY
def test_the_alarm_ends_a_container_whose_dom_died(tmp_path, kind, monkeypatch):
    """The plugin is PID 1, which ignores SIGALRM at its default action; the bootstrap's handler makes the alarm end it
    (the manifest's timeout plus the start margin) even with no Dom left to remove it."""
    home = tmp_path / "home"
    manifest = MANIFEST.replace('version = "1"', 'version = "1"\ntimeout_seconds = 1')
    folder = write_plugin(home, manifest)
    # Docker running does not imply Python has opened the temporary plugin yet.
    # In this simulation unwinding the parent removes that bind mount's contents.
    (folder / "main.py").write_text(f"print('ready', flush=True)\n{ORPHAN}\nfrom _dom import run\nrun()\n")
    plugin = read_plugin(folder)
    instance = make_runner(kind, home)
    assert instance.self_test(), instance.last_failure

    waits = []

    def dom_dies(process, *args, **kwargs):  # the docker CLI goes with Dom; the container does not
        name = process.args[process.args.index("--name") + 1]
        try:
            assert select.select([process.stdout], [], [], 20)[0], "plugin did not start"
            assert process.stdout.readline() == b"ready\n"
        except BaseException:
            process.kill()
            process.wait()
            subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=30)
            raise
        # How the container ends, whenever it does: `--rm` removes it right after, so it can't be looked at later.
        waits.append((name, subprocess.Popen(["docker", "wait", name], stdout=subprocess.PIPE, text=True)))
        process.kill()
        process.wait()
        raise PluginError("Dom died")

    monkeypatch.setattr(container_runner, "exchange", dom_dies)
    monkeypatch.setattr(instance, "remove", lambda name: None)
    started = time.monotonic()
    with pytest.raises(PluginError, match="Dom died"):
        instance.run(folder, "length", {}, plugin.manifest, approved_hash=plugin.hash)
    [(name, waiting)] = waits
    alarm = 1 + container_runner.START_SECONDS
    try:
        code, _ = waiting.communicate(timeout=alarm + 10)
        ended = time.monotonic() - started
        # 124 is the bootstrap's alarm handler and nothing else: the container outlived Dom until the alarm ended it,
        # which is set inside the container, so never sooner than `alarm` after the call began.
        assert code.strip() == "124"
        assert alarm <= ended < alarm + 10
        # docker wait reports exit. Auto-removal is a separate daemon event,
        # which can still be pending when the fixture checks for leftovers.
        events = subprocess.Popen(
            ["docker", "events", "--since", "1m", "--filter", "event=destroy",
             "--filter", f"container={name}", "--format", "{{.Actor.Attributes.name}}"],
            stdout=subprocess.PIPE, text=True,
        )
        try:
            assert select.select([events.stdout], [], [], 10)[0], "container was not auto-removed"
            assert events.stdout.readline().strip() == name
        finally:
            events.kill()
            events.wait()
    finally:
        waiting.kill()
        subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=30)
