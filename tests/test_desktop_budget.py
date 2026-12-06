"""The step budget of the owner's desktop tasks: the first time a task runs out it extends itself, the second time it
pauses and asks the owner to keep going or wrap up; each extension adds the starting budget, up to three times it (and
150 steps) in all; no answer wraps up."""

import asyncio
import re
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramNetworkError
from aiogram.types import CallbackQuery, User

from dom.desktop.worker import BUDGET_CAP, Run
from dom.telegram.handlers import handle_callback
from test_desktop_worker import call, task_row, wait_task, worker_for
from tghelpers import FRIEND, OWNER, ref, tg

STEP = call("read_page")
STEPS = [call("read_page", part=part) for part in range(1, 9)]  # different calls, so the loop guard stays out of it
INVALID = {"content": "invalid"}  # what the step-count report's model call gets: the report falls back to plain text


async def ask_card(app, count=1):
    """The `count`th keep-going card sent to the owner, once it is out."""
    async with asyncio.timeout(2):
        while len(cards := [c for c in app.bot.of("send", OWNER) if "Keep going" in str(c[3].get("reply_markup"))]) < count:
            await asyncio.sleep(0.001)
    return cards[count - 1]


def tap(app, data, user=OWNER):
    return handle_callback(app, CallbackQuery(
        id="callback", chat_instance="instance", data=data,
        from_user=User(id=user, is_bot=False, first_name="Owner"), message=tg(OWNER, user),
    ))


def press(app, card, index, user=OWNER):
    return tap(app, card[3]["reply_markup"].inline_keyboard[0][index].callback_data, user)


def token_of(card):
    return card[3]["reply_markup"].inline_keyboard[0][0].callback_data.rsplit(":", 1)[1]


def toasts(app):
    return [c[2] for c in app.bot.calls if c[0] == "answer"]


async def test_keep_going_extends_the_budget_and_is_recorded_on_the_task(make_app):
    app = make_app()
    worker = await worker_for(app, *STEPS[:5], call("finish", result="All found"), INVALID, max_steps=2)
    task_id = await worker.enqueue(OWNER, "Research it")
    card = await ask_card(app)
    assert f"#{ref(app, 'd', task_id)}" in card[2] and "out of steps" in card[2]
    assert "It used 4 steps, extended itself once" in card[2]  # the first extension needed no card
    keep, wrap = card[3]["reply_markup"].inline_keyboard[0]
    token = token_of(card)
    assert re.fullmatch(r"[0-9a-f]{16}", token)  # a random single-use token, not the task's step count
    assert (keep.text, keep.callback_data) == ("Keep going (+2 steps)", f"desktop:more:{ref(app, 'd', task_id)}:{token}")
    assert (wrap.text, wrap.callback_data) == ("Wrap up now", f"desktop:wrap:{ref(app, 'd', task_id)}:{token}")
    assert (await task_row(app, task_id))["status"] == "running"  # paused before the wrap-up, not failed

    await press(app, card, 0, user=FRIEND)  # only the owner answers
    assert worker._budget_ask is not None
    assert not await worker.extend(OWNER, task_id, "0" * 16, True)  # a token that is not this card's does nothing
    assert not await worker.extend(OWNER, task_id + 1, token, True)  # nor this card's token for another task
    await press(app, card, 0)
    await wait_task(worker)
    row = await task_row(app, task_id)
    assert (row["status"], row["outcome"], row["result"]) == ("done", "done", "All found")
    assert (row["steps_budget"], row["extra_steps"], row["auto_extra_steps"], row["steps"]) == (2, 4, 2, 6)
    assert "extended itself once without asking (+2 steps)" in app.bot.of("send", OWNER)[-1][2]
    window = str(await app.store.get_recent_chat_window(str(OWNER), 20))
    assert "ran out of steps at 2 steps and extended itself once (+2 steps)" in window
    assert not await worker.extend(OWNER, task_id, token, True)  # answered once only
    settled = app.bot.of("markup")
    assert any("Kept going (+2 steps)" in str(c) for c in settled)


async def test_wrap_up_now_reports_what_the_task_found(make_app):
    app = make_app()
    finish = call("finish", result="Found two of three")
    worker = await worker_for(app, *STEPS[:4], finish, INVALID, max_steps=2)
    task_id = await worker.enqueue(OWNER, "Research it")
    await press(app, await ask_card(app), 1)
    await wait_task(worker)
    row = await task_row(app, task_id)
    assert (row["status"], row["outcome"]) == ("done", "partial") and "out of steps" in row["error"]
    assert row["result"] == "Found two of three"  # the wrap-up's account
    assert (row["steps_budget"], row["extra_steps"]) == (2, 2)
    request = app.client.requests[4]
    assert [s["function"]["name"] for s in request[1]] == ["finish"]  # the wrap-up call offers only finish


async def test_no_answer_within_the_handoff_window_wraps_up(make_app):
    app = make_app()
    worker = await worker_for(app, *STEPS[:4], call("finish", result="Partial"), INVALID, max_steps=2, handoff_seconds=0.05)
    task_id = await worker.enqueue(OWNER, "Research it")
    await wait_task(worker)
    row = await task_row(app, task_id)
    assert (row["outcome"], row["result"], row["extra_steps"]) == ("partial", "Partial", 2)
    assert any("No answer: wrapped up" in str(c) for c in app.bot.of("markup"))
    assert not await worker.extend(OWNER, task_id, "0" * 16, True)


async def test_extensions_stop_at_three_times_the_starting_budget(make_app):
    app = make_app()
    worker = await worker_for(app, *STEPS[:6], call("finish", result="Out of room"), INVALID, max_steps=2)
    task_id = await worker.enqueue(OWNER, "Research it")
    await press(app, await ask_card(app), 0)
    await wait_task(worker)  # at 6 steps (3 x 2) it wraps up without asking again
    row = await task_row(app, task_id)
    assert BUDGET_CAP == 3
    assert (row["outcome"], row["steps"], row["steps_budget"], row["extra_steps"]) == ("partial", 6, 2, 4)
    assert row["result"] == "Out of room"
    assert len([c for c in app.bot.of("send", OWNER) if "Keep going" in str(c[3].get("reply_markup"))]) == 1


@pytest.mark.parametrize(("base", "extended"), [(60, [60, 30]), (100, [50]), (50, [50, 50])])
async def test_no_task_goes_past_150_steps(make_app, base, extended):
    app = make_app()
    app.dispatch.desktop_budget_ask = AsyncMock(return_value=False)
    worker = await worker_for(app)
    task_id = await app.store.enqueue_desktop_task(OWNER, "Example", worker.container)
    run = Run(task_id, OWNER, "", "", "", frozenset(), base, 0.0, step=None, tool=None)
    assert await worker._ask_more(run, base, "steps") == extended[0]  # by itself
    run.extensions, run.max_steps = 1, base + extended[0]
    assert await worker._ask_more(run, run.max_steps, "steps") == 0  # no card went out: wrap up
    if len(extended) > 1:
        assert app.dispatch.desktop_budget_ask.await_args.args[3] == extended[1]
    else:
        app.dispatch.desktop_budget_ask.assert_not_awaited()


async def test_the_budget_comes_from_the_dashboard_setting(make_app):
    app = make_app()
    app.config = app.config.model_copy(update={"desktop": app.config.desktop.model_copy(update={"max_steps": 12})})
    worker = await worker_for(app, call("finish", result="Done"), INVALID)
    assert worker.max_steps == 12
    task_id = await worker.enqueue(OWNER, "Quick one")
    await wait_task(worker)
    assert (await task_row(app, task_id))["steps_budget"] == 12


async def test_desk_shows_the_budget_and_extension(make_app, browser):
    app = make_app()
    worker = await worker_for(app, *STEPS[:4], call("finish", result="Done"), INVALID, max_steps=2)
    task_id = await worker.enqueue(OWNER, "Research it")
    card = await ask_card(app)
    async with browser(app) as client:
        desk = (await client.get("/api/work/desk")).json()
        assert desk["task"]["id"] == ref(app, "d", task_id) and (desk["task"]["steps_budget"], desk["task"]["extra_steps"]) == (2, 2)
        await press(app, card, 0)
        await wait_task(worker)
        desk = (await client.get("/api/work/desk")).json()
    entry = next(item for item in desk["history"] if item["id"] == ref(app, "d", task_id))
    assert (entry["steps_budget"], entry["extra_steps"], entry["auto_extra_steps"], entry["status"]) == (2, 4, 2, "done")


async def test_a_stale_or_replayed_tap_never_answers_a_later_pause(make_app):
    app = make_app()
    one = [*STEPS[:4], call("finish", result="Done"), INVALID]
    worker = await worker_for(app, *one, *one, max_steps=2)
    first_task = await worker.enqueue(OWNER, "Research it")
    first = await ask_card(app, 1)
    await press(app, first, 0)
    await wait_task(worker)
    task_id = await worker.enqueue(OWNER, "Research it again")
    second = await ask_card(app, 2)
    assert token_of(second) != token_of(first)
    await press(app, first, 0)  # the first card's Keep going again: replayed, or a delayed duplicate
    await press(app, first, 1)  # and its Wrap up now
    await tap(app, f"desktop:more:{ref(app, 'd', task_id)}:{token_of(first)}")
    assert toasts(app)[-3:] == ["already handled"] * 3
    assert worker._budget_ask is not None and not worker._budget_ask[3].done()  # the second pause is still open
    await press(app, second, 1)
    await wait_task(worker)
    assert (await task_row(app, first_task))["extra_steps"] == 4
    row = await task_row(app, task_id)
    assert (row["outcome"], row["extra_steps"]) == ("partial", 2)  # its own extension, then its card's wrap-up


async def test_a_card_that_cannot_be_sent_wraps_up_with_the_partial_work(make_app):
    app = make_app()
    send = app.bot.send_message

    async def flaky(chat_id, text, **kw):
        if "Keep going" in str(kw.get("reply_markup")):
            raise TelegramNetworkError(method=None, message="Telegram is unreachable")
        return await send(chat_id, text, **kw)

    app.bot.send_message = flaky
    worker = await worker_for(app, *STEPS[:4], call("finish", result="Partial findings"), INVALID, max_steps=2,
                              handoff_seconds=60)
    task_id = await worker.enqueue(OWNER, "Research it")
    await wait_task(worker)  # well within the handoff window: no card means nobody to wait for
    row = await task_row(app, task_id)
    assert (row["outcome"], row["result"], row["extra_steps"]) == ("partial", "Partial findings", 2)
    assert worker._budget_ask is None


async def test_cancelling_a_paused_task_does_not_wait_on_the_card_edit(make_app):
    app = make_app()
    release = asyncio.Event()
    edits = []

    async def slow_edit(**kw):
        edits.append(kw)
        await release.wait()  # a slow request or a flood wait

    app.bot.edit_message_reply_markup = slow_edit
    worker = await worker_for(app, *STEPS[:4], call("finish", result="Partial"), INVALID, max_steps=2)
    task_id = await worker.enqueue(OWNER, "Research it")
    await ask_card(app)
    async with asyncio.timeout(1):
        assert await worker.cancel(OWNER, task_id)
        while not edits:
            await asyncio.sleep(0.001)
    assert not worker.control.locked()  # new work and other answers are not held up behind the edit
    assert (await task_row(app, task_id))["status"] == "cancelled"
    release.set()
    await worker.close()
    assert not worker._chores
