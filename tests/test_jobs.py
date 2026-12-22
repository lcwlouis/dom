import asyncio
from collections import Counter

import pytest

from tghelpers import OWNER


@pytest.mark.asyncio
async def test_job_runs_once_per_due_local_day_and_survives_restart(make_app):
    from dom.jobs import DailyJobs

    app = make_app()
    app.config = app.config.model_copy(update={"timezone": "Asia/Singapore"})
    clock = app.dispatch.now
    clock.advance(hours=3)
    ran = []

    async def run():
        ran.append(clock())

    def register():
        jobs = DailyJobs(app, clock)
        jobs.register("example", lambda now, habits: now.hour >= 12, run)
        return jobs

    jobs = register()
    await jobs.tick()
    await jobs.tick()
    await register().tick()
    assert len(ran) == 1
    assert await app.store.kv_get("job:example:last") == clock().date().isoformat()

    clock.advance(hours=1)
    await jobs.tick()
    assert len(ran) == 1
    clock.advance(hours=12)
    await jobs.tick()
    assert len(ran) == 2


@pytest.mark.asyncio
async def test_job_failure_retries_only_three_times_per_day(make_app, caplog):
    from dom.jobs import DailyJobs

    app = make_app()
    clock = app.dispatch.now
    attempts = []

    async def fail():
        attempts.append(clock())
        raise RuntimeError("example failure")

    for _ in range(6):
        jobs = DailyJobs(app, clock)
        jobs.register("fail", lambda now, habits: True, fail)
        await jobs.tick()
        clock.advance(minutes=15)
    assert len(attempts) == 4
    assert "example failure" in caplog.text
    assert await app.store.kv_get("job:fail:last") is None

    clock.advance(days=1)
    await jobs.tick()
    assert len(attempts) == 5


@pytest.mark.asyncio
async def test_a_failed_job_waits_before_its_next_try(make_app):
    from dom.jobs import DailyJobs

    app = make_app()
    clock = app.dispatch.now
    attempts = []

    async def fail():
        attempts.append(clock())
        raise RuntimeError("the model is down")

    jobs = DailyJobs(app, clock)
    jobs.register("fail", lambda now, habits: True, fail)
    for _ in range(5):  # a tick every minute, as the scheduler runs it
        await jobs.tick()
        clock.advance(minutes=1)
    assert len(attempts) == 1  # the model's few minutes of trouble do not use up the day's tries
    clock.advance(minutes=15)
    await jobs.tick()
    assert len(attempts) == 2


@pytest.mark.asyncio
async def test_a_job_that_could_not_work_is_not_done_for_the_day(make_app, caplog):
    from dom.jobs import DailyJobs, Unfinished

    app = make_app()
    clock = app.dispatch.now
    held = [True]
    ran = []

    async def run():
        if held:
            raise Unfinished("held back")
        ran.append(clock())

    jobs = DailyJobs(app, clock)
    jobs.register("held", lambda now, habits: True, run)
    await jobs.tick()
    assert await app.store.kv_get("job:held:last") is None
    assert "failed" not in caplog.text  # nothing went wrong: it only waits
    held.clear()
    await jobs.tick()
    assert ran == []  # not before the wait
    clock.advance(minutes=15)
    await jobs.tick()
    assert len(ran) == 1 and await app.store.kv_get("job:held:last") == clock().date().isoformat()


@pytest.mark.asyncio
async def test_job_ticks_never_overlap(make_app):
    from dom.jobs import DailyJobs

    app = make_app(OWNER)
    jobs = DailyJobs(app, app.dispatch.now)
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def first():
        calls.append("first")
        entered.set()
        await release.wait()
        calls.append("finished")

    async def second():
        calls.append("second")

    jobs.register("first", lambda now, habits: True, first)
    jobs.register("second", lambda now, habits: True, second)
    task = asyncio.create_task(jobs.tick())
    await entered.wait()
    concurrent = asyncio.create_task(jobs.tick())
    await asyncio.sleep(0)
    assert calls == ["first"]
    release.set()
    await asyncio.gather(task, concurrent)
    assert calls == ["first", "finished", "second"]


# ---- the daily jobs beside the heartbeat ---------------------------------------------------------------------------


class SlowJob:
    """A daily job that stays in its run until it is released, and notes the task it runs in."""

    def __init__(self):
        self.entered, self.release, self.runs, self.finished, self.task = asyncio.Event(), asyncio.Event(), 0, 0, None

    async def __call__(self):
        self.runs += 1
        self.task = asyncio.current_task()
        self.entered.set()
        await self.release.wait()
        self.finished += 1


class Scheduler:
    """The dispatcher's own loop (`Dispatcher._run`) with a single slow daily job, stepped a tick at a time: its wait
    between ticks is held until `tick` lets it go, so nothing here depends on real time."""

    def __init__(self, app, monkeypatch):
        self.dispatch, self.slow = app.dispatch, SlowJob()
        self._waiting, self._gate = asyncio.Event(), None

        async def no_reminders():
            """The reminders have a loop of their own; only the scheduler's waits here."""

        monkeypatch.setattr(self.dispatch, "sleep", self._wait)
        monkeypatch.setattr(self.dispatch, "_run_reminders", no_reminders)
        monkeypatch.setattr(self.dispatch.cross_chat, "start", lambda: None)
        self.dispatch.jobs._jobs.clear()
        self.dispatch.jobs.register("slow", lambda local, habits: True, self.slow)
        self.loop = self.dispatch._spawn(self.dispatch._run())

    async def _wait(self, seconds):
        self._gate = asyncio.get_running_loop().create_future()
        self._waiting.set()
        await self._gate

    async def tick(self):
        """One tick, then everything it started, except the slow job while it is held."""
        await self._waiting.wait()
        self._waiting.clear()
        self._gate.set_result(None)
        await self._waiting.wait()
        await self.slow.entered.wait()
        await self.settle()

    async def settle(self):
        """Wait until nothing the dispatcher started is running, except its loop and the slow job while it is held."""
        async with asyncio.timeout(20):  # reached only when something waits behind the slow job: a failure, not a hang
            while pending := [
                task for task in self.dispatch._tasks
                if task is not self.loop and (task is not self.slow.task or self.slow.release.is_set())
            ]:
                await asyncio.gather(*pending, return_exceptions=True)
                await asyncio.sleep(0)  # one turn for the done-callbacks that take the finished tasks out of `_tasks`

    async def finish_slow_job(self):
        self.slow.release.set()
        await self.settle()


@pytest.mark.asyncio
async def test_a_blocked_daily_job_does_not_hold_up_the_minute_ticks(make_app, monkeypatch):
    app = make_app()
    dispatch, steps = app.dispatch, Counter()

    def counts(name):
        async def step(*args, **kwargs):
            steps[name] += 1
        return step

    for name, owner, method in (
        ("presence", dispatch, "_poll_chats"), ("scheduled", app.scheduled, "tick"),
        ("sharing", app.active_context, "tick"), ("follow-ups", dispatch.follow_ups, "tick"),
        ("news to pass on", dispatch.pass_on, "tick"), ("openers", dispatch.openers, "maybe"),
        ("assistant", app.assistant, "tick"),
    ):
        monkeypatch.setattr(owner, method, counts(name))
    scheduler = Scheduler(app, monkeypatch)
    slow = scheduler.slow
    for _ in range(6):
        await scheduler.tick()
        dispatch.now.advance(minutes=1)
    assert steps == dict.fromkeys(
        ("presence", "scheduled", "sharing", "follow-ups", "news to pass on", "openers", "assistant"), 6,
    )
    assert (slow.runs, slow.finished) == (1, 0)

    await scheduler.finish_slow_job()
    await scheduler.tick()
    assert (slow.runs, slow.finished) == (1, 1) and steps["follow-ups"] == 7  # done for the day: not run again


@pytest.mark.asyncio
async def test_one_daily_pass_is_in_flight_whatever_the_clock_does(make_app, monkeypatch):
    app = make_app()
    scheduler, clock, after = Scheduler(app, monkeypatch), app.dispatch.now, []
    slow = scheduler.slow

    async def second():
        after.append(clock().date().isoformat())

    app.dispatch.jobs.register("second", lambda local, habits: True, second)
    first_day = clock().date().isoformat()
    await scheduler.tick()
    for wait in ({"minutes": 1}, {"minutes": 20}, {"hours": 13}):  # past the wait before a retry, and past midnight
        clock.advance(**wait)
        await scheduler.tick()
        assert slow.runs == 1 and after == []  # never beside itself, and the next job keeps its turn
    assert await app.store.kv_get("job:slow:attempts") == f"{first_day}/1/2026-01-01T12:00:00+00:00"

    await scheduler.finish_slow_job()
    next_day = clock().date().isoformat()
    assert next_day != first_day and after == [next_day]
    assert await app.store.kv_get("job:slow:last") == first_day  # the day it was started for, not the day it ended
    await scheduler.tick()
    await scheduler.tick()
    assert slow.runs == 2 and after == [next_day]  # the new day's run is not lost, and nothing runs twice in a day
    assert await app.store.kv_get("job:slow:last") == next_day


@pytest.mark.asyncio
async def test_a_job_whose_window_closed_behind_a_slow_one_waits_for_its_next_window(make_app, monkeypatch):
    app = make_app()
    scheduler, clock, ran = Scheduler(app, monkeypatch), app.dispatch.now, []
    clock.at = clock.at.replace(hour=5)

    async def quiet_hours_only():
        ran.append(clock())

    app.dispatch.jobs.register("quiet", lambda local, habits: 4 <= local.hour < 6, quiet_hours_only)
    await scheduler.tick()
    clock.advance(hours=2)
    await scheduler.finish_slow_job()
    assert scheduler.slow.finished == 1 and ran == []  # judged by the time its turn came, not when the pass began
    assert await app.store.kv_get("job:quiet:attempts") is None

    clock.advance(hours=22)
    await scheduler.tick()
    assert ran == [clock()]


@pytest.mark.asyncio
async def test_own_work_starts_only_once_the_daily_jobs_are_done(make_app, monkeypatch):
    """The nightly self-test needs the quiet that a task of Dom's own would end, and both are for when he sleeps."""
    app = make_app()
    own = []

    async def own_work():
        own.append(scheduler.slow.finished)

    monkeypatch.setattr(app.self_work, "tick", own_work)
    scheduler = Scheduler(app, monkeypatch)
    for _ in range(3):
        await scheduler.tick()
    assert own == []
    await scheduler.finish_slow_job()
    assert own == [1]  # once, for the pass that was in flight: the ticks it outlasted left nothing queued
    await scheduler.tick()
    assert own == [1, 1]


@pytest.mark.asyncio
async def test_a_failing_daily_job_is_reported_and_the_rest_of_the_pass_goes_on(make_app, monkeypatch, caplog):
    app = make_app()
    ran = []

    async def fail():
        raise RuntimeError("example failure")

    async def second():
        ran.append("second")

    async def own_work():
        ran.append("own work")
        raise RuntimeError("own work failure")

    monkeypatch.setattr(app.self_work, "tick", own_work)
    scheduler = Scheduler(app, monkeypatch)
    app.dispatch.jobs.register("fail", lambda local, habits: True, fail)
    app.dispatch.jobs.register("second", lambda local, habits: True, second)
    await scheduler.tick()
    await scheduler.finish_slow_job()
    assert ran == ["second", "own work"]
    reported = {record.getMessage(): str(record.exc_info[1]) for record in caplog.records if record.exc_info}
    assert reported == {
        "daily job fail failed": "example failure", "could not check self-directed work": "own work failure",
    }


@pytest.mark.asyncio
async def test_closing_cancels_the_daily_pass_and_leaves_its_job_for_the_next_start(make_app, monkeypatch):
    from dom.jobs import RETRY_AFTER, DailyJobs

    app = make_app()
    clock, ran = app.dispatch.now, []

    async def note(name):
        ran.append(name)

    monkeypatch.setattr(app.self_work, "tick", lambda: note("own work"))
    scheduler = Scheduler(app, monkeypatch)
    app.dispatch.jobs.register("second", lambda local, habits: True, lambda: note("second"))
    await scheduler.tick()
    await app.dispatch.close()
    assert scheduler.slow.task.cancelled() and app.dispatch._tasks == set()
    assert scheduler.slow.finished == 0 and ran == []  # and nothing after it was started on the way out
    assert await app.store.kv_get("job:slow:last") is None

    restarted = DailyJobs(app, clock)
    restarted.register("slow", lambda local, habits: True, lambda: note("slow"))
    await restarted.tick()
    assert ran == []  # its attempt was counted, so the wait before the next one holds over a restart
    clock.at += RETRY_AFTER
    await restarted.tick()
    assert ran == ["slow"]


@pytest.mark.asyncio
async def test_own_work_is_not_started_by_a_pass_that_ends_while_dom_closes(make_app, monkeypatch):
    app = make_app()
    own = []

    async def own_work():
        own.append("own work")

    async def closing_slowly():  # `close` waits here before it cancels anything, and the pass ends meanwhile
        scheduler.slow.release.set()
        await asyncio.wait([scheduler.slow.task])

    monkeypatch.setattr(app.self_work, "tick", own_work)
    scheduler = Scheduler(app, monkeypatch)
    await scheduler.tick()
    monkeypatch.setattr(app.active_context, "close", closing_slowly)
    await app.dispatch.close()
    assert scheduler.slow.finished == 1 and not scheduler.slow.task.cancelled() and own == []
