"""The dry run (spec §3.7): what a live run would ask, from a scripted pass, with no key and no network."""

from __future__ import annotations

import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from between_chats_sim.checks import check_run
from between_chats_sim.judge import batch_cost_usd
from between_chats_sim.judging import build_requests
from between_chats_sim.live import JEV_CALL_USD, Recordings, classify, live_by_policy
from between_chats_sim.report import Outcome
from between_chats_sim.runner import run_scenario
from between_chats_sim.schema import Cast, Scenario
from between_chats_sim.suite import repeats_for, select

GUESS_CHAT_SECONDS = 30.0  # a home-model call, until a recording says how long one really takes
JUDGE_USAGE = {"input_tokens": 900, "cache_read_input_tokens": 1700, "output_tokens": 250}  # a typical J1 or J2 request


@dataclass
class Estimate:
    scenarios: int = 0
    runs: int = 0
    waiting: int = 0
    chat_calls: int = 0
    jev_calls: int = 0
    judge_requests: int = 0
    chat_seconds: float = GUESS_CHAT_SECONDS
    measured: bool = False
    per_scenario: dict[str, int] = field(default_factory=dict)

    @property
    def minutes(self) -> float:
        return self.chat_calls * self.chat_seconds / 60

    def render(self, judge_model: str, judge_max: float, dom_max: float) -> str:
        dom = self.jev_calls * JEV_CALL_USD
        judge = self.judge_requests * batch_cost_usd(judge_model, JUDGE_USAGE)
        basis = "measured from recordings" if self.measured else "a guess until a run is recorded"
        return "\n".join([
            f"Dry run: {self.scenarios} scenarios ({self.waiting} wait for stages Dom does not have), {self.runs} runs with their repeats.",
            f"Home model: about {self.chat_calls} calls, one at a time, {self.chat_seconds:.0f} s each ({basis}): about {self.minutes:.0f} minutes.",
            f"Jev: about {self.jev_calls} calls, about ${dom:.4f} (cap ${dom_max:.2f}).",
            f"Judge ({judge_model}): about {self.judge_requests} requests, about ${judge:.2f} through Batches (cap ${judge_max:.2f}).",
            "A `check` run replays what is already recorded, so it needs only the misses. Nothing was called.",
        ])


async def estimate(scenarios: list[Scenario], cast: Cast, *, recordings: Recordings, repeats: int | None = None) -> Estimate:
    runnable, waiting = select(scenarios)
    est = Estimate(scenarios=len(runnable), waiting=len(waiting))
    seconds = recordings.chat_seconds()
    if seconds:
        est.chat_seconds, est.measured = seconds, True
    with tempfile.TemporaryDirectory(prefix="sim-estimate-") as work:
        for scenario in runnable:
            record = await run_scenario(scenario, cast, workdir=Path(work) / scenario.id)
            times = repeats_for(scenario, scripted=False, override=repeats)
            live = [c for c in record.calls if live_by_policy(classify(c), scenario)]
            chat = sum(c.route == "chat" for c in live)
            est.runs += times
            est.chat_calls += chat * times
            est.jev_calls += sum(c.route == "jev" for c in live) * times
            est.per_scenario[scenario.id] = chat * times
            requests, _ = build_requests([Outcome(scenario, record, check_run(record, scenario, cast))], cast)
            est.judge_requests += len(requests) * times
    return est
