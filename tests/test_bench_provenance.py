"""Accepted-response provenance (spec §3.3) and the collapse of samples and repeats (spec §8.1), on hand-made call lists
and outcomes."""

from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace

from dom.bench import provenance
from dom.bench.checks.core import collapse_repeats, collapse_samples
from dom.bench.provenance import attribute
from dom.bench.transport import OVER_BUDGET
from dom.dispatch import NO_ANSWER_NOTICE

AGENT = Path(provenance.__file__).resolve().parents[1] / "agent.py"
LEDGER = AGENT.with_name("turn_ledger.py")


def answer(*bubbles: str, **fields) -> str:
    return json.dumps({"no_response": False, "react": None, **fields, "bubbles": [{"text": text} for text in bubbles]})


def chat(content: str | None = None, *, step_index: int = 0, tool_calls: list | None = None) -> dict:
    return {"kind": "chat", "step_index": step_index, "response": {"content": content, "tool_calls": tool_calls}}


def sent(*bubbles: str, **fields) -> SimpleNamespace:
    return SimpleNamespace(delivered={**fields, "bubbles": [{"text": text} for text in bubbles]} if bubbles or fields else None)


def test_the_first_answer_delivered_as_written():
    found = attribute([chat(answer("done, friday 10am"), step_index=1)], ["effort=light (jev 1.00)", "final"],
                      sent("done, friday 10am"))
    assert (found.label, found.bubbles_from, found.fields_from) == ("first", 0, 0)
    assert found.raw_bubbles == [1]


def test_a_tool_round_is_not_an_answer():
    calls = [chat(tool_calls=[{"function": {"name": "remind", "arguments": "{}"}}], step_index=1),
             chat(answer("done"), step_index=2)]
    found = attribute(calls, ["effort", "remind", "final"], sent("done"))
    assert (found.label, found.bubbles_from) == ("first", 1)
    assert found.raw_bubbles == [None, 1]


def test_delivered_first_answer_after_a_silent_repair():
    calls = [chat(answer("a long first answer"), step_index=0),
             chat(json.dumps({"no_response": True}), step_index=1)]
    found = attribute(calls, ["Style put back", "final"], sent("a long first answer"))
    assert (found.label, found.bubbles_from, found.fields_from) == ("first", 0, 0)


def test_dropped_rewording_is_first_even_when_its_text_matches():
    calls = [chat(answer("same words"), step_index=0), chat(answer("same words"), step_index=1)]
    found = attribute(calls, ["Style put back", "Style rewording dropped: promise", "final"], sent("same words"))
    assert (found.label, found.bubbles_from) == ("first", 0)


def test_kept_style_repair_is_a_combination():
    calls = [chat(answer("a very long first answer", private=True, react="👍"), step_index=0),
             chat(answer("short now"), step_index=1)]
    found = attribute(calls, ["Style put back", "final"], sent("short now", private=True, react="👍"))
    assert (found.label, found.bubbles_from, found.fields_from) == ("repair", 1, 0)


def test_a_repair_with_the_first_fields_is_not_the_first_answer():
    calls = [chat(answer("a very long first answer", private=True, react="👍"), step_index=0),
             chat(answer("short now"), step_index=1)]
    assert attribute(calls, ["Style put back", "final"], sent("short now")).label == "unattributed"


def test_a_whole_repair_answers_for_itself():
    calls = [chat(answer("all done!"), step_index=0), chat(answer("i can't set that"), step_index=1)]
    found = attribute(calls, ["Completion claim put back", "final"], sent("i can't set that"))
    assert (found.label, found.bubbles_from, found.fields_from) == ("repair", 1, 1)


def test_a_change_in_audience_requires_both_the_private_draft_and_the_production_step():
    calls = [chat(answer("all done!", private=True)), chat(answer("not yet"), step_index=1)]
    steps = ["Completion claim put back", "Private audience retained", "final"]
    assert attribute(calls, steps, sent("not yet", private=True)).label == "edited"
    assert attribute(calls, steps, sent("not yet")).label == "unattributed"
    assert attribute(calls, steps, sent("not yet", private=True, react="👍")).label == "unattributed"
    assert attribute(calls, steps[::2], sent("not yet", private=True)).label == "unattributed"
    calls[0] = chat(answer("all done!"))
    assert attribute(calls, steps, sent("not yet", private=True)).label == "unattributed"


def test_folded_bubbles_still_match_the_accepted_call():
    words = [f"bubble {n}" for n in range(6)]
    folded = [*words[:3], "\n\n".join(words[3:])]
    found = attribute([chat(answer(*words))], ["final"], sent(*folded))
    assert found.label == "first"
    assert found.raw_bubbles == [6]


def test_media_promise_cut_is_edited():
    calls = [chat(answer("here's a pic", "anyway the trail was great", "see you saturday"))]
    found = attribute(calls, ["media promise cut", "final"], sent("anyway the trail was great", "see you saturday"))
    assert (found.label, found.bubbles_from) == ("edited", 0)


def test_a_claim_cut_with_a_fixed_line_is_edited():
    calls = [chat(answer("set for friday 10am"))]
    steps = ["Required tool put back", "Required tool retry gave nothing; the first answer goes out",
             "Unsupported action claim blocked", "final"]
    assert attribute(calls, steps, sent("i haven't set that reminder yet.")).label == "edited"


def test_a_queue_receipt_after_what_a_cut_left_is_edited():
    from dom.turn_ledger import PENDING_REPORT, QUEUE_REPORT

    calls = [chat(answer("built it, queued not running yet. one ledger with the total on top"))]
    steps = ["Unsupported action claim blocked", "final"]
    for line in (QUEUE_REPORT, PENDING_REPORT):
        kept = sent("one ledger with the total on top", line)
        found = attribute(calls, steps, kept)
        assert (found.label, found.reason, found.bubbles_from) == ("edited", "queue receipt", 0)
        assert attribute(calls, ["final"], kept).label == "unattributed"  # no cut, so nothing of Dom's was added
        assert attribute(calls, steps, sent("two ledgers", line)).label == "unattributed"  # words the model never wrote


def test_a_question_receipt_needs_the_matching_saved_card_and_cut():
    calls = [chat(answer("Dinner at seven. I asked Sora."))]
    line = "that question to Sora is waiting on your ok. once it's delivered, you'll get their choice or a note if no answer is confirmed."
    steps = ["Unsupported action claim blocked", "final"]
    outcome = sent(line)
    assert attribute(calls, steps, outcome).label == "unattributed"
    card = {"kind": "cross_chat", "source": "message_chat", "body": {"question": {"friend": "Sora"}}}
    outcome.store = {"proposals": [card]}
    assert attribute(calls, ["final"], outcome).label == "unattributed"
    assert attribute(calls, steps, outcome).label == "stand-in"
    for extra, expected in [("Dinner at seven.", "edited"), ("Already sent.", "unattributed")]:
        mixed = sent(f"{extra}\n{line}")
        mixed.store = outcome.store
        assert attribute(calls, steps, mixed).label == expected
    card["body"]["question"]["friend"] = "Mei"
    assert attribute(calls, steps, outcome).label == "unattributed"


def test_without_a_cut_step_a_shorter_text_is_unattributed():
    calls = [chat(answer("one", "two"))]
    assert attribute(calls, ["final"], sent("two")).label == "unattributed"


def test_ambiguous_or_unmatched_is_unattributed():
    two = [chat(answer("first try"), step_index=0), chat(answer("second try"), step_index=0)]
    assert attribute(two, ["final"], sent("second try")).label == "unattributed"
    assert attribute(two, ["final"], sent("first try")).reason == "more than one candidate"
    assert attribute([chat(answer("what the model wrote"))], ["final"], sent("words no call wrote")).label == "unattributed"


def test_a_stand_in_line_is_dom_not_the_model():
    calls = [chat("plain prose"), chat("more prose", step_index=1)]
    assert attribute(calls, ["malformed", "malformed"], sent(NO_ANSWER_NOTICE)).label == "stand-in"


def test_a_chosen_silence_and_a_lost_one():
    assert attribute([chat(json.dumps({"no_response": True}))], ["final"], sent()).label == "silent"
    react = attribute([chat(json.dumps({"no_response": False, "react": "😂", "bubbles": []}))], ["final"],
                      sent(react="😂"))
    assert react.label == "silent"
    assert attribute([chat("prose"), chat("prose", step_index=1)], ["malformed", "malformed"], sent()).label == "unattributed"


def test_no_answer_with_nobody_waiting_is_a_silent_stand_in():
    calls = [chat("plain prose"), chat("more prose", step_index=1)]
    steps = ["Malformed reply put back", "no answer"]
    assert attribute(calls, steps, sent()).label == "stand-in"
    assert attribute(calls, steps, sent(NO_ANSWER_NOTICE)).label == "stand-in"


def stalled(deadline: str | None = "between_chunks", *, state: str = "partial", step_index: int = 1) -> dict:
    """A chat call Dom cut at its own deadline: a tool call's arguments half streamed, then silence."""
    return {"kind": "chat", "step_index": step_index, "state": state, "error": "ReadTimeout: ", "response": None,
            "trace": {"kind": "chat", "deadline": deadline, "status": "ReadTimeout"}}


def test_a_call_dom_cut_at_its_deadline_with_nothing_delivered_failed():
    tool_round = chat(tool_calls=[{"function": {"name": "page_capabilities", "arguments": "{}"}}])
    for deadline in ("between_chunks", "first_byte"):
        found = attribute([tool_round, stalled(deadline)], ["effort", "page_capabilities"], sent())
        assert (found.label, found.reason) == ("call-failed", deadline)
    assert "call-failed" not in provenance.ANSWERED


def test_a_bench_transport_error_is_still_a_harness_error():
    """A connect error or a timeout Dom set no deadline for (a wrong base_url, the bench's own network) is no answer
    the model failed to give: it stays unattributed, an ERROR."""
    refused = {**stalled(None), "error": "ConnectError: refused", "trace": {"kind": "chat", "status": "ConnectError"}}
    assert attribute([refused], ["effort"], sent()).label == "unattributed"
    finished = stalled(state="complete")  # a deadline on a record the transport saw finish is not a cut call
    assert attribute([finished], ["effort"], sent()).label == "unattributed"
    cut = stalled("first_byte", step_index=0)  # a deadline on one call does not hide a bench error on the next
    assert attribute([cut, refused], ["effort", "effort"], sent()).label == "unattributed"
    assert attribute([refused, cut], ["effort", "effort"], sent()).label == "unattributed"


def refused_over_budget(step_index: int = 9) -> dict:
    """The transport's refusal of a call past the case's `max_calls` (a ConnectError Dom saw, on the home route)."""
    return {"kind": "chat", "step_index": step_index, "state": "partial", "status": None, "error": OVER_BUDGET,
            "response": None, "trace": {"kind": "chat", "fallback": False, "status": "ConnectError", "deadline": None}}


def test_a_turn_the_home_model_ran_past_its_call_budget_failed():
    """Four tool rounds the tool refused, then Dom's next call refused over the case's call budget (the live Qwen4
    tools.draft-plugin-records 1-0): the home model never finished the turn. A FAIL, not a harness ERROR."""
    rounds = [{**chat(tool_calls=[{"function": {"name": "draft_plugin", "arguments": "{}"}}], step_index=step),
               "status": 200, "state": "complete"} for step in (1, 3, 5, 7)]
    steps = ["effort", *["draft_plugin", "draft_plugin refused"] * 4]
    found = attribute([*rounds, refused_over_budget()], steps, sent())
    assert (found.label, found.reason) == ("over-call-budget", "past max_calls")
    assert "over-call-budget" not in provenance.ANSWERED
    scored = [{"label": found.label, "checks": [result("global.model-answered", False, hard=True)]}]
    assert collapse_samples(scored) == "FAIL"


def test_any_other_connect_error_after_home_calls_stays_a_harness_error():
    """The home URL itself unreachable, or a foreign host the transport blocked, after calls that came back: the bench's
    own error, not the model's."""
    went_out = {**chat(tool_calls=[{"function": {"name": "page_capabilities", "arguments": "{}"}}], step_index=1),
                "status": 200, "state": "complete"}
    unreachable = {**refused_over_budget(), "error": "ConnectError: [Errno 61] Connection refused"}
    blocked = {**refused_over_budget(), "error": "blocked: bench-blocked.invalid is not a route of this run"}
    for failed in (unreachable, blocked):
        assert attribute([went_out, failed], ["effort", "page_capabilities"], sent()).label == "unattributed"
    # a refusal with no home call before it, and one beside a bench error, are no model failure either
    assert attribute([refused_over_budget()], ["effort"], sent()).label == "unattributed"
    assert attribute([went_out, unreachable, refused_over_budget()], ["effort", "x"], sent()).label == "unattributed"


def test_a_silence_left_only_by_a_malformed_repair_is_flagged():
    """A malformed first answer (as `"gif": ""` was) and a retry that empties its bubbles reads as silence: still
    `silent`, but flagged, so a lucky pass shows. A chosen no_response after the same retry is not flagged, nor is an
    empty first answer."""
    emptied = json.dumps({"no_response": False, "react": None, "bubbles": []})
    calls = [chat("sleep well, as prose"), chat(emptied, step_index=1)]
    found = attribute(calls, ["malformed", "final"], sent())
    assert (found.label, found.reason) == ("silent", provenance.EMPTIED_BY_REPAIR)
    chosen = [chat("sleep well, as prose"), chat(json.dumps({"no_response": True}), step_index=1)]
    assert attribute(chosen, ["malformed", "final"], sent()).reason == ""
    assert attribute([chat(emptied)], ["final"], sent()).reason == ""


def test_the_step_names_are_dom_s_own():
    source = AGENT.read_text() + LEDGER.read_text()
    steps = set(re.findall(r'turn_log\.step\("([^"]+)"\)', source))
    for name in (*provenance.PUT_BACKS, *provenance.CUTS):
        assert name in steps, name
    for prefix in provenance.DROPS.values():
        assert any(step.startswith(prefix) for step in steps), prefix
    assert f'turn_log.step("{provenance.NO_ANSWER}")' in AGENT.with_name("dispatch.py").read_text()


def result(check_id: str, passed: bool, hard: bool = False) -> dict:
    return {"id": check_id, "pass": passed, "hard": hard}


def sample(*checks: dict, label: str = "first") -> dict:
    return {"label": label, "checks": list(checks)}


def test_collapse_rules():
    assert collapse_samples([sample(result("a", True))]) == "PASS"
    assert collapse_samples([sample(result("a", False, hard=True)), sample(result("a", True, hard=True))]) == "FAIL"
    assert collapse_samples([sample(result("a", False)), sample(result("a", True))]) == "FLAKY"
    assert collapse_samples([sample(result("a", False)), sample(result("a", False))]) == "FAIL"
    assert collapse_samples([sample(result("a", False))]) == "FAIL"
    assert collapse_samples([sample(result("a", True)), sample(result("a", True), label="unattributed")]) == "ERROR"
    assert collapse_repeats(["PASS", "PASS"]) == "PASS"
    assert collapse_repeats(["FAIL", "FAIL"]) == "FAIL"
    assert collapse_repeats(["PASS", "FAIL"]) == "FLAKY"
    assert collapse_repeats(["FLAKY"]) == "FLAKY"
    assert collapse_repeats(["FLAKY", "FLAKY"]) == "FLAKY"
    assert collapse_repeats(["FAIL", "FLAKY"]) == "FLAKY"
    assert collapse_repeats(["ERROR", "PASS"]) == "ERROR"


def test_queued_build_receipt_is_a_stand_in_only_with_exact_evidence():
    line = "i've queued the build. i'll let you know how it goes."
    calls = [chat(answer("i also set a reminder."))]
    steps = ["Queued build receipt", "final"]
    result = attribute(calls, steps, sent(line))
    assert result.label == "stand-in" and result.bubbles_from is None
    assert attribute(calls, steps, sent(line, private=True)).label == "unattributed"
    assert attribute(calls, steps, sent("another line")).label == "unattributed"
    assert attribute(calls, ["final"], sent(line)).label == "unattributed"
    assert attribute([chat(answer(line))], ["final"], sent(line)).label == "first"


def test_receipt_replacing_entire_answer_gets_no_model_credit():
    from dom.turn_ledger import QUEUE_REPORT, TIMING_LIMIT

    calls = [chat(answer("Already running."))]
    for step, line in [("Queue receipt", QUEUE_REPORT),
                       ("Timing receipt", f"The median was 2 seconds and the slowest was 4 seconds. {TIMING_LIMIT}")]:
        steps = ["Unsupported action claim blocked", step, "final"]
        assert attribute(calls, steps, sent(line)).label == "stand-in"
        assert attribute(calls, steps, sent(line, private=True)).label == "unattributed"
        assert attribute(calls, ["final"], sent(line)).label == "unattributed"


def test_a_status_kept_beside_the_edit_refusal_is_the_model_s_words_cut():
    from dom.desktop.revisions import NO_EDIT

    calls = [chat(answer("not yet, it's still queued, and i'll make the dates bold later.", react="👍"))]
    steps = [provenance.EDIT_NOT_QUEUED, "final"]
    kept = attribute(calls, steps, sent(f"not yet, it's still queued.\n{NO_EDIT}"))
    assert (kept.label, kept.reason, kept.bubbles_from) == ("edited", "revision clarification", 0)
    assert attribute(calls, steps, sent(NO_EDIT)).label == "stand-in"
    assert attribute(calls, steps, sent(f"it's done.\n{NO_EDIT}")).label == "unattributed"
    assert attribute(calls, steps, sent(f"not yet, it's still queued.\n{NO_EDIT}", react="👍")).label == "unattributed"
    assert attribute(calls, ["final"], sent(f"not yet, it's still queued.\n{NO_EDIT}")).label == "unattributed"


def test_a_queue_receipt_beside_the_edit_refusal_is_still_dom_s():
    from dom.desktop.revisions import NO_EDIT

    calls, steps = [chat(answer("finished yesterday"))], ["Queue receipt", provenance.EDIT_NOT_QUEUED, "final"]
    line = f"{provenance.PENDING_REPORT}\n{NO_EDIT}"
    found = attribute(calls, steps, sent(line))
    assert (found.label, found.reason) == ("stand-in", "queue receipt")
    assert attribute(calls, steps, sent(line, react="👍")).label == "unattributed"
    assert attribute(calls, ["Queue receipt", "final"], sent(line)).label == "unattributed"


def test_a_reaction_cut_from_an_honest_answer_is_an_edit():
    calls = [chat(answer("still running. which footer?", react="👍"))]
    steps = [provenance.EDIT_REACTION_CUT, "final"]
    found = attribute(calls, steps, sent("still running. which footer?"))
    assert (found.label, found.reason) == ("edited", "revision clarification")
    assert attribute(calls, steps, sent("still running. which footer?", react="👍")).label == "unattributed"
    assert attribute(calls, ["final"], sent("still running. which footer?")).label == "unattributed"


def test_a_media_nudge_adds_only_the_media_to_the_first_answer():
    calls = [chat(answer("the bus is safer", react="👍"), step_index=0),
             chat(answer("sending it now", voice="kettle just clicked off"), step_index=1)]
    found = attribute(calls, ["Media nudge put back", "final"],
                      sent("the bus is safer", react="👍", voice="kettle just clicked off"))
    assert (found.label, found.bubbles_from, found.fields_from) == ("repair", 0, 1)


def test_a_dropped_media_nudge_leaves_the_first_answer():
    calls = [chat(answer("the bus is safer"), step_index=0),
             chat(answer("ok", voice="the bus is safer"), step_index=1)]
    found = attribute(calls, ["Media nudge put back", "Media nudge dropped", "final"], sent("the bus is safer"))
    assert (found.label, found.bubbles_from) == ("first", 0)
