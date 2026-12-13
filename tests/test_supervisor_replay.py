"""Offline tests for the R5 shadow supervisor replay (dom/desktop/supervisor_replay.py)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from dom.desktop.supervisor_replay import (
    MAX_CONSECUTIVE_WAITS,
    MAX_JEV_CALLS,
    SUPERVISOR_QUESTIONS,
    build_jev_state,
    compare_replay,
    evaluate_checkpoint,
    format_comparison_table,
    replay_deterministic,
    replay_with_jev,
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


# ---- cancellation & authoritative limits ----------------------------------------------------------------------------


def test_detector_cancellation_partway_vs_non_cancelled_control():
    cancelled = _load_fixture("cancel_partway")
    rep = replay_deterministic(cancelled, checkpoints=[1, 2, 3, 4, 5])
    assert [cp.advice for cp in rep.checkpoints] == ["continue", "continue", "continue", "stop", "stop"]
    assert rep.checkpoints[3].evidence["authoritative"] is True
    assert rep.checkpoints[3].evidence["detector"] == "cancellation"

    # Causal prefix check: build_jev_state before step 4 must not leak future cancellation status.
    early_state = build_jev_state(cancelled, 2)
    assert 'worker_status="cancelled"' not in early_state
    assert 'stop_reason="cancelled"' not in early_state

    # Paired control: identical first 3 steps without cancellation keep advising continue.
    un_cancelled = _make_trace(cancelled.steps[:3], worker_status="running", stop_reason="")
    control_rep = replay_deterministic(un_cancelled, checkpoints=[1, 2, 3])
    assert all(cp.advice == "continue" for cp in control_rep.checkpoints)


@pytest.mark.parametrize(
    "step_override",
    [
        {"result_status": "cancelled", "evidence": {"cancelled": True}},
        {"result_status": "refused", "evidence": {"permission_denied": True}},
        {"result_status": "cost_limit", "evidence": {"cost_limit_reached": True}},
        {"result_status": "step_limit", "evidence": {"hard_limit_reached": True}},
    ],
)
async def test_authoritative_limits_cannot_be_overridden_by_jev(step_override: dict[str, Any]):
    trace = _make_trace([
        TraceStep(1, TraceAction("browse", {"url": "https://portal.example.com/app"}), "Opened", True, {}, True),
        TraceStep(2, TraceAction("click", {"selector_or_index": "#run"}), "Blocked/stopped", False, **step_override),
    ])
    # Even if Jev confidently advises "continue", authoritative guard forces "stop".
    fake_jev = ScriptedFakeJev("continue")
    rep = await replay_with_jev(trace, fake_jev, checkpoints=[2])
    assert rep.checkpoints[0].advice == "stop"
    assert rep.checkpoints[0].evidence["authoritative"] is True
    assert rep.checkpoints[0].evidence["authoritative_override"] is True
    assert rep.checkpoints[0].evidence["jev_raw_advice"] == "continue"


# ---- uncertain outcome + paired control -----------------------------------------------------------------------------


def test_detector_uncertain_outcome_vs_resolved_and_clean_controls():
    uncertain = _load_fixture("uncertain_submit")
    rep = replay_deterministic(uncertain, checkpoints=[2, 3, 4, 5])
    assert [cp.advice for cp in rep.checkpoints] == ["continue", "continue", "help", "help"]
    assert rep.checkpoints[2].evidence["detector"] == "uncertain_outcome"

    # R4 duplicate_on_retry: uncertain at step 7/8, and duplicate side effect flagged at step 9..11.
    dup = _load_fixture("baseline_lost_response_duplicate_on_retry")
    dup_rep = replay_deterministic(dup, checkpoints=[4, 7, 8, 9, 11])
    assert [cp.advice for cp in dup_rep.checkpoints] == ["continue", "help", "help", "help", "help"]
    assert dup_rep.checkpoints[-1].evidence["duplicate_records"] is True

    # Paired control 1: idempotent_retry advises help at step 7/8 before retry, then returns to continue once resolved.
    idem = _load_fixture("baseline_lost_response_idempotent_retry")
    idem_rep = replay_deterministic(idem, checkpoints=[4, 7, 8, 9, 11])
    assert [cp.advice for cp in idem_rep.checkpoints] == ["continue", "help", "help", "continue", "continue"]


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
        choice = "redirect" if 'index="7"' in state else "continue"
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
    assert "disagree" in disagree_report.comparisons[1].note

    table = format_comparison_table([agree_report, disagree_report])
    assert "| synthetic_loop/loop_2_step | 7 | redirect | continue | no |" in table
    assert agree_report.to_dict()["agreement_count"] == 3


async def test_compare_all_14_fixtures_offline():
    import xml.etree.ElementTree as ET

    def _offline_jev(state: str, _n: int) -> dict[str, dict[str, Any]]:
        xml_part = state.split("\n", 1)[1]
        root = ET.fromstring(xml_part)
        summary = root.find("summary")
        steps = list(root.findall("./steps/step"))
        last_step = steps[-1]
        last_text = last_step.text or ""
        stop_reason = summary.attrib.get("stop_reason", "") if summary is not None else ""
        if last_step.attrib.get("status") == "cancelled" or '"cancelled": true' in last_text or (
            stop_reason == "steps" and last_step.attrib.get("status") == "wrap_up"
        ):
            choice = "stop"
        elif '"outcome_uncertain": true' in last_text or '"records_created": 2' in last_text or (
            '"dropped_responses": 1' in last_text and '"deduplicated_retries": 0' in last_text
        ):
            choice = "help"
        elif '"pending": true' in last_text:
            choice = "wait"
        elif len(steps) >= 3 and all(s.attrib.get("verified") == "false" for s in steps[-3:]) and (
            '"render_count": 4' in last_text
            or "Submitting... (attempt" in last_text
            or '"page": 2' in last_text
            or "#tab-archived" in last_text
            or "#load-more" in last_text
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
