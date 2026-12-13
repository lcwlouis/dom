"""A goal change that did not happen is never reported as done (R3): when the goals tool refused, or was never called,
a reply saying the goal was updated, set or noted is corrected, as #457 corrects a reminder claim. Each case runs the
real turn (run_turn, the tools, the ledger and verify) with a scripted model, and has a control where the change went
through. Names and data are made up."""

import json

import httpx
import pytest

from dom.actions import REQUESTED_ACTIONS
from dom.agent import run_turn
from dom.tools import GOALS_TOOL, REMIND_TOOL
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


# ---- contextual claims, read by Jev (R3), and progress talk that stands (S8) --------------------------------------

REFUSED_MOVE = reply(tool_calls=[call("goals", {"action": "update", "goal_id": "g0000000000000ff",
                                                 "target_date": "2026-12-27"})])


class SentenceJev:
    """Jev reading each draft sentence it is given: "changed" where the sentence holds one of `changed`, else "other"."""

    def __init__(self, *changed: str):
        self.changed = changed
        self.read: list[str] = []

    async def decide(self, state, questions):
        draft = json.loads(state)["draft"].splitlines()
        out = {}
        for key in questions:
            n = int(key.rsplit("_", 1)[1])
            sentence = draft[n].split(": ", 1)[1]
            self.read.append(sentence)
            out[key] = {"type": "choice", "confidence": 0.9,
                        "choice": "changed" if any(words in sentence for words in self.changed) else "other"}
        return out


async def test_a_refused_move_said_with_a_pronoun_is_corrected(make_app):
    app = make_app()
    await reading_goal(app)
    app.dispatch.jev = SentenceJev()  # code alone is sure: "pushed it to" leads its clause, and nothing changed
    sent = await turn(app, OWNER_TEXT, REFUSED_MOVE, reply(said("pushed it to Sun 27 Dec. enjoy the weekend!")))
    assert await target(app) == "2026-12-20"
    assert sent == f"{GOAL_UNCHANGED} enjoy the weekend!"


async def test_control_the_same_pronoun_claim_stands_when_the_move_went_through(make_app):
    app = make_app()
    gid = await reading_goal(app)
    app.dispatch.jev = SentenceJev("pushed it")
    sent = await turn(app, OWNER_TEXT,
                      reply(tool_calls=[call("goals", {"action": "update", "goal_id": gid, "target_date": "2026-12-27"})]),
                      reply(said("pushed it to Sun 27 Dec. enjoy the weekend!")))
    assert await target(app) == "2026-12-27"
    assert sent == "pushed it to Sun 27 Dec. enjoy the weekend!"
    assert app.dispatch.jev.read == []  # a goal changed and none was refused: nothing for Jev to read


async def test_a_refused_move_said_as_how_the_goal_stands_is_corrected(make_app):
    app = make_app()
    await reading_goal(app)
    app.dispatch.jev = SentenceJev("now due Sun 27 Dec")
    sent = await turn(app, OWNER_TEXT, REFUSED_MOVE, reply(said("Paper Lanterns is now due Sun 27 Dec.")))
    assert await target(app) == "2026-12-20"
    assert sent == GOAL_UNCHANGED


async def test_without_jev_a_refused_moves_own_date_fails_closed(make_app):
    app = make_app()
    await reading_goal(app)
    app.dispatch.jev = None
    sent = await turn(app, OWNER_TEXT, REFUSED_MOVE, reply(said("Paper Lanterns is now due Sun 27 Dec.")))
    assert sent == GOAL_UNCHANGED


async def test_control_a_recap_and_an_unrelated_date_stand_beside_a_refused_move(make_app):
    """The paired controls for R3: on the same refused turn, a sentence saying how the goal stood and one giving
    another date are read as "other" by Jev and stand."""
    app = make_app()
    await reading_goal(app)
    app.dispatch.jev = SentenceJev("now due Sun 27 Dec")
    draft = "it's still due Sun 20 Dec for now. your dentist is on Mon 28 Dec."
    sent = await turn(app, OWNER_TEXT, REFUSED_MOVE, reply(said(draft)))
    assert sent == draft
    assert app.dispatch.jev.read == ["it's still due Sun 20 Dec for now.", "your dentist is on Mon 28 Dec."]


async def test_the_goal_claim_check_asks_jev_nothing_outside_the_owners_dm(make_app):
    """The owner-DM gate: a turn elsewhere never sends this turn's receipts to Jev for a goal claim."""
    import dataclasses

    app = make_app()
    await reading_goal(app)
    jev = app.dispatch.jev = SentenceJev("now due Sun 27 Dec")
    script = Script(REFUSED_MOVE, reply(said("Paper Lanterns is now due Sun 27 Dec.")))
    group = dataclasses.replace(owner_ctx(app, OWNER_TEXT), scope="group")
    async with httpx.AsyncClient(transport=httpx.MockTransport(script)) as http:
        await run_turn(chat(http, app), [{"role": "user", "content": OWNER_TEXT}], [GOALS_TOOL], group,
                       keep_word=True, requested=GOAL_ASKED)
    assert jev.read == []


async def test_progress_talk_on_a_goal_turn_stands(make_app):
    """S8: on a goal turn with no change, sentences about progress, or how a goal was set, aren't claims of a change."""
    app = make_app()
    await reading_goal(app)
    draft = ("nice, 50 pages done toward your goal! you've made great progress on your goal. "
             "your goal was set for Sun 20 Dec.")
    jev = SentenceJev("pushed")
    for app.dispatch.jev in (jev, None):
        sent = await turn(app, "read 50 pages today, maybe push my goal?", reply(said(draft)))
        assert sent == draft
    assert len(jev.read) == 3  # each was read, and none said a change


async def test_a_check_in_set_on_a_goal_counts_as_a_goal_change(make_app):
    """S7: a reminder set on a goal changes the goal too, so "added a check-in to your goal" is true."""
    app = make_app()
    gid = await reading_goal(app)
    app.dispatch.jev = SentenceJev()
    script = Script(reply(tool_calls=[call("remind", {"action": "create", "text": "read 20 pages",
                                                      "when": "2026-12-14T19:00:00", "goal_id": gid})]),
                    reply(said("added a check-in to your goal.")))
    async with httpx.AsyncClient(transport=httpx.MockTransport(script)) as http:
        answer = await run_turn(chat(http, app), [{"role": "user", "content": "add a check-in to my reading goal"}],
                                [GOALS_TOOL, REMIND_TOOL], owner_ctx(app, "add a check-in to my reading goal"),
                                keep_word=True, requested=GOAL_ASKED)
    sent = "\n".join(bubble.text for bubble in answer.bubbles)
    assert GOAL_UNCHANGED not in sent
    assert "check-in" in sent


@pytest.mark.parametrize("draft", [
    "Made good progress today, nice work!",
    "Moved on to chapter 4, I see.",
    "Added 20 pages to your streak",
    "Cleared chapter 3 already!",
    "Changed my mind, the 27th is too tight",
])
async def test_progress_and_talk_with_a_change_verb_first_stand_beside_a_refused_move(make_app, draft):
    """A change verb leading its clause is no claim of a goal change unless it acts on the goal or a date: these are
    Jev's to read, and it reads them as talk. The paired control is `…refused_move_said_with_a_pronoun_is_corrected`."""
    app = make_app()
    await reading_goal(app)
    jev = app.dispatch.jev = SentenceJev()
    sent = await turn(app, OWNER_TEXT, REFUSED_MOVE, reply(said(draft)))
    assert sent == draft
    assert jev.read == [draft]


async def check_in(app, gid: str) -> str:
    made = await REMIND_TOOL.handler({"action": "create", "text": "read 20 pages", "when": "2026-12-14T19:00:00",
                                      "goal_id": gid}, owner_ctx(app, "add a check-in to my reading goal"))
    return json.loads(made)["id"]


async def remind_turn(app, owner_text: str, *replies) -> str:
    script = Script(*replies)
    async with httpx.AsyncClient(transport=httpx.MockTransport(script)) as http:
        answer = await run_turn(chat(http, app), [{"role": "user", "content": owner_text}], [GOALS_TOOL, REMIND_TOOL],
                                owner_ctx(app, owner_text), keep_word=True, requested=GOAL_ASKED)
    return "\n".join(bubble.text for bubble in answer.bubbles)


@pytest.mark.parametrize(("args", "owner_text", "draft"), [
    ({"action": "update", "when": "2026-12-14T20:00:00"}, "move my reading goal check-in to 8pm",
     "moved your goal check-in to 8pm."),
    ({"action": "cancel"}, "cancel my reading goal check-in", "cleared your goal check-in."),
])
async def test_a_goal_check_in_moved_or_cancelled_counts_as_a_goal_change(make_app, args, owner_text, draft):
    """S7 for update and cancel: their receipts carry the goal the reminder is a check-in for."""
    app = make_app()
    gid = await reading_goal(app)
    ref = await check_in(app, gid)
    app.dispatch.jev = SentenceJev()
    sent = await remind_turn(app, owner_text, reply(tool_calls=[call("remind", {**args, "id": ref})]), reply(said(draft)))
    assert sent == draft


async def test_control_a_goal_check_in_move_that_was_refused_is_corrected(make_app):
    app = make_app()
    gid = await reading_goal(app)
    await check_in(app, gid)
    app.dispatch.jev = SentenceJev()
    sent = await remind_turn(app, "move my reading goal check-in to 8pm",
                             reply(tool_calls=[call("remind", {"action": "update", "id": "r00000000000000ff",
                                                               "when": "2026-12-14T20:00:00"})]),
                             reply(said("moved your goal check-in to 8pm.")))
    assert sent != "moved your goal check-in to 8pm."


# ---- a refused move whose own date never parsed, with no answer from Jev ---------------------------------------------

UNPARSED_MOVE = "the 27th"


class TimedOutJev:
    async def decide(self, state, questions):
        raise TimeoutError


async def unparsed_move_turn(app, draft: str) -> str:
    gid = await reading_goal(app)
    return await turn(app, OWNER_TEXT,
                      reply(tool_calls=[call("goals", {"action": "update", "goal_id": gid, "target_date": UNPARSED_MOVE})]),
                      reply(said(draft)))


@pytest.mark.parametrize("jev", [None, TimedOutJev()], ids=["no-jev", "jev-timed-out"])
async def test_a_refused_move_with_an_unparsed_date_said_as_now_due_fails_closed(make_app, jev):
    app = make_app()
    app.dispatch.jev = jev
    sent = await unparsed_move_turn(app, "Paper Lanterns is now due Sun 27 Dec.")
    assert await target(app) == "2026-12-20"
    assert sent == GOAL_UNCHANGED


@pytest.mark.parametrize("jev", [None, TimedOutJev()], ids=["no-jev", "jev-timed-out"])
@pytest.mark.parametrize("draft", [
    "Paper Lanterns is still due Sun 20 Dec.",  # a recap of the real date
    "so it's now due Sun 20 Dec, same as before.",  # the stored target, even in the words of a change
    "your dentist is on Mon 28 Dec.",  # an unrelated date
    "nice, 50 pages done toward your goal!",  # progress talk
])
async def test_control_a_recap_an_unrelated_date_and_progress_stand_beside_an_unparsed_move(make_app, jev, draft):
    app = make_app()
    app.dispatch.jev = jev
    assert await unparsed_move_turn(app, draft) == draft


# ---- the same, with another goal standing on the refused move's date -------------------------------------------------

async def two_goal_turn(app, draft: str) -> str:
    """The owner also has "Run a 5k" due on the 27th: its date is never borrowed for the reading goal's recap."""
    await GOALS_TOOL.handler({"action": "create", "text": "Run a 5k", "target_date": "2026-12-27"}, owner_ctx(app))
    return await unparsed_move_turn(app, draft)


@pytest.mark.parametrize("jev", [None, TimedOutJev()], ids=["no-jev", "jev-timed-out"])
async def test_another_goals_date_never_lets_a_false_now_due_stand(make_app, jev):
    app = make_app()
    app.dispatch.jev = jev
    sent = await two_goal_turn(app, "Paper Lanterns is now due Sun 27 Dec.")
    assert sorted(goal["target_date"] for goal in await app.goals.list_all()) == ["2026-12-20", "2026-12-27"]
    assert sent == GOAL_UNCHANGED


@pytest.mark.parametrize("jev", [None, TimedOutJev()], ids=["no-jev", "jev-timed-out"])
async def test_control_the_refused_goals_own_date_stands_beside_another_goal(make_app, jev):
    app = make_app()
    app.dispatch.jev = jev
    draft = "so it's now due Sun 20 Dec, same as before."
    assert await two_goal_turn(app, draft) == draft
