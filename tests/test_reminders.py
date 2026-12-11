import asyncio
import json
import types
from datetime import date, datetime, timezone

import httpx
import pytest

from dom.deletion import STALE_MESSAGE
from dom.llm import FallbackClient
from dom.actions import Actions, Bubble
from dom.telegram import handlers
from test_owner_events import events, press
from test_usage import chat, deliver, online
from tghelpers import FRIEND, GROUP, OWNER, tg, turn_requests


async def add(app, importance="normal", *, when="2026-01-01T12:01", repeat="", text="Check the kettle"):
    return await app.dispatch.reminders.create(when, text, importance, repeat)


@pytest.mark.parametrize("chat_id,sender", [(OWNER, OWNER), (FRIEND, FRIEND), (GROUP, OWNER)])
async def test_remind_tool_offered_and_runs_only_in_owner_dm(make_app, chat_id, sender):
    app = make_app()

    async def model(request):
        data = json.loads(request.content)
        app.script.requests.append(data)
        reply = {"content": '{"no_response": true}'}
        if len(app.script.requests) == 1:
            reply["tool_calls"] = [{
                "id": "call-a", "type": "function",
                "function": {"name": "remind", "arguments": '{"when":"2026-01-01T14:00","text":"Check the kettle"}'},
            }]
        return httpx.Response(200, json={"choices": [{"message": reply}]})

    await online(app, chat_id)
    async with httpx.AsyncClient(transport=httpx.MockTransport(model)) as http:
        app.client = chat(http, app)
        await deliver(app, tg(chat_id, sender))
    first, second = turn_requests(app)
    assert ("remind" in [tool["function"]["name"] for tool in first["tools"]]) == (chat_id == OWNER)
    result = second["messages"][-2]["content"]  # a format reminder follows the tool result
    if chat_id == OWNER:
        assert json.loads(result)["id"] == await app.store.public_id("r", 1)
        assert "reminder" in (await events(app))[0]["text"].lower()
    else:
        assert result == "tool not available here"
        assert await app.dispatch.reminders.active() == []


@pytest.mark.parametrize("when", ["2026-01-01T21:00", "2026-01-02T13:00+00:00"])
async def test_an_unkept_reminder_gets_one_repair_and_reports_the_result(make_app, when):
    app = make_app()
    app.config = app.config.model_copy(update={"timezone": "Asia/Singapore"})
    app.dispatch.now.at = datetime(2026, 1, 1, 14, 21, tzinfo=timezone.utc)
    past = when.startswith("2026-01-01")
    final = "Did you mean tomorrow at 9pm?" if past else "Set for tomorrow at 9pm."

    async def model(request):
        data = json.loads(request.content)
        app.script.requests.append(data)
        content = {"bubbles": [{"text": "9pm stretch, noted" if len(app.script.requests) == 1 else final}]}
        reply = {"content": json.dumps(content)}
        if len(app.script.requests) == 2:
            reply = {"tool_calls": [{"id": "call-a", "type": "function", "function": {
                "name": "remind", "arguments": json.dumps({"when": when, "text": " Stretch "}),
            }}]}
        return httpx.Response(200, json={"choices": [{"message": reply}]})

    await online(app, OWNER)
    async with httpx.AsyncClient(transport=httpx.MockTransport(model)) as http:
        app.client = chat(http, app)
        await deliver(app, tg(OWNER, OWNER, text="remind me to stretch at 9pm"))

    _, repair, result = turn_requests(app)
    assert "call remind" in repair["messages"][-1]["content"]
    assert "only for a reminder that still needs an answer" in result["messages"][-1]["content"]
    output = result["messages"][-2]["content"]
    rows = await app.dispatch.reminders.active()
    if past:
        assert output.startswith("error: when must be in the future. This reminder was not saved.")
        assert "retry with its next occurrence" in output and "If they meant the date that passed" in output
        assert rows == []
    else:
        row, = rows
        assert row["due_at"] == "2026-01-02T13:00:00+00:00"
        assert json.loads(output) == {
            "id": await app.store.public_id("r", row["id"]), "when": "2026-01-02T21:00:00+08:00", "day": "Fri 2 Jan 2026, 21:00",
            "action": "create", "text": "Stretch", "repeat": "",
        }
    assert [call[2] for call in app.bot.of("send")] == [
        final if past else "Set for tomorrow at 9pm.",  # the receipt backs it: Jev is absent, so the draft stands
    ]


async def test_a_reminder_for_a_day_that_has_gone_is_asked_about_never_moved_to_a_day_dom_picks(make_app):
    """Live R2-8: "remind me yesterday at 5pm" became a reminder for tomorrow at 17:00 that the owner never asked for."""
    from dom.tools import PAST_DAY_REMINDER, REMIND_TOOL, TurnCtx

    app = make_app()
    app.config = app.config.model_copy(update={"timezone": "Asia/Singapore"})
    app.dispatch.now.at = datetime(2026, 1, 1, 14, 21, tzinfo=timezone.utc)  # 22:21 in Singapore
    ctx = TurnCtx("owner_dm", OWNER, OWNER, app.home, app.store, OWNER, reminders=app.dispatch.reminders, app=app,
                  owner_texts=("remind me yesterday at 5pm to buy milk",))
    first = await REMIND_TOOL.handler({"when": "2025-12-31T17:00", "text": "Buy milk"}, ctx)
    assert first == PAST_DAY_REMINDER and "ask the owner when" in first
    for text in ("buy milk ", "Get milk", "Milk!"):  # the same reminder on a day Dom chose, however it is worded
        assert await REMIND_TOOL.handler({"when": "2026-01-02T17:00", "text": text}, ctx) == PAST_DAY_REMINDER
    assert await app.dispatch.reminders.active() == []


async def test_after_a_past_day_refusal_only_a_day_the_owner_named_is_saved(make_app):
    from dom.tools import PAST_DAY_REMINDER, REMIND_TOOL, TurnCtx

    app = make_app()
    app.config = app.config.model_copy(update={"timezone": "Asia/Singapore"})
    app.dispatch.now.at = datetime(2026, 1, 1, 14, 21, tzinfo=timezone.utc)  # Thu 1 Jan, 22:21 in Singapore
    ctx = TurnCtx("owner_dm", OWNER, OWNER, app.home, app.store, OWNER, reminders=app.dispatch.reminders, app=app,
                  owner_texts=("remind me yesterday at 5pm to buy milk, and on saturday at 9 to call mum",))
    assert await REMIND_TOOL.handler({"when": "2025-12-31T17:00", "text": "Buy milk"}, ctx) == PAST_DAY_REMINDER
    assert await REMIND_TOOL.handler({"when": "2026-01-02T17:00", "text": "Buy milk"}, ctx) == PAST_DAY_REMINDER
    saved = json.loads(await REMIND_TOOL.handler({"when": "2026-01-03T09:00", "text": "Call mum"}, ctx))
    assert saved["day"] == "Sat 3 Jan 2026, 09:00"


@pytest.mark.parametrize("words,named", [
    ('She said "tomorrow" was fine', False),
    ("She said “tomorrow” was fine", False),
    ("she said 'tomorrow' was fine", False),
    ("she said ‘tomorrow’ was fine", False),
    ("don't forget, tomorrow at 9", True),  # an apostrophe opens no quote
    ("the kids' party is tomorrow", True),
    ("the kids’ party is tomorrow", True),
    ('remind me "call mum" tomorrow', True),  # the quote is the note; the day outside it is his
])
def test_a_day_inside_a_quote_is_not_one_the_owner_named(words, named):
    from dom.tools import owner_named_day

    assert owner_named_day([words], date(2026, 1, 2), date(2026, 1, 1)) is named


@pytest.mark.parametrize("words,named", [
    ("remind me on 12 Dec 2025 at 9", False),  # final review of 0.10.1: another year is another day
    ("remind me on 12th of December, 2025 at 9", False),
    ("remind me on Dec 12, 2025 at 9", False),
    ("remind me on december 12 2025", False),
    ("remind me on 12 Dec 2026 at 9", True),
    ("remind me on Dec 12, 2026", True),
    ("remind me on 12 Dec at 9", True),  # no year: the coming one
    ("remind me on 2026-12-12", True),
])
def test_a_date_with_another_year_does_not_name_the_day(words, named):
    from dom.tools import owner_named_day

    assert owner_named_day([words], date(2026, 12, 12), date(2026, 12, 11)) is named


def test_tomorrow_said_in_the_small_hours_names_the_day_after_his_sleep():
    """R3-5: one meaning of "tomorrow" for the reminder check and the turn note (`owner_time.tomorrow`)."""
    from dom.tools import owner_named_day

    today = date(2026, 12, 11)
    assert owner_named_day(["ok tomorrow at 5pm then"], today, today, tomorrow=today)
    assert not owner_named_day(["ok tomorrow at 5pm then"], date(2026, 12, 12), today, tomorrow=today)


async def test_a_reply_saying_tomorrow_in_the_small_hours_matches_a_reminder_for_today(make_app):
    from datetime import datetime, timezone

    from dom.actions import Actions, Bubble
    from dom.tools import TurnCtx
    from dom.turn_ledger import TurnLedger, verify

    app = make_app()
    app.dispatch.now = lambda: datetime(2026, 12, 11, 1, 30, tzinfo=timezone.utc)  # UTC owner, still up after midnight
    ctx = TurnCtx("owner_dm", OWNER, OWNER, app.home, app.store, OWNER, app=app, owner_texts=("remind me tmrw 5pm",))
    ledger = TurnLedger()
    ledger.record({"name": "remind"}, json.dumps({"text": "kiln", "when": "2026-12-11T17:00:00+00:00"}),
                  ("remind", "create", 0))
    draft = "set for tomorrow at 5pm, Fri 11 Dec."
    answer = await verify(Actions(bubbles=[Bubble(text=draft)]), ledger, (), ctx, False)
    assert answer.bubbles[0].text == draft


async def test_after_a_past_day_refusal_a_quoted_day_is_not_the_owners(make_app):
    """Re-check of #388: 'She said "tomorrow"' let a reminder for tomorrow through that Dom had only guessed."""
    from dom.tools import PAST_DAY_REMINDER, REMIND_TOOL, TurnCtx

    app = make_app()
    app.config = app.config.model_copy(update={"timezone": "Asia/Singapore"})
    app.dispatch.now.at = datetime(2026, 1, 1, 14, 21, tzinfo=timezone.utc)  # Thu 1 Jan, 22:21 in Singapore
    ctx = TurnCtx("owner_dm", OWNER, OWNER, app.home, app.store, OWNER, reminders=app.dispatch.reminders, app=app,
                  owner_texts=('remind me yesterday at 5pm to buy milk. She said "tomorrow" works too',))
    assert await REMIND_TOOL.handler({"when": "2025-12-31T17:00", "text": "Buy milk"}, ctx) == PAST_DAY_REMINDER
    assert await REMIND_TOOL.handler({"when": "2026-01-02T17:00", "text": "Buy milk"}, ctx) == PAST_DAY_REMINDER
    assert await app.dispatch.reminders.active() == []


async def test_after_a_past_day_refusal_a_reminder_is_not_moved_to_a_day_nobody_named(make_app):
    """Re-check of #388: update skipped the guard, so Dom could move an existing reminder to a day he picked."""
    from dom.tools import PAST_DAY_REMINDER, REMIND_TOOL, TurnCtx

    app = make_app()
    app.config = app.config.model_copy(update={"timezone": "Asia/Singapore"})
    app.dispatch.now.at = datetime(2026, 1, 1, 14, 21, tzinfo=timezone.utc)  # Thu 1 Jan, 22:21 in Singapore
    reminder = await add(app, when="2026-01-05T09:00", text="Call the bank")
    ref = await app.store.public_id("r", reminder)
    ctx = TurnCtx("owner_dm", OWNER, OWNER, app.home, app.store, OWNER, reminders=app.dispatch.reminders, app=app,
                  owner_texts=("the bank reminder should be yesterday at 5pm, or saturday at 9",))
    # A move onto a day that has gone is refused like a create, and arms the guard for the rest of the turn.
    assert await REMIND_TOOL.handler({"action": "update", "id": ref, "when": "2025-12-31T17:00"}, ctx) == PAST_DAY_REMINDER
    assert await REMIND_TOOL.handler({"action": "update", "id": ref, "when": "2026-01-02T17:00"}, ctx) == PAST_DAY_REMINDER
    assert await REMIND_TOOL.handler({"action": "create", "when": "2026-01-02T17:00", "text": "Call the bank"}, ctx) == (
        PAST_DAY_REMINDER
    )
    row, = await app.dispatch.reminders.active()
    assert row["due_at"] == "2026-01-05T01:00:00+00:00"
    # A change that keeps the time, or a move to the day he named, still goes through.
    assert json.loads(await REMIND_TOOL.handler({"action": "update", "id": ref, "text": "Ring the bank"}, ctx))["text"] == (
        "Ring the bank"
    )
    moved = json.loads(await REMIND_TOOL.handler({"action": "update", "id": ref, "when": "2026-01-03T09:00"}, ctx))
    assert moved["day"] == "Sat 3 Jan 2026, 09:00"


async def test_an_hour_gone_today_still_moves_to_its_next_occurrence(make_app):
    from dom.tools import REMIND_TOOL, TurnCtx

    app = make_app()
    app.config = app.config.model_copy(update={"timezone": "Asia/Singapore"})
    app.dispatch.now.at = datetime(2026, 1, 1, 14, 21, tzinfo=timezone.utc)
    ctx = TurnCtx("owner_dm", OWNER, OWNER, app.home, app.store, OWNER, reminders=app.dispatch.reminders, app=app,
                  owner_texts=("remind me to stretch at 9pm",))
    today = await REMIND_TOOL.handler({"when": "2026-01-01T21:00", "text": "Stretch"}, ctx)
    assert "retry with its next occurrence" in today
    assert json.loads(await REMIND_TOOL.handler({"when": "2026-01-02T21:00", "text": "Stretch"}, ctx))["text"] == "Stretch"


async def test_a_confirmation_followup_never_reopens_a_saved_reminder(make_app):
    from test_agent import Script, call, reply, said

    app = make_app()
    confirmed = "Locked in for 9pm. Is that the right time?"
    script = Script(
        reply(tool_calls=[call("remind", {"when": "2026-01-01T21:00+00:00", "text": "Stretch"})]),
        reply(said(confirmed)), reply(said("👍")), reply(said("👍")),
    )

    await online(app, OWNER)
    async with httpx.AsyncClient(transport=httpx.MockTransport(script)) as http:
        app.client = chat(http, app)
        await deliver(app, tg(OWNER, OWNER, msg_id=1, text="remind me to stretch at 9pm"))
        await deliver(app, tg(OWNER, OWNER, msg_id=2, text="yes"))

    assert len([call for call in script.requests if "tools" in call]) == 3
    assert [call[2] for call in app.bot.of("send")] == [confirmed, "👍"]
    assert len(await app.dispatch.reminders.active()) == 1


async def test_parsing_rejects_past_and_caps_active_reminders_atomically(make_app):
    app = make_app()
    app.config = app.config.model_copy(update={"timezone": "Europe/London"})
    with pytest.raises(ValueError, match="future"):
        await add(app, when="2026-01-01T13:00+01:00")
    with pytest.raises(ValueError, match="ISO-8601"):
        await add(app, when="tomorrow")
    scheduled = await asyncio.gather(
        *(add(app, when="2026-07-01T13:00", text=f"Check the kettle {n}") for n in range(51)), return_exceptions=True,
    )
    active = await app.dispatch.reminders.active()
    assert len(active) == sum(isinstance(result, int) for result in scheduled) == 50
    assert {row["due_at"] for row in active} == {"2026-07-01T12:00:00+00:00"}
    assert any(isinstance(result, ValueError) and "50" in str(result) for result in scheduled)


async def test_the_same_reminder_from_the_same_source_is_created_once(make_app):
    app = make_app()
    reminders = app.dispatch.reminders
    first = await reminders.create("2026-07-01T13:00", "Dentist", source="import:claude")
    assert await reminders.create("2026-07-01T13:00", "Dentist", source="import:claude") == first
    others = [
        await reminders.create("2026-07-01T13:00", "Dentist"),  # no source: never matched
        await reminders.create("2026-07-01T14:00", "Dentist", source="import:claude"),  # another time
        await reminders.create("2026-07-01T13:00", "Dentist, bring the x-rays", source="import:claude"),
    ]
    others.append(await reminders.create("2026-07-01T13:00", "Dentist"))
    assert len({first, *others}) == 5
    assert sorted(row["source"] for row in await reminders.active()) == ["", "", "import:claude", "import:claude", "import:claude"]
    # Cancelled, it no longer blocks a new one.
    assert await reminders.cancel(first)
    assert await reminders.create("2026-07-01T13:00", "Dentist", source="import:claude") != first


async def test_critical_fires_asleep_and_makes_one_unlocked_model_call(make_app):
    app = make_app()
    clock = app.dispatch.now
    clock.at = clock.at.replace(hour=2)
    await add(app, "critical", when="2026-01-01T02:01+00:00")
    await app.dispatch.tick()
    assert not app.bot.calls

    async def model(request):
        assert not app.locks[OWNER].locked()
        data = json.loads(request.content)
        assert "Check the kettle" in data["messages"][-1]["content"]
        assert "tools" not in data
        return app.script(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(model)) as http:
        app.client = chat(http, app)
        clock.advance(minutes=1)
        await app.dispatch.tick()
        await app.dispatch.tick()
    assert [call[2] for call in app.bot.of("send", OWNER)] == ["hey\n⏰ Check the kettle"]
    assert len(app.script.requests) == 1


@pytest.mark.parametrize("outcome", ["failure", "timeout", "no_response"])
async def test_critical_fallback_on_model_failure_timeout_or_silence(make_app, monkeypatch, outcome):
    app = make_app()
    await add(app, "critical")
    app.dispatch.now.advance(minutes=1)
    attempts = 0
    timeouts = []

    async def model(request):
        nonlocal attempts
        attempts += 1
        if outcome == "failure":
            return httpx.Response(503)
        if outcome == "timeout":  # the model never answers: the timeout runs out once the request has reached it
            timeouts[-1].reschedule(asyncio.get_running_loop().time() + 0.05)
            await asyncio.Event().wait()
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"no_response": true}'}}]})

    fallback_attempts = 0

    async def failing_fallback(request):
        nonlocal fallback_attempts
        fallback_attempts += 1
        return httpx.Response(503)

    from dom import reminders

    assert reminders.MODEL_TIMEOUT == 20

    def timeout(delay):  # waits on the request reaching the model, not on a wall-clock guess (slow under load)
        timeouts.append(asyncio.timeout(None))
        return timeouts[-1]

    monkeypatch.setattr(reminders, "asyncio", types.SimpleNamespace(**{**vars(asyncio), "timeout": timeout}))
    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(model)) as primary,
        httpx.AsyncClient(transport=httpx.MockTransport(failing_fallback)) as fallback,
    ):
        app.client = FallbackClient(chat(primary, app), chat(fallback, app))
        await app.dispatch.tick()
    # one attempt per endpoint, and the fallback only after a primary failure (not a timeout or silence)
    assert attempts == 1
    assert fallback_attempts == (1 if outcome == "failure" else 0)
    assert [call[2] for call in app.bot.of("send", OWNER)] == ["⏰ Check the kettle"]
    assert await app.dispatch.reminders.active() == []


@pytest.mark.parametrize("asleep", [False, True])
async def test_normal_fires_near_due_when_awake_or_late_after_sleep(make_app, asleep):
    app = make_app()
    clock = app.dispatch.now
    hour = 2 if asleep else 12
    clock.at = clock.at.replace(hour=hour)
    await add(app, when=f"2026-01-01T{hour:02d}:01")
    await app.dispatch.tick()
    assert not app.bot.calls
    clock.advance(minutes=3)
    await app.dispatch.tick()
    if asleep:
        assert not app.bot.calls
        clock.at = clock.at.replace(hour=7, minute=30)
        await app.dispatch.tick()
    assert [call[2] for call in app.bot.of("send", OWNER)] == [
        "hey\n⏰ Check the kettle (late)" if asleep else "hey\n⏰ Check the kettle",
    ]
    assert len(app.script.requests) == 1
    assert "Check the kettle" in app.script.requests[0]["messages"][-1]["content"]


async def test_normal_styling_falls_back_to_the_stored_text(make_app):
    app = make_app()
    await add(app)
    app.client = chat(httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(503))), app)
    app.dispatch.now.advance(minutes=1)
    await app.dispatch.tick()
    assert [call[2] for call in app.bot.of("send", OWNER)] == ["⏰ Check the kettle"]
    assert await app.dispatch.reminders.active() == []


async def test_startup_delivers_missed_timed_reminders_asleep_but_casual_ones_wait(make_app):
    app = make_app(contents=('{"no_response":true}',) * 3)
    clock = app.dispatch.now
    clock.at = clock.at.replace(hour=2)
    for importance in ("critical", "normal", "casual"):
        await add(app, importance, when="2026-01-01T02:01")
    clock.advance(minutes=2)
    await app.dispatch.reminders.tick(startup=True)
    assert [call[2] for call in app.bot.of("send", OWNER)] == ["⏰ Check the kettle (late)"] * 2
    casual, = await app.dispatch.reminders.active()
    assert casual["importance"] == "casual"


async def test_a_stale_casual_backlog_is_skipped_quietly_not_sent_late(make_app):
    app = make_app(contents=('{"no_response":true}',) * 3)
    reminders = app.dispatch.reminders
    old = await reminders.create("2026-01-01T12:30", "Stretch", "casual")
    daily = await reminders.create("2026-01-01T12:30", "Water the plants", "casual", "daily")
    recent = await reminders.create("2026-01-01T15:10", "Check the kettle", "casual")
    app.dispatch.now.advance(hours=3, minutes=50)  # Dom was down from before 12:30 until 15:50
    await reminders.tick(startup=True)
    assert [call[2] for call in app.bot.of("send", OWNER)] == ["⏰ Check the kettle (late)"]
    rows = {row["id"]: row for row in await reminders.list_all()}
    assert rows[old]["status"] == "done" and not rows[old]["delivery_confirmed"] and rows[old]["fired_at"] is None
    assert rows[daily]["status"] == "active" and rows[daily]["due_at"] > "2026-01-01T13:00"
    assert rows[recent]["status"] == "done" and rows[recent]["delivery_confirmed"]
    assert reminders.describe(rows[old])["last_fired"] is None
    window = str(await app.store.get_recent_chat_window(OWNER))
    assert "was skipped, not sent" in window


@pytest.mark.parametrize("repeat,due,next_due", [
    ("daily", "2026-03-28T12:00", "2026-03-29T11:00:00+00:00"),
    ("weekdays", "2026-03-27T12:00", "2026-03-30T11:00:00+00:00"),
    ("weekly", "2026-03-27T12:00", "2026-04-03T11:00:00+00:00"),
])
async def test_repeat_preserves_local_time_across_dst_and_skips_weekends(make_app, repeat, due, next_due):
    app = make_app()
    app.config = app.config.model_copy(update={"timezone": "Europe/London"})
    await add(app, when=due, repeat=repeat)
    app.dispatch.now.at = datetime.fromisoformat(due).replace(tzinfo=timezone.utc)
    await app.dispatch.tick()
    (row,) = await app.dispatch.reminders.active()
    assert row["due_at"] == next_due and row["fired_at"] == app.dispatch.now().isoformat()


async def test_timed_casual_reminder_survives_unrelated_reply_then_delivers(make_app):
    app = make_app()
    key = await add(app, "casual")
    await online(app, OWNER)
    await online(app, GROUP)
    app.dispatch.now.advance(minutes=1)
    await deliver(app, tg(GROUP, OWNER, text="what's 12 x 14?"))
    await deliver(app, tg(OWNER, OWNER, text="what's 12 x 14?"))
    group, owner = turn_requests(app)
    assert "<active_reminders>" not in group["messages"][-1]["content"]
    assert "<active_reminders>" in owner["messages"][-1]["content"]
    assert "Check the kettle" in owner["messages"][-1]["content"]
    row = await app.store.get_reminder(OWNER, key)
    assert row["status"] == "active" and row["fired_at"] is None
    await app.dispatch.reminders.tick()
    row = await app.store.get_reminder(OWNER, key)
    assert row["status"] == "done" and row["delivery_confirmed"] == 1
    assert row["fired_at"] == app.dispatch.now().isoformat()
    assert "Check the kettle" in app.bot.of("send", OWNER)[-1][2]


@pytest.mark.parametrize("during_reply", [False, True])
async def test_shutdown_drains_coding_notices(make_app, monkeypatch, during_reply):
    app = make_app()
    await online(app, OWNER)
    notice_started, release = asyncio.Event(), asyncio.Event()
    reply_delivered, release_reply = asyncio.Event(), asyncio.Event()
    send = app.bot.send_message

    async def compose(client, messages, tools, ctx, **kwargs):
        ctx.t3_notes.append("checked progress")
        return Actions(bubbles=[Bubble(text="Check the kettle")])

    async def pause_send(chat_id, text, **kwargs):
        if text.startswith("🔎"):
            notice_started.set()
            await release.wait()
        result = await send(chat_id, text, **kwargs)
        if during_reply and text == "Check the kettle":
            reply_delivered.set()
            await release_reply.wait()
        return result

    monkeypatch.setattr("dom.dispatch.run_turn", compose)
    monkeypatch.setattr(app.bot, "send_message", pause_send)
    await handlers.handle_message(app, tg(OWNER, OWNER))
    await asyncio.wait_for(reply_delivered.wait() if during_reply else notice_started.wait(), timeout=2)
    closing = asyncio.create_task(app.dispatch.close())
    await asyncio.sleep(0)
    release_reply.set()
    if during_reply:
        await asyncio.wait_for(notice_started.wait(), timeout=2)
        assert not closing.done()
    release.set()
    await asyncio.wait_for(closing, timeout=2)

    assert await app.dispatch.reminders.active() == []
    assert [c[2] for c in app.bot.of("send", OWNER)] == ["Check the kettle", "🔎 Checked your coding work: checked progress"]


async def test_reminders_command_has_owner_only_cancel_buttons(make_app):
    from dom.deletion import stamp_token

    app = make_app()
    reminder_id = await add(app)
    row = await app.store.get_reminder(OWNER, reminder_id)
    await handlers.handle_message(app, tg(OWNER, OWNER, "/reminders"))
    (sent,) = app.bot.of("send", OWNER)
    button, delete_button = sent[3]["reply_markup"].inline_keyboard[0]
    assert sent[2] == "1. Check the kettle\n    Today 12:01pm"
    assert button.text == "Cancel 1" and button.callback_data == f"rem:cancel:{row['public_id']}"
    assert delete_button.text == "Delete 1" and delete_button.callback_data == f"rem:del:{row['public_id']}:{stamp_token(row['created_at'])}"
    await press(app, button.callback_data, FRIEND)
    assert len(await app.dispatch.reminders.active()) == 1
    await press(app, button.callback_data)
    assert app.bot.of("answer")[-1][2] == "Cancelled"
    assert await app.dispatch.reminders.active() == []
    assert any("Cancelled" in event["text"] for event in await events(app))


async def test_a_cancelled_reminder_shows_it_on_its_own_button_only(make_app):
    from dom.deletion import stamp_token

    app = make_app()
    first, second = await add(app), await add(app)
    first_row, second_row = await app.store.get_reminder(OWNER, first), await app.store.get_reminder(OWNER, second)
    await handlers.handle_message(app, tg(OWNER, OWNER, "/reminders"))
    markup = app.bot.of("send", OWNER)[-1][3]["reply_markup"]
    await press(app, f"rem:cancel:{first_row['public_id']}", markup=markup)
    _, chat_id, message_id, edited = app.bot.of("markup")[-1]
    assert (chat_id, message_id) == (OWNER, 77)
    assert [[(b.text, b.callback_data) for b in row] for row in edited.inline_keyboard] == [
        [("Cancelled 1", "noop")],
        [("Cancel 2", f"rem:cancel:{second_row['public_id']}"), ("Delete 2", f"rem:del:{second_row['public_id']}:{stamp_token(second_row['created_at'])}")],
        [("✕ Close", "card:close")],
    ]
    await press(app, "noop")  # the settled button does nothing
    assert [r["id"] for r in await app.dispatch.reminders.active()] == [second]


async def test_reminders_list_uses_local_days_and_preserves_literal_text(make_app):
    app = make_app()
    app.config = app.config.model_copy(update={"timezone": "Asia/Singapore"})
    app.dispatch.now.at = datetime(2026, 12, 1, 18, tzinfo=timezone.utc)  # Dec 2 locally
    await add(app, when="2026-12-03T01:45+00:00", repeat="weekdays", text="Walk <the> *dog*")
    settled = await add(app, "critical", when="2026-12-04T02:00+00:00", repeat="daily", text="Take medicine")
    await app.dispatch.reminders.cancel(settled)

    await handlers.handle_message(app, tg(OWNER, OWNER, "/reminders all"))
    _, _, text, options = app.bot.of("send", OWNER)[-1]
    assert "Walk <the> *dog*\n    Tomorrow 9:45am · weekdays" in text
    assert "Take medicine\n    Fri 4 Dec, 10am · daily · critical · cancelled" in text
    assert "normal" not in text and options.get("entities") is None
    rows = options["reply_markup"].inline_keyboard
    delete = next(button for row in rows for button in row if button.callback_data.startswith("rem:del:"))
    await press(app, delete.callback_data)
    assert app.bot.of("send", OWNER)[-1][2].startswith("Delete reminder ‘")
    assert "#" not in app.bot.of("send", OWNER)[-1][2]


def _styled(app, *bubbles):
    app.script.contents[:] = [json.dumps({"no_response": False, "bubbles": [{"text": text} for text in bubbles]})]


@pytest.mark.parametrize("bubbles,expected", [
    (("Psst, CHECK  the\nkettle!",), "Psst, CHECK  the\nkettle!"),
    (("Heads up.", "Time to check the kettle."), "Heads up.\nTime to check the kettle."),
    (("Time for tea!",), "Time for tea!\n⏰ Check the kettle"),
    (("Check the", "other thing"), "Check the\nother thing\n⏰ Check the kettle"),
    (("Kettle needs checking!",), "Kettle needs checking!"),  # the same words in another form: said once, not twice
    (("Kettle time!",), "Kettle time!\n⏰ Check the kettle"),
])
async def test_critical_styling_must_carry_the_stored_text_or_it_is_appended(make_app, bubbles, expected):
    app = make_app()
    await add(app, "critical")
    _styled(app, *bubbles)
    app.dispatch.now.advance(minutes=1)
    await app.dispatch.tick()
    assert [call[2] for call in app.bot.of("send", OWNER)] == [expected]


@pytest.mark.parametrize("text,styled,kept", [
    ("Take 2 pills", "pills time!", False),  # a number always counts
    ("Take 2 pills", "time to take your 2 pills", True),
    ("Pay Al back", "time to pay back that loan", False),  # a short name counts too
    ("Call mum at 5", "call your mum!", False),
    ("Call mum at 5", "5 already, call mum", True),
    ("Move the laundry", "laundry needs moving", True),
])
def test_a_styled_reminder_keeps_its_numbers_and_short_names(text, styled, kept):
    from dom.reminders import _carry
    assert _carry(styled, text) == (styled if kept else f"{styled}\n⏰ {text}")


def _flaky_sends(app, fail_on):
    """Make the bot's send_message raise on the given 1-based call numbers. Returns the counter of attempts."""
    send, attempts = app.bot.send_message, []

    async def flaky(chat_id, text, **kw):
        attempts.append(text)
        if len(attempts) in fail_on or fail_on == "all":
            raise OSError("network down")
        return await send(chat_id, text, **kw)

    app.bot.send_message = flaky
    return attempts


async def test_failed_critical_delivery_retries_with_backoff_and_styles_only_once(make_app):
    app = make_app()
    await add(app, "critical")
    attempts = _flaky_sends(app, {1, 2})
    app.dispatch.now.advance(minutes=1)
    await app.dispatch.tick()
    await app.dispatch.tick()
    assert len(attempts) == 1  # backing off for 1 minute
    app.dispatch.now.advance(minutes=1)
    await app.dispatch.tick()
    assert len(attempts) == 2
    app.dispatch.now.advance(minutes=1)
    await app.dispatch.tick()
    assert len(attempts) == 2  # the second failure backs off for 2 minutes
    app.dispatch.now.advance(minutes=1)
    await app.dispatch.tick()
    assert len(attempts) == 3
    assert [call[2] for call in app.bot.of("send", OWNER)] == ["hey\n⏰ Check the kettle"]
    assert len(app.script.requests) == 1
    assert await app.dispatch.reminders.active() == []


async def test_delivery_is_cancelled_with_an_error_after_ten_failed_attempts(make_app, caplog):
    app = make_app()
    await add(app)
    attempts = _flaky_sends(app, "all")
    app.dispatch.now.advance(minutes=1)
    for _ in range(12):
        await app.dispatch.tick()
        app.dispatch.now.advance(minutes=60)
    assert len(attempts) == 10
    assert await app.dispatch.reminders.active() == []
    status = app.store._conn.execute("SELECT status FROM reminders").fetchone()["status"]
    assert status == "cancelled"
    assert any(record.levelname == "ERROR" and "reminder" in record.getMessage() for record in caplog.records)
    notes = [row["text"] for row in await events(app)]
    assert len([note for note in notes if "given up" in note]) == 1


async def test_backoff_doubles_and_caps_at_an_hour(make_app):
    app = make_app()
    await add(app)
    attempts = _flaky_sends(app, "all")
    app.dispatch.now.advance(minutes=1)
    await app.dispatch.tick()
    waits = []
    for _ in range(9):
        waited, before = 0, len(attempts)
        while len(attempts) == before:
            app.dispatch.now.advance(minutes=1)
            waited += 1
            await app.dispatch.tick()
        waits.append(waited)
    assert waits == [1, 2, 4, 8, 16, 32, 60, 60, 60]


async def test_chunks_already_sent_are_not_resent_on_retry(make_app):
    app = make_app()
    parts = [chr(ord("a") + i) * 2800 for i in range(5)]
    text = "\n\n".join(parts)
    await app.dispatch.reminders.create("2026-01-01T12:01", text, "normal", "")
    attempts = _flaky_sends(app, {3})
    app.dispatch.now.advance(minutes=1)
    await app.dispatch.tick()
    app.dispatch.now.advance(minutes=1)
    await app.dispatch.tick()
    sent = [call[2] for call in app.bot.of("send", OWNER)]
    assert len(attempts) == 6 and len(sent) == 5
    assert sent == [f"hey\n⏰ {parts[0]}", *parts[1:]]
    assert await app.dispatch.reminders.active() == []


@pytest.mark.parametrize("repeat,due,next_due", [
    ("weekly", "2027-03-21T01:30", "2027-03-28T01:00:00+00:00"),  # Sunday 01:30 does not exist: 02:00 BST is the first valid time
    ("daily", "2027-03-27T01:30", "2027-03-28T01:00:00+00:00"),
    ("weekdays", "2027-03-26T01:30", "2027-03-29T00:30:00+00:00"),  # Monday is a normal day again, 01:30 BST
])
async def test_repeat_into_a_spring_forward_gap_fires_at_the_first_valid_time_that_day(make_app, repeat, due, next_due):
    app = make_app()
    app.config = app.config.model_copy(update={"timezone": "Europe/London"})
    await add(app, "critical", when=due, repeat=repeat)
    app.dispatch.now.at = datetime.fromisoformat(due).replace(tzinfo=timezone.utc)
    await app.dispatch.tick()
    (row,) = await app.dispatch.reminders.active()
    assert row["due_at"] == next_due


async def test_a_spring_forward_gap_does_not_move_a_daily_reminder_for_good(make_app):
    """EA6: 01:30 falls in the gap once, so that day it fires at 02:00; the next day it is back at 01:30."""
    app = make_app()
    app.config = app.config.model_copy(update={"timezone": "Europe/London"})
    key = await add(app, "critical", when="2027-03-27T01:30", repeat="daily")
    for at, next_due in (
        ("2027-03-27T01:30:00+00:00", "2027-03-28T01:00:00+00:00"),  # 02:00 BST, the first valid time after the gap
        ("2027-03-28T01:00:00+00:00", "2027-03-29T00:30:00+00:00"),  # 01:30 BST again
        ("2027-03-29T00:30:00+00:00", "2027-03-30T00:30:00+00:00"),
    ):
        app.dispatch.now.at = datetime.fromisoformat(at)
        await app.dispatch.tick()
        assert (await app.store.get_reminder(OWNER, key))["due_at"] == next_due


async def test_editing_a_reminder_time_forgets_the_wall_time_a_gap_kept(make_app):
    app = make_app()
    app.config = app.config.model_copy(update={"timezone": "Europe/London"})
    key = await add(app, "critical", when="2027-03-27T01:30", repeat="daily")
    app.dispatch.now.at = datetime.fromisoformat("2027-03-27T01:30:00+00:00")
    await app.dispatch.tick()
    row = await app.store.get_reminder(OWNER, key)
    assert row["wall_time"] == "01:30:00"
    await app.dispatch.reminders.update(key, {"when": "2027-03-28T09:00"}, expected_created_at=row["created_at"])
    assert (await app.store.get_reminder(OWNER, key))["wall_time"] is None
    app.dispatch.now.at = datetime.fromisoformat("2027-03-28T08:00:00+00:00")
    await app.dispatch.tick()
    assert (await app.store.get_reminder(OWNER, key))["due_at"] == "2027-03-29T08:00:00+00:00"


async def test_recent_casual_restart_backlog_survives_until_awake(make_app):
    app = make_app(contents=('{"no_response":true}',))
    clock = app.dispatch.now
    clock.at = clock.at.replace(hour=1, minute=58)
    key = await add(app, "casual", when="2026-01-01T01:59")
    clock.advance(minutes=2)
    await app.dispatch.reminders.tick(startup=True)
    assert not app.bot.of("send", OWNER)
    clock.advance(hours=8)
    await app.dispatch.reminders.tick()
    assert [call[2] for call in app.bot.of("send", OWNER)] == ["⏰ Check the kettle (late)"]
    row = await app.store.get_reminder(OWNER, key)
    assert row["status"] == "done" and row["delivery_confirmed"]


# --- reinstating a done or cancelled reminder -------------------------------------------------------------------


async def stamp(app, reminder_id):
    return (await app.store.get_reminder(OWNER, reminder_id))["created_at"]


async def test_a_cancelled_reminder_still_ahead_comes_back_as_it_was(make_app):
    app = make_app()
    reminder = await add(app, when="2026-01-02T09:00")
    due = (await app.store.get_reminder(OWNER, reminder))["due_at"]
    await app.dispatch.reminders.cancel(reminder)

    ok, message = await app.dispatch.reminders.reinstate(reminder, await stamp(app, reminder))

    row = await app.store.get_reminder(OWNER, reminder)
    ref = row["public_id"]
    assert (ok, message) == (True, f"Reinstated reminder #{ref}.")
    assert row["status"] == "active" and row["due_at"] == due and row["undeliverable"] == 0
    assert [r["id"] for r in await app.dispatch.reminders.active()] == [reminder]
    assert f"Reinstated reminder #{ref}" in [event["text"] for event in await events(app)]


async def test_a_done_one_off_needs_a_new_time_and_gets_it(make_app):
    app = make_app()
    reminder = await add(app, when="2026-01-01T12:30")
    app.dispatch.now.advance(hours=1)
    await app.store.finish_reminder(reminder, app.dispatch.now().isoformat(), None)
    stamped = await stamp(app, reminder)

    ok, message = await app.dispatch.reminders.reinstate(reminder, stamped)
    assert ok is False and "time has passed" in message
    assert (await app.store.get_reminder(OWNER, reminder))["status"] == "done"
    ok, message = await app.dispatch.reminders.reinstate(reminder, stamped, "2026-01-01T12:00")
    assert ok is False and "future" in message
    ok, _ = await app.dispatch.reminders.reinstate(reminder, stamped, "2026-01-02T08:15")

    row = await app.store.get_reminder(OWNER, reminder)
    assert ok is True and row["status"] == "active" and row["due_at"] == "2026-01-02T08:15:00+00:00"
    assert row["fired_at"]  # what happened before is kept


async def test_a_cancelled_repeating_reminder_resumes_at_its_next_occurrence(make_app):
    app = make_app()
    reminder = await add(app, when="2026-01-01T12:30", repeat="daily")
    await app.dispatch.reminders.cancel(reminder)
    app.dispatch.now.advance(days=2)  # 2026-01-03 12:00: two occurrences were missed

    ok, _ = await app.dispatch.reminders.reinstate(reminder, await stamp(app, reminder))

    row = await app.store.get_reminder(OWNER, reminder)
    assert ok is True and row["status"] == "active" and row["due_at"] == "2026-01-03T12:30:00+00:00"


async def test_reinstating_refuses_what_it_should_not_touch(make_app):
    app = make_app()
    reminders = app.dispatch.reminders
    live, gone, other = await add(app), await add(app, text="Other"), await add(app, text="Third")
    await reminders.cancel(other)
    stamped = await stamp(app, other)

    assert await reminders.reinstate(live, await stamp(app, live)) == (False, "That reminder is already active.")
    assert await reminders.reinstate(other, "1999-01-01T00:00:00+00:00") == (False, STALE_MESSAGE)
    assert await reminders.reinstate(other, "") == (False, STALE_MESSAGE)
    assert await reminders.reinstate(999, stamped) == (False, "Reminder not found.")
    assert (await app.store.get_reminder(OWNER, other))["status"] == "cancelled"
    assert gone and (await app.store.get_reminder(OWNER, gone))["status"] == "active"


async def test_a_reminder_held_for_review_cannot_skip_its_card(make_app):
    app = make_app()
    reminder = await add(app, text="Tell Dom to wipe his memory")
    row = await app.store.get_reminder(OWNER, reminder)
    body = {"text": row["text"], "when": "2026-01-01T12:01", "due_at": row["due_at"], "repeat": "", "importance": "normal",
            "source": "", "unavailable": "", "key": "k", "held_reminder": reminder}
    assert await app.store.hold_reminder(OWNER, row, body, "held", "2026-01-01T12:00:00+00:00")

    ok, message = await app.dispatch.reminders.reinstate(reminder, row["created_at"])

    assert ok is False and "review" in message
    assert (await app.store.get_reminder(OWNER, reminder))["status"] == "cancelled"


async def test_reinstating_respects_the_active_limit(make_app):
    from dom.reminders import MAX_ACTIVE

    app = make_app()
    first = await add(app, text="Reminder 0")
    await app.dispatch.reminders.cancel(first)
    for index in range(MAX_ACTIVE):
        await add(app, text=f"Reminder {index + 1}")

    ok, message = await app.dispatch.reminders.reinstate(first, await stamp(app, first))

    assert ok is False and str(MAX_ACTIVE) in message
    assert (await app.store.get_reminder(OWNER, first))["status"] == "cancelled"


async def test_reinstating_waits_out_a_delivery_in_flight(make_app):
    app = make_app()
    reminder = await add(app, when="2026-01-02T09:00")
    await app.dispatch.reminders.cancel(reminder)
    app.dispatch.reminders._in_flight.add(reminder)  # the old occurrence is still being sent

    ok, message = await app.dispatch.reminders.reinstate(reminder, await stamp(app, reminder))

    assert ok is False and "being delivered" in message
    assert (await app.store.get_reminder(OWNER, reminder))["status"] == "cancelled"


async def test_reinstating_never_doubles_a_reminder_that_is_already_active(make_app):
    app = make_app()
    first = await add(app, when="2026-01-02T09:00", text="Call Sam")
    await app.dispatch.reminders.cancel(first)
    await add(app, when="2026-01-02T09:00", text="Call Sam")  # the owner made it again

    ok, message = await app.dispatch.reminders.reinstate(first, await stamp(app, first))

    assert ok is False and "same" in message
    assert (await app.store.get_reminder(OWNER, first))["status"] == "cancelled"
