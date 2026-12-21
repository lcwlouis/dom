"""A fact Dom recalled counts as used once, when the reply it shaped reaches the chat: not when its note is built, not
for a send that failed, a quiet turn or a private answer, and not again for a second bubble or a resend. Fictional
people and places throughout."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone

import pytest
from aiogram.exceptions import TelegramMigrateToChat
from aiogram.methods import SendMessage

from test_dispatch import send_fails
from test_memory_prompt import _turn, add, layered_app, tx
from test_studio import studio_server  # noqa: F401
from test_turn_delivery import (
    DiesRecording, delivered_kinds, hold_voice, owner_message, restart, sent_texts, studio_owner, user_message,
)
from tghelpers import FRIEND, GROUP, OWNER, drain_dispatch, turn_requests

import dom.dispatch as dispatch_module
from dom.actions import Actions, Bubble
from dom.memory import db, demotion, engine, recall
from dom.presence import parse_habits
from dom.telegram import handlers

VENUE = "the lantern club meets at Mill Annex"
ASK = "Where does the lantern club meet?"
REPLY = '{"no_response": false, "react": null, "bubbles": [{"text": "Mill Annex, bring the lanterns."}]}'
TWO = '{"no_response": false, "react": null, "bubbles": [{"text": "Mill Annex."}, {"text": "Bring the lanterns."}]}'
QUIET = '{"no_response": true, "react": null, "bubbles": []}'
REACT = '{"no_response": false, "react": "👍", "bubbles": []}'
PRIVATE = '{"private": true, "bubbles": [{"text": "Mill Annex, just between us."}]}'


async def ready(make_app, *contents):
    app = await layered_app(make_app, contents)
    for chat, title in ((OWNER, "Owner"), (GROUP, "Study Group")):
        await app.store.set_chat_auth_status(chat, "approved", title=title)
        await app.dispatch.presence.wake(chat, parse_habits(""))
    return app


def venue(app, **kw):
    return add(app.store, "topic", VENUE, override="any", **kw)


def uses(app, fact):
    return db.fact_row(app.store._conn, fact)["use_count"]


def log_rows(app, fact):
    return app.store._conn.execute("SELECT COUNT(*) FROM memory_fact_uses WHERE fact_id = ?", (fact,)).fetchone()[0]


def tidy(app):
    return tx(app.store, lambda c: demotion.tidy(c, 5000, datetime.now(timezone.utc)))


async def retry(app, times):
    for _ in range(times):
        app.dispatch.now.advance(minutes=2)
        await app.dispatch.tick()
        await drain_dispatch(app.dispatch)


async def test_one_question_whose_send_fails_twice_is_one_use_and_does_not_move_the_fact_up(make_app):
    app = await ready(make_app, REPLY, REPLY, REPLY, REPLY)
    fact = venue(app)
    attempts = send_fails(app, RuntimeError("network down"), RuntimeError("network down"), None)
    await _turn(app, OWNER, OWNER, 1, ASK)
    await retry(app, 2)
    assert len(attempts) == 3 and len(turn_requests(app)) == 3  # three notes built, one reply out
    assert sent_texts(app) == ["Mill Annex, bring the lanterns."]
    assert uses(app, fact) == 1 and log_rows(app, fact) == 1
    assert tidy(app)[2] == 0 and db.fact_row(app.store._conn, fact)["layer"] == "warm"


async def test_three_answered_questions_are_three_uses_and_still_move_the_fact_up(make_app):
    app = await ready(make_app, REPLY, REPLY, REPLY)
    fact = venue(app)
    for n, text in enumerate((ASK, "Is the lantern club at the annex again?", "Lantern club tonight, same place?"), 1):
        await _turn(app, OWNER, OWNER, n, text)
    assert len(sent_texts(app)) == 3
    assert uses(app, fact) == 3
    assert tidy(app)[2] == 1 and db.fact_row(app.store._conn, fact)["layer"] == "hot"


async def test_a_quiet_turn_or_a_reaction_alone_uses_nothing(make_app):
    app = await ready(make_app, QUIET, REACT)
    fact = venue(app)
    await _turn(app, OWNER, OWNER, 1, ASK)
    await _turn(app, OWNER, OWNER, 2, "Lantern club at Mill Annex, right?")
    assert sent_texts(app) == []
    assert uses(app, fact) == 0


async def test_a_reply_in_two_bubbles_is_one_use(make_app):
    app = await ready(make_app, TWO)
    fact = venue(app)
    await _turn(app, OWNER, OWNER, 1, ASK)
    assert sent_texts(app) == ["Mill Annex.", "Bring the lanterns."]
    assert uses(app, fact) == 1


async def test_a_crash_before_the_first_record_counts_once_when_the_resend_lands(make_app, monkeypatch):
    app = await ready(make_app, REPLY, REPLY)
    fact = venue(app)
    dies = DiesRecording(app, monkeypatch, 1)  # Telegram took it, the record failed
    await _turn(app, OWNER, OWNER, 1, ASK)
    assert uses(app, fact) == 0 and len(await app.store.pending_sends(OWNER)) == 1
    monkeypatch.setattr(app.store, "record_new_message", dies.real)
    restart(app, minutes=1)
    await app.dispatch.tick()
    assert sent_texts(app) == ["Mill Annex, bring the lanterns."] * 2 and len(turn_requests(app)) == 1
    assert uses(app, fact) == 1
    restart(app, minutes=1)
    await app.dispatch.tick()
    assert uses(app, fact) == 1


async def test_a_crash_on_the_second_bubble_counts_once_and_the_resend_adds_nothing(make_app, monkeypatch):
    app = await ready(make_app, TWO)
    fact = venue(app)
    dies = DiesRecording(app, monkeypatch, 2)
    await _turn(app, OWNER, OWNER, 1, ASK)
    assert uses(app, fact) == 1  # counted with the first, recorded message
    monkeypatch.setattr(app.store, "record_new_message", dies.real)
    restart(app, minutes=1)
    await app.dispatch.tick()
    assert sent_texts(app) == ["Mill Annex.", "Bring the lanterns.", "Bring the lanterns."]
    assert uses(app, fact) == 1 and log_rows(app, fact) == 1


async def test_a_cut_off_reply_counts_when_resent_and_not_when_given_up(make_app):
    app = await ready(make_app)
    fact = venue(app)
    carried = recall.Uses(((fact, db.fact_row(app.store._conn, fact)["content_hash"]),), "owner_dm", (OWNER,))
    await user_message(app, OWNER, 1, ASK)
    await app.store.begin_send(OWNER, None, 1, at=app.dispatch.now(), reply_json=dispatch_module._reply_json(
        Actions(bubbles=[Bubble(text="Mill Annex.")]), pac_turn=None, follow_ups=[], memory_check=None,
        memory_uses=carried,
    ))
    raw = (await app.store.pending_sends(OWNER))[0]["reply_json"]
    assert json.loads(raw)["memory_uses"] == {"facts": [[fact, carried.facts[0][1]]], "scope": "owner_dm",
                                              "people": [OWNER]}  # ids and versions, never the fact's words

    restart(app, minutes=11)  # too old to resend: given up, nothing reached the chat
    await app.dispatch.tick()
    assert sent_texts(app) == [] and uses(app, fact) == 0

    await user_message(app, OWNER, 2, ASK)
    await app.store.begin_send(OWNER, None, 2, at=app.dispatch.now(), reply_json=dispatch_module._reply_json(
        Actions(bubbles=[Bubble(text="Mill Annex.")]), pac_turn=None, follow_ups=[], memory_check=None,
        memory_uses=carried,
    ))
    await app.dispatch.tick()
    assert sent_texts(app) == ["Mill Annex."]
    assert uses(app, fact) == 1


async def test_a_stop_before_the_send_uses_nothing(make_app, monkeypatch):
    app = await ready(make_app, REPLY, REPLY)
    fact = venue(app)
    typing = asyncio.Event()

    async def hold(_seconds):
        typing.set()
        await asyncio.Future()

    monkeypatch.setattr(app, "sleep", hold)
    await handlers.handle_message(app, owner_message(app, 1, ASK))
    await asyncio.wait_for(typing.wait(), timeout=5)
    await app.dispatch.close()  # a shutdown cancels the turn before it committed to sending
    assert sent_texts(app) == [] and uses(app, fact) == 0


def _while_sending(app, change):
    """Run `change` on the store as the reply's first message leaves for Telegram."""
    real, done = app.bot.send_message, []

    async def send(chat_id, text, **kw):
        if not done:
            done.append(True)
            tx(app.store, change)
        return await real(chat_id, text, **kw)

    app.bot.send_message = send


async def test_a_fact_corrected_while_the_reply_is_on_its_way_is_not_counted(make_app):
    app = await ready(make_app, REPLY)
    fact = venue(app)

    def correct(conn):
        engine.open_unit(conn, "owner", "Venue update").correct(fact, "the lantern club meets at Ferry Loft")

    _while_sending(app, correct)
    await _turn(app, OWNER, OWNER, 1, ASK)
    assert sent_texts(app) == ["Mill Annex, bring the lanterns."]
    assert sum(r[0] for r in app.store._conn.execute("SELECT use_count FROM memory_facts")) == 0


async def test_a_fact_retired_while_the_reply_is_on_its_way_is_not_counted(make_app):
    app = await ready(make_app, REPLY)
    fact = venue(app)
    _while_sending(app, lambda conn: engine.open_unit(conn, "owner", "No longer true").retire(fact))
    await _turn(app, OWNER, OWNER, 1, ASK)
    assert sent_texts(app) == ["Mill Annex, bring the lanterns."]
    assert uses(app, fact) == 0 and log_rows(app, fact) == 0


async def test_a_fact_hidden_from_the_group_while_the_reply_is_on_its_way_is_not_counted(make_app):
    app = await ready(make_app, REPLY)
    fact = venue(app)
    _while_sending(app, lambda conn: engine.open_unit(conn, "owner", "Just me").set_visibility(fact, "owner_dm"))
    await _turn(app, GROUP, FRIEND, 1, ASK)
    assert sent_texts(app, GROUP) == ["Mill Annex, bring the lanterns."]
    assert uses(app, fact) == 0


async def test_a_private_answer_in_a_group_uses_nothing(make_app):
    app = await ready(make_app, PRIVATE)
    app.config = app.config.model_copy(update={"ephemeral_replies": True})
    fact = venue(app)
    await _turn(app, GROUP, OWNER, 1, ASK)
    [sent] = app.bot.of("send", GROUP)
    assert sent[3]["ephemeral_message_parameters"] is not None
    assert uses(app, fact) == 0


def test_count_uses_rechecks_audience_and_wording(make_app):
    store = make_app().store
    shared = add(store, "topic", VENUE, override="any")
    owner_only = add(store, "owner", "the owner keeps the lantern club keys")
    hashes = {i: db.fact_row(store._conn, i)["content_hash"] for i in (shared, owner_only)}
    group = recall.Uses(tuple(hashes.items()), "group", (FRIEND,))
    assert tx(store, lambda c: recall.count_uses(c, group, OWNER, GROUP)) == [shared]
    stale = recall.Uses(((shared, "not-this-version"),), "group", (FRIEND,))
    assert tx(store, lambda c: recall.count_uses(c, stale, OWNER, GROUP)) == []
    assert tx(store, lambda c: recall.count_uses(c, None, OWNER, GROUP)) == []
    assert recall.Uses.from_json(group.as_json()) == group
    assert recall.Uses.from_json(None) is None and recall.Uses.from_json({"facts": "x", "scope": 1}) is None


def test_building_the_note_writes_nothing(make_app):
    store = make_app().store
    fact = add(store, "topic", VENUE, override="any")
    block, found = recall._recall(store._conn, OWNER, "owner_dm", OWNER, [OWNER], [ASK], frozenset())
    assert "Mill Annex" in block and found is not None and [i for i, _ in found.facts] == [fact]
    assert db.fact_row(store._conn, fact)["use_count"] == 0


@pytest.mark.parametrize("with_text", [False, True])
async def test_only_a_delivered_voice_note_counts_and_text_and_voice_together_count_once(make_app, studio_server, with_text):
    reply = {"voice": "Mill Annex"}
    if with_text:
        reply["bubbles"] = ["Mill Annex."]
    app = await layered_app(make_app, (json.dumps(reply),))
    await studio_owner(app, studio_server)
    fact = venue(app)
    reached, release = hold_voice(app)
    await handlers.handle_message(app, owner_message(app, 1, ASK))
    try:
        await asyncio.wait_for(reached.wait(), timeout=5)
        await app.dispatch._wait_for_turns(OWNER)
        assert uses(app, fact) == int(with_text)
    finally:
        release.set()
        await drain_dispatch(app.dispatch)
    assert delivered_kinds(app) == (["send", "voice"] if with_text else ["voice"])
    assert uses(app, fact) == 1


@pytest.mark.parametrize("cut_at", [1, 2])
@pytest.mark.parametrize("withdraw", [False, True])
async def test_mid_reply_group_upgrade_counts_once(make_app, cut_at, withdraw):
    app = await ready(make_app, TWO)
    fact = venue(app)
    target = -10556
    send = app.bot.send_message

    async def upgrade(chat_id, text, **kw):
        if chat_id == GROUP and len(app.bot.of("send", GROUP)) == cut_at - 1:
            if withdraw:
                tx(app.store, lambda c: engine.open_unit(c, "owner", "Private").set_visibility(fact, "owner_dm"))
            raise TelegramMigrateToChat(
                method=SendMessage(chat_id=chat_id, text=text),
                message="Bad Request: group chat was upgraded to a supergroup chat",
                migrate_to_chat_id=target,
            )
        return await send(chat_id, text, **kw)

    app.bot.send_message = upgrade
    await _turn(app, GROUP, FRIEND, 1, ASK)
    assert len(app.bot.of("send", target)) == (0 if withdraw else 3 - cut_at)
    assert uses(app, fact) == int(not withdraw or cut_at == 2)


@pytest.mark.parametrize("change", ["correct", "hide", "unchanged"])
@pytest.mark.parametrize("query,layer", [(ASK, "warm"), ("Lantern?", "warm"), ("When?", "hot")])
async def test_restart_rechecks_the_facts_shown_to_a_group(make_app, query, layer, change):
    from test_memory_prompt import view

    app = await ready(make_app)
    fact = venue(app, layer=layer)
    await user_message(app, GROUP, 1, query)
    views = view(app.store, "group", GROUP, [FRIEND])
    note, carried = await recall.block_for_turn(app, GROUP, "group", [FRIEND], [query], views)
    assert fact in views.loaded or VENUE in note
    await app.store.begin_send(GROUP, None, 1, at=app.dispatch.now(), reply_json=dispatch_module._reply_json(
        Actions(bubbles=[Bubble(text="Mill Annex.")]), pac_turn=None, follow_ups=[], memory_check=None,
        memory_uses=carried,
    ))
    if change != "unchanged":
        with app.store._tx() as conn:
            unit = engine.open_unit(conn, "owner", "Update venue")
            if change == "hide":
                unit.set_visibility(fact, "owner_dm")
            else:
                unit.correct(fact, "The lantern club meets at Ferry Loft")
    restart(app, minutes=1)
    await app.dispatch.tick()
    assert sent_texts(app, GROUP) == (["Mill Annex."] if change == "unchanged" else [])
    assert uses(app, fact) == int(change == "unchanged" and query == ASK)
    assert not await app.store.pending_sends(GROUP)


@pytest.mark.parametrize("word,plural", [("box", "boxes"), ("berry", "berries"), ("glass", "glasses")])
async def test_a_plural_match_counts_on_delivery(make_app, word, plural):
    app = await ready(make_app, REPLY)
    fact = add(app.store, "topic", f"{word} storage", override="any")
    await _turn(app, OWNER, OWNER, 1, f"{plural} storage?")
    assert sent_texts(app)
    assert uses(app, fact) == log_rows(app, fact) == 1
