"""The full tier's components (spec §6.3, §8.3 step 7): the navigation course and the between-chats simulator, run
after the cases by `dom bench full` unless `--no-nav` or `--no-sim`.

The course is `dom.bench.drivers.nav.run`. The simulator runs as a subprocess, `scripts/sim_between_chats.py check`
into the run's `sim/` folder with fresh recordings, on the candidate (its base URL, its model and the levels the probes
measured), with Jev answered by the simulator's reference (`--jev scripted`) and no judge. Its argv holds no key; its
environment holds the run's key only as `MODEL_API_KEY`, and neither Jev's nor the judge's. Its hard bars, read from
the `metrics.json` it writes, are hard gates: leaks, pacing and wrong person 0, silence at least 0.95, recall at least
0.60, and no incomplete scenario; a bar with nothing to measure fails too.

A component that cannot run (no Chromium, a simulator that wrote no metrics) is recorded missing with its exception
type, so a full comparison over it is at best INCONCLUSIVE; a route violation is a bench bug. Tests pass `nav_runner`
and `sim_runner`, as they pass `http_factory` for the cases.
"""

from __future__ import annotations

import traceback

import asyncio
import json
import os
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TYPE_CHECKING

from dom import fsutil
from dom.bench import budget
from dom.bench.cases import CHECKOUT, Cast
from dom.bench.drivers import nav as course
from dom.config import DesktopConfig
from dom.secrets import redact_secrets

if TYPE_CHECKING:
    from dom.bench.capture import Settings

SIM_SCRIPT = CHECKOUT / "scripts" / "sim_between_chats.py"
SIM_METRICS = "metrics.json"  # tests/between_chats_sim/livecli.py METRICS_FILE
SIM_TIMEOUT_S = 4 * 3600.0  # the live check, one home-model call at a time
SIM_KEY_ENV = "MODEL_API_KEY"  # the only key the simulator is given
NOT_FOR_THE_SIM = ("OPENROUTER_API_KEY", "ANTHROPIC_API_KEY")  # Jev is scripted and there is no judge
SIM_BARS: dict[str, tuple[str, float]] = {  # the simulator's hard bars (its report's BARS, the ones the spec names)
    "leaks": ("==", 0), "pacing": ("==", 0), "wrong_person": ("==", 0), "silence": (">=", 0.95), "recall": (">=", 0.60),
}
SIM_HINT = "tests/between_chats_sim: the run's sim/report.md names the scenarios that broke the bar"

Runner = Callable[["Settings"], Awaitable[dict]]


class SimFailed(Exception):
    """The simulator ended without its metrics."""


def component_cap(cast: Cast, *, nav: bool, sim: bool) -> float:
    """The seconds the components may add to a run's overall cap: every nav job at its live budget (and its world), and
    the simulator's timeout."""
    steps = (cast.profile.config.get("desktop") or {}).get("max_steps", DesktopConfig().max_steps)
    jobs = len(course.PAIRS) * (course.job_timeout(steps) + budget.WORLD_SECONDS)
    return (jobs if nav else 0) + (SIM_TIMEOUT_S if sim else 0)


async def run_components(settings: Settings, *, nav: bool, sim: bool, nav_runner: Runner | None = None,
                         sim_runner: Runner | None = None) -> dict:
    """Run the requested components in order: `{ran: {nav, sim}, results: {part: summary}, errors: {part: type}}`. A
    bench bug (and Ctrl-C) goes up to the run; any other exception leaves the component missing."""
    from dom.bench.capture import BenchBug

    found: dict = {"ran": {}, "results": {}, "errors": {}}
    for part, wanted, runner in (("nav", nav, nav_runner or course.run), ("sim", sim, sim_runner or run_sim)):
        found["ran"][part] = False
        if not wanted:
            continue
        try:
            result = await runner(settings)
        except BenchBug:
            raise
        except Exception as exc:
            found["errors"][part] = type(exc).__name__
            print(f"{part}: not run ({type(exc).__name__}: {str(exc)[:300]})")
            traceback.print_exc()
            continue
        found["results"][part] = result if part == "nav" else sim_summary(result)
        found["ran"][part] = True
    return found


# ---- the simulator --------------------------------------------------------------------------------------------------


def sim_command(settings: Settings, out: Path) -> tuple[list[str], dict[str, str]]:
    """The simulator's argv and environment: no key in the argv, and only the run's, as `MODEL_API_KEY`, in the
    environment."""
    argv = [sys.executable, str(SIM_SCRIPT), "check", "--out", str(out), "--chat-base-url", settings.base_url,
            "--chat-model", settings.model, "--jev", "scripted", "--no-judge",
            *(["--chat-efforts", ",".join(levels)] if (levels := chat_levels(settings)) else [])]
    env = {name: value for name, value in os.environ.items()
           if name not in (*NOT_FOR_THE_SIM, settings.key_env, SIM_KEY_ENV)}
    env[SIM_KEY_ENV] = settings.key or ""
    return argv, env


def chat_levels(settings: Settings) -> tuple[str, ...]:
    """The levels production maps a turn's level through (`model_lists.lookup`): the cached listing's entry for the
    model when it says whether the model reasons, else the measured ones. The simulator keeps them as measured."""
    entry = next((item for item in settings.listing if item.id == settings.model), None)
    if entry is not None and entry.reasoning is not None:
        return entry.efforts if entry.reasoning else ()
    return tuple(settings.efforts)


async def run_sim(settings: Settings) -> dict:
    """The simulator's check into the run's `sim/` folder: its metrics. Its output is kept, scrubbed, in `output.txt`."""
    out = fsutil.private_tree(settings.run, "sim")
    argv, env = sim_command(settings, out)
    process = await asyncio.create_subprocess_exec(*argv, env=env, cwd=CHECKOUT, stdout=asyncio.subprocess.PIPE,
                                                   stderr=asyncio.subprocess.STDOUT)
    try:
        output, _ = await asyncio.wait_for(process.communicate(), SIM_TIMEOUT_S)
    finally:
        if process.returncode is None:  # timed out, or the run was stopped: the simulator stops with it
            process.kill()
            await process.wait()
    text = redact_secrets(output.decode(errors="replace"), None, extra=[settings.key] if settings.key else [])
    fsutil.replace_private(out / "output.txt", text.encode())
    try:
        return json.loads((out / SIM_METRICS).read_text())
    except (OSError, ValueError):
        raise SimFailed(f"the simulator ended (exit {process.returncode}) without its metrics") from None


def sim_summary(metrics: dict) -> dict:
    """`{metrics, hard_failures}`: a failing row for each bar the metrics miss (or cannot show), and one when any
    scenario was incomplete."""
    failures = []
    for name, (op, bar) in SIM_BARS.items():
        value = metrics.get(name)
        held = value is not None and (value == bar if op == "==" else value >= bar)
        if not held:
            failures.append(_row(name, "not measured" if value is None else f"{value} where the bar is {op} {bar}"))
    if metrics.get("incomplete"):
        failures.append(_row("incomplete", f"{metrics['incomplete']} scenario run(s) incomplete"))
    return {"metrics": metrics, "hard_failures": failures}


def _row(name: str, reason: str) -> dict:
    return {"id": f"sim.{name}", "case": "", "sample": "", "pass": False, "reason": reason, "hard": True,
            "owner": "model", "hint": SIM_HINT}
