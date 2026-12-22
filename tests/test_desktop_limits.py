"""How a desktop task ends when it is not simply done: time running out, the loop guard, the finish outcome, the budget
note on every result and the shortening of old results."""

import asyncio
import itertools
from datetime import datetime, timezone

from dom.anthropic_api import CONTENT_KEY
from dom.config import DesktopConfig, GuestDesktopConfig
from dom.desktop import worker as worker_module
from dom.desktop.worker import ENDED_SHORT, KEEP_RESULTS, NOT_RUN, TRIM_BATCH, DesktopWorker
from test_desktop_worker import Sandbox, call, task_row, wait_task, worker_for
from tghelpers import OWNER, ref

INVALID = {"content": "invalid"}  # what the report's model call gets: the report falls back to plain text


def together(*calls):
    """One reply holding several tool calls."""
    return {"role": "assistant", "tool_calls": [{**item["tool_calls"][0], "id": f"call-{n}"} for n, item in enumerate(calls)]}


def results(request):
    """The tool results a model request carried, in order."""
    return [message["content"] for message in request[0] if message["role"] == "tool"]


async def run(app, worker, brief="Example"):
    task_id = await worker.enqueue(OWNER, brief)
    await wait_task(worker)
    return task_id, await task_row(app, task_id)


def last_notice(app):
    return app.bot.of("send", OWNER)[-1][2]


async def events(app):
    return str(await app.store.get_recent_chat_window(str(OWNER), 40))


def test_the_default_budgets():
    config = DesktopConfig()
    assert (config.max_steps, config.max_minutes, config.guest.max_minutes) == (50, 20, 10)
    assert GuestDesktopConfig().max_steps is None


async def test_the_working_time_comes_from_the_setting(make_app):
    app = make_app()
    app.config = app.config.model_copy(update={"desktop": app.config.desktop.model_copy(update={"max_minutes": 45})})
    assert DesktopWorker(app, Sandbox()).work_seconds == 45 * 60


# ---- time ------------------------------------------------------------------------------------------------------------


class Stuck(Sandbox):
    async def markdown(self):
        await asyncio.Future()


async def test_when_time_runs_out_the_task_wraps_up_and_reports_how_far_it_got(make_app, monkeypatch):
    monkeypatch.setattr(worker_module, "RESERVE_SHARE", 0.5)
    app = make_app()
    worker = await worker_for(
        app, together(call("read_page", part=1), call("read_page", part=2)), call("read_page", part=3),
        call("finish", result="Half of it is done."), INVALID, work_seconds=1.0, handoff_seconds=0.01,
    )
    app.sandbox.__class__ = Stuck
    task_id, row = await run(app, worker)
    assert (row["status"], row["outcome"], row["error"]) == ("done", "partial", ENDED_SHORT["time"])
    assert row["result"] == "Half of it is done."
    assert row["auto_extra_steps"] == 50  # the first time it ran out, it extended itself
    first, second = results(app.client.requests[1])
    assert "the working time ran out while this was running" in first
    assert second == NOT_RUN  # every call of the reply is still answered
    wrap_up = app.client.requests[2]
    assert wrap_up[2] is True
    assert [schema["function"]["name"] for schema in wrap_up[1]] == ["finish"]
    assert "working time of this task is about to run out" in wrap_up[0][-1]["content"]
    [card] = [c for c in app.bot.of("send", OWNER) if "Keep going" in str(c[3].get("reply_markup"))]
    assert "is out of time" in card[2]
    assert last_notice(app).startswith("Partly done: Example\nHalf of it is done.")
    assert "extended itself once without asking" in last_notice(app)
    assert f"Desktop task #{ref(app, 'd', task_id)} ended partly done" in await events(app)


# ---- the loop guard ----------------------------------------------------------------------------------------------------


class Same(Sandbox):
    async def markdown(self):
        return {"markdown": "Nothing new."}


async def test_the_same_call_with_the_same_result_is_warned_at_three_and_stopped_at_six(make_app):
    app = make_app()
    worker = await worker_for(app, *[call("read_page")] * 6, call("finish", result="I kept reading."), INVALID)
    app.sandbox.__class__ = Same
    task_id, row = await run(app, worker)
    # The wrap-up claimed "done"; a task stopped for repeating itself is blocked.
    assert (row["status"], row["outcome"], row["error"], row["steps"]) == ("done", "blocked", ENDED_SHORT["loop"], 6)
    wrap_up = app.client.requests[6]
    warned = ["same call with the same result" in text for text in results(wrap_up)]
    assert warned == [False, False, True, True, True, True]
    assert "3 times in a row" in results(wrap_up)[2]
    assert [schema["function"]["name"] for schema in wrap_up[1]] == ["finish"]
    assert not any("Keep going" in str(c) for c in app.bot.calls) and row["auto_extra_steps"] == 0
    assert last_notice(app).startswith("Blocked: Example")
    assert f"Desktop task #{ref(app, 'd', task_id)} ended blocked" in await events(app)


async def test_a_loop_with_no_report_fails_as_blocked(make_app):
    app = make_app()
    worker = await worker_for(app, *[call("read_page")] * 6, INVALID, INVALID)
    app.sandbox.__class__ = Same
    _, row = await run(app, worker)
    assert (row["status"], row["outcome"]) == ("failed", "blocked") and "repeating" in row["error"]
    assert last_notice(app).startswith("Blocked: Example")


async def test_a_call_whose_result_changes_is_not_a_loop(make_app):
    pages = itertools.count()

    class Feed(Sandbox):
        async def markdown(self):
            return {"markdown": f"Item {next(pages)}"}

    app = make_app()
    worker = await worker_for(app, *[call("read_page")] * 8, call("finish", result="Read the feed."), INVALID)
    app.sandbox.__class__ = Feed
    _, row = await run(app, worker)
    assert (row["status"], row["outcome"], row["steps"]) == ("done", "done", 9)
    assert not any("times in a row" in text for text in results(app.client.requests[8]))


async def test_scrolling_counts_as_a_repeat_only_while_the_screen_stays_the_same(make_app):
    frames = itertools.count()

    class Moving(Sandbox):
        async def scroll(self, direction):
            return {"success": True}

        async def screenshot(self):
            return f"frame {next(frames)}".encode()

    class Still(Moving):
        async def screenshot(self):
            return b"the bottom of the page"

    for sandbox, outcome, steps in ((Moving, "done", 9), (Still, "blocked", 6)):
        app = make_app()
        replies = [call("scroll", direction="down")] * (8 if sandbox is Moving else 6)
        worker = await worker_for(app, *replies, call("finish", result="Scrolled."), INVALID)
        app.sandbox.__class__ = sandbox
        _, row = await run(app, worker)
        assert (row["outcome"], row["steps"]) == (outcome, steps)


class Waiting(Same):
    async def bash(self, command):
        return {"stdout": "still waiting"}


async def test_an_explicit_wait_is_not_a_repeat(make_app):
    app = make_app()
    nap = call("run_shell", command="sleep 30; ls /tmp/done")
    worker = await worker_for(app, *[nap] * 8, call("finish", result="It arrived."), INVALID)
    app.sandbox.__class__ = Waiting
    _, row = await run(app, worker)
    assert (row["status"], row["outcome"], row["steps"]) == ("done", "done", 9)
    assert not any("times in a row" in text for text in results(app.client.requests[8]))
    # The same call without a sleep is a loop.
    app = make_app()
    worker = await worker_for(app, *[call("run_shell", command="ls /tmp/done")] * 6, call("finish", result="x"), INVALID)
    app.sandbox.__class__ = Waiting
    _, row = await run(app, worker)
    assert (row["outcome"], row["steps"]) == ("blocked", 6)


# ---- the cost cap ------------------------------------------------------------------------------------------------------


async def test_the_cost_cap_keeps_back_enough_for_the_wrap_up(make_app):
    app = make_app()
    app.config = app.config.model_copy(update={"daily_spend_cap_usd": 0})  # only the task's own cap is in play

    async def spending():
        await app.store.record_usage(datetime.now(timezone.utc).isoformat(), "desktop", "m", "example.org", OWNER, 0, 0, 0.46, 0)
        return call("read_page")

    worker = await worker_for(app, spending, call("finish", result="Found half of it."), INVALID)  # the cap is $0.50
    _, row = await run(app, worker)
    assert (row["status"], row["outcome"], row["error"], row["steps"]) == ("done", "partial", ENDED_SHORT["cost"], 1)
    assert row["result"] == "Found half of it."
    assert [schema["function"]["name"] for schema in app.client.requests[1][1]] == ["finish"]  # the wrap-up call
    assert last_notice(app).startswith("Partly done: Example\nFound half of it.")


async def test_a_task_past_its_whole_cost_cap_still_fails_without_a_report(make_app):
    app = make_app()
    app.config = app.config.model_copy(update={"daily_spend_cap_usd": 0})

    async def spending():
        await app.store.record_usage(datetime.now(timezone.utc).isoformat(), "desktop", "m", "example.org", OWNER, 0, 0, 0.6, 0)
        return call("read_page")

    worker = await worker_for(app, spending, call("finish", result="Never asked."), INVALID)
    _, row = await run(app, worker)
    assert row["status"] == "failed" and "cost cap" in row["error"] and len(app.client.requests) == 1


# ---- the finish outcome ------------------------------------------------------------------------------------------------


async def test_finish_without_an_outcome_is_sent_back(make_app):
    bare = call("finish", result="Done")
    bare["tool_calls"][0]["function"]["arguments"] = '{"result": "Done"}'
    app = make_app()
    worker = await worker_for(app, bare, call("finish", result="Done"), INVALID)
    _, row = await run(app, worker)
    assert (row["status"], row["outcome"], row["steps"]) == ("done", "done", 2)
    assert "finish needs outcome: done, partial or blocked" in results(app.client.requests[1])[0]


async def test_a_partial_finish_is_never_called_done(make_app):
    app = make_app()
    skill = call("propose_skill", name="read-it", description="Reads it", body="Open the page and read it.")
    voice = {"content": '{"bubbles":[{"text":"got half of it"}]}'}
    worker = await worker_for(app, skill, call("finish", result="Only half.", outcome="partial"), voice)
    task_id, row = await run(app, worker)
    public = ref(app, "d", task_id)
    assert (row["status"], row["outcome"]) == ("done", "partial")
    sent = [message[2] for message in app.bot.of("send", OWNER)]
    assert sent[-2:] == ["got half of it", f"Task #{public}: partly done."]  # said by code, whatever Dom wrote
    assert "never call it done or finished" in str(app.client.requests[2][0])
    history = await events(app)
    assert f"Desktop task #{public} ended partly done" in history and f"Desktop task #{public} finished" not in history
    assert await app.proposals.pending() == []  # a skill is learnt only from work that was done
    from dom.desktop.receipts import describe_task

    assert describe_task(row, app.config)["status"] == "partial"


# ---- what the model is told, and what it keeps -------------------------------------------------------------------------


async def test_every_turn_says_what_is_left(make_app):
    app = make_app()
    worker = await worker_for(app, {"content": "Thinking"}, call("read_page"), call("finish", result="Done"), INVALID,
                              max_steps=12)
    await run(app, worker)
    assert app.client.requests[1][0][-1]["content"].endswith("[step 1 of 12, 17 min left]")
    assert results(app.client.requests[2])[0].endswith("[step 2 of 12, 17 min left]")


async def test_old_tool_results_are_shortened_in_one_batch(make_app):
    pages = itertools.count()

    class Long(Sandbox):
        async def markdown(self):
            return {"markdown": f"Page {next(pages)} " + "word " * 600}

    def thinking(item):
        return {**item, CONTENT_KEY: {"model": "m", "blocks": []}}

    top = KEEP_RESULTS + TRIM_BATCH
    app = make_app()
    worker = await worker_for(app, *[thinking(call("read_page"))] * (top + 3), call("finish", result="Read them."), INVALID)
    app.sandbox.__class__ = Long
    await run(app, worker)
    whole = lambda request: [len(text) > 2000 for text in results(request)]  # noqa: E731
    assert whole(app.client.requests[top]) == [True] * top  # nothing is rewritten until a whole batch is waiting
    old = top + 1 - KEEP_RESULTS
    assert whole(app.client.requests[top + 1]) == [False] * old + [True] * KEEP_RESULTS
    final = app.client.requests[top + 3]
    assert whole(final) == [False] * old + [True] * (KEEP_RESULTS + 2)  # and then not again for a whole batch
    short = results(final)[0]
    assert "Page 0 " in short and "(older result, shortened)" in short and len(short) < 800
    assert short.startswith("<untrusted_tool_result>") and "</untrusted_tool_result>" in short
    # Only the results are shortened: every reply of the model goes back with its stored thinking.
    assert all(CONTENT_KEY in message for message in final[0] if message["role"] == "assistant")
    assert whole(app.client.requests[top]) == [True] * top  # a request already sent is left as it was
