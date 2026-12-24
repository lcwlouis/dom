"""Pictures of a document's pages, for the dashboard's Files page, and documents turned into PDFs for Dom's `files` tool.

LibreOffice reads whatever it is given, and office files can carry scripts and outside links, so it never runs on this
machine itself. Each file gets a fresh Docker container, removed afterwards, with no network, nothing mounted, no
capabilities and small limits (`Converter.argv`): the file goes in on stdin, the pictures or the PDF come out on stdout, and Dom
takes them for untrusted bytes (`_answer`). One conversion at a time, and none is kept running between them.

The pictures are kept in `<home>/page_previews/<sha256 of the file's bytes>/`, owner-only, capped in size and left out
of backups. They are copies of what is in the owner's files, so they go when the file does: at once when Dom deletes or
replaces it, and by a sweep of the three folders the Files page shows when something else did.

Without Docker, or until the image is built, the page shows what it showed before (dom.previews.image).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import secrets
import shutil
import time
from pathlib import Path, PurePosixPath

from dom import projects, workspace
from dom.desktop import checks
from dom.previews import image

log = logging.getLogger(__name__)
FOLDER = "page_previews"  # under the home; dom.backup leaves it out
SCRIPT = Path(__file__).with_name("convert.py").read_text()
SUFFIXES = frozenset({".docx", ".docm", ".doc", ".odt", ".xlsx", ".xlsm", ".xls", ".ods",
                      ".pptx", ".pptm", ".ppt", ".odp", ".pdf"})
PAGES = 20
PAGE_BYTES = 3_000_000
TOTAL_BYTES = 24_000_000  # one document's pictures
CACHE_BYTES = 200_000_000  # every document's
SECONDS = 60  # Dom's own limit for a conversion; the container kills itself a little later
KILL_SECONDS = 70
SWEEP_SECONDS = 600
FIRST_BUILD_SECONDS = 30  # after startup, so it does not compete with Dom coming up
RETRY_SECONDS = 3600  # a file that could not be drawn is tried again this much later
STUMBLE_SECONDS = 60  # after docker itself failed
LABEL = "dom.pages.run"

FAILURES = {
    "password": "This file is protected with a password, so its pages can't be shown.",
    "broken": "The pages of this file couldn't be drawn. It may be damaged.",
    "big": "This file is too large or complex to show as pages.",
    "docker": "The pages couldn't be drawn just now. Try again in a minute.",
}


# Why nothing can be drawn on this machine now, as the Files page says it.
MISSING = {
    "none": "To show pages, the computer that runs Dom needs Docker, installed and running.",
    "later": "Dom couldn't set up page pictures on his computer. He will try again later.",
    "desktop": "Page pictures will be set up once Dom's desktop has stopped.",
    "disk": "Page pictures need 4 GB of free disk space to set up, and there is less than that.",
    "preparing": "Dom is setting up page pictures. The first time takes about ten minutes.",
}


class Failed(Exception):
    """A conversion that gave nothing: `reason` is a key of FAILURES or MISSING."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _answer(out: bytes) -> tuple[dict, bytes]:
    """What the container sent: its line of JSON, and the bytes after it."""
    head, newline, body = out.partition(b"\n")
    try:
        answer = json.loads(head) if newline and len(head) < 2000 else None
    except ValueError:
        answer = None
    if not isinstance(answer, dict):
        raise Failed("broken")
    if "error" in answer:
        raise Failed("password" if answer["error"] == "password" else "broken")
    return answer, body


def _pdf(out: bytes) -> bytes:
    answer, body = _answer(out)
    if type(answer.get("pdf")) is not int or answer["pdf"] != len(body) or not body.startswith(b"%PDF-"):
        raise Failed("broken")
    return body


def _pages(out: bytes) -> tuple[list[bytes], bool]:
    """The pictures, checked before any of them is kept."""
    answer, body = _answer(out)
    sizes, more = answer.get("sizes"), answer.get("more")
    if (not isinstance(sizes, list) or not 1 <= len(sizes) <= PAGES or type(more) is not bool
            or not all(type(size) is int and 4 <= size <= PAGE_BYTES for size in sizes) or sum(sizes) != len(body)):
        raise Failed("broken")
    pages, at = [], 0
    for size in sizes:
        page = body[at:at + size]
        at += size
        if not (page.startswith(b"\xff\xd8\xff") and page.endswith(b"\xff\xd9")):
            raise Failed("broken")
        pages.append(page)
    return pages, more


class Converter(checks.Docker):
    """Runs one document through a throwaway container. `_docker` and `stop` are the build checks' own."""

    def __init__(self, label: str, run):
        super().__init__(None, run)
        self.label = label

    def argv(self, image_id: str, suffix: str, name: str, *mode: str, script: str = SCRIPT) -> list[str]:
        return [
            "run", "--rm", "-i", "--name", name, "--pull=never", "--network", "none", "--read-only", "--no-healthcheck",
            "--user", f"{checks.NOBODY}:{checks.NOBODY}", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--memory", "512m", "--memory-swap", "512m", "--pids-limit", "128", "--cpus", "2",
            "--tmpfs", "/tmp:rw,nosuid,nodev,noexec,size=192m", "--log-driver", "none",  # no copy in Docker's logs
            "--label", self.label, "--workdir", "/tmp", "--entrypoint", "/usr/bin/timeout", image_id,
            "-s", "KILL", f"{KILL_SECONDS}s", "/usr/local/bin/python3", "-I", "-c", script, suffix, *mode,
        ]

    async def convert(self, image_id: str, suffix: str, data: bytes) -> tuple[list[bytes], bool]:
        """Pictures of its first pages, and whether it has more."""
        return _pages(await self._through(image_id, suffix, data))

    async def pdf(self, image_id: str, suffix: str, data: bytes) -> bytes:
        return _pdf(await self._through(image_id, suffix, data, "pdf"))

    async def _through(self, image_id: str, suffix: str, data: bytes, *mode: str) -> bytes:
        name = f"dom-pages-{secrets.token_hex(8)}"
        try:
            process = await self._run(
                "docker", *self.argv(image_id, suffix, name, *mode), stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            )
        except OSError:
            raise Failed("docker") from None

        async def feed() -> None:
            with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                process.stdin.write(data)
                await process.stdin.drain()
                process.stdin.close()

        feeding = asyncio.ensure_future(feed())
        out = bytearray()
        try:
            async with asyncio.timeout(SECONDS):
                while chunk := await process.stdout.read(1 << 16):
                    out.extend(chunk)
                    if len(out) > TOTAL_BYTES:
                        raise Failed("big")
                await feeding
                code = await process.wait()
        except TimeoutError:
            raise Failed("big") from None
        finally:
            feeding.cancel()
            await self.stop(checks.Handle(process, name))
        if code == 137:  # killed: out of memory, or out of time
            raise Failed("big")
        if code in (125, 126, 127):  # docker's own trouble, not the file's
            raise Failed("docker")
        if code != 0:
            raise Failed("broken")
        return bytes(out)


class Previews:
    """One home's page pictures."""

    def __init__(self, home: Path, run=asyncio.create_subprocess_exec):
        self.home = Path(home)
        self.folder = self.home / FOLDER
        self._run = run
        label = f"{LABEL}={hashlib.sha256(str(self.home.resolve()).encode()).hexdigest()[:16]}"
        self.converter = Converter(label, run)
        self._one = asyncio.Lock()  # one conversion at a time
        self._files = asyncio.Lock()  # keeping and sweeping never cross
        self._jobs: dict[str, asyncio.Task] = {}
        self._failed: dict[str, tuple[str, float]] = {}
        self._digests: dict[tuple, str] = {}
        self._tasks: set[asyncio.Task] = set()
        self._building: asyncio.Task | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._eager = False

    # ---- running with Dom ----------------------------------------------------------------------

    def start(self, *, eager: bool) -> None:
        """Follow the workspace's changes and sweep now and then. `eager`: build the image and draw new files without
        being asked, which is only worth it while there is a dashboard to show them."""
        self._loop = asyncio.get_running_loop()
        self._eager = eager
        workspace.watchers.append(self._changed)
        self._spawn(self._upkeep())

    async def close(self) -> None:
        with contextlib.suppress(ValueError):
            workspace.watchers.remove(self._changed)
        self._loop = None
        tasks = [*self._tasks, *self._jobs.values(), *([self._building] if self._building else [])]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def _spawn(self, work) -> None:
        task = asyncio.create_task(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _changed(self, root: Path, path: str, saved: bool) -> None:
        """A file was saved or deleted through dom.workspace; called from whatever thread did it."""
        if self._loop is not None and root == workspace.workspace_dir(self.home):
            with contextlib.suppress(RuntimeError):
                self._loop.call_soon_threadsafe(self._noted, path, saved)

    def _noted(self, path: str, saved: bool) -> None:
        self._spawn(self.sweep())  # a delete, or a save over an older version
        parts = PurePosixPath(path).parts
        # What groups and friends send is drawn only when the owner opens it, so they can't set this machine working.
        others = parts[:2] == (workspace.SHARED_DIR, workspace.INBOX_DIR)
        if saved and self._eager and not others and PurePosixPath(path).suffix.lower() in SUFFIXES:
            self._spawn(self._queue_saved(path))

    async def _queue_saved(self, path: str) -> None:
        with contextlib.suppress(workspace.WorkspaceError, OSError):
            tree = workspace.Tree(workspace.workspace_dir(self.home))
            key = await asyncio.to_thread(tree.digest, path, self._digests)
            if self._cached(key) is None and await image.available(self._run):
                self._queue(key, tree, path)

    async def _upkeep(self) -> None:
        await self._remove_left_behind()
        wait = FIRST_BUILD_SECONDS
        while True:
            try:
                await self.sweep()
                await asyncio.sleep(wait)
                wait = SWEEP_SECONDS
                if self._eager:
                    self._build()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.warning("could not tidy the page pictures", exc_info=True)
                await asyncio.sleep(SWEEP_SECONDS)

    async def _remove_left_behind(self) -> None:
        """Containers a Dom that was killed mid-conversion left running."""
        code, out = await image.docker(self._run, "ps", "-aq", "--filter", f"label={self.converter.label}")
        if code == 0 and (ids := out.decode(errors="replace").split()):
            await image.docker(self._run, "rm", "-f", *ids)

    def _build(self) -> asyncio.Task:
        """The build under way, or a new try at one."""
        if self._building is None or self._building.done():
            self._building = asyncio.create_task(image.build(self.folder, self._run))
        return self._building

    async def _missing(self) -> str | None:
        """What keeps a document from being drawn now, a key of MISSING; it starts the build when that is all it takes."""
        if not await image.available(self._run):
            return "none"
        if await image.image_id(self._run) is not None:
            return None
        if image.waiting_to_retry(self.folder):
            return "later"
        if await image.desktop_running(self._run):
            return "desktop"
        if image.cramped(self.folder):
            return "disk"
        self._build()
        return "preparing"

    # ---- for the files tool --------------------------------------------------------------------

    async def pdf(self, suffix: str, data: bytes) -> bytes:
        """This document as a PDF. Raises Failed when that can't be done, or not yet."""
        if missing := await self._missing():
            raise Failed(missing)
        async with self._one:
            pinned = await image.image_id(self._run)
            if pinned is None:
                raise Failed("docker")
            return await self.converter.pdf(pinned, suffix, data)

    # ---- for the dashboard ---------------------------------------------------------------------

    async def state(self, tree: workspace.Tree, path: str) -> dict:
        """What the Files page shows for this file, starting the work when pictures are still to be made."""
        suffix = PurePosixPath(path).suffix.lower()
        if suffix not in SUFFIXES:
            return {"state": "none"}
        key = await asyncio.to_thread(tree.digest, path, self._digests)
        if (kept := self._cached(key)) is not None:
            return {"state": "ready", "key": key, **kept}
        failed = self._failed.get(key)
        if failed and time.monotonic() - failed[1] < (STUMBLE_SECONDS if failed[0] == "docker" else RETRY_SECONDS):
            return {"state": "failed", "message": FAILURES[failed[0]]}
        working = {"state": "working", "message": "Making pictures of the pages…"}
        if key in self._jobs and (self._building is None or self._building.done()):
            return working  # no need to ask docker again while it is at it
        missing = await self._missing()
        if missing in (None, "preparing"):
            self._queue(key, tree, path)
        if missing is None:
            return working
        return {"state": "preparing" if missing in ("desktop", "preparing") else "unavailable", "message": MISSING[missing]}

    def page(self, key: str, number: int) -> bytes | None:
        kept = self._cached(key)
        if kept is None or not 1 <= number <= kept["pages"]:
            return None
        try:
            return (self.folder / key / f"{number}.jpg").read_bytes()
        except OSError:
            return None

    async def key(self, tree: workspace.Tree, path: str) -> str:
        return await asyncio.to_thread(tree.digest, path, self._digests)

    # ---- drawing -------------------------------------------------------------------------------

    def _queue(self, key: str, tree: workspace.Tree, path: str) -> None:
        if key not in self._jobs:
            self._jobs[key] = task = asyncio.create_task(self._draw(key, tree, path))
            task.add_done_callback(lambda _: self._jobs.pop(key, None))

    async def _draw(self, key: str, tree: workspace.Tree, path: str) -> None:
        try:
            if await image.image_id(self._run) is None:
                if await asyncio.shield(self._build()) != "ready":
                    return
            async with self._one:
                pinned = await image.image_id(self._run)  # each run by id, whatever the tag says next
                if pinned is None or self._cached(key) is not None:
                    return
                _, data = await asyncio.to_thread(tree.read_bytes, path)
                if hashlib.sha256(data).hexdigest() != key:
                    return  # it changed while it waited; the next look draws the new one
                pages, more = await self.converter.convert(pinned, PurePosixPath(path).suffix.lower(), data)
                async with self._files:
                    if await asyncio.to_thread(tree.digest, path, self._digests) == key:  # not deleted meanwhile
                        await asyncio.to_thread(self._keep, key, pages, more)
        except Failed as error:
            self._failed[key] = (error.reason, time.monotonic())
            log.info("could not draw a document's pages (%s)", error.reason)
        except (workspace.WorkspaceError, OSError) as error:
            log.info("could not draw a document's pages (%s)", type(error).__name__)

    # ---- the kept pictures ---------------------------------------------------------------------

    def _cached(self, key: str) -> dict | None:
        try:
            kept = json.loads((self.folder / key / "meta.json").read_text())
            return {"pages": int(kept["pages"]), "more": bool(kept["more"])}
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def _entries(self) -> list[Path]:
        try:
            return [entry for entry in self.folder.iterdir() if entry.is_dir()]
        except OSError:
            return []

    def _keep(self, key: str, pages: list[bytes], more: bool) -> None:
        self.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        staging = self.folder / f".new-{secrets.token_hex(6)}"
        staging.mkdir(mode=0o700)
        try:
            files = {f"{n}.jpg": page for n, page in enumerate(pages, 1)}
            files["meta.json"] = json.dumps({"pages": len(pages), "more": more}).encode()
            for name, data in files.items():
                fd = os.open(staging / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "wb") as out:
                    out.write(data)
            shutil.rmtree(self.folder / key, ignore_errors=True)
            os.rename(staging, self.folder / key)
        finally:
            shutil.rmtree(staging, ignore_errors=True)
        self._evict(key)

    def _evict(self, newest: str) -> None:
        """Oldest first, until the pictures fit their cap."""
        kept = []
        for entry in self._entries():
            with contextlib.suppress(OSError):
                kept.append((entry.stat().st_mtime_ns, sum(f.stat().st_size for f in entry.iterdir()), entry))
        total = sum(size for _, size, _ in kept)
        for _, size, entry in sorted(kept):
            if total <= CACHE_BYTES:
                return
            if entry.name != newest:
                shutil.rmtree(entry, ignore_errors=True)
                total -= size

    async def sweep(self) -> None:
        """Remove the pictures of every file that is no longer there as it was."""
        async with self._files:
            if self._entries():
                await asyncio.to_thread(self._sweep)

    def _sweep(self) -> None:
        live = set()
        roots = [(workspace.workspace_dir(self.home), None), (self.home / projects.PROJECTS_DIR, None),
                 (self.home, workspace.HOME_READABLE)]
        for root, top in roots:
            tree = workspace.Tree(root, top=top, writable=False)
            for start in [root / name for name in top] if top else [root]:
                for folder, folders, names in os.walk(start, followlinks=False):
                    folders[:] = [name for name in folders if not name.startswith(".")]
                    for name in names:
                        if name.startswith(".") or os.path.splitext(name)[1].lower() not in SUFFIXES:
                            continue
                        with contextlib.suppress(workspace.WorkspaceError, OSError):
                            live.add(tree.digest((Path(folder) / name).relative_to(root).as_posix(), self._digests))
        for entry in self._entries():
            if entry.name not in live:  # half-kept folders too: the lock is held, so none is being written
                shutil.rmtree(entry, ignore_errors=True)
