"""A confirmed action survives the claim check (R3 slice 1): when a draft reply carries a false clause in the same sentence
as the result of something Dom's tools really did, the false clause is still cut, and what was done is still said. Each
case runs the real turn (run_turn, the tools, the ledger and verify) with a scripted model. Names and data are made up."""

import json

import httpx
import pytest

from dom.agent import run_turn
from dom.tools import BETWEEN_CHATS, GOALS_TOOL, REMIND_TOOL, TurnCtx
from test_agent import Script, call, reply, said
from test_usage import chat
from tghelpers import OWNER


def owner_ctx(app, owner_text: str) -> TurnCtx:
    return TurnCtx("owner_dm", OWNER, OWNER, app.home, app.store, OWNER, app=app,
                   reminders=app.dispatch.reminders, owner_texts=(owner_text,))


async def turn(app, owner_text: str, tools, *replies) -> str:
    script = Script(*replies)
    async with httpx.AsyncClient(transport=httpx.MockTransport(script)) as http:
        answer = await run_turn(chat(http, app), [{"role": "user", "content": owner_text}], tools,
                                owner_ctx(app, owner_text), keep_word=True)
    assert script.responses == []
    return "\n".join(bubble.text for bubble in answer.bubbles)


async def reading_goal(app) -> str:
    ctx = owner_ctx(app, "")
    made = await GOALS_TOOL.handler({"action": "create", "text": "Finish reading Paper Lanterns",
                                     "target_date": "2026-12-20"}, ctx)
    return json.loads(made)["id"]


# ---- the lead case: a confirmed goal update and a false check-in clause --------------------------------------------


async def test_a_confirmed_goal_update_survives_a_false_check_in_clause(make_app):
    """R9 replay, day one: the owner confirmed a goal move; the draft said the check-in slid along too, which it did not
    (nothing is linked). The sentence was cut whole and only "enjoy the weekend" reached the owner."""
    app = make_app()
    gid = await reading_goal(app)
    owner = "yes, push the reading goal to the 27th"
    draft = "pushed Paper Lanterns to Sun 27 Dec and the check-in slid along with it. enjoy the weekend!"
    sent = await turn(app, owner, [GOALS_TOOL],
                      reply(tool_calls=[call("goals", {"action": "update", "goal_id": gid, "target_date": "2026-12-27"})]),
                      reply(said(draft)))
    goal = (await app.goals.list_all())[0]
    assert goal["target_date"] == "2026-12-27"  # it was applied
    assert "slid along" not in sent  # the false clause is still corrected
    assert "Finish reading Paper Lanterns" in sent and "27 Dec" in sent  # and the reply says the goal moved
    assert "check-in didn't move" in sent  # with what is true of the check-in
    assert sent.rstrip().endswith("enjoy the weekend!")


async def test_a_true_goal_update_reply_is_left_alone(make_app):
    """Control: nothing false, nothing added."""
    app = make_app()
    gid = await reading_goal(app)
    draft = "pushed Paper Lanterns to Sun 27 Dec. enjoy the weekend!"
    sent = await turn(app, "yes, push the reading goal to the 27th", [GOALS_TOOL],
                      reply(tool_calls=[call("goals", {"action": "update", "goal_id": gid, "target_date": "2026-12-27"})]),
                      reply(said(draft)))
    assert sent == draft


# ---- a reminder set, and a false "done" in the same sentence -------------------------------------------------------


async def test_a_reminder_set_survives_a_false_notes_claim(make_app):
    app = make_app()
    owner = "remind me to call the plumber at 5pm"
    draft = "set a reminder to call the plumber at 5pm and saved it to your notes too. talk later!"
    sent = await turn(app, owner, [REMIND_TOOL],
                      reply(tool_calls=[call("remind", {"action": "create", "text": "call the plumber",
                                                        "when": "2026-01-01T17:00"})]),
                      reply(said(draft)))
    assert len(await app.dispatch.reminders.active()) == 1
    assert "notes" not in sent
    assert '"call the plumber"' in sent and "17:00" in sent


async def test_a_reminder_set_alone_is_left_alone(make_app):
    app = make_app()
    draft = "set a reminder to call the plumber at 5pm. talk later!"
    sent = await turn(app, "remind me to call the plumber at 5pm", [REMIND_TOOL],
                      reply(tool_calls=[call("remind", {"action": "create", "text": "call the plumber",
                                                        "when": "2026-01-01T17:00"})]),
                      reply(said(draft)))
    assert sent == draft


# ---- a follow-up called off, and an unrelated false clause ---------------------------------------------------------


async def test_a_called_off_follow_up_survives_an_unrelated_false_clause(make_app):
    app = make_app()
    owner = "stop checking in on the pottery class thing"
    draft = "done, no more checking back on the pottery class, and i searched the kiln prices for you. later!"
    sent = await turn(app, owner, [BETWEEN_CHATS],
                      reply(tool_calls=[call("between_chats", {"action": "add", "effect": "never", "about": "follow_ups",
                                                               "description": "the pottery class"})]),
                      reply(said(draft)))
    assert "searched" not in sent
    assert "saved rule" in sent.lower() and "pottery class" in sent


@pytest.mark.parametrize("draft", [
    "done, i won't check back on the pottery class. later!",
    "saved a rule: no more checking back on the pottery class.",
])
async def test_a_called_off_follow_up_reply_is_left_alone(make_app, draft):
    app = make_app()
    sent = await turn(app, "stop checking in on the pottery class thing", [BETWEEN_CHATS],
                      reply(tool_calls=[call("between_chats", {"action": "add", "effect": "never", "about": "follow_ups",
                                                               "description": "the pottery class"})]),
                      reply(said(draft)))
    assert sent == draft
