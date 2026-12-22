"""Only the owner's own words this turn (or a tap on a Cancel button) may cancel a task: never a status lookup, an id
the model supplies, or anything it read. Fictional tasks, real dispatch, task rows and callbacks."""

import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest
from aiogram.types import CallbackQuery, User

from dom.desktop.cancel_intent import OTHER, Said, Task, _current, read
from dom.desktop.reports import BUDGET_CARD, HANDOFF_CARD
from dom.store.store import UnreadText
from dom.telegram.handlers import handle_callback, handle_message
from dom.tools import DESKTOP_TASK_CONTROL, TurnCtx
from test_desktop_worker import call, task_row, wait_status, worker_for
from test_turn_effects import owner_message, sent_texts
from test_usage import online
from tghelpers import BOT_USER, FRIEND, GROUP, OWNER, drain_dispatch, ref, tg

BRIEF = "Check the parcel page for Lilac Books"
NOTHING = "Nothing has been cancelled."
PARCEL, LIBRARY, MOSS, FERRY = ("d" + "a" * 15, "d" + "b" * 15, "s" + "c" * 15, "d" + "e" * 15)
parcel = Task(PARCEL, BRIEF, "waiting_owner")
library = Task(LIBRARY, "Compare library opening hours", "queued")
moss = Task(MOSS, "Read about moss gardens", "planned", ours=False)
ferry = Task(FERRY, "Look up ferry times", "running", ours=False)  # a friend's chat asked for it


def said(*bubbles):
    return {"content": json.dumps({"bubbles": [{"text": text} for text in bubbles]})}


def status():
    return call("desktop_task_control", action="status")


def cancel(task_ref):
    return call("desktop_task_control", action="cancel", id=task_ref)


async def waiting(app, brief=BRIEF):
    """A real task paused at its log-in card: its worker, row and card's message id."""
    await online(app, OWNER)
    worker = await worker_for(app, call("handoff", reason="Sign in to Lilac Books"), said("report"), handoff_seconds=60)
    task = await worker.enqueue(OWNER, brief)
    row = await wait_status(app, task, "waiting_owner")
    async with asyncio.timeout(10):
        while not (card := await app.store.kv_get(f"desktop-handoff-card:{task}")):
            await asyncio.sleep(0.001)
    return worker, row, int(card)


async def deliver(app, *messages, replies=()):
    app.client.replies = iter(replies)
    app.client.requests.clear()
    for message in messages:
        await handle_message(app, message)
    await drain_dispatch(app.dispatch)


async def say(app, text, *replies, number=1, reply_to=None):
    message = owner_message(app, number, text)
    if reply_to is not None:
        message = message.model_copy(update={"reply_to_message": tg(
            OWNER, BOT_USER.id, "a card", msg_id=reply_to).model_copy(update={"from_user": BOT_USER})})
    await deliver(app, message, replies=replies)
    return sent_texts(app)[-1]


def tool_results(app):
    """What the tools told the model, in order, over the turn's last model call."""
    return [m["content"] for m in app.client.requests[-1][0] if m["role"] == "tool"]


def cards(app):
    return [item for item in app.bot.of("send", OWNER) if item[2].startswith(NOTHING)]


async def tap(app, data, chat_id=OWNER, user=OWNER):
    await handle_callback(app, CallbackQuery(
        id="callback", chat_instance="instance", data=data, from_user=User(id=user, is_bot=False, first_name="Owner"),
        message=tg(chat_id, user),
    ))


# ---- the incident -------------------------------------------------------------------------------


@pytest.mark.parametrize("text", ["huh", "huh?", "what", "is it still waiting?", "don't cancel it"])
async def test_status_then_cancel_without_an_owner_request_leaves_the_task_waiting(make_app, text):
    app = make_app()
    worker, before, _ = await waiting(app)
    try:
        line = await say(app, text, status(), cancel(before["public_id"]), said("It's waiting for you to log in."))
        assert await task_row(app, before["id"]) == before
        assert line == "It's waiting for you to log in." and not cards(app)
        looked, refused = tool_results(app)
        assert before["public_id"] in looked and refused.startswith("error: Not cancelled.")
    finally:
        await worker.close()


@pytest.mark.parametrize("claim", ["Cancelled it.", "done, I've stopped it"])
async def test_a_refused_cancel_is_never_reported_as_done(make_app, claim):
    app = make_app()
    worker, before, _ = await waiting(app)
    try:
        line = await say(app, "huh", status(), cancel(before["public_id"]), said(claim), said(claim))
        assert "still on the list" in line and BRIEF in line
        assert await task_row(app, before["id"]) == before
    finally:
        await worker.close()


async def test_an_explicit_request_cancels_after_the_same_lookup(make_app):
    app = make_app()
    worker, before, _ = await waiting(app)
    try:
        await say(app, "cancel the parcel task", status(), cancel(before["public_id"]), said("Cancelled it."), said("report"))
        assert (await task_row(app, before["id"]))["status"] == "cancelled"
        assert "Cancelled it." in sent_texts(app) and not cards(app)
    finally:
        await worker.close()


# ---- the way out when the words are not plain -----------------------------------------------------


async def test_unclear_words_get_one_card_whose_button_cancels(make_app):
    app = make_app()
    worker, before, _ = await waiting(app)
    ask = cancel(before["public_id"])
    try:
        await say(app, "should I cancel it?", status(), ask, cancel(before["public_id"].upper()), said("Your call."))
        assert await task_row(app, before["id"]) == before
        card, = cards(app)
        assert BRIEF in card[2]
        button, close = [row[0] for row in card[3]["reply_markup"].inline_keyboard]
        assert button.callback_data == f"desktop:cancel:{before['public_id']}" and close.callback_data == "card:close"
        assert "card with a Cancel button" in tool_results(app)[-1]
        await tap(app, button.callback_data, GROUP)
        await tap(app, button.callback_data, OWNER, FRIEND)
        assert await task_row(app, before["id"]) == before
        app.client.replies = iter([said("report")])
        await tap(app, button.callback_data)
        assert (await task_row(app, before["id"]))["status"] == "cancelled"
    finally:
        await worker.close()


async def test_no_card_when_it_cannot_be_sent_still_names_the_way_out(make_app, monkeypatch):
    from dom.telegram import owner

    async def fails(*args, **kwargs):
        raise OSError("offline")

    monkeypatch.setattr(owner, "offer_task_cancel", fails)
    app = make_app()
    worker, before, _ = await waiting(app)
    try:
        await say(app, "cancel it", cancel(before["public_id"]), said("Not cancelled."))
        assert "/tasks" in tool_results(app)[-1] and "card" not in tool_results(app)[-1]
        assert await task_row(app, before["id"]) == before
    finally:
        await worker.close()


async def test_cancel_it_is_plain_only_as_a_reply_to_that_tasks_card(make_app):
    app = make_app()
    worker, before, card = await waiting(app)
    ask = cancel(before["public_id"])
    try:
        await say(app, "cancel it", ask, said("Which?"), reply_to=card - 1)
        assert await task_row(app, before["id"]) == before and len(cards(app)) == 1
        await say(app, "huh", ask, said("Still waiting."), reply_to=card, number=2)
        assert await task_row(app, before["id"]) == before
        await say(app, "cancel it", ask, said("Cancelled it."), said("report"), reply_to=card, number=3)
        assert (await task_row(app, before["id"]))["status"] == "cancelled"
    finally:
        await worker.close()


# ---- whose words, and when ------------------------------------------------------------------------


async def test_forwarded_words_are_not_the_owners(make_app):
    from aiogram.types import MessageOriginHiddenUser

    app = make_app()
    worker, before, _ = await waiting(app)
    forwarded = owner_message(app, 1, "cancel the parcel task").model_copy(update={
        "forward_origin": MessageOriginHiddenUser(date=app.dispatch.now(), sender_user_name="Robin", type="hidden_user")})
    try:
        await deliver(app, forwarded, owner_message(app, 2, "huh"),
                      replies=[status(), cancel(before["public_id"]), said("Robin wants it gone?")])
        assert await task_row(app, before["id"]) == before and not cards(app)
        assert "Nothing the owner wrote" in tool_results(app)[-1]
    finally:
        await worker.close()


async def test_an_answered_request_does_not_reach_a_later_message_or_task(make_app):
    app = make_app()
    worker, before, _ = await waiting(app)
    try:
        await say(app, "cancel the parcel task", said("Which one?"))  # answered, with nothing cancelled
        await say(app, "huh", status(), cancel(before["public_id"]), said("Still waiting."), number=2)
        assert await task_row(app, before["id"]) == before
    finally:
        await worker.close()


async def test_a_request_never_covers_a_task_started_after_it(make_app):
    app = make_app()
    worker, before, _ = await waiting(app)
    early = owner_message(app, 1, "cancel the task").model_copy(update={"date": app.dispatch.now() - timedelta(hours=2)})
    try:
        await deliver(app, early, replies=[cancel(before["public_id"]), said("That one is newer.")])
        assert await task_row(app, before["id"]) == before and len(cards(app)) == 1
    finally:
        await worker.close()


@pytest.mark.parametrize(("change", "gone"), [("wait, keep it going", False), ("hello?", True)])
async def test_a_message_sent_while_composing_counts(make_app, change, gone):
    app = make_app()
    worker, before, _ = await waiting(app)

    async def writes_again():  # recorded, but the turn under way is not restarted for it
        await app.store.record_new_message((await app.store.get_recent_chat_window(OWNER))[-1].model_copy(
            update={"id": None, "msg_id": 2, "text": change}))
        return cancel(before["public_id"])

    try:
        await say(app, "cancel the parcel task", writes_again, said("Okay."), said("Okay."), said("report"))
        assert ((await task_row(app, before["id"]))["status"] == "cancelled") is gone
    finally:
        await worker.close()


async def test_a_refusal_is_read_again_when_the_request_restarts_the_turn(make_app):
    app = make_app()
    worker, before, _ = await waiting(app)
    ask, thinking = cancel(before["public_id"]), asyncio.Event()

    async def thinks():
        thinking.set()
        await asyncio.Event().wait()

    app.client.replies = iter([ask, thinks, ask, said("Cancelled it."), said("report")])
    try:
        await handle_message(app, owner_message(app, 1, "huh"))
        await asyncio.wait_for(thinking.wait(), 10)
        assert await task_row(app, before["id"]) == before
        await handle_message(app, owner_message(app, 2, "cancel the parcel task"))
        await drain_dispatch(app.dispatch)
        assert (await task_row(app, before["id"]))["status"] == "cancelled"
        assert "Cancelled it." in sent_texts(app)
    finally:
        await worker.close()


# ---- several tasks, friends' tasks and Dom's own work ----------------------------------------------


async def several(app):
    """A waiting task, a queued one, one a friend asked for and one Dom planned: the waiting row and all their refs."""
    worker, before, _ = await waiting(app)
    other = await app.store.enqueue_desktop_task(OWNER, "Compare library opening hours", "library")
    guest = await app.store.enqueue_desktop_task(OWNER, "Look up ferry times", "guest", guest=(FRIEND, "Robin", "Robin"))
    now = datetime.now(timezone.utc)
    own, = await app.store.add_self_tasks([
        {"goal": "Read about moss gardens", "why": "curious", "tools": [], "sites": [], "minutes": 5, "steps": 5},
    ], now, now + timedelta(hours=8))
    refs = {"parcel": before["public_id"], "library": ref(app, "d", other), "ferry": ref(app, "d", guest),
            "moss": own["public_id"]}
    return worker, refs


async def states(app):
    rows = [*await app.store.desktop_tasks(OWNER), *await app.store.self_tasks()]
    return {row["public_id"]: row["status"] for row in rows}


@pytest.mark.parametrize(("text", "asked", "cancelled"), [
    ("cancel the task", "parcel", None),
    ("cancel the desktop task", "ferry", None),
    ("cancel all of them", "library", None),
    ("cancel the library task", "parcel", None),  # the model's id is not the one he named
    ("cancel the library task", "moss", None),
    ("cancel the library task", "library", "library"),
    ("cancel the ferry task", "ferry", "ferry"),
    ("cancel your own task", "moss", "moss"),
])
async def test_among_several_tasks_only_the_named_one_goes(make_app, text, asked, cancelled):
    app = make_app()
    worker, refs = await several(app)
    before = await states(app)
    # Only the parcel task has a worker here, so the others are cancelled in their rows alone.
    app.desktop_worker.cancel = lambda chat, task, *, expected_ref, wait_report: app.store.update_desktop_task(
        task, chat, ("queued", "running", "waiting_owner"), "cancelled", expected_ref=expected_ref)
    try:
        await say(app, text, status(), cancel(refs[asked]), said("Okay."), said("Okay."))
        changed = {key for key, value in (await states(app)).items() if before[key] != value}
        assert changed == ({refs[cancelled]} if cancelled else set())
        if text in ("cancel the task", "cancel the desktop task", "cancel all of them"):
            card, = cards(app)
            data = {row[0].callback_data for row in card[3]["reply_markup"].inline_keyboard}
            assert data == {f"{'own' if key == 'moss' else 'desktop'}:cancel:{value}" for key, value in refs.items()} | {
                "card:close"}
    finally:
        await worker.close()


@pytest.mark.parametrize("reply_to, queries", [(None, 0), (888, 1)])
async def test_only_replies_read_task_cards_and_read_them_together(make_app, reply_to, queries):
    app = make_app()
    keys = [await app.store.enqueue_desktop_task(OWNER, f"Compare parcel {i}", f"box{i}") for i in range(7)]
    await app.store.kv_set(f"{HANDOFF_CARD}{keys[0]}", "888")
    tasks = await app.dispatch._active_tasks(OWNER)
    target = next(task["id"] for task in tasks if "parcel 0" in task["title"])

    async def latest():
        return [UnreadText("cancel it" if reply_to else "stop", True, reply_to=reply_to)]

    ctx = TurnCtx("owner_dm", OWNER, OWNER, home=app.home, store=app.store, owner_id=OWNER,
                  active_desktop_tasks=tuple(tasks), owner_words_now=latest)
    sql = []
    app.store._conn.set_trace_callback(sql.append)
    try:
        intent, _ = await _current(ctx)
    finally:
        app.store._conn.set_trace_callback(None)
    assert len([s for s in sql if HANDOFF_CARD in s or BUDGET_CARD in s]) == queries
    if reply_to:
        assert intent.kind == "asked" and intent.ref == target
        # Stale or corrupt card values cannot silently select another task.
        await app.store.kv_set(f"{BUDGET_CARD}{keys[1]}", "888")
        assert (await _current(ctx))[0].kind == "unclear"
        await app.store.kv_set(f"{BUDGET_CARD}{keys[1]}", "²")
        assert (await _current(ctx))[0].ref == target


async def test_card_batch_does_not_hide_a_change_of_mind(make_app, monkeypatch):
    app = make_app()
    key = await app.store.enqueue_desktop_task(OWNER, BRIEF)
    await app.store.kv_set(f"{HANDOFF_CARD}{key}", "880")
    words = [UnreadText("cancel it", True, reply_to=880)]
    batch = app.store.kv_get_many

    async def change_during_read(keys):
        words.append(UnreadText("Actually don't cancel it", True))
        return await batch(keys)

    async def latest():
        return words.copy()

    monkeypatch.setattr(app.store, "kv_get_many", change_during_read)
    ctx = TurnCtx("owner_dm", OWNER, OWNER, home=app.home, store=app.store, owner_id=OWNER,
                  active_desktop_tasks=tuple(await app.dispatch._active_tasks(OWNER)), owner_words_now=latest)
    assert (await _current(ctx))[0].kind != "asked"


async def test_get_many_is_exact_across_sqlite_batches(make_app):
    store = make_app().store
    pairs = {f"{BUDGET_CARD}{i}": str(i) for i in range(1002)}
    await store.kv_set_many({**pairs, f"{BUDGET_CARD}other": "888"})
    assert await store.kv_get_many(iter([*pairs, *pairs, "absent"])) == pairs
    assert await store.kv_get_many([]) == {}


async def test_no_other_chat_or_turn_kind_can_cancel(make_app):
    app = make_app()
    worker, before, _ = await waiting(app)
    row = {"id": before["public_id"], "title": BRIEF, "status": "waiting_owner"}
    args = {"action": "cancel", "id": before["public_id"]}

    async def nothing_unread():
        return []

    base = dict(home=app.home, store=app.store, owner_id=OWNER, app=app, desktop=app.desktop_worker,
                active_desktop_tasks=(row,), owner_texts=("cancel the task",))
    try:
        for ctx in (
            TurnCtx("group", GROUP, OWNER, **base), TurnCtx("friend_dm", FRIEND, FRIEND, **base),
            TurnCtx("owner_dm", OWNER, FRIEND, **base),
            TurnCtx("owner_dm", OWNER, OWNER, **{**base, "owner_texts": None}),  # an opener or a plugin page
            TurnCtx("owner_dm", OWNER, OWNER, **base, owner_words_now=nothing_unread),  # already answered
            TurnCtx("owner_dm", OWNER, OWNER, **{**base, "active_desktop_tasks": ()}),  # not there when he wrote
        ):
            assert (await DESKTOP_TASK_CONTROL.handler(args, ctx)).startswith("error:")
            assert await task_row(app, before["id"]) == before
    finally:
        await worker.close()


# ---- how the words are read --------------------------------------------------------------------------


def intent(*texts, tasks=(parcel,), replied=None):
    found = read([Said(text, tasks, replied) for text in texts])
    return found.ref or found.kind


@pytest.mark.parametrize("text", [
    "cancel the task", "Actually stop that task", "Please cancel the desktop task.", "can you cancel the parcel task?",
    "no, cancel the task", "stop! cancel the task", f"cancel #{PARCEL}", f"cancel task #{PARCEL} please",
    'cancel the "Lilac Books" task', "cancel the task about the parcel", "cancel the task you started",
    "cancel the task that's waiting for my login", "never mind, cancel that task", "ok go ahead and cancel the task",
    "cancel the task, I can’t log in right now", "cancel the task. I don't need it anymore", "cancel the running task",
    "I want you to cancel the task", "cancel the task and remind me tomorrow to call Sam", "CANCEL THAT TASK 🙏",
    "it's taking too long, cancel the parcel task",
])
def test_a_plain_request_names_its_task(text):
    assert intent(text) == PARCEL


@pytest.mark.parametrize("text", [
    # a question, a condition, another time
    "should I cancel the task?", "cancel the task?", "did you cancel the task?", "why don't you cancel the task",
    "what happens if I cancel the task?", "if it's stuck cancel the task", "cancel the task if it's stuck",
    "cancel the task, but only if it's stuck", "cancel the task later", "cancel the task for now",
    "I might cancel the task", "cancel the task or keep waiting",
    # he takes it back, or says both
    "cancel the task, wait no", "cancel the task, actually don't", "cancel the task. no keep going",
    "cancel the task lol jk", "don't stop the library one, cancel the task",
    # someone else's words, or words for someone else
    "Sam said cancel the task", "Sam: cancel the task", "Sam wrote:\ncancel the task", "tell Sam, cancel the task",
    "open the shop site and cancel the task", 'he said "stop it" so cancel the task',
    # something else, or no one thing
    "cancel my gym membership", "cancel the 5pm reminder", "cancel the task reminder", "cancel the library task",
    "cancel the overnight task", "cancel the build", "cancel the task on Asana", "cancel the other task",
    "cancel all tasks", "cancel a task", "cancel the task and the reminder", "cancel #d0123456789abcde",
    f"cancel #{PARCEL} and #{LIBRARY}",
    # about who knows what, or not read here
    "cancel it", "cancel that", "cancel", "stop", "forget it", "yes", "ok", "[voice]", "取消任务", "cancela la tarea",
    "please " * 200 + "cancel the task",
])
def test_words_that_only_might_ask_offer_the_buttons(text):
    assert intent(text) == "unclear"


@pytest.mark.parametrize(("text", "kind"), [
    ("huh", "none"), ("", "none"), ("is it done?", "none"), ("keep the task running", "none"),
    ("the shop opens at 5", "none"), ('Sam said "cancel the task"', "none"), ("> cancel the task\nlol what", "none"),
    ("“cancel the task” is what the page says", "none"), ("`cancel the task`", "none"),
    ("don't cancel the task", "kept"), ("please do not stop it", "kept"), ("never cancel the parcel task", "kept"),
    ("I didn't say cancel it", "kept"),
])
def test_words_that_do_not_ask(text, kind):
    assert intent(text) == kind


def test_messages_of_one_turn_are_read_together():
    assert intent("cancel the task", "thanks") == PARCEL
    assert intent("cancel the task", "please cancel the parcel task") == PARCEL
    for later in ("wait", "no", "just kidding", "don't", "keep it going", f"cancel #{LIBRARY}", "stop"):
        assert intent("cancel the task", later) == "unclear", later
    assert intent("don't cancel the task", "cancel the task") == "unclear"


@pytest.mark.parametrize(("text", "tasks", "found"), [
    ("cancel the task", (parcel, library), "unclear"),
    ("cancel the parcel task", (parcel, library), PARCEL),
    ("cancel the queued task", (parcel, library), LIBRARY),
    (f"cancel #{LIBRARY}", (parcel, library), LIBRARY),
    ("cancel the parcel task and the library one", (parcel, library), "unclear"),
    ("cancel the task", (parcel, moss), "unclear"),
    ("cancel the desktop task", (parcel, moss), PARCEL),
    ("cancel the overnight task", (parcel, moss), MOSS),
    ("cancel the task", (moss,), "unclear"),  # his words never fall on what Dom planned himself
    ("cancel the moss task", (parcel, moss), MOSS),
    ("cancel the task", (ferry,), "unclear"),  # nor on a friend's request
    ("cancel the ferry task", (ferry,), FERRY),
    ("cancel the task", (), "unclear"),
])
def test_the_name_has_to_fit_exactly_one_task(text, tasks, found):
    assert intent(text, tasks=tasks) == found


def test_a_reply_is_about_the_card_it_answers():
    both = (parcel, library)
    for text in ("cancel it", "cancel this", "cancel", "stop", "cancel the task", "cancel the parcel task"):
        assert intent(text, tasks=both, replied=PARCEL) == PARCEL, text
    assert intent("cancel the library task", tasks=both, replied=PARCEL) == "unclear"
    assert intent("cancel the task", replied=OTHER) == "unclear"  # perhaps an older task's report
    assert intent("cancel the parcel task", replied=OTHER) == PARCEL
    assert intent("yes", replied=PARCEL) == "unclear" and intent("huh", replied=PARCEL) == "none"
    assert intent("don't cancel it", replied=PARCEL) == "kept"


def actions_offered(app):
    return [schema["function"]["parameters"]["properties"]["action"]["enum"]
            for _, tools, *_ in app.client.requests for schema in tools or ()
            if schema["function"]["name"] == "desktop_task_control"]


@pytest.mark.parametrize("text", ["huh", "How is my task going?", "Don't cancel the task.", "Did you cancel the task?"])
async def test_status_and_conversation_offer_no_cancel(make_app, text):
    app = make_app()
    worker, before, _ = await waiting(app)
    try:
        await say(app, text, status(), said("It's waiting for you to log in."))
        offered = actions_offered(app)
        assert offered and all(actions == ["status"] for actions in offered)
        assert await task_row(app, before["id"]) == before
    finally:
        await worker.close()


@pytest.mark.parametrize("replying", [False, True])
async def test_the_model_can_cancel_without_picking_an_id(make_app, replying):
    app = make_app()
    worker, before, card = await waiting(app)
    try:
        await say(app, "cancel it" if replying else "cancel the parcel task",
                  call("desktop_task_control", action="cancel"), said("Cancelled it."), said("report"),
                  reply_to=card if replying else None)
        assert (await task_row(app, before["id"]))["status"] == "cancelled"
        offers = actions_offered(app)
        assert offers[0] == ["status", "cancel"] and offers[1] == ["status"]
    finally:
        await worker.close()
