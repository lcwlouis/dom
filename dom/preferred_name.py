"""Set the name a person goes by in the People list and on note chips: an owner-only change.

Who may run it is decided by the server, never by a note or a prompt:

- **Dashboard.** The route sits behind the dashboard's auth, same-origin and JSON checks (dom/web/api_memory.py), so the
  request itself is the owner's, and it runs at once.
- **Owner DM.** Dom's tool call changes nothing. It files a confirm card in the owner's DM that names the person and
  the exact new name; only the owner's tap on that card performs it (`NameCards.tap`, checked in code: the owner's user
  ID, his DM, that card's own message, and a single-use token bound to that person and name that expires with the
  card). Whatever led Dom to the call, the owner's words, a forward, a quote, a note, a website, a search or a tool
  result, can at most produce a card.

Dom's own rewrites of what he remembers still go through the approval flow (dom/memory_edit.py); this is not one: it
changes a label, not a remembered fact.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import secrets
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from dom.telegram import cards, owner
from dom.telegram.executor import send_text
from dom.tools import Tool, TurnCtx

if TYPE_CHECKING:
    from dom.telegram.handlers import App

log = logging.getLogger(__name__)

MAX_NAME = 40  # characters of a preferred name
CALLBACK = "pname"  # `pname:yes:<token>` / `pname:no:<token>`
CARD_HOURS = 48  # a card's lifetime when menu cards are set to stay until closed (menu_card_minutes = 0)


class OpError(Exception):
    """A refusal or failure with a sentence the owner can read, and the HTTP status the dashboard answers with."""

    def __init__(self, message: str, status: int = 422):
        super().__init__(message)
        self.status = status


# The owner plainly asking for a name change, in his DM: "call me Lou", "call Robin Rob from now on", "my name is Sam
# now". Narrow on purpose (a turn that matches must call set_preferred_name or is put back once): "call me later",
# "call me when you're free" and "call me back" are not names.
_NOT_A_NAME = r"(?:later|back|tomorrow|tonight|soon|now|when|if|after|before|at|on|in|maybe|again|sometime|anytime)\b"
_ASKS_FOR_A_NAME = re.compile(
    r"^\W*(?:(?:ok|okay|so|hey|pls|please|actually|no|i\s+mean|just)\W+)*(?:"
    r"call\s+me\s+(?!" + _NOT_A_NAME + r")[\w'’.-]+"
    r"|call\s+(?!me\b|you\b|him\b|her\b|them\b|it\b)[\w'’.-]+(?:\s+[\w'’.-]+)?\s+(?:as\s+)?[\w'’.-]+\s+(?:from\s+now\s+on|going\s+forward|moving\s+forward|instead)"
    r"|my\s+name\s+is\s+[\w'’.-]+\s+now"
    r")",
    re.IGNORECASE,
)
NAME_REQUEST = (
    "The owner asked to change a name. Only set_preferred_name changes it: call it now (leave `person` out for the "
    "owner), then answer with ONLY the JSON object described in the instructions, saying you've sent him the card."
)


def asks_for_a_name(text: str) -> bool:
    """Whether the owner's message plainly asks to change his or someone's name (see _ASKS_FOR_A_NAME)."""
    return bool(_ASKS_FOR_A_NAME.search(text or ""))


def clean_preferred_name(value: object) -> str:
    """One printable line the People list can show: no braces (tag syntax) or angle brackets (markup)."""
    name = unicodedata.normalize("NFC", value).strip() if isinstance(value, str) else ""
    if not name or len(name) > MAX_NAME or not name.isprintable() or re.search(r"[{}<>]", name):
        raise OpError(f"A preferred name is 1 to {MAX_NAME} characters on one line, without {{ }} or < >.")
    return " ".join(name.split())


async def _person_named(ctx: TurnCtx, who: str) -> int:
    """The one known person `who` names, or an error that tells Dom to ask the owner instead of guessing."""
    found = await ctx.app.store.people_called(who)
    if not found:
        raise OpError(f"You don't know anyone called {who!r}. Tell the owner, and ask who he means; nothing changed.")
    if len(found) > 1:
        options = "; ".join(f"{_shown(label)} (user_id {uid})" for uid, label in found)
        raise OpError(f"{who!r} could be: {options}. Ask the owner which one, then call again with that user_id.")
    return found[0][0]


def _shown(label: str) -> str:
    """An existing People label as the card shows it: it may be a Telegram display name saved before names were
    checked, so control and direction-formatting characters, which could hide whose name changes, are dropped."""
    return " ".join("".join(ch for ch in label if ch.isprintable()).split())[:MAX_NAME] or "this person"


async def set_preferred_name(app: App, user_id: int, value: object) -> str:
    """Save the name `user_id` goes by and return it as the People list now shows it (read back from saved state)."""
    name = clean_preferred_name(value)
    if await app.store.set_preferred_name(user_id, name) is None:
        raise OpError("Dom doesn't know that person.", 404)
    shown = (await app.store.people_names()).get(str(user_id))
    if shown != name:
        raise OpError("The name did not save. Try again.", 500)
    await owner.record_event(app, f"Set the preferred name of person {user_id} to {name}")
    return shown


# ---- the owner DM's confirm card -------------------------------------------------------------------------------


@dataclass
class _Card:
    user_id: int
    name: str
    expires: datetime
    message_id: int | None = None  # the card's own message, once sent


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class NameCards:
    """The confirm cards waiting for the owner's tap, by their token's digest. Kept in memory: a restart forgets them,
    and a tap on a forgotten card is refused, so nothing runs that the owner did not just confirm."""

    def __init__(self, app: App):
        self.app = app
        self._cards: dict[str, _Card] = {}

    def _lifetime(self) -> timedelta:
        minutes = self.app.config.menu_card_minutes
        return timedelta(minutes=minutes) if minutes else timedelta(hours=CARD_HOURS)

    async def offer(self, user_id: int, name: str, question: str) -> bool:
        """Send the owner a card asking `question`, whose button alone sets `user_id`'s preferred name to `name`.
        Returns False when an identical card is already waiting."""
        now = self.app.dispatch.now()
        for digest, card in list(self._cards.items()):
            if card.expires <= now:
                del self._cards[digest]
            elif (card.user_id, card.name) == (user_id, name):
                return False
        token = secrets.token_urlsafe(16)
        card = _Card(user_id, name, now + self._lifetime())
        markup = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="Set name", callback_data=f"{CALLBACK}:yes:{token}"),
            InlineKeyboardButton(text="Cancel", callback_data=f"{CALLBACK}:no:{token}"),
        ]])
        self._cards[_digest(token)] = card
        try:
            sent = await send_text(self.app.bot, self.app.owner_id, question, sleep=self.app.sleep, literal=True, reply_markup=markup)
        except BaseException:
            self._cards.pop(_digest(token), None)
            raise
        card.message_id = getattr(sent, "message_id", None)
        await cards.track(self.app, self.app.owner_id, sent)  # it deletes itself when its time is up, like a menu card
        return True

    async def tap(
        self, token: str, yes: bool, *, user_id: int, chat_id: int, chat_type: str, message_id: int | None,
    ) -> tuple[str, str | None]:
        """The owner's tap on a card: (what to toast, the label the card settles to, or None to leave it). Only the
        owner, in his DM, on the card's own message, with its unused and unexpired token, sets the name it names."""
        owner_id = self.app.owner_id
        if owner_id is None or user_id != owner_id or chat_id != owner_id or chat_type != "private":
            return "not allowed", None
        digest = _digest(token)
        card = self._cards.get(digest)
        if card is None or card.message_id is None or card.message_id != message_id:
            return "This card is out of date. Ask Dom again.", "Out of date"
        del self._cards[digest]  # single use: gone before anything runs
        if card.expires <= self.app.dispatch.now():
            return "This card expired. Ask Dom again.", "Expired"
        if not yes:
            return "Cancelled", "Cancelled"
        try:
            shown = await set_preferred_name(self.app, card.user_id, card.name)
        except OpError as exc:
            await owner.record_event(self.app, f"A confirmed name change was not done: {exc}")
            return str(exc), "Not done"
        return f"Now called {shown}.", f"✅ Now called {shown}"


# ---- the owner DM's tool: it files a card and changes nothing --------------------------------------------------


FILED = (
    "Sent the owner a card in his DM: {question} Nothing changes until he taps Set name on it, so don't say it is "
    "done; tell him to tap it."
)
WAITING = "That card is already waiting in the owner's DM: {question} Nothing changes until he taps Set name on it."


async def _set_preferred_name(args: dict, ctx: TurnCtx) -> str:
    if ctx.app is None or not ctx.is_owner_dm():
        return "error: only in the owner's DM."
    user_id = args.get("user_id")
    try:
        if user_id is None and isinstance(args.get("person"), str) and args["person"].strip():
            user_id = await _person_named(ctx, args["person"])
        if user_id is None:
            user_id = ctx.owner_id
        if not isinstance(user_id, int) or isinstance(user_id, bool):
            raise OpError("user_id must be a Telegram user ID.")
        name = clean_preferred_name(args.get("name"))
        current = (await ctx.app.store.people_names()).get(str(user_id))
        if current is None:
            raise OpError("Dom doesn't know that person.")
    except OpError as exc:
        return f"error: {exc}"
    who = "your" if user_id == ctx.owner_id else f"{_shown(current)}'s"
    question = f"Set {who} preferred name → “{name}”?\n(person {user_id})"
    try:
        sent = await ctx.app.name_cards.offer(user_id, name, question)
    except Exception:
        log.exception("could not send a confirm card")
        return "error: couldn't send the owner the card to confirm it. Nothing changed."
    return json.dumps({"card": (FILED if sent else WAITING).format(question=question)})


SET_PREFERRED_NAME_TOOL = Tool(
    name="set_preferred_name",
    description=(
        "Use whenever the owner asks to be called something else (\"call me Lou\") or to call someone by another name "
        "(\"call Robin Rob from now on\"): this is the only way a name changes, and a reply or a note alone changes nothing. "
        "It sends him a confirm card in his DM; the name changes only when he taps it, so until then say you've sent "
        "him the card, never that it's done. Leave `person` out for the owner; otherwise give it as he named them (a "
        "name or a Telegram handle), or `user_id` if you know it."
    ),
    schema={
        "type": "object",
        "properties": {
            "name": {"type": "string", "maxLength": MAX_NAME, "description": "The name, as the owner typed it."},
            "person": {"type": "string", "maxLength": 80,
                       "description": "Who, as the owner named them (a name or a handle); leave out for the owner."},
            "user_id": {"type": "integer", "description": "The person's Telegram user ID, when known; overrides `person`."},
        },
        "required": ["name"],
    },
    handler=_set_preferred_name,
    scopes={"owner_dm"},
)
