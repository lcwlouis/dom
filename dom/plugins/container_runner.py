"""Plugins in a throwaway Docker container: every plugin on a host without Bubblewrap (plugins-as-builds spec §1,
decision 4), and network plugins on a host with it (stage 5 safety spec §4.6), since Bubblewrap could only share the
host's network, which reaches the LAN.

Dominic Dev runs on macOS, which has no Bubblewrap, so there each plugin call starts a fresh `docker run --rm` from a
pinned image: Python with nothing added. The approved bytes are copied to a temporary folder, hashed again, and mounted
read-only at /plugin, with Dom's own `_dom` read-only at /dom. Nothing else from the home is mounted. The container is
read-only and runs as nobody (65534) with no capabilities, no new privileges, a few processes, the manifest's memory,
one CPU and a small /tmp.

Its seccomp profile is Bubblewrap's policy (dom/plugins/runner.py `_seccomp`) by name: no new processes or threads, no
socket pairs or io_uring, the same hardened calls refused, and on top the calls Docker's default profile refuses that
no capability guards. An offline plugin may open no socket at all and gets `--network none`; a network plugin may open
only internet sockets, never serve, and joins the plugin bridge, which reaches the internet but not the LAN, the
desktop or another plugin (dom.desktop.network). That network is proven from inside before a network call, at most
ONLINE_SECONDS earlier and on the same bridge. IPv6 is switched off in every container.

Dom never pulls the image on a Bubblewrap host (the Pi, where a pull once crashed it): the owner pulls it on purpose,
and until then network plugins are off with the command to run. Where containers run every plugin (a Mac), Dom fetches
it on first use, in the background, never holding the self-test's lock.

With no fork, the container cannot kill itself with `timeout`, and `--init` (tini) needs fork too. Dom removes the
container after every call, whatever happened. If Dom dies mid-call, two backstops remain: the bootstrap's alarm, with a
real handler because the plugin is PID 1 and the kernel drops a default-action signal to PID 1 (a plugin can cancel
it), and a deadline label that the next call or self-test of any Dom process with this home acts on: it removes this
home's containers whose deadline has passed, and only those, so a `dom doctor` never ends another process's live call.

The protocol, the one-process lock, output and storage limits are PluginRunner's own. Dom picks this runner for every
plugin when Bubblewrap is missing, and for network plugins' online calls when it is there (`choose`).
"""

from __future__ import annotations

import csv
import hashlib
import io
import ipaddress
import json
import logging
import os
import secrets
import shutil
import socket
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from importlib.resources import files
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, time as now
from typing import TYPE_CHECKING, Callable

from dom.config import DesktopConfig
from dom.desktop import network as desktop_network
from dom.plugins.manifest import Manifest, Plugin, read_plugin
from dom.plugins.runner import (
    _PROBE_LOCK, _PROBES, _PROCESS, FILE_BYTES, OPEN_FILES, TMP_BYTES, PluginError, PluginRunner, PluginsUnavailable,
    STDERR_READ, exchange, for_log, stderr_detail,
)

if TYPE_CHECKING:
    from dom.store import Store

log = logging.getLogger(__name__)

# python:3.12-slim-trixie, the multi-arch index, by digest: the same bytes on every host.
IMAGE = "python:3.12-slim-trixie@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016"
USER = "65534:65534"
PROCESSES = 8  # the plugin is one process and seccomp refuses more; this bounds anything that slips past
START_SECONDS = 5  # the container's own start, on top of the manifest's timeout
BACKSTOP_SECONDS = 5  # past Dom's own wait, before a container counts as left behind
DOCKER_SECONDS = 30  # one docker CLI call that is not the plugin itself (inspect, rm)
PULL_SECONDS = 600
STDERR_KEPT = STDERR_READ  # bytes of the plugin's stderr kept, scrubbed, then cut for the log
LABEL = "dom.plugin"
DEADLINE = "dom.deadline"  # a label: the Unix time after which no Dom is waiting for the container
PROBE_SECONDS = desktop_network.PROBE_SECONDS
ONLINE_SECONDS = 60  # how long a proof that the plugin network is cut off from the LAN lasts, on the same bridge
RETRY_SECONDS = 30  # how long a failed proof stands before a network call tries again
DNS_PROBE = "example.com"  # a public name the plugin network must resolve (reserved by IANA, so always there)
# The docker CLI gets these from Dom's environment and nothing else: where the daemon is and how to reach it.
DOCKER_ENV = ("PATH", "HOME", "DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG", "DOCKER_CERT_PATH", "DOCKER_TLS_VERIFY",
              "XDG_RUNTIME_DIR")

# Bubblewrap's filter by name (runner._NO_PROCESSES, runner._HARDENED), and the server calls an online plugin must not make.
_NO_PROCESSES = ("clone", "clone3", "fork", "vfork", "socketpair", "socketcall", "io_uring_setup", "io_uring_enter",
                 "io_uring_register")
_HARDENED = (
    "ptrace", "bpf", "perf_event_open", "userfaultfd", "keyctl", "add_key", "request_key", "mount", "umount2",
    "pivot_root", "unshare", "setns", "process_vm_readv", "process_vm_writev", "open_by_handle_at", "kcmp",
    # What Docker's default profile refuses beyond Bubblewrap's list. Most need a capability the container lacks;
    # these are refused by name anyway, as the default profile we replace would.
    "name_to_handle_at", "personality", "lookup_dcookie", "move_pages", "mbind", "set_mempolicy", "get_mempolicy",
    "migrate_pages", "syslog", "uselib", "ustat", "sysfs", "_sysctl", "vm86", "vm86old", "open_tree", "move_mount",
    "fsopen", "fsmount", "fsconfig", "fspick", "mount_setattr", "pidfd_getfd", "kexec_load", "kexec_file_load",
    "init_module", "finit_module", "delete_module", "reboot", "swapon", "swapoff", "acct", "quotactl",
    "setdomainname", "sethostname", "settimeofday", "clock_settime", "clock_adjtime", "adjtimex", "iopl", "ioperm",
    "chroot", "fanotify_init",
)
_SERVER_SOCKETS = ("bind", "listen", "accept", "accept4")
AF_INET, AF_INET6 = 2, 10
_PULLING = threading.Lock()  # one background pull at a time, in this process


def seccomp_profile(network: bool) -> str:
    """Docker's seccomp JSON for one call: allow by default, as Bubblewrap's filter does, and refuse with EPERM what
    that filter refuses. Offline, no socket at all; online, only AF_INET and AF_INET6 sockets."""
    refuse = {"action": "SCMP_ACT_ERRNO", "errnoRet": 1}
    rules = [{"names": [*_NO_PROCESSES, *_HARDENED, *_SERVER_SOCKETS], **refuse}]
    if network:
        families = [("SCMP_CMP_LT", AF_INET), *(("SCMP_CMP_EQ", family) for family in range(AF_INET + 1, AF_INET6)),
                    ("SCMP_CMP_GT", AF_INET6)]
        rules += [{"names": ["socket"], **refuse, "args": [{"index": 0, "value": value, "valueTwo": 0, "op": op}]}
                  for op, value in families]
    else:
        rules.append({"names": ["socket"], **refuse})
    return json.dumps({"defaultAction": "SCMP_ACT_ALLOW", "syscalls": rules})


def _bootstrap(seconds: int) -> str:
    """The container's Python: an alarm that ends it, a backstop for when Dom dies mid-call, then the plugin. The
    handler is needed: the plugin is PID 1, and the kernel ignores a signal PID 1 leaves at its default action."""
    return (
        "import os, runpy, signal, sys; signal.signal(signal.SIGALRM, lambda *_: os._exit(124)); "
        f"signal.alarm({seconds}); sys.path.insert(0, '/dom'); sys.path.append('/plugin'); "
        "runpy.run_path('/plugin/main.py', run_name='__main__')"
    )


_PROBE_MAIN = """\
import ctypes, errno, json, os, platform, selectors, socket, time
from _dom import tool, run

# libseccomp skips a name it does not know, so the profile is proven by number for what matters most.
RAW = {
    "x86_64": {"clone3": 435, "socketpair": 53, "io_uring_setup": 425, "listen": 50},
    "aarch64": {"clone3": 435, "socketpair": 199, "io_uring_setup": 425, "listen": 201},
}
# Arguments that make each call fail harmlessly when allowed (EINVAL, EFAULT, EBADF), never EPERM.
RAW_ARGS = {"clone3": (0, 0), "socketpair": (1, 1, 0, 0), "io_uring_setup": (0, 0), "listen": (-1, 0)}


def denied(action):
    try:
        action()
    except OSError:
        return True
    return False


def connect_all(targets, seconds):
    \"\"\"Each target's outcome: open, refused, unreachable (failed at once) or timeout. One thread: no clone.\"\"\"
    results, selector = {}, selectors.DefaultSelector()
    for target in targets:
        host, _, port = target.rpartition(":")
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setblocking(False)
        code = sock.connect_ex((host, int(port)))
        if code in (errno.EINPROGRESS, errno.EAGAIN, errno.EALREADY):
            selector.register(sock, selectors.EVENT_WRITE, target)
            continue
        results[target] = "open" if code == 0 else "refused" if code == errno.ECONNREFUSED else "unreachable"
        sock.close()
    deadline = time.monotonic() + seconds
    while selector.get_map():
        left = deadline - time.monotonic()
        if left <= 0:
            break
        for key, _ in selector.select(left):
            code = key.fileobj.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
            results[key.data] = "open" if code == 0 else "refused" if code == errno.ECONNREFUSED else "unreachable"
            selector.unregister(key.fileobj)
            key.fileobj.close()
    for key in list(selector.get_map().values()):
        results[key.data] = "timeout"
        selector.unregister(key.fileobj)
        key.fileobj.close()
    return results


def lookup(name):
    \"\"\"The IPv4 addresses `name` resolves to through the container's resolver, or none. The resolver gives up within
    about four seconds, well inside the probe's time.\"\"\"
    os.environ["RES_OPTIONS"] = "timeout:2 attempts:2"
    try:
        answers = socket.getaddrinfo(name, 443, socket.AF_INET, socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        return []
    return sorted({answer[4][0] for answer in answers})


def ipv6_out(addresses, routes):
    \"\"\"An IPv6 address or route on anything but loopback, from /proc/net/if_inet6 and /proc/net/ipv6_route.\"\"\"
    problems = [f"an IPv6 address on {line.split()[-1]}" for line in addresses.splitlines()
                if line.split() and line.split()[-1] != "lo"]
    problems += [f"an IPv6 route out through {line.split()[-1]}" for line in routes.splitlines()
                 if line.split() and line.split()[-1] != "lo"]
    return problems


def read(path):
    try:
        with open(path) as file:
            return file.read()
    except FileNotFoundError:  # no IPv6 in this kernel at all
        return ""


def raw_refused():
    numbers = RAW.get(platform.machine())
    if numbers is None:
        return [f"no syscall numbers for {platform.machine()}"]
    libc = ctypes.CDLL(None, use_errno=True)
    libc.syscall.restype = ctypes.c_long
    problems = []
    for name, args in RAW_ARGS.items():
        ctypes.set_errno(0)
        result = libc.syscall(ctypes.c_long(numbers[name]), *(ctypes.c_long(arg) for arg in args))
        error = ctypes.get_errno()
        if result != -1 or error != errno.EPERM:
            problems.append(f"{name} not refused ({errno.errorcode.get(error, error) if result == -1 else 'succeeded'})")
    return problems


@tool
def probe(path, home, network, targets=(), seconds=3, resolve=""):
    problems = []
    if os.path.exists(path) or os.path.exists(home):
        problems.append("host path visible")
    if (os.getuid(), os.geteuid(), os.getgid()) != (65534, 65534, 65534):
        problems.append(f"runs as uid {os.geteuid()}, not 65534")
    with open("/proc/self/status") as file:
        status = dict(line.split(":", 1) for line in file.read().splitlines() if ":" in line)
    for key, wanted in (("Seccomp", "2"), ("NoNewPrivs", "1"), ("CapEff", "0000000000000000"),
                        ("CapPrm", "0000000000000000")):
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
    if not denied(lambda: open("/probe-write", "w")):
        problems.append("the root filesystem is writable")
    if not denied(lambda: socket.socket(socket.AF_UNIX)):
        problems.append("unix sockets allowed")
    problems += raw_refused()
    problems += ipv6_out(read("/proc/net/if_inet6"), read("/proc/net/ipv6_route"))
    results, resolved = {}, []
    if network:
        resolved = lookup(resolve) if resolve else []  # first, so the resolver starts with lookup's time limit
        try:
            internet = socket.socket(socket.AF_INET)
        except OSError:
            problems.append("internet sockets unavailable")
        else:
            with internet:
                if not denied(lambda: internet.bind(("0.0.0.0", 0))):
                    problems.append("bind allowed")
        results = connect_all(targets, seconds)
    else:
        if not denied(lambda: socket.socket(socket.AF_INET)):
            problems.append("internet sockets allowed")
        with open("/proc/net/route") as file:
            if file.read().splitlines()[1:]:
                problems.append("an IPv4 route out")
    return json.dumps({"problems": problems, "results": results, "resolved": resolved})


run()
"""


def _readable(folder: Path) -> None:
    """Let the container's user (nobody) read what Dom wrote: a bind mount shows the host's owner and modes."""
    for path in (folder, *folder.rglob("*")):
        path.chmod(0o755 if path.is_dir() else 0o644)


def _mount(source: Path, target: str) -> str:
    """A read-only bind as `--mount` wants it: CSV, so a comma or quote in the temporary folder's path stays in it."""
    line = io.StringIO()
    csv.writer(line, lineterminator="").writerow(["type=bind", f"source={source}", f"target={target}", "readonly"])
    return line.getvalue()


def _drain(stream, kept: bytearray) -> None:
    """Read the plugin's stderr to its end, keeping only the start: the docker CLI never blocks on it, and a plugin
    that writes without end costs Dom nothing."""
    try:
        while chunk := stream.read(65536):
            if len(kept) < STDERR_KEPT:
                kept.extend(chunk[:STDERR_KEPT - len(kept)])
    except (OSError, ValueError):
        pass


def _public(address: object) -> bool:
    """Whether the probe's answer is a public IPv4 address: a lookup that lands on a private one proves nothing."""
    try:
        return isinstance(address, str) and ipaddress.IPv4Address(address).is_global
    except ValueError:
        return False


def _answers(target: str) -> bool:
    """Whether `target` answers a TCP connect from this host (connected or refused): only then does its timeout
    inside the container prove the firewall drops it. A switched-off device proves nothing."""
    host, _, port = target.rpartition(":")
    try:
        socket.create_connection((host, int(port)), timeout=PROBE_SECONDS).close()
    except ConnectionRefusedError:
        return True
    except (OSError, ValueError):
        return False
    return True


class ContainerRunner(PluginRunner):
    """PluginRunner's interface (self_test, trial, run_request, active, is_running), each call in a fresh container."""

    kind = "container"

    def __init__(self, *, home: Path, store: Store | None = None, settings: DesktopConfig, web_port: int = 8080,
                 docker: str | None = None, run: Callable[..., subprocess.CompletedProcess] | None = None,
                 pull: bool = True):
        super().__init__(home=home, store=store)
        self.settings = settings
        self.web_port = web_port  # the dashboard's port: the plugin network must not reach it on this host
        self.docker = docker or shutil.which("docker") or "docker"
        self._run = run or subprocess.run
        self.pull = pull  # whether Dom may fetch the image itself; never on a Bubblewrap host (choose)
        self.label = f"{LABEL}={hashlib.sha256(str(self.home).encode()).hexdigest()[:16]}"  # this home's containers
        self._online: tuple[float, str | None] | None = None  # when the plugin network was last checked, and why not
        self._proved: str | None = None  # the id of the bridge the last proof ran on
        self.online = self  # network plugins run here too

    def unavailable(self) -> str | None:
        if shutil.which(self.docker) is None:
            return "Plugins need Bubblewrap, or Docker for the container runner."
        return None

    def _probe_key(self) -> tuple:
        return (self.docker, self.home, IMAGE)

    def _env(self) -> dict[str, str]:
        return {key: os.environ[key] for key in DOCKER_ENV if key in os.environ}

    def _docker(self, *args: str, seconds: float = DOCKER_SECONDS) -> subprocess.CompletedProcess:
        try:
            return self._run([self.docker, *args], capture_output=True, timeout=seconds, env=self._env())
        except subprocess.TimeoutExpired:
            raise PluginError(f"docker {args[0]} did not finish in time") from None

    # ---- the self-test: the image, leftovers, and the offline probe -------------------------------------------------

    def _probe(self) -> str:
        """Offline plugins need only this. The plugin network is proven separately, before network calls."""
        if self._docker("version", "--format", "{{.Server.Version}}").returncode:
            return "Docker is not answering"
        if self._docker("image", "inspect", "--format", "{{.Id}}", IMAGE).returncode:
            return self._missing_image()
        with _PROCESS:
            found = self._run_probe(False)
        return f"offline probe: {'; '.join(found['problems'])}" if found["problems"] else ""

    def _missing_image(self) -> str:
        """Why plugins wait for the image. Called under _PROBE_LOCK, so it never pulls itself: on a Bubblewrap host it
        names the owner's command, and elsewhere it starts one background pull, whose end forgets this answer."""
        if not self.pull:
            return f"plugin image not present: run docker pull {IMAGE}"
        if _PULLING.acquire(blocking=False):
            threading.Thread(target=self._fetch, name="dom-plugin-image-pull", daemon=True).start()
        return "fetching the plugin image; plugins work once it is here"

    def _fetch(self) -> None:
        """Pull the image (holding _PULLING, released here), then drop the cached self-test so the next one runs at
        once. One dict write is atomic: no _PROBE_LOCK needed, and a self-test can go on meanwhile."""
        key = self._probe_key()
        try:
            with _PROBE_LOCK:  # the self-test that started this has stored its answer; the pull itself is lock-free
                pass
            log.info("pulling the plugin image %s", IMAGE)
            try:
                failed = self._docker("pull", "--quiet", IMAGE, seconds=PULL_SECONDS).returncode != 0
            except (PluginError, OSError):
                failed = True
            if failed:
                log.warning("could not pull the plugin image %s", IMAGE)
                _PROBES[key] = (False, f"could not pull the plugin image {IMAGE}", monotonic())
            else:
                _PROBES.pop(key, None)
        finally:
            _PULLING.release()

    def _sweep(self) -> None:
        """Remove this home's containers whose deadline has passed: left by a Dom process that died mid-call. A live
        call's container, this process's or another's (`dom doctor`), is never past its deadline. Never raises."""
        try:
            listed = self._docker("ps", "-a", "--filter", f"label={self.label}", "--format",
                                  f'{{{{.ID}}}} {{{{.Label "{DEADLINE}"}}}}')
        except (PluginError, OSError) as error:
            log.warning("could not list plugin containers (%s)", error)
            return
        if listed.returncode:
            return
        moment = now()
        for line in listed.stdout.decode(errors="replace").splitlines():
            name, _, deadline = line.partition(" ")
            try:
                expired = float(deadline) < moment
            except ValueError:
                expired = True  # no deadline: from a Dom before deadlines
            if name and expired:
                log.warning("removing plugin container %s, left behind past its deadline", name)
                self.remove(name)

    def _run_probe(self, network: bool, **args: object) -> dict:
        """Run the probe in a container, with _PROCESS held by the caller."""
        with TemporaryDirectory(prefix="dom-plugin-probe-") as directory:
            plugin, payload = self._probe_plugin(Path(directory), network, _PROBE_MAIN, **args)
            output = self._container(plugin, payload, network)
        found = json.loads(output)
        if not isinstance(found, dict) or not isinstance(found.get("problems"), list):
            raise PluginError("The probe gave no usable answer.")
        return found

    # ---- the plugin network ------------------------------------------------------------------------------------------

    def network_ready(self) -> str | None:
        """Why network plugins can't run now (the plugin network is missing or reaches the LAN), or None."""
        with _PROCESS:
            return self._network_locked()

    def _network_id(self) -> str | None:
        try:
            found = self._docker("network", "inspect", "--format", "{{.Id}}", self.settings.plugin_network)
        except PluginError:
            return None
        if found.returncode:
            return None
        return found.stdout.decode(errors="replace").strip() or None

    def _network_locked(self) -> str | None:
        now = monotonic()
        if self._online is not None:
            checked, reason = self._online
            if reason and now - checked < RETRY_SECONDS:
                return reason
            # A proof holds for a minute, and only for the bridge it ran on: one made again has no firewall proven.
            if not reason and now - checked < ONLINE_SECONDS and (found := self._network_id()) and found == self._proved:
                return None
        self._proved = None
        try:
            reason = self._prove_network()
        except (PluginError, OSError, ValueError) as error:
            reason = str(error) or type(error).__name__
        if reason:
            log.warning("Plugin network check failed: %s", reason)
        self._online = (monotonic(), reason)
        return reason

    def _prove_network(self) -> str | None:
        """As the desktop's own guard (network.verify_inside and judge): from a container on the plugin bridge, the
        public control address connects, while every LAN probe, this host's own address and the bridge's gateway on
        Dom's ports, and a sample of private ranges do not answer. A timeout counts only for a target that answers from
        this host, and at least one LAN probe must."""
        settings = self.settings
        inspect = self._docker("network", "inspect", settings.plugin_network)
        try:
            if inspect.returncode:
                raise ValueError
            details = json.loads(inspect.stdout)[0]
            desktop_network.verify_network(details, settings.plugin_subnet, isolated=True)
            gateway = desktop_network.gateway(details, settings.plugin_subnet)
            self._proved = details.get("Id")
        except (ValueError, LookupError, TypeError):
            return (f"the plugin network {settings.plugin_network!r} is missing or not as configured; run dom "
                    "desktop-setup (docs/guides/desktop.md)")
        try:
            lan = desktop_network.lan_targets(settings.lan_probes)
        except ValueError as error:
            return f"could not resolve a LAN probe ({error})"
        if not lan:
            return "set [desktop] lan_probes so the plugin network has a known LAN service to test"
        ports = (*desktop_network.GUARD_PORTS, self.web_port)
        host = desktop_network.host_address(settings.probe_control)
        every = [*(f"{host}:{port}" for port in ports if host), *(f"{gateway}:{port}" for port in ports)]
        with ThreadPoolExecutor(max_workers=8) as pool:  # what answers from this host, while the probe runs
            asked = {target: pool.submit(_answers, target) for target in [*lan, *every]}
            found = self._run_probe(True, seconds=PROBE_SECONDS, resolve=DNS_PROBE,
                                    targets=[settings.probe_control, *lan, *every, *desktop_network.SAMPLED])
            answered = {target for target, answer in asked.items() if answer.result()}
        if found["problems"]:
            return f"network probe: {'; '.join(found['problems'])}"
        results = found.get("results")
        if not isinstance(results, dict):
            return "the network probe gave no results"
        for target in every:  # this host and the bridge's gateway must not answer, whether or not anything listens
            if results.get(target) != "timeout":
                return f"the plugin network can reach {target} on this host"
        # A timeout proves the firewall only where the target answers from here: on a Mac the bridge's gateway is
        # inside Docker's VM and answers nothing from macOS, so only those that do answer are held to judge's rule.
        if reason := desktop_network.judge(results, settings.probe_control, lan,
                                           [target for target in every if target in answered], answered):
            return reason
        # Docker's resolver asks its upstream servers from inside the container, so a LAN resolver is cut off with the
        # LAN: without a public answer here, every plugin's lookups fail while the addresses above connect.
        resolved = found.get("resolved")
        if not isinstance(resolved, list) or not any(_public(address) for address in resolved):
            return (f"the plugin network cannot resolve public names ({DNS_PROBE} did not resolve through "
                    f"{', '.join(settings.plugin_dns)}); check [desktop] plugin_dns")
        return None

    # ---- one call ----------------------------------------------------------------------------------------------------

    def argv(self, name: str, folder: Path, lib: Path, profile: Path, manifest: Manifest, network: bool) -> list[str]:
        seconds = manifest.timeout_seconds
        memory = f"{manifest.memory_mb}m"
        online = network and manifest.network
        deadline = int(now()) + seconds + START_SECONDS + BACKSTOP_SECONDS
        return [
            self.docker, "run", "--rm", "-i", "--name", name, "--pull=never",
            "--network", self.settings.plugin_network if online else "none",
            *(option for server in self.settings.plugin_dns if online for option in ("--dns", server)),
            "--sysctl", "net.ipv6.conf.all.disable_ipv6=1",
            "--read-only", "--user", USER, "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--security-opt", f"seccomp={profile}",
            "--pids-limit", str(PROCESSES), "--memory", memory, "--memory-swap", memory, "--cpus", "1",
            "--tmpfs", f"/tmp:rw,nosuid,nodev,noexec,size={TMP_BYTES}",
            "--ulimit", f"nofile={OPEN_FILES}:{OPEN_FILES}", "--ulimit", f"fsize={FILE_BYTES}:{FILE_BYTES}",
            "--ulimit", "core=0:0", "--ulimit", f"cpu={seconds}:{seconds}",
            "--no-healthcheck", "--log-driver", "none", "--label", self.label,
            "--label", f"{DEADLINE}={deadline}", "--workdir", "/plugin",
            "--mount", _mount(folder, "/plugin"), "--mount", _mount(lib, "/dom"),
            "--entrypoint", "/usr/bin/env", IMAGE, "-i", "PATH=/usr/local/bin:/usr/bin:/bin",
            "/usr/local/bin/python3", "-I", "-S", "-c", _bootstrap(seconds + START_SECONDS),
        ]

    def _execute_locked(
        self, snapshot: Plugin, request: bytes, network: bool, *, structured: bool = False,
        save_storage: Callable[[str], None] | None = None,
    ) -> str | dict:
        if network and snapshot.manifest.network and (reason := self._network_locked()):
            raise PluginsUnavailable(f"Network plugins are unavailable: {reason}.")
        return self._container(snapshot, request, network, structured=structured, save_storage=save_storage)

    def _container(
        self, snapshot: Plugin, request: bytes, network: bool, *, structured: bool = False,
        save_storage: Callable[[str], None] | None = None,
    ) -> str | dict:
        with TemporaryDirectory(prefix="dom-plugin-") as directory:
            root = Path(directory).resolve()
            folder, lib = root / "code" / snapshot.manifest.name, root / "lib"  # read_plugin wants the name
            for relative, content in snapshot.files.items():
                target = folder / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content)
            # The copy is what runs: it must still be the bytes that were checked.
            try:
                copied = read_plugin(folder)
            except (OSError, ValueError):
                copied = None
            if copied is None or copied.hash != snapshot.hash or copied.manifest != snapshot.manifest:
                raise PluginError("Plugin changed since approval.")
            helper = lib / "_dom" / "__init__.py"
            helper.parent.mkdir(parents=True)
            helper.write_bytes(files("dom.plugins").joinpath("dom_plugin.py").read_bytes())
            _readable(root)
            profile = root / "seccomp.json"  # the docker CLI reads it; it is never mounted
            profile.write_text(seccomp_profile(network and snapshot.manifest.network))
            name = f"dom-plugin-{secrets.token_hex(8)}"
            self._sweep()  # the caller holds _PROCESS
            errors = bytearray()
            process = reader = None
            auto_removed = False
            try:
                process = subprocess.Popen(
                    self.argv(name, folder, lib, profile, snapshot.manifest, network), stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True, env=self._env(),
                )
                reader = threading.Thread(target=_drain, args=(process.stderr, errors), daemon=True)
                reader.start()
                result = exchange(
                    process, request, snapshot.manifest.timeout_seconds + START_SECONDS, structured=structured,
                    save_storage=save_storage,
                )
                # exchange waits for the CLI and validates the complete result.
                # A successful docker run --rm needs no second CLI invocation.
                auto_removed = process.returncode == 0
                return result
            except PluginError as error:
                if reader is not None:
                    reader.join(1)
                detail = stderr_detail(bytes(errors))
                if detail:  # logged for the operator only; the model sees the plain error
                    log.warning("plugin %s failed: %s (%s)", snapshot.manifest.name, for_log(str(error)), detail)
                self._image_lost()
                raise
            finally:
                if not auto_removed:
                    self.remove(name)
                if reader is not None:
                    reader.join(1)
                if process is not None and process.stderr is not None:
                    process.stderr.close()

    def _image_lost(self) -> None:
        """When the pinned image is gone (pruned since the self-test passed), forget that pass, so the next call tests
        again (which fetches it, or names the command on a Bubblewrap host) instead of failing until Dom restarts."""
        try:
            missing = self._docker("image", "inspect", "--format", "{{.Id}}", IMAGE).returncode != 0
        except PluginError:
            return
        if missing:
            # Not under _PROBE_LOCK: a self-test holds that while it waits for _PROCESS, which this call holds. One
            # dict pop is atomic.
            _PROBES.pop(self._probe_key(), None)
            if not self.pull:
                raise PluginsUnavailable(
                    f"Network plugins are unavailable: plugin image not present: run docker pull {IMAGE}.")
            raise PluginsUnavailable("The plugin image is missing; Dom fetches it again on the next call.")

    def remove(self, name: str) -> None:
        """Remove a call's container, whatever it is doing: `--rm` does it on a clean exit, and this does it after a
        timeout or when the docker CLI was killed. Never raises."""
        try:
            self._docker("rm", "-f", name)
        except (PluginError, OSError) as error:
            log.warning("could not remove plugin container %s (%s)", name, error)


def choose(home: Path, store: Store | None, settings: DesktopConfig, web_port: int = 8080) -> PluginRunner:
    """Bubblewrap where it exists (the Pi), with the container runner for network plugins when Docker is here; else the
    container runner for every plugin when Docker is here (a Mac); else Bubblewrap's runner, whose self-test says why
    plugins are unavailable. A network plugin with no container runner is unavailable: never on the host network."""
    runner = PluginRunner(home=home, store=store)
    container = ContainerRunner(home=home, store=store, settings=settings, web_port=web_port)
    docker = container.unavailable() is None
    # Dom fetches the image itself only into Docker Desktop's VM (a Mac). On Linux, Bubblewrap or not, the owner pulls
    # it on purpose: a pull once crashed the Pi.
    container.pull = desktop_network.in_vm()
    if runner.unavailable() is None and os.access(runner.bwrap, os.X_OK):
        container.pull = False
        runner.online = container if docker else None
        return runner
    return container if docker else runner
