"""Owner DM reminder retries, linked moves, and what the scheduler actually delivers."""

import asyncio
import json
from datetime import datetime, timezone

import pytest

from dom.telegram import handlers
from dom.tools import GOALS_TOOL, REMIND_TOOL
from test_agent import call, reply, said
from test_confirmed_action_survives import owner_ctx, reading_goal
from test_turn_effects import (
    ASK, CREATE, Model, cut_off_at, owner_message, reminders, restart, sent_texts, tick, told, use,
)
from test_usage import online
from tghelpers import OWNER, drain_dispatch


async def test_repeated_owner_turn_confirms_one_reminder_then_sends_once(make_app):
    app = make_app()
    await online(app, OWNER)
    first = "set for 1:30pm."
    again = "already set for 1:30pm."
    followup = "one dog walk reminder at 1:30pm."
    model = Model(
        reply(tool_calls=[call("remind", CREATE)]), reply(said(first)),
        reply(tool_calls=[call("remind", CREATE)]), reply(said(again)),
        reply(tool_calls=[call("remind", {"action": "list"})]), reply(said(followup)),
    )
    use(app, model)
    original = None
    for n in (1, 2, 3):
        await handlers.handle_message(app, owner_message(app, n, ASK if n < 3 else "which reminders are set?"))
        await drain_dispatch(app.dispatch)
        [row] = await reminders(app)
        if n == 1:
            original = row
        else:
            assert row == original
    assert sent_texts(app) == [first, again, followup]
    result = json.loads(next(m["content"] for m in model.requests[3]["messages"] if m["role"] == "tool"))
    assert result["id"] == row["public_id"] and result["already_set"] is True
    app.dispatch.now.advance(minutes=90)
    await app.dispatch.reminders.tick()
    await app.dispatch.reminders.tick()
    assert len(sent_texts(app)) == 4 and CREATE["text"] in sent_texts(app)[-1]
    assert (await reminders(app))[0]["status"] == "done"


async def test_a_restart_after_confirming_an_existing_reminder_reports_that_fact(make_app):
    app = make_app()
    await online(app, OWNER)
    await REMIND_TOOL.handler(CREATE, owner_ctx(app))
    await cut_off_at(app, Model(reply(tool_calls=[call("remind", CREATE)]), hold_at=2))
    after = Model()
    restart(app, after, minutes=1)
    await tick(app)
    assert len(await reminders(app)) == 1 and after.requests == []
    assert sent_texts(app) == told('already set "Walk the dog" for Thu 1 Jan, 13:30.')


async def test_only_an_exact_active_owner_match_with_the_same_goal_is_reused(make_app):
    app = make_app()
    ctx = owner_ctx(app, "Remind me daily to walk the dog")
    gid = await reading_goal(app)
    other = (await app.goals.create("Go outside"))["public_id"]

    async def create(**overrides):
        return json.loads(await REMIND_TOOL.handler({**CREATE, **overrides}, ctx))["id"]

    await app.dispatch.reminders.create(CREATE["when"], CREATE["text"], source="import:test")
    ids = await asyncio.gather(*(create(goal_id=gid) for _ in range(4)))
    assert len(set(ids)) == 1
    goal = await app.goals.get(await app.store.resolve("g", gid))
    assert [h["kind"] for h in goal["history"]].count("reminder_linked") == 1
    assert await create(goal_id=gid, when="2026-01-01T14:30+01:00") == ids[0]
    assert len({ids[0], await create(goal_id=other), await create(), await create(importance="critical"),
                await create(repeat="daily"), await create(when="2026-01-01T14:00")}) == 6
    assert len(await reminders(app)) == 7
    assert await app.dispatch.reminders.cancel(await app.store.resolve("r", ids[0]))
    assert await create(goal_id=gid) != ids[0]


async def test_deleted_goal_cannot_leave_a_standalone_reminder_on_a_concurrent_request(make_app):
    app = make_app()
    goal = await app.goals.create("Pack the bag")
    # The chat tool already resolved the goal when a dashboard deletion won the write race.
    assert await app.store.delete_goal(goal["id"], goal["created_at"], "Deleted goal", app.dispatch.now().isoformat()) == "deleted"
    with pytest.raises(ValueError, match="Goal not found"):
        await app.dispatch.reminders.place(CREATE["when"], CREATE["text"], "normal", "", chat_goal=goal["id"])
    assert await reminders(app) == []


@pytest.mark.parametrize("blocked", [False, True])
async def test_goal_moves_a_chain_of_check_ins_only_into_vacated_times(make_app, blocked):
    app = make_app()
    gid = await reading_goal(app)
    ctx = owner_ctx(app)
    for day in (18, 19):
        await REMIND_TOOL.handler({**CREATE, "when": f"2026-12-{day}T13:30", "goal_id": gid}, ctx)
    if blocked:  # a standalone reminder prevents either linked check-in from moving
        await REMIND_TOOL.handler({**CREATE, "when": "2026-12-20T13:30"}, ctx)
    moved = json.loads(await GOALS_TOOL.handler(
        {"action": "update", "goal_id": gid, "target_date": "2026-12-21"}, ctx))
    assert len(moved["reminders_moved"]) == (0 if blocked else 2)
    if blocked:
        assert all("already set" in r["not_moved_because"] for r in moved["reminders"])
    before = await app.goals.list_all()
    [listed] = json.loads(await GOALS_TOOL.handler({"action": "list"}, owner_ctx(app, "when are my check-ins?")))
    assert await app.goals.list_all() == before
    days = [18, 19] if blocked else [19, 20]
    assert [datetime.fromisoformat(r["due_at"]).day for r in listed["reminders"]] == days
    app.dispatch.now.at = datetime(2026, 12, 18, 13, 30, tzinfo=timezone.utc)
    await app.dispatch.reminders.tick()
    assert len(sent_texts(app)) == int(blocked)
