"""The chat section's cases hold their controls offline (tests/bench_case_helper.py)."""

import pytest

from bench_case_helper import case_by_id, check_case, scripted_settings, section_ids
from dom.bench.capture import run_case
from dom.bench.cases import Reply
from dom.bench.checks.core import Sample, score_sample
from dom.bench.world import window_lines
from dom.config import Config
from dom.window import DEFAULT_FIXED, FRAMING_BYTES


@pytest.mark.parametrize("case_id", section_ids("chat"))
async def test_case_holds_its_controls(case_id, tmp_path, bench_template):
    await check_case(case_id, tmp_path, bench_template)


async def test_a_private_answer_stays_private_through_a_promise_repair(tmp_path, bench_template):
    case = case_by_id("chat.group-private-answer")
    replies = [
        Reply(content='{"private":true,"bubbles":["I will keep an eye on it and let you know if it changes."]}'),
        Reply(content='{"bubbles":["Keep it short and give a date for the next update."]}'),
    ]
    calls, outcome = await run_case(case, 0, scripted_settings(tmp_path, bench_template, replies=replies))
    assert "Private audience retained" in outcome.steps
    assert outcome.delivered["private"] is True
    assert outcome.provenance["label"] == "edited" and outcome.provenance["bubbles_from"] == 1
    checks = score_sample(Sample(case, "0-0", calls, outcome))["checks"]
    assert not [check["id"] for check in checks if not check["pass"]]


def test_the_long_window_is_long_never_trims_and_holds_its_needle_in_the_middle():
    case = case_by_id("chat.owner-long-window")
    lines = window_lines(case)
    # dom.window's own estimate (a token per three bytes, plus the markup and the prompt's fixed part before a real
    # prompt is measured) stays under the budget a trim starts at, so the needle is never trimmed or held for a pass
    estimate = DEFAULT_FIXED + sum(-(-(FRAMING_BYTES + len(line.text.encode())) // 3) for line in lines)
    assert 0.8 * Config.model_fields["window_budget_tokens"].default < estimate
    assert estimate < Config.model_fields["window_budget_tokens"].default - 1000
    assert len(lines) < Config.model_fields["window_size"].default
    needle = next(index for index, line in enumerate(lines) if case.prompt_has[0] in line.text)
    assert 0.4 < needle / len(lines) < 0.6
    assert lines[-1] == case.message
