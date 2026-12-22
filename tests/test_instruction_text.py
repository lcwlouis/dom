"""A reminder's words are sent as they are, so text that is really an instruction for Dom is held or becomes a job."""

import json
from datetime import datetime, timedelta, timezone

import pytest

from dom.actions import Actions, Bubble
from dom.agent import REMIND_REQUEST, run_turn
from dom.instruction_text import reads_as_instruction, repeats_instruction
from dom.reminders import HELD_TEXT, reminder_proposal_view
from dom.scheduled import JobSpec
from dom.turn_ledger import TurnLedger, verify
from dom.tools import JOBS_TOOL, PROPOSE_JOB_TOOL, REMIND_TOOL
from dom.review import SERVER
from test_artifact_journey import request_turn
from test_owner_events import press
from test_usage import online
from test_scheduled_cards import _ctx, jobs_app
from tghelpers import OWNER, ref

NOW = datetime(2026, 1, 5, 8, tzinfo=timezone.utc)
BRIEF_TASK = "Every morning send me a brief of the weather, my calendar and the top headlines"

INSTRUCTIONS = [
    BRIEF_TASK,
    "every morning send me a brief of overnight AI news",
    "Please send me a daily summary of the markets",
    "Daily at 8am, give me today's weather and what to wear",
    "At 7:30, can you compile a morning news digest",
    "Morning brief: weather, calendar, three headlines",
    "Morning brief\u2014weather, calendar, three headlines",
    "\u2013 send me a summary of the markets",
    "Send the user a motivational quote",
    "Remind the user to drink water and log it",
    "Search for cheap flights to Tokyo and tell me if any drop below $400",
    "Check my inbox and summarise anything urgent",
    "Look up the haze reading, then let me know whether to run outside",
    "Notify me if the exchange rate goes above 3.5",
    "Let me know when a new episode is out",
    "Search the web for new papers on sleep",
    "You are my fitness coach. Plan today's workout.",
    "Your task is to prepare a vocabulary list",
    "Summarize the latest news about the election",
    "Ask me how my day went",
    "Weekly review.\nThen send me a report on my goals",
]

NOTES = [
    "call mum",
    "Remind me to call mum",
    "send Sam the report",
    "Send the weekly summary to the team",
    "email the landlord about the lease",
    "tell Sarah I'll be late",
    "check the oven",
    "take your meds 💊",
    "submit the weekly report by 5",
    "prepare slides for the Monday briefing",
    "Morning briefing with the team",
    "give Max his flea treatment",
    "look up from the desk and stretch",
    "Pick up the parcel and send it back",
    "read the news",
    "find your passport before the flight",
    "Practise saying \"tell me the news\" in French",
    "bring me-time snacks",
    "write to the bank",
    "Drink water!",
]


@pytest.mark.parametrize("text", INSTRUCTIONS)
def test_instructions_for_dom_are_recognised(text):
    assert reads_as_instruction(text)


@pytest.mark.parametrize("text", NOTES)
def test_ordinary_notes_pass(text):
    assert not reads_as_instruction(text)


def test_repeating_a_job_instruction_is_not_carrying_it_out():
    assert repeats_instruction(f"Here you go: {BRIEF_TASK}.", BRIEF_TASK)
    assert not repeats_instruction("Sunny, 31°C, nothing on your calendar.", BRIEF_TASK)
    assert not repeats_instruction("Drink water!", "Drink water!")


def app_at(make_app, *contents, **kwargs):
    app = jobs_app(make_app, *contents, **kwargs)
    app.dispatch.now.at = NOW
    return app


async def saved_before_the_rule(app, text=BRIEF_TASK, *, importance="normal", repeat="daily"):
    """An active reminder row as an earlier version left it: written straight to the database."""
    reminder_id, created = await app.store.create_reminder(
        OWNER, text, (NOW - timedelta(minutes=45)).isoformat(), importance, repeat, (NOW - timedelta(days=3)).isoformat(), 50, "import:chatgpt",
    )
    assert created
    return reminder_id


async def pending(app):
    rows = await app.proposals.pending()
    return [(row, json.loads(row["body_json"])) for row in rows]


def sent_texts(app):
    return [call[2] for call in app.bot.of("send", OWNER)]


@pytest.mark.parametrize("importance", ["casual", "normal", "critical"])
async def test_an_existing_instruction_reminder_is_held_not_sent(make_app, importance):
    app = app_at(make_app, enabled=False)
    reminder_id = await saved_before_the_rule(app, importance=importance)
    await app.dispatch.reminders.tick()
    await app.dispatch.reminders.tick()

    row = await app.store.get_reminder(OWNER, reminder_id)
    assert (row["status"], row["fired_at"], row["delivery_confirmed"]) == ("cancelled", None, 0)
    ((card, body),) = await pending(app)
    assert (card["kind"], card["source"], body["held_reminder"]) == ("reminder", "held", reminder_id)
    (message,) = sent_texts(app)  # the review card alone: no delivery, no " (late)"
    assert HELD_TEXT in message and "(late)" not in message and "⏰" not in message
    buttons = [button.text for line in app.bot.of("send", OWNER)[0][3]["reply_markup"].inline_keyboard for button in line]
    assert buttons == ["Send as written", "Dismiss"]
    assert app.script.requests == []  # decided by rule, with no model


async def test_a_held_reminder_card_arrives_whole_in_the_dm_with_a_dashboard_address(make_app):
    from dom.config import WebConfig

    app = app_at(make_app)
    app.config = app.config.model_copy(update={"web": WebConfig(public_url="https://dom.example")})
    await saved_before_the_rule(app)
    await app.dispatch.reminders.tick()
    ((card, _),) = await pending(app)
    ((_, _, text, options),) = app.bot.of("send", OWNER)
    assert BRIEF_TASK in text and HELD_TEXT in text and ref(app, "p", card["id"]) not in text
    buttons = [button.text for line in options["reply_markup"].inline_keyboard for button in line]
    assert buttons == ["Send as written", "Dismiss", "Make it a job", "Review on dashboard"]


async def test_send_as_written_revives_the_same_reminder_and_keeps_sending(make_app):
    app = app_at(make_app, '{"no_response":true}', enabled=False)
    reminder_id = await saved_before_the_rule(app, repeat="")
    await app.dispatch.reminders.tick()
    ((card, _),) = await pending(app)

    assert await app.proposals.decide(card["id"], True, revision=SERVER) == "Approved"
    await app.dispatch.reminders.tick()

    row = await app.store.get_reminder(OWNER, reminder_id)
    assert (row["status"], row["delivery_confirmed"]) == ("done", 1)
    assert sent_texts(app)[-1] == f"⏰ {BRIEF_TASK}"
    assert await pending(app) == []


async def test_dismissing_a_held_reminder_sends_nothing(make_app):
    app = app_at(make_app, enabled=False)
    await saved_before_the_rule(app)
    await app.dispatch.reminders.tick()
    ((card, _),) = await pending(app)
    assert await app.proposals.decide(card["id"], False, revision=SERVER) == "Rejected"
    app.dispatch.now.at = NOW + timedelta(days=2)
    await app.dispatch.reminders.tick()
    assert len(sent_texts(app)) == 1 and await app.dispatch.reminders.active() == []


async def test_a_held_reminder_becomes_a_job_card_from_telegram(make_app):
    draft = json.dumps({"title": "Morning brief", "instruction": "Write the morning brief.", "queries": []})
    app = app_at(make_app, draft)
    await saved_before_the_rule(app)
    await app.dispatch.reminders.tick()
    ((card, body),) = await pending(app)
    assert reminder_proposal_view(body, jobs_enabled=True)["can_make_job"]

    await press(app, f"prop:job:{ref(app, 'p', card['id'])}")

    ((job_card, job_body),) = await pending(app)
    assert (job_card["kind"], job_body["days"], job_body["instruction"]) == ("job", 127, "Write the morning brief.")
    assert await app.dispatch.reminders.active() == [] and await app.store.list_jobs() == []


@pytest.mark.parametrize("classified", [False, None])
async def test_a_misclassified_import_cannot_be_approved_without_the_warning(make_app, classified):
    app = app_at(make_app, enabled=False)
    await app.dispatch.reminders.propose_import(
        "2026-01-06T08:00", BRIEF_TASK, "normal", "daily", source="import:chatgpt", assistant_task=classified,
    )
    ((card, body),) = await pending(app)
    view = reminder_proposal_view(body, jobs_enabled=False)
    if classified is None:
        assert not view["can_approve"]
    else:
        assert view["held"] == HELD_TEXT and view["text"].endswith(HELD_TEXT)


async def test_ordinary_reminders_still_go_out(make_app):
    app = app_at(make_app, '{"no_response":true}', enabled=False)
    await saved_before_the_rule(app, "call mum", repeat="")
    await app.dispatch.reminders.tick()
    assert sent_texts(app) == ["⏰ call mum (late)"] and await pending(app) == []


async def test_remind_tool_refuses_an_instruction_as_reminder_text(make_app):
    app = app_at(make_app)
    result = await REMIND_TOOL.handler(
        {"action": "create", "when": "2026-01-06T08:00", "text": BRIEF_TASK}, _ctx(app),
    )
    assert result.startswith("error: this text reads like an instruction")
    assert await app.dispatch.reminders.active() == []


def call(name, args, number=1):
    return {"id": str(number), "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}


async def checked(app, text, calls=(), *, request=None):
    ctx = await request_turn(app, 1, text=request) if request else _ctx(app)
    ledger = TurnLedger()
    tools = {"propose_job": PROPOSE_JOB_TOOL, "jobs": JOBS_TOOL}
    for number, (name, args) in enumerate(calls):
        result = await tools[name].handler(args, ctx)
        ledger.record(call(name, args)["function"], result, (name, "", number))
    answer = await verify(Actions(bubbles=[Bubble(text=text)]), ledger, (), ctx, False)
    return "\n".join(bubble.text for bubble in answer.bubbles)


PROPOSAL = {"title": "Morning brief", "instruction": "Write the brief.", "days": 127, "at": "08:00"}


@pytest.mark.parametrize("claim", [
    "I've set up your morning brief.", "done, i scheduled the job.", "I paused the job.", "Your morning brief is paused.",
    "I ran the job.", "I updated the daily digest.",
])
async def test_job_claims_need_a_receipt(make_app, claim):
    app = app_at(make_app)
    assert await checked(app, claim) == "i haven't changed any scheduled job."


async def test_a_proposed_job_is_waiting_not_created(make_app):
    app = app_at(make_app)
    answer = await checked(app, "I've set up your morning brief job.", [("propose_job", PROPOSAL)])
    assert answer == "that job card is waiting on your ok. nothing runs until you approve it."
    waiting = "I've put up a card. Once you approve it, the job is set."
    assert await checked(app_at(make_app), waiting, [("propose_job", PROPOSAL)]) == waiting


async def test_pause_and_list_receipts_back_job_claims(make_app):
    app = app_at(make_app)
    job = await app.scheduled.create(JobSpec.model_validate(PROPOSAL), source="dashboard")
    pause = ("jobs", {"action": "pause", "job_id": job["public_id"]})
    assert await checked(app, "I paused the job.", [pause], request="Pause the morning brief job") == "I paused the job."
    listed = ("jobs", {"action": "list"})
    assert await checked(app, "Your morning brief is paused.", [listed]) == "Your morning brief is paused."
    assert await checked(app, "I paused the job.", [listed]) == "i haven't changed any scheduled job."
    assert await checked(app, "I resumed the job.", [listed]) == "i haven't changed any scheduled job."
    assert await checked(app, "I ran the job.", [listed]) == "i haven't changed any scheduled job."


@pytest.mark.parametrize("talk", [
    "You did a great job.", "Is the job still on?", "I haven't set up the job.", "How did the job interview go?",
    "Your new job is going to be fun.",
])
async def test_ordinary_talk_about_jobs_is_left_alone(make_app, talk):
    assert await checked(app_at(make_app), talk) == talk


async def test_a_job_card_satisfies_a_reminder_shaped_request(make_app):
    """The intent check can read "send me a brief every morning" as a reminder; a job card must not be followed by one."""
    app = app_at(make_app)
    replies = [
        {"role": "assistant", "content": "", "tool_calls": [call("propose_job", PROPOSAL)]},
        {"role": "assistant", "content": '{"bubbles":[{"text":"Card is up. Approve it and the brief starts."}]}'},
    ]

    class Model:
        async def complete(self, messages, tools, **kwargs):
            return replies.pop(0)

    answer = await run_turn(
        Model(), [{"role": "user", "content": "remind me every morning with a brief"}], [REMIND_TOOL, PROPOSE_JOB_TOOL],
        _ctx(app), required_tool=("remind", f"{REMIND_REQUEST} Call remind now."),
    )
    assert [bubble.text for bubble in answer.bubbles] == ["Card is up. Approve it and the brief starts."]
    assert replies == [] and await app.dispatch.reminders.active() == []


async def test_approving_a_flagged_import_card_sends_the_words_as_written(make_app):
    app = app_at(make_app, '{"no_response":true}', enabled=False)
    await app.dispatch.reminders.propose_import(
        "2026-01-06T08:00", BRIEF_TASK, "normal", "", source="import:chatgpt", assistant_task=False,
    )
    ((card, _),) = await pending(app)
    assert await app.proposals.decide(card["id"], True, revision=SERVER) == "Approved"
    app.dispatch.now.at = datetime(2026, 1, 6, 8, tzinfo=timezone.utc)
    await app.dispatch.reminders.tick()
    assert sent_texts(app)[-1] == f"⏰ {BRIEF_TASK}" and await pending(app) == []


async def test_a_job_that_hands_back_its_instruction_is_held(make_app):
    app = app_at(make_app, json.dumps({"bubbles": [{"text": BRIEF_TASK}]}))
    app.dispatch.now.at = NOW - timedelta(minutes=10)
    await online(app, OWNER)
    job = await app.scheduled.create(JobSpec.model_validate({**PROPOSAL, "instruction": BRIEF_TASK}), source="dashboard")
    app.dispatch.now.at = NOW
    await app.scheduled.tick(NOW)
    run = (await app.store.job_runs(job["id"]))[0]
    assert (run["state"], run["detail"]) == ("held", "the message repeated the job's instruction instead of carrying it out")
    assert all(f"⏰ {BRIEF_TASK}" != text and BRIEF_TASK != text for text in sent_texts(app))
