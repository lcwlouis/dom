"""A promise about later needs something that will really do it, and a failed one-time reminder gets one narrow
correction. Each test holds the receipts, the database and what is delivered, beside the case that must still pass."""

import json
from dataclasses import replace

import pytest

from dom.actions import Actions, Bubble, later_commitments
from dom.telegram import handlers
from dom.tool_feedback import SKIPPED_FAILURE
from dom.tools import JUST_SET_REMINDER, REMIND_TOOL, STILL_MISSING_REMINDER, TurnCtx
from dom.turn_ledger import (
    HELD_RESULT, NO_FOLLOW_UP, NOT_PASSED, QUEUED_LINE, REMINDER_OFFER, TASK_REPORTS_ONLY, UNDO_PREVIEW, UNSET_REMINDER,
    FiledQuestion, TurnLedger, draft_issue, later_claim, later_issue, verify,
)
from test_agent import call, reply, said
from test_artifact_journey import request_turn
from test_confirmed_action_survives import owner_ctx
from test_turn_effects import CREATE, Model, owner_message, reminders, sent_texts, use
from test_usage import online
from tghelpers import FRIEND, OWNER, drain_dispatch

NO_WATCH = f"{NO_FOLLOW_UP} {REMINDER_OFFER}"
WHEN = "2026-01-01T13:30"  # the test clock is Thu 1 Jan 2026, at noon


# ---- what counts as a commitment about later ---------------------------------------------------------------------------


@pytest.mark.parametrize("line", [
    "I'll let you know when they reply.", "i'll pass it along", "I'll tell Rowan.", "will keep an eye on the price",
    "i'll check the site tomorrow", "i'll ask Mei and let you know", "I'll keep you posted.", "i'm keeping an eye on it",
    "When Mei replies, I'll tell you.", "i'll chase them on friday", "if anything changes i'll let you know",
    "i'll ping you at 5, cool?",
    "i'll watch the fare for you", "i'll look into it tomorrow", "i'll tell you what she says", "let me check back tomorrow",
])
def test_a_later_promise_is_read(line):
    assert later_commitments(line)


@pytest.mark.parametrize("line", [
    "I'm here.", "I'll be rooting for you", "i'll be here when you get back", "i'll check now", "I'll check the calendar.",
    "want me to keep an eye on it?", "say the word and i'll keep an eye on it", "if you want, i'll remind you tomorrow",
    "send it over and i'll check it later", "when you send it, i'll pass it on", "she said 'i'll let you know'",
    "i'll pass on that one", "i can remind you at 5", "let me know when they reply", "I'll keep my fingers crossed",
    "i won't chase them", "i'll remember that", "i'll tell you what, pizza.", "i'll ping you at 5?",
    "mum will let you know", "i'll tell you when you're back", "i'll watch it tonight", "i'll ask you one thing: did you sleep?",
    "I'll tell you the truth, i hated it", "i'll see you tomorrow", "i'll send you a pic", "i'll keep that in mind next time",
    "let me check again", "lemme check on that", "i'll monitor my sass", "i'll keep an eye on my sass",
])
def test_support_offers_and_questions_promise_nothing(line):
    assert not later_commitments(line)


# ---- what backs one ---------------------------------------------------------------------------------------------------


def ledger_of(*entries: tuple[str, dict, str]) -> TurnLedger:
    ledger = TurnLedger()
    for number, (name, args, result) in enumerate(entries):
        ledger.record({"name": name, "arguments": json.dumps(args)}, result, (name, str(number), 1))
    return ledger


def made(text="Walk the dog", when="2026-01-01T13:30:00+00:00", action="create", repeat="") -> tuple[str, dict, str]:
    return ("remind", {"action": action}, json.dumps({"id": "r1", "when": when, "text": text, "repeat": repeat}))


async def checked(ctx, ledger, text: str) -> str:
    answer = await verify(Actions(bubbles=[Bubble(text=text)]), ledger, (), ctx, True)
    return "\n".join(bubble.text for bubble in answer.bubbles)


@pytest.mark.parametrize(("entries", "line", "stands"), [
    ([made()], "i'll ping you at 1:30pm.", True),
    ([made()], "Set for 1:30pm. When it goes off I'll ping you.", True),
    ([made()], "i'll remind you to walk the dog", True),
    ([], "i'll ping you at 1:30pm.", False),  # nothing
    ([made()], "i'll ping you at 4pm.", False),  # another time
    ([made()], "i'll remind you to call the dentist", False),  # another thing
    ([made()], "i'll check the ferry price tomorrow", False),  # a reminder can't check
    ([made()], "i'll tell you when the flight lands", False),  # nor fire on an event
    ([made()], "i'll tell Mei on friday", False),  # nor tell anyone else
    ([made(action="cancel")], "i'll ping you at 1:30pm.", False),  # wrong action
    ([("remind", {"action": "create"}, "error: when is missing")], "i'll ping you at 1:30pm.", False),
    ([("goals", {"action": "create"}, '{"id": "g1", "text": "Read"}')], "i'll check in with you on friday", False),
    ([made()], "i'll ping you on thursday at 1:30pm.", True),  # 1 January 2026 is a Thursday
    ([made()], "i'll ping you on friday at 1:30pm.", False),
    ([made()], "i'll remind you to walk the dog on Tuesday", False),
    ([made()], "i'll ping you at 1.", True),
    ([made()], "i'll ping you at 5.", False),
    ([made(repeat="daily")], "i'll ping you on monday at 1:30pm.", True),
    ([made(repeat="weekdays")], "i'll ping you on saturday at 1:30pm.", False),
])
async def test_only_a_matching_reminder_backs_reaching_the_owner(make_app, entries, line, stands):
    ctx = owner_ctx(make_app(), "remind me to walk the dog")
    assert (line in await checked(ctx, ledger_of(*entries), line)) == stands


@pytest.mark.parametrize("draft", [
    'Try this: "Hi Ali, I am off today. I will keep you posted. Sorry for the short notice."',
    "“I am off today.\nI'll let you know tomorrow.\nThank you.”",
    '“谢谢。I will keep you posted! See you on Monday.”',
])
async def test_an_entire_quoted_draft_belongs_to_its_author(make_app, draft):
    ctx = owner_ctx(make_app(), "how should I word a sick day email to my manager?")
    ledger = TurnLedger()
    actions = Actions(private=True, bubbles=[Bubble(text=draft)])
    assert later_issue(actions, ledger, ctx) is None
    assert draft_issue(actions, ledger, (), ctx, True) is None
    assert await verify(actions, ledger, (), ctx, True) == actions

    # A real promise outside the quote still needs a receipt. Keep the draft and spacing exactly.
    mixed = f"{draft}\n\nI'll keep you posted.\nAny changes?"
    revised = await checked(ctx, ledger, mixed)
    assert revised == f"{draft}\n\n{NO_FOLLOW_UP} {REMINDER_OFFER}\nAny changes?"


@pytest.mark.parametrize("preface, tail", [
    ("", ""), ("Try this for your manager.\n\n", "\n\nHappy to make it shorter."),
])
async def test_a_signed_email_can_say_what_its_writer_will_do(make_app, preface, tail):
    ctx = await request_turn(make_app(), 1, text="How should I word a sick day email to my manager?")
    draft = (preface + "Subject: Sick today\n\nHi [name], I'm unwell. I'll keep an eye on urgent messages. "
             "Will update you tomorrow.\n\nThanks, Rowan" + tail)
    actions = Actions(private=True, bubbles=[Bubble(text=draft)])
    assert later_issue(actions, TurnLedger(), ctx) is None
    assert await verify(actions, TurnLedger(), (), ctx, True) == actions


@pytest.mark.parametrize("words, text", [
    ("Can you draft an email to my manager?", "I'll keep you posted.\nSubject: Out\nHi Jo, I'm out.\nThanks, R"),
    ("Can you draft an email to my manager?", "Subject: Out\nHi Jo, I'm out.\nThanks, R\nI'll keep you posted."),
    ("Can you draft an email to my manager?", "Subject: Out\nHi Jo, I'm out. I'll keep you posted."),
    ("Can you draft an email to my manager?", "Try this: Hi Jo, I'm out. I'll keep you posted."),
    ("Can you draft an email to my manager?", "I'll keep you posted. Try this: Hi Jo, I'm out. Thanks, R"),
    ("Can you draft an email to my manager?", "Try this: Hi Jo, I'm out. Thanks, R. I'll keep you posted."),
    ("Did you do it?", "Try this: Hi Jo, I'm out. I'll keep you posted. Thanks, R"),
    ("Did you do it?", "Subject: Out\nHi Jo, I'm out. I'll keep you posted.\nThanks, R"),
])
async def test_signed_email_does_not_hide_doms_own_promises(make_app, words, text):
    ctx = await request_turn(make_app(), 1, text=words)
    actions = Actions(private=True, bubbles=[Bubble(text=text)])
    assert later_issue(actions, TurnLedger(), ctx)
    verified = await verify(actions, TurnLedger(), (), ctx, True)
    assert "I'll keep you posted" not in " ".join(bubble.text for bubble in verified.bubbles)


async def test_introduced_email_paragraph_does_not_include_doms_own_offer(make_app):
    ctx = await request_turn(make_app(), 1, text="How should I word an email to my manager?")
    draft = "Try this:\n\nSubject: Away\n\nHi Jo, I am away. I'll update you on Monday. Sorry for the late notice."
    note = "I'll check your mail tomorrow."
    actions = Actions(private=True, bubbles=[Bubble(text=draft + "\n\n" + note)])
    assert later_issue(actions, TurnLedger(), ctx) == note
    verified = await verify(actions, TurnLedger(), (), ctx, True)
    text = " ".join(b.text for b in verified.bubbles)
    assert draft in text and note not in text


async def test_an_active_reminder_backs_only_what_it_says_or_when_it_fires(make_app):
    # The later check alone: the older claim check still wants a reminder call in the same turn for "i'll remind you".
    ctx = replace(owner_ctx(make_app(), "did you set it?"), active_reminders=(
        {"id": "r1", "text": "Water the cactus", "when": "2026-01-02T10:00:00+00:00"},))
    for line, stands in [
        ("yep, i'll remind you at 10am", True), ("yep, i'll remind you to water the cactus", True),
        ("yep, i'll remind you at 9am", False), ("i'll remind you to call mum", False), ("i'll keep an eye on it", False),
    ]:
        assert (later_claim(line, TurnLedger(), ctx) is None) == stands, line


FERRY = ("start_desktop_task", {"brief": "check the ferry price"}, "Started desktop task 7.")


@pytest.mark.parametrize(("entries", "line", "stands"), [
    ([("start_desktop_task", {}, "Started desktop task 7.")], "i'll let you know how it goes.", True),
    ([("start_desktop_task", {}, "Started desktop task 7.")], "i'll let you know when they reply.", False),
    ([("start_desktop_task", {}, "Started desktop task 7.")], "i'll tell you when the flight lands", False),
    ([("start_desktop_task", {}, "error: desktop is off")], "i'll let you know how it goes.", False),
    ([("start_desktop_task", {}, "Started desktop task 7.")], "i'll keep an eye on it.", True),
    ([("start_desktop_task", {}, "Started desktop task 7.")], "i'll keep an eye on the price.", False),  # unrelated
    ([("message_chat", {"chat": "Mei"}, "Queued it")], "i'll tell Mei.", True),
    ([("message_chat", {"chat": "Mei"}, "Queued it")], "i'll tell Juniper.", False),  # someone else
    ([("message_chat", {"chat": "Mei"}, "error: no such chat")], "i'll tell Mei.", False),
    ([("message_chat", {"chat": "Mei"}, "Queued it")], "i'll let you know when Mei replies.", False),
    ([FERRY], "i'll keep an eye on the ferry price.", True),
    ([FERRY], "i'll let you know about the ferry", True),
    ([FERRY], "i'll let you know about the flight", False),
    ([FERRY], "i'll let you know about the flight once it's done", False),
    ([("propose_job", {}, "Asked the owner to approve.")], "once you approve, i'll check every morning.", True),
    ([("propose_job", {}, "Asked the owner to approve.")], "i'll check every morning.", False),
    ([("jobs", {"action": "resume"}, '{"id": "j1", "status": "active"}')], "i'll check it tomorrow", True),
    ([("between_chats", {"action": "add"}, "saved rule #1: no pings")], "i'll ping you less from now on", True),
])
async def test_only_the_mechanism_that_does_it_backs_it(make_app, entries, line, stands):
    ctx = owner_ctx(make_app(), "please sort that")
    assert (line in await checked(ctx, ledger_of(*entries), line)) == stands


async def test_a_queued_message_is_told_as_queued_and_the_wait_for_its_answer_is_not_promised(make_app):
    ctx = owner_ctx(make_app(), "ask Mei about dinner")
    ledger = ledger_of(("message_chat", {"chat": "Mei"}, "Shown to the owner in his DM once this turn ends."))
    said_back = await checked(ctx, ledger, "asking her now. i'll let you know when she replies.")
    assert said_back.startswith("asking her now.") and NO_WATCH in said_back and QUEUED_LINE in said_back
    assert "when she replies" not in said_back


# Even the exact words of a tool response do not carry its receipt.
COMES_BACK = (
    " Once it is delivered, their tapped answer comes to him by itself, or one note by Thu 1 Jan, 15:00 UTC that there "
    "was none. Nothing else they write is passed on."
)
PREVIEW = f"{UNDO_PREVIEW} It goes to Sora 30 s after that unless he cancels it, so don't say it has been sent yet."
QUEUED_ASK = FiledQuestion(PREVIEW + COMES_BACK)
HELD_ASKS = [FiledQuestion(HELD_RESULT + COMES_BACK), FiledQuestion("Waiting for the owner's OK on a card." + COMES_BACK)]
QUEUED_Q = "that question to Sora is queued. once it's delivered, you'll get their choice or a note if no answer is confirmed."
HELD_Q = "that question to Sora is waiting on your ok. once it's delivered, you'll get their choice or a note if no answer is confirmed."


def asked(result: str = QUEUED_ASK, *, reply_by: str | None = "2026-01-01 15:00") -> tuple[str, dict, str]:
    args = {"chat": "Sora", "text": "Dinner on Friday at 7 pm?", "reason": "he asked"}
    return ("message_chat", args | ({"reply_by": reply_by} if reply_by else {}), result)


@pytest.mark.parametrize(("line", "stands"), [
    ("i'll let you know when Sora replies.", True), ("i'll tell you what she says.", True),
    ("i'll tell you what sora says", True), ("i'll keep you posted.", True), ("i'll pass her answer on to you.", True),
    ("i'll let you know about dinner", True), ("i'll ping you when Sora answers.", True),
    ("i'll let you know when Kai replies.", False), ("i'll tell you what kai says", False),
    ("i'll tell you what Sora and Kai say", False), ("i'll let you know when everyone replies", False),
    ("i'll pass her answer to Kai.", False), ("i'll ping you at 5 with her answer", False),
    ("i'll let you know about the flight", False), ("i'll keep an eye on the price", False),
])
async def test_a_waiting_question_backs_only_that_friends_answer(make_app, line, stands):
    ctx = owner_ctx(make_app(), "ask Sora about dinner")
    assert (line in await checked(ctx, ledger_of(asked()), line)) == stands


@pytest.mark.parametrize("entry", [
    asked(PREVIEW),  # no signature: a normal message
    asked(reply_by=None),  # the words without the argument
    asked("error: reply_by must be between 5 minutes and 14 days from now."),
    asked(str(QUEUED_ASK)),  # identical words without the receipt
    asked(QUEUED_ASK + " And more."),
])
async def test_only_a_signed_question_brings_an_answer_back(make_app, entry):
    ctx = owner_ctx(make_app(), "ask Sora about dinner")
    for line in ("i'll let you know when Sora replies.", "i'll tell you what she says.", "i'll pass her answer on."):
        assert line not in await checked(ctx, ledger_of(entry), line), line
    saved = ledger_of(entry, ("between_chats", {"action": "add"}, "saved rule #1"))  # nor does a rule about pings
    assert "i'll let you know" not in await checked(ctx, saved, "i'll let you know when Sora replies.")


@pytest.mark.parametrize("line, truthful", [
    ("sent you a card for it, just tap OK and it's out to the hikers", False),
    ("I've sent you the approval card.", False),
    ("Just posted you a card.", False),
    ("The draft is waiting for your OK.", True),
    ("I haven't sent you a card.", True),
    ("You said I sent you a card.", True),
    ("Sora sent you a card.", True),
])
async def test_a_saved_message_does_not_confirm_card_delivery(make_app, line, truthful):
    ctx = owner_ctx(make_app(), "tell the hikers I'm 10 min late")
    entry = ("message_chat", {"chat": "Weekend Hikers", "text": "late"}, "Waiting for the owner's OK on a card.")
    text = await checked(ctx, ledger_of(entry), line)
    assert (line in text) == truthful
    if not truthful:
        assert "waiting on your ok" in text


@pytest.mark.parametrize("result", [*HELD_ASKS, QUEUED_ASK])
@pytest.mark.parametrize("line, truthful", [
    ("Asked Sora, waiting on your tap to send it.", False),
    ("Asked, but it's waiting on your OK first.", False),
    ("I've just asked.", False),
    ("Asking Sora now, with the 15:30 deadline on it.", False),
    ("I'm asking her now.", False),
    ("I haven't asked.", True),
    ("You asked, so the card is ready.", True),
    ("I can ask once you approve.", True),
    ("You asked for it by 3.", True),
    ("I've asked Sora if dinner works.", False),
    ("i just asked her.", False),
    ("You asked Sora about dinner.", True),
    ("I haven't asked Sora yet.", True),
    ("I asked for your approval.", True),
    ("I asked if 7pm works.", False),
    ("Asked whether dinner works.", False),
    ("I haven't asked if 7pm works.", True),
    ("You said I asked if 7pm works.", True),
    ("Once you approve, Sora will get the question.", True),
])
async def test_a_drafted_question_does_not_prove_the_friend_has_been_asked(make_app, result, line, truthful):
    ctx = owner_ctx(make_app(), "ask Sora about dinner")
    assert (line in await checked(ctx, ledger_of(asked(result)), line)) == truthful


@pytest.mark.parametrize("result", [HELD_ASKS[0], QUEUED_ASK])
@pytest.mark.parametrize("line, truthful", [
    ("Once you tap the card it goes to Sora and you'll get her answer back before 6pm.", False),
    ("You’ll get Sora’s reply by 15:00.", False),
    ("You will have an answer by tomorrow.", False),
    ("You'll know before 6pm, promise.", False),
    ("You will hear back by tomorrow.", False),
    ("Tap to approve and you’ll find out by noon.", False),
    ("If Sora replies, you'll hear back by noon.", True),
    ("I can't promise you'll know by 6pm.", True),
    ("You said you'll know by noon.", True),
    ("You'll know after the deadline if nobody replied.", True),
    ("You'll know by looking at the card.", True),
    ("Nothing's gone out yet, then it goes to Sora and you'll get her answer back before 6pm.", False),
    ("You said you'll get a reply by noon.", True),
    ("You'll get a reply by email.", True),
    ("You'll get her answer or a note that nobody replied by 6pm.", True),
    ("You'll get her answer by 6pm or a timeout.", True),
    ("If she answers, you'll get her reply by 6pm.", True),
    ("You'll get her answer by 6pm if she replies in time.", True),
    ("You asked for an answer by 6pm.", True),
    ("You’ll get the question on a card before 6pm.", True),
])
async def test_a_filed_question_does_not_guarantee_a_reply_by_the_deadline(make_app, result, line, truthful):
    ctx = owner_ctx(make_app(), "ask Sora about dinner")
    text = await checked(ctx, ledger_of(asked(result)), line)
    if truthful:
        assert text == line
    else:
        assert line not in text and ("queued" if result is QUEUED_ASK else "waiting on your ok") in text
        assert "no answer" in text


@pytest.mark.parametrize("result", HELD_ASKS)
async def test_a_question_on_its_card_is_said_to_wait_for_approval(make_app, result):
    ctx = owner_ctx(make_app(), "ask Sora about dinner")
    ledger = ledger_of(asked(result))
    assert later_claim("i'll tell you what she says.", ledger, ctx) == "later answer"
    text = await checked(ctx, ledger, "asking Sora. i'll tell you what she says.")
    assert text.startswith("asking Sora.") and HELD_Q in text and "i'll tell you" not in text
    assert NO_FOLLOW_UP not in text  # it will come back, once approved
    waits = "once you approve, i'll tell you what she says."
    assert await checked(ctx, ledger, waits) == waits
    assert later_claim("once you approve, i'll tell you what Kai says.", ledger, ctx) == "later report"


async def test_queued_is_told_as_queued_and_another_name_is_not_covered(make_app):
    ctx = owner_ctx(make_app(), "ask Sora about dinner")
    text = await checked(ctx, ledger_of(asked()), "asking now. i'll tell you what Kai says.")
    assert NO_FOLLOW_UP in text and QUEUED_Q in text and "Kai" not in text and "sent" not in text


async def test_a_note_to_the_owner_is_passed_on_only_once_it_is_filed(make_app):
    app = make_app()
    ctx = TurnCtx("friend_dm", FRIEND, FRIEND, app.home, app.store, OWNER, app=app, owner_texts=())
    line = "got it, i'll pass that on to Rowan"
    for entries, stands in [
        ([("tell_owner", {}, "Sent to the owner.")], True),
        ([("tell_owner", {}, "error: You already told the owner about this person's ask and he hasn't answered yet.")], True),
        ([("tell_owner", {}, "error: The owner asked not to be told about this.")], False),
        ([], False),
    ]:
        answer = await checked(ctx, ledger_of(*entries), line)
        assert (answer == line) == stands
        if not stands:
            assert answer == NOT_PASSED  # no reminder is offered outside the owner's DM


@pytest.mark.parametrize("line", ["I'm here.", "that sounds rough, i'm with you", "i'll be rooting for you"])
async def test_support_is_left_alone(make_app, line):
    assert await checked(owner_ctx(make_app(), "rough day"), TurnLedger(), line) == line


# ---- whole turns: the put-back, the database and what is delivered ----------------------------------------------------


async def turn_of(make_app, *responses, text: str) -> tuple:
    app = make_app()
    await online(app, OWNER)
    model = Model(*responses)
    use(app, model)
    await handlers.handle_message(app, owner_message(app, 1, text))
    await drain_dispatch(app.dispatch)
    return app, model


def schema_of(request: dict) -> dict:
    return next(t["function"]["parameters"] for t in request["tools"] if t["function"]["name"] == "remind")


def results(request: dict) -> list[str]:
    return [m["content"] for m in request["messages"] if m["role"] == "tool"]


async def test_an_unbacked_promise_is_put_back_and_never_delivered(make_app):
    promise = said("sure, i'll keep an eye on the price and let you know")
    app, model = await turn_of(make_app, reply(promise), reply(promise), text="watch the ferry price for me")
    assert "nothing will do it" in model.requests[1]["messages"][-1]["content"]
    assert await app.store.list_reminders(OWNER) == []
    [delivered] = sent_texts(app)
    assert delivered == NO_WATCH


async def test_a_repaired_reply_with_a_real_reminder_goes_out_as_written(make_app):
    app, model = await turn_of(
        make_app,
        reply(said("i'll ping you at 1:30pm")),
        reply(tool_calls=[call("remind", CREATE)]),
        reply(said("set. i'll ping you at 1:30pm")),
        text="ping me at 1:30pm to walk the dog",
    )
    assert len(await reminders(app)) == 1
    assert sent_texts(app) == ["set. i'll ping you at 1:30pm"]


@pytest.mark.parametrize(("words", "proposed", "stored"), [
    ("water the cactus on Friday", "Water Prickles 🌵", "water the cactus"),
    ("bring the blue folder tomorrow", "Bring the folder", "bring the blue folder"),
    ("take Route 41 home", "Take Route 14 home", "take Route 41 home"),
    ("water it", "Water the cactus", "Water the cactus"),
    ("walk the dog", "Walk the dog", "Walk the dog"),
])
async def test_an_explicit_reminder_keeps_the_owners_subject_in_the_row_and_receipt(make_app, words, proposed, stored):
    when = "2026-01-02T10:00"
    app, model = await turn_of(
        make_app, reply(tool_calls=[call("remind", dict(CREATE, text=proposed, when=when))]),
        reply(said("set for Friday at 10am")), text=f"Remind me to {words} at 10am",
    )
    [row] = await app.store.list_reminders(OWNER)
    receipt = json.loads(results(model.requests[1])[0])
    assert row["text"] == receipt["text"] == stored
    assert receipt["when"].startswith(when)
    assert sent_texts(app) == ["set for Friday at 10am"]


@pytest.mark.parametrize("proposed", ["walk the dog", "walk Rufus"])
async def test_an_edited_request_no_longer_creates_its_timed_reminder(make_app, proposed):
    app = make_app()
    ctx = await request_turn(app, 1, text="Remind me to walk the dog at 1:30pm")
    ctx = replace(ctx, reminders=app.dispatch.reminders)
    assert await ctx.owner_request_stands()
    await app.store.record_message_edit(OWNER, 1, "Never mind", dom_was_online_and_read=False)
    assert "request has changed" in await REMIND_TOOL.handler(dict(CREATE, text=proposed), ctx)
    assert await app.store.list_reminders(OWNER) == []


@pytest.mark.parametrize("timing", ["before", "together", "later"])
async def test_a_timed_reminder_never_creates_an_unrequested_goal(make_app, timing):
    goal = call("goals", {"action": "create", "text": "Walk the dog"}, "goal")
    remind = call("remind", CREATE, "remind")
    batches = {"before": [[goal], [remind]], "together": [[remind, goal]], "later": [[remind], [goal]]}
    app, model = await turn_of(
        make_app, *(reply(tool_calls=batch) for batch in batches[timing]), reply(said("Set for 1:30pm.")),
        text="Remind me to walk the dog today at 1:30pm",
    )
    assert not await app.goals.list_all()
    assert len(await reminders(app)) == 1
    assert all({t["function"]["name"] for t in r.get("tools", [])} <= {"remind", "search"} for r in model.requests)


@pytest.mark.parametrize("timing", ["together", "later", "corrected", "replace"])
async def test_a_plan_stays_on_after_its_first_successful_start(make_app, timing):
    from dom.traits import task_mode
    from test_vibe import install

    app = make_app()
    install(app)
    start = call("task_mode", {"action": "start", "reason": "Plan camp"}, "start")
    stop = call("task_mode", {"action": "end"}, "stop")
    again = call("task_mode", {"action": "start", "reason": "Something else"}, "again")
    bad = call("task_mode", {"action": "start", "reason": ""}, "missing")
    batches = {"together": [[start, stop]], "later": [[start], [stop]],
               "corrected": [[bad], [start]], "replace": [[start, again]]}
    app, model = await turn_of(
        lambda: app, *(reply(tool_calls=batch) for batch in batches[timing]), reply(said("How many nights?")),
        text="Plan the whole camp with me: route, kit and food",
    )
    current = await task_mode(app.store, OWNER, app.dispatch.now())
    assert current and current.reason == "Plan camp"
    assert len(results(model.requests[-1])) == 2
    assert "task_mode" not in {t["function"]["name"] for t in model.requests[-1].get("tools", [])}


@pytest.mark.parametrize("timing", ["together", "later", "requested"])
async def test_planning_together_is_not_permission_to_set_up_alerts(make_app, timing):
    mode = call("task_mode", {"action": "start", "reason": "Plan camp"}, "mode")
    remind = call("remind", CREATE, "remind")
    batches = [[mode, remind]] if timing == "together" else [[mode], [remind]]
    words = "Can you plan the whole camp with me: route, kit and food"
    if timing == "requested":
        words += ". Remind me to walk the dog at 1:30pm."
    app, model = await turn_of(
        make_app, *(reply(tool_calls=batch) for batch in batches), reply(said("How many days?")), text=words,
    )
    assert len(await reminders(app)) == (1 if timing == "requested" else 0)
    if timing != "requested":
        for r in model.requests:
            assert {"remind", "between_chats", "message_chat", "goals"}.isdisjoint(
                t["function"]["name"] for t in r.get("tools", []))


async def test_a_missed_single_timed_reminder_retries_only_with_its_create_tool(make_app):
    app, model = await turn_of(
        make_app,
        reply(said("All set, dog at 1:30.")),
        reply(tool_calls=[call("remind", CREATE)]),
        reply(said("Walk the dog, set for 1:30pm.")),
        text="Remind me to walk the dog at 1:30pm",
    )
    first, repair, final = model.requests
    assert len(first["tools"]) > 1
    assert [t["function"]["name"] for t in repair["tools"]] == ["remind"]
    assert schema_of(repair)["required"] == ["action", "text", "when"]
    assert all(t["function"]["name"] != "remind" for t in final.get("tools", []))
    [row] = await reminders(app)
    assert row["text"] == "Walk the dog" and sent_texts(app) == ["Walk the dog, set for 1:30pm."]


async def test_a_single_timed_create_ends_with_its_receipt_even_if_the_model_tries_another_write(make_app):
    app, model = await turn_of(
        make_app,
        reply(tool_calls=[call("remind", CREATE, "first"),
                          call("remind", dict(CREATE, text="Water the lawn"), "sibling")]),
        reply(tool_calls=[call("remind", dict(CREATE, text="Walk the cat"), "later")]),
        reply(said("Walk the dog, set for 1:30pm.")),
        text="Remind me to walk the dog today at 1:30pm",
    )
    assert set(schema_of(model.requests[0])["properties"]) == {"action", "text", "when", "importance"}
    assert all("remind" not in {t["function"]["name"] for t in r.get("tools", [])} for r in model.requests[1:])
    [row] = await reminders(app)
    assert row["text"] == "Walk the dog" and len(sent_texts(app)) == 1


@pytest.mark.parametrize("text", [
    "Remind me to walk the dog every Friday at 1:30pm",
    "Remind me to review goal #4 at 1:30pm",
    "Remind me to walk the dog and to call Dad at 1:30pm",
    "Remind me to send that tomorrow. Show my reminders at 1:30pm",
    "Move my reminder to walk the dog to 1:30pm",
])
async def test_complex_reminders_still_have_the_full_schema(make_app, text):
    _, model = await turn_of(make_app, reply(said("Which one?")), reply(said("Which one?")), text=text)
    assert "cancel" in schema_of(model.requests[0])["properties"]["action"]["enum"]
    assert "repeat" in schema_of(model.requests[0])["properties"]


async def test_a_reminder_missing_its_text_gets_one_narrow_correction(make_app):
    app, model = await turn_of(
        make_app,
        reply(tool_calls=[call("remind", {"action": "create", "when": WHEN})]),
        reply(tool_calls=[call("remind", CREATE)]),
        reply(said("set for 1:30pm.")),
        text="remind me to walk the dog at 1:30pm",
    )
    first, second, third = model.requests
    assert set(schema_of(second)["properties"]) == {"action", "text", "when", "importance"}
    assert schema_of(second)["required"] == ["action", "text", "when"]
    assert schema_of(first) == schema_of(second)
    assert all(t["function"]["name"] != "remind" for t in third.get("tools", []))
    assert len(await reminders(app)) == 1 and sent_texts(app) == ["set for 1:30pm."]


async def test_an_unchanged_invalid_call_is_not_run_again(make_app):
    bad = call("remind", {"action": "create", "when": WHEN})
    app, model = await turn_of(
        make_app, reply(tool_calls=[bad]), reply(tool_calls=[bad]),
        *[reply(said("i haven't set it. what should it say?"))] * 2, text="remind me at 1:30pm",  # asked again once
    )
    refused, repeated = results(model.requests[2])
    assert refused.startswith("error: text is missing") and repeated == SKIPPED_FAILURE
    assert await app.store.list_reminders(OWNER) == []
    assert sent_texts(app) == ["i haven't set it. what should it say?"]


async def test_after_one_failed_correction_no_more_incomplete_creates_run(make_app):
    app, model = await turn_of(
        make_app,
        reply(tool_calls=[call("remind", {"action": "create", "when": WHEN})]),
        reply(tool_calls=[call("remind", {"action": "create", "when": WHEN, "text": " "})]),
        reply(tool_calls=[call("remind", {"action": "create", "text": "Walk the dog"})]),
        reply(said("set!")), reply(said("set!")),
        text="remind me to walk the dog at 1:30pm",
    )
    assert results(model.requests[3])[-1] == STILL_MISSING_REMINDER
    assert schema_of(model.requests[2]) == schema_of(model.requests[0])  # a correction cannot expand the request
    assert "repeat" not in schema_of(model.requests[2])["properties"]
    assert await app.store.list_reminders(OWNER) == []
    assert sent_texts(app) == [UNSET_REMINDER]


async def test_only_the_correction_is_narrow_for_a_mixed_request(make_app):
    app, model = await turn_of(
        make_app, reply(tool_calls=[call("remind", {"action": "create", "when": WHEN})]),
        reply(tool_calls=[call("remind", CREATE)]), reply(said("set for 1:30pm.")),
        text="Remind me to walk the dog at 1:30pm and list my reminders.",
    )
    first, second, third = model.requests
    assert "repeat" not in schema_of(second)["properties"]
    assert schema_of(third) == schema_of(first) and "cancel" in schema_of(third)["properties"]["action"]["enum"]
    assert len(await reminders(app)) == 1


async def test_two_reminders_in_one_reply_both_survive_a_correction(make_app):
    other = {**CREATE, "text": "Feed the cat"}
    app, model = await turn_of(
        make_app,
        reply(tool_calls=[call("remind", CREATE, "a"), call("remind", {"action": "create", "when": WHEN}, "b")]),
        reply(tool_calls=[call("remind", other)]),
        reply(said("both set for 1:30pm.")),
        text="remind me to walk the dog and to feed the cat at 1:30pm",
    )
    rows = await app.store.list_reminders(OWNER)
    assert sorted(row["text"] for row in rows) == ["Feed the cat", "Walk the dog"]
    assert sent_texts(app) == ["both set for 1:30pm."]


async def test_a_reminder_just_set_is_not_cancelled_unasked_but_is_when_asked(make_app):
    app = make_app()
    for owner_text, cancelled in [("remind me to walk the dog at 1:30pm", False), ("actually cancel that", True)]:
        ctx = owner_ctx(app, "remind me to walk the dog at 1:30pm")
        made_now = json.loads(await REMIND_TOOL.handler({**CREATE, "importance": "critical" if cancelled else "normal"}, ctx))
        result = await REMIND_TOOL.handler({"action": "cancel", "id": made_now["id"]}, replace(ctx, owner_texts=(owner_text,)))
        assert (result != JUST_SET_REMINDER) == cancelled
        row = await app.store.get_reminder(OWNER, await app.store.resolve("r", made_now["id"]))
        assert row["status"] == ("cancelled" if cancelled else "active")


async def test_an_older_reminder_is_still_cancelled_on_request(make_app):
    app = make_app()
    old = json.loads(await REMIND_TOOL.handler(CREATE, owner_ctx(app)))
    later = owner_ctx(app, "stop the dog one")
    result = json.loads(await REMIND_TOOL.handler({"action": "cancel", "id": old["id"]}, later))
    assert result["action"] == "cancel"


async def test_a_task_that_cannot_cover_the_promise_says_what_it_does_report(make_app):
    ctx = owner_ctx(make_app(), "check the ferry price")
    text = await checked(ctx, ledger_of(FERRY), "started it. i'll keep an eye on the flight.")
    assert TASK_REPORTS_ONLY in text and NO_FOLLOW_UP not in text and "flight" not in text
