"""The owner's voice notes whose words came after Dom's reply: one more turn answers them (dom.late_voice)."""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta

import pytest
from aiogram.types import Voice

import dom.dispatch as dispatch_module
from dom import late_voice
from dom.actions import Actions, Bubble
from dom.models import StoredMessage
from dom.telegram import handlers
from test_turn_delivery import cut_off, owner_message
from test_usage import online
from tghelpers import FRIEND, OWNER, drain_dispatch, tg, turn_requests

WORDS = "remind me what the vet said about the cat"


def says(text):
    return json.dumps({"bubbles": [{"text": text}]})


class Ears:
    """The media describer: each voice note's words come when `hear` gives them (None: it could not be heard)."""

    def __init__(self):
        self.waiting: list[asyncio.Future] = []

    async def describe(self, media, *, request=None):
        self.waiting.append(future := asyncio.get_running_loop().create_future())
        return await future

    def hear(self, words=WORDS):
        self.waiting.pop(0).set_result(words)


@pytest.fixture
def ears(make_app, monkeypatch):
    monkeypatch.setattr(dispatch_module, "MEDIA_WAIT_SECONDS", 0.01)

    async def setup(*replies):
        app = make_app(contents=[says(text) for text in replies])
        app.media_describer = ears = Ears()
        await online(app, OWNER)
        return app, ears

    return setup


async def settle(app, ears=None):
    """Every task but those waiting for words."""
    for _ in range(400):
        await asyncio.sleep(0.002)
        if not (app.dispatch._active or app.dispatch._debounce_pending(OWNER) or app.locks[OWNER].locked()):
            waiting = len(ears.waiting) if ears else 0
            if len([task for task in app.dispatch._tasks if not task.done()]) <= 2 * waiting:
                return
    raise AssertionError("still busy")


async def speaks(app, msg_id=1, chat=OWNER):
    message = tg(chat_id=chat, sender=chat, msg_id=msg_id, text=None, voice=Voice(
        file_id=f"v{msg_id}", file_unique_id=f"u{msg_id}", duration=4, mime_type="audio/ogg", file_size=100,
    ))
    await handlers.handle_message(app, message)


def sent(app):
    return [call[2] for call in app.bot.of("send", OWNER)]


def prompts(app):
    return [request["messages"][-1]["content"] for request in turn_requests(app)]


async def ledger(app):
    return json.loads(await app.store.kv_get(late_voice.KEY) or "{}")


async def answered_blind(ears_setup, *replies):
    """Dom answered a voice note whose words weren't in."""
    app, ears = await ears_setup("can't listen just yet", *replies)
    await speaks(app)
    await settle(app, ears)
    assert sent(app) == ["can't listen just yet"] and list((await ledger(app)).values())[0]["msg"] == 1
    return app, ears


async def test_the_words_get_an_answer_when_they_come(ears):
    app, heard = await answered_blind(ears, "the vet said twice a day")
    assert late_voice.WAITING_NOTE.format(ids=1) in prompts(app)[0]
    heard.hear()
    await drain_dispatch(app.dispatch)
    assert sent(app) == ["can't listen just yet", "the vet said twice a day"]
    last = prompts(app)[-1]
    assert late_voice.HEARD_NOTE.format(ids=1) in last and WORDS in json.dumps(turn_requests(app)[-1])
    assert "can't listen just yet" in json.dumps(turn_requests(app)[-1])  # he sees what he already said
    assert await ledger(app) == {}
    await app.dispatch.tick()
    await drain_dispatch(app.dispatch)
    assert len(sent(app)) == 2


async def test_words_that_come_in_time_need_no_second_turn(ears, monkeypatch):
    monkeypatch.setattr(dispatch_module, "MEDIA_WAIT_SECONDS", 5)
    app, heard = await ears("twice a day")
    await speaks(app)
    while not heard.waiting:
        await asyncio.sleep(0.002)
    heard.hear()
    await drain_dispatch(app.dispatch)
    assert sent(app) == ["twice a day"] and await ledger(app) == {}
    assert "voice note in message" not in prompts(app)[0]


async def test_a_newer_message_answers_it_in_its_own_turn(ears):
    app, heard = await answered_blind(ears, "sunny, and twice a day")
    app.store._conn.execute(  # the words are in, and nothing has looked yet
        "UPDATE messages SET media_json = json_set(media_json, '$.description', ?) WHERE msg_id = 1", (WORDS,))
    await handlers.handle_message(app, owner_message(app, 6000, "weather?"))
    await settle(app, heard)
    assert late_voice.HEARD_NOTE.format(ids=1) in prompts(app)[-1]
    assert await ledger(app) == {}
    heard.hear("something else")  # a late duplicate changes nothing
    await drain_dispatch(app.dispatch)
    assert sent(app) == ["can't listen just yet", "sunny, and twice a day"]


async def test_a_late_turn_sees_what_was_asked_and_answered_since(ears):
    app, heard = await answered_blind(ears, "sunny", "twice a day")
    await handlers.handle_message(app, owner_message(app, 6000, "weather in town?"))
    await settle(app, heard)
    app.bot._next_id = 6100
    heard.hear()
    await drain_dispatch(app.dispatch)
    assert sent(app)[-1] == "twice a day"
    assert "weather in town?" in json.dumps(turn_requests(app)[-1])


async def test_after_a_restart_the_words_are_asked_for_again(ears, make_app):
    app, _ = await answered_blind(ears)
    entries = await ledger(app)
    fresh = make_app(contents=[says("twice a day")])  # nothing in memory: only what the store holds
    fresh.media_describer = heard = Ears()
    await online(fresh, OWNER)
    await fresh.store.record_new_message(StoredMessage(
        chat_id=str(OWNER), msg_id=1, role="user", is_bot=False, sender_user_id=OWNER, text="",
        visibility_scope=fresh.store.visibility_for(OWNER), created_at=fresh.dispatch.now().isoformat(),
        media_json=json.dumps({"kind": "voice", "file_id": "v1", "file_size": 100, "description": None}),
    ))
    await fresh.store.mark_chat_read(OWNER, 1)
    row = (await fresh.store.get_message(OWNER, 1)).id
    await fresh.store.kv_set(late_voice.KEY, json.dumps({str(row): list(entries.values())[0]}))
    await fresh.dispatch.late_voices.tick()
    while not heard.waiting:
        await asyncio.sleep(0.002)
    heard.hear()
    await drain_dispatch(fresh.dispatch)
    assert sent(fresh) == ["twice a day"] and await ledger(fresh) == {}


async def test_what_can_never_be_heard_is_said_once(ears):
    app, heard = await answered_blind(ears, "couldn't hear that one, type it?")
    heard.hear(None)
    await settle(app, heard)
    for _ in range(late_voice.MAX_ASKS):
        await app.dispatch.late_voices.tick()
        await settle(app, heard)
        heard.hear(None)
        await settle(app, heard)
        assert len(sent(app)) == 1
        await app.dispatch.late_voices.tick()  # not again within five minutes
        assert heard.waiting == []
        app.dispatch.now.advance(minutes=6)
        await online(app, OWNER)
    await app.dispatch.late_voices.tick()
    await drain_dispatch(app.dispatch)
    assert sent(app)[1:] == ["couldn't hear that one, type it?"]
    assert late_voice.UNHEARD_NOTE.format(ids=1) in prompts(app)[-1]
    assert await ledger(app) == {}


async def test_nothing_is_said_while_asleep_or_after_it_was_deleted_or_too_late(ears):
    app, heard = await answered_blind(ears, "twice a day")
    now = app.dispatch.now()
    await app.store.set_presence(OWNER, observed_at=now, is_sleeping=True, sleep_until=(now + timedelta(hours=1)).isoformat())
    heard.hear()
    await drain_dispatch(app.dispatch)
    assert len(sent(app)) == 1 and len(await ledger(app)) == 1  # he answers it once he is up
    await app.store.record_message_delete(OWNER, [1])
    await app.dispatch.late_voices.tick()
    assert await ledger(app) == {}

    await app.store.kv_set(late_voice.KEY, json.dumps({"1": {
        "msg": 1, "at": (now - late_voice.EXPIRES - timedelta(minutes=1)).isoformat(), "asks": 0, "turns": 0}}))
    await app.dispatch.late_voices.tick()
    assert await ledger(app) == {} and len(sent(app)) == 1


async def test_a_turn_that_keeps_failing_is_not_tried_for_ever(ears, monkeypatch):
    app, heard = await answered_blind(ears)
    tried = []

    async def broken(*args, **kwargs):
        tried.append(kwargs["late_note"])
        raise RuntimeError("no")

    monkeypatch.setattr(app.dispatch, "_dispatch", broken)
    heard.hear()
    await drain_dispatch(app.dispatch)
    for _ in range(6):
        await app.dispatch.late_voices.tick()
        await drain_dispatch(app.dispatch)
        app.dispatch.now.advance(minutes=6)
    assert len(tried) == late_voice.MAX_TURNS and await ledger(app) == {}


async def test_a_reply_cut_off_and_sent_again_settles_the_ones_it_answered(ears):
    app, heard = await answered_blind(ears)
    row = int(next(iter(await ledger(app))))
    await cut_off(app, OWNER, 1, Actions(bubbles=[Bubble(text="twice a day")]), late_voices=[row])
    await app.dispatch._reconcile_sends(OWNER)
    assert sent(app)[-1] == "twice a day" and await ledger(app) == {}
    heard.hear()
    await drain_dispatch(app.dispatch)
    assert len(sent(app)) == 2


async def test_only_the_owners_dm_keeps_a_ledger(ears):
    app, heard = await ears("hm, can't hear it")
    await app.store.set_chat_auth_status(FRIEND, "approved")
    await online(app, FRIEND)
    await speaks(app, chat=FRIEND)
    await asyncio.sleep(0.2)
    heard.hear()
    await drain_dispatch(app.dispatch)
    assert await ledger(app) == {} and "voice note in message" not in json.dumps(app.script.requests)
