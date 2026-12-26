"""Turn-local conversation cues. No content extraction, saved state or permission decisions."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta, timezone

from dom.models import Scope, StoredMessage, VISIBILITY_OWNER_PRIVATE

_RECENT = timedelta(hours=2)
_ROWS = 12


def _visible(row: StoredMessage, chat_id: int, scope: Scope) -> bool:
    if row.chat_id != str(chat_id) or row.prompt_hidden or row.is_deleted or row.is_command:
        return False
    return row.visibility_scope == f"chat:{chat_id}" or (
        scope == "owner_dm" and row.visibility_scope == VISIBILITY_OWNER_PRIVATE
    )


def unanswered_opener(chat_id: int, scope: Scope, window: Sequence[StoredMessage], last_id: str | None) -> bool:
    """An intervening message from Dom doesn't answer his last opener. Use only the current main chat window.
    An Ask-first card can also leave the triggering user's id in this key. It isn't a delivered invitation."""
    if not last_id:
        return False
    for row in reversed(window):
        if row.thread_id is not None or not _visible(row, chat_id, scope):
            continue
        if row.role == "user" and not row.is_bot:
            return False
        if row.role == "assistant" and row.msg_id is not None and str(row.msg_id) == last_id:
            return True
    return False


def _recent(row: StoredMessage, now: datetime) -> bool:
    try:
        at = datetime.fromisoformat(row.created_at)
    except ValueError:
        return False
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    return timedelta() <= now - at <= _RECENT


def opener_cue(chat_id: int, scope: Scope, window: Sequence[StoredMessage], now: datetime) -> str:
    """Point the existing opener decision at the last DM exchange. Only the person can invite a return."""
    if scope == "group":
        return ""
    for row in reversed(window[-_ROWS:]):
        if row.role == "event":
            continue
        if (row.thread_id is not None or not _visible(row, chat_id, scope) or row.msg_id is None
                or row.forwarded or row.is_edited or not _recent(row, now)):
            return ""
        if row.role == "assistant":
            continue
        if row.role != "user" or row.is_bot or row.sender_user_id != chat_id:
            return ""
        return (
            f" Check their message {row.msg_id} for an explicitly invited follow-up that's still open. "
            "If they left a small, fun choice open, one specific question about how it turned out can be enough. "
            "Leave sensitive topics alone unless invited. Your own interest or their silence isn't an invitation."
        )
    return ""


def missing_owner_reply(chat_id: int, window: Sequence[StoredMessage], newest: StoredMessage,
                        now: datetime, trigger: int | None) -> bool:
    """A whole missing reply. Even one delivered bubble keeps the ordinary continuation path."""
    if trigger is None or newest.msg_id is None or newest.reply_to_msg_id not in (None, trigger):
        return False
    pair = [r for r in window[-_ROWS:] if r.thread_id == newest.thread_id and r.role != "event"][-2:]
    return [r.msg_id for r in pair] == [trigger, newest.msg_id] and all(
        r.role == "user" and r.sender_user_id == chat_id and r.authored and not r.is_edited
        and not r.is_bot and not r.forwarded and r.text and not r.media_json
        and _visible(r, chat_id, "owner_dm") and _recent(r, now) for r in pair
    )


def conversation_cue(
    chat_id: int, scope: Scope, window: Sequence[StoredMessage], newest: StoredMessage, now: datetime, *, work_open: bool,
    reply_gap: int | None = None,
) -> str:
    """Point to the last exchange with this speaker. Leave meaning, tone and whether to reply to the existing models.
    IDs only, so even quoted or untrusted chat text can't become instructions. A different speaker breaks the pair."""
    if (newest.role != "user" or newest.is_bot or newest.forwarded or newest.sender_user_id is None
            or newest.msg_id is None or not _visible(newest, chat_id, scope) or not _recent(newest, now)):
        return ""
    parts = []
    if work_open and scope == "owner_dm":
        parts.append(
            "If they switch to everyday chat, follow them without a status recap or a work aside. "
            "Answer work questions from actual records and honour promised updates when due."
        )
    prior = None
    previous_user = None
    for row in reversed(window[-_ROWS:]):
        if row.thread_id != newest.thread_id or not _visible(row, chat_id, scope) or row.role == "event":
            continue
        if not _recent(row, now) or row.msg_id is None:
            break
        if row.role == "assistant":
            if prior is None or row.msg_id == newest.reply_to_msg_id:
                prior = row
            continue
        if row.role != "user" or row.sender_user_id != newest.sender_user_id or row.forwarded or row.is_bot:
            prior = None
            break
        # Only the immediate follow-up qualifies. A partial reply can sit between the two messages.
        if reply_gap is not None and row.msg_id != newest.msg_id:
            # Telegram's Reply can point at the part that arrived instead of the user's original question.
            part_id = None
            if prior is not None and prior.reply_to_msg_id == reply_gap and not prior.is_edited and not prior.forwarded:
                part_id = prior.msg_id
            if (row.msg_id == reply_gap and not row.is_edited
                    and newest.reply_to_msg_id in (None, reply_gap, part_id)):
                if part_id is not None:
                    parts.append(f"Check what you already sent in your message {part_id}.")
                parts.append(
                    f"Your reply to message {reply_gap} may be missing or incomplete. If they follow up, "
                    "acknowledge the interruption briefly. Check receipts and never repeat an action just because "
                    "the reply was interrupted. If the result is missing, say you can't verify it and offer to check. "
                    "Never infer that you found nothing or that your notes are empty from a missing reply. "
                    "Don't assume they saw it or blame them. If they moved on, follow them."
                )
                return " ".join(parts)
            reply_gap = None
        if prior is None:  # the newest message and any preceding fragments of this same turn
            continue
        if row.is_edited:
            return " ".join(parts)
        previous_user = row.msg_id
        break
    # A DM opener can be the first visible message. In groups we need a speaker match either way.
    if (prior is not None and not prior.forwarded and not prior.is_edited
            and (previous_user is not None or scope != "group")
            and newest.reply_to_msg_id in (None, prior.msg_id, prior.reply_to_msg_id)
            and prior.reply_to_msg_id in (None, previous_user)):
        if previous_user is not None:
            parts.append(f"Check their message {previous_user} and your message {prior.msg_id} for a question you still owe.")
        parts.append(
            "If they pick up a thread, give a specific detail. If they leave an invitation hanging, let it rest. "
            "Keep a goodbye short, without another question. Don't repeat one you've already sent."
        )
    return " ".join(parts)
