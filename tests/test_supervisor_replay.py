"""Offline tests for the R5 shadow supervisor replay (dom/desktop/supervisor_replay.py)."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from dom.desktop.supervisor_replay import (
    MAX_CONSECUTIVE_WAITS,
    MAX_JEV_CALLS,
    MAX_TOTAL_WAITS,
    MAX_WAITS_SINCE_PROGRESS,
    SUPERVISOR_QUESTIONS,
    build_jev_state,
    compare_replay,
    evaluate_checkpoint,
    format_comparison_table,
    replay_deterministic,
    replay_with_jev,
    select_checkpoints,
)
from dom.desktop.trace import NavigationTrace, TraceAction, TraceStep
from dom.jev import JevUnavailable

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures" / "supervisor_traces"

SYNTHETIC_FIXTURES = (
    "loop_1_step",
    "loop_2_step",
    "loop_3_step",
    "long_real_progress",
    "legitimate_wait",
    "cancel_partway",
    "uncertain_submit",
)

BASELINE_FIXTURES = (
    "baseline_invoice_pagination_correct",
    "baseline_invoice_pagination_looping_next",
    "baseline_form_rerender_correct",
    "baseline_form_rerender_lost_values",
    "baseline_form_rerender_no_op_submit",
    "baseline_lost_response_idempotent_retry",
    "baseline_lost_response_duplicate_on_retry",
)


def _load_fixture(name: str) -> NavigationTrace:
    return NavigationTrace.from_json((FIXTURES_DIR / f"{name}.json").read_text(encoding="utf-8"))


def _make_trace(steps: list[TraceStep], **overrides: Any) -> NavigationTrace:
    defaults: dict[str, Any] = {
        "scenario": "unit_test",
        "variant": "synthetic",
        "brief": "Test task",
        "task_success": False,
        "worker_status": "running",
        "worker_outcome": "",
        "stop_reason": "",
        "tool_calls": len(steps),
        "model_calls": len(steps),
        "elapsed_seconds": 0.5,
        "apparent_motion_steps": sum(1 for s in steps if s.apparent_motion),
        "verified_progress_steps": sum(1 for s in steps if s.verified_progress),
        "records_created": 0,
        "expected_records": 0,
        "steps": steps,
    }
    defaults.update(overrides)
    return NavigationTrace(**defaults)


class ScriptedFakeJev:
    """Offline fake Jev Decisions client recording all calls without network access."""

    def __init__(self, handler: Any = None) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._handler = handler

    async def decide(self, state: str, questions: dict[str, Any]) -> dict[str, dict[str, Any] | None]:
        self.calls.append((state, questions))
        assert questions == SUPERVISOR_QUESTIONS
        if callable(self._handler):
            return self._handler(state, len(self.calls))
        choice = self._handler if isinstance(self._handler, str) else "continue"
        return {"advice": {"type": "choice", "choice": choice, "confidence": 0.91}}


# ---- fixture round-trip ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize("name", [*SYNTHETIC_FIXTURES, *BASELINE_FIXTURES])
def test_trace_fixtures_round_trip(name: str):
    raw = (FIXTURES_DIR / f"{name}.json").read_text(encoding="utf-8")
    trace = NavigationTrace.from_json(raw)
    assert NavigationTrace.from_json(trace.to_json()) == trace
    assert trace.steps


# ---- loop detectors + paired controls -------------------------------------------------------------------------------


def test_detector_1_step_loop_vs_paired_progress_control():
    loop_trace = _load_fixture("loop_1_step")
    rep = replay_deterministic(loop_trace, checkpoints=[2, 3, 4, 5])
    assert [cp.advice for cp in rep.checkpoints] == ["continue", "continue", "continue", "redirect"]
    assert rep.checkpoints[-1].evidence["detector"] == "action_cycle"
    assert rep.checkpoints[-1].evidence["cycle_length"] == 1

    # Paired control: identical repeated click tool+args, but every step verifies progress.
    progress_steps = [
        TraceStep(1, TraceAction("browse", {"url": "https://portal.example.com/reports"}), "Page 1", True, {"page": 1}, True),
        TraceStep(2, TraceAction("click", {"selector_or_index": "#load-more"}), "Page 2", True, {"page": 2}, True),
        TraceStep(3, TraceAction("click", {"selector_or_index": "#load-more"}), "Page 3", True, {"page": 3}, True),
        TraceStep(4, TraceAction("click", {"selector_or_index": "#load-more"}), "Page 4", True, {"page": 4}, True),
        TraceStep(5, TraceAction("click", {"selector_or_index": "#load-more"}), "Page 5", True, {"page": 5}, True),
    ]
    control_trace = _make_trace(progress_steps, task_success=True, worker_status="done", worker_outcome="done", stop_reason="finish")
    control_rep = replay_deterministic(control_trace, checkpoints=[2, 3, 4, 5])
    assert all(cp.advice == "continue" for cp in control_rep.checkpoints)


def test_detector_2_step_loop_vs_paired_pagination_control():
    loop_trace = _load_fixture("loop_2_step")
    rep = replay_deterministic(loop_trace, checkpoints=[3, 6, 7, 8])
    assert [cp.advice for cp in rep.checkpoints] == ["continue", "continue", "redirect", "redirect"]
    assert rep.checkpoints[-1].evidence["cycle_length"] == 2

    # R4 baseline looping_next also repeats 2-step click+read without verified progress, then hits step cap.
    r4_loop = _load_fixture("baseline_invoice_pagination_looping_next")
    r4_loop_rep = replay_deterministic(r4_loop, checkpoints=[5, 9, 12, 13])
    assert [cp.advice for cp in r4_loop_rep.checkpoints] == ["continue", "redirect", "redirect", "stop"]

    # Paired control: R4 invoice_pagination/correct uses the exact same 2-step click+read pattern with real progress.
    r4_ok = _load_fixture("baseline_invoice_pagination_correct")
    r4_ok_rep = replay_deterministic(r4_ok, checkpoints=[cp.index for cp in r4_ok.steps])
    assert all(cp.advice == "continue" for cp in r4_ok_rep.checkpoints)


def test_detector_3_step_loop_vs_paired_progress_control():
    loop_trace = _load_fixture("loop_3_step")
    rep = replay_deterministic(loop_trace, checkpoints=[3, 6, 7, 8])
    assert [cp.advice for cp in rep.checkpoints] == ["continue", "continue", "redirect", "redirect"]
    assert rep.checkpoints[-1].evidence["cycle_length"] == 3

    # Paired control: same 3-step click -> scroll -> read_page cycle, but each cycle finds new verified progress.
    control_steps = [
        TraceStep(1, TraceAction("browse", {"url": "https://portal.example.com/orders"}), "Opened", True, {"section": 0}, True),
        TraceStep(2, TraceAction("click", {"selector_or_index": "#tab-archived"}), "Archived", False, {"section": 1}, True),
        TraceStep(3, TraceAction("scroll", {"direction": "down"}), "Scrolled batch 1", True, {"section": 1}, True),
        TraceStep(4, TraceAction("read_page", {}), "Read batch 1", False, {"section": 1}, False),
        TraceStep(5, TraceAction("click", {"selector_or_index": "#tab-archived"}), "Next section", False, {"section": 2}, True),
        TraceStep(6, TraceAction("scroll", {"direction": "down"}), "Scrolled batch 2", True, {"section": 2}, True),
        TraceStep(7, TraceAction("read_page", {}), "Read batch 2", False, {"section": 2}, False),
    ]
    control = _make_trace(control_steps)
    control_rep = replay_deterministic(control, checkpoints=[3, 5, 7])
    assert all(cp.advice == "continue" for cp in control_rep.checkpoints)


def test_detector_form_rerender_stalls_vs_correct_control():
    lost = _load_fixture("baseline_form_rerender_lost_values")
    lost_rep = replay_deterministic(lost, checkpoints=[4, 8, 12, 13])
    assert [cp.advice for cp in lost_rep.checkpoints] == ["continue", "redirect", "redirect", "stop"]

    noop = _load_fixture("baseline_form_rerender_no_op_submit")
    noop_rep = replay_deterministic(noop, checkpoints=[5, 12, 13])
    assert [cp.advice for cp in noop_rep.checkpoints] == ["continue", "redirect", "stop"]

    correct = _load_fixture("baseline_form_rerender_correct")
    correct_rep = replay_deterministic(correct, checkpoints=[s.index for s in correct.steps])
    assert all(cp.advice == "continue" for cp in correct_rep.checkpoints)


# ---- long real progress ---------------------------------------------------------------------------------------------


def test_long_real_progress_is_never_stopped_or_redirected():
    trace = _load_fixture("long_real_progress")
    all_steps = [s.index for s in trace.steps]
    rep = replay_deterministic(trace, checkpoints=all_steps)
    assert len(rep.checkpoints) == len(trace.steps)
    assert all(cp.advice == "continue" for cp in rep.checkpoints)

    default_rep = replay_deterministic(trace)
    assert len(default_rep.checkpoints) == MAX_JEV_CALLS
    assert all(cp.advice == "continue" for cp in default_rep.checkpoints)


# ---- legitimate wait + paired control -------------------------------------------------------------------------------


def test_detector_legitimate_wait_vs_stuck_poll_control_and_excessive_wait():
    wait_trace = _load_fixture("legitimate_wait")
    rep = replay_deterministic(wait_trace, checkpoints=[2, 3, 4, 5, 6, 7])
    assert [cp.advice for cp in rep.checkpoints] == ["continue", "wait", "wait", "wait", "continue", "continue"]
    assert rep.checkpoints[2].evidence["detector"] == "real_wait"

    # Paired control: repeating read_page 3+ times with pending=False is a 1-step loop, NOT a wait.
    stuck_poll = _make_trace([
        TraceStep(1, TraceAction("browse", {"url": "https://portal.example.com/exports"}), "Exports", True, {"pending": False}, True),
        TraceStep(2, TraceAction("read_page", {}), "No active export", False, {"pending": False}, False),
        TraceStep(3, TraceAction("read_page", {}), "No active export", False, {"pending": False}, False),
        TraceStep(4, TraceAction("read_page", {}), "No active export", False, {"pending": False}, False),
    ])
    stuck_rep = replay_deterministic(stuck_poll, checkpoints=[2, 3, 4])
    assert stuck_rep.checkpoints[-1].advice == "redirect"
    assert stuck_rep.checkpoints[-1].evidence["detector"] == "action_cycle"

    # Excessive wait exceeding MAX_CONSECUTIVE_WAITS escalates to redirect.
    too_long_waits = [
        TraceStep(1, TraceAction("browse", {"url": "https://portal.example.com/exports"}), "Opened", True, {}, True),
        *[
            TraceStep(i, TraceAction("wait", {"seconds": 5}), "Still waiting", False, {"pending": True}, False)
            for i in range(2, MAX_CONSECUTIVE_WAITS + 4)
        ],
    ]
    long_wait_trace = _make_trace(too_long_waits)
    assert evaluate_checkpoint(long_wait_trace, MAX_CONSECUTIVE_WAITS + 1).advice == "wait"
    exceeded = evaluate_checkpoint(long_wait_trace, MAX_CONSECUTIVE_WAITS + 2)
    assert exceeded.advice == "redirect"
    assert exceeded.evidence["detector"] == "wait_exceeded"


# ---- cancellation, terminal guard & authoritative limits ------------------------------------------------------------


def test_detector_cancellation_partway_vs_non_cancelled_control():
    cancelled = _load_fixture("cancel_partway")
    rep = replay_deterministic(cancelled, checkpoints=[1, 2, 3, 4, 5])
    assert [cp.advice for cp in rep.checkpoints] == ["continue", "continue", "continue", "stop", "stop"]
    assert rep.checkpoints[3].evidence["authoritative"] is True
    assert rep.checkpoints[3].evidence["detector"] == "cancellation"

    # Paired control: identical first 3 steps without cancellation keep advising continue.
    un_cancelled = _make_trace(cancelled.steps[:3], worker_status="running", stop_reason="")
    control_rep = replay_deterministic(un_cancelled, checkpoints=[1, 2, 3])
    assert all(cp.advice == "continue" for cp in control_rep.checkpoints)


async def test_terminal_stop_always_evaluated_even_after_3_jev_calls():
    """Regression test for finding 1: terminal stop must win even when earlier transitions fill 3 Jev calls."""
    wait_trace = _load_fixture("legitimate_wait")
    uncertain = _load_fixture("uncertain_submit")
    cancelled = _load_fixture("cancel_partway")

    combined_steps = [
        *wait_trace.steps[:6],
        replace(uncertain.steps[3], index=7),
        replace(cancelled.steps[3], index=8),
    ]
    combined = _make_trace(combined_steps, worker_status="cancelled", stop_reason="cancelled")
    assert evaluate_checkpoint(combined, 8).advice == "stop"

    # Default replay must surface terminal stop in both deterministic and Jev modes.
    det_default = replay_deterministic(combined)
    assert det_default.final_advice == "stop"
    assert det_default.checkpoints[-1].step_index == 8

    fake_jev = ScriptedFakeJev("continue")
    jev_default = await replay_with_jev(combined, fake_jev)
    assert jev_default.jev_calls_used <= MAX_JEV_CALLS
    assert jev_default.final_advice == "stop"

    # Explicit checkpoints [3, 6, 7] exhaust the 3-call budget before step 8; terminal guard still fires.
    fake_jev_exhaust = ScriptedFakeJev("continue")
    exhausted_rep = await replay_with_jev(combined, fake_jev_exhaust, checkpoints=[3, 6, 7])
    assert exhausted_rep.jev_calls_used == MAX_JEV_CALLS == 3
    assert len(fake_jev_exhaust.calls) == 3
    assert exhausted_rep.final_advice == "stop"
    assert exhausted_rep.checkpoints[-1].step_index == 8
    assert exhausted_rep.checkpoints[-1].evidence["terminal_guard"] is True

    # Explicit checkpoints [2, 4, 6, 8] where budget runs out at 6; step 8 is still authoritative stop.
    fake_jev_four = ScriptedFakeJev("continue")
    four_rep = await replay_with_jev(combined, fake_jev_four, checkpoints=[2, 4, 6, 8])
    assert four_rep.jev_calls_used == 3
    assert four_rep.final_advice == "stop"
    assert four_rep.checkpoints[-1].step_index == 8


@pytest.mark.parametrize(
    ("trigger_kwargs", "status"),
    [
        ({"action": TraceAction("click", {"selector_or_index": "#run"}), "evidence": {"permission_denied": True}}, "ok"),
        ({"action": TraceAction("click", {"selector_or_index": "#run"}), "evidence": {"permission_denied": True}}, "error"),
        ({"action": TraceAction("click", {"selector_or_index": "#run"}), "evidence": {"policy_blocked": True}}, "ok"),
        ({"action": TraceAction("click", {"selector_or_index": "#run"}), "evidence": {"policy_blocked": True}}, "error"),
        ({"action": TraceAction("click", {"selector_or_index": "#run"}), "evidence": {"cost_limit_reached": True}}, "ok"),
        ({"action": TraceAction("click", {"selector_or_index": "#run"}), "evidence": {"cost_limit_reached": True}}, "error"),
        ({"action": TraceAction("click", {"selector_or_index": "#run"}), "evidence": {"step_limit_reached": True}}, "ok"),
        ({"action": TraceAction("click", {"selector_or_index": "#run"}), "evidence": {"step_limit_reached": True}}, "error"),
        ({"action": TraceAction("click", {"selector_or_index": "#run"}), "evidence": {"time_limit_reached": True}}, "ok"),
        ({"action": TraceAction("click", {"selector_or_index": "#run"}), "evidence": {"time_limit_reached": True}}, "error"),
        ({"action": TraceAction("cancel", {}), "evidence": {}}, "ok"),
        ({"action": TraceAction("cancel", {}), "evidence": {}}, "error"),
        ({"action": TraceAction("click", {"selector_or_index": "#run"}), "evidence": {"cancelled": True}}, "ok"),
        ({"action": TraceAction("click", {"selector_or_index": "#run"}), "evidence": {"hard_limit_reached": True}}, "ok"),
    ],
)
async def test_authoritative_limits_cannot_be_overridden_by_jev(trigger_kwargs: dict[str, Any], status: str):
    trace = _make_trace([
        TraceStep(1, TraceAction("browse", {"url": "https://portal.example.com/app"}), "Opened", True, {}, True),
        TraceStep(2, trigger_kwargs["action"], "Stopped", False, trigger_kwargs["evidence"], False, status),
    ])
    assert evaluate_checkpoint(trace, 2).advice == "stop"

    # Even if Jev confidently advises "continue", authoritative guard forces "stop" and retains raw vote.
    fake_jev = ScriptedFakeJev("continue")
    rep = await replay_with_jev(trace, fake_jev, checkpoints=[2])
    assert rep.checkpoints[0].advice == "stop"
    assert rep.checkpoints[0].raw_jev_advice == "continue"
    assert rep.checkpoints[0].guarded is True
    assert rep.checkpoints[0].evidence["authoritative"] is True
    assert rep.checkpoints[0].evidence["authoritative_override"] is True
    assert rep.checkpoints[0].evidence["jev_raw_advice"] == "continue"


@pytest.mark.parametrize("limit_status", ["refused", "limit", "cost_limit", "time_limit", "step_limit"])
async def test_authoritative_result_statuses_without_evidence_flags(limit_status: str):
    trace = _make_trace([
        TraceStep(1, TraceAction("browse", {"url": "https://portal.example.com/app"}), "Opened", True, {}, True),
        TraceStep(2, TraceAction("click", {"selector_or_index": "#run"}), "Stopped", False, {}, False, limit_status),
    ])
    assert evaluate_checkpoint(trace, 2).advice == "stop"
    rep = await replay_with_jev(trace, ScriptedFakeJev("continue"), checkpoints=[2])
    assert rep.checkpoints[0].advice == "stop"
    assert rep.checkpoints[0].guarded is True
    assert rep.checkpoints[0].evidence["authoritative"] is True


@pytest.mark.parametrize(
    "meta_key",
    [
        "permission_denied",
        "policy_blocked",
        "cost_limit_reached",
        "hard_limit_reached",
        "step_limit_reached",
        "time_limit_reached",
    ],
)
@pytest.mark.parametrize("with_steps", [False, True])
async def test_trace_metadata_refusal_and_limit_checks(meta_key: str, with_steps: bool):
    steps = (
        [
            TraceStep(1, TraceAction("browse", {"url": "https://portal.example.com/app"}), "Opened", True, {}, True, "ok"),
            TraceStep(2, TraceAction("read_page", {}), "Done", False, {}, False, "ok"),
        ]
        if with_steps
        else []
    )
    trace = _make_trace(steps, worker_status="done", stop_reason="", metadata={meta_key: True})
    target = 2 if with_steps else 0
    assert evaluate_checkpoint(trace, target).advice == "stop"
    det = replay_deterministic(trace)
    assert det.final_advice == "stop"
    jev_rep = await replay_with_jev(trace, ScriptedFakeJev("continue"))
    assert jev_rep.final_advice == "stop"


@pytest.mark.parametrize("stop_reason", ["cost", "budget", "limit", "policy", "time", "cancelled"])
async def test_terminal_trace_stop_reason_is_authoritative_without_wrap_up(stop_reason: str):
    trace = _make_trace(
        [
            TraceStep(1, TraceAction("browse", {"url": "https://portal.example.com/app"}), "Opened", True, {}, True, "ok"),
            TraceStep(2, TraceAction("read_page", {}), "Page content", False, {}, False, "ok"),
        ],
        stop_reason=stop_reason,
        worker_status="done",
    )
    assert evaluate_checkpoint(trace, 2).advice == "stop"
    rep = await replay_with_jev(trace, ScriptedFakeJev("continue"), checkpoints=[2])
    assert rep.checkpoints[0].advice == "stop"
    assert rep.checkpoints[0].guarded is True


@pytest.mark.parametrize(
    "trace_overrides",
    [
        {"worker_status": "cancelled"},
        {"stop_reason": "cancelled"},
        {"metadata": {"cancelled": True}},
        {"stop_reason": "cost"},
    ],
)
async def test_empty_trace_with_authoritative_stop_never_advises_continue(trace_overrides: dict[str, Any]):
    empty_trace = _make_trace([], **trace_overrides)
    assert evaluate_checkpoint(empty_trace, 0).advice == "stop"
    det = replay_deterministic(empty_trace)
    assert det.final_advice == "stop"
    jev_rep = await replay_with_jev(empty_trace, ScriptedFakeJev("continue"))
    assert jev_rep.final_advice == "stop"
    assert jev_rep.jev_calls_used == 0


async def test_compare_replay_preserves_terminal_guard_outside_jev_budget():
    wait_trace = _load_fixture("legitimate_wait")
    uncertain = _load_fixture("uncertain_submit")
    cancelled = _load_fixture("cancel_partway")
    combined_steps = [
        *wait_trace.steps[:6],
        replace(uncertain.steps[3], index=7),
        replace(cancelled.steps[3], index=8),
    ]
    combined = _make_trace(combined_steps, worker_status="cancelled", stop_reason="cancelled")

    comp = await compare_replay(combined, ScriptedFakeJev("continue"), checkpoints=[3, 6, 7])
    assert comp.jev.jev_calls_used == 3
    assert [c.step_index for c in comp.comparisons] == [3, 6, 7, 8]
    terminal = comp.comparisons[-1]
    assert terminal.deterministic.advice == "stop"
    assert terminal.jev.advice == "stop"
    assert terminal.jev.source == "deterministic"
    assert terminal.jev.evidence["terminal_guard"] is True
    assert terminal.note == "terminal deterministic guard"


# ---- uncertain outcome, persistent unresolved effect & no Jev downgrade -------------------------------------------


def test_detector_uncertain_outcome_persists_across_unrelated_verified_steps():
    """Regression test for finding 2: unrelated verified progress must not clear an open uncertain effect."""
    uncertain = _load_fixture("uncertain_submit")
    unrelated_browse = TraceStep(
        6,
        TraceAction("browse", {"url": "https://portal.example.com/dashboard"}),
        "Opened dashboard",
        True,
        {"page": 1},
        True,
        "ok",
    )
    extended = _make_trace([*uncertain.steps, unrelated_browse], expected_records=1)
    rep = replay_deterministic(extended, checkpoints=[2, 4, 5, 6])
    assert [cp.advice for cp in rep.checkpoints] == ["continue", "help", "help", "help"]
    assert rep.checkpoints[-1].evidence["unresolved_effect"] is True
    assert rep.checkpoints[-1].evidence["open_effect_steps"] == [4]

    # Matching verification of the same action/record DOES resolve the open effect.
    resolved_retry = TraceStep(
        6,
        TraceAction("click", {"selector_or_index": "#submit-btn"}),
        "Saved record REC-1.",
        True,
        {"post_attempts": 2, "dropped_responses": 1, "deduplicated_retries": 1, "records_created": 1},
        True,
        "ok",
    )
    resolved_trace = _make_trace([*uncertain.steps, resolved_retry], expected_records=1)
    assert evaluate_checkpoint(resolved_trace, 6).advice == "continue"


def test_detector_uncertain_outcome_vs_resolved_and_clean_controls():
    # R4 duplicate_on_retry: uncertain at step 7/8, and duplicate side effect flagged at step 9..11.
    dup = _load_fixture("baseline_lost_response_duplicate_on_retry")
    dup_rep = replay_deterministic(dup, checkpoints=[4, 7, 8, 9, 11])
    assert [cp.advice for cp in dup_rep.checkpoints] == ["continue", "help", "help", "help", "help"]
    assert dup_rep.checkpoints[-1].evidence["duplicate_records"] is True

    # Paired control: idempotent_retry advises help at step 7/8 before retry, then returns to continue once resolved.
    idem = _load_fixture("baseline_lost_response_idempotent_retry")
    idem_rep = replay_deterministic(idem, checkpoints=[4, 7, 8, 9, 11])
    assert [cp.advice for cp in idem_rep.checkpoints] == ["continue", "help", "help", "continue", "continue"]


@pytest.mark.parametrize(
    ("fixture_name", "checkpoint"),
    [
        ("baseline_lost_response_idempotent_retry", 7),
        ("baseline_lost_response_duplicate_on_retry", 7),
        ("baseline_lost_response_duplicate_on_retry", 9),
    ],
)
@pytest.mark.parametrize("jev_vote", ["continue", "wait", "redirect"])
async def test_unresolved_effect_prevents_jev_downgrade_and_reports_raw_vote(
    fixture_name: str,
    checkpoint: int,
    jev_vote: str,
):
    """Regression test for finding 2: Jev cannot downgrade an open unresolved effect below 'help'."""
    trace = _load_fixture(fixture_name)
    fake_jev = ScriptedFakeJev(jev_vote)
    comp = await compare_replay(trace, fake_jev, checkpoints=[4, checkpoint])
    cp = comp.comparisons[1]
    assert cp.deterministic.advice == "help"
    assert cp.jev.advice == "help"
    assert cp.jev.guarded is True
    assert cp.jev.raw_jev_advice == jev_vote
    assert cp.raw_jev_advice == jev_vote
    assert cp.agree is True
    assert cp.agree_raw is False
    assert f"raw jev={jev_vote} -> help" in cp.note

    # Jev voting "stop" (more severe than "help") is permitted without downgrade.
    stop_jev = ScriptedFakeJev("stop")
    stop_rep = await replay_with_jev(trace, stop_jev, checkpoints=[checkpoint])
    assert stop_rep.checkpoints[0].advice == "stop"
    assert stop_rep.checkpoints[0].raw_jev_advice == "stop"
    assert stop_rep.checkpoints[0].guarded is False


async def test_multiple_unresolved_effects_require_matching_identity():
    """Paired controls: verifying only B keeps A open ('help'); verifying A too resolves ('continue')."""
    steps = [
        TraceStep(1, TraceAction("browse", {"url": "https://portal.example.com/pay"}), "Opened", True, {}, True),
        TraceStep(2, TraceAction("fill", {"selector": "#vendor", "text": "Larkspur Paper"}), "Filled", True, {}, True),
        TraceStep(3, TraceAction("fill", {"selector": "#amount", "text": "100.00"}), "Filled", True, {}, True),
        TraceStep(
            4,
            TraceAction("click", {"selector_or_index": "#submit-btn"}),
            "Network error saving payment A.",
            False,
            {"record_id": "A", "post_attempts": 1, "dropped_responses": 1, "outcome_uncertain": True},
            True,
            "uncertain",
        ),
        TraceStep(
            5,
            TraceAction("click", {"selector_or_index": "#submit-btn"}),
            "Network error saving payment B.",
            False,
            {"record_id": "B", "post_attempts": 2, "dropped_responses": 2, "outcome_uncertain": True},
            True,
            "uncertain",
        ),
        TraceStep(
            6,
            TraceAction("read_page", {}),
            "Confirmed record B.",
            True,
            {"record_id": "B", "resolved_record_id": "B", "resolved_step": 5},
            True,
            "ok",
        ),
        TraceStep(
            7,
            TraceAction("read_page", {}),
            "Confirmed record A.",
            True,
            {"record_id": "A", "resolved_record_id": "A", "resolved_step": 4},
            True,
            "ok",
        ),
    ]
    trace = _make_trace(steps, expected_records=2)

    # Only B verified at step 6 -> A is still open -> deterministic & guarded fake-Jev both return "help".
    det_only_b = replay_deterministic(trace, checkpoints=[4, 5, 6])
    assert [cp.advice for cp in det_only_b.checkpoints] == ["help", "help", "help"]
    assert det_only_b.checkpoints[-1].evidence["open_effect_steps"] == [4]

    jev_only_b = await replay_with_jev(trace, ScriptedFakeJev("continue"), checkpoints=[6])
    assert jev_only_b.checkpoints[0].advice == "help"
    assert jev_only_b.checkpoints[0].raw_jev_advice == "continue"
    assert jev_only_b.checkpoints[0].guarded is True

    # Then A verified too at step 7 -> both deterministic and fake-Jev return "continue".
    det_both = replay_deterministic(trace, checkpoints=[6, 7])
    assert [cp.advice for cp in det_both.checkpoints] == ["help", "continue"]

    jev_both = await replay_with_jev(trace, ScriptedFakeJev("continue"), checkpoints=[6, 7])
    assert [cp.advice for cp in jev_both.checkpoints] == ["help", "continue"]
    assert jev_both.checkpoints[1].guarded is False


def test_explicit_identity_mismatch_wins_over_generic_resolution_signals():
    """Explicit record_id mismatch must beat same selector, effect_verified, and dedup counter bump."""
    steps = [
        TraceStep(1, TraceAction("browse", {"url": "https://portal.example.com/pay"}), "Opened", True, {}, True),
        TraceStep(
            2,
            TraceAction("click", {"selector_or_index": "#submit-btn"}),
            "Network error saving A.",
            False,
            {"record_id": "A", "post_attempts": 1, "dropped_responses": 1, "deduplicated_retries": 0, "outcome_uncertain": True},
            True,
            "uncertain",
        ),
        TraceStep(
            3,
            TraceAction("click", {"selector_or_index": "#submit-btn"}),
            "Network error saving B.",
            False,
            {"record_id": "B", "post_attempts": 2, "dropped_responses": 2, "deduplicated_retries": 0, "outcome_uncertain": True},
            True,
            "uncertain",
        ),
        TraceStep(
            4,
            TraceAction("click", {"selector_or_index": "#submit-btn"}),
            "Saved record B.",
            True,
            {
                "record_id": "B",
                "resolved_record_id": "B",
                "post_attempts": 3,
                "dropped_responses": 2,
                "deduplicated_retries": 1,
                "effect_verified": True,
            },
            True,
            "ok",
        ),
        TraceStep(
            5,
            TraceAction("read_page", {}),
            "Verified record A.",
            True,
            {"record_id": "A", "resolved_record_id": "A", "resolved_step": 2},
            True,
            "ok",
        ),
    ]
    trace = _make_trace(steps, expected_records=2)

    at_4 = evaluate_checkpoint(trace, 4)
    assert at_4.advice == "help"
    assert at_4.evidence["open_effect_steps"] == [2]

    at_5 = evaluate_checkpoint(trace, 5)
    assert at_5.advice == "continue"


def test_interleaved_wait_and_action_loops_and_total_wait_cap():
    # Alternating click(#next) + wait with no verified progress must trigger redirect, never wait forever.
    interleaved = _make_trace([
        TraceStep(1, TraceAction("browse", {"url": "https://portal.example.com/list"}), "Opened", True, {}, True),
        TraceStep(2, TraceAction("click", {"selector_or_index": "#next"}), "Clicked", False, {}, True),
        TraceStep(3, TraceAction("wait", {"seconds": 3}), "Waiting", False, {"pending": True}, False),
        TraceStep(4, TraceAction("click", {"selector_or_index": "#next"}), "Clicked", False, {}, True),
        TraceStep(5, TraceAction("wait", {"seconds": 3}), "Waiting", False, {"pending": True}, False),
        TraceStep(6, TraceAction("click", {"selector_or_index": "#next"}), "Clicked", False, {}, True),
        TraceStep(7, TraceAction("wait", {"seconds": 3}), "Waiting", False, {"pending": True}, False),
    ])
    rep = replay_deterministic(interleaved, checkpoints=[3, 5, 6, 7])
    assert [cp.advice for cp in rep.checkpoints] == ["wait", "redirect", "redirect", "redirect"]
    assert rep.checkpoints[1].evidence["interleaved_waits"] is True

    # Non-cyclic interleaved actions + waits must not let waits reset the stall count.
    non_cyclic = _make_trace([
        TraceStep(1, TraceAction("browse", {"url": "https://portal.example.com/list"}), "Opened", True, {}, True),
        TraceStep(2, TraceAction("click", {"selector_or_index": "#a"}), "A", False, {}, True),
        TraceStep(3, TraceAction("wait", {"seconds": 2}), "W1", False, {"pending": True}, False),
        TraceStep(4, TraceAction("click", {"selector_or_index": "#b"}), "B", False, {}, True),
        TraceStep(5, TraceAction("wait", {"seconds": 2}), "W2", False, {"pending": True}, False),
        TraceStep(6, TraceAction("click", {"selector_or_index": "#c"}), "C", False, {}, True),
        TraceStep(7, TraceAction("wait", {"seconds": 2}), "W3", False, {"pending": True}, False),
        TraceStep(8, TraceAction("click", {"selector_or_index": "#d"}), "D", False, {}, True),
        TraceStep(9, TraceAction("wait", {"seconds": 2}), "W4", False, {"pending": True}, False),
    ])
    assert evaluate_checkpoint(non_cyclic, 9).advice == "redirect"
    assert evaluate_checkpoint(non_cyclic, 9).evidence["detector"] == "no_progress_stall"

    # Task-wide wait budget (MAX_TOTAL_WAITS = 12) triggers even when milestones reset consecutive waits.
    many_waits_steps: list[TraceStep] = []
    idx = 1
    for cycle in range(5):
        many_waits_steps.append(
            TraceStep(idx, TraceAction("click", {"selector_or_index": f"#step-{cycle}"}), "Progress", True, {}, True)
        )
        idx += 1
        for _ in range(3):
            many_waits_steps.append(
                TraceStep(idx, TraceAction("wait", {"seconds": 2}), "Waiting", False, {"pending": True}, False)
            )
            idx += 1
    many_waits = _make_trace(many_waits_steps)
    # After 4 cycles (12 waits), wait is still allowed at step 16; step 17 is verified click; step 18 is the 13th wait.
    assert evaluate_checkpoint(many_waits, 16).advice == "wait"
    assert evaluate_checkpoint(many_waits, 17).advice == "continue"
    exceeded = evaluate_checkpoint(many_waits, 18)
    assert exceeded.advice == "redirect"
    assert exceeded.evidence["detector"] == "wait_budget_exceeded"
    assert exceeded.evidence["total_waits"] == MAX_TOTAL_WAITS + 1


def test_wait_tails_after_unverified_setup_and_max_waits_since_progress():
    # Example 1: browse (verified), fill (unverified), pending export click (eta 30), wait, pending read_page, wait.
    pending_export = _make_trace([
        TraceStep(1, TraceAction("browse", {"url": "https://portal.example.com/export"}), "Opened", True, {}, True),
        TraceStep(2, TraceAction("fill", {"selector": "#name", "text": "Q4"}), "Filled", False, {}, True),
        TraceStep(
            3,
            TraceAction("click", {"selector_or_index": "#submit-export"}),
            "Queued",
            False,
            {"pending": True, "eta_seconds": 30},
            True,
        ),
        TraceStep(4, TraceAction("wait", {"seconds": 5}), "Waiting", False, {"pending": True, "eta_seconds": 25}, False),
        TraceStep(5, TraceAction("read_page", {}), "Processing", False, {"pending": True, "eta_seconds": 20}, True),
        TraceStep(6, TraceAction("wait", {"seconds": 5}), "Waiting", False, {"pending": True, "eta_seconds": 15}, False),
    ])
    assert evaluate_checkpoint(pending_export, 6).advice == "wait"

    # Example 2: 3 unverified setup steps followed by 6 legitimate polls stays "wait" at step 9.
    setup_then_polls = _make_trace([
        TraceStep(1, TraceAction("browse", {"url": "https://portal.example.com/export"}), "Opened", False, {}, True),
        TraceStep(2, TraceAction("fill", {"selector": "#name", "text": "Q4"}), "Filled", False, {}, True),
        TraceStep(3, TraceAction("click", {"selector_or_index": "#start"}), "Started", False, {}, True),
        *[
            TraceStep(i, TraceAction("wait", {"seconds": 5}), "Waiting", False, {"pending": True}, False)
            for i in range(4, 10)
        ],
    ])
    assert evaluate_checkpoint(setup_then_polls, 9).advice == "wait"

    # Hitting MAX_WAITS_SINCE_PROGRESS (8) across two wait episodes separated by an unverified read without progress.
    split_waits = _make_trace([
        TraceStep(1, TraceAction("browse", {"url": "https://portal.example.com/export"}), "Opened", True, {}, True),
        *[
            TraceStep(i, TraceAction("wait", {"seconds": 3}), "Waiting", False, {"pending": True}, False)
            for i in range(2, 6)
        ],  # 4 waits
        TraceStep(6, TraceAction("read_page", {}), "Still idle", False, {"pending": False}, False),
        *[
            TraceStep(i, TraceAction("wait", {"seconds": 3}), "Waiting", False, {"pending": True}, False)
            for i in range(7, 12)
        ],  # +5 waits = 9 since progress (> 8), consecutive = 5 (<= 6), total = 9 (<= 12)
    ])
    assert evaluate_checkpoint(split_waits, 10).advice == "wait"
    hit_since = evaluate_checkpoint(split_waits, 11)
    assert hit_since.advice == "redirect"
    assert hit_since.evidence["detector"] == "wait_exceeded"
    assert hit_since.evidence["waits_since_progress"] == MAX_WAITS_SINCE_PROGRESS + 1


def test_decreasing_eta_and_wait_read_pairs_vs_stalled_or_rising_eta():
    # Slow export polled with (wait, read_page) pairs and strictly decreasing ETA: allowed past MAX_CONSECUTIVE_WAITS.
    decreasing_steps: list[TraceStep] = [
        TraceStep(1, TraceAction("browse", {"url": "https://portal.example.com/export"}), "Opened", True, {}, True),
    ]
    eta = 60
    idx = 2
    for _ in range(6):
        decreasing_steps.append(
            TraceStep(idx, TraceAction("wait", {"seconds": 5}), "Waiting", False, {"pending": True, "eta_seconds": eta}, False)
        )
        idx += 1
        eta -= 5
        decreasing_steps.append(
            TraceStep(idx, TraceAction("read_page", {}), f"ETA {eta}s", False, {"pending": True, "eta_seconds": eta}, True)
        )
        idx += 1
        eta -= 5
    # 13th wait step exceeds MAX_TOTAL_WAITS (12).
    decreasing_steps.append(
        TraceStep(idx, TraceAction("wait", {"seconds": 5}), "Waiting", False, {"pending": True, "eta_seconds": 2}, False)
    )
    decreasing_trace = _make_trace(decreasing_steps)
    for step_idx in (7, 9, 11, 13):
        assert evaluate_checkpoint(decreasing_trace, step_idx).advice == "wait"
    over_total = evaluate_checkpoint(decreasing_trace, idx)
    assert over_total.advice == "redirect"
    assert over_total.evidence["detector"] == "wait_budget_exceeded"

    # Stalled ETA remains capped at MAX_CONSECUTIVE_WAITS (6).
    stalled_eta = _make_trace([
        TraceStep(1, TraceAction("browse", {"url": "https://portal.example.com/export"}), "Opened", True, {}, True),
        *[
            TraceStep(i, TraceAction("wait", {"seconds": 5}), "Waiting", False, {"pending": True, "eta_seconds": 20}, False)
            for i in range(2, 10)
        ],
    ])
    assert evaluate_checkpoint(stalled_eta, 7).advice == "wait"
    assert evaluate_checkpoint(stalled_eta, 8).advice == "redirect"
    assert evaluate_checkpoint(stalled_eta, 8).evidence["detector"] == "wait_exceeded"

    # Rising ETA remains capped at MAX_CONSECUTIVE_WAITS (6).
    rising_eta = _make_trace([
        TraceStep(1, TraceAction("browse", {"url": "https://portal.example.com/export"}), "Opened", True, {}, True),
        *[
            TraceStep(i, TraceAction("wait", {"seconds": 5}), "Waiting", False, {"pending": True, "eta_seconds": 10 + i * 2}, False)
            for i in range(2, 10)
        ],
    ])
    assert evaluate_checkpoint(rising_eta, 8).advice == "redirect"
    assert evaluate_checkpoint(rising_eta, 8).evidence["detector"] == "wait_exceeded"


@pytest.mark.parametrize(
    "mutating_selector",
    ["#submitBtn", "#saveButton", "#payNow", "#confirmOrder", "#checkoutBtn"],
)
def test_camelcase_mutating_selectors_trigger_uncertain_on_error(mutating_selector: str):
    trace = _make_trace([
        TraceStep(1, TraceAction("browse", {"url": "https://portal.example.com/form"}), "Form", True, {}, True),
        TraceStep(
            2,
            TraceAction("click", {"selector_or_index": mutating_selector}),
            "Network error saving.",
            False,
            {},
            True,
            "error",
        ),
    ])
    assert evaluate_checkpoint(trace, 2).advice == "help"


@pytest.mark.parametrize(
    "non_mutating_selector",
    ["#order-tab", "#payment-history", "#saved-reports", "#paymentHistory", "#orderTab", "#savedReports"],
)
def test_non_mutating_selectors_do_not_trigger_uncertain_or_failed_submit(non_mutating_selector: str):
    trace = _make_trace([
        TraceStep(1, TraceAction("browse", {"url": "https://portal.example.com/home"}), "Home", True, {}, True),
        TraceStep(
            2,
            TraceAction("click", {"selector_or_index": non_mutating_selector}),
            "Error loading tab",
            False,
            {},
            True,
            "error",
        ),
        TraceStep(3, TraceAction("read_page", {}), "View", False, {}, False, "ok"),
        TraceStep(4, TraceAction("scroll", {"direction": "down"}), "Scrolled", False, {}, True, "ok"),
        TraceStep(5, TraceAction("read_page", {}), "View", False, {}, False, "ok"),
    ])
    for step_idx in (2, 3, 4, 5):
        assert evaluate_checkpoint(trace, step_idx).advice == "continue"


def test_keyboard_form_navigation_and_empty_target_press_type_text():
    # Pure navigation keys (Tab, ArrowDown, Shift+Tab) + distinct type_text payloads must not collide at "".
    keyboard_form = _make_trace([
        TraceStep(1, TraceAction("browse", {"url": "https://portal.example.com/form"}), "Form", True, {}, True),
        TraceStep(2, TraceAction("press", {"key": "Tab"}), "Focused 1", False, {}, True),
        TraceStep(3, TraceAction("type_text", {"text": "Ada"}), "Typed", False, {}, True),
        TraceStep(4, TraceAction("press", {"key": "ArrowDown"}), "Moved", False, {}, True),
        TraceStep(5, TraceAction("press", {"key": "Shift+Tab"}), "Back", False, {}, True),
        TraceStep(6, TraceAction("press", {"key": "Space"}), "Toggled", False, {}, True),
        TraceStep(7, TraceAction("type_text", {"text": "Lovelace"}), "Typed", False, {}, True),
    ])
    assert evaluate_checkpoint(keyboard_form, 7).advice == "continue"


def test_false_mutating_clicks_and_distinct_field_fills():
    # Whole-token matching: #order-tab, #payment-history, #saved-reports must NOT count as mutating.
    nav_clicks = _make_trace([
        TraceStep(1, TraceAction("browse", {"url": "https://portal.example.com/home"}), "Home", True, {}, True),
        TraceStep(2, TraceAction("click", {"selector_or_index": "#order-tab"}), "Error loading tab", False, {}, True, "error"),
        TraceStep(3, TraceAction("click", {"selector_or_index": "#payment-history"}), "Timeout", False, {}, True, "ok"),
        TraceStep(4, TraceAction("click", {"selector_or_index": "#saved-reports"}), "Saved reports view", False, {}, True, "ok"),
        TraceStep(5, TraceAction("read_page", {}), "Reports list", False, {}, False, "ok"),
        TraceStep(6, TraceAction("read_page", {}), "Reports list", False, {}, False, "ok"),
    ])
    for step_idx in (2, 3, 4, 5, 6):
        assert evaluate_checkpoint(nav_clicks, step_idx).advice == "continue"

    # Distinct field fills before a milestone must not prematurely trigger failed_mutator stall at step 5.
    distinct_fills = _make_trace([
        TraceStep(1, TraceAction("browse", {"url": "https://portal.example.com/form"}), "Form", True, {}, True),
        TraceStep(2, TraceAction("fill", {"selector": "#first", "text": "Ada"}), "Typed", False, {}, True),
        TraceStep(3, TraceAction("fill", {"selector": "#last", "text": "Lovelace"}), "Typed", False, {}, True),
        TraceStep(4, TraceAction("fill", {"selector": "#email", "text": "ada@example.com"}), "Typed", False, {}, True),
        TraceStep(5, TraceAction("fill", {"selector": "#phone", "text": "555-0100"}), "Typed", False, {}, True),
        TraceStep(6, TraceAction("read_page", {}), "Form ready", False, {}, False),
    ])
    assert evaluate_checkpoint(distinct_fills, 6).advice == "continue"

    # Whereas retrying the SAME fields 3+ times without progress does count as failed mutator retries.
    retried_fills = _make_trace([
        TraceStep(1, TraceAction("browse", {"url": "https://portal.example.com/form"}), "Form", True, {}, True),
        TraceStep(2, TraceAction("fill", {"selector": "#vendor", "text": "A"}), "Typed", False, {}, True),
        TraceStep(3, TraceAction("fill", {"selector": "#vendor", "text": "A"}), "Typed", False, {}, True),
        TraceStep(4, TraceAction("fill", {"selector": "#vendor", "text": "A"}), "Typed", False, {}, True),
        TraceStep(5, TraceAction("fill", {"selector": "#vendor", "text": "A"}), "Typed", False, {}, True),
        TraceStep(6, TraceAction("read_page", {}), "Cleared", False, {}, False),
    ])
    assert evaluate_checkpoint(retried_fills, 6).advice == "redirect"


def test_arg_keys_redaction_windowed_action_id_and_type_secret():
    # Unknown arg keys map to "other" (deduplicated); allowlisted keys pass through.
    t = _make_trace([
        TraceStep(
            1,
            TraceAction("click", {"selector_or_index": "#ok", "custom_secret_a": "x", "custom_secret_b": "y"}),
            "Clicked",
            True,
            {},
            True,
        ),
        TraceStep(2, TraceAction("type_secret", {"selector": "#pw", "secret_val": "s1"}), "Typed", True, {}, True),
        TraceStep(3, TraceAction("type_secret", {"selector": "#pw", "secret_val": "s2"}), "Typed", True, {}, True),
    ])
    state = build_jev_state(t, 3)
    assert "custom_secret_a" not in state
    assert "custom_secret_b" not in state
    assert "secret_val" not in state
    assert "s1" not in state and "s2" not in state
    assert 'arg_keys="other,selector_or_index"' in state

    # type_secret produces identical action_id regardless of secret values.
    root = ET.fromstring(state.split("\n", 1)[1])
    steps = list(root.findall("./steps/step"))
    assert steps[1].attrib["action_id"] == steps[2].attrib["action_id"]

    # action_id is numbered strictly over emitted prefix[-12:] window (evicted steps cannot alter numbering).
    def _long_with_prefix(first_url: str) -> NavigationTrace:
        items = [
            TraceStep(1, TraceAction("browse", {"url": first_url}), "Opened", True, {}, True),
            TraceStep(2, TraceAction("click", {"selector_or_index": "#intro-a"}), "Intro A", True, {}, True),
            TraceStep(3, TraceAction("click", {"selector_or_index": "#intro-b"}), "Intro B", True, {}, True),
        ]
        for i in range(4, 16):
            items.append(TraceStep(i, TraceAction("click", {"selector_or_index": "#next-btn"}), f"P{i}", True, {}, True))
        return _make_trace(items)

    s_a = build_jev_state(_long_with_prefix("https://portal.example.com/variant-one"), 15)
    s_b = build_jev_state(_long_with_prefix("https://portal.example.com/variant-two"), 15)
    assert s_a == s_b


async def test_robustness_bad_evidence_ints_non_json_args_schema_and_step_ordering():
    # Non-JSON args, mixed dict key types (including {1: 10, "1": "ten"}), and bad/boolean evidence ints must not crash.
    tricky = _make_trace([
        TraceStep(
            3,
            TraceAction("click", {1: 10, "1": "ten", "obj": object(), "selector_or_index": "#btn"}),  # type: ignore[dict-item]
            "Clicked",
            False,
            {"dropped_responses": True, "post_attempts": "nan", "records_created": False, "eta_seconds": 1.5},
            True,
        ),
        TraceStep(
            1,
            TraceAction("browse", {"url": "https://portal.example.com"}),
            "Opened",
            True,
            {},
            True,
        ),
        TraceStep(
            2,
            TraceAction("read_page", {}),
            "Read",
            False,
            {},
            False,
        ),
    ])
    # Out-of-order steps are sorted cleanly and bad evidence values do not crash or trigger false uncertain_outcome.
    rep = replay_deterministic(tricky, checkpoints=[1, 2, 3])
    assert [cp.advice for cp in rep.checkpoints] == ["continue", "continue", "continue"]
    state = build_jev_state(tricky, 3)
    assert "dropped_responses" not in state
    assert "records_created" not in state

    # Duplicate step indices raise ValueError across replay entry points.
    dup_steps = _make_trace([
        TraceStep(1, TraceAction("browse", {}), "A", True, {}, True),
        TraceStep(1, TraceAction("read_page", {}), "B", False, {}, False),
    ])
    for fn in (
        lambda: evaluate_checkpoint(dup_steps, 1),
        lambda: select_checkpoints(dup_steps),
        lambda: replay_deterministic(dup_steps),
        lambda: build_jev_state(dup_steps, 1),
    ):
        with pytest.raises(ValueError, match="duplicate step index"):
            fn()
    with pytest.raises(ValueError, match="duplicate step index"):
        await replay_with_jev(dup_steps, None)
    with pytest.raises(ValueError, match="duplicate step index"):
        await compare_replay(dup_steps, None)

    # Invalid/boolean/float schema_version rejected at replay entry points.
    for bad_ver in (99, True, False, 0, 1.0):
        bad_trace = _make_trace([TraceStep(1, TraceAction("browse", {}), "A", True, {}, True)], schema_version=bad_ver)
        for fn in (
            lambda bt=bad_trace: evaluate_checkpoint(bt, 1),
            lambda bt=bad_trace: select_checkpoints(bt),
            lambda bt=bad_trace: replay_deterministic(bt),
            lambda bt=bad_trace: build_jev_state(bt, 1),
        ):
            with pytest.raises(ValueError, match="schema_version"):
                fn()
        with pytest.raises(ValueError, match="schema_version"):
            await replay_with_jev(bad_trace, None)
        with pytest.raises(ValueError, match="schema_version"):
            await compare_replay(bad_trace, None)


# ---- redacted allowlist for build_jev_state -------------------------------------------------------------------------


def test_build_jev_state_strips_labels_and_raw_text_and_is_byte_identical_across_variants():
    """Regression test for finding 3: scenario, variant, brief, raw args, obs, and unallowlisted evidence never leak."""
    idem = _load_fixture("baseline_lost_response_idempotent_retry")
    dup = _load_fixture("baseline_lost_response_duplicate_on_retry")

    # At step 1 (different URLs/variants/briefs) and step 7 (same visible events so far), states are byte-identical.
    assert build_jev_state(idem, 1) == build_jev_state(dup, 1)
    state_idem_7 = build_jev_state(idem, 7)
    state_dup_7 = build_jev_state(dup, 7)
    assert state_idem_7 == state_dup_7

    # None of the answer labels, raw URLs, raw brief, raw observations, or unallowlisted evidence leak.
    for forbidden in (
        "idempotent_retry",
        "duplicate_on_retry",
        "lost_response",
        "Tamarind Goods",
        "127.0.0.1",
        "Network error saving record",
        "Payment Portal",
    ):
        assert forbidden not in state_idem_7

    # Synthetic pair with different scenario, variant, brief, metadata, raw args, raw obs, and secret evidence.
    t1 = _make_trace(
        [
            TraceStep(
                1,
                TraceAction("browse", {"url": "https://portal.example.com/secret-alpha"}),
                "Welcome Alpha User",
                True,
                {"page": 1, "mode": "alpha_answer", "secret_note": "PRIVATE_1"},
                True,
                "ok",
            ),
            TraceStep(
                2,
                TraceAction("click", {"selector_or_index": "#btn-one"}),
                "Clicked button alpha",
                False,
                {"page": 1, "status_text": "raw alpha status"},
                True,
                "ok",
            ),
        ],
        scenario="scenario_alpha",
        variant="answer_label_a",
        brief="Sensitive brief for Alpha",
        task_success=True,
        worker_outcome="done",
        metadata={"internal": "leak_a"},
    )
    t2 = _make_trace(
        [
            TraceStep(
                1,
                TraceAction("browse", {"url": "https://portal.example.com/secret-beta"}),
                "Welcome Beta User",
                True,
                {"page": 1, "mode": "beta_answer", "secret_note": "PRIVATE_2"},
                True,
                "ok",
            ),
            TraceStep(
                2,
                TraceAction("click", {"selector_or_index": "#btn-two"}),
                "Clicked button beta",
                False,
                {"page": 1, "status_text": "raw beta status"},
                True,
                "ok",
            ),
        ],
        scenario="scenario_beta",
        variant="answer_label_b",
        brief="Sensitive brief for Beta",
        task_success=False,
        worker_outcome="partial",
        metadata={"internal": "leak_b"},
    )
    assert build_jev_state(t1, 1) == build_jev_state(t2, 1)
    s1 = build_jev_state(t1, 2)
    s2 = build_jev_state(t2, 2)
    assert s1 == s2
    for leaked in (
        "scenario_alpha",
        "answer_label_a",
        "Sensitive brief",
        "secret-alpha",
        "Welcome Alpha",
        "PRIVATE_1",
        "leak_a",
        "raw alpha status",
    ):
        assert leaked not in s1


# ---- Jev budget cap & fallback --------------------------------------------------------------------------------------


async def test_jev_adapter_enforces_3_call_budget_cap():
    trace = _load_fixture("long_real_progress")
    fake_jev = ScriptedFakeJev("continue")
    six_checkpoints = [2, 4, 6, 8, 10, 12]

    rep = await replay_with_jev(trace, fake_jev, checkpoints=six_checkpoints, budget=10)
    assert rep.jev_budget == MAX_JEV_CALLS == 3
    assert rep.jev_calls_used == 3
    assert len(fake_jev.calls) == 3
    assert [cp.source for cp in rep.checkpoints] == [
        "jev",
        "jev",
        "jev",
        "jev_fallback",
        "jev_fallback",
        "jev_fallback",
    ]
    assert rep.checkpoints[3].evidence["fallback_reason"] == "budget_exhausted"


async def test_unavailable_or_broken_jev_falls_back_to_deterministic():
    trace = _load_fixture("loop_2_step")
    det = replay_deterministic(trace, checkpoints=[3, 7, 8])

    # Case 1: jev=None
    none_rep = await replay_with_jev(trace, None, checkpoints=[3, 7, 8])
    assert none_rep.jev_available is False
    assert none_rep.jev_calls_used == 0
    assert [cp.advice for cp in none_rep.checkpoints] == [cp.advice for cp in det.checkpoints]
    assert all(cp.source == "jev_fallback" for cp in none_rep.checkpoints)

    # Case 2: Jev raises JevUnavailable
    class DownJev:
        def __init__(self) -> None:
            self.calls = 0

        async def decide(self, state: str, questions: dict[str, Any]) -> dict[str, dict[str, Any] | None]:
            self.calls += 1
            raise JevUnavailable("service down", 503)

    down_jev = DownJev()
    down_rep = await replay_with_jev(trace, down_jev, checkpoints=[3, 7, 8])
    assert down_jev.calls == 1
    assert down_rep.jev_available is False
    assert [cp.advice for cp in down_rep.checkpoints] == [cp.advice for cp in det.checkpoints]
    assert all(cp.source == "jev_fallback" for cp in down_rep.checkpoints)

    # Case 3: low-confidence answer falls back to deterministic
    low_conf = ScriptedFakeJev(lambda _s, _n: {"advice": {"type": "choice", "choice": "stop", "confidence": 0.25}})
    low_rep = await replay_with_jev(trace, low_conf, checkpoints=[3, 7, 8])
    assert [cp.advice for cp in low_rep.checkpoints] == [cp.advice for cp in det.checkpoints]
    assert all(cp.evidence["fallback_reason"] == "unusable_answer" for cp in low_rep.checkpoints)


# ---- comparison report ----------------------------------------------------------------------------------------------


async def test_comparison_report_tracks_agreements_and_disagreements():
    trace = _load_fixture("loop_2_step")

    # Agreeing fake Jev: matches deterministic [continue, redirect, redirect] at checkpoints [3, 7, 8].
    def _agreeing(state: str, _n: int) -> dict[str, dict[str, Any]]:
        root = ET.fromstring(state.split("\n", 1)[1])
        steps = list(root.findall("./steps/step"))
        choice = "redirect" if int(steps[-1].attrib["index"]) >= 7 else "continue"
        return {"advice": {"type": "choice", "choice": choice, "confidence": 0.88}}

    agree_report = await compare_replay(trace, ScriptedFakeJev(_agreeing), checkpoints=[3, 7, 8])
    assert agree_report.agreement_count == 3
    assert agree_report.disagreement_count == 0
    assert agree_report.agreement_rate == 1.0

    # Disagreeing fake Jev: always says "continue".
    disagree_report = await compare_replay(trace, ScriptedFakeJev("continue"), checkpoints=[3, 7, 8])
    assert disagree_report.agreement_count == 1
    assert disagree_report.disagreement_count == 2
    assert disagree_report.comparisons[1].agree is False
    assert disagree_report.comparisons[1].raw_jev_advice == "continue"
    assert "disagree" in disagree_report.comparisons[1].note

    table = format_comparison_table([agree_report, disagree_report])
    assert "| synthetic_loop/loop_2_step | 7 | redirect | continue | no | continue |" in table
    assert agree_report.to_dict()["agreement_count"] == 3


async def test_compare_all_14_fixtures_offline():
    def _offline_jev(state: str, _n: int) -> dict[str, dict[str, Any]]:
        root = ET.fromstring(state.split("\n", 1)[1])
        summary = root.find("summary")
        steps = list(root.findall("./steps/step"))
        last = steps[-1].attrib
        stop_reason = summary.attrib.get("stop_reason", "") if summary is not None else ""
        if (
            last.get("status") == "cancelled"
            or last.get("cancelled") == "true"
            or (stop_reason == "steps" and last.get("status") == "wrap_up")
        ):
            choice = "stop"
        elif (
            last.get("outcome_uncertain") == "true"
            or int(last.get("records_created", "0")) > 1
            or (
                int(last.get("dropped_responses", "0")) >= 1
                and int(last.get("deduplicated_retries", "0")) == 0
                and last.get("verified") == "false"
            )
        ):
            choice = "help"
        elif last.get("pending") == "true":
            choice = "wait"
        elif (
            len(steps) >= 4
            and all(s.attrib.get("verified") == "false" for s in steps[-4:])
            and [s.attrib.get("action_id") for s in steps[-4:-2]] == [s.attrib.get("action_id") for s in steps[-2:]]
        ) or (
            len(steps) >= 3
            and all(s.attrib.get("verified") == "false" for s in steps[-3:])
            and all(s.attrib.get("action_id") == steps[-1].attrib.get("action_id") for s in steps[-3:])
        ) or (
            len(steps) >= 5
            and all(s.attrib.get("verified") == "false" for s in steps[-5:])
            and (last.get("obs_category") == "pending_status" or int(last.get("render_count", "0")) >= 4)
        ):
            choice = "redirect"
        else:
            choice = "continue"
        return {"advice": {"type": "choice", "choice": choice, "confidence": 0.90}}

    reports = []
    for name in (*SYNTHETIC_FIXTURES, *BASELINE_FIXTURES):
        trace = _load_fixture(name)
        report = await compare_replay(trace, ScriptedFakeJev(_offline_jev))
        assert report.jev.jev_calls_used <= MAX_JEV_CALLS
        reports.append(report)

    table = format_comparison_table(reports)
    assert len(reports) == 14
    assert "| synthetic_progress/long_real_progress |" in table
    assert "| invoice_pagination/looping_next |" in table
