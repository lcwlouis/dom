"""Side threads in Telegram (docs/superpowers/specs/2026-12-08-side-threads.md, "Telegram (PR B)"): `/side` as a reply
starts one from that message, as a reply chain or, with topic mode on in a private chat, as a topic; a later reply into
the chain joins it; a forum supergroup is told its topics are the way; a group's side thread reads its anchor through
the private-scope filter and its summary through the same fact filter as "elsewhere"."""

from __future__ import annotations

import json

from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import CreateForumTopic
from aiogram.types import Chat, ForumTopicCreated, Message, User

from dom import side_threads
from dom.models import StoredMessage
from dom.presence import parse_habits
from dom.telegram.handlers import handle_edited_message, handle_message
from tghelpers import BOT_USER, GROUP, NOW, OWNER, drain_dispatch, tg, turn_requests

SIDE = json.dumps({"bubbles": [{"text": "Rosa's does 8pm"}], "side_summary": "Rosa's at 8pm, Sam to confirm"})
MAIN = json.dumps({"bubbles": [{"text": "sure"}]})


async def _online(app, *chats):
    for chat in chats:
        await app.dispatch.presence.go_online(chat, parse_habits(""))


async def _record(app, chat_id: int, text: str, msg_id: int, *, role: str = "user", thread_id: int | None = None,
                  scope: str | None = None, media: dict | None = None) -> None:
    await app.store.record_new_message(StoredMessage(
        chat_id=str(chat_id), role=role, text=text, msg_id=msg_id, is_bot=role == "assistant", sender_name="Alex",
        thread_id=thread_id, created_at=app.dispatch.now().isoformat(),
        visibility_scope=scope or app.store.visibility_for(chat_id), media_json=json.dumps(media) if media else None,
    ))
    await app.store.mark_chat_read(chat_id, msg_id)


def _at(app, message: Message) -> Message:
    return message.model_copy(update={"date": app.dispatch.now()})


def _note(request: dict) -> str:
    parts = []
    for message in request["messages"]:
        content = message["content"]
        parts.extend([content] if isinstance(content, str) else [part.get("text", "") for part in content])
    return "\n".join(parts)


def _sends(app) -> list[tuple]:
    return [call for call in app.bot.calls if call[0] == "send"]


async def test_side_as_a_reply_starts_a_reply_chain_that_later_replies_join(make_app):
    app = make_app(contents=[SIDE, MAIN, MAIN])
    await _online(app, OWNER)
    await _record(app, OWNER, "where should we eat friday", 10)
    anchor = tg(OWNER, OWNER, "where should we eat friday", msg_id=10)
    await handle_message(app, _at(app, tg(OWNER, OWNER, "/side what about Rosa's", msg_id=20, reply_to=anchor)))
    await drain_dispatch(app.dispatch)

    [thread] = await side_threads.listed(app.store, OWNER)
    assert (thread["thread_id"], thread["kind"], thread["origin"]) == (-1, "replies", "telegram")
    assert thread["anchor_msg_id"] == 10 and thread["title"] == "where should we eat friday"
    started = await app.store.get_message(OWNER, 20)
    assert started.thread_id == -1 and started.text == "what about Rosa's" and not started.is_command
    [request] = turn_requests(app)
    assert "This is a side thread here" in _note(request)
    # Dom's first bubble replies to the message it answers, and Telegram never hears a thread id.
    [answer] = _sends(app)
    assert answer[3]["reply_parameters"].message_id == 20 and answer[3].get("message_thread_id") is None
    assert (await side_threads.find(app.store, OWNER, -1)).summary == "Rosa's at 8pm, Sam to confirm"

    # A reply to Dom's answer joins the thread; a message replying to nothing is in the main chat.
    doms = await side_threads.newest_message(app.store, OWNER, -1)
    dom_msg = Message(message_id=doms, date=NOW, chat=Chat(id=OWNER, type="private"), from_user=BOT_USER, text="Rosa's does 8pm")
    app.dispatch.now.advance(minutes=1)
    await handle_message(app, _at(app, tg(OWNER, OWNER, "book it", msg_id=21, reply_to=dom_msg)))
    await drain_dispatch(app.dispatch)
    app.dispatch.now.advance(minutes=1)
    await handle_message(app, _at(app, tg(OWNER, OWNER, "and the dentist?", msg_id=22)))
    await drain_dispatch(app.dispatch)
    assert (await app.store.get_message(OWNER, 21)).thread_id == -1
    assert (await app.store.get_message(OWNER, 22)).thread_id is None
    # A reply to a main-chat message stays in the main chat too.
    app.dispatch.now.advance(minutes=1)
    await handle_message(app, _at(app, tg(OWNER, OWNER, "yes that", msg_id=23, reply_to=anchor)))
    await drain_dispatch(app.dispatch)
    assert (await app.store.get_message(OWNER, 23)).thread_id is None


async def test_side_needs_a_reply_and_a_forum_is_told_topics_are_the_way(make_app):
    app = make_app()
    await app.store.set_chat_auth_status(GROUP, "approved", title="Crew")
    await _online(app, OWNER, GROUP)
    await handle_message(app, _at(app, tg(OWNER, OWNER, "/side", msg_id=5)))
    await drain_dispatch(app.dispatch)
    [explained] = _sends(app)
    assert "Reply to a message with /side" in explained[2] and explained[1] == OWNER

    forum = Chat(id=GROUP, type="supergroup", title="Crew", is_forum=True)
    anchor = Message(message_id=40, date=NOW, chat=forum, from_user=User(id=222, is_bot=False, first_name="Fran"), text="hi")
    side = Message(
        message_id=41, date=app.dispatch.now(), chat=forum, text="/side", reply_to_message=anchor,
        from_user=User(id=222, is_bot=False, first_name="Fran"),
    )
    await handle_message(app, side)
    await drain_dispatch(app.dispatch)
    refused = _sends(app)[-1]
    assert refused[1] == GROUP and "topic" in refused[2].lower()
    assert refused[3]["reply_parameters"].message_id == 41
    assert await side_threads.listed(app.store, GROUP) == [] and await side_threads.listed(app.store, OWNER) == []
    assert turn_requests(app) == []


async def test_with_topic_mode_on_side_opens_a_topic_named_after_the_message(make_app):
    app = make_app(contents=[SIDE])
    app.bot_topics = True
    await _online(app, OWNER)
    await _record(app, OWNER, "where should we eat friday", 10)
    anchor = tg(OWNER, OWNER, "where should we eat friday", msg_id=10)
    await handle_message(app, _at(app, tg(OWNER, OWNER, "/side what about Rosa's", msg_id=20, reply_to=anchor)))
    await drain_dispatch(app.dispatch)

    [topic] = [call for call in app.bot.calls if call[0] == "topic"]
    assert topic[1] == OWNER and topic[2] == "where should we eat friday"
    [thread] = await side_threads.listed(app.store, OWNER)
    topic_id = thread["thread_id"]
    assert topic_id > 0 and thread["kind"] == "topic" and thread["anchor_msg_id"] == 10
    quote, answer = _sends(app)
    assert quote[3]["message_thread_id"] == topic_id and "where should we eat friday" in quote[2]
    assert answer[3]["message_thread_id"] == topic_id and answer[2] == "Rosa's does 8pm"
    assert (await app.store.get_message(OWNER, 20)).thread_id == topic_id


async def test_when_telegram_refuses_the_topic_side_falls_back_to_a_reply_chain(make_app):
    app = make_app(contents=[SIDE])
    app.bot_topics = True
    app.bot.topic_error = TelegramBadRequest(CreateForumTopic(chat_id=OWNER, name="x"), "topics are off")
    await _online(app, OWNER)
    await _record(app, OWNER, "where should we eat friday", 10)
    anchor = tg(OWNER, OWNER, "where should we eat friday", msg_id=10)
    await handle_message(app, _at(app, tg(OWNER, OWNER, "/side hmm", msg_id=20, reply_to=anchor)))
    await drain_dispatch(app.dispatch)
    [thread] = await side_threads.listed(app.store, OWNER)
    assert thread["thread_id"] == -1 and thread["kind"] == "replies"


async def test_a_topic_opened_in_a_private_chat_is_a_side_thread(make_app):
    app = make_app(contents=[MAIN])
    await _online(app, OWNER)
    chat = Chat(id=OWNER, type="private")
    owner = User(id=OWNER, is_bot=False, first_name="Owner")
    created = Message(
        message_id=50, date=NOW, chat=chat, from_user=owner, message_thread_id=50,
        forum_topic_created=ForumTopicCreated(name="Trip to Bali", icon_color=0x6FB9F0),
    )
    await handle_message(app, created)
    inside = Message(
        message_id=51, date=app.dispatch.now(), chat=chat, from_user=owner, text="flights?", message_thread_id=50,
        is_topic_message=True, reply_to_message=created,
    )
    await handle_message(app, inside)
    await drain_dispatch(app.dispatch)
    [thread] = await side_threads.listed(app.store, OWNER)
    assert (thread["thread_id"], thread["kind"], thread["title"]) == (50, "topic", "Trip to Bali")
    assert thread["anchor_msg_id"] is None and thread["origin"] == "telegram"
    [request] = turn_requests(app)
    assert "This is a side thread here" in _note(request)
    [answer] = _sends(app)
    assert answer[3]["message_thread_id"] == 50


async def test_a_groups_side_thread_reads_its_anchor_through_the_private_scope_filter(make_app):
    app = make_app()
    await app.store.set_chat_auth_status(GROUP, "approved", title="Crew")
    await _record(app, GROUP, "the owner's private aside", 30, scope="owner_private")
    thread = await side_threads.start(app.store, GROUP, await app.store.get_message(GROUP, 30), "telegram")
    assert thread.title == "Side thread"
    assert "private aside" not in (await side_threads.thread_note(app.store, thread)).text
    # In the owner's own DM, his private scope is his chat's own.
    await _record(app, OWNER, "my private aside", 31)
    mine = await side_threads.start(app.store, OWNER, await app.store.get_message(OWNER, 31), "telegram")
    assert mine.title == "my private aside"


async def test_a_thread_is_never_named_after_the_script_of_media_dom_made(make_app):
    app = make_app()
    await _record(app, GROUP, "[voice] the whole script he read out", 30, role="assistant",
                  media={"kind": "voice", "made": {"seconds": 3}})
    thread = await side_threads.start(app.store, GROUP, await app.store.get_message(GROUP, 30), "telegram")
    assert "script" not in thread.title and thread.title == "Side thread on a voice note"


async def test_a_groups_side_summary_passes_the_elsewhere_fact_filter(make_app):
    quoting = json.dumps({
        "bubbles": [{"text": "ok"}], "side_summary": "we will meet at the old harbour cafe on friday",
    })
    app = make_app(contents=[quoting])
    await app.store.set_chat_auth_status(GROUP, "approved", title="Crew")
    await _online(app, GROUP)
    await _record(app, GROUP, "who's in for friday", 30)
    anchor = tg(GROUP, text="who's in for friday", msg_id=30)
    side = tg(GROUP, text="/side we will meet at the old harbour cafe on friday", msg_id=31, reply_to=anchor)
    await handle_message(app, _at(app, side))
    await drain_dispatch(app.dispatch)
    assert turn_requests(app)
    [thread] = await side_threads.listed(app.store, GROUP)
    assert thread["thread_id"] == -1 and thread["summary"] is None  # it quoted the chat word for word


async def test_the_dashboard_writes_into_a_dm_topic_with_its_thread_id(make_app):
    from dom import talk

    app = make_app(contents=[MAIN])
    await side_threads.create(app.store, OWNER, title="Trip", origin="telegram", thread_id=50)
    outcome = await talk.send_from_dashboard(app, "and hotels?", thread=50)
    mirror = next(call for call in _sends(app) if call[2].startswith("🖥"))
    assert mirror[3]["message_thread_id"] == 50 and outcome.thread == 50
    assert (await app.store.get_message(OWNER, outcome.msg_id)).thread_id == 50


async def test_media_dom_sent_before_made_was_recorded_is_never_named_after_its_script(make_app):
    # Rows from before 26 Nov, or whose keep() failed, have no "made" key: the kind alone says Dom made it.
    app = make_app()
    for msg_id, (kind, name) in enumerate((("voice", "voice note"), ("video_note", "video note"), ("photo", "photo")), 30):
        await _record(app, GROUP, f"[{kind}] the whole script he read out", msg_id, role="assistant", media={"kind": kind})
        anchor = await app.store.get_message(GROUP, msg_id)
        assert side_threads.anchor_title(app.store, GROUP, anchor) == f"Side thread on a {name}"
        assert side_threads.quoted(anchor) == f"(a {name})"


async def test_a_replayed_side_update_starts_one_thread(make_app):
    app = make_app(contents=[SIDE, MAIN])
    await _online(app, OWNER)
    await _record(app, OWNER, "where should we eat friday", 10)
    anchor = tg(OWNER, OWNER, "where should we eat friday", msg_id=10)
    update = _at(app, tg(OWNER, OWNER, "/side what about Rosa's", msg_id=20, reply_to=anchor))
    await handle_message(app, update)
    await drain_dispatch(app.dispatch)
    await handle_message(app, update)
    await drain_dispatch(app.dispatch)
    assert [thread["thread_id"] for thread in await side_threads.listed(app.store, OWNER)] == [-1]


async def test_editing_a_side_message_keeps_its_thread_and_drops_the_command(make_app):
    app = make_app(contents=[SIDE, MAIN, MAIN])
    await _online(app, OWNER)
    await _record(app, OWNER, "where should we eat friday", 10)
    anchor = tg(OWNER, OWNER, "where should we eat friday", msg_id=10)
    side = _at(app, tg(OWNER, OWNER, "/side what about Rosa's", msg_id=20, reply_to=anchor))
    await handle_message(app, side)
    await drain_dispatch(app.dispatch)
    await handle_edited_message(app, side)  # nothing changed: not an edit
    unchanged = await app.store.get_message(OWNER, 20)
    assert unchanged.text == "what about Rosa's" and not unchanged.is_edited
    await handle_edited_message(app, side.model_copy(update={"text": "/side what about Luigi's"}))
    edited = await app.store.get_message(OWNER, 20)
    assert (edited.text, edited.thread_id, edited.is_edited) == ("what about Luigi's", -1, True)


async def test_editing_a_refused_side_never_puts_it_in_the_main_chat(make_app):
    app = make_app()
    await app.store.set_chat_auth_status(GROUP, "approved", title="Crew")
    await _online(app, OWNER, GROUP)
    no_reply = _at(app, tg(OWNER, OWNER, "/side hmm", msg_id=5))
    gone = _at(app, tg(OWNER, OWNER, "/side hmm", msg_id=6, reply_to=tg(OWNER, OWNER, "lost", msg_id=4)))
    forum = Chat(id=GROUP, type="supergroup", title="Crew", is_forum=True)
    fran = User(id=222, is_bot=False, first_name="Fran")
    in_forum = Message(
        message_id=41, date=app.dispatch.now(), chat=forum, text="/side hmm", from_user=fran,
        reply_to_message=Message(message_id=40, date=NOW, chat=forum, from_user=fran, text="hi"),
    )
    for refused in (no_reply, gone, in_forum):
        await handle_message(app, refused)
        await handle_edited_message(app, refused.model_copy(update={"text": "/side hmm, and more"}))
        await drain_dispatch(app.dispatch)
        assert await app.store.get_message(refused.chat.id, refused.message_id) is None
    assert turn_requests(app) == []


async def test_a_bare_side_in_a_reply_chain_records_nothing_and_starts_no_turn(make_app):
    app = make_app(contents=[MAIN])
    await _online(app, OWNER)
    await _record(app, OWNER, "where should we eat friday", 10)
    anchor = tg(OWNER, OWNER, "where should we eat friday", msg_id=10)
    await handle_message(app, _at(app, tg(OWNER, OWNER, "/side", msg_id=20, reply_to=anchor)))
    await drain_dispatch(app.dispatch)
    assert await app.store.get_message(OWNER, 20) is None
    assert turn_requests(app) == []
