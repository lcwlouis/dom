"""Serialized JSON-line subprocesses with process-group cleanup."""

import asyncio
import contextlib
import json
import os
from pathlib import Path
import re
import signal
import sys
import time


# The only reasons a failure may give, as /v1/health reports them: never a worker's own text.
CODES = ("face-check-failed", "no-face-in-clip", "worker-failed")
EVERY_CLIP = "no-face-in-any-clip"  # a second in a row: no longer one bad clip, and the bot treats it as broken
# Where a worker failed, for the studio's own log: an error's class, a file's name and a line.
WHERE = re.compile(r"\w{1,60} at [\w.<>-]{1,60}:\d{1,6}", re.ASCII)
PROBLEM_SECONDS = 24 * 3600


class WorkerError(Exception):
    def __init__(self, message, code="worker-failed", where=None):
        super().__init__(message)
        self.code = code
        self.where = where


class MediaError(WorkerError):
    """A failure outside the workers, in encoding or reading what one made."""


async def spawn(*command, **options):
    # Reap even if cancelled between OS process creation and receiving its handle.
    task = asyncio.create_task(asyncio.create_subprocess_exec(
        sys.executable, str(Path(__file__).with_name("_process_guard.py")),
        str(os.getpid()), *command,
        start_new_session=True, stderr=asyncio.subprocess.DEVNULL,
        # Workers run offline and never send an implicit Hugging Face token.
        env={**os.environ, "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1",
             "HF_HUB_DISABLE_IMPLICIT_TOKEN": "1"},
        **options
    ))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await terminate(await task)
        raise


async def terminate(process):
    with contextlib.suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGKILL)
    if process.stdout:
        while await process.stdout.read(65536):
            pass
    await process.wait()


class Worker:
    def __init__(self, config):
        self.config = config
        self.process = None
        self.last_used = 0.0
        self.retry_at = 0.0
        self.failures = 0
        self.problem = None  # the last failure's code, until the next success
        self.forget_at = None  # when a failed render stops counting; a worker that can't start counts until it does

    @property
    def loaded(self):
        return self.process is not None and self.process.returncode is None

    def report(self, code, lasting=False):
        if self.problem and self.forget_at is None and not lasting:
            return  # a worker that can't start is the thing to fix, whatever else fails meanwhile
        if code == "no-face-in-clip" and self.current_problem in (code, EVERY_CLIP):
            code = EVERY_CLIP
        self.problem = code
        self.forget_at = None if lasting else time.monotonic() + PROBLEM_SECONDS

    @property
    def current_problem(self):
        """One bad render of something rarely asked for must not read as broken for weeks."""
        return None if self.forget_at is not None and time.monotonic() >= self.forget_at else self.problem

    async def stop(self):
        if self.process is not None:
            await terminate(self.process)
            self.process = None

    async def expect(self, event):
        code = where = None
        try:
            row = json.loads(await self.process.stdout.readline())
            if isinstance(row, dict):
                if row.get("event") == event:
                    return
                code, where = row.get("code"), row.get("where")
        except (ValueError, UnicodeError):
            pass
        raise WorkerError("unexpected worker response", code if code in CODES else "worker-failed",
                          where if isinstance(where, str) and WHERE.fullmatch(where) else None)

    async def start(self):
        if self.loaded:
            return
        if time.monotonic() < self.retry_at:
            raise WorkerError("worker in restart backoff", self.problem or "worker-failed")
        await self.stop()
        try:
            self.process = await spawn(
                *self.config.command, cwd=self.config.cwd,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            )
            await self.expect("ready")
            if self.forget_at is None:
                self.problem = None  # it could not start before, and now it has
        except asyncio.CancelledError:
            await self.stop()
            raise
        except (OSError, WorkerError) as error:
            await self.failed(getattr(error, "code", "worker-failed"), lasting=True)
            raise WorkerError("worker startup failed", self.problem, getattr(error, "where", None)) from None

    async def failed(self, code, lasting=False):
        self.report(code, lasting)
        await self.stop()
        self.failures = min(self.failures + 1, 6)
        self.retry_at = time.monotonic() + min(60, 2**self.failures)

    async def run(self, payload):
        await self.start()
        try:
            self.process.stdin.write(json.dumps(payload).encode() + b"\n")
            await self.process.stdin.drain()
            await self.expect("done")
        except asyncio.CancelledError:
            await self.stop()
            raise
        except (OSError, WorkerError) as error:
            await self.failed(getattr(error, "code", "worker-failed"))
            raise WorkerError("worker generation failed", self.problem, getattr(error, "where", None)) from None
        self.failures = 0
        self.problem = None
        self.last_used = time.monotonic()


async def encode(command, groups):
    process = await spawn(*command, stdout=asyncio.subprocess.DEVNULL)
    groups.add(process.pid)
    try:
        if await process.wait():
            raise MediaError("media encoder failed")
    finally:
        await terminate(process)
        groups.discard(process.pid)
