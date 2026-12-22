"""When the reminder loop looks: at the next due time, sooner when a change brings one forward, never in a spin.

The loop runs as the bot runs it (`Dispatcher._run_reminders`), on a clock that only moves when every task it started is
waiting on that clock. Nothing here depends on real time."""

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from dom.dispatch import TICK_SECONDS
from dom.reminders import HELD_SOURCE, MODEL_TIMEOUT, Reminders
from dom.review import SERVER
from dom.telegram.executor import MAX_FLOOD_WAIT_SECONDS
from test_w10_errors import _retry_after
from tghelpers import OWNER

START = datetime(2026, 1, 1, 12, tzinfo=timezone.utc)
SOON = timedelta(seconds=1)  # how close to its time a reminder has to go out


class Timeline:
    """The clock, the only wait the loop and its deliveries have, and what was sent when."""

    def __init__(self, app, *, at=START):
        self.app, self.dispatch, self.clock = app, app.dispatch, app.dispatch.now
        self.clock.at = at
        self.waits: list[tuple[datetime, asyncio.Future]] = []
        self.sent: list[tuple[datetime, str]] = []
        self.looks: list[datetime] = []
        self.styling: dict[str, float] = {}  # reminder text -> seconds the chat model takes over it
        self.dispatch.sleep = app.sleep = self.sleep
        reminders, send = self.dispatch.reminders, app.bot.send_message
        active = reminders.active

        async def style(owner, text, due_at):
            if seconds := self.styling.get(text):
                await self.sleep(seconds)
            return None

        async def record(chat_id, text, **kwargs):
            result = await send(chat_id, text, **kwargs)
            self.sent.append((self.clock.at, text.removeprefix("⏰ ")))
            return result

        async def look():
            self.looks.append(self.clock.at)
            return await active()

        reminders._in_character, reminders.active, app.bot.send_message = style, look, record

    async def sleep(self, seconds):
        wait = (self.clock.at + timedelta(seconds=seconds), asyncio.get_running_loop().create_future())
        self.waits.append(wait)
        try:
            await wait[1]
        finally:
            self.waits.remove(wait)

    def start(self):
        self.dispatch._spawn(self.dispatch._run_reminders())
        return self

    def _waiting(self):
        return [wait for wait in self.waits if not wait[1].done()]

    async def settle(self):
        """Until the loop and each delivery it started wait on the clock."""
        wake = getattr(self.dispatch.reminders, "wake", None)
        async with asyncio.timeout(20):  # reached only by a loop that never waits: a failure, not a hang
            while len(self._waiting()) != len(self.dispatch._tasks) or (wake is not None and wake.is_set()):
                await asyncio.sleep(0.001)

    async def run(self, **delta):
        until = self.clock.at + timedelta(**delta)
        while True:
            await self.settle()
            at, future = min(self._waiting(), key=lambda wait: wait[0])
            if at > until:
                self.clock.at = until
                return
            self.clock.at = max(self.clock.at, at)
            future.set_result(None)

    def late(self, text, due):
        """How long after `due` the one message with `text` went out."""
        [at] = [at for at, sent in self.sent if sent == text]
        return at - due


def at(when: datetime) -> str:
    return when.isoformat()


async def add(app, due, text="Check the kettle", importance="normal", repeat=""):
    return await app.dispatch.reminders.create(at(due), text, importance, repeat)


async def test_immediate_shutdown_does_not_leave_a_second_delivery_coroutine(make_app, monkeypatch):
    app = make_app()
    await add(app, START + timedelta(seconds=1), importance="critical")
    line = Timeline(app)
    line.clock.advance(seconds=2)
    tasks = []
    pending = []
    reminders = app.dispatch.reminders
    deliver = reminders._deliver

    def track(*args):
        pending.append(deliver(*args))
        return pending[-1]

    monkeypatch.setattr(reminders, "_deliver", track)

    def stop_at_shutdown(coro):
        task = app.dispatch._spawn(coro)
        task.cancel()  # before the new task ever gets a turn
        tasks.append(task)

    await app.dispatch.reminders.tick(spawn=stop_at_shutdown)
    assert len(tasks) == 1
    await asyncio.gather(*tasks, return_exceptions=True)
    assert not line.sent
    for coroutine in pending:
        coroutine.close()
    assert not pending  # no inner coroutine should exist if the enclosing task never started
    await app.dispatch.reminders.tick()
    assert [text for _, text in line.sent] == ["Check the kettle"]


@pytest.mark.parametrize("importance", ["critical", "normal", "casual"])
@pytest.mark.parametrize("seconds", [1, 59, 61, 3601])
async def test_a_reminder_goes_out_at_its_time_whatever_the_loops_phase(make_app, importance, seconds):
    app = make_app()
    due = START + timedelta(seconds=seconds)
    await add(app, due, importance=importance)
    line = Timeline(app).start()
    await line.run(seconds=seconds + 2 * TICK_SECONDS)
    assert timedelta(0) <= line.late("Check the kettle", due) < SOON


async def test_a_slow_delivery_does_not_hold_up_the_next_alarm(make_app):
    """The reported 60 to 80 seconds: one due just after a look waited for that look's model call, then a whole tick."""
    app = make_app()
    first, second = START + timedelta(minutes=1), START + timedelta(minutes=1, seconds=1)
    await add(app, first, "Stretch")
    await add(app, second, "Take the pan off", "critical")
    line = Timeline(app)
    line.styling["Stretch"] = MODEL_TIMEOUT
    line.start()
    await line.run(minutes=5)
    assert timedelta(0) <= line.late("Take the pan off", second) < SOON
    assert timedelta(0) <= line.late("Stretch", first) < timedelta(seconds=MODEL_TIMEOUT) + SOON
    assert await app.dispatch.reminders.active() == []


async def test_a_telegram_flood_wait_does_not_hold_up_the_next_alarm(make_app):
    app = make_app()
    first, second = START + timedelta(minutes=1), START + timedelta(minutes=1, seconds=2)
    await add(app, first, "Stretch")
    await add(app, second, "Take the pan off", "critical")
    line = Timeline(app)
    send, refused = app.bot.send_message, []

    async def flood_once(chat_id, text, **kwargs):
        if "Stretch" in text and not refused:
            refused.append(text)
            raise _retry_after(int(MAX_FLOOD_WAIT_SECONDS))
        return await send(chat_id, text, **kwargs)

    app.bot.send_message = flood_once
    line.start()
    await line.run(minutes=5)
    assert timedelta(0) <= line.late("Take the pan off", second) < SOON
    assert timedelta(0) <= line.late("Stretch", first) < timedelta(seconds=MAX_FLOOD_WAIT_SECONDS) + SOON


async def _new(app, due):
    await add(app, due)


async def _moved_earlier(app, due):
    [row] = await app.store.active_reminders(OWNER)
    await app.dispatch.reminders.update(row["id"], {"when": at(due)}, expected_created_at=row["created_at"])


async def _reinstated(app, due):
    reminders = app.dispatch.reminders
    [row] = await app.store.active_reminders(OWNER)
    await reminders.cancel(row["id"])
    assert (await reminders.reinstate(row["id"], row["created_at"], at(due)))[0]


async def _import_approved(app, due):
    assert await app.dispatch.reminders.propose_import(
        at(due), "Check the kettle", "normal", "", source="import:test", assistant_task=False) == "proposed"
    [card] = await app.proposals.pending()
    await app.proposals.decide(card["id"], True, revision=SERVER)


async def _retimed(app, due):
    """What a goal's new target date does to its check-ins."""
    [row] = await app.store.active_reminders(OWNER)

    async def write():
        return await app.store.update_reminder(
            OWNER, row["id"], row, text=row["text"], due_at=at(due), importance=row["importance"], repeat=row["repeat"])

    await app.dispatch.reminders.retime(write, lambda moved: [moved["id"]])


@pytest.mark.parametrize("change,existing", [
    (_new, False), (_moved_earlier, True), (_reinstated, True), (_import_approved, False), (_retimed, True),
])
async def test_a_change_that_brings_a_reminder_forward_resets_the_timer(make_app, change, existing):
    app = make_app()
    if existing:
        await add(app, START + timedelta(hours=1))
    line = Timeline(app).start()
    await line.run(seconds=10)  # waiting for a time later than the one about to be set
    due = line.clock.at + timedelta(seconds=5)
    await change(app, due)
    await line.run(minutes=2)
    assert timedelta(0) <= line.late("Check the kettle", due) < SOON


async def test_a_reminder_saved_by_a_turn_that_was_cut_off_still_resets_the_timer(make_app, monkeypatch):
    app = make_app()
    line = Timeline(app).start()
    await line.run(seconds=10)
    due, create, saved = line.clock.at + timedelta(seconds=5), app.store.create_reminder, asyncio.Event()

    async def save_then_hang(*args, **kwargs):
        await create(*args, **kwargs)
        saved.set()
        await asyncio.Future()

    monkeypatch.setattr(app.store, "create_reminder", save_then_hang)
    turn = asyncio.create_task(add(app, due))
    await saved.wait()
    turn.cancel()
    await asyncio.gather(turn, return_exceptions=True)
    await line.run(minutes=2)
    assert timedelta(0) <= line.late("Check the kettle", due) < SOON


@pytest.mark.parametrize("cancelled", ["before", "while styling"])
async def test_a_cancelled_reminder_is_never_sent(make_app, cancelled):
    app = make_app()
    key = await add(app, START + timedelta(seconds=30))
    line = Timeline(app)
    line.styling["Check the kettle"] = 10
    line.start()
    await line.run(seconds=20 if cancelled == "before" else 35)
    assert app.dispatch.reminders.is_delivering(key) == (cancelled == "while styling")
    assert await app.dispatch.reminders.cancel(key)
    await line.run(minutes=5)
    assert line.sent == [] and (await app.store.get_reminder(OWNER, key))["status"] == "cancelled"


async def test_quiet_hours_hold_what_they_held_without_a_spin(make_app):
    app = make_app()
    night = START.replace(hour=2)
    due = night + timedelta(seconds=90)
    line = Timeline(app, at=night)
    await add(app, due, "Water the plants")
    await add(app, due, "Stretch", "casual")
    await add(app, due + timedelta(seconds=5), "Take the pill", "critical")
    line.start()
    await line.run(hours=1)
    assert [text for _, text in line.sent] == ["Take the pill"]
    assert timedelta(0) <= line.late("Take the pill", due + timedelta(seconds=5)) < SOON
    assert len(line.looks) <= 60 + 5  # once a minute, the two due times, and after the one delivery
    await line.run(hours=6)
    held = {text: at for at, text in line.sent if "Take the pill" not in text}
    assert set(held) == {"Water the plants (late)", "Stretch (late)"}
    awake = night.replace(hour=7, minute=30)
    assert all(awake <= at <= awake + timedelta(seconds=TICK_SECONDS) for at in held.values())


async def test_an_idle_loop_looks_once_a_minute(make_app):
    """A clock that jumps, or a row another process wrote, is still noticed within the minute it always was."""
    app = make_app()
    await add(app, START + timedelta(days=3))
    line = Timeline(app).start()
    await line.run(hours=1)
    gaps = {later - earlier for earlier, later in zip(line.looks, line.looks[1:])}
    assert gaps == {timedelta(seconds=TICK_SECONDS)}


async def test_a_failed_delivery_is_retried_at_its_time_and_not_before(make_app):
    app = make_app()
    due = START + timedelta(seconds=30)
    await add(app, due, importance="critical")
    line = Timeline(app)
    send, tries = app.bot.send_message, []

    async def down_at_first(chat_id, text, **kwargs):
        tries.append(line.clock.at)
        if len(tries) < 4:
            raise OSError("network down")
        return await send(chat_id, text, **kwargs)

    app.bot.send_message = down_at_first
    line.start()
    await line.run(minutes=30)
    expected = [timedelta(minutes=minutes) for minutes in (0, 1, 1 + 2, 1 + 2 + 4)]
    assert len(tries) == 4
    assert all(timedelta(0) <= tried - due - wait < SOON for tried, wait in zip(tries, expected))
    assert len(line.sent) == 1


async def test_new_words_for_a_half_sent_reminder_replace_the_old_ones(make_app):
    """The look a change asks for comes after its old delivery state is gone, saved chunks included."""
    app = make_app()
    due = START + timedelta(seconds=30)
    part = "x" * 2750
    await add(app, due, f"Details.\n\n```text\n{(part + chr(10)) * 3}```", "critical")
    line = Timeline(app)
    send, tries = app.bot.send_message, []

    async def second_fails(chat_id, text, **kwargs):
        tries.append(text)
        if len(tries) == 2:
            raise OSError("network down")
        return await send(chat_id, text, **kwargs)

    app.bot.send_message = second_fails
    line.start()
    await line.run(seconds=40)
    assert len(tries) == 2 and len(line.sent) == 1
    [row] = await app.dispatch.reminders.active()
    changed = line.clock.at
    await app.dispatch.reminders.update(row["id"], {"text": "Take the pill"}, expected_created_at=row["created_at"])
    await line.run(minutes=5)
    assert [text for _, text in line.sent[1:]] == ["Take the pill"]
    assert line.late("Take the pill", changed) < SOON


@pytest.mark.parametrize("importance", ["critical", "normal"])
async def test_a_look_during_a_failing_delivery_cannot_skip_its_backoff(make_app, importance):
    """Looks no longer wait for deliveries, so a second one can hold a row the first is about to fail."""
    app = make_app()
    key = await add(app, START + timedelta(seconds=30), importance=importance)
    line, reminders, tries = Timeline(app), app.dispatch.reminders, []

    async def down(chat_id, text, **kwargs):
        tries.append(text)
        raise OSError("network down")

    app.bot.send_message = down
    line.clock.advance(seconds=31)
    row = await app.store.get_reminder(OWNER, key)
    await reminders._deliver(OWNER, row, False)
    await reminders._deliver(OWNER, row, False)
    assert len(tries) == 1
    line.clock.advance(minutes=1)
    await reminders._deliver(OWNER, row, False)
    assert len(tries) == 2


async def test_looks_during_a_delivery_never_send_it_twice(make_app):
    app = make_app()
    due = START + timedelta(seconds=30)
    await add(app, due, "Stretch", "critical", "daily")
    line = Timeline(app)
    line.styling["Stretch"] = 15
    line.start()
    for n in range(8):  # each new reminder makes the loop look again, several times while the first is being styled
        await line.run(seconds=5)
        await add(app, START + timedelta(days=1, minutes=n), f"Later {n}")
    await line.run(minutes=5)
    assert [text for _, text in line.sent] == ["Stretch"]
    [row] = [row for row in await app.dispatch.reminders.active() if row["text"] == "Stretch"]
    assert row["due_at"] == at(due + timedelta(days=1))


async def test_a_busy_minute_sends_each_reminder_once_at_its_own_time(make_app):
    app = make_app()
    due = {f"Alarm {n}": START + timedelta(seconds=30 + 2 * n) for n in range(30)}
    line = Timeline(app)
    for text, when in due.items():
        await add(app, when, text, "critical")
        line.styling[text] = MODEL_TIMEOUT
    line.start()
    await line.run(minutes=10)
    assert sorted(text for _, text in line.sent) == sorted(due)
    slowest = max(line.late(text, when) for text, when in due.items())
    assert slowest < timedelta(seconds=MODEL_TIMEOUT) + SOON
    assert len(line.looks) <= 10 + 2 * len(due) + 1  # a minute's look, each due time and each delivery


async def test_a_restart_mid_delivery_sends_the_reminder_once(make_app):
    app = make_app()
    due = START + timedelta(seconds=30)
    await add(app, due, importance="critical")
    line = Timeline(app)
    line.styling["Check the kettle"] = 15
    line.start()
    await line.run(seconds=35)
    dispatch = app.dispatch
    tasks = list(dispatch._tasks)
    for task in tasks:  # as `close` stops them
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    assert line.sent == [] and len(await app.dispatch.reminders.active()) == 1
    dispatch.reminders = Reminders(app)  # the next process knows only what the store kept
    line = Timeline(app, at=due + timedelta(minutes=2)).start()
    await line.run(minutes=5)
    assert [(at - due, text) for at, text in line.sent] == [(timedelta(minutes=2), "Check the kettle (late)")]


async def test_a_held_reminder_leaves_delivery_without_a_spin(make_app):
    app = make_app()
    await add(app, START + timedelta(seconds=30), "Search the web for today's top stories and summarise them for me")
    line = Timeline(app).start()
    await line.run(minutes=5)
    assert await app.dispatch.reminders.active() == [] and len(line.looks) <= 5 + 4
    [card] = await app.proposals.pending()
    assert card["source"] == HELD_SOURCE


async def test_a_store_that_fails_is_asked_again_a_minute_later(make_app, monkeypatch):
    app = make_app()
    due = START + timedelta(seconds=30)
    await add(app, due)
    line = Timeline(app)
    read, failures = app.store.get_reminder, []

    async def locked(*args):
        if len(failures) < 2:
            failures.append(line.clock.at)
            raise OSError("database is locked")
        return await read(*args)

    monkeypatch.setattr(app.store, "get_reminder", locked)
    line.start()
    await line.run(minutes=10)
    assert len(failures) == 2 and failures[1] - failures[0] >= timedelta(seconds=30)
    assert line.late("Check the kettle", due) <= timedelta(seconds=2 * TICK_SECONDS) + SOON


async def test_an_unclaimed_bot_waits_out_the_minute(make_app):
    app = make_app(owner_id=None)
    line = Timeline(app)
    line.start()
    await line.run(minutes=3)
    assert line.looks == [] and line.sent == []
