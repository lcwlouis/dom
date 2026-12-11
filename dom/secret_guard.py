"""A key or token pasted into a chat is never read, kept or remembered.

`screen` takes a message as Telegram delivered it, before anything stores it. It masks the credential shapes in
`dom/secret_patterns.py` (provider keys, bot tokens, bearer-style and basic-auth values, `Authorization:`-style header
lines), private-key blocks, JWTs, `NAME_KEY=value`-style lines, passwords in URLs and every long secret value of this
instance (in each encoding the tracer knows), in every chat. `dom.dispatch` and `dom.native_media` mask what the media
model says a photo, a voice note or a clip holds the same way, before it is kept. The pasted value is dropped at once: not logged, stored,
indexed, traced or held.

A masked value must look like a credential, because it is masked in the middle of ordinary talk and, in the owner's DM,
costs the owner their message: "a basic overview" and "the Authorization: header is missing" are left alone. A
bearer-style, basic-auth, header or `NAME_KEY=` value counts only when it has a word of 12 or more characters with a
digit in it; a URL's password always counts. A password in a sentence has no shape and is not caught; the rule for
the model stays that it never asks for one.

In the owner's DM the message is also deleted, and the owner is sent the secure entry card for the secret they meant to
share (or, when no card can be made, a short notice). A failure of the delete or of the card never unmasks the message, and a card that cannot be sent after the delete is
said in the notice (the request waits in the dashboard).

Where it goes, in `dom/telegram/handlers.py`: `msg = await secret_guard.screen(app, msg)` right after `to_incoming(message)`
in `handle_message` and in `handle_edited_message`, before commands, the gate and the edit's record. A caller that has
only text (the dashboard's Talk box, `dom/talk.py`, which mirrors it to Telegram first) uses
`await secret_guard.masked(app, text)`.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import TYPE_CHECKING

from dom.models import IncomingMessage
from dom.notice import send_notice
from dom.secret_patterns import REDACTED, mask_shapes
from dom.tracer import Secrets, instance_secrets, secret_forms

if TYPE_CHECKING:
    from dom.telegram.handlers import App

log = logging.getLogger(__name__)
NOTICE = "That looked like a key, so I didn't read or keep it."  # a notice's lead holds 60 characters
CARD_FAILED = "The secure card didn't send. It waits under Waiting in the dashboard."  # a detail line holds 80
CARD_LABEL = "Key or token you pasted"
# A notice's detail line holds 80 characters (`notice.DETAIL_LIMIT`), so the card says it short: the notice above is its lead.
CARD_REASON = {True: "Not read or kept, and your message is removed. Enter it here to save it.",
               False: "Not read or kept. Please delete your message. Enter it here to save it."}



def mask(text: str, secrets: Secrets) -> tuple[str, int]:
    """`text` with each credential in it replaced by `[redacted]`, and how many there were: this instance's own long
    secrets in every encoding, then the shapes (`secret_patterns.mask_shapes`). Short instance secrets
    (`secrets.short`) are not masked: a port or a flag value would blank out ordinary words."""
    count = 0
    for form in sorted({form for secret in secrets.long for form in secret_forms(secret)}, key=len, reverse=True):
        if form in text:
            count += text.count(form)
            text = text.replace(form, REDACTED)
    text, found = mask_shapes(text)
    return text, count + found

async def _secrets(app: App) -> Secrets:
    """This instance's secrets. Reads `.env`, off the event loop."""
    try:
        return await asyncio.to_thread(instance_secrets, app.config)
    except Exception as exc:  # an unreadable .env must not lose the message: the shapes are still masked
        log.warning("could not read this instance's secrets for masking: %s", type(exc).__name__)
        return Secrets()


async def masked(app: App, text: str) -> tuple[str, int]:
    """`mask` with this instance's own secrets, for a caller that has only text."""
    return mask(text, await _secrets(app))


async def masker(app: App) -> Callable[[str], str]:
    """`mask` with this instance's own secrets read once, for a caller that masks many texts: the media descriptions
    of a chat window rendered into a prompt (`dom.store.store.render_chat_window`)."""
    secrets = await _secrets(app)
    return lambda text: mask(text, secrets)[0]


async def screen(app: App, msg: IncomingMessage) -> IncomingMessage:
    """`msg` as it may be stored: the same message when it holds nothing secret, else a copy with the values masked.
    In the owner's DM it also removes the message and offers the secure card (best effort, after the masking)."""
    if not msg.text:
        return msg
    text, count = await masked(app, msg.text)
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
    lines = ["Your message is removed." if gone else "Please delete your message."]
    try:
        if (await app.secret_requests.create(label=CARD_LABEL, reason=CARD_REASON[gone], target="secret"))["card_sent"]:
            return
        log.info("the secure card for a pasted secret could not be sent")
        lines.append(CARD_FAILED)  # the request waits in the dashboard, and the owner must know the card is not coming
    except ValueError as exc:  # recently dismissed, too many waiting, or no owner: say it plainly instead
        log.info("no secure card for a pasted secret: %s", exc)
    except Exception as exc:  # the message is gone: the owner is told, whatever failed (never log the exception's text)
        log.warning("could not make the secure card for a pasted secret: %s", type(exc).__name__)
    await send_notice(app, app.owner_id, NOTICE, lines)
