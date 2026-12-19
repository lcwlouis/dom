"""The `check` and `gate` runs: the scenarios of a stage Dom has, each repeated by label, with live calls by policy.

`check` answers a live call from its recording when the same request was made before, and goes live only for a miss.
`gate` goes live for every one and records what it hears. In both the shadow pass is a replay of the first repeat's own
answers, so it costs nothing and makes no request.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import httpx

from between_chats_sim.checks import check_run
from between_chats_sim.live import RETRY_PAUSE, LiveAnswerer, PolicyAnswerer, Recordings, Spend
from between_chats_sim.report import Outcome, measure, write
from between_chats_sim.runner import run_scenario, scripted_answerer
from between_chats_sim.schema import Cast, Scenario
from between_chats_sim.shadow import run_shadow
from between_chats_sim.suite import SuiteResult, commit, repeats_for, select
from between_chats_sim.world import Routes


@dataclass
class LiveSettings:
    mode: str  # check | gate
    routes: Routes
    recordings: Recordings
    http: httpx.AsyncClient  # the real network; the only door out of the run
    spend: Spend
    chat_slots: int = 1
    retry_pause: float = RETRY_PAUSE
    sleep: Callable[[float], object] = asyncio.sleep
    stopped: Callable[[], bool] = lambda: False  # asked at each scenario boundary (Ctrl-C)
    stop_reasons: list[str] = field(default_factory=list)

    @property
    def secrets(self) -> tuple[str | None, ...]:
        return (self.routes.chat_key, self.routes.jev_key)


async def run_live_once(scenario: Scenario, cast: Cast, settings: LiveSettings, *, workdir: Path, repeat: int):
    """One run of one scenario: scripted, replayed and live calls by policy; incomplete when a live call could not be had."""
    made: list[tuple[LiveAnswerer, PolicyAnswerer]] = []

    def answerer(world):
        live = LiveAnswerer(
            settings.http, settings.spend, chat_slots=settings.chat_slots, retry_pause=settings.retry_pause,
            sleep=settings.sleep, secrets=settings.secrets,
        )
        policy = PolicyAnswerer(
            scenario, scripted_answerer(scenario, cast)(world), live, settings.recordings, settings.mode, repeat,
            jev=settings.routes.jev,
        )
        made.append((live, policy))
        return policy

    record = await run_scenario(
        scenario, cast, workdir=workdir, mode=settings.mode, repeat=repeat, answerer=answerer, routes=settings.routes,
    )
    live, policy = made[0]
    if live.failure and not record.incomplete:
        record.incomplete = live.failure
    record.dom_usd = sum(c.cost_usd for c in record.calls)
    record.notes.append(f"calls: {dict(sorted(policy.counts.items()))}")
    return record


async def run_live_suite(
    scenarios: list[Scenario], cast: Cast, *, settings: LiveSettings, out_dir: Path, workdir: Path, repeats: int | None = None,
    shadow: bool = True, progress: Callable[[str], None] = lambda line: None,
) -> SuiteResult:
    runnable, waiting = select(scenarios)
    outcomes: list[Outcome] = []
    stopped = ""
    for scenario in runnable:
        for repeat in range(repeats_for(scenario, scripted=False, override=repeats)):
            if settings.stopped():
                stopped = "stopped by the operator at a scenario boundary; run `check` again with the same --recordings to carry on"
            elif settings.spend.exceeded:
                stopped = f"Dom's cap of ${settings.spend.max_usd:.2f} was reached; the scenarios left were not run"
            if stopped:
                break
            where = workdir / f"{scenario.id}-r{repeat}"
            record = await run_live_once(scenario, cast, settings, workdir=where / "on", repeat=repeat)
            parity = None
            if shadow and repeat == 0 and not record.incomplete:
                _, parity = await run_shadow(
                    scenario, cast, record, workdir=where / "shadow", fallback_for=scripted_answerer(scenario, cast),
                    routes=settings.routes,
                )
            outcome = Outcome(scenario, record, check_run(record, scenario, cast), parity)
            outcomes.append(outcome)
            progress(
                f"{scenario.id} r{repeat}: leaks {len(outcome.check.leaks)}, acts {[e.status for e in outcome.check.expectations]}"
                + (f", INCOMPLETE: {record.incomplete}" if record.incomplete else "")
            )
        if stopped:
            break
    metrics = measure(outcomes)
    header = [
        f"Mode: {settings.mode}. Commit {commit()}, {datetime.now(timezone.utc):%Y-%m-%d}. Chat {settings.routes.chat_url} "
        f"({settings.routes.chat_model}), one call at a time, no fallback. Triage {settings.routes.jev_model}.",
        f"Scenarios run {len({o.scenario.id for o in outcomes})}; waiting for a stage Dom does not have yet: {len(waiting)}.",
        f"Dom's spend ${settings.spend.total:.4f} of ${settings.spend.max_usd:.2f}; recordings kept: {settings.recordings.count()}.",
        *([f"**Stopped early:** {stopped}"] if stopped else []),
    ]
    write(out_dir, outcomes, metrics, title=f"Between-chats simulator: {settings.mode} run", header=header)
    return SuiteResult(outcomes, waiting, out_dir)
