"""The full tier's navigation course (spec §6.3): the real `DesktopWorker` on the fixtures of
`tests/desktop_nav_harness.py`, asking the candidate through the bench's own client and transport.

The harness sets `app.client = model_factory(scenario, start_url)` and afterwards reads the model's `requests` and
`replies` to pair tool results and judge success. The production `FallbackClient` keeps neither, so the bench hands it
`RecordingNavClient`, which records them around the bench's client exactly as the harness's `ScriptedNavigationModel`
does: every request, and only the replies that carry tool calls (the report pass after the task is a tool-free call
through the same client; its reply would make the harness's read of `replies[-1]["tool_calls"]` fail).

`run` opens one headless Chromium for the `PAIRS`, builds a fresh sealed world per pair (the owner's DM, the fake bot,
the real store and `desktop_permissions`), runs the harness with a live job budget, and writes under `nav/` in the run
folder each pair's row and trace (`<scenario>.json`) and its scrubbed calls (`<scenario>.calls.jsonl`). A pair that
raises (a slow model timing the job out among it) is a pair that did not succeed; a call to a foreign host is a bench
bug. The summary is what `dom.bench.verdict` reads: the successes, and every pair the worker called done that the
harness found unfinished (a false `done`, a hard gate).
"""

from __future__ import annotations

import importlib
import json
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx

from dom import fsutil, llm
from dom.bench.cases import CHECKOUT, Case
from dom.bench.transport import BenchTransport
from dom.bench.world import World, build_world, close_world
from dom.usage import provider_address

if TYPE_CHECKING:
    from dom.bench.capture import Settings

__all__ = ["PAIRS", "RecordingNavClient", "job_timeout", "nav_world", "run", "summary"]

# The harness's fixture pairs the course runs (spec §6.3). The spec's `workflow`/`correct` is the workflow folder's
# fixture with a `correct` variant that needs no owner at the screen: the download.
PAIRS: tuple[tuple[str, str], ...] = (
    ("invoice_pagination", "correct"), ("form_rerender", "correct"), ("lost_response", "idempotent_retry"),
    ("download", "correct"),
)
# The nav worlds: the owner's DM at a fixed hour, nothing seeded. Built unchecked: it is no section's case.
NAV_CASE = Case.model_construct(
    id="nav.course", section="speed", tier="full", driver="nav", chat="owner",
    at=datetime(2026, 3, 2, 1, 0, tzinfo=timezone.utc),
)


class NavUnavailable(Exception):
    """No headless Chromium starts on this machine, so the course cannot run (the run records nav as missing)."""


class RecordingNavClient:
    """The bench's `FallbackClient`, with the `requests` and `replies` the harness reads (spec §6.3)."""

    def __init__(self, client: Any):
        self.client = client
        self.requests: list[tuple[list[dict], list[dict], bool]] = []
        self.replies: list[dict] = []

    async def complete(self, messages: list[dict], tools: list[dict], *, once: bool = False) -> dict:
        self.requests.append((list(messages), list(tools), once))
        reply = await self.client.complete(messages, tools, once=once)
        if reply.get("tool_calls"):
            self.replies.append(reply)
        return reply


def job_timeout(max_steps: int) -> float:
    """A live job's budget: each step at most one model call, plus the wrap-up and the report."""
    return (max_steps + 2) * llm.TIMEOUT_SECONDS


def _harness():
    """`tests/desktop_nav_harness.py`, with `tests/` on the path: the bench runs from a checkout (spec §11.2)."""
    tests = str(CHECKOUT / "tests")
    if tests not in sys.path:
        sys.path.insert(0, tests)
    return importlib.import_module("desktop_nav_harness")


async def nav_world(settings: Settings, http: httpx.AsyncClient, workdir: Path) -> World:
    """A fresh sealed world for one pair, calling the candidate only through `http`."""
    workdir.mkdir(parents=True, exist_ok=True)
    return await build_world(
        NAV_CASE, settings.cast, http=http, base_url=settings.base_url, model=settings.model,
        key_env=settings.key_env, key=settings.key, efforts=settings.efforts, inputs=settings.inputs,
        workdir=workdir, template=settings.template, listing=settings.listing,
    )


async def run(settings: Settings, *, pairs: tuple[tuple[str, str], ...] | list = PAIRS) -> dict:
    """Every pair once, into `settings.run`'s `nav/` folder; the summary (`summary`)."""
    from dom.desktop import check_helper as helper

    harness = _harness()
    works, problem = harness.probe_browser()
    if not works:
        raise NavUnavailable(problem[:200])
    folder = fsutil.private_tree(settings.run, "nav")
    rows = []
    with tempfile.TemporaryDirectory(prefix="dom-bench-nav-", ignore_cleanup_errors=True) as work:
        cdp = helper.open_browser({"browser": harness.chromium()}, work)
        try:
            for scenario, variant in pairs:
                rows.append(await _pair(settings, harness, cdp, Path(work) / scenario, scenario, variant, folder))
        finally:
            cdp.close()
    return summary(rows)


async def _pair(settings: Settings, harness, cdp, work: Path, scenario: str, variant: str, folder: Path) -> dict:
    from dom.bench.capture import BenchBug, _call, scrub

    transport = BenchTransport({provider_address(httpx.URL(settings.base_url))}, inner=settings.live())
    trace, error = None, ""
    async with httpx.AsyncClient(transport=transport) as http:
        world = await nav_world(settings, http, Path(settings.workdir) / NAV_CASE.id / scenario)
        bench_client = world.app.client
        max_steps = world.app.config.desktop.max_steps
        (work / "fixture").mkdir(parents=True)
        try:
            trace = await harness.run_navigation_scenario(
                lambda: world.app, cdp, work / "fixture", scenario, variant, max_steps=max_steps,
                model_factory=lambda scenario, start_url: RecordingNavClient(bench_client),
                job_timeout=job_timeout(max_steps),
            )
        except Exception as exc:  # the job timed out, or the worker failed: this pair did not succeed
            error = type(exc).__name__
        finally:
            config = world.app.config
            await close_world(world)
    if transport.violations:
        raise BenchBug(f"{NAV_CASE.id}.{scenario}: {transport.violations[0]}")
    secrets = [settings.key] if settings.key else []
    calls = scrub([_call(record, None, settings) for record in transport.calls], secrets, config)
    row = {"scenario": scenario, "variant": variant, "success": bool(trace and trace.task_success),
           "worker_outcome": trace.worker_outcome if trace else "", "stop_reason": trace.stop_reason if trace else "",
           "error": error}
    written = scrub({**row, "trace": json.loads(trace.to_json()) if trace else None}, secrets, config)
    fsutil.write_private_json(folder / f"{scenario}.json", written)
    fsutil.write_private(folder / f"{scenario}.calls.jsonl", "".join(json.dumps(call) + "\n" for call in calls).encode())
    return row


def summary(rows: list[dict]) -> dict:
    """`{pairs, successes, false_done}`: the rows, how many succeeded, and the pairs the worker called done that the
    harness found unfinished (`nav.<scenario>`)."""
    return {"pairs": rows, "successes": sum(bool(row["success"]) for row in rows),
            "false_done": [f"nav.{row['scenario']}" for row in rows
                           if row.get("worker_outcome") == "done" and not row["success"]]}
