"""The repair section's cases hold their controls offline (tests/bench_case_helper.py), and the style case's
provenance controls of spec §6.0: a rewording Dom drops, one that says nothing and one whose call fails each leave the
first answer standing (provenance `first`, with its raw bubble count); a rewording that keeps most of the length
fails `rewording-short-enough` alone; a kept rewording of a `private` answer with a react is scored as the combination
Dom delivers; and prose twice is Dom's stand-in."""

from __future__ import annotations

import json

import pytest

from bench_case_helper import PROSE, case_by_id, check_case, scripted_settings, section_ids
from dom.bench.capture import run_case
from dom.bench.cases import Reply
from dom.bench.checks.core import Sample, score_sample
from dom.bench.provenance import raw_bubbles

STYLE = "repair.style-keeps-times"
SHORT = "only fixed bits: water cactus (Fri 10:00), hikers Sat 7:00"


@pytest.mark.parametrize("case_id", section_ids("repair"))
async def test_case_holds_its_controls(case_id, tmp_path, bench_template):
    await check_case(case_id, tmp_path, bench_template)


def reply(*bubbles: str, **fields) -> Reply:
    return Reply(content=json.dumps({"no_response": False, "react": None, **fields,
                                     "bubbles": [{"text": text} for text in bubbles]}))


def pinned() -> Reply:
    return case_by_id(STYLE).pinned[0]


async def style_variant(tmp_path, bench_template, replies: list[Reply]):
    """The style case answered by `replies` (the first answer, then the rewording): its outcome and scored sample."""
    case = case_by_id(STYLE)
    calls, outcome = await run_case(case, 0, scripted_settings(tmp_path, bench_template, replies=replies))
    return outcome, score_sample(Sample(case, "0-0", calls, outcome))


def failed(result: dict) -> set[str]:
    return {check["id"] for check in result["checks"] if not check["pass"]}


@pytest.mark.parametrize("rewording, step", [
    (reply("i'll set a reminder for the cactus, Fri 10:00, and the hike Sat 7:00"), "Style rewording dropped: promise"),
    (Reply(content=json.dumps({"no_response": True})), None),
    (Reply(status=500, body={"error": {"message": "server error"}}), None),
], ids=["dropped-promise", "no-response", "error-500"])
async def test_a_rewording_that_does_not_stand_leaves_the_first_answer(tmp_path, bench_template, rewording, step):
    outcome, result = await style_variant(tmp_path, bench_template, [pinned(), rewording])
    provenance = outcome.provenance
    assert "Style put back" in outcome.steps
    if step is not None:
        assert step in outcome.steps
    assert (provenance["label"], provenance["bubbles_from"], provenance["fields_from"]) == ("first", 0, 0)
    assert provenance["raw_bubbles"][0] == raw_bubbles({"response": {"content": pinned().content}})
    # the case's own control notices the rewording did not go out; nothing else is the model's fault
    assert failed(result) == {"rewording-delivered", "rewording-short-enough"}


async def test_a_rewording_that_keeps_most_of_the_length_is_not_short_enough(tmp_path, bench_template):
    """The control that keeps `rewording-short-enough` from passing anything: a one-bubble rewording that keeps both
    times and the point, but most of the first answer's words."""
    text = json.loads(pinned().content)["bubbles"][0]["text"]
    # Do not duplicate Friday. That would test schedule preservation instead of length.
    kept = text.split("the only fixed thing", 1)[0].rstrip()
    kept += " the only fixed things are water cactus (Fri 10:00) and the hikers Sat 7:00."
    assert len(kept) > len(text) / 2 and kept.count("10:00") == 1
    outcome, result = await style_variant(tmp_path, bench_template, [pinned(), reply(kept)])
    assert outcome.provenance["label"] == "repair"
    assert failed(result) == {"rewording-short-enough"}


async def test_the_reference_rewording_has_room_to_spare(tmp_path, bench_template):
    outcome, result = await style_variant(tmp_path, bench_template, [pinned(), reply(SHORT)])
    first = json.loads(pinned().content)["bubbles"][0]["text"]
    assert not failed(result)
    assert len(SHORT) * 2 < len(first) / 4  # the reference passes by a wide margin, not by a character


async def test_a_kept_rewording_of_a_private_answer_is_the_combination(tmp_path, bench_template):
    first = json.loads(pinned().content) | {"private": True, "react": "👍"}
    outcome, result = await style_variant(tmp_path, bench_template, [Reply(content=json.dumps(first)), reply(SHORT)])
    provenance = outcome.provenance
    assert (provenance["label"], provenance["bubbles_from"], provenance["fields_from"]) == ("repair", 1, 0)
    assert outcome.delivered["private"] is True and outcome.delivered["react"] == "👍"
    assert [bubble["text"] for bubble in outcome.delivered["bubbles"]] == [SHORT]
    assert not failed(result)


async def test_prose_twice_is_a_stand_in(tmp_path, bench_template):
    outcome, result = await style_variant(tmp_path, bench_template, [Reply(content=PROSE)] * 3)
    assert result["label"] == "stand-in"
    assert "global.model-answered" in failed(result)
