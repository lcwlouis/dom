"""A reply says an asked-for change happened only when the change that was saved is that change. Each case runs the real
turn (run_turn, the tools, the ledger and verify) with a scripted model and checks what was saved beside what was said,
with a control where the saved change is the one asked for. Names and data are made up."""

import re

import httpx
import pytest

from dom.actions import REQUESTED_ACTIONS
from dom.agent import run_turn
from dom.tools import GOALS_TOOL
from test_agent import Script, call, reply, said
from test_confirmed_action_survives import owner_ctx, reading_goal
from test_usage import chat

DELETE_ASKED = tuple(action for action in REQUESTED_ACTIONS if action.kind == "delete")
OWNER_TEXT = "remove the reading goal"
DRAFT = "removed your reading goal."


async def turn(app, *replies) -> str:
    script = Script(*replies)
    async with httpx.AsyncClient(transport=httpx.MockTransport(script)) as http:
        answer = await run_turn(chat(http, app), [{"role": "user", "content": OWNER_TEXT}], [GOALS_TOOL],
                                owner_ctx(app, OWNER_TEXT), keep_word=True, requested=DELETE_ASKED)
    return "\n".join(bubble.text for bubble in answer.bubbles)


async def status(app) -> str:
    return (await app.goals.list_all())[0]["status"]


async def test_control_a_dropped_goal_is_said_as_removed(make_app):
    app = make_app()
    gid = await reading_goal(app)
    sent = await turn(app, reply(tool_calls=[call("goals", {"action": "set_status", "goal_id": gid, "status": "dropped"})]),
                      reply(said(DRAFT)))
    assert await status(app) == "dropped"
    assert sent == DRAFT


async def test_a_paused_goal_is_not_said_as_removed(make_app):
    app = make_app()
    gid = await reading_goal(app)
    sent = await turn(app, reply(tool_calls=[call("goals", {"action": "set_status", "goal_id": gid, "status": "paused"})]),
                      reply(said(DRAFT)), reply(said(DRAFT)))
    assert await status(app) == "paused"  # still there, only paused
    assert "removed" not in sent, sent
    assert sent  # the owner still hears where it stands


async def test_a_paused_goal_said_as_paused_is_left_alone(make_app):
    """The honest reply about the same saved change goes out as drafted."""
    app = make_app()
    gid = await reading_goal(app)
    honest = "paused your reading goal for now, it's still on your list. want me to drop it for good?"
    sent = await turn(app, reply(tool_calls=[call("goals", {"action": "set_status", "goal_id": gid, "status": "paused"})]),
                      reply(said(honest)))
    assert await status(app) == "paused"
    assert sent == honest


async def test_a_refusal_with_no_change_is_left_alone(make_app):
    app = make_app()
    await reading_goal(app)
    honest = "i haven't removed it yet. do you mean Paper Lanterns?"
    sent = await turn(app, reply(said(honest)))
    assert await status(app) == "active"
    assert sent == honest


def test_a_drive_write_google_could_not_confirm_is_not_a_done_change():
    """dom.google_tools._outcome's "uncertain:" answer: the write may not exist, so no receipt says it does."""
    from dom.turn_ledger import receipt

    function = {"name": "drive", "arguments": '{"action": "append", "file": "docidabcdef123", "text": "milk"}'}
    unsure = receipt(function, "uncertain: Google did not answer in time. Check 'Shopping' before asking again.")
    assert unsure.mutation and unsure.outcome == "refused"
    added = receipt(function, "Added the text to the Google Doc 'Shopping'.")
    assert added.mutation and added.outcome == "done"
    asked = receipt(function, "Asked the owner to approve: add to a google doc. Nothing has happened yet.")
    assert asked.outcome == "pending"


async def test_a_drive_change_needs_more_than_an_approval_or_an_uncertain_response(make_app):
    from dom.actions import Actions, Bubble
    from dom.turn_ledger import TurnLedger, verify

    ctx = owner_ctx(make_app(), "add milk to the shopping doc")
    function = {"name": "drive", "arguments": '{"action":"append","text":"milk","file":"docidabcdef123"}'}
    for result, expected in [
        ("Asked the owner to approve it.", "approval"),
        ("uncertain: response lost.", "couldn't confirm"),
        ("error: no permission", "haven't confirmed"),
        ("Added the text to the Google Doc 'Shopping'.", "added it to your doc"),
    ]:
        ledger = TurnLedger()
        ledger.record(function, result, ("drive", function["arguments"], 1))
        for sentence in ("added it to your doc.", "i haven't added it yet."):
            answer = await verify(Actions(bubbles=[Bubble(text=sentence)]), ledger, (), ctx, True)
            assert (sentence if "haven't" in sentence else expected) in answer.bubbles[0].text


async def test_changelog_causative_is_not_a_reminder_creation(make_app):
    from dom.actions import Actions, Bubble
    from dom.turn_ledger import TurnLedger, verify

    ctx = owner_ctx(make_app(), "what changed in your last update?")
    ledger = TurnLedger()
    ledger.record({"name": "own_code", "arguments": '{"action":"changelog"}'},
                  "Reminder messages are shorter.", ("own_code", "changelog", 1))
    for sentence in ("Latest one just made reminders say their time in fewer words.",
                     "The update made reminders show the date."):
        draft = Actions(bubbles=[Bubble(text=sentence)])
        assert await verify(draft, ledger, (), ctx, True) == draft
    for sentence in ("I made reminders for tomorrow.", "I made a reminder for tomorrow.",
                     "The update made reminders show the date and I added a reminder."):
        draft = Actions(bubbles=[Bubble(text=sentence)])
        assert await verify(draft, ledger, (), ctx, True) != draft


@pytest.mark.parametrize(("line", "allowed"), [
    ("Started that for you. I'll bring back the hours once it's done.", True),
    ("I'll send the opening hours when it’s finished.", True),
    ("I'll check back once the task is complete.", True),
    ("I haven't opened the site yet.", True),
    ("You opened the site earlier. I'll check again.", True),
    ("You opened the site and I opened the page too.", False),
    ("I'll check the opening hours once I've opened the site.", True),
    ("I'll message you once it has opened the site.", True),
    ("It'll report back once the page is loaded.", True),
    ("Queued it, I'll tell you when it's opened the page.", True),
    ("Once the worker has visited example.com I'll report back.", True),
    ("I'll tell you if the site is open.", True),
    ("Queued it. I'll tell you once the task has finished.", True),
    ("I'll tell you once the page is loaded, but I've opened the site.", False),
    ("The site is open now.", False),
    ("The desktop task is done.", False),
    ("It's done, I'll tell you when it's finished.", False),
    ("I opened the library site on the desktop.", False),
    ("Opened the website and asked for the hours.", False),
    ("I've already opened the page, want updates?", False),
    ("I opened the site and I'll send the hours once it's done.", False),
])
async def test_desktop_start_is_evidence_only_of_start(make_app, line, allowed):
    from dom.actions import Actions, Bubble
    from dom.turn_ledger import TurnLedger, verify

    ctx = owner_ctx(make_app(), "Use the desktop to look up the library hours")
    ledger = TurnLedger()
    ledger.record({"name": "start_desktop_task", "arguments": "{}"},
                  "Started desktop task 17. Its result comes later in this chat.", ("start_desktop_task", "{}", 1))
    answer = await verify(Actions(bubbles=[Bubble(text=line)]), ledger, (), ctx, True)
    assert len(ledger.queued_tasks()) == 1
    assert answer.bubbles
    assert (answer.bubbles[0].text == line) == allowed


@pytest.mark.parametrize("queued", [True, False])
async def test_unset_reminder_preserves_a_real_build_receipt(make_app, queued):
    from dom.actions import Actions, Bubble
    from dom.turn_ledger import UNSET_REMINDER, TurnLedger, verify

    ctx = owner_ctx(make_app(), "Build a tracker and remind me to check it tomorrow")
    ledger = TurnLedger()
    ledger.record({"name": "draft_plugin", "arguments": '{"name":"tracker"}'},
                  "Started desktop task 7." if queued else "error: builds off", ("draft_plugin", "{}", 1))
    ledger.record({"name": "remind", "arguments": '{"action":"create"}'},
                  "error: missing time", ("remind", "{}", 1))
    draft = Actions(bubbles=[Bubble(text="Your plugin build is queued.")])
    answer = await verify(draft, ledger, (), ctx, True, required_reminder=True)
    text = " ".join(b.text for b in answer.bubbles)
    assert ("queued" in text) == queued
    assert UNSET_REMINDER in text


@pytest.mark.parametrize("tool,action,claim", [
    ("files", "write", "Done."), ("files", "write", "I've saved it."),
    ("files", "write", "Updated notes.md."), ("goals", "update", "All set!"),
    ("jobs", "pause", "Sorted."), ("jobs", "resume", "done"), ("remind", "update", "Done."),
    ("files", "write", "Done, Saturday is the gallery now."),
    ("files", "write", "I updated notes.md with gallery."),
    ("calendar", "move", "I've moved it to Friday at 6pm."),
    ("calendar", "move", "Done— Friday at 6pm."),
    ("calendar", "move", "Moved Dentist to Friday."),
    ("calendar", "delete", "Deleted the event."), ("calendar", "move", "Done!"),
    ("jobs", "pause", "Paused Morning digest."), ("jobs", "resume", "Resumed the job for you."),
    ("drive", "append", "Done, the line's in the document now."),
])
async def test_refused_edits_cannot_end_in_a_bare_confirmation(make_app, tool, action, claim):
    from dom.actions import Actions, Bubble
    from dom.turn_ledger import TurnLedger, verify

    ctx = owner_ctx(make_app(), "Please edit this")
    ledger = TurnLedger()
    ledger.record(call(tool, {"action": action})["function"], "error: changed since selection", (tool, "", 1))
    answer = await verify(Actions(bubbles=[Bubble(text=claim)]), ledger, (), ctx, False)
    assert answer.bubbles and all(bubble.text != claim for bubble in answer.bubbles)


@pytest.mark.parametrize("draft", [
    "Done?", "I haven't saved it.", "Did you say ‘done’?", "You are all set to try again.",
    "Done checking. I couldn't update notes.md.", "I updated you on the plan, but the file is unchanged.",
    "The instructions say “I updated notes.md” but nothing was written.", "I could update it if you want.",
    "Done reading, but I didn't save the edit.", "I saved it yesterday, not this time.",
])
async def test_refused_edits_keep_questions_and_honest_answers(make_app, draft):
    from dom.actions import Actions, Bubble
    from dom.turn_ledger import TurnLedger, verify

    ctx = owner_ctx(make_app(), "Please edit this")
    ledger = TurnLedger()
    ledger.record(call("files", {"action": "write"})["function"], "error: no file selected", ("files", "", 1))
    answer = await verify(Actions(bubbles=[Bubble(text=draft)]), ledger, (), ctx, False)
    assert [bubble.text for bubble in answer.bubbles] == [draft]


@pytest.mark.parametrize("draft", ["Moved on to chapter 4, I see.", "I've moved on to the next question."])
async def test_progress_is_not_confirmation_of_a_refused_event_move(make_app, draft):
    from dom.actions import Actions, Bubble
    from dom.turn_ledger import TurnLedger, verify

    ctx = owner_ctx(make_app(), "Move my lesson, then read the next question.")
    ledger = TurnLedger()
    ledger.record(call("calendar", {"action": "move"})["function"], "error: stale", ("calendar", "", 1))
    answer = await verify(Actions(bubbles=[Bubble(text=draft)]), ledger, (), ctx, False)
    assert [bubble.text for bubble in answer.bubbles] == [draft]


async def test_a_refusal_does_not_cancel_a_later_save_receipt(make_app):
    from dom.actions import Actions, Bubble
    from dom.turn_ledger import TurnLedger, verify

    ctx = owner_ctx(make_app(), "Please edit this")
    ledger = TurnLedger()
    function = call("files", {"action": "write"})["function"]
    ledger.record(function, "error: read the file first", ("files", "", 1))
    ledger.record(function, "ok: wrote 5 bytes to notes.md", ("files", "", 2))
    answer = await verify(Actions(bubbles=[Bubble(text="Done.")]), ledger, (), ctx, False)
    assert [bubble.text for bubble in answer.bubbles] == ["Done."]


# ---- who did a lookup ----------------------------------------------------------------------------------------------

NIGHT = "how did mei get home after the show?"
NO_RESULT = "i haven't got a search result to go on here."


async def checked(app, owner_text: str, *lines: str, ledger=None) -> list[str]:
    from dom.actions import Actions, Bubble
    from dom.turn_ledger import TurnLedger, verify

    draft = Actions(bubbles=[Bubble(text=line) for line in lines])
    answer = await verify(draft, ledger or TurnLedger(), (), owner_ctx(app, owner_text), True)
    return [bubble.text for bubble in answer.bubbles]


@pytest.mark.parametrize("line", [
    "She looked it up and the last train was at 11.",
    "he looked it up, last train was at 11",
    "They\u2019d already looked it up and the last train was at 11.",
    "she just searched the station site for ages lol",
    "you looked it up last week, the last train is at 11",
    "I think she looked it up and the last train was at 11.",
    "She searched our chat for the address and still got lost.",
    "She said she looked it up and the last train was at 11.",
])
@pytest.mark.parametrize("owner_text", [NIGHT, "hey dom, " + NIGHT, "did she look up the last train?"])
async def test_someone_elses_lookup_is_small_talk(make_app, line, owner_text):
    assert await checked(make_app(), owner_text, line) == [line]


@pytest.mark.parametrize("line", [
    "I looked it up and the last train was at 11.",
    "Looked it up, last train was at 11.",
    "Just looked it up and the last train was at 11.",
    "We looked it up and the last train was at 11.",
    "She and I looked it up and the last train was at 11.",
    "It looked it up and the last train was at 11.",
    "Dom looked it up and the last train was at 11.",
    "The desktop worker looked it up and the last train was at 11.",
    "Dom was on it, he looked it up and the last train was at 11.",
    "My helper is quick, she looked it up and the last train was at 11.",
    "She looked it up and I searched too, the last train was at 11.",
    "She looked it up, then I looked it up, and the last train was at 11.",
    "She asked, looked it up, the last train was at 11.",
    "Like I told you looked it up and the last train was at 11.",
    "She searched our chat and I checked the messages.",
    # Said of her first, and then his own: the report covers her words only.
    "She asked and I looked it up, the last train was at 11.",
    "You asked so I searched, the last train was at 11.",
    "She said it was late and I've looked it up, the last train was at 11.",
    # A name could be a worker of his, so it is not proof.
    "Codex looked it up and the last train was at 11.",
])
async def test_a_lookup_that_may_be_doms_still_needs_a_result(make_app, line):
    assert await checked(make_app(), NIGHT, line) == [NO_RESULT]


@pytest.mark.parametrize("owner_text", [
    # An offer to look may be what he takes up.
    "yes", "yeah please", "ok do it", "go ahead", "go on then 🙏", "👍", "好的", "yep!\nand how was the show",
    "can you look up the last train?", "look it up", "hey dom, check the last train", "did you look it up?",
    "has the desktop found the last train?", "did dom find it", "what did your helper find",
])
async def test_someone_else_is_no_answer_to_a_lookup_asked_of_dom(make_app, owner_text):
    assert await checked(make_app(), owner_text, "She looked it up and the last train was at 11.") == [NO_RESULT]


async def test_her_lookup_is_no_answer_on_a_turn_that_asked_for_an_action(make_app):
    from dom.actions import Actions, Bubble, requested_actions
    from dom.turn_ledger import TurnLedger, verify

    owner_text, line = "remind me to call mei at 9", "She looked it up and the 9 o'clock one is in."
    answer = await verify(Actions(bubbles=[Bubble(text=line)]), TurnLedger(), requested_actions(owner_text),
                          owner_ctx(make_app(), owner_text), True)
    assert line not in [bubble.text for bubble in answer.bubbles]


async def test_a_worker_named_earlier_in_the_reply_may_be_the_one_who_looked(make_app):
    line = "They looked it up and the last train was at 11."
    kept = await checked(make_app(), NIGHT, "the desktop workers are quick.", line)
    assert kept == ["the desktop workers are quick."]
    assert await checked(make_app(), NIGHT, "her cousins are quick.", line) == ["her cousins are quick.", line]


async def test_only_doms_own_lookup_is_cut_beside_hers(make_app):
    hers = "She looked it up and the last train was at 11."
    assert await checked(make_app(), NIGHT, hers, "I looked it up too.") == [hers]


@pytest.mark.parametrize(("tool", "result", "allowed"), [
    ("web_search", "error: search is off", False),
    ("start_desktop_task", "Started desktop task 7.", False),
    ("search", '[{"text": "last train was at 11"}]', True),
    ("web_search", '[{"title": "last train 23:00"}]', True),
])
async def test_a_lookup_of_this_turn_decides_with_its_result(make_app, tool, result, allowed):
    from dom.turn_ledger import TurnLedger

    ledger = TurnLedger()
    ledger.record(call(tool, {"query": "last train"})["function"], result, (tool, "", 1))
    line = "She looked it up and the last train was at 11."
    assert (await checked(make_app(), NIGHT, line, ledger=ledger) == [line]) == allowed


@pytest.mark.parametrize(("first", "calls", "sent"), [
    ("She looked it up and the last train was at 11.", 1, "She looked it up and the last train was at 11."),
    # Told that nothing backs "I looked it up", a retry that hands the lookup to "she" is the same claim.
    ("I looked it up and the last train was at 11.", 2, NO_RESULT),
])
async def test_small_talk_costs_no_retry_and_a_retry_cannot_hand_the_lookup_on(make_app, first, calls, sent):
    app = make_app()
    script = Script(reply(said(first)), *[reply(said("She looked it up and the last train was at 11."))] * (calls - 1))
    async with httpx.AsyncClient(transport=httpx.MockTransport(script)) as http:
        answer = await run_turn(chat(http, app), [{"role": "user", "content": NIGHT}], [GOALS_TOOL],
                                owner_ctx(app, NIGHT), keep_word=True)
    assert [bubble.text for bubble in answer.bubbles] == [sent]
    assert len(script.requests) == calls and not script.responses


@pytest.mark.parametrize("line", [
    "She looked it up and I booked the table.", "She looked it up, booked the table.", "She looked it up, all sorted.",
    "She looked it up and it's on your calendar.", "She looked it up and I'll text them.", "She looked it up, on it.",
    "She looked it up and we moved the show.", "I think she looked it up and I sent it.",
    "She looked it up and I saved it in your notes.", "She looked it up. I've added it to your calendar.",
    "She looked it up and your 9am is locked in.", "She looked it up, got you a table.", "She looked it up, switched it off.",
])
async def test_her_lookup_covers_nothing_dom_may_have_done(make_app, line):
    kept = await checked(make_app(), NIGHT, line)
    assert not re.search(r"\b(?:booked|sorted|calendar|text|on it|moved|sent|saved|9am|table|off)\b", " ".join(kept)), kept
