"""Side threads in Telegram (docs/superpowers/specs/2026-12-08-side-threads.md, "Telegram (PR B)"): which side thread
an incoming message belongs to, and `/side`.

- A reply to a message in a reply chain joins that chain; anything else stays where Telegram put it.
- A topic in a private chat (topic mode on) is a side thread of that chat, named after the topic.
- `/side` as a reply starts a side thread from the message it replies to: a reply chain, or in a private chat with
  topic mode on a topic Dom opens and quotes the message in. A forum supergroup is told its topics are the way.

Starting one is not an answer from Dom: the message joins the thread and the turn that follows decides, by the chat's
usual rules, whether he says anything. Everything here runs under the chat's ingest lock, before the message is
recorded.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from aiogram.exceptions import TelegramAPIError
from aiogram.types import Message, ReplyParameters

from dom import side_threads
from dom.models import IncomingMessage
from dom.telegram.executor import retry_telegram, send_text

if TYPE_CHECKING:
    from dom.telegram.handlers import App

log = logging.getLogger(__name__)

ORIGIN = "telegram"
COMMAND = "/side"
HOW = "Reply to a message with /side (and what you want to say) to start a side thread from it."
FORUM = "This group has topics: start a topic for a side conversation here."
IN_TOPIC = "This topic is a side thread already: just carry on here."
GONE = "I can't find that message any more: reply to a newer one with /side."
TOPIC_NAME_CHARS = 128  # Telegram's limit on a topic's name


def _rest(text: str) -> str:
    parts = text.split(None, 1)
    return parts[1].strip() if len(parts) > 1 else ""


async def route(app: App, message: Message, msg: IncomingMessage, *, side: bool) -> IncomingMessage | None:
    """`msg` with the side thread it belongs to, or None when there is nothing to record (a topic's creation notice, or
    a `/side` already answered). `side` is whether it is a `/side` to act on: one in a chat Dom answers in now."""
    private = msg.chat_type == "private"
    if private and message.forum_topic_created is not None:
        await _topic(app, msg.chat_id, message.message_thread_id or msg.msg_id, message.forum_topic_created.name)
        return None
    if private and msg.thread_id is not None:
        reply = message.reply_to_message
        created = reply.forum_topic_created if reply is not None else None
        await _topic(app, msg.chat_id, msg.thread_id, created.name if created is not None else None)
        if side:
            await _answer(app, msg, IN_TOPIC)
            return None
        return msg
    if side:
        if await app.store.has_message(msg.chat_id, msg.msg_id):
            return None  # Telegram delivered it again: it started its thread the first time
        return await _start(app, message, msg)
    if msg.thread_id is None and (chain := await side_threads.joined(app.store, msg.chat_id, msg.reply_to)) is not None:
        return msg.model_copy(update={"thread_id": chain})
    return msg


async def _topic(app: App, chat_id: int, thread_id: int, name: str | None) -> None:
    """A private chat's topic is one of its side threads; one Dom already knows stays as it is."""
    if await side_threads.find(app.store, chat_id, thread_id) is None:
        await side_threads.create(app.store, chat_id, title=name or "Topic", origin=ORIGIN, thread_id=thread_id)


async def _start(app: App, message: Message, msg: IncomingMessage) -> IncomingMessage | None:
    if message.chat.is_forum or msg.thread_id is not None:
        await _answer(app, msg, FORUM)  # Dom doesn't open topics in other people's groups
        return None
    if msg.reply_to is None:
        await _answer(app, msg, HOW)
        return None
    anchor = side_threads.readable(app.store, msg.chat_id, await app.store.get_message(msg.chat_id, msg.reply_to))
    if anchor is None:
        await _answer(app, msg, GONE)
        return None
    text = _rest(msg.text)
    if msg.chat_type == "private" and app.bot_topics and anchor.thread_id is None:
        topic = await _open_topic(app, msg.chat_id, anchor)
        if topic is not None:
            # The /side message itself stays in the main chat in Telegram; what it says goes on in the topic.
            return msg.model_copy(update={"thread_id": topic.thread_id, "text": text}) if text else None
    if not text:  # a reply chain goes on from what the /side says: a bare one has nothing to start it with
        await _answer(app, msg, HOW)
        return None
    if anchor.thread_id is not None:  # a message already in a side thread: this one joins it
        return msg.model_copy(update={"thread_id": anchor.thread_id, "text": text})
    thread = await side_threads.start(app.store, msg.chat_id, anchor, ORIGIN)
    return msg.model_copy(update={"thread_id": thread.thread_id, "text": text})


async def edited(app: App, msg: IncomingMessage) -> IncomingMessage | None:
    """An edit of a `/side` message as it is stored, or None to ignore it: one that went into a side thread says what
    follows the command, and a refused one (never recorded) doesn't turn into a main-chat message."""
    stored = await app.store.get_message(msg.chat_id, msg.msg_id)
    if stored is None:
        return None
    if stored.thread_id is None:
        return msg
    text = _rest(msg.text)
    return msg.model_copy(update={"text": text}) if text else None


async def _open_topic(app: App, chat_id: int, anchor) -> side_threads.SideThread | None:
    """A topic of this private chat named after `anchor`, with the message quoted in it; None if Telegram refused it
    (topic mode was turned off, say), and the side thread is a reply chain instead."""
    title = side_threads.anchor_title(app.store, chat_id, anchor)
    try:
        created = await retry_telegram(
            lambda: app.bot.create_forum_topic(chat_id, name=title[:TOPIC_NAME_CHARS]), sleep=app.sleep,
        )
    except TelegramAPIError as error:
        log.warning("could not open a topic in chat %s (%s)", chat_id, type(error).__name__)
        return None
    thread = await side_threads.start(app.store, chat_id, anchor, ORIGIN, title=title, thread_id=created.message_thread_id)
    try:
        await send_text(app.bot, chat_id, f"↳ {side_threads.quoted(anchor)}", literal=True, sleep=app.sleep,
                        message_thread_id=thread.thread_id)
    except TelegramAPIError as error:
        log.warning("could not quote the message in the new topic in chat %s (%s)", chat_id, type(error).__name__)
    return thread


async def _answer(app: App, msg: IncomingMessage, text: str) -> None:
    try:
        await send_text(
            app.bot, msg.chat_id, text, sleep=app.sleep,
            reply_parameters=ReplyParameters(message_id=msg.msg_id, allow_sending_without_reply=True),
            message_thread_id=side_threads.telegram_thread(msg.thread_id),
        )
    except TelegramAPIError as error:
        log.warning("could not answer /side in chat %s (%s)", msg.chat_id, type(error).__name__)
