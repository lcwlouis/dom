"""Local and remote sandbox lifecycle."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import secrets
import shutil
import sys
import tarfile
import time
from collections.abc import Awaitable, Callable, Collection
from contextlib import contextmanager, nullcontext, suppress
from pathlib import Path
from typing import Literal, TypeVar

import httpx

from dom import projects, workspace
from dom.config import Config, DesktopHost
from dom.desktop import fonts, network, offline
from dom.desktop.client import BROWSER_OPEN, GATEWAY_OPEN, SandboxClient, SandboxError

Status = Literal["off", "stopped", "starting", "ready", "stopping", "error"]
T = TypeVar("T")
log = logging.getLogger(__name__)
DEFAULT = "default"  # the name of the container that existed before there could be more than one
CONTAINER = "dom-desktop"
# The container of Dom's self-directed tasks (W13). Containers share the desktop bridge, so it runs only while
# every other local container is stopped, and no other may start while it runs.
SELF_WORK = projects.OWN_CONTAINER  # "self-work"
# The container of tasks that groups and friends ask for. It has no browser profile on disk (the profile lives in the
# container and goes with it), none of the owner's mounts, and no logins; the owner's own tasks never run in it.
GUEST = "guest"
# Run in a throwaway container with the workspace mounted: the uid of the desktop's own user, then a write and a delete
# in the folder made as that user. The image starts as root and creates that user (USER, with uid USER_UID and gid
# USER_GID) in its entrypoint, which this probe skips with `--entrypoint sh`, so the uid comes from the image's env (an
# image without USER_UID names a user that already exists). The write runs as that uid with setpriv (the image has no
# su), which drops root's capabilities, so it is a real permission check.
def write_probe(mount: str) -> str:
    """The probe for a folder mounted at `mount` (an absolute path of plain characters)."""
    return (
        'uid="${USER_UID:-}"; gid="${USER_GID:-}"; '
        'if [ -z "$uid" ]; then uid=$(id -u "${USER:-gem}") || exit 1; gid=$(id -g "${USER:-gem}") || exit 1; fi; '
        '[ -n "$gid" ] || gid="$uid"; echo "$uid"; '
        f'setpriv --reuid="$uid" --regid="$gid" --clear-groups sh -c \'f={mount}/.dom-probe-$$; : > "$f" && rm -f "$f"\''
    )


WORKSPACE_PROBE = write_probe(workspace.MOUNT)
# Docker Desktop (macOS) shares host folders through its VM with ownership mapped: whatever uid writes in the container,
# the host sees Dom's user as the owner. So a passing write probe is enough there, whatever uid the container runs as.
OWNERS_MAPPED = sys.platform == "darwin"
CONTAINER_MEMORY_MB = 1600  # the --memory limit of a local container
DESKTOP_USER = "gem"  # the image's own user, which its entrypoint makes and runs the browser and tools as
# A local container starts with no capabilities but these. The image's entrypoint runs as root to make its user, own its
# folders and start its services as that user (CHOWN, DAC_OVERRIDE, FOWNER, SETUID, SETGID, KILL), and Chromium's
# sandbox needs SYS_CHROOT. Docker's other defaults (MKNOD, NET_RAW, NET_BIND_SERVICE, SETFCAP, SETPCAP, FSETID,
# AUDIT_WRITE) are dropped. Checked against the image on 2026-12-06: without SYS_CHROOT the browser never starts.
# A non-root --user or a --read-only root cannot be used: the entrypoint runs groupadd and useradd, writing /etc.
CAPABILITIES = ("CHOWN", "DAC_OVERRIDE", "FOWNER", "SETUID", "SETGID", "KILL", "SYS_CHROOT")
CAPABILITY_ARGS = ("--cap-drop", "ALL", *(arg for cap in CAPABILITIES for arg in ("--cap-add", cap)))
SECCOMP_PROFILE = Path(__file__).resolve().with_name("seccomp-chromium.json")
# Read-only stand-ins for two of the image's nginx files, so its API gateway asks for the key on every request
# (issue #233; dom/desktop/gateway). The image's entrypoint fills them in at start. A container whose gateway still
# answers without the key is removed before Dom uses it (SandboxClient.gateway_open).
GATEWAY = Path(__file__).resolve().with_name("gateway")
GATEWAY_FILES = ("nginx-server-with-auth.conf", "nginx-server-port-proxy.conf.template")
GATEWAY_MOUNTS = tuple(arg for name in GATEWAY_FILES for arg in ("-v", f"{GATEWAY / name}:/opt/gem/{name}:ro"))
# The desktop's own browser must not reach the image's keyless services on the container's loopback (issue #237;
# client.KEYLESS_PORTS): a managed Chromium policy, mounted read-only and named to sort after the image's own policy
# files, so it wins where they disagree, and two switches. LocalNetworkAccessChecksWebSockets puts websockets under
# Local Network Access too (Chromium 146 leaves them out, and the VNC bridge on 6080 has no password). The address
# override makes the API's own port count as public, so the start-time check (SandboxClient.browser_open) can load a
# page there that stands in for any web site; that port wants the key anyway.
BROWSER_POLICY = Path(__file__).resolve().with_name("browser-policy.json")
BROWSER_POLICY_MOUNT = ("-v", f"{BROWSER_POLICY}:/etc/chromium/policies/managed/zz-dom-loopback-guard.json:ro")
BROWSER_ARGS = "--enable-features=LocalNetworkAccessChecksWebSockets --ip-address-space-overrides=127.0.0.1:8080=public"
LAN_REACHABLE = "LAN reachable from the sandbox; run dom desktop-setup"
REMOTE_UNCONFIRMED = (
    "remote desktop not started: set [desktop] remote_isolation_confirmed = true once the remote host blocks access to your LAN"
)


# The stages of a local cold start, in order, in words for the dashboard. Only code names and these fixed words leave the
# sandbox: never a host, address, folder or key.
STAGES = {
    "queue": "Waiting for its turn on this machine",
    "image": "Checking the desktop image",
    "network": "Checking the desktop network",
    "lan": "Finding devices to test the firewall with",
    "firewall": "Testing that the desktop can't reach your LAN",
    "previous": "Clearing the last container",
    "folders": "Checking the shared folders",
    "container": "Creating the container",
    "services": "Waiting for the desktop's services",
    "gateway": "Checking that its services ask for the key",
    "browser": "Waiting for the browser",
    "loopback": "Checking what the browser can reach",
    "cleanup": "Removing the container after a failed start",
}


class Startup:
    """One cold start's stages, each with the moment it began. Read without a lock, so it answers during the start."""

    def __init__(self, clock: Callable[[], float]):
        self._clock = clock
        self.began: list[tuple[str, float]] = []
        self.enter("queue")

    def enter(self, stage: str) -> None:
        self.began.append((stage, self._clock()))

    def progress(self) -> dict:
        stage = self.began[-1][0]
        return {"stage": stage, "label": STAGES[stage], "elapsed_seconds": int(self._clock() - self.began[0][1])}

    def summary(self, outcome: str) -> str:
        """How it ended and what each stage took, for the log."""
        now = self._clock()
        ends = [at for _, at in self.began[1:]] + [now]
        stages = ", ".join(f"{stage} {end - at:.1f}s" for (stage, at), end in zip(self.began, ends, strict=True))
        during = "" if outcome == "ready" else f" during {[stage for stage, _ in self.began if stage != 'cleanup'][-1]}"
        return f"{outcome}{during} after {now - self.began[0][1]:.1f}s: {stages}"


def valid_remote_url(value: str) -> bool:
    try:
        url = httpx.URL(value)
    except httpx.InvalidURL:
        return False
    return url.scheme in ("http", "https") and bool(url.host)


def container_name(name: str) -> str:
    """The Docker name of a desktop container: the original name for the default one, a suffix for the rest."""
    return CONTAINER if name == DEFAULT else f"{CONTAINER}-{name}"


def desktop_profile_path(config: Config, name: str = DEFAULT) -> Path:
    """Where a container keeps its browser profile (and so its logins), outside DOM_HOME."""
    home = config.home.resolve()
    setting = config.desktop.profile_dir
    profile = (home / setting if setting else home.parent / "desktop-profile").resolve()
    if name != DEFAULT:
        profile = profile.with_name(f"{profile.name}-{name}")
    if profile.is_relative_to(home) or home.is_relative_to(profile):
        raise SandboxError("desktop profile must be outside DOM_HOME")
    return profile


def workspace_volume(config: Config, name: str = DEFAULT) -> tuple[str, ...]:
    """The `docker run` arguments that mount the shared workspace at /workspace, or none for Dom's self-directed
    and guest containers, which never see the owner's files."""
    if name in (SELF_WORK, GUEST):
        return ()
    try:
        folder = workspace.ensure_workspace(config.home)
    except (OSError, workspace.WorkspaceError) as error:
        raise SandboxError(f"could not prepare the workspace folder ({error})") from None
    return ("-v", f"{folder.resolve()}:{workspace.MOUNT}")


class NetworkUntouched(SandboxError):
    """The cut (dom.desktop.offline) never started, so it changed nothing."""


class Refused(SandboxError):
    """A container was not started because its host is full or short of memory. Nothing is broken: try later."""


def read_free_memory_mb(meminfo: str = "/proc/meminfo") -> int | None:
    """This machine's available memory (MemAvailable), or None where /proc/meminfo is unavailable."""
    try:
        for line in Path(meminfo).read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) // 1024
    except (OSError, ValueError, IndexError):
        pass
    return None


async def _finish_before_cancel(operation: Awaitable[T]) -> T:
    """Keep the caller's lock until a Docker mutation settles, even on repeated cancellation."""
    call = asyncio.ensure_future(operation)
    try:
        return await asyncio.shield(call)
    except asyncio.CancelledError:
        drained = asyncio.gather(call, return_exceptions=True)
        while not drained.done():
            with suppress(asyncio.CancelledError):
                await asyncio.shield(drained)
        raise


class Host:
    """A machine that runs desktop containers, with the limits that protect it.

    Starts on one host are serialized by `start_lock`, so two containers cannot both pass the check for
    the last free slot, and each memory reading sees the container that started before it."""

    def __init__(self, config: DesktopHost, *, free_memory: Callable[[], int | None] = read_free_memory_mb):
        self.config = config
        self.free_memory = free_memory
        self.sandboxes: dict[str, LocalSandbox | RemoteSandbox] = {}
        self.start_lock = asyncio.Lock()

    def register(self, sandbox: LocalSandbox | RemoteSandbox) -> None:
        self.sandboxes[sandbox.name] = sandbox

    def running(self, besides: str, busy: Collection[str] = ()) -> list[str]:
        """Containers that hold a slot: started or starting, or with a task queued for them."""
        names = {name for name, other in self.sandboxes.items()
                 if other.status() in ("starting", "ready", "stopping") or getattr(other, "removal_failed", False)}
        return sorted((names | set(busy)) - {besides})

    async def refusal(self, sandbox: LocalSandbox | RemoteSandbox, *, busy: Collection[str] = (), memory: bool = True) -> str | None:
        """Why `sandbox` may not start now, or None. `memory=False` skips a reading that would cost a request."""
        settings = self.config
        if settings.mode == "local":
            # Containers share the desktop bridge. A container that runs pages nobody vetted (Dom's own tasks, a task
            # for a chat) runs only while every other local container is stopped, and nothing starts beside it.
            if sandbox.name in (SELF_WORK, GUEST):
                others = sorted(({name for name, other in self.sandboxes.items()
                                  if other.status() not in ("stopped", "off")} | set(busy)) - {sandbox.name})
                if others:
                    who = "Dom's own tasks" if sandbox.name == SELF_WORK else "Tasks for a chat"
                    return f"{who} run only while no other desktop container is running ({', '.join(others)})"
            else:
                holding = self.running(sandbox.name, busy)
                if SELF_WORK in holding:
                    return "Dom's own task is using the desktop; cancel it on the Own work page or wait for it to finish"
                if GUEST in holding:
                    return "Dom is on a task for a chat; try again when it has finished"
        holding = self.running(sandbox.name, busy)
        if len(holding) >= settings.max_containers:
            return (
                f"host {settings.name} already runs its limit of {settings.max_containers} desktop "
                f"container{'s' if settings.max_containers != 1 else ''} ({', '.join(holding)}); "
                "wait for one to finish, or raise max_containers"
            )
        floor = settings.memory_floor_mb
        if floor and memory:
            free = await sandbox.free_memory_mb()
            if free is None:
                return f"could not read free memory on host {settings.name}, so no container was started"
            need = sandbox.memory_mb + floor
            if free < need:
                return (
                    f"not enough free memory on host {settings.name}: {free} MB free, {need} MB needed "
                    f"({sandbox.memory_mb} MB for the container plus the {floor} MB floor)"
                )
        return None

    async def admit(self, sandbox: LocalSandbox | RemoteSandbox) -> None:
        if reason := await self.refusal(sandbox):
            raise Refused(reason)

    def claim_port(self, name: str, base: int) -> int:
        taken = {other.port for other in self.sandboxes.values() if other.name != name and other.status() != "stopped"}
        return next(port for port in range(base, 65536) if port not in taken)


class RemoteSandbox:
    memory_mb = 0  # Dom does not start this sandbox, so it does not know its limit
    port = None
    workspace_mounted = False  # a remote host cannot see Dom's folders
    projects_mounted = False

    def __init__(
        self, url: str, api_key: str | None, *, http: httpx.AsyncClient | None = None, isolation_confirmed: bool = False,
        name: str = DEFAULT, host: Host | None = None,
    ):
        self.name = name
        self.host = host
        if host is not None:
            host.register(self)
        self._isolation_confirmed = isolation_confirmed
        self._http = http or httpx.AsyncClient(trust_env=False)
        self._owns_http = http is None
        self._lock = asyncio.Lock()
        self._status: Status = "stopped"
        self.error: str | None = None
        self.client: SandboxClient | None = None
        if not valid_remote_url(url):
            self._status = "error"
            self.error = "desktop URL is missing or invalid"
        else:
            self._remote = SandboxClient(url, api_key, self._http)

    def status(self) -> Status:
        return self._status

    async def ensure_running(self) -> SandboxClient:
        async with self._lock:
            if not hasattr(self, "_remote"):
                raise SandboxError(self.error)
            if not self._isolation_confirmed:
                self.client = None
                self._status = "error"
                self.error = REMOTE_UNCONFIRMED
                raise SandboxError(self.error)
            self._status = "starting"
            try:
                await self._remote.health()
                # A remote sandbox with a key must ask for it on every request, as a local one does (issue #233). One
                # without a key is open by the owner's choice, and nothing here would make it less so.
                what = await self._remote.gateway_open() if self._remote.has_key else None
            except SandboxError:
                self.client = None
                self._status = "error"
                self.error = "remote health check failed"
                raise SandboxError(self.error) from None
            except asyncio.CancelledError:
                self._status = "ready" if self.client else "stopped"
                raise
            if what is not None:
                self.client = None
                self._status = "error"
                self.error = GATEWAY_OPEN.format(what=what)
                raise SandboxError(self.error)
            if self.host is None:
                return self._ready()
            # Admission and taking the slot happen together under the host's lock, as for a local start.
            async with self.host.start_lock:
                try:
                    await self.host.admit(self)
                except Refused as exc:
                    self.client = None
                    self._status = "stopped"
                    self.error = str(exc)
                    raise SandboxError(self.error) from None
                return self._ready()

    def _ready(self) -> SandboxClient:
        self.client = self._remote
        self._status = "ready"
        self.error = None
        return self.client

    async def free_memory_mb(self) -> int | None:
        """The remote machine's MemAvailable, read through the sandbox's own shell."""
        try:
            result = await self._remote.bash("awk '/^MemAvailable:/ {print int($2 / 1024)}' /proc/meminfo")
            text = result.get("stdout") if isinstance(result, dict) and result.get("exit_code") == 0 else None
            return int(str(text).strip())
        except (SandboxError, ValueError):
            return None

    def touch(self) -> None:
        pass

    def in_use(self):
        return nullcontext()

    async def reset_guest(self) -> None:
        """Reset a dedicated remote guest sandbox between tasks: blank page, clear browser storage/clipboard,
        and wipe outbox + temp files. On failure the sandbox is marked error so no task runs on dirty state."""
        client = await self.ensure_running()
        try:
            await client.navigate("about:blank")
            await client._eval_raw(
                "(() => { try { localStorage.clear(); } catch (e) {} "
                "try { sessionStorage.clear(); } catch (e) {} "
                "try { document.cookie.split(';').forEach(c => { const n = c.split('=')[0].trim(); if (n) document.cookie = n + '=;expires=Thu, 01 Jan 1970 00:00:00 GMT;path=/'; }); } catch (e) {} "
                "return true; })()"
            )
            await client.clear_clipboard()
            res = await client.bash("rm -rf /home/gem/outbox/* /tmp/dom-guest-* /tmp/*.png /tmp/screenshot*.png")
            if not isinstance(res, dict) or res.get("exit_code") not in (0, None):
                raise SandboxError("cleanup command failed")
        except Exception as exc:
            self._status = "error"
            self.error = f"remote guest sandbox could not be reset: {exc}"
            raise SandboxError(self.error) from None

    async def close(self) -> None:
        if self._owns_http:
            await self._http.aclose()


class LocalSandbox:
    memory_mb = CONTAINER_MEMORY_MB

    @property
    def workspace_mounted(self) -> bool:
        """Whether the running container has the workspace at /workspace: only after a start that checked it."""
        return self._workspace_mounted

    @property
    def projects_mounted(self) -> bool:
        """Whether the running container has the projects folder at /projects, where builds work."""
        return self._projects_mounted

    def __init__(
        self, config: Config, run=asyncio.create_subprocess_exec, *, http=None, clock=time.monotonic,
        name: str = DEFAULT, host: Host | None = None,
    ):
        self.config = config
        self.name = name
        self.container = container_name(name)
        self.port = config.desktop.port
        self.host = host
        if host is not None:
            host.register(self)
        self._run = run
        self._http = http or httpx.AsyncClient(trust_env=False)
        self._owns_http = http is None
        self._clock = clock
        self._last_use = clock()
        self._users = 0
        self._lock = asyncio.Lock()
        self._idle_task: asyncio.Task | None = None
        self._status: Status = "off" if config.desktop_mode == "off" else "stopped"
        self._workspace_mounted = False
        self._projects_mounted = False
        self.start_admitted = False
        self._prepared_for: int | None = None
        self._prepared_until: float | None = None
        self.reserved: Callable[[], bool] = lambda: False  # worker admission, queued work and handoffs
        self.error: str | None = None
        # The last removal of this container failed (Docker could not stop it, remove it, or say it was gone): the
        # container may still be there, as a build left it. Cleared once it is gone.
        self.removal_failed = False
        self.client: SandboxClient | None = None
        # Told once, with a short message, when the LAN probe stops a start.
        self.alert: Callable[[str], Awaitable[None]] | None = None
        self._alerted = False
        # Called whenever this container stops (explicit stop, idle stop, reset or close).
        self.on_stop: Callable[[], None] | None = None
        self._startup: Startup | None = None  # the cold start under way
        self._image_key: str | None = None  # the image of the last start, for its font index (dom.desktop.fonts)
        self._fonts_task: asyncio.Task | None = None  # one try for each run of Dom

    def status(self) -> Status:
        return self._status

    def startup(self) -> dict | None:
        """The cold start under way: its `stage`, that stage's `label` and the whole `elapsed_seconds`; else None."""
        return self._startup.progress() if self._startup is not None and self._status == "starting" else None

    def _stage(self, stage: str) -> None:
        if self._startup is not None:
            self._startup.enter(stage)

    def _log_startup(self, outcome: str) -> None:
        # The owner can name a container, so the log says only which kind it is.
        kind = self.name if self.name in (DEFAULT, SELF_WORK, GUEST) else "named"
        if self._startup is not None:
            log.info("desktop cold start (%s) %s", kind, self._startup.summary(outcome))

    def touch(self) -> None:
        self._last_use = self._clock()
        self._prepared_for = None
        self._prepared_until = None

    @contextmanager
    def in_use(self):
        self._users += 1
        self.touch()
        try:
            yield
        finally:
            self._users -= 1
            self.touch()

    async def _docker(self, *args: str, env: dict[str, str] | None = None) -> tuple[int, bytes]:
        extra = {} if env is None else {"env": {**os.environ, **env}}
        try:
            process = await self._run(
                "docker", *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, **extra,
            )
            stdout, _ = await process.communicate()
        except OSError:
            raise SandboxError("Docker is unavailable") from None
        return process.returncode, stdout

    async def _docker_to_completion(self, *args: str, env: dict[str, str] | None = None) -> tuple[int, bytes]:
        """A cancelled `docker run` leaves its CLI running, and it may still create the container.
        Wait for it so cleanup sees the container."""
        return await _finish_before_cancel(self._docker(*args, env=env))

    async def _exited(self) -> bool:
        """Whether the container exists and has stopped: its entrypoint gave up. Any doubt says no."""
        try:
            code, running = await self._docker("container", "inspect", "--format", "{{.State.Running}}", self.container)
        except SandboxError:
            return False
        return code == 0 and running.strip() == b"false"

    async def _discard(self) -> bool:
        """Best effort: nothing else owns the container, so stop and remove it whatever state it is in.
        Failures are logged; the result (also kept in `removal_failed`) says whether the container is gone."""
        try:
            gone = True
            if await self._state() is not None:
                for verb in ("stop", "rm"):
                    if (await self._docker_to_completion(verb, self.container))[0]:
                        log.warning("could not %s the desktop container", verb)
                        gone = False
        except SandboxError:
            log.warning("could not discard the desktop container: Docker could not remove it or say it was gone")
            gone = False
        self.removal_failed = not gone
        return gone

    async def _finish_discard(self) -> None:
        """Keep the slot until Docker confirms removal. An uncertain outcome is retryable."""
        gone = False
        try:
            gone = await self._discard()
        finally:
            self.client = None
            self.removal_failed = not gone
            self._status = "stopped" if gone else "error"
            self.error = None if gone else "could not remove the desktop container"
            if gone and self.on_stop is not None:
                self.on_stop()

    async def _state(self) -> bytes | None:
        """Whether this container runs (`b"true"` or `b"false"`), or None only when Docker says it has no such
        container. Raises SandboxError when Docker can't say: an inspect that failed for another reason (the daemon,
        say) is never taken for a container that is gone."""
        code, running = await self._docker("container", "inspect", "--format", "{{.State.Running}}", self.container)
        if code == 0:
            return running.strip()
        code, names = await self._docker("ps", "-a", "--filter", f"name=^{self.container}$", "--format", "{{.Names}}")
        if code or self.container in names.decode(errors="replace").split():
            self.removal_failed = True
            raise SandboxError("Docker could not say whether the desktop container is gone")
        return None

    async def _remove_container(self, running: bool) -> None:
        if running and (await self._docker_to_completion("stop", self.container))[0]:
            self.removal_failed = True
            raise SandboxError("could not stop the desktop container")
        if (await self._docker_to_completion("rm", self.container))[0]:
            self.removal_failed = True
            raise SandboxError("could not remove the desktop container")
        self.removal_failed = False

    async def retry_removal(self) -> bool:
        """Try once more to remove a container whose removal failed (dom.desktop.worker: after a build it must go
        before any task runs). True when it is gone and this container can start again."""
        async with self._lock:
            if self._status != "error" or not self.removal_failed:
                return self._status != "error"
            try:
                await self._stop()
            except SandboxError as exc:
                log.warning("the desktop container still could not be removed (%s)", exc)
                return False
            return True

    async def ensure_running(self, *, preparation: int | None = None, card_seconds: float | None = None) -> SandboxClient:
        deadline = None if card_seconds is None else self._clock() + card_seconds
        async with self._lock:
            if self._status == "off":
                raise SandboxError("desktop is off")
            if self._status == "ready" and self.client is not None:
                self.touch()
                return self.client
            self._startup = Startup(self._clock)
            self._status = "starting"
            self.error = None
            start_lock = None
            try:
                if self.host is not None:
                    # A queued start must see the result of cleanup, even when this start is cancelled.
                    await self.host.start_lock.acquire()
                    start_lock = self.host.start_lock
                    await self.host.admit(self)
                    if deadline is not None and self._clock() >= deadline:
                        raise Refused("desktop approval expired")
                    self.start_admitted = True
                await self._start()
                self._log_startup("ready")
            except Refused as exc:
                self._status = "stopped"  # nothing is wrong with this container; the host is full
                self.error = None if preparation is not None else str(exc)
                raise
            except (SandboxError, OSError) as exc:
                self._status = "error"
                error = self.error = str(exc) if isinstance(exc, SandboxError) else "could not prepare desktop profile"
                if preparation is not None and not self.removal_failed and self.error != LAN_REACHABLE:
                    # A speculative failure must not take a future approval offline. Retry from scratch only
                    # when the container is verifiably absent. Every real start still checks the firewall.
                    self.start_admitted = False
                    self._status = "stopping"
                    gone = False
                    try:
                        with suppress(SandboxError):
                            gone = await self._state() is None
                    finally:
                        self.removal_failed = not gone
                        self._status = "stopped" if gone else "error"
                        if gone:
                            self.error = None
                self._log_startup("failed")
                raise SandboxError(error) from None
            except asyncio.CancelledError:
                self._status = "stopping"
                self.start_admitted = False
                self._log_startup("cancelled")
                await _finish_before_cancel(self._finish_discard())
                raise
            finally:
                self.start_admitted = False
                self._startup = None
                if start_lock is not None:
                    start_lock.release()
            self._status = "ready"
            self.touch()
            self._prepared_for = preparation
            self._prepared_until = deadline
            if self._idle_task is None or self._idle_task.done():
                self._idle_task = asyncio.create_task(self._watch_idle())
            assert self.client is not None
            return self.client

    async def free_memory_mb(self) -> int | None:
        return self.host.free_memory() if self.host is not None else None

    async def exec_helper(self, code: str) -> dict:
        """Dom's helper code in this running container, started from this machine with `docker exec` as the desktop's
        user: the system Python by its full path, isolated, with the code on stdin. No shell of the container, and so
        no ~/.bashrc, PATH entry or user site the build could have changed, chooses what runs."""
        try:
            process = await self._run(
                "docker", "exec", "-i", "-u", DESKTOP_USER, self.container, "/usr/bin/timeout", "-s", "KILL", "100s",
                "/usr/bin/python3", "-I", "-",
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
        except OSError:
            raise SandboxError("Docker is unavailable") from None
        try:
            async with asyncio.timeout(120):
                stdout, stderr = await process.communicate(code.encode())
        except TimeoutError:
            with suppress(ProcessLookupError):
                process.kill()
            raise SandboxError("the helper did not finish in time") from None
        return {"exit_code": process.returncode, "stdout": stdout.decode("utf-8", errors="replace"),
                "stderr": stderr.decode("utf-8", errors="replace")}

    async def cut_internet(self) -> dict:
        """Cut this container off for a build (dom.desktop.offline): its routes, its DNS and, with `tc`, every packet
        out but ARP and replies to the network's gateway. Returns what the check inside it found once the cut was
        made. Raises NetworkUntouched when the helper never ran, and SandboxError when the cut could not be made or
        proven; then the caller removes the container, which may be half cut."""
        settings = self.config.desktop
        code, output = await self._docker("container", "inspect", "--format", "{{.Id}} {{.Image}}", self.container)
        ids = output.decode(errors="replace").split()
        if code or len(ids) != 2:
            raise NetworkUntouched("could not find the desktop container")
        code, output = await self._docker("network", "inspect", settings.network)
        try:
            if code:
                raise ValueError
            gateway = offline.gateway_ip(network.gateway(json.loads(output)[0], settings.subnet))
            argv = offline.helper_argv(ids[0], ids[1], f"dom-offline-{secrets.token_hex(6)}", offline.CUT, gateway)
        except (ValueError, LookupError, TypeError):
            raise NetworkUntouched("could not read the desktop container's network or image") from None
        name = argv[argv.index("--name") + 1]
        call = asyncio.ensure_future(self._docker(*argv))
        try:
            async with asyncio.timeout(offline.SECONDS):
                code, _ = await asyncio.shield(call)
        except TimeoutError:
            # It joins the container by id, so even a helper Docker starts late can only reach this container,
            # which the caller removes.
            with suppress(SandboxError):
                await self._docker("rm", "-f", name)
            await asyncio.gather(call, return_exceptions=True)
            raise SandboxError("the network helper did not finish in time") from None
        if code:
            raise SandboxError("Dom could not cut the desktop's internet")
        found = await self.check_network()
        if not offline.is_cut(found):
            raise SandboxError("the desktop could still reach out after the cut")
        return found

    async def check_network(self) -> dict:
        """What the desktop container itself sees (dom.desktop.offline.CHECK), read with `docker exec` from this
        machine."""
        try:
            return offline.read_check(await self.exec_helper(offline.CHECK))
        except ValueError as error:
            raise SandboxError(str(error)) from None

    async def remove_check_containers(self) -> int:
        """Remove every build check container (label dom.check=1) a previous Dom process left: one Dom killed mid-check
        never removed its own. Returns how many."""
        code, output = await self._docker("ps", "-aq", "--filter", "label=dom.check=1")
        ids = [line for line in output.decode(errors="replace").split() if re.fullmatch(r"[0-9a-f]{12,64}", line)]
        if code or not ids:
            return 0
        await self._docker("rm", "-f", *ids)
        return len(ids)

    async def existing_names(self) -> list[str]:
        """Names of the desktop containers Docker has now, running or not, as Dom's container names."""
        code, output = await self._docker("ps", "-a", "--filter", f"name=^{CONTAINER}", "--format", "{{.Names}}")
        if code:
            raise SandboxError("could not list desktop containers")
        names = []
        for line in output.decode(errors="replace").split():
            if line == CONTAINER:
                names.append(DEFAULT)
            elif line.startswith(CONTAINER + "-"):
                names.append(line.removeprefix(CONTAINER + "-"))
        return names

    async def _verify_firewall(self) -> None:
        """Fail closed, on every start: the sandbox starts only after a throwaway container on the
        desktop network fails to reach the LAN while it does reach the control address."""
        settings = self.config.desktop
        if not settings.lan_probes:
            raise SandboxError("set [desktop] lan_probes to LAN ipv4:port addresses so Dom can verify the firewall")
        self._stage("network")
        code, output = await self._docker("network", "inspect", settings.network)
        try:
            if code:
                raise ValueError
            details = json.loads(output)[0]
            network.verify_network(details, settings.subnet)
            gateway = network.gateway(details, settings.subnet)
        except (ValueError, LookupError, TypeError):
            raise SandboxError("desktop network missing or not the configured IPv4 bridge; run dom desktop-setup") from None
        if (await self._docker("image", "inspect", settings.probe_image))[0]:
            raise SandboxError(f"probe image not present: docker pull {settings.probe_image}")
        self._stage("lan")
        try:
            probes = await asyncio.to_thread(network.lan_targets, settings.lan_probes)
        except ValueError as exc:
            raise SandboxError(f"could not verify the desktop firewall: {exc}") from None
        # A timeout proves a block only for a target that answers from this host; a switched-off device proves
        # nothing. Probe the ones that answer, and refuse when none does.
        live = await network.answering(probes)
        if not live:
            raise SandboxError(
                "could not verify the desktop firewall: no lan_probes target answers from this host, so a timeout would prove nothing",
            )
        targets = [*(probe for probe in probes if probe in live), f"{gateway}:{self.config.web.port}", f"{gateway}:22"]
        self._stage("firewall")
        code, _ = await self._docker(*network.probe_command(self.config, *targets)[1:])
        if code == network.PROBE_REACHABLE:
            if self.alert is not None and not self._alerted:
                self._alerted = True
                try:
                    await self.alert("The desktop did not start: the sandbox can reach your LAN. Run dom desktop-setup on the Docker host.")
                except Exception as exc:
                    log.warning("could not alert the owner about the desktop firewall (%s)", type(exc).__name__)
            raise SandboxError(LAN_REACHABLE)
        if code == network.PROBE_NO_CONTROL:
            raise SandboxError("could not verify the desktop firewall: the probe could not reach its control address")
        if code:
            raise SandboxError("could not verify the desktop firewall")
        self._alerted = False

    async def _start(self) -> None:
        settings = self.config.desktop
        self._stage("image")
        code, inspected = await self._docker("image", "inspect", settings.image)
        if code:
            raise SandboxError("image not present")
        self._image_key = fonts.image_key(inspected)
        await self._verify_firewall()
        self._stage("previous")
        if (state := await self._state()) is not None:
            # A previous Dom process may have exited with its key still in memory.
            await self._remove_container(state == b"true")
        guest = self.name == GUEST
        if guest:
            # Nothing is mounted: no browser profile (so no logins, and nothing survives the container) and no
            # workspace, the shared folder included.
            mount = ()
            self._workspace_mounted = False
            self._projects_mounted = False
            profile_mount: tuple[str, ...] = ()
        else:
            self._stage("folders")
            profile = desktop_profile_path(self.config, self.name)
            profile.mkdir(mode=0o700, parents=True, exist_ok=True)
            # No container uses the profile now. A lock left by an unclean stop names the old
            # container, and Chromium would refuse the profile until it is gone.
            for lock in profile.glob("Singleton*"):
                lock.unlink(missing_ok=True)
            mount = await self._workspace_mount()
            mount += await self._projects_mount()
            profile_mount = ("-v", f"{profile}:/home/gem/.config/browser")
        key = secrets.token_urlsafe(32)
        if self.host is not None:
            self.port = self.host.claim_port(self.name, settings.port)
        self._stage("container")
        code, _ = await self._docker_to_completion(
            "run", "-d", "--name", self.container, "--pull=never", "--network", settings.network,
            "-p", f"127.0.0.1:{self.port}:8080", "--shm-size", "1g",
            "--memory", f"{CONTAINER_MEMORY_MB}m", "--memory-swap", f"{CONTAINER_MEMORY_MB}m", "--pids-limit", "512",
            "--security-opt", "no-new-privileges", "--security-opt", f"seccomp={SECCOMP_PROFILE}", "--cpus", "3",
            *CAPABILITY_ARGS,
            "-e", "SANDBOX_API_KEY", "-e", "DISABLE_CODE_SERVER=true",
            "-e", "DISABLE_NODEJS_REPL=true", "-e", "DISABLE_MCP_BROWSER=true", "-e", "DISABLE_JUPYTER=true",
            "-e", f"BROWSER_EXTRA_ARGS={BROWSER_ARGS}", *GATEWAY_MOUNTS, *BROWSER_POLICY_MOUNT,
            *fonts.mount(self.config.home, self._image_key), *profile_mount, *mount,
            settings.image,
            env={"SANDBOX_API_KEY": key},  # keeps the key out of the process list
        )
        if code:
            raise SandboxError("could not start the desktop container")
        client = SandboxClient(f"http://127.0.0.1:{self.port}", key, self._http)
        failure: str | None = "API not healthy"
        self._stage("services")
        try:
            async with asyncio.timeout(settings.start_timeout_seconds):
                await self._wait_until_ready(client.health)
                failure = "API gateway check did not finish"
                self._stage("gateway")
                if (what := await client.gateway_open()) is not None:
                    failure = GATEWAY_OPEN.format(what=what)
                else:
                    failure = "browser did not start"
                    self._stage("browser")
                    await self._wait_until_ready(client.browser_tabs)
                    failure = "browser loopback check did not finish"
                    self._stage("loopback")
                    # Nothing uses the container yet, so the check's tab cannot get in a task's way.
                    what = await client.browser_open()
                    if what is not None and not what.startswith("a web page"):
                        what = await client.browser_open()  # a slow tab, not a hole: one more try before a restart
                    failure = None if what is None else BROWSER_OPEN.format(what=what)
        except TimeoutError:
            if failure == "API not healthy" and await self._exited():
                failure = ("the desktop container stopped while starting; if the sandbox image was updated, it may not "
                           "accept Dom's API gateway files (docs/guides/desktop.md#api-key-gateway)")
        if failure is not None:
            self._stage("cleanup")
            if not await self._discard():
                failure += " (could not remove the desktop container)"
            raise SandboxError(failure)
        self.client = client

    async def _workspace_mount(self) -> tuple[str, ...]:
        """The `-v` arguments for the workspace, if the container's user can use the folder; otherwise none, with the
        reason kept for the doctor and the Files page. A bind mount shows the host's owner, so a container user that is
        not the folder's owner cannot write there (or leaves files Dom cannot read), and the desktop is better off
        without it than with a folder that fails halfway through a task."""
        self._workspace_mounted = False
        mount = workspace_volume(self.config, self.name)
        if not mount:
            return ()
        folder = workspace.workspace_dir(self.config.home).resolve()
        writable, code, words, owner = await self._probe(folder, workspace.MOUNT)
        if writable:
            workspace.set_mount_problem(self.config.home, None)
            self._workspace_mounted = True
            return mount
        who = words[0].decode(errors="replace")[:12] if words and words[0].isdigit() else "unknown"
        if who == str(owner):  # the right user, yet the write failed: the folder's mode, a read-only mount, or the probe
            problem = (f"the desktop can't write to the workspace: its user (uid {who}) owns the folder, but a test write "
                       f"failed (exit {code})")
        else:
            problem = f"the desktop can't write to the workspace: its user is uid {who}, the folder belongs to uid {owner}"
        log.error(
            "%s. The desktop starts without it; change the folder's owner to the desktop's uid (%s), or run Dom as that "
            "user (docs/guides/desktop.md).", problem, who,
        )
        workspace.set_mount_problem(self.config.home, problem)
        return ()

    async def _probe(self, folder: Path, mount: str) -> tuple[bool, int, list[bytes], int]:
        """Whether the container's user can write in `folder` mounted at `mount` (`write_probe`, in a throwaway
        container with no network), with the probe's exit code, its words and the folder's owner."""
        code, output = await self._docker_to_completion(
            "run", "--rm", "--pull=never", "--network", "none", "--memory", "64m", "--pids-limit", "32",
            "--security-opt", "no-new-privileges", "--entrypoint", "sh", "-v", f"{folder}:{mount}",
            self.config.desktop.image, "-c", write_probe(mount),
        )
        words = output.split()
        owner = folder.stat().st_uid
        return bool(code == 0 and words and (OWNERS_MAPPED or words[0] == str(owner).encode())), code, words, owner

    async def _projects_mount(self) -> tuple[str, ...]:
        """The `-v` arguments for this container's projects staging folder at /projects: empty, except for the one
        project a build on this container moves in for its length (dom.projects.check_out). An owner container gets it
        only beside a workspace that passed its write probe (both folders are the home's, so the same container user can
        use both or neither). Dom's own container, which has no workspace, gets it once the folder passes the same probe
        itself: its staging folder holds own/ only, for a build night (dom.projects.kind_for). Never a guest's."""
        self._projects_mounted = False
        if self.name == GUEST or (self.name != SELF_WORK and not self._workspace_mounted):
            return ()
        try:
            folder = projects.stage(self.config.home, self.name)
        except (OSError, projects.ProjectError) as error:
            log.warning("the desktop starts without the projects folder (%s)", error)
            return ()
        if self.name == SELF_WORK and not (await self._probe(folder.resolve(), projects.MOUNT))[0]:
            log.warning("Dom's own desktop starts without the projects folder: its user can't write there, so no build "
                        "night can run (docs/guides/desktop.md)")
            return ()
        self._projects_mounted = True
        return ("-v", f"{folder.resolve()}:{projects.MOUNT}")

    @staticmethod
    async def _wait_until_ready(check: Callable[[], Awaitable[object]]) -> None:
        while True:
            try:
                await check()
                return
            except SandboxError:
                await asyncio.sleep(1)

    def _keep_fonts(self) -> None:
        """Make the image's font index after a desktop stopped, when nobody waits for one and the fonts it read may
        still be in memory."""
        if self._image_key is None or self._fonts_task is not None or fonts.mount(self.config.home, self._image_key):
            return
        self._fonts_task = asyncio.create_task(self._make_fonts(self._image_key))

    async def _make_fonts(self, key: str) -> None:
        try:
            code, archive = await self._docker(*fonts.make_command(self.config.desktop.image, SECCOMP_PROFILE))
            if code:
                raise SandboxError(f"its container ended with {code}")
            count = await asyncio.to_thread(fonts.keep, self.config.home, key, archive)
        except (SandboxError, OSError, tarfile.TarError) as exc:
            log.warning("could not keep the desktop's font index, so desktops start slower: %s", exc)
        else:
            log.info("kept the desktop's font index (%d files) for the next starts", count)

    async def stop(self) -> None:
        async with self._lock:
            await self._stop()
            self._keep_fonts()

    async def stop_preparation(self, proposal_id: int) -> None:
        """Release a declined card's unused computer. A viewer touch or another start retires the claim."""
        async with self._lock:
            if self._status == "ready" and not self._users and not self.reserved() and self._prepared_for == proposal_id:
                await self._stop()

    async def reset_profile(self) -> None:
        """Stop this container and delete its browser profile, so its next start has no logins or history.
        Used before every self-directed task; the default container's profile (the owner's logins) is never reset."""
        if self.name == DEFAULT:
            raise SandboxError("the default desktop's profile is never reset")
        async with self._lock:
            await self._stop()
            profile = desktop_profile_path(self.config, self.name)
            try:
                await asyncio.to_thread(shutil.rmtree, profile)
            except FileNotFoundError:
                pass
            except OSError as exc:
                raise SandboxError("could not empty the desktop profile") from exc

    async def _stop(self) -> None:
        if self._status == "off":
            return
        self._status = "stopping"
        try:
            if (state := await self._state()) is not None:
                await self._remove_container(state == b"true")
        except asyncio.CancelledError:
            self.removal_failed = True
            self._status = "error"
            self.error = "desktop removal interrupted"
            raise
        except SandboxError as exc:
            # Any failure here (Docker unavailable included) may leave the container behind.
            self.removal_failed = True
            self._status = "error"
            self.error = str(exc)
            raise
        self.removal_failed = False
        self.client = None
        self.error = None
        self._status = "stopped"
        if self.on_stop is not None:
            self.on_stop()

    async def stop_if_idle(self, *, reclaim: bool = False) -> bool:
        """A guest may reclaim an idle computer early. Recheck reservations under the sandbox lock."""
        async with self._lock:
            cutoff = self.config.desktop.idle_minutes * 60
            now = self._clock()
            expired = self._prepared_until is not None and now >= self._prepared_until
            if (self._status == "ready" and not self._users and not self.reserved()
                    and (reclaim or expired or now - self._last_use >= cutoff)):
                await self._stop()
                self._keep_fonts()
                return True
            return False

    async def _watch_idle(self) -> None:
        while self._status == "ready":
            await asyncio.sleep(min(30, self.config.desktop.idle_minutes * 60))
            try:
                await self.stop_if_idle()
            except SandboxError:
                break

    async def close(self) -> None:
        if self._idle_task is not None:
            self._idle_task.cancel()
            await asyncio.gather(self._idle_task, return_exceptions=True)
        if self._fonts_task is not None:
            self._fonts_task.cancel()  # its container ends and removes itself
            await asyncio.gather(self._fonts_task, return_exceptions=True)
        async with self._lock:
            if self._status in ("ready", "starting", "error"):
                self._status = "stopping"
                await _finish_before_cancel(self._finish_discard())
        if self._owns_http:
            await self._http.aclose()
