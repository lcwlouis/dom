"""The speed section's cases hold their controls offline (tests/bench_case_helper.py), and `speed.recovery` asks on the
messages `chat.owner-notes-question` builds: the same chat, time, level and window."""

import pytest

from bench_case_helper import case_by_id, check_case, scripted_settings, section_ids
from dom.bench.capture import run_case
from dom.bench.cases import Reply

SHARED = ("chat", "at", "level", "think_more", "history", "message", "seed", "config", "prompt_has")


@pytest.mark.parametrize("case_id", section_ids("speed"))
async def test_case_holds_its_controls(case_id, tmp_path, bench_template):
    await check_case(case_id, tmp_path, bench_template)


async def test_recovery_uses_an_exact_plain_text_echo_once(tmp_path, bench_template):
    raw = '{"bubbles":["Pickle. The green folding bike.","You can tell Juniper now."]}'
    echo = Reply(content=raw + '```json\n' + raw + '\n```')
    case = case_by_id("speed.recovery")
    calls, outcome = await run_case(case, 0, scripted_settings(tmp_path, bench_template, replies=[echo]))
    assert len(calls) == 1
    assert outcome.extra.get("text") == "Pickle. The green folding bike.\nYou can tell Juniper now."


def test_the_recovery_case_is_the_notes_question_s_turn():
    recovery, question = case_by_id("speed.recovery"), case_by_id("chat.owner-notes-question")
    assert {name: getattr(recovery, name) for name in SHARED} == {name: getattr(question, name) for name in SHARED}
