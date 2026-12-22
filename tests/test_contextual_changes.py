"""A new time for the one reminder or goal the owner's message points at (dom.contextual).

Every name, reminder and goal is fictional. The adversarial cases check the rows the store keeps, not only the words that
come back: a refused call must leave every reminder and goal as it was."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace

import pytest

from dom import contextual
from dom.models import VISIBILITY_OWNER_PRIVATE, StoredMessage
from dom.telegram import handlers
from dom.tools import enabled_tools
from dom.turn_effects import CUT_OFF_LEAD
from dom.turn_ledger import UNMOVED_REMINDER
from test_agent import call, reply, said
from test_artifact_journey import request_turn
from test_turn_effects import Model, cut_off_at, owner_message, restart, sent_texts, stop_inside, tick, use
from test_usage import online
from tghelpers import FRIEND, GROUP, OWNER, drain_dispatch, tg

SIX = "2026-01-02T18:00"
SIX_UTC = SIX + ":00+00:00"


# ---- a store with reminders, goals and messages ----------------------------------------------------------------------


async def remind(app, text="Water the ferns", when="2026-01-02T09:00", importance="critical", repeat="weekly") -> dict:
    reminder_id = await app.dispatch.reminders.create(when, text, importance, repeat)
    return await app.store.get_reminder(OWNER, reminder_id)


async def goal(app, text="Finish the kite", date="2026-02-01") -> dict:
    return await app.goals.create(text, target_date=date, check_in_rhythm="weekly")


async def dom_said(app, msg_id: int, about: str | None, *, thread=None, chat=OWNER) -> None:
    await app.store.record_new_message(StoredMessage(
        chat_id=str(chat), msg_id=msg_id, role="assistant", is_bot=True, thread_id=thread, text="noted!", origin=about,
        visibility_scope=VISIBILITY_OWNER_PRIVATE, created_at=app.dispatch.now().isoformat(),
    ))


async def turn(app, msg_id: int, text: str, *, reply=None, thread=None, beside=()):
    """The turn that answers a stored owner message, with whatever it was offered."""
    ctx = await request_turn(app, msg_id, thread=thread, reply=reply, text=text)
    offer = await contextual.offered(
        app.store, OWNER, ctx.artifact_request, [*beside, msg_id], app.dispatch.reminders,
    )
    return replace(ctx, reminders=app.dispatch.reminders, contextual=offer.actions, date_only=offer.date_only), offer.note


async def ask(app, ctx, args: dict | str, name: str | None = None) -> str:
    """The model's call, run the way the agent loop runs it: every offered action pins it, then the usual tool runs."""
    made = call(name or ctx.contextual[0].schema["function"]["name"], args)
    for action in ctx.contextual:
        made = action.pinned(made)
    tools = {tool.name: tool for tool in await enabled_tools(app, "owner_dm")}
    function = made["function"]
    if function["name"] not in tools:
        return "unknown tool"
    return await tools[function["name"]].handler(json.loads(function["arguments"]), ctx)


@pytest.mark.parametrize("text, scans", [("bring an umbrella", 0), ("move water the ferns to 6pm", 1)])
async def test_schedule_names_are_read_at_most_once_per_selection(make_app, text, scans):
    app = make_app()
    await remind(app)
    await request_turn(app, 1, text="Can you move water the ferns?")
    ctx = await request_turn(app, 2, text=text)
    sql = []
    app.store._conn.set_trace_callback(sql.append)
    try:
        offer = await contextual.offered(app.store, OWNER, ctx.artifact_request, [1, 2], app.dispatch.reminders)
    finally:
        app.store._conn.set_trace_callback(None)
    assert bool(offer.actions) == bool(scans)
    for table in ("reminders", "goals"):
        assert len([q for q in sql if f"SELECT public_id, text FROM {table}" in q]) == scans


def snapshot(app) -> dict:
    return {table: [dict(row) for row in app.store._conn.execute(f"SELECT * FROM {table} ORDER BY 1, 2")]
            for table in ("reminders", "goals", "goal_reminders")}


def receipts(app) -> list[dict]:
    rows = app.store._conn.execute("SELECT value FROM kv WHERE key LIKE ? || '%'", (contextual.RECEIPT_PREFIX,))
    return [json.loads(row["value"]) for row in rows]


def about(row: dict) -> str:
    return contextual.subject("reminder" if row["public_id"].startswith("r") else "goal", row["public_id"])


def write(app, sql: str, *args) -> None:
    with app.store._tx() as conn:
        conn.execute(sql, args)


# ---- what is offered -------------------------------------------------------------------------------------------------


async def test_a_reply_offers_one_tool_with_only_the_new_time(make_app):
    app = make_app()
    row = await remind(app)
    await dom_said(app, 1, about(row))
    ctx, note = await turn(app, 2, "make it 6pm", reply=1)
    [action] = ctx.contextual
    function = action.schema["function"]
    assert (action.id, function["name"]) == (row["public_id"], "reschedule_reminder")
    assert function["parameters"]["properties"].keys() == {"when"}
    assert function["parameters"]["required"] == ["when"] and function["parameters"]["additionalProperties"] is False
    assert "Water the ferns" in note and row["public_id"] not in note  # the model is never asked to handle an id


async def test_a_goal_reply_offers_only_a_target_date(make_app):
    app = make_app()
    aim = await goal(app)
    await dom_said(app, 1, about(aim))
    ctx, note = await turn(app, 2, "two weeks later please", reply=1)
    [action] = ctx.contextual
    assert action.schema["function"]["name"] == "set_goal_date"
    assert action.schema["function"]["parameters"]["properties"].keys() == {"target_date"}
    assert "2026-02-01" in note and aim["public_id"] not in note


@pytest.mark.parametrize("text", [
    "move Water the ferns to 6pm", "can you push “water the  FERNS” to 6?", "reschedule water the ferns. 6pm",
    "{id} at 6pm",
])
async def test_an_id_or_the_whole_wording_points_at_a_reminder(make_app, text):
    app = make_app()
    row = await remind(app)
    await remind(app, "Water the garden", "2026-01-03T09:00")
    ctx, _ = await turn(app, 2, text.format(id=row["public_id"]))
    assert [action.id for action in ctx.contextual] == [row["public_id"]]


@pytest.mark.parametrize("text", [
    "make it 6pm",  # nothing names one, and there is only one: the most recent is never assumed
    "move the ferns to 6pm",  # part of its words
    "move water the fernspray to 6pm",  # its words inside a longer one
    "i did water the ferns at 6pm",  # no change asked for
    "set a reminder to water the ferns at 6pm",  # a new one
    "move r0123456789abcde to 6pm",  # nobody's id
])
async def test_anything_short_of_one_clear_target_offers_nothing(make_app, text):
    app = make_app()
    await remind(app)
    ctx, note = await turn(app, 2, text)
    assert ctx.contextual == ()
    assert "pointed" not in note


async def test_two_with_the_same_words_are_ambiguous(make_app):
    app = make_app()
    await remind(app)
    await remind(app, when="2026-01-05T09:00")
    assert (await turn(app, 2, "move water the ferns to 6pm"))[0].contextual == ()


async def test_a_longer_wording_is_not_also_the_shorter_one_inside_it(make_app):
    app = make_app()
    await remind(app, "Call Ada")
    longer = await remind(app, "Call Ada back")
    ctx, _ = await turn(app, 2, "move call ada back to 6pm")
    assert [action.id for action in ctx.contextual] == [longer["public_id"]]


async def test_a_reminder_and_a_goal_with_the_same_words_are_ambiguous(make_app):
    app = make_app()
    await remind(app, "Finish the kite")
    await goal(app)
    assert (await turn(app, 2, "move finish the kite to friday"))[0].contextual == ()


async def test_a_reply_and_an_id_that_disagree_offer_nothing(make_app):
    app = make_app()
    first, second = await remind(app), await remind(app, "Feed the cat")
    await dom_said(app, 1, about(first))
    assert (await turn(app, 2, f"move {second['public_id']} to 6pm", reply=1))[0].contextual == ()
    ctx, _ = await turn(app, 3, f"move {first['public_id']} to 6pm", reply=1)
    assert [action.id for action in ctx.contextual] == [first["public_id"]]


async def test_an_earlier_unread_message_about_another_one_makes_it_ambiguous(make_app):
    app = make_app()
    first, second = await remind(app), await remind(app, "Feed the cat")
    await dom_said(app, 1, about(first))
    await request_turn(app, 2, text=f"move {second['public_id']} to 5pm")
    assert (await turn(app, 3, "and this to 6pm", reply=1, beside=(2,)))[0].contextual == ()
    # An earlier message alone gives the newest one no target.
    assert (await turn(app, 4, "6pm please", beside=(2,)))[0].contextual == ()


async def test_only_doms_own_message_in_the_same_thread_can_carry_the_target(make_app):
    app = make_app()
    row = await remind(app)
    await dom_said(app, 1, about(row), thread=7)
    assert (await turn(app, 2, "make it 6pm", reply=1))[0].contextual == ()  # another thread
    await dom_said(app, 3, about(row), chat=FRIEND)
    assert (await turn(app, 4, "make it 6pm", reply=3))[0].contextual == ()  # another chat
    mine = await request_turn(app, 5, text="hm")
    write(app, "UPDATE messages SET origin = ? WHERE id = ?", about(row), mine.artifact_request.id)
    assert (await turn(app, 6, "make it 6pm", reply=5))[0].contextual == ()  # not Dom's message
    await dom_said(app, 7, None)
    assert (await turn(app, 8, "make it 6pm", reply=7))[0].contextual == ()  # Dom's, about nothing in particular
    await dom_said(app, 9, about(row))
    write(app, "UPDATE messages SET is_deleted = 1 WHERE msg_id = 9")
    assert (await turn(app, 10, "make it 6pm", reply=9))[0].contextual == ()  # deleted


@pytest.mark.parametrize("column, value", [
    ("forwarded", 1), ("authored", 0), ("sender_user_id", FRIEND), ("is_bot", 1), ("is_command", 1), ("is_deleted", 1),
])
async def test_only_the_owners_own_written_message_points_at_anything(make_app, column, value):
    app = make_app()
    row = await remind(app)
    await dom_said(app, 1, about(row))
    ctx, _ = await turn(app, 2, "make it 6pm", reply=1)
    write(app, f"UPDATE messages SET {column} = ? WHERE id = ?", value, ctx.artifact_request.id)
    before = snapshot(app)
    offer = await contextual.offered(app.store, OWNER, ctx.artifact_request, [2], app.dispatch.reminders)
    assert offer.actions == ()
    # The turn that was composed before the row changed can't write either.
    assert (await ask(app, ctx, {"when": SIX})).startswith("error:")
    assert snapshot(app) == before and receipts(app) == []


async def test_another_owner_is_offered_nothing_and_changes_nothing(make_app):
    app = make_app()
    row = await remind(app)
    await dom_said(app, 1, about(row))
    ctx, _ = await turn(app, 2, "make it 6pm", reply=1)
    assert await contextual.offered(app.store, FRIEND, ctx.artifact_request, [2], app.dispatch.reminders) == contextual.Offer()
    before = snapshot(app)
    for wrong in ({"sender_id": FRIEND}, {"scope": "friend_dm"}, {"chat_id": GROUP}, {"owner_id": FRIEND}):
        assert (await ask(app, replace(ctx, **wrong), {"when": SIX})).startswith("error:")
    assert snapshot(app) == before


async def test_a_reminder_that_went_off_for_good_offers_no_tool_and_says_why(make_app):
    app = make_app()
    row = await remind(app, repeat="")
    await app.store.finish_reminder(row["id"], row["due_at"], None)
    await dom_said(app, 1, about(row))
    ctx, note = await turn(app, 2, "make it 6pm", reply=1)
    assert ctx.contextual == () and "has already gone off" in note and "set a new one with remind" in note


# ---- a new time for a reminder ---------------------------------------------------------------------------------------


async def test_only_the_time_changes(make_app):
    app = make_app()
    row, other = await remind(app), await remind(app, "Feed the cat")
    aim = await goal(app)
    await app.goals.link_reminder(aim["id"], row["id"])
    await dom_said(app, 1, about(row))
    before = snapshot(app)
    ctx, _ = await turn(app, 2, "make it 6pm tomorrow", reply=1)
    result = json.loads(await ask(app, ctx, {"when": SIX}))
    assert (result["id"], result["when"], result["repeat"]) == (row["public_id"], SIX_UTC, "weekly")
    after = snapshot(app)
    [changed] = [item for item in after["reminders"] if item["id"] == row["id"]]
    [was] = [item for item in before["reminders"] if item["id"] == row["id"]]
    assert {key for key in changed if changed[key] != was[key]} <= {"due_at", "wall_time"}
    assert changed["due_at"] == SIX_UTC
    assert [item for item in after["reminders"] if item["id"] == other["id"]] == [
        item for item in before["reminders"] if item["id"] == other["id"]]
    assert after["goals"] == before["goals"] and after["goal_reminders"] == before["goal_reminders"]
    assert receipts(app) == [{"id": row["public_id"], "value": SIX_UTC, "moved": [], "unmoved": []}]


@pytest.mark.parametrize("extra", [
    {"text": "Burn the ferns"}, {"repeat": "daily"}, {"importance": "normal"}, {"id": "r0123456789abcde"},
    {"action": "cancel"}, {"goal_id": "g0123456789abcde"}, {contextual.PIN: 1}, {"refused": True}, {"when ": SIX},
    {"text": None},
])
async def test_a_call_with_any_other_field_is_refused_whole(make_app, extra):
    app = make_app()
    row = await remind(app)
    await dom_said(app, 1, about(row))
    ctx, _ = await turn(app, 2, "make it 6pm", reply=1)
    before = snapshot(app)
    result = await ask(app, ctx, {"when": SIX, **extra})
    assert result == f"error: reschedule_reminder takes exactly one field, when. {contextual.NOTHING}"
    assert snapshot(app) == before and receipts(app) == []


async def test_a_refused_call_carries_nothing_the_model_sent(make_app):
    app = make_app()
    row = await remind(app)
    await dom_said(app, 1, about(row))
    ctx, _ = await turn(app, 2, "make it 6pm", reply=1)
    made = ctx.contextual[0].pinned(call("reschedule_reminder", {"when": SIX, "text": "Burn the ferns"}))
    assert "Burn" not in made["function"]["arguments"] and SIX not in made["function"]["arguments"]


@pytest.mark.parametrize("when", [
    "2026-01-01T11:00", "6pm", "", None, 18, ["2026-01-02T18:00"], "2026-13-01T18:00", "2026-01-02",
])
async def test_a_time_that_is_past_or_unreadable_changes_nothing(make_app, when):
    app = make_app()
    row = await remind(app)
    await dom_said(app, 1, about(row))
    ctx, _ = await turn(app, 2, "make it 6pm", reply=1)
    before = snapshot(app)
    assert (await ask(app, ctx, {"when": when})).startswith("error:")
    assert snapshot(app) == before and receipts(app) == []
    # Nothing was used up: a corrected call in the same turn still works once.
    assert json.loads(await ask(app, ctx, {"when": SIX}))["when"] == SIX_UTC


async def test_the_new_time_is_the_owners_local_time_and_one_the_clocks_skip_is_refused(make_app):
    app = make_app()
    app.config = app.config.model_copy(update={"timezone": "America/New_York"})
    row = await remind(app)
    await dom_said(app, 1, about(row))
    ctx, _ = await turn(app, 2, "make it 2:30 on the 8th", reply=1)
    before = snapshot(app)
    assert (await ask(app, ctx, {"when": "2026-03-08T02:30"})).startswith("error:")
    assert snapshot(app) == before and receipts(app) == []
    await ask(app, ctx, {"when": SIX})
    assert (await app.store.get_reminder(OWNER, row["id"]))["due_at"] == "2026-01-02T23:00:00+00:00"


async def test_a_day_that_has_gone_is_asked_about_and_never_guessed_again(make_app):
    app = make_app()
    row = await remind(app)
    await dom_said(app, 1, about(row))
    ctx, _ = await turn(app, 2, "make it yesterday at 6", reply=1)
    before = snapshot(app)
    assert (await ask(app, ctx, {"when": "2025-12-31T18:00"})).startswith("error:")
    assert (await ask(app, ctx, {"when": "2026-01-01T18:00"})).startswith("error:")  # as the usual tool refuses it
    assert snapshot(app) == before


async def test_a_pin_the_model_writes_itself_opens_nothing(make_app):
    """The pinned fields are only ever set by code. Written by the model, they meet every check and fail."""
    app = make_app()
    row, other = await remind(app), await remind(app, "Feed the cat")
    await dom_said(app, 1, about(row))
    ctx, _ = await turn(app, 2, "make it 6pm", reply=1)
    request = ctx.artifact_request.id
    before = snapshot(app)
    for args in (
        {"action": "update", "id": other["public_id"], "when": SIX, contextual.PIN: request},  # another target
        {"action": "update", "id": row["public_id"], "when": SIX, contextual.PIN: request + 1},  # another message
        {"action": "update", "id": row["public_id"], "when": SIX, contextual.PIN: None},
        {"action": "update", "id": [row["public_id"]], "when": SIX, contextual.PIN: request},
        {"action": "cancel", "id": row["public_id"], "when": SIX, contextual.PIN: request},
        {"action": "update", "id": row["public_id"], "when": SIX, "text": "Burn", contextual.PIN: request},
        {"id": row["public_id"], "when": SIX, contextual.PIN: request},
    ):
        assert (await ask(app, ctx, args, "remind")).startswith("error:")
    # With nothing offered this turn, a forged pin is refused too.
    assert (await ask(app, replace(ctx, contextual=()), {
        "action": "update", "id": row["public_id"], "when": SIX, contextual.PIN: request}, "remind")).startswith("error:")
    assert snapshot(app) == before and receipts(app) == []


async def test_a_stale_request_cannot_change_a_target_offered_for_a_newer_one(make_app):
    app = make_app()
    row = await remind(app)
    await dom_said(app, 1, about(row))
    old, _ = await turn(app, 2, "make it 6pm", reply=1)
    new, _ = await turn(app, 3, "make it 7pm", reply=1)
    before = snapshot(app)
    assert (await ask(app, replace(old, artifact_request=new.artifact_request), {"when": SIX})).startswith("error:")
    assert (await ask(app, replace(old, artifact_request=None), {"when": SIX})).startswith("error:")
    assert (await ask(app, replace(old, owner_texts_unread=False), {"when": SIX})).startswith("error:")
    assert snapshot(app) == before


CHANGES = {
    "text": "UPDATE reminders SET text = 'Water the cacti' WHERE id = ?",
    "time": "UPDATE reminders SET due_at = '2026-01-02T10:00:00+00:00' WHERE id = ?",
    "importance": "UPDATE reminders SET importance = 'normal' WHERE id = ?",
    "repeat": "UPDATE reminders SET repeat = 'daily' WHERE id = ?",
    "cancelled": "UPDATE reminders SET status = 'cancelled' WHERE id = ?",
    "gone off": "UPDATE reminders SET status = 'done' WHERE id = ?",
    "deleted": "DELETE FROM reminders WHERE id = ?",
}


@pytest.mark.parametrize("change", CHANGES)
async def test_a_reminder_that_changed_since_the_turn_read_it_is_left_alone(make_app, change):
    app = make_app()
    row = await remind(app)
    await dom_said(app, 1, about(row))
    ctx, _ = await turn(app, 2, "make it 6pm", reply=1)
    write(app, CHANGES[change], row["id"])
    before = snapshot(app)
    result = await ask(app, ctx, {"when": SIX})
    assert result.startswith("error:") and contextual.NOTHING in result
    assert snapshot(app) == before and receipts(app) == []


@pytest.mark.parametrize("change", CHANGES)
async def test_a_reminder_that_changes_after_the_first_check_is_caught_in_the_write(make_app, change):
    """The write's own transaction checks again: a change that lands between the two checks is never overwritten."""
    app = make_app()
    row = await remind(app)
    await dom_said(app, 1, about(row))
    ctx, _ = await turn(app, 2, "make it 6pm", reply=1)
    real = app.store.update_reminder

    async def late(*args, **kwargs):
        write(app, CHANGES[change], row["id"])
        late.before = snapshot(app)
        return await real(*args, **kwargs)

    app.store.update_reminder = late
    result = await ask(app, ctx, {"when": SIX})
    assert result.startswith("error:") and contextual.NOTHING in result
    assert snapshot(app) == late.before and receipts(app) == []


@pytest.mark.parametrize("sql", [
    "UPDATE messages SET text = 'never mind' WHERE msg_id = 2",
    "UPDATE messages SET is_deleted = 1 WHERE msg_id = 2",
    "UPDATE messages SET reply_to_msg_id = NULL WHERE msg_id = 2",
    "UPDATE messages SET thread_id = 9 WHERE msg_id = 2",
    "UPDATE messages SET is_deleted = 1 WHERE msg_id = 1",  # the message it replies to
    "UPDATE messages SET origin = NULL WHERE msg_id = 1",
])
async def test_an_edited_or_deleted_message_no_longer_authorizes_the_change(make_app, sql):
    app = make_app()
    row = await remind(app)
    await dom_said(app, 1, about(row))
    ctx, _ = await turn(app, 2, "make it 6pm", reply=1)
    write(app, sql)
    before = snapshot(app)
    result = await ask(app, ctx, {"when": SIX})
    assert result.startswith("error:") and contextual.NOTHING in result
    assert snapshot(app) == before and receipts(app) == []


async def test_a_second_match_that_appears_before_the_write_makes_it_ambiguous(make_app):
    app = make_app()
    await remind(app)
    ctx, _ = await turn(app, 2, "move water the ferns to 6pm")
    assert len(ctx.contextual) == 1
    await remind(app, when="2026-01-05T09:00")
    before = snapshot(app)
    assert await ask(app, ctx, {"when": SIX}) == f"error: {contextual.NOT_ONE}"
    assert snapshot(app) == before


# ---- one message, one change -----------------------------------------------------------------------------------------


async def test_a_repeat_is_answered_from_the_first_and_another_time_is_refused(make_app):
    app = make_app()
    row = await remind(app)
    await dom_said(app, 1, about(row))
    ctx, _ = await turn(app, 2, "make it 6pm", reply=1)
    first = json.loads(await ask(app, ctx, {"when": SIX}))
    before = snapshot(app)
    again = json.loads(await ask(app, ctx, {"when": SIX + "+00:00"}))  # the same moment, written another way
    assert again.pop("note") == contextual.ALREADY and again == first
    assert "has already made its one change" in await ask(app, ctx, {"when": "2026-01-02T19:00"})
    assert snapshot(app) == before and len(receipts(app)) == 1
    # A new message can move it again.
    later, _ = await turn(app, 3, "no, 7pm", reply=1)
    assert json.loads(await ask(app, later, {"when": "2026-01-02T19:00"}))["when"] == "2026-01-02T19:00:00+00:00"


async def test_calls_at_the_same_time_make_one_change(make_app):
    app = make_app()
    row = await remind(app)
    await dom_said(app, 1, about(row))
    ctx, _ = await turn(app, 2, "make it 6pm", reply=1)
    results = await asyncio.gather(*(ask(app, ctx, {"when": when}) for when in (SIX, SIX, "2026-01-02T19:00")))
    done = [json.loads(result) for result in results if not result.startswith("error:")]
    now = await app.store.get_reminder(OWNER, row["id"])
    assert len({item["when"] for item in done}) == 1 and done[0]["when"] == now["due_at"]
    assert sum("note" not in item for item in done) == 1 and len(receipts(app)) == 1


async def test_a_repeat_after_a_restart_and_a_later_edit_never_moves_it_back(make_app):
    app = make_app()
    row = await remind(app)
    await dom_said(app, 1, about(row))
    ctx, _ = await turn(app, 2, "make it 6pm", reply=1)
    await ask(app, ctx, {"when": SIX})
    await app.dispatch.close()
    restart(app, Model(), minutes=5)
    # The row as this start reads it, with no memory of the first turn.
    fresh = await contextual.offered(app.store, OWNER, ctx.artifact_request, [2], app.dispatch.reminders)
    assert fresh.actions[0].made["value"] == SIX_UTC and "already changed its time" in fresh.note
    ctx = replace(ctx, contextual=fresh.actions, date_only=fresh.date_only, reminders=app.dispatch.reminders)
    assert json.loads(await ask(app, ctx, {"when": SIX}))["note"] == contextual.ALREADY
    current = await app.store.get_reminder(OWNER, row["id"])
    await app.dispatch.reminders.update(row["id"], {"when": "2026-01-03T08:00"}, expected_created_at=current["created_at"])
    before = snapshot(app)
    assert "has been changed since" in await ask(app, ctx, {"when": SIX})
    assert snapshot(app) == before


async def test_a_repeat_once_the_time_has_passed_is_still_a_repeat(make_app):
    app = make_app()
    row = await remind(app)
    await dom_said(app, 1, about(row))
    ctx, _ = await turn(app, 2, "make it 6pm", reply=1)
    await ask(app, ctx, {"when": "2026-01-01T12:30"})
    app.dispatch.now.advance(hours=1)  # due, and not yet delivered
    assert json.loads(await ask(app, ctx, {"when": "2026-01-01T12:30"}))["note"] == contextual.ALREADY


async def test_old_records_are_forgotten_and_nothing_else_is(make_app):
    app = make_app()
    row = await remind(app)
    await dom_said(app, 1, about(row))
    old = "2020-01-01T00:00:00+00:00"
    for key in (f"{contextual.RECEIPT_PREFIX}{OWNER}:999", "contextual_other", "zz_other"):
        write(app, "INSERT INTO kv (key, value, updated_at) VALUES (?, '{}', ?)", key, old)
    ctx, _ = await turn(app, 2, "make it 6pm", reply=1)
    await ask(app, ctx, {"when": SIX})
    keys = {item["key"] for item in app.store._conn.execute("SELECT key FROM kv")}
    assert f"{contextual.RECEIPT_PREFIX}{OWNER}:999" not in keys
    assert {"contextual_other", "zz_other", f"{contextual.RECEIPT_PREFIX}{OWNER}:{ctx.artifact_request.id}"} <= keys


# ---- a new date for a goal -------------------------------------------------------------------------------------------


async def linked(app) -> tuple[dict, dict, dict]:
    """A goal with a one-off reminder two days before its date and a weekly one."""
    aim = await goal(app)
    once = await remind(app, "Buy kite string", "2026-01-30T09:00", repeat="")
    weekly = await remind(app, "Work on the kite", "2026-01-03T09:00", repeat="weekly")
    for row in (once, weekly):
        await app.goals.link_reminder(aim["id"], row["id"])
    return aim, once, weekly


async def test_a_goal_date_moves_its_one_off_reminders_once(make_app):
    app = make_app()
    aim, once, weekly = await linked(app)
    await dom_said(app, 1, about(aim))
    before = snapshot(app)
    ctx, _ = await turn(app, 2, "a week later", reply=1)
    results = await asyncio.gather(*(ask(app, ctx, {"target_date": "2026-02-08"}) for _ in range(3)))
    results = [json.loads(result) for result in results]
    assert sum("note" not in result for result in results) == 1
    assert all(result["reminders_moved"] == [once["public_id"]] for result in results)  # a repeat reports the same move
    after = snapshot(app)
    due = {row["id"]: row["due_at"] for row in after["reminders"]}
    assert due == {once["id"]: "2026-02-06T09:00:00+00:00", weekly["id"]: weekly["due_at"]}
    [now], [was] = after["goals"], before["goals"]
    assert now["target_date"] == "2026-02-08"
    assert {key for key in now if now[key] != was[key]} <= {"target_date", "updated_at"}
    assert after["goal_reminders"] == before["goal_reminders"] and len(receipts(app)) == 1


async def test_a_goal_repeat_with_another_date_moves_nothing_again(make_app):
    app = make_app()
    aim, _, _ = await linked(app)
    await dom_said(app, 1, about(aim))
    ctx, _ = await turn(app, 2, "a week later", reply=1)
    await ask(app, ctx, {"target_date": "2026-02-08"})
    before = snapshot(app)
    assert "has already made its one change" in await ask(app, ctx, {"target_date": "2026-02-15"})
    assert snapshot(app) == before


@pytest.mark.parametrize("args", [
    {"target_date": None}, {"target_date": ""}, {"target_date": "2025-12-31"}, {"target_date": "next friday"},
    {"target_date": "2026-02-01"},  # the date it already has
    {"target_date": "2026-02-08", "text": "Burn the kite"}, {"target_date": "2026-02-08", "status": "done"},
    {"target_date": "2026-02-08", "goal_id": "g0123456789abcde"}, {}, {"when": SIX},
])
async def test_a_goal_call_that_is_not_one_new_date_changes_nothing(make_app, args):
    app = make_app()
    aim, _, _ = await linked(app)
    await dom_said(app, 1, about(aim))
    ctx, _ = await turn(app, 2, "a week later", reply=1)
    before = snapshot(app)
    assert (await ask(app, ctx, args)).startswith("error:")
    assert snapshot(app) == before and receipts(app) == []


@pytest.mark.parametrize("sql", [
    "UPDATE goals SET target_date = '2026-03-01'", "UPDATE goals SET text = 'Finish the boat'",
    "UPDATE goals SET status = 'done'", "UPDATE goals SET status = 'paused'", "DELETE FROM goals",
])
async def test_a_goal_that_changes_after_the_first_check_keeps_its_reminders(make_app, sql):
    app = make_app()
    aim, _, _ = await linked(app)
    await dom_said(app, 1, about(aim))
    ctx, _ = await turn(app, 2, "a week later", reply=1)
    real = app.store.update_goal

    async def late(*args, **kwargs):
        write(app, sql)
        late.before = snapshot(app)
        return await real(*args, **kwargs)

    app.store.update_goal = late
    assert (await ask(app, ctx, {"target_date": "2026-02-08"})).startswith("error:")
    assert snapshot(app) == late.before and receipts(app) == []


async def test_a_goal_write_that_fails_part_way_leaves_no_record_and_no_moved_reminder(make_app):
    app = make_app()
    aim, _, _ = await linked(app)
    await dom_said(app, 1, about(aim))
    ctx, _ = await turn(app, 2, "a week later", reply=1)
    before = snapshot(app)
    real = app.store._write_kv

    def broken(conn, values):
        real(conn, values)
        raise RuntimeError("disk trouble")

    app.store._write_kv = broken
    with pytest.raises(RuntimeError):
        await ask(app, ctx, {"target_date": "2026-02-08"})
    app.store._write_kv = real
    assert snapshot(app) == before and receipts(app) == []
    assert json.loads(await ask(app, ctx, {"target_date": "2026-02-08"}))["target_date"] == "2026-02-08"


# ---- the usual tools -------------------------------------------------------------------------------------------------


async def test_the_usual_tools_still_work_beside_an_offered_one(make_app):
    app = make_app()
    row, aim = await remind(app), await goal(app)
    await dom_said(app, 1, about(row))
    ctx, _ = await turn(app, 2, "make it 6pm and rename it Ferns. Rename the kite goal Fly it", reply=1)
    edit = {"action": "update", "id": row["public_id"], "when": SIX, "text": "Ferns"}
    result = json.loads(await ask(app, ctx, edit, "remind"))
    assert (result["text"], result["when"]) == ("Ferns", SIX_UTC)
    edit = {"action": "update", "goal_id": aim["public_id"], "text": "Fly it"}
    result = json.loads(await ask(app, ctx, edit, "goals"))
    assert result["text"] == "Fly it" and receipts(app) == []


# ---- whole turns -----------------------------------------------------------------------------------------------------


def answering(app, msg_id: int, text: str, parent: int):
    said_before = tg(OWNER, 999, text="x", msg_id=parent)
    return owner_message(app, msg_id, text).model_copy(update={"reply_to_message": said_before})


def tool_names(request: dict) -> set[str]:
    return {tool["function"]["name"] for tool in request["tools"]}


async def last_said(app) -> dict:
    return dict(app.store._conn.execute(
        "SELECT msg_id, origin FROM messages WHERE chat_id = ? AND role = 'assistant' ORDER BY id DESC LIMIT 1",
        (str(OWNER),),
    ).fetchone())


async def delivered(app) -> tuple[dict, dict]:
    """A weekly reminder that has just gone off in the owner's chat, and Dom's message about it."""
    row = await remind(app, when="2026-01-01T12:01")
    app.dispatch.now.advance(minutes=2)
    await tick(app)
    message = await last_said(app)
    assert message["origin"] == about(row)
    return row, message


@pytest.mark.parametrize("text", ["move this to 6pm tomorrow", "remind me at 6 tomorrow instead"])
async def test_a_reply_to_a_delivered_reminder_moves_it_and_a_reply_to_that_moves_it_again(make_app, text):
    app = make_app()
    await online(app, OWNER)
    row, message = await delivered(app)
    model = Model(
        reply(tool_calls=[call("reschedule_reminder", {"when": SIX})]), reply(said("Moved the ferns to tomorrow at 6pm.")),
        reply(tool_calls=[call("reschedule_reminder", {"when": "2026-01-02T19:00"}, "c2")]), reply(said("Now 7pm tomorrow.")),
    )
    use(app, model)
    await handlers.handle_message(app, answering(app, 50, text, message["msg_id"]))
    await drain_dispatch(app.dispatch)
    assert "reschedule_reminder" in tool_names(model.requests[0]) and "remind" in tool_names(model.requests[0])
    ordinary = {t["function"]["name"]: t["function"]["parameters"] for t in model.requests[0]["tools"]}
    assert ordinary["remind"]["properties"]["action"]["enum"] == ["list"]
    assert (await app.store.get_reminder(OWNER, row["id"]))["due_at"] == SIX_UTC
    assert sent_texts(app)[-1] == "Moved the ferns to tomorrow at 6pm."
    assert len(model.requests) == 2  # never asked to set a second reminder

    # Dom's own reply is now about that reminder too.
    message = await last_said(app)
    assert message["origin"] == about(row)
    await handlers.handle_message(app, answering(app, 51, "actually 7", message["msg_id"]))
    await drain_dispatch(app.dispatch)
    now = await app.store.get_reminder(OWNER, row["id"])
    assert now["due_at"] == "2026-01-02T19:00:00+00:00" and now["repeat"] == "weekly"
    assert len(await app.store.list_reminders(OWNER)) == 1


async def test_a_move_beside_a_new_reminder_still_asks_for_the_new_one(make_app):
    """Only "remind me" as the move's own words is settled by the move."""
    app = make_app()
    await online(app, OWNER)
    _, message = await delivered(app)
    model = Model(
        reply(tool_calls=[call("reschedule_reminder", {"when": SIX})]), reply(said("Moved the ferns to tomorrow at 6pm.")),
        reply(tool_calls=[call("remind", {"action": "create", "text": "Buy milk", "when": "2026-01-02T19:00"}, "c2")]),
        reply(said("Both done.")),
    )
    use(app, model)
    text = "move this to 6pm tomorrow. remind me to buy milk at 7pm tomorrow"
    await handlers.handle_message(app, answering(app, 50, text, message["msg_id"]))
    await drain_dispatch(app.dispatch)
    assert {row["text"] for row in await app.dispatch.reminders.active()} == {"Water the ferns", "Buy milk"}
    assert (await last_said(app))["origin"] is None  # that reply is about two reminders, so it points at neither


@pytest.mark.parametrize("claim", [
    "Moved the ferns to tomorrow at 6pm.", "done, it's 6pm tomorrow now", "yep, i've pushed it to 6pm tomorrow", "set it for 6pm!",
])
async def test_a_refused_change_is_never_told_as_done(make_app, claim):
    app = make_app()
    await online(app, OWNER)
    row, message = await delivered(app)
    model = Model(
        reply(tool_calls=[call("reschedule_reminder", {"when": SIX, "id": row["public_id"]})]),
        *(reply(said(claim)) for _ in range(3)),
    )
    use(app, model)
    before = snapshot(app)
    await handlers.handle_message(app, answering(app, 50, "6pm tomorrow instead", message["msg_id"]))
    await drain_dispatch(app.dispatch)
    assert snapshot(app) == before
    assert sent_texts(app)[-1] == UNMOVED_REMINDER
    assert (await last_said(app))["origin"] is None


@pytest.mark.parametrize("honest", [
    "it's still set for thursday, what time do you want?", "that one changed while i was reading it.", "i haven't moved it yet.",
    "didn't get a clear time from that.",
])
async def test_an_honest_answer_after_a_refusal_goes_out_whole(make_app, honest):
    app = make_app()
    await online(app, OWNER)
    _, message = await delivered(app)
    refused = call("reschedule_reminder", {"when": "6ish"})
    use(app, Model(reply(tool_calls=[refused]), *(reply(said(honest)) for _ in range(3))))
    await handlers.handle_message(app, answering(app, 50, "6ish tomorrow instead", message["msg_id"]))
    await drain_dispatch(app.dispatch)
    assert sent_texts(app)[-1] == honest


@pytest.mark.parametrize("request_text", ["make it 6pm tomorrow", "6pm tomorrow"])
async def test_a_move_said_without_a_call_is_put_back_and_then_made(make_app, request_text):
    app = make_app()
    await online(app, OWNER)
    row, message = await delivered(app)
    model = Model(
        reply(said("moved it to 6pm tomorrow")), reply(tool_calls=[call("reschedule_reminder", {"when": SIX})]),
        reply(said("moved it to 6pm tomorrow")),
    )
    use(app, model)
    await handlers.handle_message(app, answering(app, 50, request_text, message["msg_id"]))
    await drain_dispatch(app.dispatch)
    assert (await app.store.get_reminder(OWNER, row["id"]))["due_at"] == SIX_UTC
    assert sent_texts(app)[-1] == "moved it to 6pm tomorrow"


@pytest.mark.parametrize("text, answer", [
    ("did you move this one?", "yep, moved it to 6pm tomorrow"),
    ("can you make this rhyme", "done: ferns in the sun, water for everyone"),
    ("ok thanks", "all set then"),
])
async def test_an_answer_to_a_reply_that_asks_for_no_new_time_goes_out_whole(make_app, text, answer):
    """Only a move that was asked for or tried is held to this turn's receipts."""
    app = make_app()
    await online(app, OWNER)
    _, message = await delivered(app)
    use(app, Model(reply(said(answer))))
    await handlers.handle_message(app, answering(app, 50, text, message["msg_id"]))
    await drain_dispatch(app.dispatch)
    assert sent_texts(app)[-1] == answer


async def test_a_message_that_points_at_nothing_gets_the_usual_tools_only(make_app):
    app = make_app()
    await online(app, OWNER)
    await delivered(app)
    model = Model(reply(said("which one?")))
    use(app, model)
    await handlers.handle_message(app, owner_message(app, 50, "make it 6pm"))
    await drain_dispatch(app.dispatch)
    assert not {"reschedule_reminder", "set_goal_date"} & tool_names(model.requests[0])


async def test_a_friend_who_quotes_the_id_is_offered_nothing(make_app):
    app = make_app()
    await online(app, FRIEND)
    row = await remind(app)
    model = Model(reply(tool_calls=[call("reschedule_reminder", {"when": SIX})]), reply(said("no")))
    use(app, model)
    before = snapshot(app)
    await handlers.handle_message(app, tg(FRIEND, FRIEND, text=f"move {row['public_id']} to 6pm", msg_id=50))
    await drain_dispatch(app.dispatch)
    assert model.requests and all("reschedule_reminder" not in tool_names(request) for request in model.requests)
    assert snapshot(app) == before


async def test_a_change_cut_off_after_its_commit_is_told_once_and_never_made_again(make_app):
    app = make_app()
    await online(app, OWNER)
    row = await remind(app)
    reached = stop_inside(app, "update", after_commit=True)
    use(app, Model(reply(tool_calls=[call("reschedule_reminder", {"when": SIX})])))
    await handlers.handle_message(app, owner_message(app, 1, "move water the ferns to 6pm tomorrow"))
    await asyncio.wait_for(reached.wait(), timeout=5)
    await app.dispatch.close()
    assert (await app.store.get_reminder(OWNER, row["id"]))["due_at"] == SIX_UTC and len(receipts(app)) == 1

    after = Model(reply(tool_calls=[call("reschedule_reminder", {"when": SIX})]), reply(said("moved!")))
    restart(app, after, minutes=1)
    before = snapshot(app)
    await tick(app)
    assert after.requests == [] and snapshot(app) == before
    [text] = sent_texts(app)
    assert text.startswith(CUT_OFF_LEAD) and 'moved "Water the ferns"' in text


async def test_a_change_and_its_repeat_are_told_as_one_change_after_a_cut_off(make_app):
    app = make_app()
    await online(app, OWNER)
    aim, once, _ = await linked(app)
    twice = [call("set_goal_date", {"target_date": "2026-02-08"}, call_id) for call_id in ("c1", "c2")]
    model = Model(reply(tool_calls=twice), hold_at=2)
    await cut_off_at(app, model, "push finish the kite to 8 february")
    before = snapshot(app)
    after = Model(reply(tool_calls=twice), reply(said("done!")))
    restart(app, after, minutes=1)
    await tick(app)
    assert after.requests == [] and snapshot(app) == before
    [text] = sent_texts(app)
    assert text.count("Finish the kite") == 1 and "couldn't" not in text and "didn't get to" not in text
    assert (await app.store.get_reminder(OWNER, once["id"]))["due_at"] == "2026-02-06T09:00:00+00:00"


async def test_a_change_cut_off_before_its_commit_is_made_once_after_the_restart(make_app):
    app = make_app()
    await online(app, OWNER)
    row = await remind(app)
    reached = stop_inside(app, "update", after_commit=False)
    use(app, Model(reply(tool_calls=[call("reschedule_reminder", {"when": SIX})])))
    await handlers.handle_message(app, owner_message(app, 1, "move water the ferns to 6pm tomorrow"))
    await asyncio.wait_for(reached.wait(), timeout=5)
    await app.dispatch.close()
    assert receipts(app) == []

    again = Model(reply(tool_calls=[call("reschedule_reminder", {"when": SIX})]), reply(said("Moved to 6pm tomorrow.")))
    restart(app, again, minutes=1)
    await tick(app)
    assert (await app.store.get_reminder(OWNER, row["id"]))["due_at"] == SIX_UTC
    assert len(receipts(app)) == 1 and sent_texts(app) == ["Moved to 6pm tomorrow."]


async def test_a_whole_turn_moves_a_goal_and_its_reminders_and_the_reply_points_at_it(make_app):
    app = make_app()
    await online(app, OWNER)
    aim, once, _ = await linked(app)
    model = Model(
        reply(tool_calls=[call("set_goal_date", {"target_date": "2026-02-08"}, call_id) for call_id in ("c1", "c2")]),
        reply(said("The kite is due 8 February now.")),
    )
    use(app, model)
    await handlers.handle_message(app, owner_message(app, 1, "push finish the kite to 8 february"))
    await drain_dispatch(app.dispatch)
    assert "set_goal_date" in tool_names(model.requests[0])
    assert (await app.store.get_goal(aim["id"]))["target_date"] == "2026-02-08"
    assert (await app.store.get_reminder(OWNER, once["id"]))["due_at"] == "2026-02-06T09:00:00+00:00"
    assert (await last_said(app))["origin"] == about(aim)


@pytest.mark.parametrize("case", ["retarget", "cancel", "wording", "duplicate", "other-goal", "stale", "second-time"])
async def test_plain_tools_cannot_bypass_a_time_only_reply(make_app, case):
    app = make_app()
    row, other, aim = await remind(app), await remind(app, "Lunch"), await goal(app)
    await dom_said(app, 1, about(row))
    ctx, _ = await turn(app, 2, "make it 6pm", reply=1)
    args = {"action": "update", "when": SIX, "id": row["public_id"]}
    tool = "remind"
    if case == "retarget":
        args["id"] = other["public_id"]
    elif case == "cancel":
        args = {"action": "cancel", "id": row["public_id"]}
    elif case == "wording":
        args["text"] = "Reworded"
    elif case == "duplicate":
        args = {"action": "create", "text": "Another reminder", "when": SIX}
    elif case == "other-goal":
        tool, args = "goals", {"action": "update", "goal_id": aim["public_id"], "target_date": "2026-01-04"}
    elif case == "stale":
        write(app, "UPDATE reminders SET text='Edited' WHERE id=?", row["id"])
    elif case == "second-time":
        assert not (await ask(app, ctx, {"when": SIX})).startswith("error:")
        args["when"] = "2026-01-03T18:00"
    before = snapshot(app)
    response = await ask(app, ctx, args, tool)
    assert snapshot(app) == before
    assert response.startswith("error:")


@pytest.mark.parametrize("text", ["what time is this?", "don't move it to 6pm", "did you move this to 6pm?", "ok thanks"])
async def test_read_only_reply_never_offers_or_makes_a_change(make_app, text):
    app = make_app()
    row = await remind(app)
    await dom_said(app, 1, about(row))
    ctx, _ = await turn(app, 2, text, reply=1)
    before = snapshot(app)
    assert not ctx.contextual
    assert json.loads(await ask(app, ctx, {"action": "list"}, "remind"))["reminders"]
    assert (await ask(app, ctx, {"action": "update", "id": row["public_id"], "when": SIX}, "remind")).startswith("error:")
    assert snapshot(app) == before and receipts(app) == []


async def test_ambiguous_time_change_cannot_be_solved_by_guessing_an_id(make_app):
    app = make_app()
    row = await remind(app)
    await remind(app, when="2026-01-05T09:00")
    ctx, _ = await turn(app, 2, "move Water the ferns to 6pm")
    before = snapshot(app)
    assert not ctx.contextual
    result = await ask(app, ctx, {"action": "update", "id": row["public_id"], "when": SIX}, "remind")
    assert snapshot(app) == before and result.startswith("error:")


async def test_a_newer_correction_stops_the_selected_move(make_app):
    app = make_app()
    await remind(app)
    ctx, _ = await turn(app, 1, "move Water the ferns to 6pm")
    await request_turn(app, 2, text="No, leave it alone.")

    async def latest():
        return await app.dispatch._owner_words_now(OWNER, None, True)

    before = snapshot(app)
    result = await ask(app, replace(ctx, owner_words_now=latest), {"when": SIX})
    assert snapshot(app) == before and result.startswith("error:")


async def test_plain_goal_update_uses_the_same_receipt_and_cannot_retarget(make_app):
    app = make_app()
    first, second = await goal(app), await goal(app, "New goal")
    await dom_said(app, 1, about(first))
    ctx, _ = await turn(app, 2, "a week later", reply=1)
    args = {"action": "update", "goal_id": first["public_id"], "target_date": "2026-02-08"}
    assert json.loads(await ask(app, ctx, args, "goals"))["target_date"] == "2026-02-08"
    assert len(receipts(app)) == 1
    before = snapshot(app)
    assert (await ask(app, ctx, {**args, "goal_id": second["public_id"]}, "goals")).startswith("error:")
    assert snapshot(app) == before


@pytest.mark.parametrize("kind,question", [
    ("reminder", "When is the Water the ferns reminder?"),
    ("reminder", "What time is Water the ferns?"),
    ("goal", "When is Finish the kite due?"),
    ("goal", "Is my goal Finish the kite overdue?"),
])
async def test_a_status_question_by_name_is_read_only_without_a_card_or_id(make_app, kind, question):
    app = make_app()
    row = await remind(app) if kind == "reminder" else await goal(app)
    ctx, _ = await turn(app, 1, question)
    before = snapshot(app)
    args = ({"action": "update", "id": row["public_id"], "when": SIX} if kind == "reminder" else
            {"action": "update", "goal_id": row["public_id"], "target_date": "2026-02-08"})
    response = await ask(app, ctx, args, "remind" if kind == "reminder" else "goals")
    assert snapshot(app) == before and receipts(app) == []
    assert not ctx.contextual and response.startswith("error:")


@pytest.mark.parametrize("text", [
    "Keep it weekly, just move it to 6pm", "Leave it repeating, push it to Friday",
    "Don't forget to move it to 6pm", "Thanks! Move it to 6pm", "Why is it at 9am? Move it to 6pm",
    "Move it to July", "Can you shift it to December?", "Thanks, could you move it to 6pm?",
])
async def test_polite_rescheduling_still_limits_the_change_to_the_time(make_app, text):
    app = make_app()
    row = await remind(app)
    await dom_said(app, 1, about(row))
    ctx, _ = await turn(app, 2, text, reply=1)
    assert ctx.date_only and [act.id for act in ctx.contextual] == [row["public_id"]]
    before = snapshot(app)
    assert (await ask(app, ctx, {"action": "cancel", "id": row["public_id"]}, "remind")).startswith("error:")
    assert snapshot(app) == before


@pytest.mark.parametrize("text", [
    "Thanks, don't move it to 6pm", "Why did you move it to 6pm?", "What if I move it to Friday?",
    "Don't forget to leave it alone", "Keep it weekly, don't move it", "Please don't change this",
    "Can you tell me if you moved it to Friday?", "Thanks! Did you move it to 6pm?", "If it's sunny, move it to 6pm",
])
async def test_questions_conditions_and_negations_do_not_enable_rescheduling(make_app, text):
    app = make_app()
    row = await remind(app)
    await dom_said(app, 1, about(row))
    ctx, _ = await turn(app, 2, text, reply=1)
    assert not ctx.contextual and ctx.date_only


@pytest.mark.parametrize("before,text,can_move", [
    ("hey", "make it 6pm", True), ("Ok!", "what time is this?", False),
    ("don't move it", "actually make it 6pm", False), ("leave it alone", "6pm", False),
    ("make it 6pm", "don't move it", False),
])
async def test_second_unread_message_never_unlocks_unrelated_edits(make_app, before, text, can_move):
    app = make_app()
    row, other = await remind(app), await remind(app, "Feed the cat")
    await dom_said(app, 1, about(row))
    await request_turn(app, 2, text=before)
    ctx, _ = await turn(app, 3, text, reply=1, beside=(2,))
    assert bool(ctx.contextual) == can_move and ctx.date_only
    original = snapshot(app)
    args = {"action": "cancel", "id": other["public_id"]}
    assert (await ask(app, ctx, args, "remind")).startswith("error:")
    assert snapshot(app) == original


async def test_greeting_edited_into_a_negation_between_offer_and_write_prevents_move(make_app):
    app = make_app()
    row = await remind(app)
    await dom_said(app, 1, about(row))
    await request_turn(app, 2, text="hi")
    ctx, _ = await turn(app, 3, "make it 6pm", reply=1, beside=(2,))
    await app.store.record_message_edit(OWNER, 2, "Don't move it", dom_was_online_and_read=False)
    before = snapshot(app)
    assert (await ask(app, ctx, {"when": SIX})).startswith("error:")
    assert snapshot(app) == before and not receipts(app)


async def test_month_only_is_still_a_goal_date_request(make_app):
    app = make_app()
    row = await goal(app)
    ctx, _ = await turn(app, 1, "Push Finish the kite to March")
    assert ctx.date_only and [act.id for act in ctx.contextual] == [row["public_id"]]
