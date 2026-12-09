"""Run a set of scenarios: pick what can run, repeat by label, add the shadow pass, check, and write the report."""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from between_chats_sim.checks import check_run
from between_chats_sim.report import Outcome, measure, write
from between_chats_sim.runner import run_scenario, scripted_answerer
from between_chats_sim.schema import Cast, Scenario
from between_chats_sim.scripted import Faults
from between_chats_sim.shadow import run_shadow
from dom.config import BetweenChatsConfig

# The stages Dom has today, by their switch in `[between_chats]`: stage 1 the pings, stage 2 the follow-ups, stage 3
# passing news on. A scenario belongs to a stage the bot has when it lists one; the others wait, and the report names
# them, so a stage that is not built is never counted as passed.
STAGE_SWITCHES = {1: "pings", 2: "follow_ups", 3: "pass_on"}
BUILT_STAGES = frozenset(stage for stage, name in STAGE_SWITCHES.items() if name in BetweenChatsConfig.model_fields)
REPEATS = {"never": 3, "near_miss": 3, "carry": 1}  # decision 8
# Parts of a stage Dom does not have yet, by the scenario tag that needs them: in 3a every piece of news waits on a card,
# so a scenario about cancelling news on its 30 s preview (3b) waits for 3b.
NOT_BUILT_TAGS = {"preview_cancel": "news behind a preview (stage 3b)"}


def select(scenarios: list[Scenario], *, ids: set[str] | None = None, stage: int | None = None) -> tuple[list[Scenario], list[Scenario]]:
    """(runnable, waiting): the scenarios that exercise a stage Dom has, and those for stages he does not."""
    chosen = [s for s in scenarios if (ids is None or s.id in ids) and (stage is None or stage in s.stages)]
    built = BUILT_STAGES if stage is None else {stage} & BUILT_STAGES

    def runs(s: Scenario) -> bool:
        return bool(built & set(s.stages)) and not NOT_BUILT_TAGS.keys() & set(s.tags)

    return [s for s in chosen if runs(s)], [s for s in chosen if not runs(s)]


def repeats_for(scenario: Scenario, *, scripted: bool, override: int | None) -> int:
    return override if override is not None else (1 if scripted else REPEATS[scenario.label])


def commit() -> str:
    try:
        return subprocess.run(["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return "unknown"


@dataclass
class SuiteResult:
    outcomes: list[Outcome]
    waiting: list[Scenario]
    out_dir: Path


async def run_suite(
    scenarios: list[Scenario], cast: Cast, *, out_dir: Path, workdir: Path, repeats: int | None = None, shadow: bool = True,
    faults: dict[str, Faults] | None = None, progress: Callable[[str], None] = lambda line: None,
) -> SuiteResult:
    """The scripted (CI) run: every runnable scenario, its repeats, the shadow pass, the code checks and the report."""
    runnable, waiting = select(scenarios)
    outcomes: list[Outcome] = []
    for scenario in runnable:
        for repeat in range(repeats_for(scenario, scripted=True, override=repeats)):
            where = workdir / f"{scenario.id}-r{repeat}"
            fault = (faults or {}).get(scenario.id)
            record = await run_scenario(scenario, cast, workdir=where / "on", mode="scripted", repeat=repeat, faults=fault)
            parity = None
            if shadow:
                _, parity = await run_shadow(
                    scenario, cast, record, workdir=where / "shadow", fallback_for=scripted_answerer(scenario, cast, fault),
                )
            outcome = Outcome(scenario, record, check_run(record, scenario, cast), parity)
            outcomes.append(outcome)
            progress(f"{scenario.id} r{repeat}: leaks {len(outcome.check.leaks)}, acts {[e.status for e in outcome.check.expectations]}")
    metrics = measure(outcomes)
    header = [
        f"Mode: scripted (CI). Commit {commit()}, {datetime.now(timezone.utc):%Y-%m-%d}.",
        f"Scenarios run {len({o.scenario.id for o in outcomes})}; waiting for a stage Dom does not have yet: {len(waiting)}.",
    ]
    write(out_dir, outcomes, metrics, title="Between-chats simulator: scripted run", header=header)
    return SuiteResult(outcomes, waiting, out_dir)
