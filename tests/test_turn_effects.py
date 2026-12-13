"""Confirmed changes that outlive their turn (dom.turn_effects, R3 i144): a turn cut off between making a change and
replying, by a crash, a shutdown or a sleep, is told at the next start from the store, never made again.

Each case stops the turn at a named point with explicit events, never with sleeps, and has an uninterrupted control.
The persisted effect (the reminder rows) and the exact words delivered are both checked."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from datetime import timedelta

import httpx

from dom.owner_time import day_label
from dom.presence import Presence
from dom.dispatch import Dispatcher
from dom.telegram import handlers
from dom.turn_effects import CUT_OFF_LEAD
from dom.turn_ledger import receipt
from test_agent import call, reply, said
from test_usage import chat, online
from tghelpers import GROUP, FRIEND, OWNER, Clock, FixedRandom, drain_dispatch, no_sleep, tg

WHEN = "2026-01-01T13:30"
CREATE = {"action": "create", "text": "Walk the dog", "when": WHEN}


class Model:
    """A scripted chat model. `hold_at` (1-based) is the request that never answers: the turn is stuck there, after
    whatever tools the requests before it called, until the test stops it. `reached` is set when it arrives."""

    def __init__(self, *responses, hold_at: int | None = None):
        self.responses, self.hold_at = list(responses), hold_at
        self.requests: list[dict] = []
        self.reached = asyncio.Event()

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if "tools" not in body:  # a background call (the memory pass): not a turn
            return reply(said("ok"))
        self.requests.append(body)
        if len(self.requests) == self.hold_at:
            self.reached.set()
            await asyncio.Future()
        return self.responses.pop(0) if self.responses else reply(said("hmm"))


def use(app, model: Model) -> None:
    app.client = chat(httpx.AsyncClient(transport=httpx.MockTransport(model)), app)


def restart(app, model: Model, **later) -> None:
    """A process restart: a fresh dispatcher, `later` on, that knows only what the store kept."""
    clock = Clock(app.dispatch.now() + timedelta(**later))
    presence = Presence(app.store, app.dispatch.presence.tz, FixedRandom(), clock)
    app.dispatch = Dispatcher(app, presence, None, no_sleep, clock)
    use(app, model)


def owner_message(app, msg_id: int, text: str):
    return tg(OWNER, OWNER, text=text, msg_id=msg_id).model_copy(update={"date": app.dispatch.now()})


def sent_texts(app, chat_id=OWNER) -> list[str]:
    return [item[2] for item in app.bot.of("send", chat_id)]


async def reminders(app, text="Walk the dog") -> list[dict]:
    return [row for row in await app.store.list_reminders(OWNER) if row["text"] == text]


def due(at: str) -> str:
    return day_label(at, clock=True, year=False)


async def cut_off_at(app, model: Model, text: str = "remind me to walk the dog at 1:30pm") -> None:
    """The owner asks; the turn runs until the model request `model.hold_at`, and the process then stops."""
    use(app, model)
    await handlers.handle_message(app, owner_message(app, 1, text))
    await asyncio.wait_for(model.reached.wait(), timeout=5)  # a hang guard only
    await app.dispatch.close()


# ---- after the change committed, before the reply --------------------------------------------------------------------


async def test_control_an_uninterrupted_reminder_is_set_once_and_told_in_the_reply(make_app):
    app = make_app()
    await online(app, OWNER)
    model = Model(reply(tool_calls=[call("remind", CREATE)]), reply(said("done, i'll ping you at 1:30pm.")))
    use(app, model)
    await handlers.handle_message(app, owner_message(app, 1, "remind me to walk the dog at 1:30pm"))
    await drain_dispatch(app.dispatch)

    assert len(await reminders(app)) == 1
    assert sent_texts(app) == ["done, i'll ping you at 1:30pm."]
    assert await app.store.turn_effects(OWNER) == []  # nothing left to tell
    assert await app.store.get_unread(OWNER) == (0, None)


async def test_a_reminder_set_then_cut_off_before_the_reply_is_told_once_and_never_set_twice(make_app):
    app = make_app()
    await online(app, OWNER)
    await cut_off_at(app, Model(reply(tool_calls=[call("remind", CREATE)]), hold_at=2))
    assert len(await reminders(app)) == 1 and sent_texts(app) == []
    assert len(await app.store.turn_effects(OWNER)) == 1  # the change outlived the process
    assert (await app.store.get_unread(OWNER))[0] == 1

    after = Model(reply(tool_calls=[call("remind", CREATE)]), reply(said("set!")))  # what a replay would do
    restart(app, after, minutes=1)
    await app.dispatch.tick()
    await drain_dispatch(app.dispatch)

    [row] = await reminders(app)  # set once, not twice
    assert row["status"] == "active"
    assert sent_texts(app) == [f'{CUT_OFF_LEAD}\nset "Walk the dog" for {due(WHEN + ":00+00:00")}.']
    assert after.requests == []  # told from the store: no model call, so nothing could make it again
    assert await app.store.turn_effects(OWNER) == []
    assert await app.store.pending_sends(OWNER) == []
    assert await app.store.get_unread(OWNER) == (0, None)

    restart(app, after, minutes=2)  # a second restart tells nothing again
    await app.dispatch.tick()
    await drain_dispatch(app.dispatch)
    assert len(sent_texts(app)) == 1 and len(await reminders(app)) == 1


async def test_a_reminder_cancelled_after_the_cut_off_is_told_as_it_stands_and_never_brought_back(make_app):
    app = make_app()
    await online(app, OWNER)
    await cut_off_at(app, Model(reply(tool_calls=[call("remind", CREATE)]), hold_at=2))
    [row] = await reminders(app)
    assert await app.store.cancel_reminder(OWNER, row["id"])  # on the web page, while Dom was down

    restart(app, Model(), minutes=1)
    await app.dispatch.tick()
    await drain_dispatch(app.dispatch)
    [row] = await reminders(app)
    assert row["status"] == "cancelled"
    assert sent_texts(app) == [f'{CUT_OFF_LEAD}\nset "Walk the dog" earlier, but it\'s been cancelled since.']


async def test_a_move_overtaken_by_a_newer_edit_is_never_applied_over_it(make_app):
    app = make_app()
    await online(app, OWNER)
    reminder_id = await app.dispatch.reminders.create("2026-01-01T14:00", "Walk the dog")
    ref = (await app.store.get_reminder(OWNER, reminder_id))["public_id"]
    move = {"action": "update", "id": ref, "when": "2026-01-01T15:00"}
    await cut_off_at(app, Model(reply(tool_calls=[call("remind", move)]), hold_at=2), "move the dog walk to 3pm")
    moved = await app.store.get_reminder(OWNER, reminder_id)
    assert moved["due_at"] == "2026-01-01T15:00:00+00:00"
    # A newer edit after the cut-off: the owner moved it again himself.
    assert await app.store.update_reminder(
        OWNER, reminder_id, moved, text=moved["text"], due_at="2026-01-01T18:00:00+00:00",
        importance=moved["importance"], repeat=moved["repeat"],
    )

    after = Model(reply(tool_calls=[call("remind", move)]), reply(said("moved!")))
    restart(app, after, minutes=1)
    await app.dispatch.tick()
    await drain_dispatch(app.dispatch)
    now = await app.store.get_reminder(OWNER, reminder_id)
    assert now["due_at"] == "2026-01-01T18:00:00+00:00"  # the stale move never overwrote the newer one
    assert after.requests == []
    assert sent_texts(app) == [
        f'{CUT_OFF_LEAD}\nmoved "Walk the dog" earlier, and it\'s been changed since: it\'s due '
        f'{due("2026-01-01T18:00:00+00:00")} now.'
    ]


# ---- cut off mid-call --------------------------------------------------------------------------------------------------


def stop_inside_schedule(app, *, after_commit: bool) -> asyncio.Event:
    """The remind tool is stopped inside its store write: just after the reminder row committed, or just before."""
    reminders_ = app.dispatch.reminders
    real, reached = reminders_.schedule, asyncio.Event()

    async def schedule(*args, **kwargs):
        if after_commit:
            await real(*args, **kwargs)
        reached.set()
        await asyncio.Future()

    reminders_.schedule = schedule
    return reached


async def test_a_call_stopped_after_its_row_committed_is_read_from_the_row_and_told_not_redone(make_app):
    app = make_app()
    await online(app, OWNER)
    reached = stop_inside_schedule(app, after_commit=True)
    use(app, Model(reply(tool_calls=[call("remind", CREATE)])))
    await handlers.handle_message(app, owner_message(app, 1, "remind me to walk the dog at 1:30pm"))
    await asyncio.wait_for(reached.wait(), timeout=5)
    await app.dispatch.close()
    [effect] = await app.store.turn_effects(OWNER)
    assert effect["result"] is None  # the tool started; no answer was kept

    after = Model(reply(tool_calls=[call("remind", CREATE)]), reply(said("set!")))
    restart(app, after, minutes=1)
    await app.dispatch.tick()
    await drain_dispatch(app.dispatch)
    assert len(await reminders(app)) == 1
    assert after.requests == []
    assert sent_texts(app) == [f'{CUT_OFF_LEAD}\nset "Walk the dog" for {due(WHEN + ":00+00:00")}.']


async def test_a_call_stopped_before_its_row_committed_is_answered_again_and_set_once(make_app):
    app = make_app()
    await online(app, OWNER)
    reached = stop_inside_schedule(app, after_commit=False)
    use(app, Model(reply(tool_calls=[call("remind", CREATE)])))
    await handlers.handle_message(app, owner_message(app, 1, "remind me to walk the dog at 1:30pm"))
    await asyncio.wait_for(reached.wait(), timeout=5)
    await app.dispatch.close()
    assert await reminders(app) == []

    after = Model(reply(tool_calls=[call("remind", CREATE)]), reply(said("set for 1:30pm!")))
    restart(app, after, minutes=1)
    await app.dispatch.tick()
    await drain_dispatch(app.dispatch)
    assert len(await reminders(app)) == 1  # nothing was made, so the turn ran again and made it once
    assert sent_texts(app) == ["set for 1:30pm!"]
    assert await app.store.turn_effects(OWNER) == []


async def test_a_move_stopped_mid_call_with_the_row_changed_is_asked_about_once_never_redone(make_app):
    app = make_app()
    await online(app, OWNER)
    reminder_id = await app.dispatch.reminders.create("2026-01-01T14:00", "Walk the dog")
    ref = (await app.store.get_reminder(OWNER, reminder_id))["public_id"]
    move = {"action": "update", "id": ref, "when": "2026-01-01T15:00"}
    reminders_ = app.dispatch.reminders
    real, reached = reminders_.update, asyncio.Event()

    async def update(*args, **kwargs):
        await real(*args, **kwargs)
        reached.set()
        await asyncio.Future()

    reminders_.update = update
    use(app, Model(reply(tool_calls=[call("remind", move)])))
    await handlers.handle_message(app, owner_message(app, 1, "move the dog walk to 3pm"))
    await asyncio.wait_for(reached.wait(), timeout=5)
    await app.dispatch.close()

    after = Model(reply(tool_calls=[call("remind", move)]), reply(said("moved!")))
    restart(app, after, minutes=1)
    await app.dispatch.tick()
    await drain_dispatch(app.dispatch)
    assert after.requests == []  # never resent blindly
    assert (await app.store.get_reminder(OWNER, reminder_id))["due_at"] == "2026-01-01T15:00:00+00:00"
    assert sent_texts(app) == [
        f'{CUT_OFF_LEAD}\ni got cut off while moving "Walk the dog" and can\'t tell if it went through. it\'s due '
        f'{due("2026-01-01T15:00:00+00:00")} now. want me to move it?'
    ]
    restart(app, after, minutes=2)  # asked once
    await app.dispatch.tick()
    await drain_dispatch(app.dispatch)
    assert len(sent_texts(app)) == 1


# ---- a failed change -----------------------------------------------------------------------------------------------------


async def test_a_refused_change_cut_off_never_becomes_done_after_a_restart(make_app):
    app = make_app()
    await online(app, OWNER)
    past = {"action": "create", "text": "Walk the dog", "when": "2025-12-31T09:00"}  # gone: the tool refuses it
    await cut_off_at(app, Model(reply(tool_calls=[call("remind", past)]), hold_at=2))
    [effect] = await app.store.turn_effects(OWNER)
    assert receipt({"name": "remind", "arguments": effect["arguments"]}, effect["result"]).outcome == "refused"

    after = Model(reply(said("all set, i'll remind you!")), reply(said("yep, it's set for 1:30pm!")))  # claims, no call
    restart(app, after, minutes=1)
    await app.dispatch.tick()
    await drain_dispatch(app.dispatch)
    assert await reminders(app) == []
    assert after.requests  # answered again as usual, and the false claim corrected there
    assert sent_texts(app) == ["i haven't set that reminder yet."]  # never "done"


# ---- audience ---------------------------------------------------------------------------------------------------------


async def test_a_dm_change_cut_off_is_never_told_in_a_group_turn(make_app):
    app = make_app()
    await online(app, OWNER)
    await cut_off_at(app, Model(reply(tool_calls=[call("remind", CREATE)]), hold_at=2))

    after = Model(reply(said("hey all")))
    restart(app, after, minutes=1)
    await online(app, GROUP)
    await app.store.set_chat_auth_status(OWNER, "approved")
    group = tg(GROUP, FRIEND, text="dom you there?", msg_id=5).model_copy(update={"date": app.dispatch.now()})
    await handlers.handle_message(app, group)
    await drain_dispatch(app.dispatch)
    assert all("Walk the dog" not in text for text in sent_texts(app, GROUP))
    assert all("Walk the dog" not in json.dumps(request) for request in after.requests)
    assert len(await app.store.turn_effects(OWNER)) == 1  # still the DM's to tell

    await app.dispatch.tick()
    await drain_dispatch(app.dispatch)
    assert sent_texts(app) == [f'{CUT_OFF_LEAD}\nset "Walk the dog" for {due(WHEN + ":00+00:00")}.']


# ---- the reply's own send cut off (pending_sends) ----------------------------------------------------------------------


async def send_dies_recording(app, monkeypatch) -> None:
    """The reply reached Telegram and its record then failed: the send is left to `_reconcile_sends`."""
    real = app.store.record_new_message

    async def record(message, **kwargs):
        if message.role == "assistant":
            raise sqlite3.OperationalError("disk I/O error")
        return await real(message, **kwargs)

    monkeypatch.setattr(app.store, "record_new_message", record)
    model = Model(reply(tool_calls=[call("remind", CREATE)]), reply(said("done, i'll ping you at 1:30pm.")))
    use(app, model)
    await handlers.handle_message(app, owner_message(app, 1, "remind me to walk the dog at 1:30pm"))
    await drain_dispatch(app.dispatch)
    monkeypatch.setattr(app.store, "record_new_message", real)
    assert len(await app.store.pending_sends(OWNER)) == 1 and len(await app.store.turn_effects(OWNER)) == 1


async def test_a_reply_resent_word_for_word_tells_the_change_and_nothing_more(make_app, monkeypatch):
    app = make_app()
    await online(app, OWNER)
    await send_dies_recording(app, monkeypatch)

    restart(app, Model(), minutes=1)
    await app.dispatch.tick()
    await drain_dispatch(app.dispatch)
    assert sent_texts(app) == ["done, i'll ping you at 1:30pm."] * 2  # the one resend, as before (#445)
    assert await app.store.turn_effects(OWNER) == [] and len(await reminders(app)) == 1


async def test_a_reply_too_old_to_resend_still_has_its_change_told(make_app, monkeypatch):
    app = make_app()
    await online(app, OWNER)
    await send_dies_recording(app, monkeypatch)

    restart(app, Model(), minutes=11)
    await app.dispatch.tick()
    await drain_dispatch(app.dispatch)
    assert sent_texts(app) == [
        "done, i'll ping you at 1:30pm.", f'{CUT_OFF_LEAD}\nset "Walk the dog" for {due(WHEN + ":00+00:00")}.',
    ]
    assert await app.store.turn_effects(OWNER) == [] and len(await reminders(app)) == 1
