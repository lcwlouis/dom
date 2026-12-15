"""Boundary and measurement checks for the R6 offline evaluation."""

import importlib.util
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from dom.desktop import supervisor_replay as replay
from dom.desktop.trace import NavigationTrace, TraceAction, TraceStep
from dom.desktop.worker import MAX_EXTENDED_STEPS, RESERVE_SECONDS, RESERVE_SHARE
# scripts/ is not a package, so load the evaluation by path, as tests/test_changelog.py does.
_spec = importlib.util.spec_from_file_location("desktop_budget_eval", Path(__file__).resolve().parents[1] / "scripts/desktop_budget_eval.py")
_eval = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = _eval  # dataclasses look their module up while the file runs
_spec.loader.exec_module(_eval)
ARMS = _eval.ARMS
BASE = _eval.BASE
CALL_LIMIT = _eval.CALL_LIMIT
FIXTURES = _eval.FIXTURES
OWNER_GATE = _eval.OWNER_GATE
WORK_SECONDS = _eval.WORK_SECONDS
Shadow = _eval.Shadow
compare_synthetic = _eval.compare_synthetic
prefix = _eval.prefix
run_short_replay = _eval.run_short_replay
run_synthetic = _eval.run_synthetic
synthetic_tasks = _eval.synthetic_tasks


async def test_matched_cohort_measures_budget_boundaries_and_shadow_costs():
    tasks = synthetic_tasks()
    assert tasks == synthetic_tasks()
    assert tasks != synthetic_tasks(seed=1)
    rows = await compare_synthetic(tasks)
    current = dict(zip((task.name for task in tasks), rows[0][1], strict=True))
    assert current["before-base-0"].grants == ()
    assert current["before-base-0"].success
    assert current["auto-0"].grants == (BASE,)
    assert current["auto-0"].success
    assert current["approval-0"].grants == (BASE, OWNER_GATE)
    assert current["approval-0"].approvals == 1
    assert current["approval-0"].success
    assert current["hard-cap-0"].steps == MAX_EXTENDED_STEPS
    assert current["hard-cap-0"].hard_cap
    assert current["stall-0"].wasted == 2

    for arm, results in rows:
        by_name = dict(zip((task.name for task in tasks), results, strict=True))
        assert by_name["veto-0"].steps == OWNER_GATE
        assert by_name["veto-0"].approvals == 1
        assert not by_name["veto-0"].success
        assert all(result.calls <= CALL_LIMIT for result in results)
        assert all(result.jev_calls <= replay.MAX_JEV_CALLS for result in results)
        if arm.shadow:
            assert by_name["recovers-0"].false_stop
            assert by_name["hopeless-0"].hopeless_calls < current["hopeless-0"].hopeless_calls
            assert by_name["hard-cap-0"].stop == "calls"
        else:
            assert by_name["hard-cap-0"].hard_cap

    checkpoint = rows[1][1]
    for task, baseline, saved in zip(tasks, rows[0][1], checkpoint, strict=True):
        assert replace(saved, retained=baseline.retained, wrap_reserve=baseline.wrap_reserve) == baseline
        if saved.wrap_reserve is not None:
            assert saved.retained == tuple(step.index for step in task.steps[:saved.steps] if step.verified_progress)
    assert len(checkpoint[9].retained) > len(rows[0][1][9].retained)


async def test_virtual_clock_leaves_real_wrap_up_reserve_after_time_stop():
    task = next(task for task in synthetic_tasks() if task.name == "approval-2")
    task = replace(task, seconds=(30,) * len(task.steps), owner_yes=False)
    result = await run_synthetic(task, ARMS[0])
    assert result.stop == "time"
    assert result.steps < OWNER_GATE
    assert result.grants[0] < BASE
    assert result.approvals == 1
    assert result.wrap_reserve == pytest.approx(min(RESERVE_SECONDS, WORK_SECONDS * RESERVE_SHARE), abs=31)
    assert not result.success


async def test_authoritative_stop_still_wins_when_jev_is_spent():
    shadow = Shadow()
    shadow.jev.calls = replay.MAX_JEV_CALLS
    refused = TraceStep(1, TraceAction("click"), "Denied", False,
                        {"permission_denied": True}, result_status="refused")
    advice = await shadow.advice(prefix([refused]))
    assert advice.advice == "stop"
    assert advice.evidence["authoritative"]
    assert shadow.jev.calls == replay.MAX_JEV_CALLS


@pytest.mark.parametrize("arm", ARMS, ids=lambda arm: arm.name)
async def test_short_trace_truncation_remains_unknown(arm):
    truncated = NavigationTrace.from_json((FIXTURES / "baseline_form_rerender_lost_values.json").read_text())
    assert truncated.stop_reason == "steps"
    result = await run_short_replay(truncated, arm)
    assert result.success is None
    assert result.steps <= len(truncated.steps)
    assert not result.approvals and not result.hard_cap


def test_shadow_prefix_counts_only_the_steps_seen_so_far():
    seen = [
        TraceStep(1, TraceAction("click"), "Opened", True, {}, apparent_motion=True),
        TraceStep(2, TraceAction("click"), "Waiting", False, {}, apparent_motion=False),
    ]
    trace = prefix(seen)
    seen.append(TraceStep(3, TraceAction("click"), "Next", True, {}, apparent_motion=True))
    assert trace.tool_calls == trace.model_calls == len(trace.steps) == 2
    assert trace.apparent_motion_steps == trace.verified_progress_steps == 1
    trace.validate_step_counts()
