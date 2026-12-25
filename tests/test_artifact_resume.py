"""A draft saved by a turn that was cut off before its reply is confirmed on the retry, from the save's own record.

The owner replies to the v1 card, v2 is saved, and the turn stops at a named model request or store write. Each stop is
an explicit event, never a sleep. The model of the retry is uncooperative: it asks for another card, or edits again. So
what the owner is told can't rest on it. All data is fictional."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from dom import artifacts, tracer, turn_log
from dom.artifact_tool import ARTIFACT_TOOL, SELECTED_EDIT
from dom.dispatch import TurnAttempt
from dom.escalation import RetryTask
from dom.telegram import handlers
from dom.turn_effects import ASK_AGAIN, CUT_OFF_LEAD
from test_agent import call, reply, said, tool_result
from test_artifact_journey import CREATE, capability, request_turn
from test_turn_effects import Jev, Model, restart, sent_texts, tick, use
from test_usage import online
from tghelpers import BOT_USER, FRIEND, OWNER, drain_dispatch, tg

ORIGINAL = "# Saturday\n\nMuseum\n\n# Sunday\n\nBeach"
REVISED = ORIGINAL.replace("Beach", "Gallery")
ASK = "Change Sunday to something indoors. Keep Saturday."
SAVED = "saved v2 in Library → Artifacts."
SELECT_AGAIN = "Could you select the latest version?"
TOKYO = "Tokyo is 9 hours ahead."
READ = reply(tool_calls=[call("artifact", {"action": "read"}, "read")])
MAKE = reply(tool_calls=[call("artifact", CREATE)])


def revise(body=REVISED):
    return reply(tool_calls=[call("revise_artifact", {"body": body}, "edit")])


def stale() -> Model:
    return Model(*[reply(said(SELECT_AGAIN)) for _ in range(4)])


def judge(choice="only") -> Jev:
    return Jev(more={"choice": choice, "confidence": 0.9})


def note(request) -> str:
    return next(m["content"] for m in reversed(request["messages"]) if m["role"] == "user")


def message(app, msg_id, text, reply_to=None):
    parent = None if reply_to is None else tg(OWNER, app.bot_id, msg_id=reply_to, text="Rain walk").model_copy(
        update={"from_user": BOT_USER})
    return tg(OWNER, OWNER, msg_id=msg_id, text=text, reply_to=parent).model_copy(update={"date": app.dispatch.now()})


async def ready(make_app):
    app = make_app()
    handler = await capability(app)
    await online(app, OWNER)
    return app, handler


async def draft_with_card(make_app):
    app, handler = await ready(make_app)
    draft = json.loads(await handler({**CREATE, "body": ORIGINAL}, await request_turn(app, 12)))
    await app.store.mark_chat_read(OWNER, 12)
    return app, draft["id"], await artifacts.card_message(app.store, OWNER, draft["id"], 1)


async def stuck(app, card, model=None, text=ASK) -> None:
    """The owner's message 500 runs until the request for the final answer, after its draft was saved."""
    model = model or Model(READ, revise(), hold_at=3)
    use(app, model)
    await handlers.handle_message(app, message(app, 500, text, card))
    await asyncio.wait_for(model.reached.wait(), timeout=5)  # a hang guard only


async def cut_off(app, card, model=None, text=ASK) -> None:
    await stuck(app, card, model, text)
    await app.dispatch.close()


def replies(app) -> list[str]:
    return [text for text in sent_texts(app) if not text.startswith("Rain walk")]


def cards(app) -> list[str]:
    return [text for text in sent_texts(app) if text.startswith("Rain walk")]


async def versions(app, key) -> list[str]:
    current = (await artifacts.get(app.store, OWNER, key))["current_version"]
    return [(await artifacts.get(app.store, OWNER, key, n))["body"] for n in range(1, current + 1)]


# ---- the reported failure -------------------------------------------------------------------------------------------


@pytest.mark.parametrize("judged", [True, False])
async def test_a_restart_confirms_the_saved_revision_without_asking_the_model(make_app, judged):
    app, key, card = await draft_with_card(make_app)
    await cut_off(app, card)
    assert await versions(app, key) == [ORIGINAL, REVISED] and replies(app) == []

    after = stale()
    restart(app, after, judge() if judged else None, minutes=1)
    await tick(app)

    assert replies(app) == [SAVED if judged else f"{SAVED}\n{ASK_AGAIN}"]
    assert after.requests == []
    assert await versions(app, key) == [ORIGINAL, REVISED] and len(cards(app)) == 2  # one for each version
    assert await app.store.get_unread(OWNER) == (0, None)

    restart(app, after, minutes=2)
    await tick(app)
    assert len(replies(app)) == 1


async def test_a_new_reply_to_the_old_card_still_asks_for_the_latest_version(make_app):
    """The control: a fresh message is not a resume, whatever an earlier message on that card saved."""
    app, key, card = await draft_with_card(make_app)
    use(app, Model(READ, revise(), reply(said("Sunday is indoors now."))))
    await handlers.handle_message(app, message(app, 500, ASK, card))
    await drain_dispatch(app.dispatch)
    later = stale()
    use(app, later)
    await handlers.handle_message(app, message(app, 600, "Now move Saturday to noon.", card))
    await drain_dispatch(app.dispatch)

    assert replies(app) == ["Sunday is indoors now.", SELECT_AGAIN]
    assert SELECTED_EDIT in note(later.requests[0]) and "cut off" not in note(later.requests[0])
    assert await versions(app, key) == [ORIGINAL, REVISED]


async def test_the_rest_of_the_message_is_answered_and_a_second_edit_saves_nothing(make_app):
    app, key, card = await draft_with_card(make_app)
    await cut_off(app, card, text=ASK + " And how far ahead is Tokyo?")
    after = Model(READ, reply(tool_calls=[call("artifact", {"action": "revise", "base_version": 1, "body": "Other"}, "x")]),
                  reply(said(TOKYO)))
    restart(app, after, judge("more"), minutes=1)
    await tick(app)

    assert replies(app) == [SAVED, TOKYO]
    assert SELECTED_EDIT not in note(after.requests[0]) and "Message 500: saved its change as v2" in note(after.requests[0])
    result = json.loads(tool_result(after.requests[2]))
    assert (result["version"], result["card_confirmed"]) == (2, True) and "saved nothing new" in result["note"]
    assert "revise_artifact" not in {t["function"]["name"] for r in after.requests for t in r["tools"]}
    assert await versions(app, key) == [ORIGINAL, REVISED]


# ---- the card -------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("stop", ["telegram", "claim"])
async def test_a_card_without_a_receipt_is_never_said_to_be_sent_or_sent_again(make_app, monkeypatch, stop):
    """Telegram's answer was lost, or the process stopped after the save and before the card was tried."""
    app, key, card = await draft_with_card(make_app)
    send, tried = app.bot.send_message, []
    stopped = asyncio.Event()

    async def times_out(chat_id, text, **kwargs):
        if text.startswith("Rain walk"):
            tried.append(text)
            raise TimeoutError
        return await send(chat_id, text, **kwargs)

    async def stops(*args):
        stopped.set()
        await asyncio.Future()

    if stop == "telegram":
        monkeypatch.setattr(app.bot, "send_message", times_out)  # kept for the retry: it must not try again
        await cut_off(app, card)
    else:
        with monkeypatch.context() as patch:
            patch.setattr(artifacts, "claim_card", stops)
            use(app, Model(READ, revise()))
            await handlers.handle_message(app, message(app, 500, ASK, card))
            await asyncio.wait_for(stopped.wait(), timeout=5)
            await app.dispatch.close()
    after = stale()
    restart(app, after, judge(), minutes=1)
    await tick(app)

    assert replies(app) == [f"{SAVED} i couldn't confirm the Telegram card."] and after.requests == []
    assert len(tried) == (stop == "telegram") and len(cards(app)) == 1
    assert await artifacts.card_message(app.store, OWNER, key, 2) is None
    assert await versions(app, key) == [ORIGINAL, REVISED]


# ---- what happened since --------------------------------------------------------------------------------------------


async def test_a_later_dashboard_edit_is_named_as_the_latest(make_app):
    app, key, card = await draft_with_card(make_app)
    await cut_off(app, card)
    await artifacts.revise(app.store, OWNER, key, 2, "# Monday", "web-later", "owner")
    restart(app, stale(), judge(), minutes=1)
    await tick(app)

    assert replies(app) == [f"{SAVED} the latest is v3."]
    assert await versions(app, key) == [ORIGINAL, REVISED, "# Monday"]


async def test_a_message_edited_after_its_save_is_not_told_as_done(make_app):
    app, key, card = await draft_with_card(make_app)
    await cut_off(app, card)
    await app.store.record_message_edit(OWNER, 500, "Change Sunday to a picnic.", False)
    restart(app, stale(), judge(), minutes=1)
    await tick(app)

    assert replies(app) == [f"{SAVED} you edited that message around then, so send anything still missing as a new one."]
    assert await versions(app, key) == [ORIGINAL, REVISED]


@pytest.mark.parametrize("in_process", [True, False])
async def test_a_draft_deleted_after_the_cut_off_is_not_made_again(make_app, in_process):
    app, _ = await ready(make_app)
    await stuck(app, None, Model(MAKE, hold_at=2), text="Make a private artifact for a rainy walk")
    [draft] = await artifacts.listing(app.store, OWNER)
    await artifacts.delete(app.store, OWNER, draft["id"], 1)
    after = Model(MAKE, reply(said("Saved the private draft.")))
    if in_process:  # a newer message, which could save under an ID of its own, repeats the call
        use(app, after)
        await handlers.handle_message(app, message(app, 600, "And how far ahead is Tokyo?"))
        await drain_dispatch(app.dispatch)
        assert tool_result(after.requests[1]).startswith("error: this message's draft was saved and has been deleted since")
    else:
        await app.dispatch.close()
        restart(app, after, minutes=1)
        await tick(app)
        assert after.requests == []

    assert replies(app)[0].startswith("the draft i saved for you has been deleted since.")
    assert "Saved the private draft." not in replies(app)
    assert await artifacts.listing(app.store, OWNER) == []


# ---- other messages, threads and people -----------------------------------------------------------------------------


@pytest.mark.parametrize("in_process", [True, False])
async def test_a_newer_message_is_answered_beside_the_confirmation(make_app, in_process):
    """The newer message could save under its own ID: repeating the finished edit must not."""
    app, key, card = await draft_with_card(make_app)
    await stuck(app, card)
    after = Model(READ, revise(), reply(said(TOKYO)))
    if in_process:
        use(app, after)
    else:
        await app.dispatch.close()
        restart(app, after, minutes=1)
    await handlers.handle_message(app, message(app, 600, "Also, how far ahead is Tokyo?"))
    await drain_dispatch(app.dispatch)

    assert replies(app) == [SAVED, TOKYO]
    assert "Message 500:" in note(after.requests[0]) and "Message 600:" not in note(after.requests[0])
    assert json.loads(tool_result(after.requests[2]))["version"] == 2
    assert await versions(app, key) == [ORIGINAL, REVISED] and len(cards(app)) == 2


async def test_a_newer_message_can_still_make_its_own_change(make_app):
    app, key, card = await draft_with_card(make_app)
    await cut_off(app, card)
    third = REVISED.replace("Museum", "Museum at noon")
    restart(app, Model(READ, revise(third), reply(said("Updated the artifact. Saturday starts at noon."))), minutes=1)
    await handlers.handle_message(app, message(app, 600, "In my draft move Saturday to noon as well."))
    await drain_dispatch(app.dispatch)

    assert await versions(app, key) == [ORIGINAL, REVISED, third]
    assert replies(app) == [SAVED, "Updated the artifact. Saturday starts at noon."]


@pytest.mark.parametrize("in_process", [True, False])
async def test_an_earlier_save_never_backs_a_claim_about_a_newer_refused_change(make_app, in_process):
    app, key, card = await draft_with_card(make_app)
    await stuck(app, card)
    refused = reply(tool_calls=[call("artifact", {"action": "revise", "base_version": 1, "body": "Noon"}, "x")])
    after = Model(READ, refused, *[reply(said("Updated the artifact.")) for _ in range(2)])
    if in_process:
        use(app, after)
    else:
        await app.dispatch.close()
        restart(app, after, minutes=1)
    await handlers.handle_message(app, message(app, 600, "Now move Saturday to noon.", card))
    await drain_dispatch(app.dispatch)

    assert tool_result(after.requests[2]).startswith("error:") and SELECTED_EDIT in note(after.requests[0])
    assert replies(app) == [SAVED, "i couldn't confirm a save. check Library → Artifacts."]
    assert await versions(app, key) == [ORIGINAL, REVISED]


async def test_another_thread_is_answered_without_the_save(make_app):
    app, key, card = await draft_with_card(make_app)
    await cut_off(app, card)
    await request_turn(app, 600, thread=75, text="How far ahead is Tokyo?")
    after = Model(reply(said(TOKYO)))
    restart(app, after, judge(), minutes=1)
    await tick(app)

    assert sorted(replies(app)) == sorted([SAVED, TOKYO])
    [side] = after.requests
    assert "Message 500" not in note(side)


async def test_only_the_owners_own_message_in_its_own_thread_finds_a_save(make_app):
    from dom import artifact_receipts

    app, key, card = await draft_with_card(make_app)
    await cut_off(app, card)
    row = await app.store.get_message(OWNER, 500)
    [item] = await artifact_receipts.find(app.store, OWNER, [row], {})
    assert (item.id, item.version, item.card, item.action) == (key, 2, "confirmed", "revise")
    for change in ({"sender_user_id": FRIEND}, {"authored": False}, {"is_deleted": True}, {"chat_id": str(FRIEND)},
                   {"thread_id": 75}, {"id": row.id + 1}, {"role": "assistant"}):
        assert await artifact_receipts.find(app.store, OWNER, [row.model_copy(update=change)], {}) == []
    assert await artifact_receipts.find(app.store, FRIEND, [row], {}) == []


# ---- other ways a turn is retried -----------------------------------------------------------------------------------


async def test_no_usable_answer_after_an_edit_confirms_the_save(make_app):
    class BrokenReply(Model):
        async def __call__(self, request):
            if "tools" not in json.loads(request.content):
                return reply("")  # even the last, tool-free attempt fails
            return await super().__call__(request)

    app, key, card = await draft_with_card(make_app)
    use(app, BrokenReply(READ, revise(), *[reply("") for _ in range(4)]))
    await handlers.handle_message(app, message(app, 500, ASK, card))
    await drain_dispatch(app.dispatch)
    assert replies(app) == [f"{SAVED}\n{ASK_AGAIN}"]
    assert await versions(app, key) == [ORIGINAL, REVISED] and len(cards(app)) == 2


async def test_giving_up_on_a_followup_still_reports_the_interrupted_save(make_app):
    app, key, card = await draft_with_card(make_app)
    await cut_off(app, card)
    after = Model(*[httpx.Response(400, json={"error": "bad request"}) for _ in range(3)])
    restart(app, after, minutes=1)
    await handlers.handle_message(app, message(app, 600, "Also, how far ahead is Tokyo?"))
    await drain_dispatch(app.dispatch)
    for _ in range(2):
        app.dispatch.now.advance(minutes=1)
        await tick(app)
    assert len(replies(app)) == 1 and SAVED in replies(app)[0]
    assert await versions(app, key) == [ORIGINAL, REVISED] and len(cards(app)) == 2


async def test_a_model_failure_after_the_save_is_confirmed_on_the_next_try(make_app):
    app, key, card = await draft_with_card(make_app)
    use(app, Model(READ, revise(), httpx.Response(400, json={"error": "bad request"})))
    await handlers.handle_message(app, message(app, 500, ASK, card))
    await drain_dispatch(app.dispatch)
    assert replies(app) == [] and (await app.store.get_unread(OWNER))[0] == 1
    use(app, stale())
    app.dispatch.now.advance(minutes=1)
    await tick(app)

    assert replies(app) == [f"{SAVED}\n{ASK_AGAIN}"] and await versions(app, key) == [ORIGINAL, REVISED]


async def test_a_tapped_retry_confirms_the_save_of_a_read_message_once(make_app):
    app, key, card = await draft_with_card(make_app)
    await cut_off(app, card)
    await app.store.mark_chat_read(OWNER, 500)
    after = Model()
    restart(app, after, judge(), minutes=1)
    await online(app, OWNER)
    row = await app.store.get_message(OWNER, 500)
    for _ in range(2):
        after.responses = [reply(said(TOKYO))]
        await app.dispatch.retry_escalation(RetryTask(app.client, OWNER, 500, row.id, {}, 0, None))
        await drain_dispatch(app.dispatch)

    assert replies(app) == [SAVED, TOKYO, TOKYO] and await versions(app, key) == [ORIGINAL, REVISED]


async def test_a_reminder_cut_off_in_the_same_turn_is_told_with_the_save(make_app):
    app, key, card = await draft_with_card(make_app)
    remind = {"action": "create", "text": "Book the gallery", "when": "2026-01-01T13:30"}
    await cut_off(app, card, Model(READ, revise(), reply(tool_calls=[call("remind", remind, "r")]), hold_at=4),
                  text=ASK + " Remind me to book the gallery at 1:30pm.")
    after = stale()
    restart(app, after, minutes=1)
    await tick(app)

    [told] = replies(app)
    assert told.startswith(CUT_OFF_LEAD) and "Book the gallery" in told and SAVED in told
    assert after.requests == [] and await versions(app, key) == [ORIGINAL, REVISED]


# ---- cost and privacy -----------------------------------------------------------------------------------------------


async def test_ordinary_turns_never_look_for_a_save(make_app, monkeypatch):
    from dom import artifact_receipts

    app, _ = await ready(make_app)
    looked, find = [], artifact_receipts.find

    async def counted(store, owner, rows, saves):
        looked.append([row.msg_id for row in rows])
        return await find(store, owner, rows, saves)

    monkeypatch.setattr(artifact_receipts, "find", counted)
    app.dispatch.now.advance(minutes=5)
    use(app, Model(reply(said("hello")), MAKE, reply(said("Saved the private draft."))))
    for msg_id, text in ((400, "hi"), (401, "Make a private artifact")):
        await handlers.handle_message(app, message(app, msg_id, text))
        await drain_dispatch(app.dispatch)
    assert replies(app) == ["hello", "Saved the private draft."] and looked == []


async def test_a_refused_repeat_leaves_no_draft_in_the_prompt_or_trace(make_app):
    from dom import artifact_receipts

    app, key, card = await draft_with_card(make_app)
    await cut_off(app, card)
    row = await app.store.get_message(OWNER, 500)
    ctx = await request_turn(app, 501, reply=card)
    trace = turn_log.TurnTrace()
    attempt = TurnAttempt(asyncio.current_task(), 500, trace, app.dispatch.now())
    token = turn_log._current.set(trace)
    try:
        attempt.resume_drafts(await artifact_receipts.find(app.store, OWNER, [row], {}))
        result = await attempt.run_tool(call("artifact", {"action": "revise", "base_version": 1, "body": "Gallery"}),
                                        {"artifact": ARTIFACT_TOOL}, ctx)
    finally:
        turn_log._current.reset(token)
    assert json.loads(result)["version"] == 2
    assert [e for e in trace.events if e["type"] == "tool"]
    kept = json.dumps([trace.events, tracer.encode(trace, tracer.Secrets()), artifact_receipts.note(attempt.saved_drafts)], default=str)
    assert "Gallery" not in kept and "Beach" not in kept


async def test_a_repeated_change_is_recognised_by_what_it_makes(make_app):
    """A passage that only adds text still matches the new version, so applying it again would add it twice."""
    from dom import artifact_receipts

    app, key, card = await draft_with_card(make_app)
    longer = ORIGINAL.replace("Beach", "Beach, then ice cream")
    await cut_off(app, card, Model(READ, revise(longer), hold_at=3))
    found = await artifact_receipts.find(app.store, OWNER, [await app.store.get_message(OWNER, 500)], {})

    async def seen(**args):
        return await artifact_receipts.repeated(app.store, OWNER, found, 600, "revise", args)

    passage = {"old_text": "Beach", "new_text": "Beach, then ice cream"}
    for same in ({"body": longer}, {"id": key, "base_version": 2, "body": longer}, passage):
        assert json.loads(await seen(**same))["version"] == 2
    for other in ({"body": ORIGINAL}, {"id": "a" * 32, "body": longer}, {**passage, "new_text": "Beach, then cake"},
                  {"old_text": 1, "new_text": None}, {}):
        assert await seen(**other) is None
    await artifacts.revise(app.store, OWNER, key, 2, "# Monday", "web-later", "owner")
    assert await seen(body=longer) is None  # a return to the earlier text is a change of its own


async def test_refused_pinned_revision_cannot_claim_a_draft_update(make_app):
    app, key, card = await draft_with_card(make_app)
    bad = reply(tool_calls=[call("revise_artifact", {"text": REVISED}, "bad")])
    use(app, Model(READ, bad, reply(said("Updated the draft. Sunday is indoors now."))))
    await handlers.handle_message(app, message(app, 500, ASK, card))
    await drain_dispatch(app.dispatch)
    assert await versions(app, key) == [ORIGINAL]
    assert len(cards(app)) == 1
    assert len(replies(app)) == 1 and "couldn't confirm" in replies(app)[0]
