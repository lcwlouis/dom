"""Tests for owner-only goals (R6): CRUD, history, reminder links, privacy filter, check-ins and API."""

from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime, timedelta, timezone

import pytest

from dom.goals import CATEGORIES, RHYTHMS, STATUSES, prompt_block
from dom.owner_time import day_label
from dom.tools import GOALS_TOOL, REMIND_TOOL, TurnCtx, enabled_tools
from test_openers import NO_RESPONSE, always_try, record as opener_record
from test_usage import deliver, online
from test_web_api_memory_chats import JSON
from tghelpers import FINAL, FRIEND, GROUP, OWNER, tg, turn_requests


async def test_goal_crud_states_history_and_reminder_links(make_app):
    app = make_app()
    now = app.dispatch.now()

    # Create with category, target date and rhythm
    goal = await app.goals.create(
        "Run 3 times a week",
        category="health",
        target_date="2026-06-01",
        check_in_rhythm="weekly",
    )
    assert goal["id"] == 1
    assert goal["text"] == "Run 3 times a week"
    assert goal["category"] == "health"
    assert goal["target_date"] == "2026-06-01"
    assert goal["check_in_rhythm"] == "weekly"
    assert goal["status"] == "active"
    assert [h["kind"] for h in goal["history"]] == ["created"]

    # Update text and target date
    updated = await app.goals.update(goal["id"], text="Run 4 times a week", target_date="2026-07-01")
    assert updated["text"] == "Run 4 times a week"
    assert updated["target_date"] == "2026-07-01"
    assert updated["category"] == "health"

    # Add progress note
    progressed = await app.goals.add_progress(goal["id"], "Did 3 runs this week")
    assert progressed["progress_note"] == "Did 3 runs this week"

    # Link and unlink a reminder
    rid = await app.dispatch.reminders.create((now + timedelta(hours=2)).replace(tzinfo=None).isoformat(), "Lace up shoes")
    linked = await app.goals.link_reminder(goal["id"], rid)
    assert [r["id"] for r in linked["reminders"]] == [rid]

    unlinked = await app.goals.unlink_reminder(goal["id"], rid)
    assert unlinked["reminders"] == []

    # Re-link and verify deleting the reminder cleans up the join table
    await app.goals.link_reminder(goal["id"], rid)
    rem_row = await app.store.get_reminder(OWNER, rid)
    ok, _ = await app.dispatch.reminders.delete(rid, rem_row["created_at"])
    assert ok
    after_rem_delete = await app.goals.get(goal["id"])
    assert after_rem_delete["reminders"] == []

    # State transitions: active -> paused -> active -> done -> dropped, all recorded in history
    for status, note in (("paused", "traveling"), ("active", "back home"), ("done", "hit target"), ("dropped", "moved on")):
        changed = await app.goals.set_status(goal["id"], status, note=note)
        assert changed["status"] == status
        if status in ("done", "dropped"):
            assert changed["closed_at"] is not None
        else:
            assert changed["closed_at"] is None

    full = await app.goals.get(goal["id"])
    status_transitions = [(h["from_status"], h["to_status"]) for h in full["history"] if h["kind"] == "status"]
    assert status_transitions == [
        ("done", "dropped"),
        ("active", "done"),
        ("paused", "active"),
        ("active", "paused"),
    ]

    # Delete with stale stamp fails, real stamp archives and deletes
    ok, msg = await app.goals.delete(goal["id"], "wrong-stamp")
    assert not ok and "changed" in msg.lower()
    ok, msg = await app.goals.delete(goal["id"], full["created_at"])
    assert ok
    assert await app.goals.get(goal["id"]) is None


@pytest.mark.parametrize(("kwargs", "match"), [
    ({"text": "   "}, "non-empty"),
    ({"text": "Save money", "category": "bogus"}, "category"),
    ({"text": "Save money", "target_date": "2026-02-30"}, "target_date"),
    ({"text": "Save money", "target_date": "next week"}, "YYYY-MM-DD"),
    ({"text": "Save money", "check_in_rhythm": "hourly"}, "check_in_rhythm"),
])
async def test_goal_validation_rejects_bad_inputs(make_app, kwargs, match):
    app = make_app()
    with pytest.raises(ValueError, match=match):
        await app.goals.create(**kwargs)


async def test_a_goal_created_with_a_note_keeps_it_as_its_first_progress_note(make_app):
    """F-2, live: goals create was refused three times over a `note`, and Dom gave up on the goal."""
    app = make_app()
    ctx = TurnCtx("owner_dm", OWNER, OWNER, app.home, app.store, OWNER, reminders=app.dispatch.reminders, app=app)
    created = json.loads(await GOALS_TOOL.handler(
        {"action": "create", "text": "Finish reading Paper Lanterns", "target_date": "2026-12-20",
         "note": "Finish reading Paper Lanterns by Sun 20 Dec 2026."}, ctx))
    assert created["status"] == "active" and created["progress_note"].startswith("Finish reading Paper Lanterns")
    [goal] = json.loads(await GOALS_TOOL.handler({"action": "list"}, ctx))
    assert goal["progress_note"] == created["progress_note"]
    refused = await GOALS_TOOL.handler({"action": "create", "text": "Run 5k", "reminder_id": "r1"}, ctx)
    assert refused.startswith("error: create does not use reminder_id") and "without reminder_id" in refused
    # Review of #399: a note that cleans to nothing is refused before the goal exists, so a retry makes no duplicate
    empty = await GOALS_TOOL.handler({"action": "create", "text": "Run 5k", "note": 5}, ctx)
    assert empty.startswith("error: progress note must be non-empty")
    assert [g["text"] for g in json.loads(await GOALS_TOOL.handler({"action": "list"}, ctx))] == [
        "Finish reading Paper Lanterns"]


async def test_a_goal_update_refuses_a_field_it_would_ignore(make_app):
    app = make_app()
    ctx = TurnCtx("owner_dm", OWNER, OWNER, app.home, app.store, OWNER, reminders=app.dispatch.reminders, app=app)
    gid = json.loads(await GOALS_TOOL.handler(
        {"action": "create", "text": "Sell coasters at the market on 20 Dec", "target_date": "2026-12-20"}, ctx))["id"]
    refused = await GOALS_TOOL.handler(
        {"action": "update", "goal_id": gid, "target_date": "2026-12-21", "note": "market is on the 21st", "reminder_id": ""},
        ctx,
    )
    assert refused.startswith("error: update does not use note, so nothing was saved") and "text" in refused
    [goal] = json.loads(await GOALS_TOOL.handler({"action": "list"}, ctx))
    assert goal["target_date"] == "2026-12-20"  # nothing half applied
    updated = json.loads(await GOALS_TOOL.handler(
        {"action": "update", "goal_id": gid, "text": "Sell coasters at the market on 21 Dec", "target_date": "2026-12-21"}, ctx))
    assert updated["text"].endswith("21 Dec") and updated["target_date"] == "2026-12-21"
    assert updated["target_day"] == "Mon 21 Dec 2026"  # the weekday comes from code, not the model
    # The placeholders a model writes into a field it means to leave empty are not a field set.
    padded = json.loads(await GOALS_TOOL.handler(
        {"action": "update", "goal_id": gid, "target_date": "2026-12-22", "reminder_id": "none", "note": "auto"}, ctx))
    assert padded["target_date"] == "2026-12-22"


async def test_goals_show_tool_ids_and_accept_the_old_display_marker_only_on_real_goal_ids(make_app):
    from dom.goals import checkin_opener_note

    app = make_app()
    ctx = TurnCtx("owner_dm", OWNER, OWNER, app.home, app.store, OWNER, reminders=app.dispatch.reminders, app=app)
    target = app.dispatch.now().date() + timedelta(days=10)
    first = await app.goals.create("Finish the batch", target_date=target.isoformat())
    other = await app.goals.create("Finish the draft", target_date=target.isoformat())
    gid = first["public_id"]
    for note in (prompt_block([first], "owner_dm", OWNER, OWNER), checkin_opener_note(first)):
        assert f'goal_id="{gid}"' in note and f"#{gid}" not in note

    later = (target + timedelta(days=2)).isoformat()
    move = {"action": "update", "target_date": later}
    for wrong in ("##" + gid, "#r" + gid[1:], "#" + str(first["id"]), "#" + gid + "x", "#g000000000000000"):
        assert (await GOALS_TOOL.handler({**move, "goal_id": wrong}, ctx)).startswith("error:")
    assert (await app.goals.get(first["id"]))["target_date"] == target.isoformat()
    old = "#" + gid
    created = json.loads(await REMIND_TOOL.handler(
        {"when": f"{target.isoformat()}T09:00", "text": "Check the batch", "goal_id": old}, ctx))
    assert created["goal_id"] == gid
    rid = await app.store.resolve("r", created["id"])
    assert await app.store.reminder_goal(rid) == first["id"]
    moved = json.loads(await GOALS_TOOL.handler({**move, "goal_id": old}, ctx))
    assert moved["id"] == gid
    assert (await app.goals.get(first["id"]))["target_date"] == later
    assert (await app.goals.get(other["id"]))["target_date"] == target.isoformat()


async def test_moving_a_goals_date_moves_its_linked_one_off_reminders_with_it(make_app):
    """Live R2-2: the goal moved from 28 to 29 Dec, its "day before" check-in was reworded and still fired on the 27th."""
    from zoneinfo import ZoneInfo

    app = make_app()
    tz = ZoneInfo(app.config.timezone)
    today = app.dispatch.now().astimezone(tz).date()
    target = today + timedelta(days=10)
    ctx = TurnCtx("owner_dm", OWNER, OWNER, app.home, app.store, OWNER, reminders=app.dispatch.reminders, app=app)
    gid = json.loads(await GOALS_TOOL.handler(
        {"action": "create", "text": "Finish the batch", "target_date": target.isoformat()}, ctx))["id"]
    day_before = f"{(target - timedelta(days=1)).isoformat()}T09:00"
    check_in = json.loads(await REMIND_TOOL.handler({"when": day_before, "text": "Batch due tomorrow", "goal_id": gid}, ctx))
    weekly = await app.dispatch.reminders.create(f"{(today + timedelta(days=2)).isoformat()}T08:00", "Weigh the stock",
                                                 repeat="weekly")
    await app.goals.link_reminder(await app.store.resolve("g", gid), weekly)
    weekly_due = (await app.store.get_reminder(OWNER, weekly))["due_at"]

    moved = json.loads(await GOALS_TOOL.handler(
        {"action": "update", "goal_id": gid, "target_date": (target + timedelta(days=1)).isoformat()}, ctx))
    rows = {row["id"]: row for row in moved["reminders"]}
    assert rows[check_in["id"]]["moved_with_goal"] is True
    assert rows[check_in["id"]]["day"] == day_label(f"{target.isoformat()}T09:00", clock=True)  # still the day before
    reminder = await app.store.get_reminder(OWNER, await app.store.resolve("r", check_in["id"]))
    assert datetime.fromisoformat(reminder["due_at"]).astimezone(tz).replace(tzinfo=None) == datetime.fromisoformat(
        f"{target.isoformat()}T09:00")
    weekly_id = await app.store.public_id("r", weekly)
    assert rows[weekly_id]["moved_with_goal"] is False  # a repeating reminder keeps its own schedule
    assert (await app.store.get_reminder(OWNER, weekly))["due_at"] == weekly_due


async def test_a_text_edit_beside_a_date_move_keeps_the_new_date_and_the_moved_reminders(make_app):
    """Final review of 0.10.1: a text-only edit read the old target date before the lock and wrote it back, moving the
    reminders back too, when a date move landed in between."""
    from zoneinfo import ZoneInfo

    app = make_app()
    tz = ZoneInfo(app.config.timezone)
    target = app.dispatch.now().astimezone(tz).date() + timedelta(days=10)
    goal = await app.goals.create("Finish the batch", target_date=target.isoformat())
    rid = await app.dispatch.reminders.create(f"{(target - timedelta(days=1)).isoformat()}T09:00", "Batch due tomorrow")
    await app.goals.link_reminder(goal["id"], rid)
    later = (target + timedelta(days=2)).isoformat()
    get_goal, raced = app.store.get_goal, []

    async def move_meanwhile(goal_id):  # the text edit reads the goal, then a date move lands before it writes
        row = await get_goal(goal_id)
        if not raced:
            raced.append(None)
            raced[0] = await app.goals.update(goal_id, target_date=later)
        return row

    app.store.get_goal = move_meanwhile
    edited = await app.goals.update(goal["id"], text="Finish the whole batch")
    assert raced[0]["moved_reminders"] and edited["moved_reminders"] == []
    assert edited["text"] == "Finish the whole batch" and edited["target_date"] == later
    due = datetime.fromisoformat((await app.store.get_reminder(OWNER, rid))["due_at"]).astimezone(tz)
    assert due.replace(tzinfo=None) == datetime.fromisoformat(f"{(target + timedelta(days=1)).isoformat()}T09:00")


async def test_a_linked_reminder_that_would_move_into_the_past_stays_where_it_is(make_app):
    from zoneinfo import ZoneInfo

    app = make_app()
    tz = ZoneInfo(app.config.timezone)
    now = app.dispatch.now().astimezone(tz)
    goal = await app.goals.create("Post the parcel", target_date=(now.date() + timedelta(days=1)).isoformat())
    rid = await app.dispatch.reminders.create((now + timedelta(hours=2)).replace(tzinfo=None).isoformat(), "Parcel")
    await app.goals.link_reminder(goal["id"], rid)
    before = (await app.store.get_reminder(OWNER, rid))["due_at"]
    updated = await app.goals.update(goal["id"], target_date=(now.date() - timedelta(days=3)).isoformat())
    assert updated["moved_reminders"] == [] and (await app.store.get_reminder(OWNER, rid))["due_at"] == before


async def test_a_reminder_being_delivered_stays_and_the_owner_is_told_why(make_app, browser):
    app = make_app()
    today = app.dispatch.now().date()
    goal = await app.goals.create("Finish the batch", target_date=(today + timedelta(days=10)).isoformat())
    rid = await app.dispatch.reminders.create(f"{(today + timedelta(days=9)).isoformat()}T09:00", "Batch due tomorrow")
    await app.goals.link_reminder(goal["id"], rid)
    before = (await app.store.get_reminder(OWNER, rid))["due_at"]
    app.dispatch.reminders._in_flight.add(rid)  # the scheduler has claimed it
    ctx = TurnCtx("owner_dm", OWNER, OWNER, app.home, app.store, OWNER, reminders=app.dispatch.reminders, app=app)
    moved = json.loads(await GOALS_TOOL.handler(
        {"action": "update", "goal_id": goal["public_id"], "target_date": (today + timedelta(days=11)).isoformat()}, ctx))
    assert moved["target_date"] == (today + timedelta(days=11)).isoformat()
    [row] = moved["reminders"]
    assert row["moved_with_goal"] is False and row["not_moved_because"] == "it is being sent right now"
    assert (await app.store.get_reminder(OWNER, rid))["due_at"] == before
    async with browser(app) as client:
        answer = (await client.post("/api/goals/update", headers=JSON, json={
            "id": goal["public_id"], "target_date": (today + timedelta(days=12)).isoformat()})).json()
    assert answer["message"] == (
        f'Updated goal #{goal["public_id"]}. Didn\'t move "Batch due tomorrow": it is being sent right now.')


async def test_the_goal_and_its_reminders_are_written_together_under_the_delivery_lock(make_app, monkeypatch):
    """Review of #388: the goal committed first, so a delivery or a failed reminder write could split them."""
    app = make_app()
    today = app.dispatch.now().date()
    goal = await app.goals.create("Finish the batch", target_date=(today + timedelta(days=10)).isoformat())
    rid = await app.dispatch.reminders.create(f"{(today + timedelta(days=9)).isoformat()}T09:00", "Batch due tomorrow")
    await app.goals.link_reminder(goal["id"], rid)
    before = (await app.store.get_reminder(OWNER, rid))["due_at"]
    write = app.store.update_goal
    held = []

    async def watched(*args, **kwargs):
        held.append(app.dispatch.reminders._delivery_lock.locked())  # the scheduler can't claim a reminder meanwhile
        return await write(*args, **kwargs)

    monkeypatch.setattr(app.store, "update_goal", watched)
    await app.goals.update(goal["id"], target_date=(today + timedelta(days=11)).isoformat())
    assert held == [True]
    moved = datetime.fromisoformat((await app.store.get_reminder(OWNER, rid))["due_at"])
    assert moved - datetime.fromisoformat(before) == timedelta(days=1)

    # A second linked reminder whose write fails after the first reminder's write has gone through.
    later = await app.dispatch.reminders.create(f"{(today + timedelta(days=10)).isoformat()}T18:00", "Batch due today")
    await app.goals.link_reminder(goal["id"], later)
    app.store._conn.execute(
        f"CREATE TRIGGER fail_second BEFORE UPDATE OF due_at ON reminders WHEN OLD.id = {later} "
        "BEGIN SELECT RAISE(ABORT, 'disk full'); END"
    )
    snapshot = {r: (await app.store.get_reminder(OWNER, r))["due_at"] for r in (rid, later)}
    with pytest.raises(sqlite3.Error, match="disk full"):
        await app.goals.update(goal["id"], target_date=(today + timedelta(days=12)).isoformat())
    assert (await app.goals.get(goal["id"]))["target_date"] == (today + timedelta(days=11)).isoformat()  # rolled back
    assert {r: (await app.store.get_reminder(OWNER, r))["due_at"] for r in (rid, later)} == snapshot  # first undone too


async def test_two_moves_at_once_leave_the_reminder_the_day_before_the_final_date(make_app, monkeypatch):
    """Review of #388: two moves both read the old date, so +1 and +2 shifted the reminder by 3."""
    app = make_app()
    today = app.dispatch.now().date()
    target = today + timedelta(days=10)
    goal = await app.goals.create("Finish the batch", target_date=target.isoformat())
    rid = await app.dispatch.reminders.create(f"{(target - timedelta(days=1)).isoformat()}T09:00", "Batch due tomorrow")
    await app.goals.link_reminder(goal["id"], rid)
    read = app.store.get_goal
    stale = await read(goal["id"])  # the second move read the goal before the first one wrote
    await app.goals.update(goal["id"], target_date=(target + timedelta(days=1)).isoformat())

    async def before_the_first_move(goal_id):
        return stale

    monkeypatch.setattr(app.store, "get_goal", before_the_first_move)
    await app.goals.update(goal["id"], target_date=(target + timedelta(days=2)).isoformat())
    monkeypatch.setattr(app.store, "get_goal", read)
    assert (await app.goals.get(goal["id"]))["target_date"] == (target + timedelta(days=2)).isoformat()
    due = datetime.fromisoformat((await app.store.get_reminder(OWNER, rid))["due_at"])
    assert due.date() == target + timedelta(days=1) and (due.hour, due.minute) == (9, 0)  # the day before, not +3


@pytest.mark.parametrize(("wall", "goal_day", "reason"), [
    ("2026-03-28T01:30", "2026-03-29", "01:30 on Sun 29 Mar 2026 doesn't exist (the clocks change)"),  # spring forward
    ("2026-10-24T01:30", "2026-10-25", "01:30 on Sun 25 Oct 2026 happens twice (the clocks change)"),  # fall back
])
async def test_a_move_onto_a_clock_change_keeps_the_reminder_and_says_why(make_app, wall, goal_day, reason):
    """Review of #388: 01:30 on a spring-forward day quietly became 02:30."""
    app = make_app()
    app.config = app.config.model_copy(update={"timezone": "Europe/London"})
    app.dispatch.now.at = datetime(2026, 3, 1, 12, tzinfo=timezone.utc)
    goal = await app.goals.create("Finish the batch", target_date=goal_day)
    rid = await app.dispatch.reminders.create(wall, "Batch due tomorrow")
    await app.goals.link_reminder(goal["id"], rid)
    before = (await app.store.get_reminder(OWNER, rid))["due_at"]
    updated = await app.goals.update(goal["id"], target_date=(date.fromisoformat(goal_day) + timedelta(days=1)).isoformat())
    assert updated["moved_reminders"] == []
    assert updated["unmoved_reminders"] == [{"id": await app.store.public_id("r", rid), "text": "Batch due tomorrow",
                                             "reason": reason}]
    assert (await app.store.get_reminder(OWNER, rid))["due_at"] == before


def test_dates_dom_reads_carry_their_weekday():
    from dom import goals
    assert day_label("2026-12-21") == "Mon 21 Dec 2026"
    assert day_label("2026-12-10T21:30:00+08:00", clock=True, year=False) == "Thu 10 Dec, 21:30"
    goal = {"public_id": "g1", "text": "Market stall", "status": "active", "target_date": "2026-12-21"}
    assert "target Mon 21 Dec 2026" in goals.prompt_block([goal], "owner_dm", OWNER, OWNER)
    assert "target date: Mon 21 Dec 2026" in goals.checkin_opener_note(goal)


async def test_goal_tool_and_remind_goal_link_in_owner_dm(make_app):
    app = make_app()
    now = app.dispatch.now()
    ctx = TurnCtx("owner_dm", OWNER, OWNER, app.home, app.store, OWNER, reminders=app.dispatch.reminders, app=app)

    created = json.loads(await GOALS_TOOL.handler({
        "action": "create", "text": "Read 20 pages a day", "category": "interests",
        "target_date": "2026-12-31", "check_in_rhythm": "every_few_days",
    }, ctx))
    gid = created["id"]

    rem = json.loads(await REMIND_TOOL.handler({
        "when": (now + timedelta(hours=3)).replace(tzinfo=None).isoformat(),
        "text": "Read before bed",
        "goal_id": gid,
    }, ctx))
    assert rem["goal_id"] == gid

    listed = json.loads(await GOALS_TOOL.handler({"action": "list"}, ctx))
    assert len(listed) == 1
    assert listed[0]["text"] == "Read 20 pages a day"
    assert [r["id"] for r in listed[0]["reminders"]] == [rem["id"]]

    noted = json.loads(await GOALS_TOOL.handler({"action": "note", "goal_id": gid, "note": "Finished chapter 2"}, ctx))
    assert noted["progress_note"] == "Finished chapter 2"

    paused = json.loads(await GOALS_TOOL.handler({"action": "set_status", "goal_id": gid, "status": "paused"}, ctx))
    assert paused["status"] == "paused"

    bad_link = await REMIND_TOOL.handler({
        "when": (now + timedelta(hours=4)).replace(tzinfo=None).isoformat(),
        "text": "Orphan",
        "goal_id": 9999,
    }, ctx)
    assert bad_link.startswith("error:")


async def test_goals_privacy_filter_keeps_goals_out_of_groups_and_friends(make_app):
    app = make_app()
    secret_goal = "Pay off secret credit card debt"
    await app.goals.create(secret_goal, category="money", check_in_rhythm="weekly")
    await app.store.set_chat_auth_status(GROUP, "approved", title="Book Club")
    await app.store.set_chat_auth_status(FRIEND, "approved", title="Fran")

    # 1. Tool offered ONLY in owner_dm, never in group or friend_dm
    assert "goals" in [t.name for t in await enabled_tools(app, "owner_dm")]
    assert "goals" not in [t.name for t in await enabled_tools(app, "group")]
    assert "goals" not in [t.name for t in await enabled_tools(app, "friend_dm")]

    # 2. Direct tool invocation from non-owner scopes or wrong chat/sender is refused in code
    for bad_ctx in (
        TurnCtx("group", GROUP, FRIEND, app.home, app.store, OWNER, app=app),
        TurnCtx("friend_dm", FRIEND, FRIEND, app.home, app.store, OWNER, app=app),
        TurnCtx("owner_dm", GROUP, OWNER, app.home, app.store, OWNER, app=app),
        TurnCtx("owner_dm", OWNER, FRIEND, app.home, app.store, OWNER, app=app),
    ):
        res = await GOALS_TOOL.handler({"action": "list"}, bad_ctx)
        assert res.startswith("error:") and secret_goal not in res

    # A turn with no sender (Dom's own bubble or an event) in the owner's DM is still his.
    no_sender = TurnCtx("owner_dm", OWNER, None, app.home, app.store, OWNER, app=app)
    assert secret_goal in await GOALS_TOOL.handler({"action": "list"}, no_sender)

    # 3. prompt_block / turn_note returns empty string outside owner_dm
    active = await app.goals.active()
    assert secret_goal in prompt_block(active, "owner_dm", OWNER, OWNER)
    assert prompt_block(active, "group", GROUP, OWNER) == ""
    assert prompt_block(active, "friend_dm", FRIEND, OWNER) == ""
    assert prompt_block(active, "owner_dm", FRIEND, OWNER) == ""
    assert await app.goals.turn_note("group", GROUP) == ""
    assert await app.goals.turn_note("friend_dm", FRIEND) == ""

    # 4. Actual dispatched turns: owner_dm sees the goal; group and friend_dm never see it
    await online(app, GROUP)
    await online(app, FRIEND)
    await online(app, OWNER)
    await deliver(app, tg(GROUP, FRIEND, "hey dom", msg_id=10))
    await deliver(app, tg(FRIEND, FRIEND, "hey dom", msg_id=11))
    await deliver(app, tg(OWNER, OWNER, "hey dom", msg_id=12))

    reqs = turn_requests(app)
    assert len(reqs) == 3
    assert secret_goal not in json.dumps(reqs[0])
    assert secret_goal not in json.dumps(reqs[1])
    assert secret_goal in json.dumps(reqs[2])


async def test_goal_checkin_respects_rhythm_and_opener_daily_limit(make_app):
    app = make_app(contents=(NO_RESPONSE, FINAL, FINAL, FINAL))
    openers, now = always_try(app, enabled=True, max_per_day=2)

    # Goal with no rhythm never triggers check-in
    await app.goals.create("Learn guitar", category="interests", check_in_rhythm="")
    # Goal with weekly rhythm created right now is not due yet
    weekly = await app.goals.create("Stretch every morning", category="health", check_in_rhythm="weekly")
    # Paused daily goal must never trigger check-in
    paused = await app.goals.create("Paused goal", category="productivity", check_in_rhythm="daily")
    await app.goals.set_status(paused["id"], "paused")

    assert await app.goals.due_checkin(now()) is None

    # Advance 6 days: still not due for weekly
    now.advance(days=6)
    assert await app.goals.due_checkin(now()) is None

    # Advance 1 more day (day 7): now due!
    now.advance(days=1)
    due = await app.goals.due_checkin(now())
    assert due is not None and due["id"] == weekly["id"]

    # First attempt answers no_response -> must NOT mark last_checkin_at
    await openers.maybe(now())
    assert not app.bot.of("send", OWNER)
    assert (await app.goals.get(weekly["id"]))["last_checkin_at"] is None
    assert "Stretch every morning" in app.script.requests[-1]["messages"][1]["content"]
    assert not app.script.requests[-1].get("tools")  # checking in cannot edit the goal or schedule work

    # Wait spacing (3h) and try again -> sends check-in and records last_checkin_at
    now.advance(hours=3)
    await openers.maybe(now())
    assert len(app.bot.of("send", OWNER)) == 1
    checked = await app.goals.get(weekly["id"])
    assert checked["last_checkin_at"] is not None
    assert any(h["kind"] == "checkin" for h in checked["history"])

    # Owner replies, 3h pass, day 8 -> weekly goal is NOT due again yet (ordinary opener runs instead)
    await opener_record(app, 6000, chat_id=OWNER, minutes_ago=0)
    await app.store.mark_chat_read(OWNER, 6000)
    now.advance(days=1)
    assert await app.goals.due_checkin(now()) is None
    await openers.maybe(now())
    assert "<goal_checkin>" not in turn_requests(app)[-1]["messages"][1]["content"]

    # Advance to day 14 (7 days after check-in) -> due again, but blocked when openers.max_per_day is reached
    now.advance(days=6)
    await opener_record(app, 6005, chat_id=OWNER, minutes_ago=60)
    await app.store.mark_chat_read(OWNER, 6005)
    assert (await app.goals.due_checkin(now()))["id"] == weekly["id"]
    day = openers._day(now())
    await app.store.kv_set("opener:sent", f"{day}/2")  # daily limit already hit
    sent_before = len(app.bot.of("send", OWNER))
    await openers.maybe(now())
    assert len(app.bot.of("send", OWNER)) == sent_before


async def test_goals_owner_only_api(make_app, browser):
    app = make_app()

    async with browser(app) as client:
        # Auth and same-origin JSON required
        assert (await client.get("/api/goals", headers={"Authorization": ""})).status_code == 403
        assert (await client.post("/api/goals/create", json={"text": "No origin"})).status_code == 403
        assert (await client.post("/api/goals/create", json={"text": "Bad origin"}, headers={"Origin": "https://evil.example.org"})).status_code == 403

        # Create
        r = await client.post("/api/goals/create", json={
            "text": "Save 20% of income", "category": "money", "target_date": "2026-12-01", "check_in_rhythm": "monthly",
        }, headers=JSON)
        assert r.status_code == 200
        data = r.json()
        assert data["ok"] is True
        gid = data["goal"]["id"]

        # Read the list
        listing = (await client.get("/api/goals")).json()
        assert len(listing["goals"]) == 1
        assert set(listing["categories"]) == {c for c in CATEGORIES if c}
        assert set(listing["rhythms"]) == {r for r in RHYTHMS if r}
        assert listing["statuses"] == list(STATUSES)
        assert listing["goals"][0]["text"] == "Save 20% of income"

        # Update + status change
        assert (await client.post("/api/goals/update", json={"id": gid, "text": "Save 25%", "clear_target_date": True}, headers=JSON)).json()["goal"]["target_date"] is None
        assert (await client.post("/api/goals/status", json={"id": gid, "status": "done", "note": "Reached!"}, headers=JSON)).json()["goal"]["status"] == "done"

        # Status filter
        assert len((await client.get("/api/goals?status=active")).json()["goals"]) == 0
        assert len((await client.get("/api/goals?status=done")).json()["goals"]) == 1

        # Home shows active count
        assert (await client.get("/api/home")).json()["goals"] == {"active_count": 0}


async def test_moving_a_goals_date_on_the_dashboard_says_its_reminder_moved(make_app, browser):
    app = make_app()
    today = app.dispatch.now().date()
    goal = await app.goals.create("Finish the batch", target_date=(today + timedelta(days=10)).isoformat())
    rid = await app.dispatch.reminders.create(f"{(today + timedelta(days=9)).isoformat()}T09:00", "Batch due tomorrow")
    await app.goals.link_reminder(goal["id"], rid)
    async with browser(app) as client:
        answer = (await client.post("/api/goals/update", headers=JSON, json={
            "id": goal["public_id"], "target_date": (today + timedelta(days=11)).isoformat()})).json()
    assert answer["message"] == f"Updated goal #{goal['public_id']}. Moved 1 linked reminder with its date."


async def test_a_reminder_move_is_claimed_only_when_the_goal_move_moved_it(make_app):
    """F-1, live: after a goal's date moved, Dom said its check-in "slid along… Sat 26 Dec, 20:00 now". It was never
    linked, the move result listed no reminder, and the claim check let it through."""
    from dom.actions import Actions, Bubble
    from dom.turn_ledger import TurnLedger, verify

    app = make_app()
    ctx = TurnCtx("owner_dm", OWNER, OWNER, app.home, app.store, OWNER, reminders=app.dispatch.reminders, app=app)
    gid = json.loads(await GOALS_TOOL.handler(
        {"action": "create", "text": "Finish reading Paper Lanterns", "target_date": "2026-12-20"}, ctx))["id"]
    await REMIND_TOOL.handler({"action": "create", "when": "2026-12-19T20:00", "text": "Paper Lanterns check-in"}, ctx)
    args = {"action": "update", "goal_id": gid, "target_date": "2026-12-27"}
    unlinked = await GOALS_TOOL.handler(args, ctx)
    assert json.loads(unlinked)["reminders_moved"] == [] and "none is linked" in json.loads(unlinked)["note"]
    claim = "pushed it to Sun 27 Dec. the check-in reminder slid along with it, so it's Sat 26 Dec, 20:00 now."

    async def checked(result, said=None):
        ledger = TurnLedger()
        ledger.record({"name": "goals", "arguments": json.dumps(args)}, result, ("goals", "update", 0))
        return (await verify(Actions(bubbles=[Bubble(text=said or claim)]), ledger, (), ctx, False)).bubbles[0].text

    assert "slid along" not in await checked(unlinked)
    # review of #399: a check-in is a goal's reminder, whatever the sentence calls it
    assert "slid along" not in await checked(unlinked, "pushed it to Sun 27 Dec. the check-in slid along with it.")
    assert "hasn't moved" in await checked(unlinked, "pushed it to Sun 27 Dec. the check-in hasn't moved.")
    # round 2: how goals work is no move claimed
    how = "pushed it to Sun 27 Dec. your check-in slides along with the goal."
    assert await checked(unlinked, how) == how
    assert "have moved" not in await checked(unlinked, "pushed it to Sun 27 Dec. your check-ins have moved too.")
    # linked, as the remind tool now asks for a goal's check-in: the move moves it, and the same claim stands
    linked = json.loads(await REMIND_TOOL.handler(
        {"action": "create", "when": "2026-12-26T20:00", "text": "Paper Lanterns check-in", "goal_id": gid}, ctx))
    args["target_date"] = "2027-01-03"
    moved = await GOALS_TOOL.handler(args, ctx)
    assert json.loads(moved)["reminders_moved"] == [linked["id"]]
    claim = "pushed it to Sun 3 Jan. the check-in reminder slid along with it, so it's Sat 2 Jan, 20:00 now."
    assert "slid along" in await checked(moved)
    assert "slid along" in await checked(moved, "pushed it to Sun 3 Jan. the check-in slid along to Sat 2 Jan, 20:00.")
    # review of #399: a true claim naming both ids stands; each id is matched against its own kind
    both = f"goal {gid} is on Sun 3 Jan now, and reminder {linked['id']} moved along to Sat 2 Jan, 20:00."
    assert await checked(moved, both) == both
    other_goal = both.replace(gid, "g" + "0" * 15)
    assert await checked(moved, other_goal) != other_goal


@pytest.mark.parametrize(("action", "args", "draft"), [
    # G-1, live (turns 394, 395, 399, 400): a goal's own "no reminder" was read as "you have no reminders"
    ("create", {"text": "Tidy the test bookshelf", "target_date": "2026-12-18"},
     "bookshelf goal's up: tidy it by Fri 18 Dec, no reminder attached. Glass Harbour check-in stays on Sat 26 Dec."),
    ("update", {"target_date": "2026-12-24"},
     "bookshelf goal moved to Thu 24 Dec, no reminder on it so nothing else shifted"),
    ("create", {"text": "Run a test 5k", "target_date": "2027-01-31", "note": "knees"},
     "test 5k goal's in, finish by Sun 31 Jan, with the knees note on it. no reminder unless you ask."),
    ("create", {"text": "Bake a sourdough loaf", "target_date": "2027-01-03"},
     "sourdough goal's in for Sun 3 Jan. No reminder on this one, say the word if you want one."),
])
async def test_a_goals_own_no_reminder_is_no_claim_about_the_reminder_list(make_app, action, args, draft):
    from dom.actions import Actions, Bubble
    from dom.turn_ledger import TurnLedger, verify

    app = make_app()
    ctx = TurnCtx("owner_dm", OWNER, OWNER, app.home, app.store, OWNER, reminders=app.dispatch.reminders, app=app)
    gid = json.loads(await GOALS_TOOL.handler({"action": "create", "text": "Tidy the test bookshelf"}, ctx))["id"]
    await REMIND_TOOL.handler({"action": "create", "when": "2026-12-26T20:00", "text": "Glass Harbour check-in"}, ctx)
    from dataclasses import replace

    ctx = replace(ctx, active_reminders=[{"id": "r1", "text": "Glass Harbour check-in", "when": "2026-12-26T20:00:00+08:00"}])
    call = {"action": action, **args, **({"goal_id": gid} if action == "update" else {})}
    ledger = TurnLedger()
    ledger.record({"name": "goals", "arguments": json.dumps(call)}, await GOALS_TOOL.handler(call, ctx),
                  ("goals", action, 0))
    answer = await verify(Actions(bubbles=[Bubble(text=draft)]), ledger, (), ctx, True)
    assert answer.bubbles[0].text == draft
    # the owner's reminders as a whole are still held to the list
    cut = (await verify(Actions(bubbles=[Bubble(text="goal's in. you have no reminders pending.")]), ledger, (), ctx,
                        True)).bubbles[0].text
    # what went through is said by name, since "goal's in" doesn't name the goal (R3: a confirmed change outlives a cut)
    assert cut.startswith("goal's in. ") and "no reminders" not in cut
    assert args.get("text", "Tidy the test bookshelf") in cut
    # and a reply cut whole says what went through, not a reminder list nobody asked for
    whole = (await verify(Actions(bubbles=[Bubble(text="you have no reminders pending.")]), ledger, (), ctx,
                          True)).bubbles[0].text
    assert whole.startswith(f"{'added' if action == 'create' else 'updated'} your goal") and "pending:" not in whole


async def test_a_check_in_move_recalled_in_a_later_turn_is_no_claim_to_check(make_app):
    """G-5, live (turn 415): asked "does the jigsaw goal have a reminder?", Dom recalled the check-in that moved with the
    goal earlier, and the reply was replaced by "nah, i haven't got that done"."""
    from dom.actions import Actions, Bubble, requested_actions
    from dom.turn_ledger import NOTHING_TO_BACK, TurnLedger, verify

    app = make_app()
    ctx = TurnCtx("owner_dm", OWNER, OWNER, app.home, app.store, OWNER, reminders=app.dispatch.reminders, app=app,
                  owner_texts=("does the jigsaw goal have a reminder?",))
    recap = "yep, check-in Sun 27 Dec 7pm, shifted to Tue 29 Dec when you moved the goal to Thu 31 Dec"
    requested = requested_actions("does the jigsaw goal have a reminder?")
    assert requested == ()
    answer = await verify(Actions(bubbles=[Bubble(text=recap)]), TurnLedger(), requested, ctx, True)
    assert answer.bubbles[0].text == recap
    # a question's reply cut whole for another reason is no denial of an action nobody asked for
    claim = "i moved the reminder to 9pm."
    answer = await verify(Actions(bubbles=[Bubble(text=claim)]), TurnLedger(), requested, ctx, True)
    assert [bubble.text for bubble in answer.bubbles] == [NOTHING_TO_BACK]
