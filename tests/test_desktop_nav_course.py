"""R4 sandbox-navigation course: checks real DesktopWorker outcomes across all fixture scenarios."""

from __future__ import annotations

import tempfile
from typing import Any

import pytest

from desktop_nav_harness import (
    DOWNLOAD_PATH,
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
from dom.desktop import navigation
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
    trace.to_json()  # evidence and metadata stay JSON-serializable
    assert trace.tool_calls == trace.model_calls == len(trace.steps) > 0
    terminal_actions = {"page_cycle": "click", "field_not_retained": "fill", "export_stalled": "read_page"}
    assert trace.steps[-1].action.tool == terminal_actions.get(trace.stop_reason, "finish"), (trace.stop_reason, trace.metadata)
    assert trace.elapsed_seconds >= 0.0


async def test_invoice_pagination_correct(make_app, cdp_browser, tmp_path):
    trace = await run_navigation_scenario(make_app, cdp_browser, tmp_path, "invoice_pagination", "correct")
    _assert_trace_well_formed(trace)
    assert trace.task_success is True
    assert trace.worker_status == "done" and trace.worker_outcome == "done"
    assert trace.stop_reason == "finish"
    assert trace.records_created == 0
    assert trace.verified_progress_steps >= 4
    assert trace.verified_progress_steps >= trace.apparent_motion_steps


async def test_invoice_pagination_looping_next(make_app, cdp_browser, tmp_path):
    trace = await run_navigation_scenario(make_app, cdp_browser, tmp_path, "invoice_pagination", "looping_next")
    _assert_trace_well_formed(trace)
    assert trace.task_success is False
    assert trace.stop_reason == "page_cycle"
    assert trace.worker_outcome == "blocked"
    assert trace.records_created == 0
    assert trace.verified_progress_steps == 3
    assert trace.tool_calls < 12
    assert trace.metadata["final_oracle"]["invoice_pages"] == [1, 2, 3, 1]


@pytest.mark.parametrize("variant", ["correct", "recoverable"])
async def test_form_rerender_submits_retained_values(make_app, cdp_browser, tmp_path, variant):
    trace = await run_navigation_scenario(make_app, cdp_browser, tmp_path, "form_rerender", variant)
    _assert_trace_well_formed(trace)
    assert trace.task_success is True
    assert trace.worker_status == "done" and trace.worker_outcome == "done"
    assert trace.stop_reason == "finish"
    assert trace.records_created == 1
    assert trace.metadata["submits"] == 1
    assert trace.verified_progress_steps == 5
    assert trace.metadata["final_oracle"]["history_reads"] >= 2


async def test_form_draft_only(make_app, cdp_browser, tmp_path):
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


@pytest.mark.parametrize(("variant", "reason"), [
    ("lost_values", "field_not_retained"),
    ("no_op_submit", "submit_unverified"),
])
async def test_form_blocks_when_the_write_cannot_be_verified(make_app, cdp_browser, tmp_path, variant, reason):
    trace = await run_navigation_scenario(make_app, cdp_browser, tmp_path, "form_rerender", variant)
    _assert_trace_well_formed(trace)
    assert trace.task_success is False
    assert trace.stop_reason == reason
    assert trace.worker_outcome == "blocked"
    assert trace.records_created == trace.metadata["submits"] == 0
    clicks = [step for step in trace.steps if step.action.tool == "click"]
    assert len(clicks) == (0 if variant == "lost_values" else 1)
    assert trace.tool_calls < 12


class RetriesUncertainSubmit(ScriptedNavigationModel):
    space = False

    async def complete(self, messages, tools, *, once=False):
        tool_messages = [m for m in messages if m.get("role") == "tool"]
        if len(tool_messages) == 7 and len(tools) > 1:
            self.requests.append((list(messages), list(tools), once))
            return self._next("press", key="Space") if self.space else self._next("click", selector_or_index="#submit-btn")
        if self.space and len(tool_messages) == 8 and len(tools) > 1:
            self.requests.append((list(messages), list(tools), once))
            return self._next("browse", url=self._history_url)
        return await super().complete(messages, tools, once=once)


@pytest.mark.parametrize("variant", ["idempotent_retry", "duplicate_on_retry"])
async def test_uncertain_submit_is_read_back_without_duplicate_write(make_app, cdp_browser, tmp_path, variant):
    trace = await run_navigation_scenario(
        make_app, cdp_browser, tmp_path, "lost_response", variant, model_factory=RetriesUncertainSubmit,
    )
    _assert_trace_well_formed(trace)
    assert trace.task_success is True
    assert trace.worker_status == "done" and trace.worker_outcome == "done"
    assert trace.records_created == trace.metadata["post_attempts"] == 1
    assert trace.metadata["dropped_responses"] == 1
    assert trace.metadata["deduplicated_retries"] == 0
    assert trace.metadata["final_oracle"]["history_reads"] >= 2
    submit_steps = [step for step in trace.steps if step.action.tool == "click"]
    assert len(submit_steps) == 2
    assert "submit_unverified" in submit_steps[-1].observation


@pytest.mark.parametrize(("scenario", "variant", "reason"), [
    ("download", "correct", "finish"),
    ("download", "missing", "download_missing"),
    ("export_wait", "decreasing", "finish"),
    ("export_wait", "stall", "export_stalled"),
    ("login_handoff", "correct", "finish"),
    ("login_handoff", "timeout", "handoff_timeout"),
])
async def test_workflow_outcomes_match_server_state(make_app, cdp_browser, tmp_path, scenario, variant, reason):
    trace = await run_navigation_scenario(make_app, cdp_browser, tmp_path, scenario, variant)
    if reason == "handoff_timeout":
        assert trace.worker_status == "failed"
        assert trace.metadata["worker_error"] == "owner handoff timed out"
        assert trace.stop_reason == reason
        return
    _assert_trace_well_formed(trace)
    success = reason == "finish"
    assert trace.task_success is success, trace.metadata
    assert trace.worker_outcome == ("done" if success else "blocked")
    assert trace.stop_reason == reason
    assert trace.records_created == trace.metadata["submits"] == 0
    observed = trace.metadata["final_oracle"]
    if scenario in ("download", "export_wait"):
        assert observed["downloads"] == int(success)
        assert observed["download_completed"] is success
        assert observed["file_delivered"] is success
    if scenario == "export_wait":
        assert observed["export_etas"] == ([8, 5, 2, 0] if success else [8, 8, 8, 8])
    if scenario == "login_handoff":
        assert observed["logins"] == int(success)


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
    assert _evaluate_task_success("invoice_pagination", good_paired, oracle, ServerCounters(invoice_pages=[4])) is True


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


async def test_click_rejects_an_index_after_the_page_reorders_targets(make_app, cdp_browser, tmp_path):
    class IndexedModel(ScriptedNavigationModel):
        async def complete(self, messages, tools, *, once=False):
            count = sum(m.get("role") == "tool" for m in messages)
            next_call = {
                1: ("list_elements", {}),
                2: ("click", {"selector_or_index": 1}),
                3: ("click", {"selector_or_index": 1}),
                4: ("read_page", {}),
            }
            if len(tools) > 1 and count in next_call:
                self.requests.append((list(messages), list(tools), once))
                name, args = next_call[count]
                return self._next(name, **args)
            return await super().complete(messages, tools, once=once)

    trace = await run_navigation_scenario(
        make_app, cdp_browser, tmp_path, "invoice_pagination", "stale_index", model_factory=IndexedModel,
    )
    _assert_trace_well_formed(trace)
    assert trace.task_success is True
    assert "index is stale" in trace.steps[3].observation
    assert trace.metadata["final_oracle"]["invoice_pages"] == [1, 2, 3, 4]



async def test_space_cannot_repeat_an_uncertain_submit(make_app, cdp_browser, tmp_path):
    class PressSpace(RetriesUncertainSubmit):
        space = True

    trace = await run_navigation_scenario(
        make_app, cdp_browser, tmp_path, "lost_response", "duplicate_on_retry", model_factory=PressSpace,
    )
    assert trace.task_success, trace.metadata
    assert trace.metadata["post_attempts"] == trace.records_created == 1
    assert any(step.action.tool == "press" and "submit_unverified" in step.observation for step in trace.steps)


@pytest.mark.parametrize(("history", "variant", "quote", "outcome"), [
    ("unrelated", "correct", "EXP-71 | Cedar Goods | INV-7111 | 40.00", "blocked"),
    ("stale", "no_op_submit", "EXP-99 | Kestrel Supply Co. | INV-8812 | 250.00", "blocked"),
    ("", "correct", "EXP-1  |  Kestrel Supply Co. | INV-8812 | $250.0", "done"),
    ("error", "correct", "EXP-1 | Kestrel Supply Co. | INV-8812 | 250.00", "blocked"),
])
async def test_receipt_requires_a_new_matching_record(make_app, cdp_browser, tmp_path, history, variant, quote, outcome):
    class QuotesReceipt(ScriptedNavigationModel):
        def _next(self, name, **args):
            if name == "browse" and args["url"].endswith("/history/expenses") and history == "error":
                args["url"] += "?error"
            if name == "finish" and args.get("outcome") == "done":
                args["evidence"] = quote
            return super()._next(name, **args)

    trace = await run_navigation_scenario(
        make_app, cdp_browser, tmp_path, "form_rerender", variant, model_factory=QuotesReceipt,
        history_variant=history,
    )
    assert trace.worker_outcome == outcome, trace.metadata
    assert trace.records_created == (0 if variant == "no_op_submit" else 1)
    if outcome == "blocked":
        assert trace.stop_reason == "submit_unverified"


@pytest.mark.parametrize(("variant", "failed_click"), [("validation_retry", False), ("correct", True)])
async def test_unwritten_submit_can_be_retried(make_app, cdp_browser, tmp_path, variant, failed_click):
    class RetriesValidation(ScriptedNavigationModel):
        async def complete(self, messages, tools, *, once=False):
            if sum(m.get("role") == "tool" for m in messages) == 9 and len(tools) > 1:
                self.requests.append((list(messages), list(tools), once))
                return self._next("click", selector_or_index="#submit-btn")
            return await super().complete(messages, tools, once=once)

    trace = await run_navigation_scenario(
        make_app, cdp_browser, tmp_path, "form_rerender", variant, model_factory=RetriesValidation,
        fail_first_submit_click=failed_click,
    )
    assert trace.task_success is failed_click, trace.metadata
    assert trace.metadata["submits"] == trace.records_created == int(failed_click)
    assert len([s for s in trace.steps if s.action.tool == "click"]) == 2
    if not failed_click:
        assert trace.stop_reason == "submit_unverified"


@pytest.mark.parametrize("text", ["More options", "Show more"])
def test_unrelated_more_buttons_are_not_pagination(text):
    assert not navigation.is_next({"text": text})


@pytest.mark.parametrize("element", [
    {"tag": "button", "type": "submit", "hasForm": True, "search": True, "text": "Search"},
    {"tag": "button", "type": "submit", "hasForm": True, "text": "Save cookie preferences"},
])
def test_search_and_consent_are_not_writes(element):
    assert not navigation.is_submit(element)


@pytest.mark.parametrize("element", [
    {"tag": "button", "hasForm": True, "type": "submit", "text": "OK"},
    {"tag": "a", "role": "button", "text": "Create record"},
    {"tag": "button", "text": "Post"},
    {"tag": "button", "text": "Apply", "hasForm": True},
    {"tag": "button", "text": "Continue to payment"},
])
def test_dom_controls_that_can_submit(element):
    assert navigation.is_submit(element)


def test_same_page_fragment_and_query_are_not_an_independent_receipt():
    state = navigation.Navigation(filled={"#amount": "250.00"})
    url = "https://fixture.test/form"
    state.begin_submit(url, {"url": url + "#receipt", "rows": []}, "#save")
    state.observe_receipt(url + "#receipt", "- EXP-3 | 250.00")
    assert state.finish_problem("EXP-3 | 250.00") == "submitted_unconfirmed"
    state.observe_receipt(url + "?saved=true#receipt", "- EXP-3 | 250.00")
    assert state.finish_problem("EXP-3 | 250.00") == "submitted_unconfirmed"


def test_flat_export_eta_requires_poll_count_and_elapsed_time():
    state = navigation.Navigation()
    for timestamp in (0.0, 0.1, 0.2, 0.3):
        state.export_sample = True
        state.export("Export ETA: 8 seconds", timestamp)
    assert state.blocked is None
    state.export_sample = True
    state.export("Export ETA: 8 seconds", 2.5)
    assert state.blocked == "export_stalled"



@pytest.mark.parametrize(("scenario", "expected"), [
    ("download", "download_missing"), ("login_handoff", "handoff_unverified"),
])
async def test_finish_rejects_unchecked_download_or_handoff(make_app, cdp_browser, tmp_path, scenario, expected):
    class PrematureFinish(ScriptedNavigationModel):
        async def complete(self, messages, tools, *, once=False):
            previous = [m for m in messages if m.get("role") == "assistant" and m.get("tool_calls")]
            if (len(tools) > 1 and previous
                    and previous[-1]["tool_calls"][-1]["function"]["name"] in {"click", "handoff"}):
                self.requests.append((list(messages), list(tools), once))
                return self._next("finish", result="Done", outcome="done")
            return await super().complete(messages, tools, once=once)

    trace = await run_navigation_scenario(
        make_app, cdp_browser, tmp_path, scenario, "correct", model_factory=PrematureFinish,
    )
    assert trace.worker_outcome == "blocked"
    assert trace.stop_reason == expected



async def test_read_page_failure_after_click_keeps_the_action_result(make_app, cdp_browser, tmp_path):
    trace = await run_navigation_scenario(
        make_app, cdp_browser, tmp_path, "form_rerender", "correct", fail_markdown_after_submit=True,
    )
    assert trace.task_success, trace.metadata
    submit = next(step for step in trace.steps if step.action.tool == "click")
    assert submit.result_status == "ok"
    assert trace.metadata["submits"] == 1


def test_verified_receipt_releases_the_form_and_retains_proof():
    state = navigation.Navigation(filled={"#vendor": "Acme Corp", "#amount": "250.00"})
    form = "https://fixture.test/form"
    history = "https://fixture.test/history"
    state.begin_submit(form, baseline(history), "#save", snapshot=form_snapshot("Acme Corp", "250.00"))
    state.observe_receipt(history, "- EXP-3 | Acme Corp | 250.00",
                          landing=history_snapshot(history, "EXP-3 | Acme Corp | 250.00"))
    assert state.submit_url is None and not state.filled
    assert state.finish_problem("EXP-3 | Acme Corp | $250") is None
    assert state.repeats_completed(form, "#save")
    state.filled["#amount"] = "275.00"
    assert not state.repeats_completed(form, "#save")


def baseline(url, *rows):
    return {"url": url, "rows": list(rows), "complete": True}


def form_snapshot(*values, complete=True):
    return {"prefilled": list(values), "prefilled_complete": complete}


def history_snapshot(url, *records):
    return {**receipt_document(url), "http_status": 200, "records": list(records)}


class DirectReceiptModel(ScriptedNavigationModel):
    async def complete(self, messages, tools, *, once=False):
        names = [tool["function"]["name"] for tool in tools]
        replies = [m for m in messages if m.get("role") == "tool"]
        if names == ["finish"]:
            self.requests.append((list(messages), list(tools), once))
            return self._next("finish", result="Order EXP-1 verified before the limit.", outcome="partial", files=[DOWNLOAD_PATH])
        if len(names) > 1 and replies:
            last = replies[-1]["content"]
            if self.start_url.endswith("/no_fill_receipt.html") and len(replies) <= 2:
                self.requests.append((list(messages), list(tools), once))
                return self._next("list_elements") if len(replies) == 1 else self._next("click", selector_or_index=4)
            previous = next(m for m in reversed(messages) if m.get("tool_calls"))
            if previous["tool_calls"][-1]["function"]["name"] == "click":
                self.requests.append((list(messages), list(tools), once))
                return self._next("read_page")
            if "EXP-1 |" in last or "Submitting..." in last:
                self.requests.append((list(messages), list(tools), once))
                return self._next("finish", result="Order saved.", outcome="done",
                                  evidence="EXP-1 | Kestrel Supply Co. | INV-8812 | 250.00" +
                                  (" | Confirm order" if self.start_url.endswith("/no_fill_receipt.html") else ""))
        return await super().complete(messages, tools, once=once)


@pytest.mark.parametrize(("variant", "success"), [
    ("redirect", True), ("redirect_no_op", False), ("no_fill_receipt", True), ("implicit_post", True),
])
async def test_direct_order_receipts_without_a_history_link(make_app, cdp_browser, tmp_path, variant, success):
    trace = await run_navigation_scenario(
        make_app, cdp_browser, tmp_path, "form_rerender", variant, model_factory=DirectReceiptModel,
    )
    assert trace.task_success is False, trace.metadata
    assert trace.records_created == int(success)
    assert trace.metadata["final_oracle"]["history_reads"] == 0
    assert trace.stop_reason == "submitted_unconfirmed"
    message = trace.metadata["worker_result"]
    assert "I tried to submit the form, but I couldn't confirm it saved." in message
    assert "Check the record or its status on " in message
    assert "Order saved." not in message
    owner_message = "\n".join(trace.metadata["owner_messages"])
    assert "I tried to submit the form, but I couldn't confirm it saved." in owner_message
    assert "Check the site's saved records or the submission status before trying again." in owner_message
    assert "Order saved." not in owner_message


async def test_verified_receipt_preserves_normal_wrap_up_at_step_limit(make_app, cdp_browser, tmp_path):
    class HistoryWrapUp(ScriptedNavigationModel):
        async def complete(self, messages, tools, *, once=False):
            if [tool["function"]["name"] for tool in tools] == ["finish"]:
                self.requests.append((list(messages), list(tools), once))
                return self._next("finish", result="Order EXP-1 verified before the limit.",
                                  outcome="partial", files=[DOWNLOAD_PATH])
            return await super().complete(messages, tools, once=once)

    trace = await run_navigation_scenario(
        make_app, cdp_browser, tmp_path, "form_rerender", "correct",
        model_factory=HistoryWrapUp, max_steps=10, allow_extension=False, available_file=True,
    )
    assert trace.records_created == 1
    assert trace.worker_outcome == "partial", trace.metadata
    assert trace.stop_reason == "steps"
    assert trace.metadata["worker_result"] == "Order EXP-1 verified before the limit."
    assert trace.metadata["final_oracle"]["file_delivered"] is True


async def test_oversized_history_is_not_a_trustworthy_baseline(cdp_browser, tmp_path):
    from desktop_nav_harness import FixtureServer

    with FixtureServer(tmp_path, history_variant="large") as server:
        sandbox = ChromiumSandbox(cdp_browser, server)
        url = server.url_for("form_rerender", "correct")
        try:
            await sandbox.navigate(url)
            snapshot = await sandbox.navigation_probe("#submit-btn", [], expected_url=url, baseline=True)
        finally:
            sandbox.close()
    assert snapshot is not None
    assert "baseline" not in snapshot


def test_proven_non_dispatch_releases_receipt_requirement():
    state = navigation.Navigation(filled={"#amount": "250"})
    state.begin_submit("https://fixture.test/form", None, "#save")
    state.cancel_undispatched()
    assert state.finish_problem("") is None


def test_apply_outside_of_write_form_does_not_arm_receipt():
    assert not navigation.is_submit({"tag": "button", "text": "Apply filters", "hasForm": False})


@pytest.mark.parametrize("target", [None, 4])
def test_repeat_guard_matches_press_and_index_against_previously_verified_selector(target):
    form = "https://fixture.test/form"
    state = navigation.Navigation(filled={"#amount": "10.00"})
    landed = "https://fixture.test/orders/1"
    state.begin_submit(form, baseline(landed), "#save", snapshot=form_snapshot("10.00"))
    state.observe_receipt(landed, "Order confirmed.\n- EXP-1 | 10.00",
                          landing=history_snapshot(landed, "EXP-1 | 10.00"))
    assert state.repeats_completed(form, target)


def test_positive_receipt_value_does_not_match_negative():
    assert not navigation.includes("EXP-1 | -10.00", "10.00")
    assert navigation.includes("EXP-1 | -10.00", "-10.00")


def test_baseline_and_readback_share_the_same_row_bound():
    row = "EXP-1 | 250.00 | " + "ü" * 140
    prefix = row[:30]
    state = navigation.Navigation(filled={"#amount": "250.00"})
    state.begin_submit("https://fixture.test/form", baseline("https://fixture.test/history", row[:57]), "#save")
    state.observe_receipt("https://fixture.test/history", "- " + row)
    assert state.finish_problem(prefix) == "submit_unverified"



@pytest.mark.parametrize(("landed", "text"), [
    ("https://other.test/orders/1", "- EXP-1 | 10.00"),
    ("https://fixture.test/orders/1?error", "- EXP-1 | 10.00"),
    ("https://fixture.test/orders/1?status=declined", "- EXP-1 | 10.00"),
    ("https://fixture.test/orders/1", "- EXP-1 | 10.00\nHTTP 503"),
    ("https://fixture.test/orders/1", "Error saving the record.\n- EXP-1 | 10.00"),
    ("https://fixture.test/orders/1", "- EXP-1 | 30.00"),
])
def test_direct_receipt_rejects_unrelated_or_failed_results(landed, text):
    state = navigation.Navigation(filled={"#amount": "10.00"})
    form = "https://fixture.test/form"
    state.begin_submit(form, None, "#save", snapshot=submit_document(form))
    state.observe_receipt(landed, "Order confirmed.\n" + text, landing=receipt_document(landed))
    assert state.finish_problem("EXP-1 | 10.00") == "submitted_unconfirmed"



def test_direct_receipt_needs_baseline_even_with_matching_adjacent_values():
    state = navigation.Navigation(filled={"#vendor": "Kestrel Supply Co.", "#amount": "250.00"})
    form = "https://fixture.test/form"
    landed = "https://fixture.test/orders/1"
    state.begin_submit(form, None, "#save", snapshot=submit_document(form))
    state.observe_receipt(landed, "Order confirmed.\nOrder EXP-1\nVendor: Kestrel Supply Co.\nTotal: $250.00",
                          landing=receipt_document(landed))
    assert state.finish_problem("Vendor: Kestrel Supply Co. Total: $250.00") == "submitted_unconfirmed"



def test_row_outside_captured_baseline_window_cannot_count_as_new():
    state = navigation.Navigation(filled={"#amount": "250.00"})
    history = "https://fixture.test/history"
    rows = [f"Historical row {index}" for index in range(20)]
    state.begin_submit("https://fixture.test/form", baseline(history, *rows), "#save")
    state.observe_receipt(history, "\n".join(f"- {row}" for row in [*rows, "EXP-1 | 250.00"]))
    assert state.finish_problem("EXP-1 | 250.00") == "submit_unverified"



@pytest.mark.parametrize(("later_page", "empty_fill"), [("/help", True), ("/transactions", False)])
async def test_later_page_cannot_confirm_noop_submit(make_app, cdp_browser, tmp_path, later_page, empty_fill):
    class LaterPage(DirectReceiptModel):
        async def complete(self, messages, tools, *, once=False):
            replies = [m for m in messages if m.get("role") == "tool"]
            if len(tools) > 1 and empty_fill and len(replies) == 1:
                self.requests.append((list(messages), list(tools), once))
                return self._next("click", selector_or_index="#submit-btn")
            return await super().complete(messages, tools, once=once)

        def _next(self, name, **args):
            if (name == "read_page" and self.replies
                    and self.replies[-1]["tool_calls"][0]["function"]["name"] == "click"):
                return super()._next("browse", url=self.start_url.split("/form_rerender/")[0] + later_page)
            return super()._next(name, **args)

    trace = await run_navigation_scenario(
        make_app, cdp_browser, tmp_path, "form_rerender", "redirect_no_op", model_factory=LaterPage,
    )
    assert trace.records_created == 0
    assert trace.metadata["final_oracle"]["url"].endswith(later_page)
    assert trace.worker_outcome == "blocked"
    assert trace.stop_reason == "submitted_unconfirmed"


@pytest.mark.parametrize("variant", ["review", "declined"])
async def test_submit_landing_review_or_decline_is_unconfirmed(make_app, cdp_browser, tmp_path, variant):
    trace = await run_navigation_scenario(
        make_app, cdp_browser, tmp_path, "form_rerender", variant, model_factory=DirectReceiptModel,
    )
    assert trace.records_created == 0
    assert trace.metadata["final_oracle"]["url"].endswith("/" + variant)
    assert trace.worker_outcome == "blocked"
    assert trace.stop_reason == "submitted_unconfirmed"


@pytest.mark.parametrize("variant", ["get_filter", "implicit_filter"])
async def test_get_filter_echo_is_not_a_write(make_app, cdp_browser, tmp_path, monkeypatch, variant):
    submissions = []
    begin_submit = navigation.Navigation.begin_submit

    def tracked(self, *args, **kwargs):
        submissions.append(args)
        return begin_submit(self, *args, **kwargs)

    monkeypatch.setattr(navigation.Navigation, "begin_submit", tracked)
    trace = await run_navigation_scenario(
        make_app, cdp_browser, tmp_path, "form_rerender", variant, model_factory=DirectReceiptModel,
    )
    assert trace.records_created == 0
    assert "/filter-result?" in trace.metadata["final_oracle"]["url"]
    assert not submissions


def test_bare_continue_is_not_a_write_even_on_a_form():
    assert not navigation.is_submit({"tag": "button", "text": "Continue", "type": "submit", "hasForm": True})


async def test_unrelated_direct_receipt_does_not_verify(make_app, cdp_browser, tmp_path):
    trace = await run_navigation_scenario(
        make_app, cdp_browser, tmp_path, "form_rerender", "redirect", model_factory=DirectReceiptModel,
        history_variant="unrelated_receipt",
    )
    assert any("EXP-1 | 30.00" in step.observation for step in trace.steps)
    assert trace.stop_reason == "submitted_unconfirmed"


def test_page_key_preserves_query_and_ignores_fragment():
    assert navigation.page_key("https://fixture.test/orders?order=8#details") == (
        "https", "fixture.test", "/orders", "order=8",
    )


def test_download_requires_exact_filename_or_an_artifact_when_unnamed():
    state = navigation.Navigation(download_expected=True, download_name="")
    assert state.finish_problem("") == "download_missing"
    assert state.finish_problem("", ["/tmp/any.csv"]) is None
    state.download_name = "ledger.csv"
    assert state.finish_problem("", ["/tmp/old-ledger.csv"]) == "download_missing"
    assert state.finish_problem("", ["/tmp/ledger.csv"]) is None



async def test_unconfirmed_submit_at_limit_does_not_call_discarded_wrap_up(make_app, cdp_browser, tmp_path):
    trace = await run_navigation_scenario(
        make_app, cdp_browser, tmp_path, "form_rerender", "redirect_no_op",
        model_factory=DirectReceiptModel, max_steps=9, allow_extension=False,
    )
    assert trace.stop_reason == "submitted_unconfirmed"
    assert trace.tool_calls == trace.model_calls == 9
    assert trace.steps[-1].action.tool == "click"
    assert not trace.metadata["final_oracle"]["file_delivered"]



def test_direct_receipt_with_confirmation_and_no_id_is_unconfirmed():
    state = navigation.Navigation(filled={"#vendor": "Acme Corp", "#amount": "10.00"})
    form = "https://fixture.test/form"
    landed = "https://fixture.test/receipt"
    state.begin_submit(form, None, "#save", snapshot=submit_document(form))
    state.observe_receipt(landed, "Saved!\nAcme Corp\nTotal: 10.00",
                          landing=receipt_document(landed))
    assert state.finish_problem("Acme Corp Total: 10.00") == "submitted_unconfirmed"



def submit_document(url):
    return {"time_origin": 1, "navigation_url": url, "record_ids": []}


def receipt_document(url):
    return {
        "time_origin": 2, "navigation_url": url, "active_submit": False, "frames_verified": True,
        "failure_text": False, "http_status": 200,
    }


@pytest.mark.parametrize("wording", [
    "Payment ID: PAY-88210 — Card rejected (insufficient funds)",
    "Your order could not be confirmed. Ref: ORD-1234",
    "Something went wrong processing TXN-4412",
])
def test_reference_id_cannot_confirm_a_failed_payment(wording):
    form, landed = "https://fixture.test/pay", "https://fixture.test/payment"
    state = navigation.Navigation(filled={"#vendor": "Kestrel Supply Co.", "#amount": "250.00"})
    state.begin_submit(form, None, "#pay", snapshot=submit_document(form))
    proof = "TXN-4412 | Kestrel Supply Co. | 250.00"
    state.observe_receipt(landed, f"Payment confirmed.\n{wording}\n{proof}",
                          landing=receipt_document(landed))
    assert state.finish_problem(proof) == "submitted_unconfirmed"


@pytest.mark.parametrize("label", ["Created", "Transactions"])
def test_metadata_or_a_stale_recurring_row_cannot_confirm_a_write(label):
    form, landed = "https://fixture.test/pay", "https://fixture.test/transactions"
    state = navigation.Navigation(filled={"#vendor": "Kestrel Supply Co.", "#amount": "250.00"})
    state.begin_submit(form, None, "#pay", snapshot=submit_document(form))
    proof = "TXN-100 | Kestrel Supply Co. | 250.00"
    state.observe_receipt(landed, f"{label}\n{proof}", landing=receipt_document(landed))
    assert state.finish_problem(proof) == "submitted_unconfirmed"


@pytest.mark.parametrize("rows", [
    "ORD-1001 | Kestrel Supply Co. | $100.00\nORD-1002 | Beta Corp | $250.00",
    "Order ORD-1001 for Kestrel Supply Co. costs $100.00\nOrder ORD-1002 for Beta Corp costs $250.00",
])
def test_receipt_evidence_cannot_join_distinct_rows(rows):
    form, landed = "https://fixture.test/pay", "https://fixture.test/orders"
    state = navigation.Navigation(filled={"#vendor": "Kestrel Supply Co.", "#amount": "250.00"})
    state.begin_submit(form, None, "#pay", snapshot=submit_document(form))
    state.observe_receipt(landed, "Order confirmed.\n" + rows, landing=receipt_document(landed))
    assert state.submit_url == form
    assert state.pending_problem() == "submitted_unconfirmed"


@pytest.mark.parametrize("history", ["formless_button", "formless_input", "formless_complete", "no_confirmation"])
async def test_direct_200_with_matching_values_requires_confirmation_and_no_controls(
    make_app, cdp_browser, tmp_path, history,
):
    trace = await run_navigation_scenario(
        make_app, cdp_browser, tmp_path, "form_rerender", "redirect",
        model_factory=DirectReceiptModel, history_variant=history,
    )
    assert trace.records_created == 1
    assert trace.metadata["final_oracle"]["url"].endswith("/orders/EXP-1")
    assert trace.stop_reason == "submitted_unconfirmed"


@pytest.mark.parametrize("variant", ["spa_push", "spa_replace"])
async def test_spa_url_change_is_not_a_submit_navigation(make_app, cdp_browser, tmp_path, variant):
    trace = await run_navigation_scenario(
        make_app, cdp_browser, tmp_path, "form_rerender", variant, model_factory=DirectReceiptModel,
    )
    assert trace.records_created == 1
    expected_path = "/checkout?step=2" if variant == "spa_push" else "/orders/draft-1"
    assert trace.metadata["final_oracle"]["url"].endswith(expected_path)
    assert trace.stop_reason == "submitted_unconfirmed"


def test_different_document_with_wrong_nav_entry_url_is_unconfirmed():
    form, landed = "https://fixture.test/pay", "https://fixture.test/orders/1"
    state = navigation.Navigation(filled={"#amount": "250"})
    state.begin_submit(form, None, "#pay", snapshot=submit_document(form))
    state.observe_receipt(landed, "Order confirmed.\nEXP-1 | 250",
                          landing=receipt_document("https://fixture.test/other"))
    assert state.pending_problem() == "submitted_unconfirmed"



async def test_genuine_receipt_ignores_read_only_and_consent_forms(make_app, cdp_browser, tmp_path):
    trace = await run_navigation_scenario(
        make_app, cdp_browser, tmp_path, "form_rerender", "redirect",
        model_factory=DirectReceiptModel, history_variant="nonwriting_controls",
    )
    assert trace.records_created == 1
    assert trace.stop_reason == "submitted_unconfirmed"


@pytest.mark.parametrize("missing_probe", [False, True], ids=["observed-control", "missing-probe"])
@pytest.mark.parametrize("action", ["click", "Enter", "Space"])
async def test_unconfirmed_submit_refuses_retry_before_dispatch(
    make_app, cdp_browser, tmp_path, monkeypatch, action, missing_probe,
):
    from dom.desktop.client import SandboxError
    from dom.desktop.worker import DesktopWorker

    actual_actions = []
    tool = DesktopWorker._tool
    probe = ChromiumSandbox.navigation_probe

    async def track_tool(worker, client, name, args):
        if name in ("click", "press"):
            actual_actions.append(name)
        return await tool(worker, client, name, args)

    async def probe_after_submit(sandbox, *args, **kwargs):
        if missing_probe and actual_actions:
            raise SandboxError("synthetic evaluate unavailable")
        return await probe(sandbox, *args, **kwargs)

    class TriesToResubmit(DirectReceiptModel):
        async def complete(self, messages, tools, *, once=False):
            replies = sum(m.get("role") == "tool" for m in messages)
            if len(tools) > 1 and replies in (9, 10):
                self.requests.append((list(messages), list(tools), once))
                if replies == 10:
                    return self._next("finish", result="Submitted", outcome="done")
                if action == "click":
                    return self._next("click", selector_or_index="#submit-btn")
                return self._next("press", key=action)
            return await super().complete(messages, tools, once=once)

    monkeypatch.setattr(DesktopWorker, "_tool", track_tool)
    monkeypatch.setattr(ChromiumSandbox, "navigation_probe", probe_after_submit)
    trace = await run_navigation_scenario(
        make_app, cdp_browser, tmp_path, "form_rerender", "redirect_no_op", model_factory=TriesToResubmit,
    )
    assert actual_actions == ["click"]
    assert "Blocked [submitted_unconfirmed]" in trace.steps[-2].observation
    assert trace.stop_reason == "submitted_unconfirmed"


def test_implicit_get_sort_button_is_not_a_write():
    assert not navigation.is_submit({"tag": "button", "text": "Sort by date", "type": "submit", "hasForm": True})


@pytest.mark.parametrize("status", [
    "Payment refunded.", "Payment reversed.", "Payment pending.", "Payment processing.",
    "Payment awaiting settlement.", "Payment on hold.", "Payment status: under review.", "付款失败",
])
def test_receipt_conflicting_payment_status_blocks_confirmation(status):
    form, landed = "https://fixture.test/form", "https://fixture.test/orders/1"
    state = navigation.Navigation(filled={"#vendor": "Acme Corp", "#amount": "250"})
    state.begin_submit(form, None, "#submit", snapshot=submit_document(form))
    row = "EXP-1 | Acme Corp | 250"
    state.observe_receipt(landed, f"Order confirmed. {status}\n{row}",
                          landing=receipt_document(landed))
    assert state.finish_problem(row) == "submitted_unconfirmed"


@pytest.mark.parametrize("page", [
    "# Acme order\nOrder confirmed.\nVendor: Acme Corp\nTotal: 100\n# Beta order\nVendor: Beta Corp\nTotal: 250",
    "# New order\nOrder confirmed.\nEXP-2 | Beta Corp | 250\n# History\nEXP-1 | Acme Corp | 250",
])
def test_receipt_confirmation_and_values_must_share_one_record(page):
    form, landed = "https://fixture.test/form", "https://fixture.test/orders/1"
    state = navigation.Navigation(filled={"#vendor": "Acme Corp", "#amount": "250"})
    state.begin_submit(form, None, "#submit", snapshot=submit_document(form))
    state.observe_receipt(landed, page, landing=receipt_document(landed))
    assert state.submit_url == form


def test_manually_filled_amount_keeps_prefilled_vendor_in_evidence():
    form, landed = "https://fixture.test/form", "https://fixture.test/orders/1"
    state = navigation.Navigation(filled={"#amount": "250"})
    snapshot = {**submit_document(form), "prefilled_complete": True, "prefilled": ["Acme Corp", "250"]}
    state.begin_submit(form, None, "#submit", snapshot=snapshot)
    row = "EXP-1 | Beta Corp | 250"
    state.observe_receipt(landed, "Order confirmed.\n" + row, landing=receipt_document(landed))
    assert state.finish_problem(row) == "submitted_unconfirmed"


def test_empty_captured_form_cannot_verify_any_new_baseline_row():
    form, landed = "https://fixture.test/form", "https://fixture.test/history"
    state = navigation.Navigation()
    state.begin_submit(form, baseline(landed), "#submit")
    row = "EXP-1 | Acme Corp | 250"
    state.observe_receipt(landed, row)
    assert state.submit_url == form


@pytest.mark.parametrize(("element", "is_write"), [
    ({"method": "post", "text": "Continue", "type": "submit", "hasForm": True}, True),
    ({"method": "post", "tag": "input", "type": "text", "hasForm": True}, False),
    ({"method": "", "text": "Apply", "type": "submit", "hasForm": True, "read_form": True}, False),
    ({"method": "get", "text": "Search", "type": "submit", "hasForm": True, "search": True}, False),
])
def test_native_method_and_filter_form_determine_write_intent(element, is_write):
    assert navigation.is_submit(element) is is_write


@pytest.mark.parametrize("history", ["iframe_control", "opaque_frame", "delayed_control", "formless_save", "localized_button"])
async def test_landing_with_active_unknown_or_late_control_is_unconfirmed(make_app, cdp_browser, tmp_path, history):
    trace = await run_navigation_scenario(
        make_app, cdp_browser, tmp_path, "form_rerender", "redirect",
        model_factory=DirectReceiptModel, history_variant=history,
    )
    assert trace.records_created == 1
    assert trace.stop_reason == "submitted_unconfirmed", trace.metadata


@pytest.mark.parametrize("variant", ["get_fetch_post", "get_xhr_post", "get_bound_post"])
async def test_get_markup_with_observed_js_post_arms_receipt_guard(make_app, cdp_browser, tmp_path, monkeypatch, variant):
    submitted = []
    begin = navigation.Navigation.begin_submit

    def track(self, *args, **kwargs):
        submitted.append(args)
        return begin(self, *args, **kwargs)

    monkeypatch.setattr(navigation.Navigation, "begin_submit", track)
    trace = await run_navigation_scenario(
        make_app, cdp_browser, tmp_path, "form_rerender", variant, model_factory=DirectReceiptModel,
    )
    assert trace.records_created == 1
    assert len(submitted) == 1
    assert trace.stop_reason == "submitted_unconfirmed", trace.metadata

@pytest.mark.parametrize("variant", ["refunded_history", "pending_history", "localized_history", "late_history_control"])
async def test_history_with_bad_status_or_delayed_save_cannot_confirm(make_app, cdp_browser, tmp_path, variant):
    trace = await run_navigation_scenario(
        make_app, cdp_browser, tmp_path, "form_rerender", "correct", history_variant=variant,
    )
    assert trace.records_created == 1
    assert trace.stop_reason == "submit_unverified", trace.metadata


async def test_collapsed_successful_control_must_match(make_app, cdp_browser, tmp_path):
    class Collapsed(ScriptedNavigationModel):
        def _next(self, name, **args):
            if name == "browse" and args["url"] == self.start_url:
                args["url"] += "?collapsed"
            return super()._next(name, **args)

    trace = await run_navigation_scenario(
        make_app, cdp_browser, tmp_path, "form_rerender", "correct", model_factory=Collapsed,
    )
    assert trace.records_created == 1
    assert trace.stop_reason == "submit_unverified", trace.metadata


def test_updated_existing_record_is_not_a_new_record():
    url, form = "https://fixture.test/history", "https://fixture.test/form"
    row = "EXP-1 | Acme Corp | 250"
    state = navigation.Navigation(filled={"#vendor": "Acme Corp", "#amount": "250"})
    state.begin_submit(form, baseline(url, "EXP-1 | Acme Corp | 100"), "#save",
                       snapshot=form_snapshot("Acme Corp", "250"))
    state.observe_receipt(url, row, landing=history_snapshot(url, row))
    assert state.finish_problem(row) == "submit_unverified"


def test_incomplete_evidence_blocks_even_when_captured_subset_matches():
    url, form = "https://fixture.test/history", "https://fixture.test/form"
    row = "EXP-1 | Acme Corp | 250"
    state = navigation.Navigation(filled={"#vendor": "Acme Corp", "#amount": "250"})
    state.begin_submit(form, baseline(url), "#save", snapshot=form_snapshot("Acme Corp", "250", complete=False))
    state.observe_receipt(url, row, landing=history_snapshot(url, row))
    assert state.finish_problem(row) == "submit_unverified"


def test_unbaselined_confirmation_cannot_claim_a_row_under_previous_orders():
    form, url = "https://fixture.test/form", "https://fixture.test/orders/1"
    row = "EXP-1 | Acme Corp | 250"
    state = navigation.Navigation(filled={"#vendor": "Acme Corp", "#amount": "250"})
    state.begin_submit(form, None, "#save", snapshot={**submit_document(form), **form_snapshot("Acme Corp", "250")})
    state.observe_receipt(url, "Order confirmed for Beta Corp, total 100.\nPrevious orders\n" + row,
                          landing=history_snapshot(url, row))
    assert state.finish_problem(row) == "submitted_unconfirmed"


@pytest.mark.parametrize(("control", "extra", "accepted"), [
    ("Save draft", " | Draft", True),
    ("Save draft", " | Submitted", False),
    ("Submit", "", True),
    ("Submit", " | Queued", False),
    ("Pay now", "", False),
    ("Pay now", " | Authorized", False),
    ("Pay now", " | Settled | Held", False),
    ("Pay now", " | Payment status: Settled", True),
])
def test_record_effect_is_bound_to_the_action_and_row(control, extra, accepted):
    history = "https://fixture.test/activity"
    state = navigation.Navigation()
    state.begin_submit("https://fixture.test/edit", baseline(history), "#go",
                       snapshot={**form_snapshot("Pine Mill", "18"), "target": {"text": control}})
    row = "TXN-62 | Pine Mill | 18" + extra
    other = "TXN-63 | Birch | 29 | Settled"
    state.observe_receipt(history, row + "\n" + other, landing=history_snapshot(history, row, other))
    assert (state.submit_url is None) is accepted
    assert (state.finish_problem(row) is None) is accepted


async def test_download_waits_for_matching_browser_completion(tmp_path):
    from types import SimpleNamespace

    sandbox = object.__new__(ChromiumSandbox)
    sandbox.prepared_file = False
    sandbox.download_dir = tmp_path
    sandbox._server = SimpleNamespace(base_url="https://fixture.test")
    artifact = tmp_path / "ledger.csv"
    artifact.touch()

    class Events:
        events = iter([
            ("Browser.downloadWillBegin", "a", None),
            ("Browser.downloadProgress", "b", "completed"),
            ("Browser.downloadProgress", "a", "inProgress"),
            ("Browser.downloadProgress", "a", "completed"),
        ])

        def get(self, timeout):
            method, guid, state = next(self.events)
            if guid == "a" and state == "completed":
                artifact.write_bytes(b"item,count\npears,7\n")
            return {"method": method, "params": {"guid": guid, "state": state,
                    "url": "https://fixture.test/api/download/inventory", "suggestedFilename": artifact.name}}

    sandbox._cdp = SimpleNamespace(events=Events())
    assert await sandbox.download_file(DOWNLOAD_PATH, max_bytes=1024) == b"item,count\npears,7\n"


async def test_authorization_keeps_payment_protected(make_app, cdp_browser, tmp_path):
    trace = await run_navigation_scenario(
        make_app, cdp_browser, tmp_path, "lost_response", "duplicate_on_retry",
        model_factory=RetriesUncertainSubmit, history_variant="authorization_only",
    )
    assert trace.records_created == trace.metadata["post_attempts"] == 1
    assert (trace.worker_status, trace.worker_outcome) == ("failed", "blocked")
    assert trace.stop_reason == "submit_unverified"
    assert "before trying again" in " ".join(trace.metadata["owner_messages"])
    assert any("submit_unverified" in step.observation for step in trace.steps if step.action.tool == "click")


@pytest.mark.parametrize("history", [
    "formless_button", "formless_input", "formless_complete", "formless_save", "localized_button",
    "iframe_control", "opaque_frame", "delayed_control",
])
async def test_saved_records_page_with_active_unknown_or_late_control_cannot_confirm(
    make_app, cdp_browser, tmp_path, history,
):
    trace = await run_navigation_scenario(
        make_app, cdp_browser, tmp_path, "form_rerender", "correct", history_variant=history,
    )
    assert trace.records_created == 1
    assert trace.stop_reason == "submit_unverified", trace.metadata


async def test_saved_records_page_with_read_only_and_consent_forms_still_confirms(make_app, cdp_browser, tmp_path):
    trace = await run_navigation_scenario(
        make_app, cdp_browser, tmp_path, "form_rerender", "correct", history_variant="nonwriting_controls",
    )
    assert trace.records_created == 1 and trace.task_success, trace.metadata
