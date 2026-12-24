"""The image the pages of a document are drawn in: built here, on this machine, from the Dockerfile beside this file.

Its tag is a hash of the Dockerfile and its pinned base, so an app update that changes either one builds it again. The
build takes about ten minutes on a Raspberry Pi and a gigabyte of disk, so it runs at low priority, never twice at once,
never while a desktop container runs (they would share the same little memory), and after a failure only again later.
"""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import hashlib
import json
import logging
import os
import re
import shutil
import tempfile
import time
from pathlib import Path

from dom.desktop.checks import IMAGE_ID
from dom.desktop.sandbox import CONTAINER as DESKTOP
from dom.plugins.container_runner import IMAGE as BASE

log = logging.getLogger(__name__)
DOCKERFILE = Path(__file__).with_name("Dockerfile")
NAME = "dom-pages"
LABEL = "dom.pages=1"
STATE = "build.json"  # in the previews folder: the failures of the current image's build
BACKOFF = (3600, 6 * 3600, 24 * 3600)  # seconds after the first, second and every later failure
BUILD_SECONDS = 3600
DOCKER_SECONDS = 30
ROOM = 4_000_000_000  # free bytes before a build: a gigabyte of image, what it is unpacked from, and some to spare
LOCK = Path(tempfile.gettempdir()) / "dom-pages-build.lock"  # one build on this machine, whichever Dom asks


def tag() -> str:
    return f"{NAME}:{hashlib.sha256(DOCKERFILE.read_bytes() + BASE.encode()).hexdigest()[:16]}"


async def docker(run, *args: str) -> tuple[int, bytes]:
    """One short docker CLI call. (-1, b"") when there is no docker, or it does not answer."""
    try:
        process = await run("docker", *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    except OSError:
        return -1, b""
    try:
        async with asyncio.timeout(DOCKER_SECONDS):
            out, _ = await process.communicate()
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            process.kill()
        return -1, b""
    return process.returncode, out


async def image_id(run) -> str | None:
    """The id of this version's image, to pin a run to it, or None when it isn't built."""
    code, out = await docker(run, "image", "inspect", "--format", "{{.Id}}", tag())
    found = out.decode(errors="replace").strip()
    return found if code == 0 and IMAGE_ID.fullmatch(found) else None


async def available(run) -> bool:
    return (await docker(run, "version", "--format", "{{.Server.Version}}"))[0] == 0


async def desktop_running(run) -> bool:
    code, out = await docker(run, "ps", "--filter", f"name=^{DESKTOP}", "--format", "{{.Names}}")
    return code == 0 and bool(out.strip())


def cramped(folder: Path) -> bool:
    """Whether the disk is too full to build on. The home's disk stands in for docker's, which is usually the same."""
    try:
        return shutil.disk_usage(folder if folder.exists() else folder.parent).free < ROOM
    except OSError:
        return False


def failures(folder: Path) -> tuple[int, float]:
    """How often this version's build failed, and when it last did."""
    try:
        state = json.loads((folder / STATE).read_text())
        if state["tag"] == tag():
            return int(state["failures"]), float(state["at"])
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return 0, 0.0


def waiting_to_retry(folder: Path, now: float | None = None) -> bool:
    count, at = failures(folder)
    return count > 0 and (now if now is not None else time.time()) - at < BACKOFF[min(count, len(BACKOFF)) - 1]


def _record(folder: Path, failed: bool) -> None:
    path = folder / STATE
    if not failed:
        path.unlink(missing_ok=True)
        return
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.write_text(json.dumps({"tag": tag(), "failures": failures(folder)[0] + 1, "at": time.time()}))


@contextlib.contextmanager
def _lock():
    """True while this process holds the build lock; False when another one builds."""
    try:
        fd = os.open(LOCK, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    except OSError:
        yield False
        return
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
        else:
            yield True
    finally:
        os.close(fd)


async def build(folder: Path, run=asyncio.create_subprocess_exec, *, force: bool = False, show: bool = False) -> str:
    """Build the image if it is needed and may be built now. "ready" when it is there; otherwise why not: "docker"
    (none here), "busy" (being built already), "later" (it failed a short while ago; `force` skips that), "desktop"
    (a desktop container runs), "disk" (too little room) or "failed". `folder` keeps the failures; `show` sends docker's output to the terminal."""
    if not await available(run):
        return "docker"
    if await image_id(run):
        return "ready"
    if not force and waiting_to_retry(folder):
        return "later"
    if await desktop_running(run):
        return "desktop"
    if cramped(folder):
        return "disk"
    with _lock() as held:
        if not held:
            return "busy"
        return await _build(folder, run, show)


async def _build(folder: Path, run, show: bool) -> str:
    log.info("building the image that draws document pages (about ten minutes the first time)")
    nice = ("nice", "-n", "19") if shutil.which("nice") else ()
    output = None if show else asyncio.subprocess.DEVNULL
    try:
        process = await run(
            *nice, "docker", "build", "--cpu-shares", "2", "--label", LABEL, "--build-arg", f"BASE={BASE}",
            "-t", tag(), "-", stdin=asyncio.subprocess.PIPE, stdout=output, stderr=output,
        )
    except OSError:
        _record(folder, True)
        return "failed"
    try:
        async with asyncio.timeout(BUILD_SECONDS):
            await process.communicate(DOCKERFILE.read_bytes())
    except TimeoutError:
        pass
    finally:
        if process.returncode is None:  # out of time, or Dom is stopping: the build stops with its client
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            await asyncio.shield(process.wait())
    if process.returncode != 0 or not await image_id(run):
        log.warning("could not build the image that draws document pages")
        _record(folder, True)
        return "failed"
    _record(folder, False)
    await _remove_old(run)
    log.info("the image that draws document pages is ready")
    return "ready"


async def _remove_old(run) -> None:
    """Dom's earlier document images, a gigabyte each."""
    code, out = await docker(run, "images", "--filter", f"label={LABEL}", "--format", "{{.Repository}}:{{.Tag}}")
    if code != 0:
        return
    current = tag()
    for old in out.decode(errors="replace").split():
        if old != current and re.fullmatch(rf"{NAME}:[0-9a-f]{{16}}", old):
            await docker(run, "rmi", old)
