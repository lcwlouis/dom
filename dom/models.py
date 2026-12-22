"""Shared data models: chat scopes, stored messages, identities, incoming Telegram messages."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

Scope = Literal["owner_dm", "friend_dm", "group"]

# Values for messages.visibility_scope. Per-chat rows use f"chat:{chat_id}".
VISIBILITY_OWNER_PRIVATE = "owner_private"
VISIBILITY_PUBLIC = "global_public"

GENERATED_MEDIA = ("photo", "voice", "video_note", "special")  # what Dom makes himself (the studio, the media models)


def generated_media_kind(role: str, media_json: str | None) -> str | None:
    """The kind of media Dom made and sent in a message, if he did: its text holds the spoken script or the scene."""
    if role != "assistant" or not media_json:
        return None
    try:
        kind = json.loads(media_json).get("kind")
    except (ValueError, AttributeError):
        return None
    return kind if kind in GENERATED_MEDIA else None


def media_label(role: str, media_json: str | None) -> str | None:
    """How a message outside the owner's DM shows on the dashboard when Dom made media in it: only its kind
    (`[voice]`), never its script or scene. None for any other message, which shows its own text."""
    kind = generated_media_kind(role, media_json)
    return f"[{kind}]" if kind else None


class StoredMessage(BaseModel):
    id: int | None = None
    chat_id: str
    msg_id: int | None = None
    reply_to_msg_id: int | None = None
    thread_id: int | None = None
    sender_user_id: int | None = None
    sender_handle: str = ""
    sender_name: str = ""
    is_bot: bool = False
    role: Literal["user", "assistant", "system", "event"] = "user"  # event: a one-line note, never chat content
    visibility_scope: str
    text: str
    media_json: str | None = None
    is_edited: bool = False
    original_seen_before_edit: bool = Field(
        default=False,
        description=(
            "True ONLY if Dom was online and had already read this msg_id before the edit occurred. "
            "If edited while Dom was offline/unread, Dom only sees the final text with edited=True."
        ),
    )
    previous_seen_text: str | None = Field(
        default=None,
        description="Populated for the prompt only when original_seen_before_edit is True.",
    )
    is_deleted: bool = False
    created_at: str
    updated_at: str | None = None
    # "dashboard": typed on the dashboard's Talk page; None: typed in Telegram. On Dom's own messages, "artifact" or the
    # one reminder or goal it is about (dom.contextual.subject).
    origin: str | None = None
    authored: bool = False  # the owner's own words: from him, not forwarded, not from an inline bot (PAC §5.1)
    pac_seen: int = 0  # 0 no status, 1 composed under a status line, 2 that line was withdrawn (PAC §6.5)
    pac_heard: tuple[int, ...] = ()  # insert only: the heard rows a recipient reply was composed under
    forwarded: bool = False  # forwarded, via an inline bot or quoting another chat: not its sender's own words
    is_command: bool = False  # slash commands and their replies: shown in Talk/DM transcript, skipped by window/unread
    prompt_hidden: bool = False  # set by dom.window, never stored: one of Dom's older group messages left out of the prompt


class PersonIdentity(BaseModel):
    person_key: str
    telegram_user_id: int | None = None
    current_handle: str
    known_handles: list[str] = Field(default_factory=list)
    display_name: str
    preferred_name: str = ""
    profile_path: str
    relationship_tag: str = ""


class IncomingMessage(BaseModel):
    chat_id: int
    chat_type: Literal["private", "group", "supergroup"]
    chat_title: str
    msg_id: int
    sender_id: int
    sender_handle: str | None
    sender_name: str
    is_bot: bool
    text: str
    reply_to: int | None
    media: dict | None
    date: datetime
    thread_id: int | None = None  # forum topic to answer in
    mentions_owner: bool = False  # names the owner by handle, or replies to one of his messages
    replies_to_owner: bool = False  # the reply part alone: a reply to the owner's message that does not name him
    message_url: str | None = None
    forwarded: bool = False  # a forward, a reply quoting another chat or text from an inline bot: not the sender's words
