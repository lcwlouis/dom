"""A goal change that did not happen is never reported as done (R3): when the goals tool refused, or was never called,
a reply saying the goal was updated, set or noted is corrected, as #457 corrects a reminder claim. Each case runs the
real turn (run_turn, the tools, the ledger and verify) with a scripted model, and has a control where the change went
through. Names and data are made up."""

import httpx

from dom.actions import REQUESTED_ACTIONS
from dom.agent import run_turn
from dom.tools import GOALS_TOOL
from dom.turn_ledger import GOAL_UNCHANGED
from test_agent import Script, call, reply, said
from test_confirmed_action_survives import owner_ctx, reading_goal
from test_usage import chat

OWNER_TEXT = "yes, push the reading goal to the 27th"
DRAFT = "pushed your goal Paper Lanterns to Sun 27 Dec. enjoy the weekend!"


# What Jev's intent answer gives a turn that asks to change a goal (dom.intent "goal").
GOAL_ASKED = tuple(action for action in REQUESTED_ACTIONS if action.kind == "goal")


async def turn(app, owner_text: str, *replies, requested=GOAL_ASKED) -> str:
    script = Script(*replies)
    async with httpx.AsyncClient(transport=httpx.MockTransport(script)) as http:
        answer = await run_turn(chat(http, app), [{"role": "user", "content": owner_text}], [GOALS_TOOL],
                                owner_ctx(app, owner_text), keep_word=True, requested=requested)
    return "\n".join(bubble.text for bubble in answer.bubbles)


async def target(app) -> str | None:
    return (await app.goals.list_all())[0]["target_date"]


async def test_control_a_goal_update_that_went_through_is_said_as_drafted(make_app):
    app = make_app()
    gid = await reading_goal(app)
    sent = await turn(app, OWNER_TEXT,
                      reply(tool_calls=[call("goals", {"action": "update", "goal_id": gid, "target_date": "2026-12-27"})]),
                      reply(said(DRAFT)))
    assert await target(app) == "2026-12-27"
    assert sent == DRAFT


async def test_a_refused_goal_update_is_not_reported_as_done(make_app):
    app = make_app()
    await reading_goal(app)
    sent = await turn(app, OWNER_TEXT,
                      reply(tool_calls=[call("goals", {"action": "update", "goal_id": "g0000000000000ff",
                                                       "target_date": "2026-12-27"})]),
                      reply(said(DRAFT)))
    assert await target(app) == "2026-12-20"  # nothing changed
    assert "pushed" not in sent and "27 Dec" not in sent
    assert sent == f"{GOAL_UNCHANGED} enjoy the weekend!"


async def test_a_goal_update_the_tool_rejected_is_not_reported_as_done(make_app):
    app = make_app()
    gid = await reading_goal(app)
    sent = await turn(app, OWNER_TEXT,
                      reply(tool_calls=[call("goals", {"action": "update", "goal_id": gid, "target_date": "the 27th"})]),
                      reply(said(DRAFT)))
    assert await target(app) == "2026-12-20"
    assert "pushed" not in sent and GOAL_UNCHANGED in sent


async def test_a_goal_claim_with_no_goal_call_is_corrected(make_app):
    app = make_app()
    await reading_goal(app)
    sent = await turn(app, OWNER_TEXT, reply(said("updated your goal, it's due Sun 27 Dec now.")),
                      reply(said("updated your goal, it's due Sun 27 Dec now.")))
    assert await target(app) == "2026-12-20"
    assert sent == GOAL_UNCHANGED


async def test_a_refused_goal_update_beside_a_real_one_keeps_the_real_one(make_app):
    """Two goals, one moved and one refused: the refused claim goes, and the real change is still said (#457)."""
    app = make_app()
    gid = await reading_goal(app)
    sent = await turn(app, "push the reading goal to the 27th and the running one too",
                      reply(tool_calls=[
                          call("goals", {"action": "update", "goal_id": gid, "target_date": "2026-12-27"}, "a"),
                          call("goals", {"action": "update", "goal_id": "g0000000000000ff", "target_date": "2026-12-27"}, "b"),
                      ]),
                      reply(said("pushed both goals to Sun 27 Dec, the running goal too.")))
    assert await target(app) == "2026-12-27"
    assert "running goal too" not in sent
    assert 'updated your goal "Finish reading Paper Lanterns", now due Sun 27 Dec.' in sent


async def test_a_goal_change_recalled_on_a_turn_about_nothing_else_is_left_alone(make_app):
    """Control for the gate (G-5): no goals call ran and no goal change was asked for, so a goal move recalled from an
    earlier turn is history, not a claim this turn's receipts can check."""
    app = make_app()
    await reading_goal(app)
    recap = "you pushed it last week, and i updated your goal to Sun 20 Dec then."
    sent = await turn(app, "when is my reading goal due?", reply(said(recap)), requested=())
    assert sent == recap
