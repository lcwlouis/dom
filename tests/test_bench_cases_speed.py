"""The speed section's cases hold their controls offline (tests/bench_case_helper.py), and `speed.recovery` asks on the
messages `chat.owner-notes-question` builds: the same chat, time, level and window."""

import pytest

from bench_case_helper import case_by_id, check_case, section_ids

SHARED = ("chat", "at", "level", "think_more", "history", "message", "seed", "config", "prompt_has")


@pytest.mark.parametrize("case_id", section_ids("speed"))
async def test_case_holds_its_controls(case_id, tmp_path, bench_template):
    await check_case(case_id, tmp_path, bench_template)


def test_the_recovery_case_is_the_notes_question_s_turn():
    recovery, question = case_by_id("speed.recovery"), case_by_id("chat.owner-notes-question")
    assert {name: getattr(recovery, name) for name in SHARED} == {name: getattr(question, name) for name in SHARED}
