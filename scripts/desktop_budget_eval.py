"""Offline R6 desktop budget evaluation. Run with python -m scripts.desktop_budget_eval."""

from __future__ import annotations

import asyncio
import json
import random
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from dom.config import DesktopConfig
from dom.desktop import supervisor_replay as replay
from dom.desktop.trace import NavigationTrace, TraceAction, TraceStep
from dom.desktop.worker import MAX_EXTENDED_STEPS, DesktopWorker, Interrupted, LimitReached, Progress, Run

DEFAULTS = DesktopConfig()
BASE = DEFAULTS.max_steps
WORK_SECONDS = DEFAULTS.max_minutes * 60
OWNER_GATE = BASE * 2
CALL_LIMIT = MAX_EXTENDED_STEPS * 2 + 1  # one model and tool per work step, one wrap-up model
SEED = 61423
FIXTURES = Path(__file__).resolve().parents[1] / "tests/fixtures/supervisor_traces"
RECEIPT = re.compile(r"\[Milestone (\d+)\]")
INTERVENE = {"stop", "redirect", "help"}


@dataclass(frozen=True)
class Arm:
    name: str
    base: int = BASE
    checkpoints: bool = False
    shadow: bool = False


ARMS = (
    Arm(f"Current {BASE}"),
    Arm(f"Checkpoint-only {BASE}", checkpoints=True),
    Arm(f"Shadow {BASE}", checkpoints=True, shadow=True),
    Arm("Current 75", 75),
    Arm("Current 100", 100),
    Arm("Current 200 (simulation only)", 200),
)


@dataclass(frozen=True)
class Task:
    name: str
    steps: tuple[TraceStep, ...]
    seconds: tuple[int, ...]
    succeeds: bool
    owner_yes: bool = True
    hopeless: bool = False


def synthetic_tasks(seed: int = SEED) -> list[Task]:
    rng = random.Random(seed)
    tasks = []
    groups = (
        ("before-base", (BASE - 3, BASE - 2, BASE - 1)),
        ("auto", (BASE + 2, 73, OWNER_GATE - 1)),
        ("approval", (OWNER_GATE + 1, 117, MAX_EXTENDED_STEPS - 1)),
        ("veto", (OWNER_GATE + 2, 118, MAX_EXTENDED_STEPS - 2)),
        ("hard-cap", (MAX_EXTENDED_STEPS + 1, 162, 175)),
        ("stall", (158, 165, 173)),
        ("recovers", (66, 90, 120)),
        ("hopeless", (12, 15, 18)),
    )
    for group, lengths in groups:
        for variant, length in enumerate(lengths):
            steps = []
            for index in range(1, length):
                milestone = (index - 1) % 3 == 0
                if group == "stall" and index > BASE - 8:
                    milestone = False
                if group == "recovers" and 4 <= index <= 16:
                    milestone = False
                if group == "hopeless":
                    milestone = False
                # Synthetic selectors and results vary even when no more receipts appear.
                target = f"#section-{variant}-{index}"
                obs = f"[Milestone {index}]" if milestone else f"Read section {index}"
                steps.append(TraceStep(index, TraceAction("click", {"selector_or_index": target}),
                                       obs, milestone, apparent_motion=True))
            succeeds = group != "hopeless"
            steps.append(TraceStep(length, TraceAction("finish"), "Complete" if succeeds else "Unavailable",
                                   False, result_status="finish"))
            tasks.append(Task(f"{group}-{variant}", tuple(steps),
                              tuple(rng.randint(3, 6) for _ in steps),
                              succeeds, owner_yes=group != "veto", hopeless=not succeeds))
    return tasks


class ScriptedJev:
    """A fixed vote rule over the causal, redacted state. No task labels or oracle."""

    def __init__(self):
        self.calls = 0

    async def decide(self, state, questions):
        self.calls += 1
        steps = ET.fromstring(state.split("\n", 1)[1]).findall("./steps/step")
        tail = steps[-replay.STALL_STEPS_LIMIT:]
        stalled = len(tail) == replay.STALL_STEPS_LIMIT and all(
            step.get("verified") == "false" and step.get("pending") != "true" for step in tail
        )
        return {"advice": {"type": "choice", "choice": "stop" if stalled else "continue", "confidence": 0.9}}


@dataclass
class Shadow:
    jev: ScriptedJev = field(default_factory=ScriptedJev)

    async def advice(self, trace: NavigationTrace) -> replay.CheckpointAdvice:
        last = trace.steps[-1].index
        det = replay.evaluate_checkpoint(trace, last)
        if det.evidence.get("authoritative"):
            return det
        # Causal checkpoints: first frame and a stall, with deterministic checks on every frame.
        sampled = last == 1 or not any(s.verified_progress for s in trace.steps[-replay.STALL_STEPS_LIMIT:])
        if not sampled or (last != 1 and last < replay.STALL_STEPS_LIMIT) or self.jev.calls >= replay.MAX_JEV_CALLS:
            return det
        report = await replay.replay_with_jev(trace, self.jev, checkpoints=[last],
                                              budget=replay.MAX_JEV_CALLS - self.jev.calls)
        return report.checkpoints[-1]


def prefix(steps: list[TraceStep]) -> NavigationTrace:
    # Both R6 scripts record one model call and one tool call per active step.
    seen = list(steps)
    return NavigationTrace(
        scenario="r6", variant="prefix", brief="", task_success=False, worker_status="running",
        worker_outcome="", stop_reason="", tool_calls=len(seen), model_calls=len(seen), elapsed_seconds=0,
        apparent_motion_steps=sum(step.apparent_motion for step in seen),
        verified_progress_steps=sum(step.verified_progress for step in seen),
        records_created=0, expected_records=0, steps=seen,
    )


async def noop(*args, **kwargs):
    pass


async def nothing_pending(*args, **kwargs):
    return False


def reply(name: str, **args):
    return {"role": "assistant", "tool_calls": [{
        "id": "script", "type": "function", "function": {"name": name, "arguments": json.dumps(args)},
    }]}


@dataclass
class Result:
    success: bool | None
    steps: int
    calls: int
    false_stop: bool = False
    wasted: int = 0
    hopeless_steps: int = 0
    hopeless_calls: int = 0
    approvals: int = 0
    hard_cap: bool = False
    jev_calls: int = 0
    grants: tuple[int, ...] = ()
    retained: tuple[int, ...] = ()
    stop: str = ""
    wrap_reserve: float | None = None


async def run_synthetic(task: Task, arm: Arm) -> Result:
    """Run the production loop against one action and one virtual duration per model turn."""
    clock = asyncio.get_running_loop()
    real_time = clock.time
    elapsed = 0
    steps: list[TraceStep] = []
    milestones: list[int] = []
    grants: list[int] = []
    approvals = model_calls = 0
    retained = ()
    wrap_reserve = None
    shadow_stop = False
    shadow = Shadow()
    progress = Progress()
    sandbox = SimpleNamespace(touch=lambda: None, redact=lambda text: text)

    async def ask_owner(*args, **kwargs):
        nonlocal approvals
        approvals += 1
        # Resolve the actual in-memory card future. Every arm receives the same scripted answer.
        worker._budget_ask[3].set_result(task.owner_yes)
        return True

    async def complete(messages, schemas, *, once=False):
        nonlocal model_calls, retained, wrap_reserve
        model_calls += 1
        if [s["function"]["name"] for s in schemas] == ["finish"]:
            wrap_reserve = run.deadline - clock.time()
            visible = {int(n) for message in messages for n in RECEIPT.findall(message.get("content") or "")}
            retained = tuple(sorted(visible.union(milestones) if arm.checkpoints else visible))
            return reply("finish", result=f"Verified {len(retained)} milestones.", outcome="partial")
        step = task.steps[progress.steps]
        if step.action.tool == "finish":
            return reply("finish", result=step.observation, outcome="done" if task.succeeds else "blocked")
        return reply(step.action.tool, **step.action.args)

    async def tool(client, name, args):
        nonlocal elapsed
        step = task.steps[progress.steps - 1]
        assert (name, args) == (step.action.tool, step.action.args)
        elapsed += task.seconds[progress.steps - 1]
        steps.append(step)
        if step.verified_progress:
            milestones.append(step.index)
        return step.observation

    async def interrupt():
        nonlocal shadow_stop
        if not arm.shadow or not steps:
            return False
        if progress.steps >= run.max_steps or clock.time() >= run.soft_deadline:
            return False  # the production boundary and wrap-up take precedence
        # Leave room for the next model+tool and the reserved wrap-up call.
        if model_calls + len(steps) + shadow.jev.calls + 3 > CALL_LIMIT:
            return True
        advice = await shadow.advice(prefix(steps))
        shadow_stop = advice.advice in INTERVENE
        return shadow_stop or model_calls + len(steps) + shadow.jev.calls + 3 > CALL_LIMIT

    async def ask_more(run, count, why):
        if arm.base == BASE:
            grant = await worker._ask_more(run, count, why)
        elif run.max_steps < OWNER_GATE:
            grant = min(await worker._ask_more(run, count, why), OWNER_GATE - run.max_steps)
        else:
            # The larger starting tranche can consume the automatic allowance. Crossing
            # the original owner boundary still goes through the real approval card.
            gated = replace(run, extensions=1)
            gated.base_steps = run.base_steps
            grant = await worker._ask_more(gated, count, why)
        if grant:
            grants.append(count)
        return grant

    app = SimpleNamespace(
        config=None, client=SimpleNamespace(complete=complete),
        store=SimpleNamespace(public_id=noop, set_desktop_budget=noop, record_owner_event=noop,
                              # No owner revisions in the eval: no boundary item, nothing pending to seal.
                              desktop_boundary=noop, seal_desktop_revisions=nothing_pending),
        dispatch=SimpleNamespace(desktop_pause=noop, desktop_budget_ask=ask_owner, settle_budget_card=noop),
    )
    worker = DesktopWorker(app, sandbox)
    run = Run(1, 1, "", "", "Read the synthetic sections.", frozenset({"click", "finish"}),
              min(arm.base, OWNER_GATE, MAX_EXTENDED_STEPS), real_time() + WORK_SECONDS,
              step=noop, tool=tool, work_seconds=WORK_SECONDS, ask_more=ask_more, interrupted=interrupt)
    run.base_steps = arm.base
    stop = "finish"
    with patch.object(clock, "time", side_effect=lambda: real_time() + elapsed):
        try:
            await worker._loop(sandbox, run, progress)
        except LimitReached as exc:
            stop = exc.why
        except Interrupted:
            stop = "shadow" if shadow_stop else "calls"

    success = progress.outcome == "done" and progress.steps == len(task.steps) and task.succeeds
    # Finish in the normal loop counts as a tool call. Wrap-up only parses the model reply.
    calls = model_calls + len(steps) + (stop == "finish") + shadow.jev.calls
    assert calls <= CALL_LIMIT
    return Result(
        success, progress.steps, calls,
        wasted=sum(not any(at < stamp <= end for stamp in milestones) and not
                   (success and at < progress.steps <= end)
                   for at, end in zip(grants, [*grants[1:], progress.steps])),
        hopeless_steps=progress.steps if task.hopeless else 0, hopeless_calls=calls if task.hopeless else 0,
        approvals=approvals, hard_cap=stop == "steps" and progress.steps == MAX_EXTENDED_STEPS,
        jev_calls=shadow.jev.calls, grants=tuple(grants), retained=retained, stop=stop,
        wrap_reserve=wrap_reserve,
    )


async def run_short_replay(trace: NavigationTrace, arm: Arm) -> Result:
    """Replay only the supplied prefix of an R5 baseline-equivalent fixture."""
    shadow = Shadow()
    seen = []
    for step in trace.steps:
        if step.result_status in {"finish", "wrap_up"} or step.action.tool == "finish":
            break
        seen.append(step)
        if arm.shadow and (await shadow.advice(prefix(seen))).advice in INTERVENE:
            # These fixtures record one model and tool per trace row. A hypothetical
            # R6 wrap-up adds one model call. The recorded continuation stays censored
            # whenever the original run itself did not show a terminal finish.
            return Result(False if trace.stop_reason == "finish" else None, len(seen),
                          2 * len(seen) + 1 + shadow.jev.calls,
                          false_stop=trace.stop_reason == "finish" and trace.task_success,
                          jev_calls=shadow.jev.calls, stop="shadow")
    return Result(trace.task_success if trace.stop_reason == "finish" else None,
                  len(trace.steps), trace.model_calls + trace.tool_calls + shadow.jev.calls,
                  jev_calls=shadow.jev.calls, stop=trace.stop_reason)


async def compare_synthetic(tasks: list[Task]) -> list[tuple[Arm, list[Result]]]:
    baseline = [await run_synthetic(task, ARMS[0]) for task in tasks]
    rows = [(ARMS[0], baseline)]
    for arm in ARMS[1:]:
        results = [await run_synthetic(task, arm) for task in tasks]
        for current, result in zip(baseline, results, strict=True):
            result.false_stop = result.stop in {"shadow", "calls"} and current.success is True
        rows.append((arm, results))
    return rows


def table(rows: list[tuple[Arm, list[Result]]]) -> str:
    lines = [
        "| Arm | Useful | Unknown | Steps | Calls | Useful / 100 steps | Useful / 100 calls | False stops | Wasted grants | Hopeless steps / calls | Owner asks | Hard cap | Jev calls |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for arm, results in rows:
        useful = sum(r.success is True for r in results)
        unknown = sum(r.success is None for r in results)
        steps = sum(r.steps for r in results)
        calls = sum(r.calls for r in results)
        totals = [sum(getattr(r, field) for r in results)
                  for field in ("false_stop", "wasted", "hopeless_steps", "hopeless_calls", "approvals", "hard_cap", "jev_calls")]
        false_stops, wasted, hopeless_steps, hopeless_calls, asks, cap, jev = totals
        lines.append(f"| {arm.name} | {useful} | {unknown} | {steps} | {calls} | {100 * useful / steps:.2f} | "
                     f"{100 * useful / calls:.2f} | {false_stops} | {wasted} | {hopeless_steps} / {hopeless_calls} | "
                     f"{asks} | {cap} | {jev} |")
    return "\n".join(lines)


async def main():
    tasks = synthetic_tasks()
    synthetic = await compare_synthetic(tasks)
    equivalents = [NavigationTrace.from_json(path.read_text()) for path in sorted(FIXTURES.glob("baseline_*.json"))]
    existing = [(arm, [await run_short_replay(trace, arm) for trace in equivalents]) for arm in ARMS]
    print(f"### Synthetic ({len(tasks)} tasks, seed {SEED})\n\n{table(synthetic)}")
    print(f"\n### Synthetic R5 baseline equivalents ({len(equivalents)} traces)\n\n{table(existing)}")
    print("\n### Observed\n\nNo recorded real task traces in the evaluated fixtures.")


if __name__ == "__main__":
    asyncio.run(main())
