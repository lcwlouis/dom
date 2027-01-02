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
from dom.media import NO_SPEECH
from dom.models import StoredMessage
from dom.telegram import handlers
from dom.usage import ModelCallSkipped
from test_studio import studio_server  # noqa: F401  a fixture
from test_turn_delivery import cut_off, delivered_kinds, hold_voice, owner_message, studio_owner
from test_usage import online
from tghelpers import FRIEND, OWNER, drain_dispatch, tg, turn_requests

WORDS = "remind me what the vet said about the cat"


def says(text):
    return text if text.startswith("{") else json.dumps({"bubbles": [{"text": text}]})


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


async def settle(app, ears=None, chat=OWNER):
    """Every task but those waiting for words, however slow the machine. The minute is there only to name a hang."""
    try:
        async with asyncio.timeout(60):
            while True:
                await asyncio.sleep(0.002)
                if not (app.dispatch._active or app.dispatch._debounce_pending(chat) or app.locks[chat].locked()):
                    waiting = len(ears.waiting) if ears else 0
                    if len([task for task in app.dispatch._tasks if not task.done()]) <= 2 * waiting:
                        return
    except TimeoutError:
        raise AssertionError("still busy") from None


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


def has_words(app, words=WORDS, msg_id=1):
    """The words are in the store, and nothing has looked yet."""
    app.store._conn.execute(
        "UPDATE messages SET media_json = json_set(media_json, '$.description', ?) WHERE msg_id = ?", (words, msg_id))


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
    has_words(app)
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
    await settle(app, heard, FRIEND)
    heard.hear()
    await drain_dispatch(app.dispatch)
    assert await ledger(app) == {} and "voice note in message" not in json.dumps(app.script.requests)


async def test_a_cut_off_answer_is_sent_again_and_not_followed_by_another(ears):
    app, heard = await answered_blind(ears, "a second answer")
    row = int(next(iter(await ledger(app))))
    await cut_off(app, OWNER, 1, Actions(bubbles=[Bubble(text="twice a day")]), late_voices=[row])
    has_words(app)
    await app.dispatch.late_voices.answer()
    await settle(app, heard)
    assert sent(app)[1:] == ["twice a day"] and await ledger(app) == {}


def trim_window(monkeypatch):
    """From now on the chat window no longer holds message 1."""
    load = dispatch_module.chat_window.load

    async def trimmed(*args, **kwargs):
        window = await load(*args, **kwargs)
        window.rows[:] = [row for row in window.rows if row.msg_id != 1]
        return window

    monkeypatch.setattr(dispatch_module.chat_window, "load", trimmed)


async def test_its_own_turn_shows_it_even_when_the_window_has_moved_past_it(ears, monkeypatch):
    app, heard = await answered_blind(ears, "twice a day")
    trim_window(monkeypatch)
    heard.hear()
    await drain_dispatch(app.dispatch)
    assert WORDS in json.dumps(turn_requests(app)[-1])
    assert sent(app)[1:] == ["twice a day"] and await ledger(app) == {}


async def test_a_newer_turn_that_no_longer_shows_it_leaves_it_waiting(ears, monkeypatch):
    app, heard = await answered_blind(ears, "sunny")
    trim_window(monkeypatch)
    has_words(app)
    await handlers.handle_message(app, owner_message(app, 6000, "weather?"))
    await settle(app, heard)
    assert sent(app)[-1] == "sunny" and len(await ledger(app)) == 1


async def test_a_reply_written_without_the_model_leaves_it_waiting(ears, monkeypatch):
    app, heard = await answered_blind(ears, "twice a day")
    has_words(app)

    async def saved(attempt, newest):
        return "Saved your draft.", True

    with monkeypatch.context() as patch:
        patch.setattr(app.dispatch, "_confirm_saves", saved)
        await handlers.handle_message(app, owner_message(app, 6000, "save that"))
        await settle(app, heard)
    assert sent(app)[-1] == "Saved your draft." and len(await ledger(app)) == 1
    app.bot._next_id = 6100
    await app.dispatch.late_voices.tick()
    await settle(app, heard)
    assert sent(app)[-1] == "twice a day" and await ledger(app) == {}


async def test_only_a_try_that_was_made_counts(ears, monkeypatch):
    app, heard = await answered_blind(ears)
    heard.hear(None)
    await settle(app, heard)
    late = app.dispatch.late_voices

    async def entry():
        return next(iter((await ledger(app)).values()))

    async def paused(chat_id):
        return False

    with monkeypatch.context() as patch:  # the chat's media limit
        patch.setattr(app.dispatch, "_media_budget", lambda chat_id: False)
        for _ in range(late_voice.MAX_ASKS + 2):
            await late.tick()
            await settle(app, heard)
            app.dispatch.now.advance(minutes=6)
    assert (await entry())["asks"] == 0 and "failed" not in await entry()
    await online(app, OWNER)
    with monkeypatch.context() as patch:  # spending is paused
        patch.setattr(app.dispatch, "model_allowed", paused)
        await late.tick()
        await settle(app, heard)
        assert (await entry())["asks"] == 0 and heard.waiting == []
        has_words(app)
        await late.answer()
        assert (await entry())["turns"] == 0

    async def refused(*args, **kwargs):
        raise ModelCallSkipped("spend cap")

    with monkeypatch.context() as patch:
        patch.setattr(app.dispatch, "_dispatch", refused)
        for _ in range(late_voice.MAX_TURNS + 1):
            await late.answer()
            assert (await entry())["turns"] == 0 and "turn_at" in await entry()
            app.dispatch.now.advance(minutes=6)
    await online(app, OWNER)
    await late.answer()
    assert late_voice.HEARD_NOTE.format(ids=1) in prompts(app)[-1]
    assert len(sent(app)) == 2 and await ledger(app) == {}


async def test_an_answer_that_is_only_a_voice_message_counts_once_it_is_sent(ears, studio_server):  # noqa: F811
    app, heard = await answered_blind(ears, json.dumps({"voice": "twice a day"}))
    await studio_owner(app, studio_server)
    reached, release = hold_voice(app)
    heard.hear()
    await asyncio.wait_for(reached.wait(), timeout=5)
    await app.dispatch._wait_for_turns(OWNER)
    entry = next(iter((await ledger(app)).values()))
    assert "sending" in entry  # still owed, and left alone while it is on its way
    app.dispatch.now.advance(minutes=6)
    asked = len(turn_requests(app))
    await app.dispatch.late_voices.answer()
    assert len(turn_requests(app)) == asked
    release.set()
    await drain_dispatch(app.dispatch)
    assert delivered_kinds(app) == ["send", "voice"] and await ledger(app) == {}


async def test_a_voice_message_that_never_went_out_leaves_it_waiting(ears, studio_server, monkeypatch):  # noqa: F811
    app, heard = await answered_blind(ears, json.dumps({"voice": "twice a day"}), "twice a day")
    await studio_owner(app, studio_server)

    async def lost(*args, **kwargs):
        pass

    monkeypatch.setattr(dispatch_module.executor, "deliver_studio", lost)
    heard.hear()
    await drain_dispatch(app.dispatch)
    assert len(sent(app)) == 1 and len(await ledger(app)) == 1
    app.dispatch.now.advance(minutes=21)
    await online(app, OWNER)
    await app.dispatch.late_voices.tick()
    await drain_dispatch(app.dispatch)
    assert sent(app)[1:] == ["twice a day"] and await ledger(app) == {}


@pytest.mark.parametrize("newer_message", [False, True])
async def test_words_that_come_too_late_are_not_brought_up(ears, newer_message):
    app, heard = await answered_blind(ears, "sunny")
    app.dispatch.now.advance(hours=7)
    await online(app, OWNER)
    if newer_message:
        has_words(app)
        await handlers.handle_message(app, owner_message(app, 6000, "weather?"))
        await settle(app, heard)
        assert "voice note in message" not in prompts(app)[-1]
    else:
        heard.hear()
        await drain_dispatch(app.dispatch)
    assert sent(app)[1:] == (["sunny"] if newer_message else []) and await ledger(app) == {}


@pytest.mark.parametrize("stored", ["{", "[]", '{"x": 1}', '{"1": {"msg": 1}}',
                                    '{"1": {"msg": 1, "at": "2026-01-01T00:00:00", "asks": 0, "turns": 0}}'])
async def test_a_damaged_ledger_never_costs_a_reply(ears, stored):
    app, heard = await ears("can't listen just yet", "twice a day")
    await app.store.kv_set(late_voice.KEY, stored)
    await app.dispatch.late_voices.tick()
    await speaks(app)
    await settle(app, heard)
    assert sent(app) == ["can't listen just yet"]
    heard.hear()
    await drain_dispatch(app.dispatch)
    assert sent(app)[1:] == ["twice a day"] and await ledger(app) == {}


async def test_a_ledger_that_fails_to_load_never_costs_a_reply(ears, monkeypatch):
    app, _ = await ears("hey")

    async def broken():
        raise RuntimeError("no")

    monkeypatch.setattr(app.dispatch.late_voices, "_live", broken)
    await handlers.handle_message(app, owner_message(app, 1, "hi"))
    await drain_dispatch(app.dispatch)
    assert sent(app) == ["hey"]


async def test_one_with_no_words_on_it_is_not_answered_as_if_it_had_some(ears):
    app, heard = await answered_blind(ears, "nothing on that one, type it?")
    heard.hear(NO_SPEECH)
    await drain_dispatch(app.dispatch)
    assert late_voice.SILENT_NOTE.format(ids=1) in prompts(app)[-1]
    assert late_voice.HEARD_NOTE.format(ids=1) not in prompts(app)[-1]
    assert len(sent(app)) == 2 and await ledger(app) == {}


async def test_a_late_documents_turn_answers_no_voice_note(ears):
    app, _ = await answered_blind(ears, "read it")
    has_words(app)
    dispatch, row = app.dispatch, await app.store.get_message(OWNER, 1)
    habits = await dispatch._load_habits()
    async with dispatch._dispatch_slot(OWNER, wait_media=False) as waits:
        _, until = await dispatch.presence.state(OWNER, habits)
        await dispatch._dispatch(OWNER, habits, waits, "online", until, None, 1, row, total_unread=1, late_note="the file is in")
    assert sent(app)[-1] == "read it" and len(await ledger(app)) == 1


@pytest.mark.parametrize("when", ["before the window is read", "while he writes"])
async def test_a_note_deleted_during_its_own_turn_is_not_answered(ears, monkeypatch, when):
    app, heard = await answered_blind(ears, "twice a day")
    name = "_dispatch" if when.startswith("before") else "_compose_turn"
    run = getattr(app.dispatch, name)

    async def deleting(*args, **kwargs):
        if name == "_dispatch":
            await app.store.record_message_delete(OWNER, [1])
            return await run(*args, **kwargs)
        actions = await run(*args, **kwargs)
        await app.store.record_message_delete(OWNER, [1])
        return actions

    monkeypatch.setattr(app.dispatch, name, deleting)
    asked = len(turn_requests(app))
    heard.hear()
    await drain_dispatch(app.dispatch)
    assert len(sent(app)) == 1 and await ledger(app) == {}
    assert len(turn_requests(app)) == asked + (name == "_compose_turn")


@pytest.mark.parametrize("gone", ["old", "deleted", "neither"])
async def test_a_cut_off_answer_is_not_sent_again_once_its_note_is_gone_or_too_old(ears, gone):
    app, heard = await answered_blind(ears)
    row, entry = next(iter((await ledger(app)).items()))
    app.dispatch.now.advance(hours=5, minutes=59)
    until = (app.dispatch.now() + timedelta(minutes=1 if gone == "old" else 9)).isoformat()
    await cut_off(app, OWNER, 1, Actions(bubbles=[Bubble(text="twice a day")]), late_voices=[int(row)],
                  late_turn=[{"id": int(row), "msg": 1, "until": until}])
    app.dispatch.now.advance(minutes=2)
    await online(app, OWNER)
    if gone == "deleted":
        await app.store.record_message_delete(OWNER, [1])
    await app.dispatch._reconcile_sends(OWNER)
    assert sent(app)[1:] == (["twice a day"] if gone == "neither" else [])
    assert await app.store.pending_sends(OWNER) == []


async def test_a_turn_of_its_own_carries_its_deadline_into_what_a_resend_reads(ears, monkeypatch):
    app, heard = await answered_blind(ears, "twice a day")
    kept = []
    begin = app.store.begin_send

    async def beginning(*args, **kwargs):
        kept.append(json.loads(kwargs["reply_json"]))
        return await begin(*args, **kwargs)

    monkeypatch.setattr(app.store, "begin_send", beginning)
    row, entry = next(iter((await ledger(app)).items()))
    heard.hear()
    await drain_dispatch(app.dispatch)
    [turn] = kept[0]["late_turn"]
    assert (turn["id"], turn["msg"]) == (int(row), 1) and turn["until"] > entry["at"]
    await handlers.handle_message(app, owner_message(app, 6000, "thanks"))
    await drain_dispatch(app.dispatch)
    assert "late_turn" not in kept[1]


@pytest.mark.parametrize("own_turn", [True, False])
async def test_a_clip_that_comes_after_its_replacement_is_not_sent(ears, studio_server, monkeypatch, own_turn):  # noqa: F811
    app, heard = await answered_blind(ears, json.dumps({"voice": "twice a day"}), "twice a day")
    await studio_owner(app, studio_server)
    deliver = dispatch_module.executor.deliver_studio
    reached, release = asyncio.Event(), asyncio.Event()

    async def held(*args, **kwargs):
        reached.set()
        await release.wait()
        await deliver(*args, **kwargs)

    monkeypatch.setattr(dispatch_module.executor, "deliver_studio", held)
    if own_turn:
        heard.hear()
    else:
        has_words(app)
        await handlers.handle_message(app, owner_message(app, 6000, "tell me out loud"))
    await asyncio.wait_for(reached.wait(), timeout=5)
    await app.dispatch._wait_for_turns(OWNER)
    app.bot._next_id = 6100
    app.dispatch.now.advance(minutes=21)
    await online(app, OWNER)
    await app.dispatch.late_voices.answer()
    release.set()
    if not own_turn:
        heard.hear("something else")
    await drain_dispatch(app.dispatch)
    assert delivered_kinds(app) == ["send", "send"] and await ledger(app) == {}


@pytest.mark.parametrize("change", ["asleep", "deleted", "paused"])
async def test_a_clip_is_not_sent_once_its_answer_is_unwanted(ears, studio_server, monkeypatch, change):  # noqa: F811
    app, heard = await answered_blind(ears, json.dumps({"voice": "twice a day"}))
    await studio_owner(app, studio_server)
    deliver = dispatch_module.executor.deliver_studio

    async def later(*args, **kwargs):
        now = app.dispatch.now()
        if change == "asleep":
            await app.store.set_presence(
                OWNER, observed_at=now, is_sleeping=True, sleep_until=(now + timedelta(hours=1)).isoformat())
        elif change == "deleted":
            await app.store.record_message_delete(OWNER, [1])
        else:
            async def paused(chat_id):
                return False

            monkeypatch.setattr(app.dispatch, "model_allowed", paused)
        await deliver(*args, **kwargs)

    monkeypatch.setattr(dispatch_module.executor, "deliver_studio", later)
    heard.hear()
    await drain_dispatch(app.dispatch)
    assert delivered_kinds(app) == ["send"]
    assert len(await ledger(app)) == 1  # a later look drops the deleted one and answers the others


async def test_a_pause_that_comes_before_the_words_are_asked_for_costs_no_try(ears, monkeypatch):
    app, heard = await answered_blind(ears)
    heard.hear(None)
    await settle(app, heard)
    checks, asked = iter([True, False]), []

    async def allowed(chat_id):
        return next(checks)

    async def describe(media, *, request):  # as dom.media does: refused on the way in is no words
        try:
            async with request:
                asked.append(media)
        except ModelCallSkipped:
            pass

    monkeypatch.setattr(app.dispatch, "model_allowed", allowed)
    monkeypatch.setattr(heard, "describe", describe)
    await app.dispatch.late_voices.tick()
    await drain_dispatch(app.dispatch)
    entry = next(iter((await ledger(app)).values()))
    assert entry["asks"] == 0 and "ask_at" in entry and asked == []
