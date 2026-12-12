"""A message Dom drafts while answering the owner in his DM goes out by itself after an undo window, unless the owner
cancels it or a check does not clear it. Every other origin, and every failed check, keeps the approval card."""

import asyncio
import json
from datetime import timedelta

import httpx
import pytest

from dom.agent import execute_tool_call
from dom.jev import JevClient
from dom.proposals import settled_outcome
from dom.store.store import CARD_AFTER_UNDO_SOURCE, UNDO_SENT_SOURCE
from dom.telegram.handlers import handle_callback, handle_message
from dom.tools import TurnCtx, enabled_tools
from dom.usage import UsageRecorder
from dom.review import SERVER
from test_cross_chat import approve_chat, process_ready
from test_owner_controls import buttons, callback
from test_owner_events import events
from test_web_auth import POST_HEADERS
from tghelpers import FRIEND, GROUP, OWNER, tg

DELAY = 30


@pytest.fixture
def client():
    clients = []

    def make(handler):
        clients.append(httpx.AsyncClient(transport=httpx.MockTransport(handler)))
        return clients[-1]

    yield make


def use_jev(app, client, score):
    def respond(request):
        return httpx.Response(200, json={"answers": {"leak": {"type": "score", "score": score}}, "usage": {"input_tokens": 7, "cost": 0.0001}})

    app.dispatch.jev = JevClient(client(respond), "fake", "guard", usage=UsageRecorder(app.store, app.dispatch.now))


async def ready(make_app, client, score=0.1, chat=GROUP, title="Book club"):
    app = make_app()
    await approve_chat(app, chat, title)
    use_jev(app, client, score)
    return app


async def draft(app, *, chat=GROUP, text="lunch is at 2", reply_turn=True, scope="owner_dm", **args):
    """Dom's `message_chat` call, as the model makes it in a turn that answers the owner (`reply_turn`) or not."""
    offered = {tool.name: tool for tool in await enabled_tools(app, scope)}
    ctx = TurnCtx(scope, OWNER, OWNER, app.home, app.store, OWNER, app=app, reply_turn=reply_turn)
    call = {"function": {"name": "message_chat", "arguments": json.dumps({"chat": chat, "text": text, "reason": "He asked", **args})}}
    return await execute_tool_call(call, offered, ctx)


def previews(app):
    return [call for call in app.bot.of("send", OWNER) if call[3].get("reply_markup") is not None]


async def tap(app, data, message_id=None):
    await handle_callback(app, callback(app, OWNER, data))
    return [call[2] for call in app.bot.of("answer")][-1]


async def only_item(app):
    [item] = await app.store.cross_chat_items()
    return item


async def test_a_draft_in_a_reply_turn_previews_then_sends_itself_after_the_delay(make_app, client):
    app = await ready(make_app, client)
    reply = await draft(app)
    assert f"{DELAY} s" in reply and "sent yet" in reply
    assert await app.proposals.pending() == []  # no card
    await process_ready(app)
    [preview] = previews(app)
    assert preview[2] == f'Sending this to "Book club" in {DELAY} s:\n\nlunch is at 2'
    assert buttons(preview[3]["reply_markup"]) == [[("Cancel", f"undo:cancel:{(await only_item(app))['id']}")]]
    assert app.bot.of("send", GROUP) == []  # nothing before the time is up

    app.dispatch.now.advance(seconds=DELAY - 1)
    await process_ready(app)
    assert app.bot.of("send", GROUP) == []
    app.dispatch.now.advance(seconds=1)
    await process_ready(app)
    assert [call[2] for call in app.bot.of("send", GROUP)] == ["lunch is at 2"]

    item = await only_item(app)
    assert item["status"] == "sent"
    [settled] = await app.proposals.settled()
    assert settled["status"] == "approved" and settled["source"] == UNDO_SENT_SOURCE
    texts = [row["text"] for row in await events(app)]
    assert texts[0].startswith("Queued #") and f"in {DELAY} s unless you cancel it" in texts[0]
    assert 'Sent to "Book club": lunch is at 2' in texts
    # the preview's Cancel button becomes what happened
    [(_, _, _, markup)] = app.bot.of("markup", OWNER)
    assert buttons(markup) == [[("✅ Sent", "noop"), ("Unsend", f"undo:unsend:{item['id']}")]]


async def test_the_window_starts_when_the_preview_is_shown_not_when_the_draft_is_filed(make_app, client):
    app = await ready(make_app, client)
    await draft(app)
    app.dispatch.now.advance(seconds=35)  # the clock moves before the worker's first pass
    await process_ready(app)
    [preview] = previews(app)
    assert f"in {DELAY} s" in preview[2]
    assert app.bot.of("send", GROUP) == []  # not sent in the pass that showed it
    app.dispatch.now.advance(seconds=DELAY - 1)
    await process_ready(app)
    assert app.bot.of("send", GROUP) == []
    app.dispatch.now.advance(seconds=1)
    await process_ready(app)
    assert len(app.bot.of("send", GROUP)) == 1


async def test_a_turn_that_runs_on_does_not_use_up_the_window_nor_hold_up_other_chats(make_app, client):
    app = await ready(make_app, client)
    await approve_chat(app, FRIEND, "Sam")
    await app.dispatch.cross_chat.message_chat(OWNER, "Sam", "hello Sam", "Dom noticed")  # an ordinary card
    await process_ready(app)  # the card reaches the owner
    [card] = await app.proposals.pending()
    await app.proposals.decide(card["id"], True, revision=SERVER)
    await draft(app)
    async with app.dispatch._turn_slot(OWNER):  # the drafting turn is still going
        await asyncio.wait_for(process_ready(app), 2)  # the worker is not stuck waiting for the owner's slot
        assert [call[2] for call in app.bot.of("send", FRIEND)] == ["hello Sam"]  # the other chat's delivery went out
        assert previews(app) == [] or all("Sending" not in call[2] for call in previews(app))
        app.dispatch.now.advance(seconds=100)  # a long turn
        await asyncio.wait_for(process_ready(app), 2)
        assert app.bot.of("send", GROUP) == []
    await process_ready(app)  # the turn is over
    assert any(f"in {DELAY} s" in call[2] for call in previews(app))
    assert app.bot.of("send", GROUP) == []
    app.dispatch.now.advance(seconds=DELAY - 1)
    await process_ready(app)
    assert app.bot.of("send", GROUP) == []
    app.dispatch.now.advance(seconds=1)
    await process_ready(app)
    assert len(app.bot.of("send", GROUP)) == 1


async def test_the_worker_comes_back_for_a_preview_when_the_owners_turn_ends(make_app, client):
    app = await ready(make_app, client)
    await draft(app)
    cross_chat = app.dispatch.cross_chat
    async with app.dispatch._turn_slot(OWNER):
        assert not await cross_chat.process_one()
        assert cross_chat._next_due is not None and cross_chat._next_due <= cross_chat.now() + timedelta(seconds=5)


async def test_a_preview_the_owner_could_not_be_shown_for_long_becomes_a_card(make_app, client):
    app = await ready(make_app, client)
    await draft(app)
    async with app.dispatch._turn_slot(OWNER):
        app.dispatch.now.advance(minutes=11)
        await asyncio.wait_for(process_ready(app), 2)
    assert (await only_item(app))["status"] == "awaiting_approval"
    assert app.bot.of("send", GROUP) == []
    assert any("not shown it in time" in row["text"] for row in await events(app))


async def test_the_delay_is_the_configured_one(make_app, client):
    app = await ready(make_app, client)
    app.config = app.config.model_copy(update={"cross_chat_undo_seconds": 90})
    assert "90 s" in await draft(app)
    await process_ready(app)
    app.dispatch.now.advance(seconds=89)
    await process_ready(app)
    assert app.bot.of("send", GROUP) == []
    app.dispatch.now.advance(seconds=1)
    await process_ready(app)
    assert len(app.bot.of("send", GROUP)) == 1


async def test_cancel_stops_it_and_says_so(make_app, client):
    app = await ready(make_app, client)
    await draft(app)
    await process_ready(app)
    item = await only_item(app)
    assert await tap(app, f"undo:cancel:{item['id']}") == "Cancelled. Nothing was sent."
    app.dispatch.now.advance(seconds=DELAY * 4)
    await process_ready(app)
    assert app.bot.of("send", GROUP) == []
    item = await only_item(app)
    assert item["status"] == "dropped" and item["drop_reason"] == "cancelled"
    [settled] = await app.proposals.settled()
    assert settled["status"] == "rejected" and settled["source"] == UNDO_SENT_SOURCE
    assert 'Cancelled the send to "Book club": lunch is at 2' in [row["text"] for row in await events(app)]
    assert buttons(app.bot.of("markup", OWNER)[-1][3]) == [[("Cancelled", "noop")]]
    assert await tap(app, f"undo:cancel:{item['id']}") == "Already cancelled."


async def test_cancel_after_it_was_sent_says_it_was_sent(make_app, client):
    app = await ready(make_app, client)
    await draft(app)
    await process_ready(app)
    item = await only_item(app)
    app.dispatch.now.advance(seconds=DELAY)
    await process_ready(app)
    assert await tap(app, f"undo:cancel:{item['id']}") == "Too late: it was already sent."
    assert len(app.bot.of("send", GROUP)) == 1
    assert (await only_item(app))["status"] == "sent"


async def test_cancel_from_a_stranger_or_a_non_dm_message_does_nothing(make_app, client):
    app = await ready(make_app, client)
    await draft(app)
    await process_ready(app)
    item = await only_item(app)
    await handle_callback(app, callback(app, FRIEND, f"undo:cancel:{item['id']}"))
    assert (await only_item(app))["status"] == "queued"


async def test_a_send_is_never_made_twice(make_app, client):
    app = await ready(make_app, client)
    await draft(app)
    await process_ready(app)
    app.dispatch.now.advance(seconds=DELAY)
    await asyncio.gather(*(app.dispatch.cross_chat.process_one() for _ in range(4)))
    await process_ready(app)
    assert len(app.bot.of("send", GROUP)) == 1


async def test_cancel_and_the_delivery_claim_cannot_both_win(make_app, client):
    app = await ready(make_app, client)
    await draft(app)
    await process_ready(app)
    item = await only_item(app)
    app.dispatch.now.advance(seconds=DELAY)
    results = await asyncio.gather(
        app.dispatch.cross_chat.cancel_send(item["id"]), app.dispatch.cross_chat.process_one(), app.dispatch.cross_chat.process_one(),
    )
    await process_ready(app)
    sent, cancelled = len(app.bot.of("send", GROUP)), (await only_item(app))["drop_reason"] == "cancelled"
    assert sent + cancelled == 1
    if sent:
        assert results[0].startswith("Too late")


async def test_the_claim_refuses_a_send_still_inside_its_window(make_app, client):
    app = await ready(make_app, client)
    await draft(app)
    item = await only_item(app)
    assert not await app.store.change_cross_chat(item["id"], "queued", "sending", app.dispatch.now().isoformat())
    assert (await only_item(app))["status"] == "queued"


@pytest.mark.parametrize("score", [0.5, 1.5])
async def test_a_raised_leak_score_gives_a_card(make_app, client, score):
    app = await ready(make_app, client, score)
    assert (await draft(app)).startswith("Waiting for the owner's OK")
    [card] = await app.proposals.pending()
    assert card["source"] == "message_chat"
    await process_ready(app)
    assert previews(app) and "Approve" in buttons(previews(app)[-1][3]["reply_markup"])[0][0][0]  # the usual card
    app.dispatch.now.advance(seconds=DELAY * 4)
    await process_ready(app)
    assert app.bot.of("send", GROUP) == []


async def test_a_missing_leak_score_gives_a_card(make_app):
    app = make_app()
    await approve_chat(app, GROUP, "Book club")
    app.dispatch.jev = None
    assert (await draft(app)).startswith("Waiting for the owner's OK")
    assert len(await app.proposals.pending()) == 1
    app.dispatch.now.advance(seconds=DELAY * 4)
    await process_ready(app)
    assert app.bot.of("send", GROUP) == []


async def test_a_failed_private_text_check_is_refused_like_any_draft(make_app, client):
    app = await ready(make_app, client, 0.0)
    app.home.scoped(allow_private=True).memory_write("private/USER.md", "add", "Secretly planning a surprise trip to Lisbon")
    reply = await draft(app, text="Secretly planning a surprise trip to Lisbon")
    assert "private" in reply and "Waiting" not in reply
    assert await app.store.cross_chat_items() == []


async def test_a_friends_dm_is_scored_too_and_auto_sends_only_on_a_clean_score(make_app, client):
    app = await ready(make_app, client, 0.0, chat=FRIEND, title="Sam")
    assert f"{DELAY} s" in await draft(app, chat="Sam")
    await process_ready(app)
    app.dispatch.now.advance(seconds=DELAY)
    await process_ready(app)
    assert [call[2] for call in app.bot.of("send", FRIEND)] == ["lunch is at 2"]
    unscored = make_app()
    await approve_chat(unscored, FRIEND, "Sam")
    unscored.dispatch.jev = None
    assert (await draft(unscored, chat="Sam")).startswith("Waiting")


async def test_a_friends_dm_card_made_for_a_missing_score_says_the_check_was_unavailable(make_app):
    from dom.proposals import summary

    app = make_app()
    await approve_chat(app, FRIEND, "Sam")
    app.dispatch.jev = None
    assert (await draft(app, chat="Sam")).startswith("Waiting")
    [card] = await app.proposals.pending()
    assert "Leak check unavailable" in summary(card) and "No leak check for a private chat" not in summary(card)
    ordinary = await app.dispatch.cross_chat.message_chat(OWNER, "Sam", "hi", "Dom noticed")  # never scored: says so
    assert ordinary.startswith("Waiting")
    [_, plain] = await app.proposals.pending()
    assert "No leak check for a private chat" in summary(plain)


@pytest.mark.parametrize("how", ["not a reply turn", "switch off", "noticing"])
async def test_other_origins_and_a_switch_that_is_off_keep_the_card(make_app, client, how):
    app = await ready(make_app, client, 0.0)
    if how == "switch off":
        app.config = app.config.model_copy(update={"cross_chat_auto_send": False})
    if how == "noticing":
        result = await app.dispatch.cross_chat.message_chat(OWNER, "Book club", "lunch is at 2", "Dom noticed")
    else:
        result = await draft(app, reply_turn=how == "switch off")
    assert result.startswith("Waiting for the owner's OK")
    assert len(await app.proposals.pending()) == 1
    app.dispatch.now.advance(seconds=DELAY * 4)
    await process_ready(app)
    assert app.bot.of("send", GROUP) == []


async def test_a_friends_or_groups_turn_cannot_draft_at_all(make_app, client):
    app = await ready(make_app, client, 0.0)
    for scope in ("group", "friend_dm"):
        assert "message_chat" not in {tool.name for tool in await enabled_tools(app, scope)}


async def test_only_three_sends_can_wait_at_once(make_app, client):
    app = await ready(make_app, client)
    for index in range(3):
        await draft(app, text=f"message {index}")
    with pytest.raises(ValueError, match="three messages about to go out"):
        await app.dispatch.cross_chat.message_chat(OWNER, "Book club", "one more", "x", undo=True)


# ---- restarts ------------------------------------------------------------------------------------------------------


async def restart(app, make_app):
    await app.dispatch.close()
    app.store.close()
    restarted = make_app()
    restarted.dispatch.now.at = app.dispatch.now()
    return restarted


async def test_a_pending_send_survives_a_restart_and_still_goes_out_on_time(make_app, client):
    app = await ready(make_app, client)
    await draft(app)
    await process_ready(app)
    app.dispatch.now.advance(seconds=10)
    restarted = await restart(app, make_app)
    await restarted.dispatch.cross_chat.reconcile()
    assert (await only_item(restarted))["status"] == "queued"
    await process_ready(restarted)
    assert restarted.bot.of("send", GROUP) == []
    restarted.dispatch.now.advance(seconds=DELAY)
    await process_ready(restarted)
    assert len(restarted.bot.of("send", GROUP)) == 1


async def test_a_send_that_fell_due_while_dom_was_down_becomes_a_card(make_app, client):
    app = await ready(make_app, client)
    await draft(app)
    await process_ready(app)
    app.dispatch.now.advance(seconds=DELAY + 5)  # inside the lateness grace, but the owner could not cancel
    restarted = await restart(app, make_app)
    await restarted.dispatch.cross_chat.reconcile()
    item = await only_item(restarted)
    assert item["status"] == "awaiting_approval" and item["send_after"] is None
    [card] = await restarted.proposals.pending()
    assert card["source"] == CARD_AFTER_UNDO_SOURCE
    await process_ready(restarted)
    restarted.dispatch.now.advance(hours=1)
    await process_ready(restarted)
    assert restarted.bot.of("send", GROUP) == []  # nothing goes out blind
    assert any("not sent by itself" in row["text"] for row in await events(restarted))
    await restarted.proposals.decide(card["id"], True, revision=SERVER)  # the owner's OK still sends it
    await process_ready(restarted)
    assert len(restarted.bot.of("send", GROUP)) == 1
    [settled] = await restarted.proposals.settled()
    assert settled_outcome(settled) == "Became a card, then approved"


async def test_a_card_filed_after_a_long_outage_can_still_be_approved_and_sent(make_app, client):
    """EA5: the fresh card's lifetime governs delivery too, not the original draft's timestamp."""
    app = await ready(make_app, client)
    await draft(app)
    await process_ready(app)
    app.dispatch.now.advance(hours=3)  # Dom was down longer than a card lives
    restarted = await restart(app, make_app)
    await restarted.dispatch.cross_chat.reconcile()
    [card] = await restarted.proposals.pending()
    await restarted.proposals.decide(card["id"], True, revision=SERVER)
    await process_ready(restarted)
    assert len(restarted.bot.of("send", GROUP)) == 1
    assert (await only_item(restarted))["status"] == "sent"


async def test_a_send_found_late_by_a_running_worker_becomes_a_card(make_app, client):
    app = await ready(make_app, client)
    await draft(app)
    await process_ready(app)
    app.dispatch.now.advance(minutes=5)
    await process_ready(app)
    assert app.bot.of("send", GROUP) == []
    assert (await only_item(app))["status"] == "awaiting_approval"
    assert len(await app.proposals.pending()) == 1


async def test_a_preview_that_could_not_be_shown_becomes_a_card(make_app, client):
    app = await ready(make_app, client)
    original = app.bot.send_message

    async def fail(chat_id, text, **kw):
        if kw.get("reply_markup") is not None and "Sending" in text:
            raise RuntimeError("network")
        return await original(chat_id, text, **kw)

    app.bot.send_message = fail
    await draft(app)
    await process_ready(app)
    app.dispatch.now.advance(seconds=DELAY)
    await process_ready(app)
    assert app.bot.of("send", GROUP) == []
    assert (await only_item(app))["status"] == "awaiting_approval"


# ---- the history ---------------------------------------------------------------------------------------------------


async def test_the_history_says_what_became_of_each_send_and_never_lists_one_still_waiting(make_app, browser, client):
    app = await ready(make_app, client)
    await draft(app, text="cancel me")
    await draft(app, text="send me")
    await process_ready(app)
    async with browser(app) as web:
        data = (await web.get("/api/waiting")).json()
        assert data["settled"] == [] and len(data["sending"]) == 2  # waiting is not settled
        first, second = (await app.store.cross_chat_items())[:2]
        await app.dispatch.cross_chat.cancel_send(first["id"])
        app.dispatch.now.advance(seconds=DELAY)
        await process_ready(app)
        data = (await web.get("/api/waiting")).json()
    assert {row["title"] for row in data["settled"]} == {'Send a message to "Book club"'}
    assert sorted(row["outcome"] for row in data["settled"]) == ["Cancelled", "Sent with undo"]
    assert sorted(row["label"] for row in data["settled"]) == ["Message to another chat, sent by itself with an undo"] * 2
    owner_list = [
        row for row in await app.proposals.settled() if settled_outcome(row) in ("Cancelled", "Sent with undo")
    ]
    assert len(owner_list) == 2


async def test_a_sent_undo_message_keeps_its_history_after_its_message_row_is_pruned(make_app, client):
    """The finished message rows go after 30 days; the history still says what happened to each undo send."""
    app = await ready(make_app, client)
    await draft(app, text="cancel me")
    await draft(app, text="send me")
    await process_ready(app)
    first, _ = (await app.store.cross_chat_items())[:2]
    await app.dispatch.cross_chat.cancel_send(first["id"])
    app.dispatch.now.advance(seconds=DELAY)
    await process_ready(app)
    await app.store.prune_cross_chat(app.dispatch.now() + timedelta(days=31))
    assert await app.store.cross_chat_items() == []
    settled = await app.proposals.settled()
    assert sorted(settled_outcome(row) for row in settled) == ["Cancelled", "Sent with undo"]


# ---- the dashboard -------------------------------------------------------------------------------------------------


async def test_waiting_lists_pending_sends_and_cancels_one(make_app, browser, client):
    app = await ready(make_app, client)
    await draft(app)
    await process_ready(app)
    async with browser(app) as web:
        data = (await web.get("/api/waiting")).json()
        [pending] = data["sending"]
        assert pending["title"] == "Book club" and pending["text"] == "lunch is at 2" and 0 < pending["seconds_left"] <= DELAY
        assert data["count"] == 1
        shell = (await web.get("/api/shell")).json()
        assert shell["waiting"] == 1
        done = await web.post("/api/waiting/cancel-send", headers=POST_HEADERS, json={"id": pending["id"]})
        assert done.status_code == 200 and done.json()["ok"] is True and done.json()["sending"] == []
        again = await web.post("/api/waiting/cancel-send", headers=POST_HEADERS, json={"id": pending["id"]})
        assert again.json()["ok"] is False and "Already cancelled" in again.json()["message"]
    assert (await only_item(app))["drop_reason"] == "cancelled"
    await process_ready(app)  # the preview's button is settled by the worker
    assert buttons(app.bot.of("markup", OWNER)[-1][3]) == [[("Cancelled", "noop")]]


async def test_a_send_not_yet_shown_has_no_countdown_and_can_still_be_cancelled(make_app, browser, client):
    app = await ready(make_app, client)
    await draft(app)
    async with browser(app) as web:
        data = (await web.get("/api/waiting")).json()
        [pending] = data["sending"]
        assert pending["seconds_left"] is None and data["settled"] == []
        done = await web.post("/api/waiting/cancel-send", headers=POST_HEADERS, json={"id": pending["id"]})
        assert done.json()["ok"] is True
    await process_ready(app)
    assert previews(app) == [] and app.bot.of("send", GROUP) == []


# ---- the real turn -------------------------------------------------------------------------------------------------


def scripted(app, *replies):
    from dom.llm import ChatClient
    from tghelpers import FINAL

    queue = list(replies)

    def handler(request):
        message = queue.pop(0) if queue else {"role": "assistant", "content": FINAL}
        return httpx.Response(200, json={"choices": [{"message": message}]})

    app.client = ChatClient(app.config.models["chat"], None, httpx.AsyncClient(transport=httpx.MockTransport(handler)))


def message_chat_call(text="lunch is at 2"):
    return {"role": "assistant", "content": None, "tool_calls": [{"id": "c1", "type": "function", "function": {
        "name": "message_chat", "arguments": json.dumps({"chat": "Book club", "text": text, "reason": "He asked"}),
    }}]}


async def test_a_draft_in_the_owners_live_reply_turn_previews_and_sends_itself(make_app, client):
    from dom.presence import parse_habits
    from dom.telegram.handlers import handle_message
    from tghelpers import drain_dispatch, tg

    app = await ready(make_app, client)
    scripted(app, message_chat_call())
    await app.dispatch.presence.wake(OWNER, parse_habits(""))
    await handle_message(app, tg(chat_id=OWNER, sender=OWNER, text="tell the book club lunch is at 2", msg_id=5))
    await app.dispatch.tick()
    await drain_dispatch(app.dispatch)
    assert await app.proposals.pending() == []
    await process_ready(app)
    assert len(previews(app)) == 1
    app.dispatch.now.advance(seconds=DELAY)
    await process_ready(app)
    assert [call[2] for call in app.bot.of("send", GROUP)] == ["lunch is at 2"]


async def test_a_drafted_message_loses_its_dashes_but_the_owners_relay_keeps_them(make_app, client):
    """S4: Dom composed a message_chat text, so it is scrubbed like his replies; the owner's /relay is his own words."""
    app = await ready(make_app, client)
    await draft(app, text="lunch is at 2 — don't be late")
    assert (await only_item(app))["text"] == "lunch is at 2, don't be late"
    before = len(app.bot.of("send", OWNER))
    await handle_message(app, tg(chat_id=OWNER, sender=OWNER, text="/relay Book club lunch at 2 — see you", msg_id=10))
    assert len(app.bot.of("send", OWNER)) > before
    assert "lunch at 2 — see you" in [item["text"] for item in await app.store.cross_chat_items()]
