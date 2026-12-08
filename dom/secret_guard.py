"""A key or token pasted into a chat is never read, kept or remembered.

`screen` takes a message as Telegram delivered it, before anything stores it. It masks every credential shape the
tracer already redacts (provider keys, bot tokens, bearer-style and basic-auth values, `Authorization:`-style header
lines) and every secret value of this instance, in every chat and every encoding the tracer knows. The pasted value
is dropped at once: it is not logged, stored, indexed, traced or held for later. A password in a sentence has no shape and is not
caught; the rule for the model stays that it never asks for one.

In the owner's DM the message is also deleted, and the owner is sent the secure entry card for the secret they meant to
share (or, when no card can be made, a short notice). A failure of the delete or of the card never unmasks the message.

The caller passes only messages that arrived through Telegram (a deletion needs a real message id). The hook belongs
at the head of `handlers._record`, before `record_new_message`, for new messages, edits and captions alike.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

from dom.models import IncomingMessage
from dom.notice import send_notice
from dom.tracer import Secrets, instance_secrets, redact_counted

if TYPE_CHECKING:
    from dom.telegram.handlers import App

log = logging.getLogger(__name__)
NOTICE = "That looked like a key, so I didn't read or keep it."  # a notice's lead holds 60 characters
CARD_LABEL = "Key or token you pasted"
# A notice's detail line holds 80 characters (`notice.DETAIL_LIMIT`), so the card says it short: the notice above is its lead.
CARD_REASON = {True: "Not read or kept, and your message is removed. Enter it here to save it.",
               False: "Not read or kept. Please delete your message. Enter it here to save it."}


def mask(text: str, secrets: Secrets) -> tuple[str, int]:
    """`text` with every credential shape and every one of `secrets` replaced by `[redacted]`, and how many were."""
    return redact_counted(text, secrets)


async def screen(app: App, msg: IncomingMessage) -> IncomingMessage:
    """`msg` as it may be stored: the same message when it holds nothing secret, else a copy with the values masked.
    In the owner's DM it also removes the message and offers the secure card (best effort, after the masking)."""
    if not msg.text:
        return msg
    secrets = await asyncio.to_thread(instance_secrets, app.config)  # reads .env
    text, count = mask(msg.text, secrets)
    if not count:
        return msg
    log.info("masked %d secret-shaped value(s) in message %s of chat %s", count, msg.msg_id, msg.chat_id)
    if msg.chat_type == "private" and msg.chat_id == app.owner_id and not msg.is_bot:
        try:
            await _offer(app, msg)
        except Exception as exc:  # the masked text is what matters; never log the exception's text
            log.warning("could not answer a pasted secret: %s", type(exc).__name__)
    return msg.model_copy(update={"text": text})


async def _offer(app: App, msg: IncomingMessage) -> None:
    from dom.telegram.executor import retry_telegram  # imported here: the executor's own imports reach modules that send notices

    try:
        await retry_telegram(lambda: app.bot.delete_message(msg.chat_id, msg.msg_id), sleep=app.sleep)
        gone = True
    except Exception as exc:
        log.info("could not delete a pasted secret: %s", type(exc).__name__)
        gone = False
    try:
        await app.secret_requests.create(label=CARD_LABEL, reason=CARD_REASON[gone], target="secret")
    except ValueError as exc:  # recently dismissed, too many waiting, or no owner: say it plainly instead
        log.info("no secure card for a pasted secret: %s", exc)
        await send_notice(app, app.owner_id, NOTICE, ["Your message is removed." if gone else "Please delete your message."])
