"""Dom's checks of a build, in fresh throwaway containers (coding-agency design §3).

Once a build's project has left the desktop container, Dom's own code starts containers of its own with the docker
CLI, from the sandbox image by its id (never anything the build's container made: no commit of it, no volume of it,
nothing but the project's own folder, read-only, and then the commit's files). Each one gets no network but loopback,
no capabilities, a read-only root, an empty /tmp, a non-root user, Docker's default seccomp profile (the probe, whose
browser needs more, Dom's own), `no-new-privileges`, no healthcheck, and memory and process limits. Its command runs
under `/usr/bin/timeout -s KILL`, so it ends even if Dom does not, Dom removes it when done, and Dom removes any left
at startup (label `dom.check=1`). `check_helper.py` runs in them as `/usr/bin/python3 -I -c`.

1. `inspect`, with the project mounted read-only: reads the commit to check from git's objects through an empty git
   folder (no repo config, hook, filter or attribute), checks each object against its id, says what changed since the
   build began, and hands back the commit's files as a tar. No project code runs in it.
2. `test`, with only that tar: the test command. Its result is the container's exit code as Docker reports it, so
   nothing the project prints or does inside can pass for Dom's answer.
3. `serve` and `probe`: the app runs in one container with the tar, and a second container that shares only its
   loopback asks the port for / without following a redirect and takes the screenshot, its browser's own sandbox on.
   The app cannot reach the probe's processes or files.

The build's desktop container never touches any of this, so nothing it left (a planted interpreter, a rewritten
toolchain, a process still running) can change what the checks see.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import json
import logging
import os
import re
import secrets
import stat
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import IO

from dom.config import Config
from dom.desktop.sandbox import SECCOMP_PROFILE

log = logging.getLogger(__name__)
HELPER = (Path(__file__).with_name("check_helper.py")).read_text()
SRC = "/src"  # where `inspect` sees the project
WORK = "/tmp/dom"
NOBODY = 65534
IMAGE_ID = re.compile(r"sha256:[0-9a-f]{64}")
INSPECT_SECONDS = 180
UNPACK_SECONDS = 60  # writing the commit's files before the command starts
PROBE_MARGIN = 90  # beyond the app's start time: the screenshot (45 s at most) and the containers' own start
BACKSTOP = 30  # what a container's own `timeout -s KILL` allows beyond Dom's limit for it
DOCKER_SECONDS = 30  # a docker CLI call of Dom's own (inspect, rm, ps)
LABEL = "dom.check=1"
STREAM_LIMIT = 8_000_000  # the longest line read: the probe's answer carries the screenshot
ARCHIVE_BYTES = 260_000_000  # the commit's files (200 MB at most) and the tar's own headers
TAIL_BYTES = 3000
PNG = b"\x89PNG\r\n\x1a\n"
# docker run arguments per container. /tmp is the only writable place; the test and the app may run programs there.
LIMITS = {
    "inspect": ("--memory", "768m", "--memory-swap", "768m", "--pids-limit", "64", "--cpus", "1",
                "--tmpfs", "/tmp:rw,nosuid,nodev,noexec,size=320m"),
    "test": ("--memory", "1024m", "--memory-swap", "1024m", "--pids-limit", "256", "--cpus", "2", "--shm-size", "64m",
             "--tmpfs", "/tmp:rw,nosuid,nodev,exec,size=512m"),
    "serve": ("--memory", "1024m", "--memory-swap", "1024m", "--pids-limit", "256", "--cpus", "2", "--shm-size", "64m",
              "--tmpfs", "/tmp:rw,nosuid,nodev,exec,size=512m"),
    "probe": ("--memory", "768m", "--memory-swap", "768m", "--pids-limit", "128", "--cpus", "1", "--shm-size", "256m",
              "--tmpfs", "/tmp:rw,nosuid,nodev,size=256m"),
}
# The probe's browser keeps its own sandbox, which needs SYS_CHROOT (one of the desktop container's own capabilities,
# only in the bounding set for a non-root user) and Dom's seccomp profile; every other check container has no
# capability and Docker's default profile.
CAPABILITIES = {"probe": ("SYS_CHROOT",)}
SECCOMP = {"probe": ("--security-opt", f"seccomp={SECCOMP_PROFILE}")}


class CheckError(Exception):
    """The checks cannot go on. `key` is the fixed reason the receipt shows (dom.projects.CHECK_ERRORS)."""

    def __init__(self, key: str):
        super().__init__(key)
        self.key = key


@dataclass
class Handle:
    process: asyncio.subprocess.Process
    name: str


def owner(folder: Path) -> tuple[int, int]:
    """The user the check containers run as: the project folder's owner (so they can read it), never root."""
    info = os.lstat(folder)
    if not stat.S_ISDIR(info.st_mode):
        raise CheckError("commit")
    return (info.st_uid, info.st_gid) if info.st_uid else (NOBODY, NOBODY)


class Docker:
    """Starts the check containers with the docker CLI on this machine."""

    def __init__(self, config: Config, run=asyncio.create_subprocess_exec):
        self.config = config
        self._run = run
        self.image: str | None = None

    async def _docker(self, *args: str) -> tuple[int, bytes]:
        """One docker CLI call, given DOCKER_SECONDS: a daemon that hangs can't hold the checks (or a cleanup) forever."""
        try:
            process = await self._run("docker", *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        except OSError:
            raise CheckError("runner") from None
        try:
            async with asyncio.timeout(DOCKER_SECONDS):
                stdout, _ = await process.communicate()
        except TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            raise CheckError("runner") from None
        return process.returncode, stdout

    async def prepare(self) -> None:
        """Pin the image by its id once per build, so every container of the checks comes from the same one."""
        code, output = await self._docker("image", "inspect", "--format", "{{.Id}}", self.config.desktop.image)
        image = output.decode(errors="replace").strip()
        if code or not IMAGE_ID.fullmatch(image):
            raise CheckError("runner")
        self.image = image

    def argv(self, action: str, request: dict, *, name: str, user: tuple[int, int], src: Path | None,
             network: str, limit: int) -> list[str]:
        assert self.image is not None
        mount = ("-v", f"{src}:{SRC}:ro") if src is not None else ()
        caps = tuple(arg for cap in CAPABILITIES.get(action, ()) for arg in ("--cap-add", cap))
        return [
            "run", "--rm", "-i", "--name", name, "--pull=never", "--network", network, "--read-only", "--no-healthcheck",
            "--user", f"{user[0]}:{user[1]}", "--cap-drop", "ALL", *caps,
            "--security-opt", "no-new-privileges", *SECCOMP.get(action, ()),
            *LIMITS[action], "--label", LABEL, "--workdir", "/tmp", *mount,
            "--entrypoint", "/usr/bin/timeout", self.image, "-s", "KILL", f"{limit + BACKSTOP}s",
            "/usr/bin/python3", "-I", "-c", HELPER,
            json.dumps({**request, "work": WORK, **({"src": SRC} if src is not None else {})}),
        ]

    async def start(self, action: str, request: dict, *, user: tuple[int, int], limit: int, src: Path | None = None,
                    stdin: int | None = None, network: str = "none") -> Handle:
        """Start one check container. `limit` is how long Dom gives it; the container kills itself a little later."""
        if self.image is None:
            await self.prepare()
        name = f"dom-check-{secrets.token_hex(8)}"
        argv = self.argv(action, request, name=name, user=user, src=src, network=network, limit=limit)
        try:
            process = await self._run(
                "docker", *argv, stdin=asyncio.subprocess.DEVNULL if stdin is None else stdin,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, limit=STREAM_LIMIT,
            )
        except OSError:
            raise CheckError("runner") from None
        return Handle(process, name)

    async def stop(self, handle: Handle) -> None:
        """Remove the container, whatever it is doing; never raises."""
        process = handle.process
        with contextlib.suppress(ProcessLookupError):
            if process.returncode is None:
                process.kill()
        with contextlib.suppress(Exception):
            await asyncio.shield(self._docker("rm", "-f", handle.name))
        with contextlib.suppress(Exception):
            await asyncio.shield(process.wait())


async def _line(handle: Handle, seconds: float) -> dict:
    """The container's first line, as Dom's helper printed it."""
    try:
        async with asyncio.timeout(seconds):
            raw = await handle.process.stdout.readuntil(b"\n")
        answer = json.loads(raw)
    except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, ValueError, TimeoutError):
        raise CheckError("checks") from None
    if not isinstance(answer, dict):
        raise CheckError("checks")
    return answer


def _failure(answer: dict) -> CheckError:
    if answer.get("detail"):
        log.warning("a build check stopped (%s)", str(answer["detail"])[:300])
    return CheckError(answer["error"] if answer.get("error") in ("commit", "base", "export") else "checks")


async def inspect(runner, project: Path, base: str, head: str, user: tuple[int, int],
                  scratch: Path) -> tuple[dict, IO[bytes]]:
    """What the build committed, and the commit's files as a tar in an unnamed file in `scratch` (a folder of Dom's
    home, not /tmp, which can be memory); the caller closes it."""
    handle = await runner.start("inspect", {"action": "inspect", "base": base, "head": head}, user=user, src=project,
                                limit=INSPECT_SECONDS)
    try:
        archive = tempfile.TemporaryFile(dir=scratch)
    except BaseException:
        await runner.stop(handle)
        raise
    try:
        answer = await _line(handle, INSPECT_SECONDS)
        if answer.get("error"):
            raise _failure(answer)
        size = 0
        try:
            async with asyncio.timeout(INSPECT_SECONDS):
                while chunk := await handle.process.stdout.read(1 << 20):
                    size += len(chunk)
                    if size > ARCHIVE_BYTES:
                        raise CheckError("export")
                    archive.write(chunk)
                code = await handle.process.wait()
        except TimeoutError:
            raise CheckError("checks") from None
        if code != 0:
            raise CheckError("export")
    except BaseException:
        archive.close()
        raise
    finally:
        await runner.stop(handle)
    archive.flush()
    return answer, archive


def _rewind(archive: IO[bytes]) -> int:
    fd = archive.fileno()
    os.lseek(fd, 0, os.SEEK_SET)
    return fd


async def run_tests(runner, archive: IO[bytes], command: str, seconds: int, user: tuple[int, int],
                    lib: dict[str, str] | None = None) -> dict:
    """The test command on the commit's files. Exit code from Docker; the output's end, as the project printed it.
    `lib`: files of Dom's the tests import (a plugin project's `_dom` and `domtest`), put on their PYTHONPATH."""
    request = {"action": "test", "test": command, **({"lib": lib} if lib else {})}
    handle = await runner.start("test", request, user=user, stdin=_rewind(archive), limit=UNPACK_SECONDS + seconds)
    process = handle.process
    try:
        ready = await _line(handle, UNPACK_SECONDS)
        if not ready.get("ready"):
            raise _failure(ready)
        began = time.monotonic()
        tail = bytearray()

        async def read() -> None:
            while chunk := await process.stdout.read(65536):
                tail.extend(chunk)
                del tail[:-TAIL_BYTES * 2]

        reader = asyncio.ensure_future(read())
        timed_out = False
        try:
            async with asyncio.timeout(seconds):
                code = await process.wait()
        except TimeoutError:
            timed_out, code = True, None
        with contextlib.suppress(TimeoutError, Exception):
            async with asyncio.timeout(2):
                await asyncio.shield(reader)
        reader.cancel()
    finally:
        await runner.stop(handle)
    text = bytes(tail).decode("utf-8", errors="replace")[-TAIL_BYTES:]
    return {"command": command, "exit": None if timed_out else code, "timed_out": timed_out,
            "seconds": round(time.monotonic() - began, 1), "tail": text}


async def run_app(runner, archive: IO[bytes], command: str, port: int, seconds: int,
                  user: tuple[int, int]) -> tuple[dict, bytes | None]:
    """Start the app on the commit's files, then probe it from a container that shares only its loopback: the run
    check's facts, and the screenshot when there is one."""
    run: dict = {"command": command, "port": port, "status": None}
    app = await runner.start("serve", {"action": "serve", "run": command, "port": port}, user=user,
                             stdin=_rewind(archive), limit=UNPACK_SECONDS + seconds + PROBE_MARGIN)
    probe = None
    drain = None
    try:
        ready = await _line(app, UNPACK_SECONDS)
        if not ready.get("ready"):
            raise _failure(ready)
        drain = asyncio.ensure_future(app.process.stdout.read())  # nothing follows the ready line; keep the pipe open
        probe = await runner.start("probe", {"action": "probe", "port": port, "serve_seconds": seconds}, user=user,
                                   network=f"container:{app.name}", limit=seconds + PROBE_MARGIN)
        try:
            answer = await _line(probe, seconds + PROBE_MARGIN)
        except CheckError:
            answer = {"status": None, "error": "start"}  # the app stopped before the probe could join it
    finally:
        if drain is not None:
            drain.cancel()
        if probe is not None:
            await runner.stop(probe)
        await runner.stop(app)
    status = answer.get("status")
    run["status"] = status if type(status) is int else None
    shot = None
    if isinstance(answer.get("png"), str):
        try:
            shot = base64.b64decode(answer["png"], validate=True)
        except (binascii.Error, ValueError):
            shot = None
        if shot is not None and not shot.startswith(PNG):
            shot = None
    if shot is None:
        error = answer.get("error")
        run["error"] = error if error in ("start", "status", "screenshot") else "screenshot" if run["status"] else "start"
    return run, shot
