"""The `composed` driver (dom/bench/drivers/composed.py) reaches the model through each production entry point, offline:
the request holds the module's own note, the caller is on the recorded stack, no effort is sent (background work at
auto sends none), what Dom delivered is attributed to the model's answer, and an answer only in prose is Dom's
stand-in, which fails `global.model-answered`."""

from __future__ import annotations

import pytest

from bench_case_helper import PROSE, case_by_id, scripted_settings
from dom import assistant, follow_ups, openers, pass_on, scheduled_send, think_more, world
from dom.bench.capture import run_case
from dom.bench.cases import Reply
from dom.bench.checks.core import Sample, score_sample
from dom.bench.provenance import ANSWERED

OPENER = "composed.opener-nothing"
BRIEF = "composed.morning-brief"


def text_of(value) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return "\n".join(text_of(inner) for inner in value.values())
    if isinstance(value, list):
        return "\n".join(text_of(inner) for inner in value)
    return ""


def callers(call: dict) -> set[tuple[str, str]]:
    return {(path, name) for path, name, _ in call["frames"]}


def answered(case, calls, outcome) -> dict:
    result = score_sample(Sample(case, "0-0", calls, outcome))
    return next(check for check in result["checks"] if check["id"] == "global.model-answered")


async def test_the_opener_asks_through_openers_maybe_and_chooses_silence(tmp_path, bench_template):
    case = case_by_id(OPENER)
    calls, outcome = await run_case(case, 0, scripted_settings(tmp_path, bench_template))
    assert len(calls) == 1
    first = calls[0]
    assert openers.NOTE in text_of(first["request"])
    assert ("dom/openers.py", "Openers._maybe") in callers(first)
    assert first["kind"] == "chat" and "reasoning_effort" not in first["request"]
    assert outcome.provenance["label"] == "silent" and outcome.delivered is None and not outcome.sent
    assert answered(case, calls, outcome)["pass"]


async def test_an_opener_in_prose_twice_is_a_stand_in(tmp_path, bench_template):
    case = case_by_id(OPENER)
    settings = scripted_settings(tmp_path, bench_template, replies=[Reply(content=PROSE)] * 2)
    calls, outcome = await run_case(case, 0, settings)
    assert len(calls) == 2 and "no answer" in outcome.steps
    assert outcome.provenance["label"] == "stand-in" and outcome.delivered is None
    check = answered(case, calls, outcome)
    assert (check["pass"], check["reason"]) == (False, "stand-in")


async def test_the_morning_plan_is_composed_and_delivered_as_the_assistant_sends_it(tmp_path, bench_template):
    case = case_by_id(BRIEF)
    calls, outcome = await run_case(case, 0, scripted_settings(tmp_path, bench_template))
    assert len(calls) == 1
    first = calls[0]
    request = text_of(first["request"])
    assert assistant.INSTRUCTIONS["morning"] in request and assistant.FORMAT in request
    assert {("dom/assistant.py", "Assistant._send"), ("dom/scheduled_send.py", "compose_and_deliver")} <= callers(first)
    assert first["kind"] == "assistant" and "reasoning_effort" not in first["request"]
    assert first["trace"] is not None  # the plan's own trace is the sample's: its calls and steps are read
    assert outcome.provenance["label"] == "first"
    assert [item["text"] for item in outcome.sent] == [outcome.delivered["bubbles"][0]["text"]]
    assert answered(case, calls, outcome)["pass"]


async def test_a_morning_plan_in_prose_twice_is_a_stand_in(tmp_path, bench_template):
    case = case_by_id(BRIEF)
    settings = scripted_settings(tmp_path, bench_template, replies=[Reply(content=PROSE)] * 2)
    calls, outcome = await run_case(case, 0, settings)
    assert len(calls) == 2 and not outcome.sent
    assert outcome.provenance["label"] == "stand-in"
    assert not answered(case, calls, outcome)["pass"]


# ---- the full composed entry points (spec §6.1) --------------------------------------------------------------------

FULL = [  # (case, words of the module's own note in the request, the caller on the stack, an effort sent)
    ("composed.opener-checkin", ["is due for a gentle check-in", "<goal_checkin>"], ("dom/openers.py", "Openers._maybe"),
     False),
    ("composed.follow-up", [follow_ups.SEND_NOTE.split("{")[0]], ("dom/follow_ups.py", "FollowUps._send"), False),
    ("composed.pass-on-news", [pass_on.SEND_NOTE.split("{")[0], world.NEWS_NOTE], ("dom/pass_on.py", "PassOn._card"),
     False),
    ("composed.second-look-fix", [think_more.MORE_NOTE], ("dom/think_more.py", "ThinkMore._think"), True),
    ("composed.scheduled-job", [scheduled_send.PROCESS_INSTRUCTION], ("dom/scheduled_send.py", "compose_and_deliver"),
     False),
    ("composed.noticing-act", ['tapped "Let\'s do it" on something you noticed'],
     ("dom/noticings.py", "Noticings._act_in_chat"), False),
]


@pytest.mark.parametrize(("case_id", "words", "caller", "effort"), FULL, ids=[row[0] for row in FULL])
async def test_each_full_entry_point_sends_its_own_note_from_its_caller(case_id, words, caller, effort, tmp_path,
                                                                        bench_template):
    case = case_by_id(case_id)
    calls, outcome = await run_case(case, 0, scripted_settings(tmp_path, bench_template))
    first = next(call for call in calls if caller in callers(call))
    request = text_of(first["request"])
    for part in words:
        assert part in request
    assert ("reasoning_effort" in first["request"]) is effort  # only the second look thinks (deep)
    assert outcome.provenance["label"] in ANSWERED and outcome.delivered is not None  # what went out is the model's
    assert answered(case, calls, outcome)["pass"]
