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
import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError, TelegramRetryAfter
from aiogram.methods import SendMessage

from dom.dispatch import Dispatcher
from dom.owner_time import day_label
from dom.presence import Presence
from dom.telegram import handlers
from dom.turn_effects import ASK_AGAIN, CUT_OFF_LEAD
from dom.turn_ledger import receipt
from test_agent import call, reply, said
from test_owner_events import texts as owner_events
from test_usage import chat, online
from tghelpers import FRIEND, GROUP, OWNER, Clock, FixedRandom, drain_dispatch, no_sleep, tg

WHEN = "2026-01-01T13:30"
CREATE = {"action": "create", "text": "Walk the dog", "when": WHEN}
ASK = "remind me to walk the dog at 1:30pm"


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


class Jev:
    """Scripted decisions: `answers` by question key; any other key has no answer."""

    def __init__(self, **answers):
        self.answers, self.calls = answers, []

    async def decide(self, state, questions):
        self.calls.append((state, questions))
        return {key: self.answers.get(key) for key in questions}


def use(app, model: Model) -> None:
    app.client = chat(httpx.AsyncClient(transport=httpx.MockTransport(model)), app)


def restart(app, model: Model, jev=None, **later) -> None:
    """A process restart: a fresh dispatcher, `later` on, that knows only what the store kept."""
    clock = Clock(app.dispatch.now() + timedelta(**later))
    presence = Presence(app.store, app.dispatch.presence.tz, FixedRandom(), clock)
    app.dispatch = Dispatcher(app, presence, jev, no_sleep, clock)
    use(app, model)


async def tick(app) -> None:
    await app.dispatch.tick()
    await drain_dispatch(app.dispatch)


def owner_message(app, msg_id: int, text: str):
    return tg(OWNER, OWNER, text=text, msg_id=msg_id).model_copy(update={"date": app.dispatch.now()})


def sent_texts(app, chat_id=OWNER) -> list[str]:
    return [item[2] for item in app.bot.of("send", chat_id)]


async def reminders(app, text="Walk the dog") -> list[dict]:
    return [row for row in await app.store.list_reminders(OWNER) if row["text"] == text]


def due(at: str) -> str:
    return day_label(at, clock=True, year=False)


SET = f'set "Walk the dog" for {due(WHEN + ":00+00:00")}.'


def told(*lines: str, more: bool = True) -> list[str]:
    """The one message a cut-off turn's changes are told in. With no Jev to say the owner's message asked only for
    them, it ends by asking him to send anything else again (S6)."""
    return ["\n".join([CUT_OFF_LEAD, *lines, *([ASK_AGAIN] if more else [])])]


async def cut_off_at(app, model: Model, text: str = ASK) -> None:
    """The owner asks; the turn runs until the model request `model.hold_at`, and the process then stops."""
    use(app, model)
    await handlers.handle_message(app, owner_message(app, 1, text))
    await asyncio.wait_for(model.reached.wait(), timeout=5)  # a hang guard only
    await app.dispatch.close()


def stop_inside(app, method: str, *, after_commit: bool) -> asyncio.Event:
    """A reminders method the remind tool calls is stopped inside its store write: just after it committed, or just
    before."""
    target = app.dispatch.reminders
    real, reached = getattr(target, method), asyncio.Event()

    async def stopped(*args, **kwargs):
        if after_commit:
            await real(*args, **kwargs)
        reached.set()
        await asyncio.Future()

    setattr(target, method, stopped)
    return reached


async def cut_off_mid_call(app, reached: asyncio.Event, args: dict, text: str = ASK) -> None:
    use(app, Model(reply(tool_calls=[call("remind", args)])))
    await handlers.handle_message(app, owner_message(app, 1, text))
    await asyncio.wait_for(reached.wait(), timeout=5)
    await app.dispatch.close()


async def walk_at_two(app) -> tuple[int, dict]:
    reminder_id = await app.dispatch.reminders.create("2026-01-01T14:00", "Walk the dog")
    ref = (await app.store.get_reminder(OWNER, reminder_id))["public_id"]
    return reminder_id, {"action": "update", "id": ref, "when": "2026-01-01T15:00"}


# ---- after the change committed, before the reply --------------------------------------------------------------------


async def test_control_an_uninterrupted_reminder_is_set_once_and_told_in_the_reply(make_app):
    app = make_app()
    await online(app, OWNER)
    use(app, Model(reply(tool_calls=[call("remind", CREATE)]), reply(said("done, i'll ping you at 1:30pm."))))
    await handlers.handle_message(app, owner_message(app, 1, ASK))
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
    await tick(app)

    [row] = await reminders(app)  # set once, not twice
    assert row["status"] == "active"
    assert sent_texts(app) == told(SET)
    assert after.requests == []  # told from the store: no model call, so nothing could make it again
    assert await app.store.turn_effects(OWNER) == []
    assert await app.store.pending_sends(OWNER) == []
    assert await app.store.get_unread(OWNER) == (0, None)

    restart(app, after, minutes=2)  # a second restart tells nothing again
    await tick(app)
    assert len(sent_texts(app)) == 1 and len(await reminders(app)) == 1


@pytest.mark.parametrize(("answer", "more"), [("only", False), ("more", True)])
async def test_the_ask_again_line_goes_only_when_jev_says_the_message_held_more(make_app, answer, more):
    """S6: "remind me at 1:30. also what's a good puppy name?" is not answered by the telling message: it says so."""
    app = make_app()
    await online(app, OWNER)
    await cut_off_at(app, Model(reply(tool_calls=[call("remind", CREATE)]), hold_at=2),
                     "remind me to walk the dog at 1:30pm. also what's a good puppy name?")
    jev = Jev(more={"type": "choice", "choice": answer, "confidence": 0.9})
    restart(app, Model(), jev, minutes=1)
    await tick(app)
    assert sent_texts(app) == told(SET, more=more)
    state, _ = next(call for call in jev.calls if "more" in call[1])
    assert "puppy name" in state


async def test_a_reminder_cancelled_after_the_cut_off_is_told_as_it_stands_and_never_brought_back(make_app):
    app = make_app()
    await online(app, OWNER)
    await cut_off_at(app, Model(reply(tool_calls=[call("remind", CREATE)]), hold_at=2))
    [row] = await reminders(app)
    assert await app.store.cancel_reminder(OWNER, row["id"])  # on the web page, while Dom was down

    restart(app, Model(), minutes=1)
    await tick(app)
    [row] = await reminders(app)
    assert row["status"] == "cancelled"
    assert sent_texts(app) == told(f"{SET} it's been cancelled since.")


async def test_a_reminder_that_went_off_after_the_cut_off_is_said_to_have_gone_off_not_cancelled(make_app):
    """R1/S4: a fired one-off is done, not cancelled."""
    app = make_app()
    await online(app, OWNER)
    await cut_off_at(app, Model(reply(tool_calls=[call("remind", CREATE)]), hold_at=2))
    [row] = await reminders(app)
    await app.store.finish_reminder(row["id"], WHEN + ":00+00:00", None)

    restart(app, Model(reply(tool_calls=[call("remind", CREATE)])), minutes=1)
    await tick(app)
    assert [row["status"] for row in await reminders(app)] == ["done"]
    assert sent_texts(app) == told(f"{SET} it's already gone off.")


async def test_a_move_overtaken_by_a_newer_edit_is_never_applied_over_it(make_app):
    app = make_app()
    await online(app, OWNER)
    reminder_id, move = await walk_at_two(app)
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
    await tick(app)
    now = await app.store.get_reminder(OWNER, reminder_id)
    assert now["due_at"] == "2026-01-01T18:00:00+00:00"  # the stale move never overwrote the newer one
    assert after.requests == []
    assert sent_texts(app) == told(
        f'moved "Walk the dog" to {due("2026-01-01T15:00:00+00:00")}. it\'s been changed since: it\'s due '
        f'{due("2026-01-01T18:00:00+00:00")} now.'
    )


# ---- cut off mid-call ------------------------------------------------------------------------------------------------


async def test_a_call_stopped_after_its_row_committed_is_told_from_its_binding_not_redone(make_app):
    app = make_app()
    await online(app, OWNER)
    await cut_off_mid_call(app, stop_inside(app, "place", after_commit=True), CREATE)
    [effect] = await app.store.turn_effects(OWNER)
    assert effect["result"] is None and effect["object_id"] is not None  # bound in the reminder's own commit

    after = Model(reply(tool_calls=[call("remind", CREATE)]), reply(said("set!")))
    restart(app, after, minutes=1)
    await tick(app)
    assert len(await reminders(app)) == 1
    assert after.requests == []
    assert sent_texts(app) == told(SET)


async def test_a_committed_set_cancelled_before_recovery_is_never_set_again(make_app):
    """R1, the replay's first case: the active list no longer shows it, but its binding does."""
    app = make_app()
    await online(app, OWNER)
    await cut_off_mid_call(app, stop_inside(app, "place", after_commit=True), CREATE)
    [row] = await reminders(app)
    assert await app.store.cancel_reminder(OWNER, row["id"])

    after = Model(reply(tool_calls=[call("remind", CREATE)]), reply(said("set!")))
    restart(app, after, minutes=1)
    await tick(app)
    assert [row["status"] for row in await reminders(app)] == ["cancelled"]  # one row, not a second one
    assert after.requests == []
    assert sent_texts(app) == told(f"{SET} it's been cancelled since.")


async def test_a_call_stopped_before_its_row_committed_is_answered_again_and_set_once(make_app):
    app = make_app()
    await online(app, OWNER)
    await cut_off_mid_call(app, stop_inside(app, "place", after_commit=False), CREATE)
    assert await reminders(app) == []

    after = Model(reply(tool_calls=[call("remind", CREATE)]), reply(said("set for 1:30pm!")))
    restart(app, after, minutes=1)
    await tick(app)
    assert len(await reminders(app)) == 1  # nothing was made, so the turn ran again and made it once
    assert sent_texts(app) == ["set for 1:30pm!"]
    assert await app.store.turn_effects(OWNER) == []


async def test_an_uncommitted_set_is_never_confirmed_by_another_reminder_with_its_words(make_app):
    """R1, the replay's second case: a reminder with the same text at 18:00, made meanwhile, is not this 13:30 one."""
    app = make_app()
    await online(app, OWNER)
    await cut_off_mid_call(app, stop_inside(app, "place", after_commit=False), CREATE)
    after = Model(reply(tool_calls=[call("remind", CREATE)]), reply(said("set for 1:30pm!")))
    restart(app, after, minutes=1)
    await app.dispatch.reminders.create("2026-01-01T18:00", "Walk the dog")  # unrelated, on the web page meanwhile
    await tick(app)
    assert sent_texts(app) == ["set for 1:30pm!"]  # never "set ... for 18:00"
    assert sorted(row["due_at"] for row in await reminders(app)) == [
        "2026-01-01T13:30:00+00:00", "2026-01-01T18:00:00+00:00",
    ]


async def test_a_move_stopped_after_its_commit_is_told_not_redone(make_app):
    app = make_app()
    await online(app, OWNER)
    reminder_id, move = await walk_at_two(app)
    await cut_off_mid_call(app, stop_inside(app, "update", after_commit=True), move, "move the dog walk to 3pm")

    after = Model(reply(tool_calls=[call("remind", move)]), reply(said("moved!")))
    restart(app, after, minutes=1)
    await tick(app)
    assert after.requests == []
    assert (await app.store.get_reminder(OWNER, reminder_id))["due_at"] == "2026-01-01T15:00:00+00:00"
    assert sent_texts(app) == told(f'moved "Walk the dog" to {due("2026-01-01T15:00:00+00:00")}.')


async def test_a_move_stopped_before_its_commit_leaves_the_row_and_is_answered_again(make_app):
    """The unchanged-row branch: nothing bound, the reminder as it was, and the turn runs again."""
    app = make_app()
    await online(app, OWNER)
    reminder_id, move = await walk_at_two(app)
    await cut_off_mid_call(app, stop_inside(app, "update", after_commit=False), move, "move the dog walk to 3pm")
    assert (await app.store.get_reminder(OWNER, reminder_id))["due_at"] == "2026-01-01T14:00:00+00:00"

    after = Model(reply(tool_calls=[call("remind", move)]), reply(said("moved it to 3pm!")))
    restart(app, after, minutes=1)
    await tick(app)
    assert after.requests  # answered again
    assert (await app.store.get_reminder(OWNER, reminder_id))["due_at"] == "2026-01-01T15:00:00+00:00"
    assert sent_texts(app) == ["moved it to 3pm!"]


async def test_the_unclear_kind_asks_once(make_app):
    """A change with no binding to read (none today but a future kind) is asked about once, in plain words."""
    from dom import turn_effects

    app = make_app()
    outcome = await turn_effects.outcome(app, {"tool": "future_tool", "action": "pause", "arguments": "{}", "result": None,
                                               "object_id": None, "object": None, "before": {}})
    assert outcome.kind == "unclear" and outcome.line.endswith("want me to check and do it again?")


# ---- a failed change -------------------------------------------------------------------------------------------------


async def test_a_refused_change_cut_off_never_becomes_done_after_a_restart(make_app):
    app = make_app()
    await online(app, OWNER)
    past = {"action": "create", "text": "Walk the dog", "when": "2025-12-31T09:00"}  # gone: the tool refuses it
    await cut_off_at(app, Model(reply(tool_calls=[call("remind", past)]), hold_at=2))
    [effect] = await app.store.turn_effects(OWNER)
    assert receipt({"name": "remind", "arguments": effect["arguments"]}, effect["result"]).outcome == "refused"
    assert effect["object_id"] is None

    after = Model(reply(said("all set, i'll remind you!")), reply(said("yep, it's set for 1:30pm!")))  # claims, no call
    restart(app, after, minutes=1)
    await tick(app)
    assert await reminders(app) == []
    assert after.requests  # answered again as usual, and the false claim corrected there
    assert sent_texts(app) == ["i haven't set that reminder yet."]  # never "done"


# ---- audience --------------------------------------------------------------------------------------------------------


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

    await tick(app)
    assert sent_texts(app) == told(SET)


# ---- the reply's own send cut off (pending_sends) --------------------------------------------------------------------


async def send_dies_recording(app, monkeypatch) -> None:
    """The reply reached Telegram and its record then failed: the send is left to `_reconcile_sends`."""
    real = app.store.record_new_message

    async def record(message, **kwargs):
        if message.role == "assistant":
            raise sqlite3.OperationalError("disk I/O error")
        return await real(message, **kwargs)

    monkeypatch.setattr(app.store, "record_new_message", record)
    use(app, Model(reply(tool_calls=[call("remind", CREATE)]), reply(said("done, i'll ping you at 1:30pm."))))
    await handlers.handle_message(app, owner_message(app, 1, ASK))
    await drain_dispatch(app.dispatch)
    monkeypatch.setattr(app.store, "record_new_message", real)
    assert len(await app.store.pending_sends(OWNER)) == 1 and len(await app.store.turn_effects(OWNER)) == 1


async def test_a_reply_resent_word_for_word_tells_the_change_and_nothing_more(make_app, monkeypatch):
    app = make_app()
    await online(app, OWNER)
    await send_dies_recording(app, monkeypatch)

    restart(app, Model(), minutes=1)
    await tick(app)
    assert sent_texts(app) == ["done, i'll ping you at 1:30pm."] * 2  # the one resend, as before (#445)
    assert await app.store.turn_effects(OWNER) == [] and len(await reminders(app)) == 1


async def test_a_reply_too_old_to_resend_still_has_its_change_told(make_app, monkeypatch):
    app = make_app()
    await online(app, OWNER)
    await send_dies_recording(app, monkeypatch)

    restart(app, Model(), minutes=11)
    await tick(app)
    assert sent_texts(app) == ["done, i'll ping you at 1:30pm.", *told(SET, more=False)]  # its message is read now
    assert await app.store.turn_effects(OWNER) == [] and len(await reminders(app)) == 1


async def test_a_delivered_reply_is_never_followed_by_cut_off_after_a_crash_before_the_turn_ends(make_app, monkeypatch):
    """S1: the reply went out whole, and the process died before the turn finished: its send's own end told the
    change, so the next start says nothing more."""
    app = make_app()
    await online(app, OWNER)

    async def dies(*args, **kwargs):  # the process dies right after the send settled
        raise sqlite3.OperationalError("disk I/O error")  # as a crash right there leaves it

    monkeypatch.setattr(app.store, "forget_effects", dies)
    use(app, Model(reply(tool_calls=[call("remind", CREATE)]), reply(said("done, i'll ping you at 1:30pm."))))
    await handlers.handle_message(app, owner_message(app, 1, ASK))
    await drain_dispatch(app.dispatch)
    monkeypatch.undo()

    restart(app, Model(), minutes=1)
    await tick(app)
    assert sent_texts(app) == ["done, i'll ping you at 1:30pm."]
    assert await app.store.turn_effects(OWNER) == []


# ---- the telling message itself --------------------------------------------------------------------------------------


def failing_telling(app, make_error) -> dict:
    real = app.bot.__dict__.setdefault("real_send", app.bot.send_message)
    count = {"n": 0}

    async def send(chat_id, text, **kw):
        if text.startswith(CUT_OFF_LEAD) and make_error is not None:
            count["n"] += 1
            raise make_error(chat_id, text)
        return await real(chat_id, text, **kw)

    app.bot.send_message = send
    return count


async def test_a_telling_message_telegram_refuses_goes_to_the_owners_events_and_frees_the_chat(make_app):
    """S2: a permanent refusal never holds the DM: one try, an event, and the next message is answered."""
    app = make_app()
    await online(app, OWNER)
    await cut_off_at(app, Model(reply(tool_calls=[call("remind", CREATE)]), hold_at=2))
    after = Model(reply(said("hey!")))
    restart(app, after, minutes=1)
    count = failing_telling(app, lambda chat_id, text: TelegramBadRequest(
        method=SendMessage(chat_id=chat_id, text=text), message="Bad Request: no"))
    await tick(app)
    assert count["n"] == 1 and sent_texts(app) == []
    assert await app.store.turn_effects(OWNER) == [] and await app.store.get_unread(OWNER) == (0, None)
    events = await owner_events(app)
    assert any(SET in line and "Telegram refused" in line for line in events)

    await handlers.handle_message(app, owner_message(app, 2, "hello?"))
    await drain_dispatch(app.dispatch)
    assert sent_texts(app) == ["hey!"] and len(after.requests) == 1
    await tick(app)
    assert count["n"] == 1  # never tried again


async def test_a_telling_message_that_keeps_failing_is_given_up_within_its_bound(make_app):
    """S2: an uncertain failure every time: the chat is free after a bounded number of tries, with one event."""
    app = make_app()
    await online(app, OWNER)
    await cut_off_at(app, Model(reply(tool_calls=[call("remind", CREATE)]), hold_at=2))
    restart(app, Model(), minutes=1)
    count = failing_telling(app, lambda chat_id, text: TelegramNetworkError(
        method=SendMessage(chat_id=chat_id, text=text), message="request timed out"))
    for _ in range(6):
        await tick(app)
        app.dispatch.now.advance(seconds=30)
    assert count["n"] == 2
    assert await app.store.turn_effects(OWNER) == [] and await app.store.pending_sends(OWNER) == []
    assert await app.store.get_unread(OWNER) == (0, None)
    events = await owner_events(app)
    assert sum(SET in line for line in events) == 1 and sum("cut off" in line for line in events) == 1
    assert len(await reminders(app)) == 1


async def test_a_restart_between_tell_attempts_still_bounds_sends_to_two(make_app):
    """A restart between tell attempt 1 and its resend keeps the shared MAX_TELL_ATTEMPTS = 2 budget."""
    app = make_app()
    await online(app, OWNER)
    await cut_off_at(app, Model(reply(tool_calls=[call("remind", CREATE)]), hold_at=2))
    restart(app, Model(), minutes=1)
    first = failing_telling(app, lambda chat_id, text: TelegramNetworkError(
        method=SendMessage(chat_id=chat_id, text=text), message="request timed out"))
    await tick(app)
    assert first["n"] == 1
    assert len(await app.store.pending_sends(OWNER)) == 1 and len(await app.store.turn_effects(OWNER)) == 1

    restart(app, Model(), minutes=1)
    second = failing_telling(app, lambda chat_id, text: TelegramNetworkError(
        method=SendMessage(chat_id=chat_id, text=text), message="request timed out"))
    for _ in range(4):
        await tick(app)
        app.dispatch.now.advance(seconds=30)

    assert first["n"] + second["n"] == 2
    assert await app.store.turn_effects(OWNER) == [] and await app.store.pending_sends(OWNER) == []
    assert await app.store.get_unread(OWNER) == (0, None)
    events = await owner_events(app)
    assert sum(SET in line for line in events) == 1 and sum("cut off" in line for line in events) == 1
    assert len(await reminders(app)) == 1


async def test_a_stale_tell_row_gives_up_without_a_second_tell(make_app):
    """A tell row older than RESEND_CUTOFF gives up and settles its effects without sending a second tell."""
    app = make_app()
    await online(app, OWNER)
    await cut_off_at(app, Model(reply(tool_calls=[call("remind", CREATE)]), hold_at=2))
    restart(app, Model(), minutes=1)
    count = failing_telling(app, lambda chat_id, text: TelegramNetworkError(
        method=SendMessage(chat_id=chat_id, text=text), message="request timed out"))
    await tick(app)
    assert count["n"] == 1 and sent_texts(app) == []

    failing_telling(app, None)
    app.dispatch.now.advance(minutes=11)
    await tick(app)

    assert count["n"] == 1 and sent_texts(app) == []
    assert await app.store.turn_effects(OWNER) == [] and await app.store.pending_sends(OWNER) == []
    assert await app.store.get_unread(OWNER) == (0, None)
    events = await owner_events(app)
    assert sum(SET in line for line in events) == 1 and sum("cut off" in line for line in events) == 1
    assert len(await reminders(app)) == 1


async def test_a_flood_stopped_telling_message_keeps_its_changes_and_goes_out_next_time(make_app):
    """S5: Telegram's flood limit stopped it before it went out: nothing is lost or read."""
    app = make_app()
    await online(app, OWNER)
    await cut_off_at(app, Model(reply(tool_calls=[call("remind", CREATE)]), hold_at=2))
    restart(app, Model(), minutes=1)
    count = failing_telling(app, lambda chat_id, text: TelegramRetryAfter(
        method=SendMessage(chat_id=chat_id, text=text), message="flood", retry_after=60))
    await tick(app)
    assert count["n"] == 1 and sent_texts(app) == []
    assert len(await app.store.turn_effects(OWNER)) == 1 and (await app.store.get_unread(OWNER))[0] == 1

    failing_telling(app, None)
    app.dispatch.now.advance(minutes=2)
    await tick(app)
    assert sent_texts(app) == told(SET)
    assert await app.store.turn_effects(OWNER) == []


async def test_a_change_too_old_to_be_news_goes_to_the_owners_events(make_app):
    """P3: after a long outage the change is told among his events, not as a fresh message in the chat."""
    app = make_app()
    await online(app, OWNER)
    await cut_off_at(app, Model(reply(tool_calls=[call("remind", CREATE)]), hold_at=2))
    restart(app, Model(), hours=25)
    await tick(app)
    assert not any(text.startswith(CUT_OFF_LEAD) for text in sent_texts(app))
    assert any(SET in line and "too long ago" in line for line in await owner_events(app))
    assert await app.store.turn_effects(OWNER) == [] and await app.store.get_unread(OWNER) == (0, None)


async def test_the_telling_message_forgets_its_changes_in_its_own_record(make_app, monkeypatch):
    """Its first record is what forgets the changes (`effects_told`): a crash right after it, before its send is
    settled, never tells them a second time."""
    app = make_app()
    await online(app, OWNER)
    await cut_off_at(app, Model(reply(tool_calls=[call("remind", CREATE)]), hold_at=2))
    restart(app, Model(), minutes=1)
    real = app.store.end_send

    async def dies_after_the_record(chat_id, thread_id, **kwargs):
        if kwargs.get("told_through") is not None:
            raise sqlite3.OperationalError("disk I/O error")  # dies between the record and the send's end
        return await real(chat_id, thread_id, **kwargs)

    monkeypatch.setattr(app.store, "end_send", dies_after_the_record)
    await tick(app)
    assert sent_texts(app) == told(SET)
    assert await app.store.turn_effects(OWNER) == []  # forgotten with the record, not with the end
    monkeypatch.undo()

    restart(app, Model(), minutes=2)
    await tick(app)
    assert sent_texts(app) == told(SET)  # said once
    assert await app.store.pending_sends(OWNER) == []


@pytest.mark.parametrize("do_restart", [False, True])
async def test_a_flood_stopped_reply_keeps_its_changes_and_never_makes_them_twice(make_app, do_restart):
    """Flood control before bubble 1 leaves the trigger unread and keeps turn_effects, so a later tick tells once."""
    app = make_app()
    await online(app, OWNER)
    use(app, Model(
        reply(tool_calls=[call("remind", CREATE)]), reply(said("done, i'll ping you at 1:30pm.")),
        reply(tool_calls=[call("remind", CREATE)]), reply(said("set again!")),
    ))
    real = app.bot.send_message

    async def flood_send(chat_id, text, **kw):
        raise TelegramRetryAfter(method=SendMessage(chat_id=chat_id, text=text), message="flood", retry_after=60)

    app.bot.send_message = flood_send
    await handlers.handle_message(app, owner_message(app, 1, ASK))
    await drain_dispatch(app.dispatch)

    assert len(await reminders(app)) == 1 and sent_texts(app) == []
    assert (await app.store.get_unread(OWNER))[0] == 1
    assert len(await app.store.turn_effects(OWNER)) == 1

    app.bot.send_message = real
    if do_restart:
        restart(app, Model(reply(tool_calls=[call("remind", CREATE)]), reply(said("set again!"))), minutes=2)
    else:
        app.dispatch.now.advance(minutes=2)
    await tick(app)

    assert len(await reminders(app)) == 1
    assert await app.store.get_unread(OWNER) == (0, None)
    assert await app.store.turn_effects(OWNER) == []
    assert sent_texts(app) == told(SET)


@pytest.mark.parametrize(("bubbles", "delivered_report"), [
    # Rule: when some bubbles went out, only changes already reported in the delivered bubbles are dropped;
    # any change whose reporting bubble did not go out (or when zero bubbles went out) is still told once.
    (["one sec, checking your schedule.", SET], False),
    # An echo that names the subject and the time but confirms nothing: never read as a report by code alone.
    ([f'one sec, checking your dog walk slot for {due(WHEN + ":00+00:00")}...', SET], False),
    # Embedded in other prose (here: uncertainty about it) is not a report: Jev reads it, and without Jev it's told.
    (["one sec, checking whether I already " + SET, SET], False),
    ([SET, "anything else you need?"], True),
    # The receipt standing as its own line, with other spacing and case, is a report.
    (["ok!\n  " + SET.upper(), "anything else you need?"], True),
])
async def test_a_partially_delivered_reply_tells_only_unreported_changes(make_app, bubbles, delivered_report):
    """Partial-send control: a multi-bubble reply cut off after bubble 1 whose resend fails on bubble 2."""
    app = make_app()
    await online(app, OWNER)
    reply_json = json.dumps({"bubbles": [{"text": text} for text in bubbles]})
    use(app, Model(reply(tool_calls=[call("remind", CREATE)]), reply(reply_json)))

    real = app.bot.send_message
    fail_second = True

    async def fail_on_second(chat_id, text, **kw):
        nonlocal fail_second
        if fail_second and text == bubbles[1]:
            raise TelegramNetworkError(method=SendMessage(chat_id=chat_id, text=text), message="request timed out")
        return await real(chat_id, text, **kw)

    app.bot.send_message = fail_on_second
    await handlers.handle_message(app, owner_message(app, 1, ASK))
    await drain_dispatch(app.dispatch)

    # Bubble 1 was delivered and recorded; bubble 2 failed and left pending_sends with sent == 1.
    assert sent_texts(app) == [bubbles[0]]
    [pending] = await app.store.pending_sends(OWNER)
    assert pending["sent"] == 1
    assert len(await app.store.turn_effects(OWNER)) == 1

    # Restart; the resend of bubble 2 fails too and is given up.
    restart(app, Model(), minutes=1)
    app.bot.send_message = fail_on_second
    await tick(app)

    expected = [bubbles[0]] if delivered_report else [bubbles[0], *told(SET, more=False)]
    assert sent_texts(app) == expected
    assert await app.store.turn_effects(OWNER) == [] and await app.store.pending_sends(OWNER) == []
    assert await app.store.get_unread(OWNER) == (0, None)
    assert len(await reminders(app)) == 1
    assert any("cut off" in line for line in await owner_events(app))


# ---- the same process ------------------------------------------------------------------------------------------------


async def test_a_turn_that_failed_in_this_process_reuses_its_results_and_is_not_told_as_cut_off(make_app):
    """The in-process skip: a failed turn's results live on in memory, so its retry composes again with them."""
    app = make_app()
    await online(app, OWNER)
    use(app, Model(reply(tool_calls=[call("remind", CREATE)]), httpx.Response(400, json={"error": "bad"}),
                   reply(tool_calls=[call("remind", CREATE)]), reply(said("set for 1:30pm!"))))
    await handlers.handle_message(app, owner_message(app, 1, ASK))
    await drain_dispatch(app.dispatch)
    assert len(await app.store.turn_effects(OWNER)) == 1  # failed: still noted, and still carried in memory
    assert app.dispatch._failed_tools

    app.dispatch.now.advance(minutes=1)
    await tick(app)
    assert len(await reminders(app)) == 1
    assert not any(text.startswith(CUT_OFF_LEAD) for text in sent_texts(app))
    assert sent_texts(app)[-1:] == ["set for 1:30pm!"]
    assert await app.store.turn_effects(OWNER) == []


async def test_a_turn_superseded_in_this_process_reuses_its_results_and_is_not_told_as_cut_off(make_app):
    """The in-process skip for an interrupted turn: a newer message cuts the turn off after its change, and the turn
    that answers both composes with the change's result, never told as cut off and never made twice."""
    app = make_app()
    await online(app, OWNER)
    model = Model(reply(tool_calls=[call("remind", CREATE)]), reply(tool_calls=[call("remind", CREATE)]),
                  reply(said("set for 1:30pm!")), hold_at=2)
    use(app, model)
    await handlers.handle_message(app, owner_message(app, 1, ASK))
    await asyncio.wait_for(model.reached.wait(), timeout=5)
    assert len(await app.store.turn_effects(OWNER)) == 1
    await handlers.handle_message(app, owner_message(app, 2, "thanks"))
    await drain_dispatch(app.dispatch)
    assert len(await reminders(app)) == 1
    assert sent_texts(app) == ["set for 1:30pm!"]
    assert await app.store.turn_effects(OWNER) == []


async def test_an_effect_is_bound_once_to_its_own_kind_of_write(make_app):
    """A second reminder write in the same task, or a follow-up settled there, never rebinds the change."""
    from dom.store.store import TURN_EFFECT

    app = make_app()
    effect = await app.store.begin_effect(OWNER, None, 1, "remind", "create", json.dumps(CREATE), {},
                                          at=app.dispatch.now())
    token = TURN_EFFECT.set(effect)
    try:
        first = await app.dispatch.reminders.create(WHEN, "Walk the dog")
        await app.dispatch.reminders.create("2026-01-01T18:00", "Walk the cat")
    finally:
        TURN_EFFECT.reset(token)
    [row] = await app.store.turn_effects(OWNER)
    assert row["object_id"] == first and row["object"]["text"] == "Walk the dog"


@pytest.mark.parametrize(("tool", "args", "line", "method"), [
    ("goals", {"action": "create", "text": "Learn pottery"}, 'added your goal "Learn pottery".', "create_goal"),
    ("between_chats", {"action": "add", "effect": "never", "description": "pottery"},
     'saved rule #1: pings and answers, anywhere: never: "pottery".', "add_mind_rule"),
    ("files", {"action": "write", "path": "pottery.txt", "content": "clay"},
     'wrote "pottery.txt".', "write_text"),
    ("goals", {"action": "update", "text": "Learn pottery"},
     'updated your goal "Learn pottery".', "update_goal"),
    ("between_chats", {"action": "remove", "id": "1"}, "removed rule #1.", "revoke_mind_rule"),
    ("files", {"action": "move", "path": "pottery.txt", "to": "clay.txt"},
     'moved "pottery.txt" to "clay.txt".', "move"),
    ("files", {"action": "delete", "path": "pottery.txt"},
     'deleted "pottery.txt".', "delete"),
])
@pytest.mark.parametrize("cut", ["before_write", "after_write", "after_tell"])
async def test_restart_recovers_one_local_effect(make_app, monkeypatch, tool, args, line, method, cut):
    await _restart_local_effect(make_app, monkeypatch, tool, args, line, method, cut)


async def test_restart_does_not_recreate_an_owner_deleted_write(make_app, monkeypatch):
    await _restart_local_effect(make_app, monkeypatch, "files", {
        "action": "write", "path": "pottery.txt", "content": "clay",
    }, "", "write_text", "owner_deleted")


async def _restart_local_effect(make_app, monkeypatch, tool, args, line, method, cut):
    from threading import Event

    from dom.workspace import Tree, workspace

    app = make_app()
    await online(app, OWNER)
    action = args["action"]
    if action == "update":
        goal = await app.goals.create("Try pottery")
        args = {**args, "goal_id": str(goal["public_id"])}
    elif action == "remove":
        await app.store.add_mind_rule(app.dispatch.now(), scope="all", effect="never", description="pottery")
    elif action in {"move", "delete"}:
        workspace(app.home.root).write_text("pottery.txt", "clay")
    real_call = reply(tool_calls=[call(tool, args)])
    reported = {
        "write": "ok: wrote 4 bytes to pottery.txt.",
        "move": "ok: moved pottery.txt to clay.txt.",
        "delete": "ok: deleted the file pottery.txt.",
    }.get(action, line)

    def turn():
        return Model(real_call, reply(said(reported)))

    reached = asyncio.Event()
    ask = f"please make my pottery change ({tool})"
    wire = turn()
    with monkeypatch.context() as patch:
        if cut == "after_tell":
            async def stop_after_tell(*args, **kwargs):
                raise sqlite3.OperationalError("simulated process stop after recording the reply")

            patch.setattr(app.store, "forget_effects", stop_after_tell)
        elif tool == "files":
            loop, release = asyncio.get_running_loop(), Event()
            original = getattr(Tree, method)

            def stopped(tree, *args):
                if cut == "owner_deleted":
                    # At restart this looks exactly like a write that never started.
                    original(tree, *args)
                    tree.delete(args[0])
                if cut == "after_write":
                    original(tree, *args)
                loop.call_soon_threadsafe(reached.set)
                assert release.wait(5)
                raise OSError("simulated process stop")

            patch.setattr(Tree, method, stopped)
        else:
            original = getattr(app.store, method)

            async def stopped(*args, **kwargs):
                if cut == "after_write":
                    await original(*args, **kwargs)
                reached.set()
                await asyncio.Future()

            patch.setattr(app.store, method, stopped)
        use(app, wire)
        await handlers.handle_message(app, owner_message(app, 1, ask))
        if cut == "after_tell":
            await drain_dispatch(app.dispatch)
        else:
            await asyncio.wait_for(reached.wait(), timeout=5)
        await app.dispatch.close()
        if tool == "files" and cut != "after_tell":
            release.set()

    after = turn()
    restart(app, after, minutes=1)
    await tick(app)
    if action == "write" and cut in ("before_write", "owner_deleted"):
        assert not after.requests
        assert "can't confirm" in sent_texts(app)[0]
        assert "pottery.txt" not in {item["name"] for item in workspace(app.home.root).list("")["entries"]}
        assert not await app.store.turn_effects(OWNER)
        return
    assert sent_texts(app) == (told(line) if cut == "after_write" else [reported])
    assert bool(after.requests) == (cut == "before_write")
    assert not await app.store.turn_effects(OWNER)
    if tool == "goals":
        [goal] = await app.store.list_goals()
        expected_history = ["edited", "created"] if action == "update" else ["created"]
        assert goal["text"] == "Learn pottery" and [row["kind"] for row in goal["history"]] == expected_history
    elif tool == "between_chats":
        [rule] = await app.store.mind_rules(revoked=True)
        assert rule["description"] == "pottery" and bool(rule["revoked_at"]) == (action == "remove")
    else:
        tree = workspace(app.home.root)
        if action in {"move", "delete"}:
            assert "pottery.txt" not in {item["name"] for item in tree.list("")["entries"]}
        if action != "delete":
            assert tree.read_bytes("clay.txt" if action == "move" else "pottery.txt")[1] == b"clay"


def test_files_combine_receipt_counts_as_a_mutation():
    refused = receipt(
        {"name": "files", "arguments": json.dumps({"action": "combine", "parts": ["a.txt"], "to": "out.pdf"})},
        "error: Nothing was saved. combine takes PDF, Word, Excel and PowerPoint files and saves a .pdf.",
    )
    done = receipt(
        {"name": "files", "arguments": json.dumps({"action": "combine", "parts": ["a.pdf", "b.pdf"], "to": "out.pdf"})},
        "ok: made out.pdf (2 pages).",
    )
    assert refused.mutation is True and refused.outcome == "refused"
    assert done.mutation is True and done.outcome == "done"
