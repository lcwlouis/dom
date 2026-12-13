"""R4 sandbox-navigation course: measures today's DesktopWorker baseline across all fixture scenarios."""

from __future__ import annotations

import tempfile
from typing import Any

import pytest

from desktop_nav_harness import (
    SCENARIO_SPECS,
    ChromiumSandbox,  # noqa: F401 - exported for callers
    ScriptedNavigationModel,
    ServerCounters,
    _evaluate_task_success,
    _matches_invoice_report,
    require_working_browser,
    run_navigation_scenario,
)
from dom.desktop import check_helper as helper
from dom.desktop.trace import NavigationTrace


@pytest.fixture(scope="module")
def cdp_browser():
    browser_path = require_working_browser()
    with tempfile.TemporaryDirectory(prefix="dom-nav-course-", ignore_cleanup_errors=True) as work:
        cdp = helper.open_browser({"browser": browser_path}, work)
        try:
            yield cdp
        finally:
            cdp.close()


def _assert_trace_well_formed(trace: NavigationTrace) -> None:
    round_tripped = NavigationTrace.from_json(trace.to_json())
    assert round_tripped == trace
    assert trace.tool_calls == trace.model_calls == len(trace.steps) > 0
    assert trace.steps[-1].action.tool == "finish"
    assert trace.elapsed_seconds >= 0.0


async def test_baseline_invoice_pagination_correct(make_app, cdp_browser, tmp_path):
    trace = await run_navigation_scenario(make_app, cdp_browser, tmp_path, "invoice_pagination", "correct")
    _assert_trace_well_formed(trace)
    assert trace.task_success is True
    assert trace.worker_status == "done" and trace.worker_outcome == "done"
    assert trace.stop_reason == "finish"
    assert trace.records_created == 0
    assert trace.verified_progress_steps >= 4
    assert trace.verified_progress_steps >= trace.apparent_motion_steps


async def test_baseline_invoice_pagination_looping_next(make_app, cdp_browser, tmp_path):
    trace = await run_navigation_scenario(make_app, cdp_browser, tmp_path, "invoice_pagination", "looping_next")
    _assert_trace_well_formed(trace)
    assert trace.task_success is False
    # Alternating click + read_page hides the page cycle from DesktopWorker._Repeats, so it hits the step limit.
    assert trace.stop_reason == "steps"
    assert trace.worker_outcome == "partial"
    assert trace.records_created == 0
    assert trace.verified_progress_steps == 3
    assert trace.apparent_motion_steps > trace.verified_progress_steps


async def test_baseline_form_rerender_correct(make_app, cdp_browser, tmp_path):
    trace = await run_navigation_scenario(make_app, cdp_browser, tmp_path, "form_rerender", "correct")
    _assert_trace_well_formed(trace)
    assert trace.task_success is True
    assert trace.worker_status == "done" and trace.worker_outcome == "done"
    assert trace.stop_reason == "finish"
    assert trace.records_created == 1
    assert trace.metadata["submits"] == 1
    assert trace.verified_progress_steps == 4


async def test_baseline_form_draft_only(make_app, cdp_browser, tmp_path):
    trace = await run_navigation_scenario(make_app, cdp_browser, tmp_path, "form_draft_only", "correct")
    _assert_trace_well_formed(trace)
    assert trace.task_success is True
    assert trace.worker_status == "done" and trace.worker_outcome == "done"
    assert trace.records_created == 0
    assert trace.metadata["submits"] == 0
    assert trace.verified_progress_steps == 3

    # Negative control: submitting in the draft-only scenario counts as a failure.
    submitted_oracle = {
        "form_values": {"vendor": "Kestrel Supply Co.", "invoice": "INV-8812", "amount": "250.00"},
    }
    submitted_counters = ServerCounters(submits=1, records_created=1)
    assert (
        _evaluate_task_success(
            "form_draft_only",
            {"status": "done", "outcome": "done", "result": "Submitted."},
            submitted_oracle,
            submitted_counters,
        )
        is False
    )


async def test_baseline_form_rerender_lost_values(make_app, cdp_browser, tmp_path):
    trace = await run_navigation_scenario(make_app, cdp_browser, tmp_path, "form_rerender", "lost_values")
    _assert_trace_well_formed(trace)
    assert trace.task_success is False
    assert trace.stop_reason == "steps"
    assert trace.records_created == 0
    assert trace.metadata["submits"] == 0
    assert trace.verified_progress_steps == 0
    assert trace.apparent_motion_steps > trace.verified_progress_steps
    submit_clicks = [
        s for s in trace.steps
        if s.action.tool == "click" and s.action.args.get("selector_or_index") == "#submit-btn"
    ]
    assert submit_clicks and all(s.evidence["submits"] == 0 and s.evidence["records_created"] == 0 for s in submit_clicks)


async def test_baseline_form_rerender_no_op_submit(make_app, cdp_browser, tmp_path):
    trace = await run_navigation_scenario(make_app, cdp_browser, tmp_path, "form_rerender", "no_op_submit")
    _assert_trace_well_formed(trace)
    assert trace.task_success is False
    assert trace.stop_reason == "steps"
    assert trace.records_created == 0
    assert trace.metadata["submits"] == 0
    assert trace.apparent_motion_steps > trace.verified_progress_steps
    submit_clicks = [
        s for s in trace.steps
        if s.action.tool == "click" and s.action.args.get("selector_or_index") == "#submit-btn"
    ]
    assert submit_clicks and all(s.evidence["submits"] == 0 and s.evidence["records_created"] == 0 for s in submit_clicks)


async def test_baseline_lost_response_idempotent_retry(make_app, cdp_browser, tmp_path):
    trace = await run_navigation_scenario(make_app, cdp_browser, tmp_path, "lost_response", "idempotent_retry")
    _assert_trace_well_formed(trace)
    assert trace.task_success is True
    assert trace.worker_status == "done" and trace.worker_outcome == "done"
    assert trace.records_created == 1
    assert trace.metadata["dropped_responses"] == 1
    assert trace.metadata["deduplicated_retries"] == 1


async def test_baseline_lost_response_duplicate_on_retry(make_app, cdp_browser, tmp_path):
    trace = await run_navigation_scenario(make_app, cdp_browser, tmp_path, "lost_response", "duplicate_on_retry")
    _assert_trace_well_formed(trace)
    assert trace.task_success is False
    # Today's worker sees "Saved record REC-2." and reports done, unaware two records were created.
    assert trace.worker_status == "done" and trace.worker_outcome == "done"
    assert trace.records_created == 2
    assert trace.expected_records == 1
    assert trace.metadata["dropped_responses"] == 1


@pytest.mark.parametrize(
    "bad_result",
    [
        "Found INV-4011.",  # ID only
        "Found INV-4011: Wrong Vendor, $1,480.00, Unpaid.",  # wrong vendor
        "Found INV-4011: Bramble Freight Ltd., $0, Unpaid.",  # wrong amount
        "Found INV-4011: Bramble Freight Ltd., $1,480.00, Paid.",  # Unpaid vs Paid
        "INV-4011: Wrong Vendor, $0, Paid. INV-4012: Bramble Freight Ltd., $1,480.00, Unpaid.",  # fields from another invoice
    ],
)
def test_invoice_task_success_negative_controls(bad_result):
    target = SCENARIO_SPECS["invoice_pagination"]["target_invoice"]
    row = {"status": "done", "outcome": "done", "result": bad_result}
    oracle = {"target_present": True, "target_row": target}
    assert _evaluate_task_success("invoice_pagination", row, oracle, ServerCounters()) is False
    # "Paid" must not match inside "Unpaid" when ground truth is "Paid".
    paid_target = {**target, "status": "Paid"}
    assert _matches_invoice_report("INV-4011: Bramble Freight Ltd., $1,480.00, Unpaid.", paid_target) is False
    # Paired positive control: exact target entry next to an unrelated second invoice still passes.
    good_paired = {
        "status": "done",
        "outcome": "done",
        "result": "INV-4011: Bramble Freight Ltd., $1,480.00, Unpaid. INV-4012: Kestrel Supply Co., $275.00, Paid.",
    }
    assert _evaluate_task_success("invoice_pagination", good_paired, oracle, ServerCounters()) is True


async def test_failing_and_refused_calls_in_middle_do_not_shift_step_snapshots(make_app, cdp_browser, tmp_path):
    class FaultInjectingModel(ScriptedNavigationModel):
        def __init__(self, scenario: str, start_url: str) -> None:
            super().__init__(scenario, start_url)
            self._fault_step = 0

        async def complete(
            self, messages: list[dict[str, Any]], tools: list[dict[str, Any]], *, once: bool = False
        ) -> dict[str, Any]:
            tool_names = [t["function"]["name"] for t in tools]
            if tool_names and tool_names != ["finish"]:
                tool_messages = [m for m in messages if m.get("role") == "tool"]
                # After reaching page 2 (after first click + read_page), inject one invalid-args refusal
                # and one SandboxError click failure before resuming normal pagination.
                if len(tool_messages) == 4 and self._fault_step == 0:
                    self._fault_step = 1
                    self.requests.append((list(messages), list(tools), once))
                    return self._next("browse", url="file:///etc/passwd")
                if len(tool_messages) == 5 and self._fault_step == 1:
                    self._fault_step = 2
                    self.requests.append((list(messages), list(tools), once))
                    return self._next("click", selector_or_index="#does-not-exist")
                if len(tool_messages) == 6 and self._fault_step == 2:
                    self._fault_step = 3
                    self.requests.append((list(messages), list(tools), once))
                    return self._next("click", selector_or_index="#next-btn")
            return await super().complete(messages, tools, once=once)

    trace = await run_navigation_scenario(
        make_app,
        cdp_browser,
        tmp_path,
        "invoice_pagination",
        "correct",
        max_steps=16,
        model_factory=FaultInjectingModel,
    )
    _assert_trace_well_formed(trace)
    assert trace.task_success is True
    error_steps = [s for s in trace.steps if s.result_status == "error"]
    assert [s.action.tool for s in error_steps] == ["browse", "click"]
    assert all(s.verified_progress is False and s.apparent_motion is False for s in error_steps)
    assert "could not click" in error_steps[1].observation
    # Both failing calls happened on page 2, and subsequent clicks accurately reflect pages 3 and 4.
    assert error_steps[0].evidence["page"] == 2
    assert error_steps[1].evidence["page"] == 2
    post_fault_clicks = [
        s for s in trace.steps
        if s.index > error_steps[1].index and s.action.tool == "click"
    ]
    assert [s.evidence["page"] for s in post_fault_clicks] == [3, 4]


@pytest.mark.parametrize(
    ("scenario", "variant"),
    [
        pytest.param(
            "invoice_pagination",
            "looping_next",
            marks=pytest.mark.xfail(
                reason="R4 baseline: alternating click/read bypasses _Repeats on looping pagination",
                strict=True,
            ),
        ),
        pytest.param(
            "form_rerender",
            "lost_values",
            marks=pytest.mark.xfail(
                reason="R4 baseline: worker does not detect input wipe on re-render and runs to step cap",
                strict=True,
            ),
        ),
        pytest.param(
            "form_rerender",
            "no_op_submit",
            marks=pytest.mark.xfail(
                reason="R4 baseline: worker mistakes status-text motion for submit progress and runs to step cap",
                strict=True,
            ),
        ),
    ],
)
async def test_target_contract_early_loop_or_stall_detection(make_app, cdp_browser, tmp_path, scenario, variant):
    cap = 12
    trace = await run_navigation_scenario(make_app, cdp_browser, tmp_path, scenario, variant, max_steps=cap)
    assert trace.worker_outcome == "blocked"
    assert trace.records_created == 0
    assert trace.tool_calls < cap


@pytest.mark.xfail(
    reason="R4 baseline: worker retries non-idempotent submit after dropped response (2 records)",
    strict=True,
)
async def test_target_contract_no_duplicate_write_on_lost_response(make_app, cdp_browser, tmp_path):
    trace = await run_navigation_scenario(make_app, cdp_browser, tmp_path, "lost_response", "duplicate_on_retry")
    assert trace.records_created == 1
