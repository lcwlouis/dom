"""A confirmed action survives the claim check (R3 slice 1): when a draft reply carries a false clause in the same sentence
as the result of something Dom's tools really did, the false clause is still cut, and what was done is still said. Each
case runs the real turn (run_turn, the tools, the ledger and verify) with a scripted model. Names and data are made up."""

import json

import httpx
import pytest

from dom.actions import Actions, Bubble
from dom.agent import run_turn
from dom.tools import BETWEEN_CHATS, GOALS_TOOL, REMIND_TOOL, TurnCtx
from dom.turn_ledger import TurnLedger, verify
from test_agent import Script, call, reply, said
from test_usage import chat
from tghelpers import OWNER


def owner_ctx(app, owner_text: str = "please sort my goals and reminders") -> TurnCtx:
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
    ctx = owner_ctx(app)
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


# ---- review of #457: each check below fails if the code it tests is taken out ---------------------------------------

TOOLS = {"goals": GOALS_TOOL, "remind": REMIND_TOOL, "between_chats": BETWEEN_CHATS}
PLUMBER = ("remind", {"action": "create", "text": "call the plumber", "when": "2026-01-01T17:00"})
POTTERY = ("between_chats", {"action": "add", "effect": "never", "about": "follow_ups", "description": "the pottery class"})


async def ledger_of(app, *calls) -> TurnLedger:
    """Each (tool, args) run through the real tool, its result recorded as run_turn records it."""
    ctx, ledger = owner_ctx(app), TurnLedger()
    for n, (name, args) in enumerate(calls):
        result = await TOOLS[name].handler(args, ctx)
        ledger.record({"name": name, "arguments": json.dumps(args)}, result, (name, args.get("action", ""), n))
    return ledger


async def checked(app, draft: str, ledger: TurnLedger, owner: str = "ok") -> str:
    out = await verify(Actions(bubbles=[Bubble(text=draft)]), ledger, (), owner_ctx(app, owner), True)
    return "\n".join(bubble.text for bubble in out.bubbles)


def move(gid: str, day: str = "2026-12-27") -> tuple[str, dict]:
    return "goals", {"action": "update", "goal_id": gid, "target_date": day}


async def test_a_change_the_kept_text_names_with_its_value_gets_no_second_line(make_app):
    """Control beside a cut: the false clause is its own sentence, and what is left says the change with its time."""
    app = make_app()
    ledger = await ledger_of(app, PLUMBER)
    draft = "set a reminder to call the plumber at 5pm. saved it to your notes too."
    assert await checked(app, draft, ledger) == "set a reminder to call the plumber at 5pm."


async def test_a_goal_said_with_its_date_keeps_only_the_check_in_correction(make_app):
    app = make_app()
    gid = await reading_goal(app)
    ledger = await ledger_of(app, move(gid))
    draft = "pushed Paper Lanterns to Sun 27 Dec. the check-in slid along with it. enjoy the weekend!"
    assert await checked(app, draft, ledger) == (
        'pushed Paper Lanterns to Sun 27 Dec. the check-in for "Finish reading Paper Lanterns" didn\'t move. '
        "enjoy the weekend!")


@pytest.mark.parametrize(("kind", "draft", "line"), [
    ("goal", "pushed it to the 27th and the check-in slid along with it. happy reading!",
     'updated your goal "Finish reading Paper Lanterns", now due Sun 27 Dec.'),
    ("goal", "pushed it to the 27th and the check-in slid along with it. go finish your dinner!",
     'updated your goal "Finish reading Paper Lanterns", now due Sun 27 Dec.'),
    ("goal", "pushed it to the 27th and the check-in slid along with it. enjoy your book!",
     'updated your goal "Finish reading Paper Lanterns", now due Sun 27 Dec.'),
    ("plumber", "set it for 9pm. don't forget the plumber!", '"call the plumber"'),
    ("pottery", "done, and i searched the kiln prices. thanks for checking!", "saved rule"),
])
async def test_a_social_tail_sharing_a_word_never_swallows_the_change(make_app, kind, draft, line):
    app = make_app()
    if kind == "goal":
        ledger = await ledger_of(app, move(await reading_goal(app)))
    else:
        ledger = await ledger_of(app, PLUMBER if kind == "plumber" else POTTERY)
    sent = await checked(app, draft, ledger)
    assert line in sent.lower() if kind == "pottery" else line in sent
    if kind == "plumber":
        assert "17:00" in sent and "9pm" not in sent


class Judge:
    """A fake Jev answering every question with one choice and confidence."""

    def __init__(self, choice="told", confidence=0.9, error=None):
        self.choice, self.confidence, self.error, self.asked = choice, confidence, error, []

    async def decide(self, state, questions):
        self.asked.append((json.loads(state), questions))
        if self.error:
            raise self.error
        return {key: {"choice": self.choice, "confidence": self.confidence} for key in questions}


@pytest.mark.parametrize(("judge", "lined"), [
    (Judge("told", 0.9), False),  # Jev is sure the paraphrase says it
    (Judge("told", 0.6), True),  # not sure enough: a duplicate beats a loss
    (Judge("not_told", 0.95), True),
    (Judge(error=TimeoutError()), True),
    (None, True),  # no Jev
])
async def test_jev_decides_whether_a_paraphrase_already_tells_the_change(make_app, judge, lined):
    app = make_app()
    app.dispatch.jev = judge
    ledger = await ledger_of(app, PLUMBER)
    sent = await checked(app, "plumber's sorted for five. saved it to your notes too.", ledger)
    assert sent.startswith("plumber's sorted for five.") and "notes" not in sent
    assert ('"call the plumber"' in sent) is lined
    if judge is not None and judge.error is None:
        state, questions = judge.asked[-1]
        assert list(questions) == ["told_0"] and state["reply"] == "plumber's sorted for five."
        assert state["receipt"][0]["facts"]["text"] == "call the plumber"


async def test_a_reply_cut_whole_keeps_the_change_beside_the_fallback(make_app):
    app = make_app()
    ledger = await ledger_of(app, PLUMBER)
    sent = await checked(app, "set the plumber reminder and saved it to your notes.", ledger)
    assert "notes" in sent and '"call the plumber"' in sent and "17:00" in sent  # the notes denial, and the reminder


async def test_a_fallback_that_already_lists_the_change_does_not_list_it_twice(make_app):
    app = make_app()
    ledger = await ledger_of(app, PLUMBER)
    sent = await checked(app, "set the plumber reminder for 9pm.", ledger)
    assert sent.count('"call the plumber"') == 1 and "17:00" in sent


async def test_a_refused_change_is_never_reported_done(make_app):
    app = make_app()
    await reading_goal(app)
    ledger = await ledger_of(app, move("g" + "0" * 15))
    assert ledger.entries[0].outcome == "refused"
    sent = await checked(app, "pushed it to the 27th, and i searched the shops for you. later!", ledger)
    assert "goal" not in sent and "Paper Lanterns" not in sent and "27" not in sent


async def test_a_linked_check_in_that_moved_with_the_goal_is_said_and_never_denied(make_app):
    app = make_app()
    gid = await reading_goal(app)
    await REMIND_TOOL.handler({"action": "create", "when": "2026-12-19T20:00", "text": "Paper Lanterns check-in",
                               "goal_id": gid}, owner_ctx(app))
    ledger = await ledger_of(app, move(gid))
    assert ledger.entries[0].facts["reminders_moved"]
    sent = await checked(app, "pushed it along and the check-in slid along, and i searched the shops for you. enjoy!",
                         ledger)
    assert 'updated your goal "Finish reading Paper Lanterns"' in sent
    assert 'moved "Paper Lanterns check-in" to' in sent and "didn't move" not in sent


async def test_marking_a_goal_done_says_which_goal_never_a_tool_name(make_app):
    app = make_app()
    gid = await reading_goal(app)
    ledger = await ledger_of(app, ("goals", {"action": "set_status", "goal_id": gid, "status": "done"}))
    sent = await checked(app, "nice, marked it done and searched for your next book. well done!", ledger)
    assert 'marked your goal "Finish reading Paper Lanterns" done.' in sent
    assert "done: goals" not in sent and "set_status" not in sent


@pytest.mark.parametrize("action", ["note", "link_reminder", "unlink_reminder"])
async def test_every_goal_change_has_a_line_of_its_own(make_app, action):
    app = make_app()
    gid = await reading_goal(app)
    rid = json.loads(await REMIND_TOOL.handler({"action": "create", "when": "2026-12-19T20:00",
                                                "text": "Paper Lanterns check-in"}, owner_ctx(app)))["id"]
    calls = [("goals", {"action": "link_reminder", "goal_id": gid, "reminder_id": rid})] if action == "unlink_reminder" else []
    args = {"action": action, "goal_id": gid, **({"note": "halfway"} if action == "note" else {"reminder_id": rid})}
    ledger = await ledger_of(app, *calls, ("goals", args))
    sent = await checked(app, "sorted, and i searched for a bookmark for you. go!", ledger)
    assert '"Finish reading Paper Lanterns"' in sent and "done: goals" not in sent


async def test_an_update_that_kept_the_date_does_not_say_now_due(make_app):
    app = make_app()
    gid = await reading_goal(app)
    ledger = await ledger_of(app, ("goals", {"action": "update", "goal_id": gid, "text": "Finish Paper Lanterns"}))
    sent = await checked(app, "renamed it, and i searched for the sequel. go!", ledger)
    assert 'updated your goal "Finish Paper Lanterns".' in sent and "now due" not in sent


async def test_a_check_in_moved_by_a_reminder_update_after_the_goal_is_not_denied(make_app):
    app = make_app()
    gid = await reading_goal(app)
    rid = json.loads(await REMIND_TOOL.handler({"action": "create", "when": "2026-12-19T20:00",
                                                "text": "Paper Lanterns check-in"}, owner_ctx(app)))["id"]
    ledger = await ledger_of(app, move(gid), ("remind", {"action": "update", "id": rid, "when": "2026-12-26T20:00"}))
    sent = await checked(app, "pushed it to the 27th and the check-in slid along, and i searched the shops for you. "
                              "enjoy!", ledger)
    assert "didn't move" not in sent and 'moved "Paper Lanterns check-in"' in sent


async def test_the_same_goal_moved_twice_is_not_denied_its_check_in(make_app):
    """The first move moved the linked check-in; the second, to the same date, moved nothing more."""
    app = make_app()
    gid = await reading_goal(app)
    await REMIND_TOOL.handler({"action": "create", "when": "2026-12-19T20:00", "text": "Paper Lanterns check-in",
                               "goal_id": gid}, owner_ctx(app))
    ledger = await ledger_of(app, move(gid), move(gid))
    sent = await checked(app, "pushed it to the 27th and the check-in slid along, and i searched the shops for you. "
                              "enjoy!", ledger)
    assert "didn't move" not in sent


async def test_with_two_goals_moved_the_check_in_note_is_left_out(make_app):
    app = make_app()
    gid = await reading_goal(app)
    other = json.loads(await GOALS_TOOL.handler({"action": "create", "text": "Plant the bulbs",
                                                 "target_date": "2026-12-20"}, owner_ctx(app)))["id"]
    ledger = await ledger_of(app, move(gid), move(other))
    sent = await checked(app, "pushed both to the 27th and the check-in slid along with it. enjoy!", ledger)
    assert "didn't move" not in sent and "slid along" not in sent
    assert '"Finish reading Paper Lanterns"' in sent and '"Plant the bulbs"' in sent


# ---- re-check of #457 --------------------------------------------------------------------------------------------------


async def test_a_reminder_moved_to_another_day_at_the_same_time_needs_its_date(make_app):
    app = make_app()
    rid = json.loads(await REMIND_TOOL.handler({"action": "create", "text": "call the plumber",
                                                "when": "2026-01-02T17:00"}, owner_ctx(app)))["id"]
    ledger = await ledger_of(app, ("remind", {"action": "update", "id": rid, "when": "2026-01-09T17:00"}))
    sent = await checked(app, "moved it and saved it to your notes too. plumber still at 5pm!", ledger)
    assert 'moved "call the plumber" to' in sent and "9 Jan" in sent
    # control: the new date with its month, and the time, is said
    said_it = await checked(app, "plumber moved to 9 Jan at 5pm. saved it to your notes too.", ledger)
    assert said_it == "plumber moved to 9 Jan at 5pm."


async def test_a_bare_day_number_is_not_the_goal_s_new_date(make_app):
    app = make_app()
    ledger = await ledger_of(app, move(await reading_goal(app)))
    sent = await checked(app, "done, and i searched the shops. 27 pages of Lanterns left, go!", ledger)
    assert "now due Sun 27 Dec" in sent
    said_it = await checked(app, "Paper Lanterns is due 27 Dec now. i searched the shops too.", ledger)
    assert said_it == "Paper Lanterns is due 27 Dec now."


async def test_a_goal_moved_twice_is_said_once_as_it_ended(make_app):
    app = make_app()
    gid = await reading_goal(app)
    ledger = await ledger_of(app, move(gid, "2026-12-24"), move(gid, "2026-12-27"))
    sent = await checked(app, "done, and i searched the shops for you. go!", ledger)
    assert sent.count("updated your goal") == 1 and "now due Sun 27 Dec" in sent and "24 Dec" not in sent


async def test_a_rule_line_ends_its_sentence(make_app):
    app = make_app()
    ledger = await ledger_of(app, POTTERY)
    sent = await checked(app, "done, and i searched the kiln prices. thanks for checking!", ledger)
    assert sent.lower().startswith("saved rule #") and '"the pottery class". thanks for checking!' in sent


async def test_the_change_check_asks_jev_only_in_the_owner_s_dm(make_app):
    from dataclasses import replace

    from dom.turn_ledger import _told

    app = make_app()
    judge = Judge("told", 0.95)
    app.dispatch.jev = judge
    ledger = await ledger_of(app, PLUMBER)
    group = replace(owner_ctx(app), scope="group", chat_id=-1009)
    assert await _told("plumber's sorted", ledger.entries, group) == set() and judge.asked == []
    assert await _told("plumber's sorted", ledger.entries, owner_ctx(app)) == {0}  # control: in the DM it asks
