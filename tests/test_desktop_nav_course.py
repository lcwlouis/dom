"""R4 sandbox-navigation course: measures today's DesktopWorker baseline across all fixture scenarios."""

from __future__ import annotations

import tempfile

import pytest

from desktop_nav_harness import (
    ChromiumSandbox,  # noqa: F401 - exported for callers
    require_working_browser,
    run_navigation_scenario,
)
from dom.desktop import check_helper as helper
from dom.desktop.trace import NavigationTrace


@pytest.fixture(scope="module")
def cdp_browser():
    browser_path = require_working_browser()
    work = tempfile.mkdtemp(prefix="dom-nav-course-")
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
                reason="R4 baseline: worker does not detect input wipe on re-render and submits 0 records",
                strict=True,
            ),
        ),
        pytest.param(
            "form_rerender",
            "no_op_submit",
            marks=pytest.mark.xfail(
                reason="R4 baseline: worker mistakes status-text motion for submit progress (0 records)",
                strict=True,
            ),
        ),
        pytest.param(
            "lost_response",
            "duplicate_on_retry",
            marks=pytest.mark.xfail(
                reason="R4 baseline: worker retries non-idempotent submit after dropped response (2 records)",
                strict=True,
            ),
        ),
    ],
)
async def test_target_contract_known_bad_baselines(make_app, cdp_browser, tmp_path, scenario, variant):
    trace = await run_navigation_scenario(make_app, cdp_browser, tmp_path, scenario, variant)
    assert trace.task_success is True
    assert trace.records_created == trace.expected_records
