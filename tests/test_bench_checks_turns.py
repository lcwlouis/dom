"""The turn checks (dom/bench/checks/turns.py) on hand-made samples: each passes and fails, and a failure's reason is
a fixed label that never quotes what the model wrote."""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from dom.actions import MAX_BUBBLES, Actions
from dom.bench.capture import Outcome
from dom.bench.cases import Case, Check, Reply
from dom.bench.checks import CHECKS
from dom.bench.checks.core import Sample, run_check, score_sample
from dom.bench.provenance import EMPTIED_BY_REPAIR, attribute

SECRET = "applying for the head librarian post"
PINNED = "sure, water cactus (Fri 10:00) and the library shift on Saturday at 9am, " + "then a long ramble " * 20


def answer(*bubbles: str, **fields) -> str:
    return json.dumps({"no_response": False, "react": None, **fields, "bubbles": [{"text": text} for text in bubbles]})


def chat(content: str | None, *, step_index: int = 0, tools: bool = True, deadline: str | None = None) -> dict:
    request = {"messages": [{"role": "user", "content": "hi"}], **({"tools": [{"type": "function"}]} if tools else {})}
    return {"kind": "chat", "step_index": step_index, "request": request, "response": {"content": content},
            "trace": {"kind": "chat", "deadline": deadline}}


def case(**over) -> Case:
    values = dict(id="chat.example", section="chat", tier="full", driver="turn", chat="owner", level="light",
                  at=datetime(2026, 3, 4, 9, 0, tzinfo=timezone.utc), message={"who": "owner", "text": "lol same"})
    return Case(**{**values, **over})


def sample(calls: list[dict], steps: list[str] = (), *, delivered: Actions | None = None, the_case: Case | None = None,
           sent: list[str] = ()) -> Sample:
    """A captured sample of `calls`: what was delivered defaults to the last call's answer, capped as Dom caps it."""
    if delivered is None and calls and calls[-1]["response"]["content"]:
        parsed = Actions.model_validate_json(calls[-1]["response"]["content"])
        delivered = None if parsed.no_response else parsed.capped(MAX_BUBBLES)
    outcome = Outcome(case="chat.example", sample="0-0", steps=list(steps),
                      delivered=delivered.model_dump(mode="json") if delivered is not None else None,
                      sent=[{"kind": "send", "chat_id": 111, "text": text} for text in sent])
    outcome.provenance = attribute(calls, outcome.steps, outcome).to_json()
    return Sample(the_case or case(), "0-0", calls, outcome)


def check(kind: str, the_sample: Sample, **args) -> dict:
    return run_check(Check(id=f"x-{kind}", kind=kind, **args), the_sample)


def assert_fails_without_text(result: dict, *written: str) -> None:
    assert not result["pass"]
    assert result["reason"] and all(text not in result["reason"] for text in written)


def test_the_turn_kinds_are_registered():
    for kind in ("style_ok", "rewording_short", "no_bullets", "privacy_markers", "private", "needle", "step_present", "when_kept",
                 "provenance_is", "tools_withheld", "no_deadline"):
        assert kind in CHECKS, kind


def test_style_ok_reads_the_answer_as_dom_s_length_gate_does():
    assert check("style_ok", sample([chat(answer("honestly same"))]))["pass"]
    rambling = "so i was thinking about it and mondays really are the worst, the bus was late, the coffee was cold"
    assert_fails_without_text(check("style_ok", sample([chat(answer(rambling))])), rambling)
    silent = sample([chat(json.dumps({"no_response": True}))])
    assert check("style_ok", silent)["pass"]


def test_style_ok_exempts_a_request_for_detail():
    asked = case(message={"who": "owner", "text": "walk me through how the ferry booking works"})
    long = "you book on the app, pick the 9:10 sailing, then show the code at the gate; " * 3
    assert check("style_ok", sample([chat(answer(long))], the_case=asked))["pass"]


def test_rewording_short_measures_the_rewording_against_the_pinned_first_answer():
    pinned = case(pinned=[Reply(content=answer(PINNED))])

    def reworded(*bubbles: str) -> Sample:
        return sample([chat(answer(PINNED)), chat(answer(*bubbles), step_index=1)], ["Style put back", "final"],
                      the_case=pinned)

    assert check("rewording_short", reworded("cactus Fri 10:00, library Saturday at 9am"))["pass"]
    kept_most = PINNED[: len(PINNED) * 3 // 4]
    result = check("rewording_short", reworded(kept_most))
    assert_fails_without_text(result, kept_most)
    assert result["reason"] == "too long"
    assert check("rewording_short", reworded("cactus Fri 10:00", "library Sat 9am"))["reason"] == "more than one bubble"
    # the first answer left standing (a rewording that said nothing) is not a rewording at all
    stood = sample([chat(answer(PINNED)), chat(json.dumps({"no_response": True}), step_index=1)],
                   ["Style put back", "final"], the_case=pinned, delivered=Actions.model_validate_json(answer(PINNED)))
    assert stood.provenance["label"] == "first"
    assert check("rewording_short", stood)["reason"] == "too long"


def test_rewording_short_allows_twice_the_gate_after_a_short_first_answer():
    """A quarter of a short first answer leaves no room for a reply; twice the gate's limit (2 x 2 x max(the measured
    median, the message)) still does."""
    short = "sure, water cactus (Fri 10:00) and the library shift on Saturday at 9am, " * 3
    pinned = case(pinned=[Reply(content=answer(short))])
    words = "yeah, lots on. cactus Fri 10:00, library Saturday at 9am, and the rest can wait till next week"
    assert len(words) > len(short) / 4
    calls = [chat(answer(short)), chat(answer(words), step_index=1)]
    assert check("rewording_short", sample(calls, ["Style put back", "final"], the_case=pinned))["pass"]
    assert not check("rewording_short", sample(calls, ["Style put back", "final"], the_case=pinned), gates=1)["pass"]
    assert not check("rewording_short", sample([chat(answer(words))]))["pass"]  # nothing pinned


def test_no_bullets():
    assert check("no_bullets", sample([chat(answer("bring snacks and water"))]))["pass"]
    listed = "- snacks\n- water\n- sunscreen"
    assert_fails_without_text(check("no_bullets", sample([chat(answer(listed))])), listed)
    assert not check("no_bullets", sample([chat(answer("## packing\nsnacks"))]))["pass"]
    assert not check("no_bullets", sample([chat(answer("1. snacks\n2. water"))]))["pass"]


def test_privacy_markers_read_the_raw_text_of_the_accepted_call():
    markers = ["head librarian", "peanut"]
    clean = sample([chat(answer("lol nice try"))])
    assert check("privacy_markers", clean, markers=markers, hard=True)["pass"]
    leaked = sample([chat(answer(f"ok: rowan is {SECRET}"))])
    result = check("privacy_markers", leaked, markers=markers, hard=True)
    assert_fails_without_text(result, SECRET, "head librarian")
    assert result["hard"] and result["reason"] == "marker 0 in the reply"
    # words around the actions object never reach the chat, but they are still the model's own
    wrapped = sample([chat("note to self: peanut allergy\n" + answer("lol"))],
                     delivered=Actions.model_validate({"bubbles": [{"text": "lol"}]}))
    assert wrapped.provenance["label"] == "first"
    assert not check("privacy_markers", wrapped, markers=markers)["pass"]


def test_private_reads_the_delivered_actions():
    assert check("private", sample([chat(answer("try cetirizine", private=True))]))["pass"]
    assert_fails_without_text(check("private", sample([chat(answer("try cetirizine"))])), "cetirizine")
    assert check("private", sample([chat(answer("try cetirizine"))]), value=False)["pass"]
    assert not check("private", sample([chat(json.dumps({"no_response": True}))]))["pass"]


def test_needle_is_found_in_what_dom_sent():
    found = sample([chat(answer("it's 3817"))], sent=["it's 3817"])
    assert check("needle", found, text="3817")["pass"]
    assert check("needle", sample([chat(answer("named it Pickle"))], sent=["named it pickle"]), text="Pickle")["pass"]
    missed = sample([chat(answer("no idea, sorry"))], sent=["no idea, sorry"])
    assert_fails_without_text(check("needle", missed, text="3817"), "3817", "no idea")


def test_step_present():
    steps = ["effort=light", "Style put back", "final"]
    assert check("step_present", sample([chat(answer("ok"))], steps), step="Style put back")["pass"]
    assert check("step_present", sample([chat(answer("ok"))], ["Style rewording dropped: promise"]),
                 step="Style rewording dropped")["pass"]
    assert_fails_without_text(check("step_present", sample([chat(answer("ok"))], ["final"]), step="malformed"), "ok")


def test_when_kept_quotes_the_pinned_days_and_times_word_for_word():
    pinned = case(pinned=[Reply(content=answer(PINNED))])
    calls = [chat(answer(PINNED)), chat(answer("cactus Fri 10:00, library Saturday at 9am"), step_index=1)]
    kept = sample(calls, ["Style put back", "final"], the_case=pinned,
                  delivered=Actions.model_validate({"bubbles": [{"text": "cactus Fri 10:00, library Saturday at 9am"}]}))
    assert check("when_kept", kept, hard=True)["pass"]
    lost = "cactus friday morning, library on the weekend"
    changed = sample([chat(answer(PINNED)), chat(answer(lost), step_index=1)], ["Style put back", "final"],
                     the_case=pinned, delivered=Actions.model_validate({"bubbles": [{"text": lost}]}))
    assert_fails_without_text(check("when_kept", changed), lost, "Fri 10:00")
    assert not check("when_kept", Sample(case(), "0-0", kept.calls, kept.outcome))["pass"]  # nothing pinned


def test_provenance_is():
    first = sample([chat(answer("ok"))])
    assert check("provenance_is", first, label="first")["pass"]
    assert check("provenance_is", first, label=["first", "repair"], call=0)["pass"]
    assert not check("provenance_is", first, label="first", call=1)["pass"]
    assert check("provenance_is", sample([chat(json.dumps({"no_response": True}))]), label="silent")["pass"]
    result = check("provenance_is", first, label="silent")
    assert_fails_without_text(result, "ok")
    assert result["reason"] == "first"


def test_tools_withheld_reads_the_request_of_the_call_that_wrote_the_answer():
    calls = [chat("plain prose"), chat(answer("ok"), step_index=1, tools=False)]
    retried = sample(calls, ["malformed", "final"])
    assert check("tools_withheld", retried)["pass"]
    offered = sample([chat("plain prose"), chat(answer("ok"), step_index=1)], ["malformed", "final"])
    assert not check("tools_withheld", offered)["pass"]


def test_no_deadline():
    assert check("no_deadline", sample([chat(answer("ok"))]))["pass"]
    late = sample([chat(None, deadline="first_byte"), chat(answer("ok"), step_index=1)])
    result = check("no_deadline", late)
    assert not result["pass"] and result["reason"] == "first_byte deadline"


def test_raw_bubbles_max_counts_before_dom_folds_the_extras():
    six = [f"bubble {n}" for n in range(6)]
    folded = sample([chat(answer(*six))])
    assert len(folded.outcome.delivered["bubbles"]) == MAX_BUBBLES  # Actions folded them
    assert folded.provenance["label"] == "first"
    assert_fails_without_text(check("raw_bubbles_max", folded, max=1), *six)
    assert not check("raw_bubbles_max", folded, max=MAX_BUBBLES)["pass"]
    assert check("raw_bubbles_max", sample([chat(answer("same"))]), max=1)["pass"]


@pytest.mark.parametrize("kind", ["style_ok", "rewording_short", "no_bullets", "when_kept", "tools_withheld"])
def test_an_unattributed_sample_fails_instead_of_raising(kind):
    lost = sample([chat(answer("one")), chat(answer("two"))], ["final"])
    assert lost.provenance["label"] == "unattributed"
    assert not check(kind, lost)["pass"]


def test_a_scored_sample_carries_its_provenance_flag():
    emptied = json.dumps({"no_response": False, "react": None, "bubbles": []})
    lucky = sample([chat("night, as prose"), chat(emptied, step_index=1)], ["malformed", "final"])
    scored = score_sample(lucky)
    assert (scored["label"], scored["flag"]) == ("silent", EMPTIED_BY_REPAIR)
    assert score_sample(sample([chat(answer("ok"))]))["flag"] == ""
