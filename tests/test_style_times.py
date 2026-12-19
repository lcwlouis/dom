"""A shorter answer must preserve the original schedule even without tool receipts."""

import pytest

from dom.agent import run_turn
from test_agent import Script, ctx_for, env, make_client, reply, said, turn_style  # noqa: F401

DETAILS = (
    "You still have lots of room in the schedule, so there is no reason to take the early bus. "
    "The two things to keep in mind are the studio tour on Thu 11:15 and the ferry on Sun 8:00."
)


@pytest.mark.parametrize("short", [
    "Tour Thu 11:15, ferry later.",
    "Tour Thu 11:15, ferry Sun 8:30.",
    "Tour Sun 8:00, ferry Thu 11:15.",
    "Tour Thu 11:15, ferry Sun 8:00, dinner 9pm.",
    "Tour Thu 11:15, ferry Sun 8:00 pm.",
])
async def test_style_retry_cannot_change_times_even_when_no_tool_ran(env, short):
    script = Script(reply(said(DETAILS)), reply(said(short)))
    actions = await run_turn(make_client(script), [{"role": "user", "content": "when?"}], [], ctx_for(env),
                             style=turn_style())
    assert len(script.requests) == 2
    assert [bubble.text for bubble in actions.bubbles] == [DETAILS]


async def test_shorter_answer_with_the_same_schedule_still_wins(env):
    short = "Tour Thu 11:15, ferry Sun 8:00."
    script = Script(reply(said(DETAILS)), reply(said(short)))
    actions = await run_turn(make_client(script), [{"role": "user", "content": "when?"}], [], ctx_for(env),
                             style=turn_style())
    assert len(script.requests) == 2
    assert [bubble.text for bubble in actions.bubbles] == [short]


@pytest.mark.parametrize(("original", "short"), [
    ("Tour tomorrow morning.", "Tour tomorrow evening."),
    ("Tour Thu 11:15, then a briefing also at Thu 11:15.", "Tour Thu 11:15."),
    ("No reservations yet.", "Tour Friday."),
])
async def test_rewording_preserves_dayparts_and_repeat_mentions(env, original, short):
    long = DETAILS.split("The two things")[0] + original
    script = Script(reply(said(long)), reply(said(short)))
    actions = await run_turn(make_client(script), [{"role": "user", "content": "when?"}], [], ctx_for(env),
                             style=turn_style())
    assert len(script.requests) == 2
    assert [bubble.text for bubble in actions.bubbles] == [long]
