"""Run one bounded JSON-lines exchange in a tested Linux sandbox."""

from __future__ import annotations

import errno
import json
import logging
import os
import selectors
import signal
import struct
import subprocess
import sys
from contextlib import contextmanager
from contextvars import ContextVar
from importlib.resources import files
from pathlib import Path
from tempfile import TemporaryFile, TemporaryDirectory
from threading import Lock
from time import monotonic
from typing import TYPE_CHECKING, Callable

from dom.box import system_mounts
from dom.plugins.manifest import Manifest, Plugin, read_plugin
from dom.plugins.secrets import TRIAL_SECRET
from dom.tracer import value_redactor

if TYPE_CHECKING:
    from dom.store import Store

log = logging.getLogger(__name__)

MAX_OUTPUT = 16 * 1024
MAX_STORAGE = 64 * 1024
MAX_STORAGE_DEPTH = 100
TMP_BYTES = 8 * 1024 * 1024  # size of the plugin's /tmp tmpfs
FILE_BYTES = 1024 * 1024  # RLIMIT_FSIZE: largest file a plugin can write
OPEN_FILES = 32  # RLIMIT_NOFILE; no clone, so no process limit is needed
_BOOTSTRAP = 'import runpy, sys; sys.path.append("/plugin"); runpy.run_path("/plugin/main.py", run_name="__main__")'
_PROCESS = Lock()
_PROBE_LOCK = Lock()
# Bubblewrap could only share this host's network, which reaches the LAN, so it never runs a plugin online: a network
# plugin's online call goes to the container runner (internet, no LAN), or nowhere (stage 5 safety spec §4.6).
NO_PLUGIN_NETWORK = ("network plugins need Docker here, to run each call in a container on Dom's plugin network; they "
                     "never get this host's own network")
FAILURE_RETRY_SECONDS = 300  # a failed self-test is retried after this long; success is kept
_PROBES: dict[tuple, tuple[bool, str, float]] = {}  # ok, failure reason, when checked
# A failed plugin's stderr: this much is read, so every form of the longest saved secret is whole when it is scrubbed,
# and this much of it is logged. Its longest form is 12 bytes a character (4096 of them): an astral character JSON-
# escaped as a surrogate pair of \uXXXX, or URL-encoded as four %XX bytes; with the logged start, under 50 KB.
STDERR_READ = 64 * 1024
STDERR_LOGGED = 500
# A storage blob held outside Dom's store: how to read it (JSON text, or None while empty) and how to write it.
PageStorage = tuple[Callable[[], "str | None"], Callable[[str], None]]


def storage_partition(scope: str, chat_id: int) -> int | None:
    """Whose storage blob a call in `chat_id` uses: the owner's DM keeps the plugin's one blob (None, shared with his
    panels); any other chat gets its own partition (spec §7, decision 6). Used by every call (dom.plugins.tools) and by
    the acceptance run, so what acceptance checks is the rule live calls follow."""
    return None if scope == "owner_dm" else chat_id


# While a call that holds saved secrets runs: what removes them from text, for the operator's log lines too.
_SCRUB: ContextVar[Callable[[str], str] | None] = ContextVar("dom_plugin_scrub", default=None)
_PROBE_MAIN = """\
import os, socket
from _dom import tool, run


def denied(action):
    try:
        action()
    except OSError:
        return True
    return False


@tool
def probe(path, home, network):
    problems = []
    if os.path.exists(path) or os.path.exists(home):
        problems.append("host path visible")
    with open("/proc/self/status") as file:
        status = dict(line.split(":", 1) for line in file.read().splitlines() if ":" in line)
    for key, wanted in (("Seccomp", "2"), ("NoNewPrivs", "1"), ("CapEff", "0000000000000000")):
        found = status.get(key, "").strip() or "missing"
        if found != wanted:
            problems.append(f"{key} is {found}, not {wanted}")
    try:
        pid = os.fork()
    except PermissionError:
        pass
    except OSError as error:
        problems.append(f"fork failed with errno {error.errno}, not EPERM")
    else:
        if pid == 0:
            os._exit(0)
        os.waitpid(pid, 0)
        problems.append("fork allowed")
    if not denied(lambda: open("/plugin/probe-write", "w")):
        problems.append("/plugin is writable")
    if not denied(lambda: socket.socket(socket.AF_UNIX)):
        problems.append("unix sockets allowed")
    if not denied(lambda: socket.socket(socket.AF_INET)):
        problems.append("internet sockets allowed")
    return "; ".join(problems) or "ok"


run()
"""


def forget_self_tests() -> None:
    """Drop every remembered self-test answer, so the next one runs for real (the nightly self-test asks again: a
    passing answer is otherwise kept for as long as Dom runs)."""
    with _PROBE_LOCK:
        _PROBES.clear()


class PluginError(ValueError):
    """The plugin did not complete the requested operation."""


class PluginTimeout(PluginError):
    """The sandbox did not finish before the deadline."""


class PluginProcessError(PluginError):
    """The sandbox process exited unsuccessfully."""


class PluginProtocolError(PluginError):
    """The sandbox did not return a valid protocol response."""


def for_log(text: str) -> str:
    """`text` without the saved secrets of the call running now, if it holds any."""
    scrub = _SCRUB.get()
    return scrub(text) if scrub is not None else text


def stderr_detail(raw: bytes) -> str:
    """The start of a failed plugin's stderr for the operator's log: scrubbed of this call's saved secrets first, then
    cut to STDERR_LOGGED characters, so a value that straddles the cut leaves no prefix behind."""
    return for_log(raw.decode("utf-8", "replace").strip())[:STDERR_LOGGED].strip()


def _scrubbed(value: object, scrub: Callable[[str], str]) -> object:
    """A plugin's answer (text, or a panel's object) with `scrub` applied to every string in it, keys included."""
    if isinstance(value, str):
        return scrub(value)
    if isinstance(value, dict):
        return {scrub(key): _scrubbed(item, scrub) for key, item in value.items()}
    if isinstance(value, list):
        return [_scrubbed(item, scrub) for item in value]
    return value


def _trial_secrets(snapshot: Plugin) -> dict[str, str]:
    """What a trial, a live check or a page check hands each declared secret: a fixed fake, never the saved value."""
    return {name: TRIAL_SECRET for name in snapshot.manifest.secrets}


class PluginsUnavailable(PluginError):
    """No working sandbox is available on this host."""


class PluginBusy(PluginError):
    """Another plugin is running; the caller may retry."""


def parse_output(data: bytes, *, structured: bool = False) -> str | dict:
    """The plugin's result: text for tools and commands, a JSON object for panels (validated by the caller)."""
    if len(data) > MAX_OUTPUT:
        raise PluginError("Plugin output exceeded 16 KB.")
    if not data.endswith(b"\n") or b"\n" in data[:-1]:
        raise PluginProtocolError("Invalid plugin protocol response.")
    try:
        result = json.loads(data.decode("utf-8"))
    except (ValueError, RecursionError):
        raise PluginProtocolError("Invalid plugin protocol response.") from None
    if isinstance(result, dict) and result.get("ok") is True and set(result) == {"ok", "result"}:
        if structured and isinstance(result["result"], dict):
            return result["result"]
        if not structured and isinstance(result["result"], str):
            return result["result"].encode("utf-8", "replace").decode("utf-8")
    if isinstance(result, dict) and result.get("ok") is False and set(result) == {"ok", "error"}:
        if isinstance(result["error"], str):
            raise PluginError(result["error"].encode("utf-8", "replace").decode("utf-8") or "Plugin reported an error.")
    raise PluginProtocolError("Invalid plugin protocol response.")


def _invalid_json_constant(value: str) -> None:
    raise ValueError(f"Invalid JSON constant {value}.")


def _storage_json(data: bytes) -> str:
    if len(data) > MAX_STORAGE:
        raise PluginError("Plugin storage exceeded 64 KB.")
    try:
        value = json.loads(data.decode("utf-8"), parse_constant=_invalid_json_constant)
        encoded = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        size = len(encoded.encode("utf-8"))
    except (ValueError, RecursionError):
        raise PluginError("Plugin storage must be valid JSON.") from None
    if size > MAX_STORAGE:
        raise PluginError("Plugin storage exceeded 64 KB.")
    pending = [(value, 0)]
    while pending:
        item, depth = pending.pop()
        if isinstance(item, (dict, list)):
            if depth >= MAX_STORAGE_DEPTH:
                raise PluginError("Plugin storage exceeded 100 nested objects or arrays.")
            children = item.values() if isinstance(item, dict) else item
            pending.extend((child, depth + 1) for child in children)
    return encoded


def exchange(
    process: subprocess.Popen, request: bytes, timeout: int, *, structured: bool = False,
    save_storage: Callable[[str], None] | None = None,
) -> str | dict:
    """Bound both pipe I/O and exit time, without buffering unlimited output."""
    output = bytearray()
    sent = 0
    deadline = monotonic() + timeout
    limit = MAX_OUTPUT + (MAX_STORAGE + 1 if save_storage is not None else 0)
    try:
        with selectors.DefaultSelector() as selector:
            for stream, event in ((process.stdin, selectors.EVENT_WRITE), (process.stdout, selectors.EVENT_READ)):
                if stream is not None:
                    os.set_blocking(stream.fileno(), False)
                    selector.register(stream, event)
            while selector.get_map():
                time_left = deadline - monotonic()
                if time_left <= 0:
                    raise subprocess.TimeoutExpired("plugin", timeout)
                for key, event in selector.select(time_left):
                    if event == selectors.EVENT_WRITE:
                        try:
                            sent += os.write(key.fd, request[sent:sent + 4096])
                        except BrokenPipeError:
                            sent = len(request)
                        if sent == len(request):
                            selector.unregister(key.fileobj)
                            key.fileobj.close()
                    else:
                        chunk = os.read(key.fd, limit + 1 - len(output))
                        if not chunk:
                            selector.unregister(key.fileobj)
                        output.extend(chunk)
                        if len(output) > limit:
                            if save_storage is not None and output.find(b"\n", 0, MAX_OUTPUT) >= 0:
                                raise PluginError("Plugin storage exceeded 64 KB.")
                            raise PluginError("Plugin output exceeded 16 KB.")
        if process.wait(timeout=max(0, deadline - monotonic())) != 0:
            raise PluginProcessError("Plugin process failed.")
        if save_storage is not None:
            first, separator, stored = bytes(output).partition(b"\n")
            result = parse_output(first + separator, structured=structured)
            if stored:
                if not stored.endswith(b"\n") or b"\n" in stored[:-1]:
                    raise PluginProtocolError("Invalid plugin storage response.")
                save_storage(_storage_json(stored[:-1]))
            return result
        return parse_output(bytes(output), structured=structured)
    except subprocess.TimeoutExpired:
        raise PluginTimeout("Plugin timed out.") from None
    finally:
        if process.poll() is None:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait()
        for stream in (process.stdin, process.stdout):
            if stream is not None:
                stream.close()


# Syscall numbers per architecture, in this order. Sources: aarch64 include/uapi/asm-generic/unistd.h,
# x86_64 arch/x86/entry/syscalls/syscall_64.tbl, armv7l arch/arm/tools/syscall.tbl (EABI), Linux 6.12.
# None: the architecture has no such call.
_MACHINES = ("aarch64", "x86_64", "armv7l")
_AUDIT_ARCH = {"aarch64": 0xC00000B7, "x86_64": 0xC000003E, "armv7l": 0x40000028}
_SOCKET = (198, 41, 281)
# No new processes, no unix socket pairs, no io_uring (it could bypass the socket restriction).
_NO_PROCESSES = (
    (220, 56, 120),  # clone
    (None, 57, 2),  # fork
    (None, 58, 190),  # vfork
    (435, 435, 435),  # clone3
    (199, 53, 288),  # socketpair
    (None, None, 102),  # socketcall (OABI only; harmless to deny)
    (425, 425, 425),  # io_uring_setup
)
# The filter is default-allow, so also deny what could attack the kernel, other processes or the mounts.
_HARDENED = (
    (117, 101, 26),  # ptrace
    (280, 321, 386),  # bpf
    (241, 298, 364),  # perf_event_open
    (282, 323, 388),  # userfaultfd
    (219, 250, 311),  # keyctl
    (217, 248, 309),  # add_key
    (218, 249, 310),  # request_key
    (40, 165, 21),  # mount
    (39, 166, 52),  # umount2
    (41, 155, 218),  # pivot_root
    (97, 272, 337),  # unshare
    (268, 308, 375),  # setns
    (270, 310, 376),  # process_vm_readv
    (271, 311, 377),  # process_vm_writev
    (265, 304, 371),  # open_by_handle_at
    (272, 312, 378),  # kcmp
)


def _seccomp(machine: str | None = None) -> bytes:
    """Classic BPF for Linux seccomp_data: Bubblewrap is offline only, so no socket of any kind."""
    machine = machine or os.uname().machine
    if machine not in _MACHINES:
        raise PluginsUnavailable("No plugin sandbox filter for this Linux architecture.")
    column = _MACHINES.index(machine)
    denied = [
        numbers[column] for numbers in (*_NO_PROCESSES, *_HARDENED) if numbers[column] is not None
    ]
    load, equal, bit_set, ret = 0x20, 0x15, 0x45, 0x06
    allow, kill, deny = 0x7FFF0000, 0x80000000, 0x00050000 | errno.EPERM
    instructions = [
        (load, 0, 0, 4),  # arch
        (equal, 1, 0, _AUDIT_ARCH[machine]),
        (ret, 0, 0, kill),
        (load, 0, 0, 0),  # syscall number
        (bit_set, 0, 1, 0x40000000),  # reject the x32 compatibility ABI
        (ret, 0, 0, deny),
    ]
    for syscall in denied:
        instructions += [(equal, 0, 1, syscall), (ret, 0, 0, deny)]
    instructions += [(equal, 0, 1, _SOCKET[column]), (ret, 0, 0, deny)]
    instructions.append((ret, 0, 0, allow))
    return b"".join(struct.pack("=HBBI", *instruction) for instruction in instructions)


class PluginRunner:
    """Plugins in Bubblewrap with a seccomp filter, on a Linux host that has it (the Pi). Offline only: a network
    plugin's online call goes to `online`, the container runner where Docker is (container_runner.choose)."""

    kind = "Bubblewrap"

    def __init__(self, bwrap: str = "/usr/bin/bwrap", *, home: Path, store: Store | None = None):
        self.bwrap = Path(bwrap)
        self.home = home.resolve()
        self.store = store
        self.last_failure: str | None = None  # why the last self-test failed, for self_inspect
        self._active_lock = Lock()
        self._active: dict[str, int] = {}
        self.online: PluginRunner | None = None  # where network plugins run online; None: nowhere here

    @contextmanager
    def active(self, name: str):
        """Mark plugin `name` as mid-call so concurrent deletion is refused."""
        with self._active_lock:
            self._active[name] = self._active.get(name, 0) + 1
        try:
            yield
        finally:
            with self._active_lock:
                remaining = self._active.get(name, 1) - 1
                if remaining > 0:
                    self._active[name] = remaining
                else:
                    self._active.pop(name, None)

    def is_running(self, name: str) -> bool:
        with self._active_lock:
            return self._active.get(name, 0) > 0

    def arguments(self, folder: Path, manifest: Manifest, *, filter_fd: int) -> list[str]:
        executable = Path(sys.executable).resolve()
        prefix = Path(sys.base_prefix).resolve()
        if not executable.is_relative_to(prefix):
            raise PluginsUnavailable("The real Python interpreter is outside its base prefix.")
        mounts = system_mounts()
        for mount in mounts:
            real = mount.resolve()
            if real == Path("/") or self.home.is_relative_to(real) or real.is_relative_to(self.home):
                raise PluginsUnavailable("A sandbox runtime path overlaps Dom's home.")
        # bwrap 0.12 needs an explicit user namespace for --disable-userns (--unshare-all only tries one).
        cmd = [str(self.bwrap), "--unshare-all", "--unshare-user", "--unshare-cgroup", "--die-with-parent", "--new-session", "--clearenv", "--setenv", "PATH",
               "/usr/bin:/bin"]
        for mount in mounts:
            cmd += ["--ro-bind", str(mount), str(mount)]
        return cmd + [
            "--ro-bind", str(folder), "/plugin", "--size", str(TMP_BYTES), "--tmpfs", "/tmp", "--proc", "/proc",
            "--dev", "/dev", "--chdir", "/plugin", "--disable-userns", "--assert-userns-disabled", "--cap-drop", "ALL",
            "--seccomp", str(filter_fd), "--",
            "/usr/bin/prlimit", f"--as={manifest.memory_mb * 1024 * 1024}", f"--cpu={manifest.timeout_seconds}",
            f"--fsize={FILE_BYTES}", f"--nofile={OPEN_FILES}", "--core=0",
            "--", str(executable), "-I", "-S", "-c", _BOOTSTRAP,
        ]

    def unavailable(self) -> str | None:
        """Why this runner cannot work on this host at all, before any probe; None when it may."""
        if sys.platform != "linux" or not self.bwrap.is_file():
            return f"Plugins need Linux and bubblewrap at {self.bwrap}."
        return None

    def _probe_key(self) -> tuple:
        """What a cached self-test result holds for: a change to any of it probes again."""
        return (self.bwrap, self.home, sys.executable, sys.base_prefix)

    def self_test(self) -> bool:
        if reason := self.unavailable():
            self.last_failure = reason
            return False
        key = self._probe_key()
        with _PROBE_LOCK:
            cached = _PROBES.get(key)
            if cached is None or (not cached[0] and monotonic() - cached[2] >= FAILURE_RETRY_SECONDS):
                try:
                    reason = self._probe()
                except (PluginError, OSError, ValueError) as error:
                    reason = str(error) or type(error).__name__
                if reason:
                    log.warning("Plugin sandbox self-test failed: %s", reason)
                cached = _PROBES[key] = (not reason, reason, monotonic())
        self.last_failure = cached[1] or None
        return cached[0]

    def _probe(self) -> str:
        """Run the isolation probe, offline: Bubblewrap never runs online. Return why the sandbox is unsafe, or ""."""
        with TemporaryDirectory(prefix="dom-plugin-probe-") as directory:
            plugin, payload = self._probe_plugin(Path(directory), False, _PROBE_MAIN)
            result = self._execute(plugin, payload, False)
        return "" if result == "ok" else f"offline probe: {result}"

    def _online_runner(self) -> PluginRunner:
        """The runner for a network plugin's online call, tested; PluginsUnavailable with the reason when there is
        none that works. Never this host's own network."""
        if self.online is None:
            raise PluginsUnavailable(f"Network plugins are unavailable: {NO_PLUGIN_NETWORK}.")
        if not self.online.self_test():
            raise PluginsUnavailable(f"Network plugins are unavailable: {self.online.last_failure}.")
        return self.online

    def _probe_plugin(self, root: Path, network: bool, main: str, **args: object) -> tuple[Plugin, bytes]:
        """The probe as a plugin in `root`, and its request: the probe tool gets a sentinel file's path and Dom's home,
        which it must not see, whether it is online, and `args`."""
        sentinel = root / "private"
        sentinel.write_text("test")
        folder = root / "probe"
        folder.mkdir()
        (folder / "plugin.toml").write_text(
            'name = "probe"\ndescription = "Isolation probe"\nversion = "1"\n'
            f"network = {str(network).lower()}\n"
            '[[tools]]\nname = "probe"\ndescription = "Check isolation"\nparameters = {type = "object"}\n'
        )
        (folder / "main.py").write_text(main)
        payload = json.dumps({
            "tool": "probe", "args": {"path": str(sentinel), "home": str(self.home), "network": network, **args},
        })
        return read_plugin(folder), (payload + "\n").encode()

    def run(self, plugin_dir: Path, tool: str, args: dict, manifest: Manifest, *, approved_hash: str,
            chat: int | None = None, secrets: dict[str, str] | None = None) -> str:
        return self.run_request(plugin_dir, {"tool": tool, "args": args}, manifest, approved_hash=approved_hash,
                                chat=chat, secrets=secrets)

    def run_request(self, plugin_dir: Path, request: dict, manifest: Manifest, *, approved_hash: str,
                    chat: int | None = None, secrets: dict[str, str] | None = None) -> str | dict:
        """Send one request: {"tool", "args"}, {"command", "args", "scope"} or {"panel"}. Panels return an object.
        A storage plugin gets the storage of `chat`, or the owner's (his DM and panels) when it is None.

        `secrets` are the saved secrets this call may hand the plugin (dom.plugins.secrets.granted), by name. They go
        in the request line only, and are removed, in every encoding the tracer knows, from what comes back: the
        result, an error, storage and the log (stage 5 safety spec §4.4)."""
        if secrets is None:
            return self._run_request(plugin_dir, request, manifest, approved_hash=approved_hash, chat=chat)
        scrub = value_redactor(secrets.values())
        token = _SCRUB.set(scrub)
        try:
            result = self._run_request(plugin_dir, {**request, "secrets": dict(secrets)}, manifest,
                                       approved_hash=approved_hash, chat=chat, scrub=scrub)
        except PluginError as error:
            raise type(error)(scrub(str(error))) from None
        finally:
            _SCRUB.reset(token)
        return _scrubbed(result, scrub)

    def _run_request(self, plugin_dir: Path, request: dict, manifest: Manifest, *, approved_hash: str,
                     chat: int | None, scrub: Callable[[str], str] | None = None) -> str | dict:
        if manifest.network and self.online is not self:
            online = self._online_runner()
            with self.active(manifest.name):
                return online.run_request(plugin_dir, request, manifest, approved_hash=approved_hash, chat=chat)
        if not self.self_test():
            raise PluginsUnavailable("Plugins are unavailable because the sandbox could not be verified.")
        if not _PROCESS.acquire(blocking=False):
            raise PluginBusy("plugin busy, try again")
        try:
            with self.active(manifest.name):
                try:
                    snapshot = read_plugin(plugin_dir)
                    if snapshot.manifest != manifest or snapshot.hash != approved_hash:
                        raise PluginError("Plugin changed since approval.")
                    if not manifest.storage:
                        return self._invoke(snapshot, request, manifest.network, structured="panel" in request)
                    store = self.store
                    if store is None:
                        raise PluginError("Plugin storage is unavailable.")
                    name = snapshot.manifest.name

                    def save(value: str) -> None:
                        if scrub is not None:  # a value parked in storage would come back on a later call
                            value = _storage_json(scrub(value).encode("utf-8"))
                        store.write_plugin_storage(name, approved_hash, value, chat=chat)

                    try:
                        value = store.read_plugin_storage(name, approved_hash, chat=chat)
                        return self._invoke(
                            snapshot, {**request, "storage": json.loads(value) if value is not None else None},
                            False, structured="panel" in request, save_storage=save,
                        )
                    except PluginError:
                        raise
                    except ValueError as error:
                        raise PluginError(str(error)) from None
                except OSError:
                    raise PluginError("Could not start or read the plugin.") from None
        finally:
            _PROCESS.release()

    def trial(self, snapshot: Plugin, sample: dict, *, network: bool = False) -> dict:
        """Run staged bytes offline with synthetic arguments and disposable empty state. `network` is the owner's live
        check of a reviewed network plugin (dom.plugins.registry.live_check): its self-test, online, with the same
        limits and network guard as a live call."""
        if network and snapshot.manifest.network and self.online is not self:
            return self._online_runner().trial(snapshot, sample, network=True)
        if not self.self_test():
            raise PluginsUnavailable("Plugins are unavailable because the sandbox could not be verified.")
        if not _PROCESS.acquire(blocking=False):
            raise PluginBusy("plugin busy, try again")
        try:
            request = {**sample, "trial": True}
            if snapshot.manifest.secrets:
                request["secrets"] = _trial_secrets(snapshot)
            if network and snapshot.manifest.network:  # the self-test sees it as _dom.online()
                return self._invoke(snapshot, {**request, "online": True}, True, structured=True)
            if snapshot.manifest.storage:
                request["storage"] = None
                return self._invoke(snapshot, request, False, structured=True, save_storage=lambda value: None)
            return self._invoke(snapshot, request, False, structured=True)
        except OSError:
            raise PluginError("Could not start the plugin test.") from None
        finally:
            _PROCESS.release()

    def page_call(self, snapshot: Plugin, tool: str, args: dict, storage: PageStorage | None = None) -> str:
        """One of a staged plugin's tools, called by its page during the page check: offline, with disposable empty
        storage (what it saves is dropped), as a trial is. The acceptance run (dom.desktop.acceptance) passes
        `storage`, its own throwaway blob for the viewer's chat, read before the call and written after it."""
        if not self.self_test():
            raise PluginsUnavailable("Plugins are unavailable because the sandbox could not be verified.")
        if not _PROCESS.acquire(blocking=False):
            raise PluginBusy("plugin busy, try again")
        try:
            request = {"tool": tool, "args": args}
            if snapshot.manifest.secrets:
                request["secrets"] = _trial_secrets(snapshot)
            if snapshot.manifest.storage:
                load, save = storage if storage is not None else (lambda: None, lambda value: None)
                value = load()
                return self._invoke(snapshot, {**request, "storage": json.loads(value) if value is not None else None},
                                    False, structured=False, save_storage=save)
            return self._invoke(snapshot, request, False, structured=False)
        except OSError:
            raise PluginError("Could not start the plugin.") from None
        finally:
            _PROCESS.release()

    def _invoke(
        self, snapshot: Plugin, request: dict, network: bool, *, structured: bool,
        save_storage: Callable[[str], None] | None = None,
    ) -> str | dict:
        line = json.dumps(request, allow_nan=False, separators=(",", ":")) + "\n"
        options = {"save_storage": save_storage} if save_storage is not None else {}
        return self._execute_locked(snapshot, line.encode("utf-8"), network, structured=structured, **options)

    def _execute(self, snapshot: Plugin, request: bytes, network: bool) -> str:
        with _PROCESS:
            return self._execute_locked(snapshot, request, network)

    def _execute_locked(
        self, snapshot: Plugin, request: bytes, network: bool, *, structured: bool = False,
        save_storage: Callable[[str], None] | None = None,
    ) -> str | dict:
        if network and snapshot.manifest.network:  # run_request and trial send these to self.online
            raise PluginsUnavailable(f"Network plugins are unavailable: {NO_PLUGIN_NETWORK}.")
        # Materialize only the bytes we hashed. Edits to the live plugin cannot change this bind.
        with TemporaryDirectory(prefix="dom-plugin-") as directory, TemporaryFile() as sandbox_filter, \
                TemporaryFile() as errors:
            folder = Path(directory).resolve()
            for relative, content in snapshot.files.items():
                target = folder / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content)
            helper = folder / "_dom" / "__init__.py"
            helper.parent.mkdir()
            helper.write_bytes(files("dom.plugins").joinpath("dom_plugin.py").read_bytes())
            sandbox_filter.write(_seccomp())
            sandbox_filter.seek(0)
            cmd = self.arguments(folder, snapshot.manifest, filter_fd=sandbox_filter.fileno())
            process = subprocess.Popen(
                cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errors,
                env={}, start_new_session=True, pass_fds=(sandbox_filter.fileno(),),
            )
            try:
                return exchange(
                    process, request, snapshot.manifest.timeout_seconds, structured=structured, save_storage=save_storage,
                )
            except PluginError as error:
                errors.seek(0)
                detail = stderr_detail(errors.read(STDERR_READ))
                if detail:  # logged for the operator only; the model sees the plain error
                    log.warning("plugin %s failed: %s (%s)", snapshot.manifest.name, for_log(str(error)), detail)
                raise
