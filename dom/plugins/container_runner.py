"""Plugins in a throwaway Docker container, for hosts without Bubblewrap (plugins-as-builds spec §1, decision 4).

Dominic Dev runs on macOS, which has no Bubblewrap, so there each plugin call starts a fresh `docker run --rm` from a
pinned image: Python with nothing added. The approved bytes are copied to a temporary folder, hashed again, and mounted
read-only at /plugin, with Dom's own `_dom` read-only at /dom. Nothing else from the home is mounted. The container is
read-only, runs as nobody (65534) with no capabilities, no new privileges, Docker's default seccomp profile, 32
processes, the manifest's memory, one CPU and a small /tmp. An offline plugin gets `--network none`; a network plugin
joins the desktop's network, which has the internet but not the LAN (dom.desktop.network). The container kills itself
a little after the manifest's timeout, and Dom removes it after every call, whatever happened.

The protocol, the one-process lock, output and storage limits are PluginRunner's own (dom/plugins/runner.py). Dom picks
this runner only when Bubblewrap is missing (`choose`); its self-test runs the probe through it, and plugins are
unavailable when the probe fails, as they are for Bubblewrap.
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import shutil
import socket
import subprocess
import threading
from importlib.resources import files
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Callable

from dom.config import DesktopConfig
from dom.desktop import network as desktop_network
from dom.plugins.manifest import Manifest, Plugin, read_plugin
from dom.plugins.runner import (
    FILE_BYTES, OPEN_FILES, TMP_BYTES, PluginError, PluginRunner, exchange,
)

if TYPE_CHECKING:
    from dom.store import Store

log = logging.getLogger(__name__)

# python:3.12-slim-trixie (3.12.16), the multi-arch index, by digest: the same bytes on every host.
IMAGE = "python:3.12-slim-trixie@sha256:5e2bdb1b0d542d5039cffb8181c65930093949194a65c365dfb1b0fe13a4fa5b"
USER = "65534:65534"
PROCESSES = 32
START_SECONDS = 5  # the container's own start, on top of the manifest's timeout
BACKSTOP = 5  # the container kills itself this long after Dom stopped waiting
DOCKER_SECONDS = 30  # one docker CLI call that is not the plugin itself (inspect, rm)
PULL_SECONDS = 600
STDERR_KEPT = 500  # bytes of the plugin's stderr kept for the log
LABEL = "dom.plugin=1"
LAN_SECONDS = 3
_BOOTSTRAP = (
    'import runpy, sys; sys.path.insert(0, "/dom"); sys.path.append("/plugin"); '
    'runpy.run_path("/plugin/main.py", run_name="__main__")'
)
_PROBE_MAIN = """\
import os, socket, threading
from _dom import tool, run


def denied(action):
    try:
        action()
    except OSError:
        return True
    return False


def reach(target, seconds):
    host, _, port = target.rpartition(":")
    try:
        socket.create_connection((host, int(port)), timeout=seconds).close()
        return "open"
    except socket.timeout:
        return "timeout"
    except ConnectionRefusedError:
        return "refused"
    except OSError:
        return "unreachable"


@tool
def probe(path, home, network, control="", targets=(), seconds=3):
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
    if not denied(lambda: open("/plugin/probe-write", "w")):
        problems.append("/plugin is writable")
    if not denied(lambda: open("/probe-write", "w")):
        problems.append("the root filesystem is writable")
    if network:
        results = {}

        def check(target):
            results[target] = reach(target, seconds)

        threads = [threading.Thread(target=check, args=(target,)) for target in targets]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        for target in targets:
            if results.get(target) != "timeout":
                problems.append(f"the LAN address {target} gave {results.get(target)}, not a timeout")
    else:
        with open("/proc/net/route") as file:
            if file.read().splitlines()[1:]:
                problems.append("an IPv4 route out")
        if control and reach(control, seconds) != "unreachable":
            problems.append(f"{control} did not fail at once")
    return "; ".join(problems) or "ok"


run()
"""


def _readable(folder: Path) -> None:
    """Let the container's user (nobody) read what Dom wrote: a bind mount shows the host's owner and modes."""
    for path in (folder, *folder.rglob("*")):
        path.chmod(0o755 if path.is_dir() else 0o644)


def _drain(stream, kept: bytearray) -> None:
    """Read the plugin's stderr to its end, keeping only the start: the docker CLI never blocks on it, and a plugin
    that writes without end costs Dom nothing."""
    try:
        while chunk := stream.read(65536):
            if len(kept) < STDERR_KEPT:
                kept.extend(chunk[:STDERR_KEPT - len(kept)])
    except (OSError, ValueError):
        pass


def _answers(target: str) -> bool:
    """Whether `target` answers a TCP connect from this host (connected or refused): only then does its timeout
    inside the container prove the LAN is cut off. A switched-off device proves nothing."""
    host, _, port = target.rpartition(":")
    try:
        socket.create_connection((host, int(port)), timeout=LAN_SECONDS).close()
    except ConnectionRefusedError:
        return True
    except (OSError, ValueError):
        return False
    return True


class ContainerRunner(PluginRunner):
    """PluginRunner's interface (self_test, trial, run_request, active, is_running), each call in a fresh container."""

    kind = "container"
    PROBE_MAIN = _PROBE_MAIN

    def __init__(self, *, home: Path, store: Store | None = None, settings: DesktopConfig, docker: str | None = None,
                 run: Callable[..., subprocess.CompletedProcess] = subprocess.run):
        super().__init__(home=home, store=store)
        self.settings = settings
        self.docker = docker or shutil.which("docker") or "docker"
        self._run = run

    def unavailable(self) -> str | None:
        if shutil.which(self.docker) is None:
            return "Plugins need Bubblewrap, or Docker for the container runner."
        return None

    def _probe_key(self) -> tuple:
        settings = self.settings
        return (self.docker, self.home, IMAGE, settings.network, settings.subnet, tuple(settings.lan_probes),
                settings.probe_control)

    def _docker(self, *args: str, seconds: float = DOCKER_SECONDS) -> subprocess.CompletedProcess:
        try:
            return self._run([self.docker, *args], capture_output=True, timeout=seconds)
        except subprocess.TimeoutExpired:
            raise PluginError(f"docker {args[0]} did not finish in time") from None

    def _probe(self) -> str:
        """The image first (pulled by digest when it is missing), then the probe offline and online."""
        if self._docker("image", "inspect", "--format", "{{.Id}}", IMAGE).returncode:
            log.info("pulling the plugin image %s", IMAGE)
            if self._docker("pull", "--quiet", IMAGE, seconds=PULL_SECONDS).returncode:
                return f"could not pull the plugin image {IMAGE}"
        return super()._probe()

    def _probe_args(self, network: bool) -> dict:
        """Offline: the public control address, which must fail at once. Online: the LAN targets that answer from this
        host, which must all time out from the desktop's network."""
        settings = self.settings
        if not network:
            return {"control": settings.probe_control, "seconds": LAN_SECONDS}
        inspect = self._docker("network", "inspect", settings.network)
        try:
            if inspect.returncode:
                raise ValueError
            desktop_network.verify_network(json.loads(inspect.stdout)[0], settings.subnet)
            targets = desktop_network.lan_targets(settings.lan_probes)
        except (ValueError, LookupError, TypeError):
            raise PluginError("the desktop network is missing or not the configured bridge; run dom desktop-setup") from None
        live = [target for target in targets if _answers(target)]
        if not live:
            raise PluginError("no [desktop] lan_probes target answers from this host, so the probe would prove nothing")
        return {"targets": live, "seconds": LAN_SECONDS}

    def argv(self, name: str, folder: Path, lib: Path, manifest: Manifest, network: bool) -> list[str]:
        seconds = manifest.timeout_seconds
        memory = f"{manifest.memory_mb}m"
        return [
            self.docker, "run", "--rm", "-i", "--name", name, "--pull=never",
            "--network", self.settings.network if network and manifest.network else "none",
            "--read-only", "--user", USER, "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--pids-limit", str(PROCESSES), "--memory", memory, "--memory-swap", memory, "--cpus", "1",
            "--tmpfs", f"/tmp:rw,nosuid,nodev,noexec,size={TMP_BYTES}",
            "--ulimit", f"nofile={OPEN_FILES}:{OPEN_FILES}", "--ulimit", f"fsize={FILE_BYTES}:{FILE_BYTES}",
            "--ulimit", "core=0:0", "--ulimit", f"cpu={seconds}:{seconds}",
            "--no-healthcheck", "--log-driver", "none", "--label", LABEL, "--workdir", "/plugin",
            "--mount", f"type=bind,source={folder},target=/plugin,readonly",
            "--mount", f"type=bind,source={lib},target=/dom,readonly",
            "--entrypoint", "/usr/bin/timeout", IMAGE, "-s", "KILL", f"{seconds + START_SECONDS + BACKSTOP}s",
            "/usr/bin/env", "-i", "PATH=/usr/local/bin:/usr/bin:/bin", "/usr/local/bin/python3", "-I", "-S", "-c",
            _BOOTSTRAP,
        ]

    def _execute_locked(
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
            name = f"dom-plugin-{secrets.token_hex(8)}"
            process = subprocess.Popen(
                self.argv(name, folder, lib, snapshot.manifest, network), stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
            )
            errors = bytearray()
            reader = threading.Thread(target=_drain, args=(process.stderr, errors), daemon=True)
            reader.start()
            try:
                return exchange(
                    process, request, snapshot.manifest.timeout_seconds + START_SECONDS, structured=structured,
                    save_storage=save_storage,
                )
            except PluginError as error:
                reader.join(1)
                detail = bytes(errors).decode("utf-8", "replace").strip()
                if detail:  # logged for the operator only; the model sees the plain error
                    log.warning("plugin %s failed: %s (%s)", snapshot.manifest.name, error, detail)
                raise
            finally:
                self.remove(name)
                reader.join(1)
                if process.stderr is not None:
                    process.stderr.close()

    def remove(self, name: str) -> None:
        """Remove the call's container, whatever it is doing: `--rm` does it on a clean exit, and this does it after a
        timeout or when the docker CLI was killed. Never raises."""
        try:
            self._docker("rm", "-f", name)
        except (PluginError, OSError) as error:
            log.warning("could not remove plugin container %s (%s)", name, error)


def choose(home: Path, store: Store | None, settings: DesktopConfig) -> PluginRunner:
    """Bubblewrap where it exists (the Pi); else the container runner when Docker is here (a Mac); else Bubblewrap's
    runner, whose self-test says why plugins are unavailable."""
    runner = PluginRunner(home=home, store=store)
    if runner.unavailable() is None and os.access(runner.bwrap, os.X_OK):
        return runner
    container = ContainerRunner(home=home, store=store, settings=settings)
    return container if container.unavailable() is None else runner

