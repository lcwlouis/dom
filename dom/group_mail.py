"""An authenticated group request can initiate a private, read-only Gmail lookup.

The group turn never runs. Only a checked time fact can leave the owner's DM, via
a normal cross-chat approval or, on an explicit instruction, a cancellable preview. The card carries an opaque reference,
not the email or a transferable grant. Losing the process loses the permission.
"""
from __future__ import annotations

import asyncio
import logging
import re
import secrets
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions, Message

from dom import google_tools, mail_facts
from dom.desktop.tools import untrusted
from dom.google import FOREGROUND_SECONDS, GoogleError, Ticket
from dom.models import IncomingMessage
from dom.telegram import executor

if TYPE_CHECKING:
    from dom.telegram.handlers import App

log = logging.getLogger("dom.group_mail")
FRESH = timedelta(minutes=5)
LIFETIME = timedelta(hours=2)
MAX_MATCHES = 3


class Withdrawn(Exception):
    """The owner, request, chat, grant, or linked account changed."""


@dataclass(frozen=True)
class Lookup:
    owner: int
    chat: int
    thread: int | None
    msg_id: int
    origin: str
    expires: datetime
    ticket: Ticket
    revocations: int
    require_tap: asyncio.Event = field(default_factory=asyncio.Event, repr=False, compare=False)


@dataclass(frozen=True)
class Grant:
    lookup: Lookup
    text: str
    automatic: bool
    mail_id: str  # for an owner-only link to the source; never persisted on the proposal


def source_button(mail_id: str, label: str = "Open email") -> InlineKeyboardButton:
    return InlineKeyboardButton(text=label, url=f"https://mail.google.com/mail/#all/{mail_id}")


def intent(app: App, raw: Message, msg: IncomingMessage) -> mail_facts.Request | None:
    """Use Telegram identity and the current message, never a name, forwarded sender or stored history."""
    if (
        app.config.owner_group_mail == "off" or app.owner_id is None
        or not raw.from_user or raw.from_user.is_bot or raw.sender_chat or raw.via_bot
        or raw.from_user.id != app.owner_id or msg.sender_id != app.owner_id or app.store.owner_id != app.owner_id
        or msg.chat_id >= 0 or raw.chat.id != msg.chat_id or raw.chat.type not in ("group", "supergroup")
        or raw.message_id != msg.msg_id or msg.msg_id <= 0 or msg.forwarded or raw.forward_origin
        or raw.quote or raw.external_reply or raw.edit_date or raw.is_automatic_forward
        or raw.business_connection_id or raw.sender_business_bot or msg.media or not raw.text or raw.text != msg.text
        or any(e.type in ("blockquote", "expandable_blockquote", "pre", "code", "text_link") for e in raw.entities or ())
        or msg.thread_id is not None and msg.thread_id <= 0
        or abs(app.dispatch.now() - msg.date) > FRESH
    ):
        return None
    handle = (app.bot_username or "").lstrip("@")
    address = rf"@{re.escape(handle)}|" if handle else ""
    call = re.match(rf"^\s*(?:hey\s+)?(?:{address}dom(?:inic)?)\b[\s,:!]+", msg.text, re.I)
    reply = raw.reply_to_message
    if call:
        words = msg.text[call.end():]
    elif reply and reply.from_user and reply.from_user.id == app.bot_id and reply.sender_chat is None:
        words = msg.text
    else:
        return None
    return mail_facts.request(words)


class GroupMail:
    def __init__(self, app: App):
        self.app = app
        self.grants: dict[str, Grant] = {}
        self._active: dict[tuple[int, int], Lookup] = {}

    def revoke(self) -> None:
        """A permission change cannot revive a previous request if the owner switches it back later."""
        self._active.clear()
        self.grants.clear()
        self.app.dispatch.cross_chat.wake()

    def edited(self, chat: int, msg_id: int) -> None:
        """Invalidate even a command edit that the normal edit handler ignores."""
        active = self._active.pop((chat, msg_id), None)
        keys = [k for k, g in self.grants.items() if (g.lookup.chat, g.lookup.msg_id) == (chat, msg_id)]
        for key in keys:
            del self.grants[key]
        if active or keys:
            self.app.dispatch.cross_chat.wake()

    def owner_spoke(self, msg: IncomingMessage) -> None:
        """A later word from the owner in this topic can withdraw or correct the request."""
        if msg.chat_id >= 0 or msg.sender_id != self.app.owner_id or msg.forwarded or msg.is_bot:
            return

        def later(lookup: Lookup) -> bool:
            return (msg.chat_id, msg.thread_id) == (lookup.chat, lookup.thread) and msg.msg_id > lookup.msg_id

        retract = re.search(
            r"\b(?:stop|cancel|(?<!can't )(?<!can’t )(?<!cannot )wait|hold (?:on|off)|never ?mind|"
            r"(?:don['’]?t|do not)(?! forget\b)|private(?:ly)?|wrong (?:one|time)|"
            r"forget (?:it|that)|just me|keep (?:it|that) (?:here|to yourself))\b", msg.text or "", re.I,
        )
        for lookup in (*self._active.values(), *(grant.lookup for grant in self.grants.values())):
            if later(lookup):
                # Ordinary conversation suppresses an automatic send. A private
                # card still requires the owner's fresh approval of that exact line.
                lookup.require_tap.set()
                if retract:
                    self.edited(lookup.chat, lookup.msg_id)
                self.app.dispatch.cross_chat.wake()

    async def start(self, msg: IncomingMessage, origin: str, request: mail_facts.Request) -> None:
        """Called under the chat ingest lock after recording the request. No network I/O here."""
        app = self.app
        now = app.dispatch.now()
        lookup = Lookup(msg.sender_id, msg.chat_id, msg.thread_id, msg.msg_id, origin, now + LIFETIME,
                        await app.google.ticket("gmail_read"), app.store.chat_revocations(msg.chat_id))
        self.grants = {k: g for k, g in self.grants.items() if g.lookup.expires > now}
        self._active[msg.chat_id, msg.msg_id] = lookup
        app.dispatch._spawn(self._run(lookup, request), committed=True)

    async def _check(self, lookup: Lookup, *, mail: bool = True) -> None:
        app = self.app
        row = await app.store.get_message(lookup.chat, lookup.msg_id)
        if (
            row is None or row.origin != lookup.origin or not row.is_command or row.role != "user"
            or row.sender_user_id != lookup.owner or row.is_edited or row.thread_id != lookup.thread
            or not await app.store.is_chat_approved(lookup.chat) or not await app.store.is_chat_approved(lookup.owner)
            or mail and await app.google.permits(lookup.ticket)
            or app.owner_id != lookup.owner or app.store.owner_id != lookup.owner
            or app.store.chat_revocations(lookup.chat) != lookup.revocations
            or app.config.owner_group_mail == "off" or app.dispatch.now() >= lookup.expires
        ):
            raise Withdrawn

    async def grant_for(self, row: dict, key: object) -> Lookup | None:
        """Recheck the exact, single-use card just before every send, including a Telegram retry."""
        grant = self.grants.get(key) if isinstance(key, str) else None
        if (
            grant is None or row["source_chat_id"] != grant.lookup.owner or row["target_chat_id"] != grant.lookup.chat
            or row["text"] != grant.text or row["kind"] != "message"
        ):
            return None
        try:
            await self._check(grant.lookup)
        except Withdrawn:
            return None
        config = self.app.config
        if config.owner_group_mail not in ("preview", "requested") or self.grants.get(key) is not grant:
            return None
        if row["send_after"] is not None and not (
            grant.automatic and not grant.lookup.require_tap.is_set()
            and config.owner_group_mail == "requested" and config.cross_chat_auto_send
        ):
            return None
        return grant.lookup

    def card_source(self, body: dict) -> list[InlineKeyboardButton]:
        grant = self.grants.get(body["mail_grant"])
        return [source_button(grant.mail_id)] if grant is not None else []

    async def current_card(self, body: dict) -> bool:
        row = await self.app.store.cross_chat_item(body["item_id"])
        return bool(
            row and row["status"] in ("queued", "awaiting_approval")
            and row["text"] == body["text"] and await self.grant_for(row, body["mail_grant"])
        )

    async def authorize_card(self, body: dict) -> None:
        """The private preview itself must not reach a replacement owner, even on a flood-wait retry."""
        if not await self.current_card(body):
            raise Withdrawn

    async def _run(self, lookup: Lookup, request: mail_facts.Request) -> None:
        app, g = self.app, self.app.google
        key = lookup.chat, lookup.msg_id

        async def authorize(*, mail: bool = True) -> None:
            await self._check(lookup, mail=mail)
            if self._active.get(key) is not lookup:
                raise Withdrawn

        async def dm(text: str, ids: tuple[str, ...] = (), *, mail: bool = True) -> None:
            async def allowed() -> None:
                await authorize(mail=mail)

            keyboard = InlineKeyboardMarkup(inline_keyboard=[
                [source_button(mail_id, "Open email" if len(ids) == 1 else f"Open email {index}")]
                for index, mail_id in enumerate(ids, 1)
            ]) if ids else None
            await executor.send_text(
                app.bot, lookup.owner, text, sleep=app.sleep, literal=True, reply_markup=keyboard,
                link_preview_options=LinkPreviewOptions(is_disabled=True), authorize_message=allowed,
            )
            await allowed()
            await app.store.record_owner_event("Private mail lookup from a group. " + untrusted(text))

        try:
            await authorize(mail=False)
            if not request.query:
                await dm("Which email should I look for? Include a subject or sender in your request.", mail=False)
                return
            if not await g.available("gmail_read"):
                await dm("I couldn't check your email. Gmail reading needs to be connected and on.", mail=False)
                return
            try:
                matches = []
                unresolved = False
                ticket = replace(lookup.ticket, before_read=authorize)
                with g.budget(FOREGROUND_SECONDS):
                    await authorize()
                    ids, more = await google_tools.mail_ids(g, request.query, MAX_MATCHES, ticket=ticket)
                    for mail_id in ids:
                        await authorize()
                        document = await google_tools.mail_document(g, mail_id, ticket=ticket, max_bytes=2_000_000)
                        if document.get("id") != mail_id or {"DRAFT", "TRASH", "SPAM"}.intersection(document.get("labelIds", ())):
                            more = True
                            continue
                        text = google_tools.mail_time_text(document)
                        subject = google_tools._headers(document).get("subject", "")
                        facts = [answer for field in ([request.field] if request.field else ("checkin", "boarding", "departure"))
                                 if (answer := mail_facts.fact(field, subject, text))]
                        verified = len(facts) == 1 and mail_facts.verified(request, document, text, facts[0], app.dispatch.now())
                        if not facts and mail_facts.possibly_relevant(request.field, subject, text):
                            unresolved = True
                        matches.append((mail_id, facts, verified))
            except (GoogleError, ValueError, TypeError):
                await dm("I couldn't finish checking Gmail. I haven't shared anything.")
                return
            await authorize()
            if not matches:
                await dm("I couldn't find a matching email to read. Try a more specific subject or sender.")
                return
            links = tuple(mail_id for mail_id, _, _ in matches)
            candidates = [entry for entry in matches if entry[1]]
            if more or len(matches) > 1 and (unresolved or len(candidates) != 1):
                lines = [f"{i}. {' '.join(facts) or 'No clear time found.'}" for i, (_, facts, _) in enumerate(matches, 1)]
                await dm("Several possible matches. I haven't shared anything.\n" + "\n".join(lines), links)
                return
            source_id, facts, verified = (candidates or matches)[0]
            if not facts:
                await dm("I found the email. I couldn't pin down a single time from it, so I've kept it private.", links)
                return
            if request.preview and len(facts) == 1 and app.config.owner_group_mail in ("preview", "requested"):
                automatic = (
                    verified and len(matches) == 1 and not lookup.require_tap.is_set()
                    and app.config.owner_group_mail == "requested"
                )
                token = secrets.token_urlsafe(18)
                self.grants[token] = Grant(lookup, facts[0], automatic, source_id)
                try:
                    await app.dispatch.cross_chat.file_mail_fact(lookup.owner, lookup.chat, facts[0], token, automatic=automatic)
                except ValueError:
                    self.grants.pop(token, None)
                    await dm("I couldn't offer this to the group. The email says:\n" + facts[0], links)
                return
            await dm("The email says:\n" + "\n".join(facts), links)
        except Withdrawn:
            return
        except Exception as exc:
            # Gmail responses, query text and Telegram error bodies are private too.
            log.warning("private group lookup stopped (%s)", type(exc).__name__)
        finally:
            if self._active.get(key) is lookup:
                del self._active[key]
