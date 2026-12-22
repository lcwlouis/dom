"""The dashboard's Talk page: the owner writes to Dom from the dashboard, in the same conversation as the owner DM.

A message typed there goes to the owner DM as a silent mirror bubble from the bot ("🖥 <text>"), so it has a real
Telegram message id (the window, read marks and restarts all order by it) and the Telegram side reads as one
conversation. A photo goes as a photo, and a file as a document: it is kept in the workspace the way a document sent
in Telegram is (dom/workspace.py), from the bytes the page sent, before the message is recorded. It is then recorded as the owner's own message, with `origin = 'dashboard'`, through the same path as
Telegram ingress, and from there the turn is an ordinary owner-DM turn. Bots never receive their own messages as
updates, so the mirror is never ingested twice. Dom's replies already go to Telegram and into `messages`, which the page
polls.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING

from aiogram.types import BufferedInputFile, ReplyParameters

from dom import artifacts, secret_guard, side_threads, workspace
from dom.models import IncomingMessage
from dom.telegram.convert import _media
from dom.telegram.executor import insert_command_reply, retry_telegram, send_text

if TYPE_CHECKING:
    from dom.telegram.handlers import App

log = logging.getLogger("dom.talk")

ORIGIN = "dashboard"
MIRROR = "🖥"  # what the Telegram side shows before a message typed on the dashboard
MAX_TEXT = 4000  # under Telegram's 4096 for a message and 1024 for a caption, once the glyph is added
MAX_CAPTION = 1000
MAX_PHOTO_BYTES = 8_000_000
MAX_FILE_BYTES = workspace.MAX_FILE_BYTES  # the same as a document sent in Telegram
PHOTO_TYPES = {"image/jpeg": "photo.jpg", "image/png": "photo.png", "image/webp": "photo.webp"}


def _sent_at(app: App, sent) -> datetime:
    date = getattr(sent, "date", None)
    if not isinstance(date, datetime):
        return app.dispatch.now()
    return date if date.tzinfo else date.replace(tzinfo=timezone.utc)


class TalkRefused(ValueError):
    """The message can't be sent as asked; the text says why, for the owner."""


class TalkNotFound(TalkRefused):
    """The side thread, or the message to start one from, isn't in the owner's DM."""


@dataclass(frozen=True)
class SendOutcome:
    msg_id: int
    command: bool = False
    thread: int | None = None  # the side thread it went to


async def first_reply(app: App, owner_id: int, anchor: int, request_id: str) -> SendOutcome | None:
    """A receipt identifies one send, even when several threads start from the same message."""
    saved = await app.store.kv_get(f"side_reply:{owner_id}:{anchor}:{request_id}")
    if saved is None:
        return None
    msg_id, thread = json.loads(saved)
    return SendOutcome(msg_id, thread=thread)


async def _side_target(
    app: App, owner_id: int, thread: int | None, side_from: int | None,
) -> tuple[side_threads.SideThread | None, object | None, int | None]:
    """Where a side-thread message goes: `(thread, anchor, reply_to)`. An existing thread replies to its newest
    message; a new one (`side_from`) to the message it starts from, which must be one of the DM's main chat."""
    if thread is not None and side_from is not None:
        raise TalkRefused("Write in a side thread, or start one from a message: not both.")
    if thread is not None:
        found = await side_threads.find(app.store, owner_id, thread)
        if found is None:
            raise TalkNotFound("That side thread isn't in your DM.")
        newest = await side_threads.newest_message(app.store, owner_id, thread)
        return found, None, newest if newest is not None else found.anchor_msg_id
    if side_from is not None:
        anchor = await app.store.get_message(owner_id, side_from)
        if anchor is None or anchor.is_deleted or anchor.role not in ("user", "assistant") or anchor.thread_id is not None:
            raise TalkNotFound("That message isn't in your DM's main chat.")
        return None, anchor, side_from
    return None, None, None


def check(text: str, photo: bytes | None, mime: str | None, document: bytes | None = None) -> str:
    text = text.strip()
    if not text and photo is None and document is None:
        raise TalkRefused("Write something first.")
    if photo is not None and document is not None:
        raise TalkRefused("Send a photo or a file, one at a time.")
    if document is not None:
        if not document:
            raise TalkRefused("That file is empty.")
        if len(document) > MAX_FILE_BYTES:
            raise TalkRefused(f"That file is over {MAX_FILE_BYTES // 1_000_000} MB.")
        if len(text) > MAX_CAPTION:
            raise TalkRefused(f"A file's caption can be {MAX_CAPTION} characters at most.")
    elif photo is not None:
        if mime not in PHOTO_TYPES:
            raise TalkRefused("Send a JPEG, PNG or WebP photo.")
        if len(photo) > MAX_PHOTO_BYTES:
            raise TalkRefused("That photo is over 8 MB.")
        if len(text) > MAX_CAPTION:
            raise TalkRefused(f"A photo's caption can be {MAX_CAPTION} characters at most.")
    elif len(text) > MAX_TEXT:
        raise TalkRefused(f"A message can be {MAX_TEXT} characters at most.")
    return text


async def _fallback_ordinary_message(
    app: App, row_id: int, msg: IncomingMessage, *, document: bytes | None, name: str | None,
) -> None:
    """If a plugin command stopped being approved between lookup and run, process it as an ordinary message."""
    from dom.telegram.handlers import _desktop_command, stage_desktop_document

    if document is not None:
        if app.config.desktop_mode != "off" and _desktop_command(msg.text, app.bot_username):
            try:
                staged = await stage_desktop_document(app, name, document)
                if msg.media is not None:
                    msg.media = {**msg.media, "desktop_inbox": staged}
            except ValueError as error:
                log.warning("could not stage a desktop document (%s)", error)
        if (fields := await workspace.document_fields(app, msg, data=document)) is not None:
            msg.media = {**msg.media, **fields}
    media_json = json.dumps({"description": None, **msg.media}) if msg.media else None
    await app.store.promote_command_to_message(row_id, media_json=media_json)
    app.active_context.owner_message(row_id, msg)
    if msg.media is not None:
        app.dispatch.describe_media(msg)
    app.dispatch.notify(msg)


async def _run_dashboard_command(
    app: App, row_id: int, msg: IncomingMessage, *, photo: bytes | None, document: bytes | None, name: str | None,
) -> None:
    from dom.telegram.handlers import handle_command

    owner_id = msg.chat_id
    try:
        handled = await handle_command(
            app,
            msg,
            owner_dm=True,
            document=(name or "import.txt", document) if document is not None else None,
            has_attachment=photo is not None or document is not None,
            from_talk=True,
            command_msg_id=msg.msg_id,
        )
        if not handled:
            await _fallback_ordinary_message(app, row_id, msg, document=document, name=name)
    except Exception:
        log.warning("dashboard command %s failed", msg.text.split()[0], exc_info=True)
        reply = "That command didn't finish: check the logs and try again."
        try:
            await send_text(app.bot, owner_id, reply, sleep=app.sleep)
        except Exception:
            log.warning("could not send dashboard command failure to Telegram", exc_info=True)
        try:
            await insert_command_reply(app, owner_id, msg.msg_id, reply, None, app.dispatch.now().isoformat())
        except Exception:
            log.exception("could not record dashboard command failure in the transcript")
    finally:
        app.talk_commands_running = max(0, app.talk_commands_running - 1)


async def send_from_dashboard(
    app: App, text: str, *, photo: bytes | None = None, mime: str | None = None, document: bytes | None = None,
    name: str | None = None, thread: int | None = None, side_from: int | None = None,
    request_id: str | None = None, artifact_id: str | None = None, artifact_version: int | None = None,
) -> SendOutcome:
    """Mirror the message into the owner DM, then start known commands in the background or record it as the owner's
    and wake the dispatcher. Returns its Telegram message id and whether it ran as a command. Holds the owner DM's
    ingest lock throughout the mirror and recording, as Telegram ingress does, so a message typed in Telegram at the
    same moment is recorded strictly before or after this one. With `thread` it goes to that side thread, and with
    `side_from` it starts one from that message (dom.side_threads): either way the mirror replies in the chain."""
    from dom.telegram.handlers import (
        _desktop_command,
        is_known_owner_command,
        record_command_message,
        record_incoming,
        stage_desktop_document,
    )

    owner_id = app.owner_id
    if owner_id is None:
        raise TalkRefused("Claim Dom in Telegram first.")
    text, _ = await secret_guard.masked(app, check(text, photo, mime, document))  # a pasted key goes nowhere, Telegram included
    mirror = f"{MIRROR} {text}" if text else MIRROR
    sided = thread is not None or side_from is not None
    if sided and await is_known_owner_command(app, text):
        raise TalkRefused("Commands go in the main chat.")
    if artifact_id is not None or artifact_version is not None:
        if (not artifact_id or not artifact_version or side_from is not None or not text
                or await is_known_owner_command(app, text)):
            raise TalkRefused("Select a draft and send a message in its original conversation.")
        doc = await artifacts.get(app.store, owner_id, artifact_id, artifact_version)
        if doc["thread_id"] != thread:
            raise TalkNotFound("This draft is in a different conversation.")
        if doc["current_version"] != artifact_version:
            raise artifacts.ArtifactError(409, "Open the latest version before requesting an edit.")
    row_id = 0
    async with app.ingest_locks[owner_id]:
        side, anchor, reply_to = await _side_target(app, owner_id, thread, side_from)
        if side_from is not None and request_id:
            previous = await first_reply(app, owner_id, side_from, request_id)
            if previous is not None:
                return previous
        options: dict = {"disable_notification": True}
        if reply_to is not None and reply_to > 0:
            options["reply_parameters"] = ReplyParameters(message_id=reply_to, allow_sending_without_reply=True)
        if side is not None and (topic := side_threads.telegram_thread(side.thread_id)) is not None:
            options["message_thread_id"] = topic  # a topic of the DM (Telegram's own thread)
        if photo is not None:
            upload = BufferedInputFile(photo, PHOTO_TYPES[mime or "image/jpeg"])
            sent = await retry_telegram(
                lambda: app.bot.send_photo(owner_id, upload, caption=mirror, **options), sleep=app.sleep,
            )
        elif document is not None:
            upload = BufferedInputFile(document, workspace.safe_name(name))
            sent = await retry_telegram(
                lambda: app.bot.send_document(
                    owner_id, upload, caption=mirror,
                    disable_content_type_detection=True,  # stays a document, so it lands in the workspace
                    **options,
                ),
                sleep=app.sleep,
            )
        else:
            sent = await retry_telegram(
                lambda: app.bot.send_message(owner_id, mirror, **options), sleep=app.sleep,
            )
        if anchor is not None:  # the thread exists once Telegram took its first message
            side = await side_threads.start(app.store, owner_id, anchor, ORIGIN)
            if request_id:
                # Telegram accepted this reply. Save only ids under the ingest lock
                # before any later recording or dispatch error can cause a retry.
                await app.store.kv_set(f"side_reply:{owner_id}:{side_from}:{request_id}",
                                       json.dumps([sent.message_id, side.thread_id]))
        if artifact_id is not None:
            try:
                await artifacts.select_version(app.store, owner_id, sent.message_id, artifact_id, artifact_version)
            except artifacts.ArtifactError as exc:
                if exc.status != 404:
                    raise
                # Deleted during the mirror. Record the accepted message with its
                # original origin so a missing selection cannot target another draft.
                log.info("draft deleted during dashboard send (message %s)", sent.message_id)
        person = await app.store.resolve_person(owner_id, None, "")
        msg = IncomingMessage(
            chat_id=owner_id, chat_type="private", chat_title="", msg_id=sent.message_id, sender_id=owner_id,
            sender_handle=person.current_handle or None, sender_name=person.display_name or "",
            is_bot=False, text=text, reply_to=reply_to if side is not None else None,
            media=_media(sent) if photo is not None or document is not None else None,
            date=_sent_at(app, sent), thread_id=side.thread_id if side is not None else None,
        )
        is_command = not sided and await is_known_owner_command(app, msg.text)
        if is_command:
            row_id = await record_command_message(app, msg, msg_id=sent.message_id, origin=ORIGIN)
        else:
            if document is not None:
                if app.config.desktop_mode != "off" and _desktop_command(msg.text, app.bot_username):
                    try:
                        staged = await stage_desktop_document(app, name, document)
                        if msg.media is not None:
                            msg.media = {**msg.media, "desktop_inbox": staged}
                    except ValueError as error:
                        log.warning("could not stage a desktop document (%s)", error)
                # Kept from the bytes in hand, so the dispatcher has nothing to download and the turn reads where it is.
                if (fields := await workspace.document_fields(app, msg, data=document)) is not None:
                    msg.media = {**msg.media, **fields}
            await record_incoming(app, msg, origin="dashboard-artifact" if artifact_id else ORIGIN)
    if is_command:
        app.talk_commands_running += 1
        app.dispatch._spawn(
            _run_dashboard_command(app, row_id, msg, photo=photo, document=document, name=name),
            committed=True,
        )
    log.info("owner wrote from the dashboard (message %s, command=%s)", sent.message_id, is_command)
    return SendOutcome(msg_id=sent.message_id, command=is_command, thread=side.thread_id if side is not None else None)
