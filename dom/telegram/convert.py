"""aiogram Message -> IncomingMessage."""

from __future__ import annotations

from typing import Literal

from aiogram.types import Message

from dom.media import DEFAULT_MIME
from dom.models import IncomingMessage

_MEDIA_KINDS = ("photo", "voice", "video", "video_note", "audio", "animation", "sticker", "document")


def _media(message: Message) -> dict | None:
    for kind in _MEDIA_KINDS:
        value = getattr(message, kind, None)
        if not value:
            continue
        item = value
        if kind == "photo":
            item = max(value, key=lambda photo: (photo.width * photo.height, photo.file_size or 0))
        mime = getattr(item, "mime_type", None) or DEFAULT_MIME.get(kind, "application/octet-stream")
        media = {"kind": kind, "file_id": item.file_id, "file_size": item.file_size, "mime": mime}
        if kind == "document":
            media["name"] = item.file_name  # kept so a landed document keeps its own name (dom/workspace.py)
        if kind in ("video", "video_note", "animation") and getattr(item, "duration", None) is not None:
            media["duration"] = item.duration  # seconds, for sampling frames when ffmpeg can't tell
        if kind == "sticker":
            if item.is_animated:
                media["mime"] = "application/x-tgsticker"
            elif item.is_video:
                media["mime"] = "video/webm"
            if (item.is_animated or item.is_video) and item.thumbnail:
                media["preview_file_id"] = item.thumbnail.file_id
            media["emoji"] = item.emoji
            media["unique_id"] = item.file_unique_id  # the same sticker across bots: finds its known description
            if item.set_name:
                media["set_name"] = item.set_name  # the set's short name: the turn reads which pack it came from
        return media
    return None


def _content_text(message: Message) -> str:
    """A text line for a message whose content is not text or a file (a shared place, contact, poll or dice roll), so it
    reaches Dom as what it is instead of an empty message."""
    if (venue := message.venue) is not None:
        where = venue.location
        return f"[venue: {venue.title}, {venue.address} ({where.latitude:.5f}, {where.longitude:.5f})]"
    if (location := message.location) is not None:
        live = " (live)" if location.live_period else ""
        return f"[location{live}: {location.latitude:.5f}, {location.longitude:.5f}]"
    if (contact := message.contact) is not None:
        name = " ".join(part for part in (contact.first_name, contact.last_name) if part)
        return f"[contact: {name}, {contact.phone_number}]"
    if (poll := message.poll) is not None:
        options = " / ".join(option.text for option in poll.options)
        return f"[{'quiz' if poll.type == 'quiz' else 'poll'}: {poll.question} Options: {options}]"
    if (dice := message.dice) is not None:
        return f"[dice {dice.emoji}: {dice.value}]"
    return ""


def owner_call(message: Message, owner_id: int, owner_handle: str) -> Literal["mention", "reply"] | None:
    """How a group message calls on the owner: it names him (by his handle, or a text mention), it only replies to one
    of his messages, or neither (None)."""
    if (
        message.chat.type not in ("group", "supergroup") or message.sender_chat is not None
        or message.from_user is None or message.from_user.is_bot or message.from_user.id == owner_id
    ):
        return None
    body = message.text or message.caption or ""
    for entity in message.entities or message.caption_entities or ():
        if entity.type == "text_mention" and entity.user and entity.user.id == owner_id:
            return "mention"
        if entity.type == "mention" and owner_handle and entity.extract_from(body).casefold() == owner_handle.casefold():
            return "mention"
    reply = message.reply_to_message
    # In a forum, Telegram makes every plain topic message a "reply" to the topic's creation notice: not a reply.
    if reply and (reply.forum_topic_created is not None or (
        message.is_topic_message and reply.message_id == message.message_thread_id
    )):
        reply = None
    if reply and reply.sender_chat is None and reply.from_user and reply.from_user.id == owner_id:
        return "reply"
    return None


def mentions_owner(message: Message, owner_id: int, owner_handle: str) -> bool:
    return owner_call(message, owner_id, owner_handle) is not None


def to_incoming(
    message: Message, *, owner_id: int | None = None, owner_handle: str = "",
) -> IncomingMessage:
    user = message.from_user
    chat = message.chat
    if message.sender_chat is not None:  # sent on behalf of a chat (anonymous admin, channel post)
        # Telegram still fills from_user with a placeholder bot: ignore it.
        sender = message.sender_chat
        sender_id, sender_name, username, is_bot = sender.id, sender.title or "", None, False
    elif user is not None:
        sender_id, sender_name, username, is_bot = user.id, user.full_name, user.username, user.is_bot
    else:
        sender_id, sender_name, username, is_bot = chat.id, chat.title or "", None, False
    call = owner_call(message, owner_id, owner_handle) if owner_id is not None else None
    return IncomingMessage(
        chat_id=chat.id,
        chat_type=chat.type,
        chat_title=chat.title or "",
        msg_id=message.message_id,
        sender_id=sender_id,
        sender_handle=f"@{username}" if username else None,
        sender_name=sender_name,
        is_bot=is_bot,
        text=message.text or message.caption or _content_text(message),
        reply_to=message.reply_to_message.message_id if message.reply_to_message else None,
        media=_media(message),
        date=message.date,
        thread_id=message.message_thread_id if message.is_topic_message else None,
        mentions_owner=call is not None,
        replies_to_owner=call == "reply",
        message_url=message.get_url(include_thread_id=True) if owner_id is not None else None,
        forwarded=(
            message.forward_origin is not None or message.via_bot is not None or message.external_reply is not None
        ),
        quoted=message.quote is not None or any(
            entity.type in ("blockquote", "expandable_blockquote")
            for entity in message.entities or message.caption_entities or ()
        ),
    )
