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
import re
from typing import TYPE_CHECKING

from dom.models import IncomingMessage
from dom.notice import send_notice
from dom.secret_patterns import API_KEY, BASIC_AUTH, BEARER_TOKEN, CREDENTIAL_FIELD, TELEGRAM_BOT_TOKEN
from dom.tracer import REDACTED, Secrets, instance_secrets, secret_forms

if TYPE_CHECKING:
    from dom.telegram.handlers import App

log = logging.getLogger(__name__)
NOTICE = "That looked like a key, so I didn't read or keep it."  # a notice's lead holds 60 characters
CARD_FAILED = "The secure card didn't send. It waits under Waiting in the dashboard."  # a detail line holds 80
CARD_LABEL = "Key or token you pasted"
# A notice's detail line holds 80 characters (`notice.DETAIL_LIMIT`), so the card says it short: the notice above is its lead.
CARD_REASON = {True: "Not read or kept, and your message is removed. Enter it here to save it.",
               False: "Not read or kept. Please delete your message. Enter it here to save it."}


JWT = re.compile(r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}", re.ASCII)
PRIVATE_KEY = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.DOTALL)
# A value under a name that says it is a credential, quoted or not: `OPENAI_API_KEY=…`, `PASSWORD=…`, `api_key=…` in a
# query string (to its `&`), `api_token: …` in YAML, `"refresh_token": "…"` in JSON, an `X-Api-Key: …` header. The name
# is one of key, token, secret or password, alone or after a prefix that ends in `_` or `-` (or is upper case, as in
# `APIKEY`), so `monkey=…` is not one. A bare `key:` is left: "the key: …" is ordinary talk.
ENV_ASSIGNMENT = re.compile(
    r"(?<![A-Za-z0-9_-])(?!key\"?[ \t]*:)"
    r"((?:[a-z0-9_-]*[_-]|(?-i:[A-Z0-9]+))?(?:key|token|secret|passw(?:or)?d)\"?[ \t]*[=:][ \t]*)"
    r"(\"[^\"\r\n]+\"|'[^'\r\n]+'|[^\s\"'&]+)", re.ASCII | re.IGNORECASE,
)
# The password in a URL's user part: `postgres://user:…@host`. Always a credential, whatever it looks like.
URL_PASSWORD = re.compile(r"(?<=://)([^\s:/?#@]*:)([^\s/?#@]+)(?=@)", re.ASCII)
_WORDS = re.compile(r"[^\s;,\"']+")


def _credential_like(value: str) -> bool:
    """Whether `value` holds a word that could be a credential: 12 or more characters with a digit in them."""
    return any(len(word) >= 12 and any(char.isdigit() for char in word) for word in _WORDS.findall(value))


def mask(text: str, secrets: Secrets) -> tuple[str, int]:
    """`text` with each credential in it replaced by `[redacted]`, and how many there were. Only what is surely a
    credential: see the module's note on looks-like-one words. Short instance secrets (`secrets.short`) are not
    masked: a port or a flag value would blank out ordinary words."""
    count = 0
    for form in sorted({form for secret in secrets.long for form in secret_forms(secret)}, key=len, reverse=True):
        if form in text:
            count += text.count(form)
            text = text.replace(form, REDACTED)

    def sub(pattern: re.Pattern, replace, text: str) -> str:
        nonlocal count
        text, found = pattern.subn(replace, text)
        count += found
        return text

    def gated(group: int, rebuild):
        """A match is replaced only when its value looks like a credential; otherwise it is left as written."""
        def replace(match: re.Match) -> str:
            nonlocal count
            if not _credential_like(match.group(group)):
                return match.group(0)
            count += 1
            return rebuild(match)
        return replace

    for pattern in (PRIVATE_KEY, JWT, API_KEY, TELEGRAM_BOT_TOKEN):
        text = sub(pattern, REDACTED, text)
    for pattern in (BEARER_TOKEN, BASIC_AUTH):
        text = pattern.sub(gated(1, lambda match: match.group(0).replace(match.group(1), REDACTED)), text)
    text = sub(URL_PASSWORD, lambda match: match.group(1) + REDACTED, text)
    text = ENV_ASSIGNMENT.sub(gated(2, lambda match: match.group(1) + (
        f"{match.group(2)[0]}{REDACTED}{match.group(2)[0]}" if match.group(2)[0] in "\"'" else REDACTED
    )), text)
    text = CREDENTIAL_FIELD.sub(gated(3, lambda match: match.group(1) + match.group(2) + (
        f'"{REDACTED}"' if match.group(3).startswith('"') else REDACTED
    )), text)
    return text, count


async def masked(app: App, text: str) -> tuple[str, int]:
    """`mask` with this instance's own secrets, for a caller that has only text. Reads `.env`, off the event loop."""
    try:
        secrets = await asyncio.to_thread(instance_secrets, app.config)
    except Exception as exc:  # an unreadable .env must not lose the message: the shapes are still masked
        log.warning("could not read this instance's secrets for masking: %s", type(exc).__name__)
        secrets = Secrets()
    return mask(text, secrets)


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
