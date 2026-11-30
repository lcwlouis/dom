"""Two owner-only memory operations: set a person's preferred name, and rename a place, project or goal note.

Who may run them is decided by the server, never by a note or a prompt:

- **Dashboard.** The route sits behind the dashboard's auth, same-origin and JSON checks (dom/web/api_memory.py), so the
  request itself is the owner's, and it runs at once.
- **Owner DM.** Dom's tool call changes nothing. It files a confirm card in the owner's DM that names the action, the
  exact target and the exact new value; only the owner's tap on that card performs it (`Confirms.tap`, checked in code:
  the owner's user ID, his DM, that card's own message, and a single-use token bound to the action, target and value
  that expires with the card). Whatever led Dom to the call, the owner's words, a forward, a quote, a note, a website,
  a search or a tool result, can at most produce a card.

Dom's own rewrites of what he remembers still go through the approval flow (dom/memory_edit.py); neither operation is one:
they change a label or a file name, not a remembered fact, and the lines, their tags and their audience stay as they were.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import secrets
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Literal

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from dom.home import ENTITY_FOLDERS as KINDS, Renamed, RenameRefused
from dom.place_photos import FOLDER as PHOTO_FOLDER, SLUG, slugify
from dom.telegram import cards, owner
from dom.telegram.executor import send_text
from dom.tools import Tool, TurnCtx

if TYPE_CHECKING:
    from dom.telegram.handlers import App

log = logging.getLogger(__name__)

MAX_NAME = 40  # characters of a preferred name
CALLBACK = "nameop"  # `nameop:yes:<token>` / `nameop:no:<token>`
CARD_HOURS = 48  # a card's lifetime when menu cards are set to stay until closed (menu_card_minutes = 0)
_STATUS = {"missing": 404, "same": 409, "taken": 409, "stuck": 409}


class OpError(Exception):
    """A refusal or failure with a sentence the owner can read, and the HTTP status the dashboard answers with."""

    def __init__(self, message: str, status: int = 422):
        super().__init__(message)
        self.status = status


def clean_preferred_name(value: object) -> str:
    """One printable line the People list can show: no braces (tag syntax) or angle brackets (markup)."""
    name = unicodedata.normalize("NFC", value).strip() if isinstance(value, str) else ""
    if not name or len(name) > MAX_NAME or not name.isprintable() or re.search(r"[{}<>]", name):
        raise OpError(f"A preferred name is 1 to {MAX_NAME} characters on one line, without {{ }} or < >.")
    return " ".join(name.split())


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


def new_key(kind: str, value: object) -> str:
    """The key a new name gives a note: what the owner typed, folded the way every note name is (`slugify`)."""
    key = slugify(value) if isinstance(value, str) else ""
    if kind not in KINDS or not SLUG.fullmatch(key):
        raise OpError(f"That is not a {kind if kind in KINDS else 'place, project or goal'} name.")
    return key


def note_key(app: App, kind: str, value: object) -> str:
    """The key of the live note `value` names: its exact key first (`a--b` stays `a--b`), else the key what the owner
    called it gives; an earlier name of a renamed note names the note it became. Blocking: run it in a thread."""
    if kind not in KINDS or not isinstance(value, str):
        raise OpError("That is not a place, project or goal name.")
    folder = KINDS[kind]
    for key in dict.fromkeys((value.strip(), slugify(value))):
        if SLUG.fullmatch(key):
            rel = app.home.current_rel(f"memory/{folder}/{key}.md")
            path = app.home.root / rel
            if path.is_file() and not path.is_symlink():
                return rel.removeprefix(f"memory/{folder}/").removesuffix(".md")
    raise OpError(f"There is no {kind} called {value.strip()}.", 404)


async def rename_entity(app: App, kind: str, old: str, new: str) -> Renamed:
    """Rename the `kind` note keyed `old` to the key `new` (both exact keys: the caller resolved them). The note keeps
    its folder, lines, tags, links and photo; the old key keeps resolving to it. Shielded: once it starts, a cancelled
    request still lets it finish, and Home holds the memory lock for all of it (dom/home.py rename_entity_note)."""
    return await asyncio.shield(_rename(app, kind, old, new))


async def _rename(app: App, kind: str, old: str, new: str) -> Renamed:
    try:
        done = await asyncio.to_thread(
            app.home.rename_entity_note, kind, old, new, PHOTO_FOLDER if kind == "place" else None,
        )
    except RenameRefused as exc:
        raise OpError(str(exc), _STATUS.get(exc.reason, 409)) from None
    except OSError:
        log.exception("could not rename a %s note", kind)
        raise OpError("Couldn't finish the rename. Dom finishes it at his next start; the old name already opens the note.", 500) from None
    if app.knowledge is not None:  # the search index follows the files: its facts move to the new path at the next refresh
        asyncio.create_task(_refresh(app))
    await owner.record_event(app, f"Renamed the {kind} {old} to {new}")
    return done


async def _refresh(app: App) -> None:
    try:
        await app.knowledge.refresh()
    except Exception:
        log.exception("could not refresh the memory index after a rename")


async def recover(app: App) -> None:
    """At startup: finish a rename a crash cut short (or undo one that had not moved anything yet)."""
    try:
        outcome = await asyncio.to_thread(app.home.finish_rename)
    except (RenameRefused, OSError) as exc:
        log.error("a rename cut short could not finish: %s", exc)
        await owner.record_event(app, f"A note rename cut short by a restart could not finish: {exc}")
        return
    if outcome is None:
        return
    what, done = outcome
    said = (
        f"Finished renaming the {done.kind} {done.old} to {done.new} after a restart" if done is not None
        else "Undid a note rename a restart cut short before anything moved"
    )
    log.info(said)
    await owner.record_event(app, said)
    if done is not None and app.knowledge is not None:
        asyncio.create_task(_refresh(app))


def label(key: str) -> str:
    return key.replace("-", " ")


def summary(done: Renamed) -> str:
    said = f"Renamed the {done.kind} {label(done.old)} to {label(done.new)}. Its notes, tags and links are as they were"
    said += "; its photo came along" if done.photo else ""
    return said + (f"; {done.updated_notes} other note{'s' if done.updated_notes != 1 else ''} now name it by the new name." if done.updated_notes else ".")


# ---- the owner DM's confirm cards ------------------------------------------------------------------------------


@dataclass
class _Card:
    action: Literal["name", "rename"]
    target: str  # a Telegram user ID, or `kind:key`
    value: str  # the preferred name, or the new key
    expires: datetime
    message_id: int | None = None  # the card's own message, once sent


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class Confirms:
    """The confirm cards waiting for the owner's tap, by their token's digest. Kept in memory: a restart forgets them,
    and a tap on a forgotten card is refused, so nothing runs that the owner did not just confirm."""

    def __init__(self, app: App):
        self.app = app
        self._cards: dict[str, _Card] = {}

    def _lifetime(self) -> timedelta:
        minutes = self.app.config.menu_card_minutes
        return timedelta(minutes=minutes) if minutes else timedelta(hours=CARD_HOURS)

    async def offer(self, action: Literal["name", "rename"], target: str, value: str, question: str, yes: str) -> bool:
        """Send the owner a card asking `question`, whose `yes` button alone performs `action` on `target` with `value`.
        Returns False when an identical card is already waiting."""
        now = self.app.dispatch.now()
        for digest, card in list(self._cards.items()):
            if card.expires <= now:
                del self._cards[digest]
            elif (card.action, card.target, card.value) == (action, target, value):
                return False
        token = secrets.token_urlsafe(16)
        card = _Card(action, target, value, now + self._lifetime())
        markup = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text=yes, callback_data=f"{CALLBACK}:yes:{token}"),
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
        owner, in his DM, on the card's own message, with its unused and unexpired token, performs what it names."""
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
            if card.action == "name":
                shown = await set_preferred_name(self.app, int(card.target), card.value)
                return f"Now called {shown}.", f"✅ Now called {shown}"
            kind, _, old = card.target.partition(":")
            done = await rename_entity(self.app, kind, old, card.value)
            return summary(done)[:200], f"✅ Renamed to {label(done.new)}"
        except OpError as exc:
            await owner.record_event(self.app, f"A confirmed {'rename' if card.action == 'rename' else 'name change'} was not done: {exc}")
            return str(exc), "Not done"


# ---- the owner DM's tools: each files a card and changes nothing -----------------------------------------------


FILED = (
    "Sent the owner a card in his DM: {question} Nothing changes until he taps {yes} on it, so don't say it is done; "
    "tell him to tap it."
)
WAITING = "That card is already waiting in the owner's DM: {question} Nothing changes until he taps {yes} on it."


def _not_here(ctx: TurnCtx) -> str | None:
    if ctx.app is None or not ctx.is_owner_dm():
        return "error: only in the owner's DM."
    return None


async def _file(ctx: TurnCtx, action: Literal["name", "rename"], target: str, value: str, question: str, yes: str) -> str:
    try:
        sent = await ctx.app.entity_confirms.offer(action, target, value, question, yes)
    except Exception:
        log.exception("could not send a confirm card")
        return "error: couldn't send the owner the card to confirm it. Nothing changed."
    return json.dumps({"card": (FILED if sent else WAITING).format(question=question, yes=yes)})


async def _set_preferred_name(args: dict, ctx: TurnCtx) -> str:
    if refused := _not_here(ctx):
        return refused
    user_id = args.get("user_id", ctx.owner_id)
    try:
        if not isinstance(user_id, int) or isinstance(user_id, bool):
            raise OpError("user_id must be a Telegram user ID.")
        name = clean_preferred_name(args.get("name"))
        current = (await ctx.app.store.people_names()).get(str(user_id))
        if current is None:
            raise OpError("Dom doesn't know that person.")
    except OpError as exc:
        return f"error: {exc}"
    who = "your" if user_id == ctx.owner_id else f"{current}'s"
    question = f"Set {who} preferred name → “{name}”? (person {user_id})"
    return await _file(ctx, "name", str(user_id), name, question, "Set name")


async def _rename_note(args: dict, ctx: TurnCtx) -> str:
    if refused := _not_here(ctx):
        return refused
    kind = args.get("kind")
    try:
        if kind not in KINDS:
            raise OpError("kind must be place, project or goal.")
        old = await asyncio.to_thread(note_key, ctx.app, kind, args.get("note"))
        new = new_key(kind, args.get("new_name"))
        if (problem := await asyncio.to_thread(ctx.app.home.rename_problem, kind, old, new)) is not None:
            raise OpError(str(problem))
    except OpError as exc:
        return f"error: {exc}"
    folder = KINDS[kind]
    question = (
        f"Rename {kind} “{label(old)}” → “{label(new)}”? "
        f"(memory/{folder}/{old}.md → memory/{folder}/{new}.md; its lines, tags, links and photo come along)"
    )
    return await _file(ctx, "rename", f"{kind}:{old}", new, question, "Rename")


SET_PREFERRED_NAME_TOOL = Tool(
    name="set_preferred_name",
    description=(
        "Owner's DM only. Asks the owner, with a confirm card in his DM, to set the name the People list and the chips "
        "on notes show for someone (him, or a person's `user_id`). Nothing changes until he taps the card."
    ),
    schema={
        "type": "object",
        "properties": {
            "name": {"type": "string", "maxLength": MAX_NAME, "description": "The name, as the owner typed it."},
            "user_id": {"type": "integer", "description": "The person's Telegram user ID; leave out for the owner."},
        },
        "required": ["name"],
    },
    handler=_set_preferred_name,
    scopes={"owner_dm"},
)

RENAME_NOTE_TOOL = Tool(
    name="rename_note",
    description=(
        "Owner's DM only. Asks the owner, with a confirm card in his DM, to rename a place, project or goal note; "
        "nothing changes until he taps it. The note keeps its lines, tags, links and photo, and its old name keeps "
        "working. A name already taken is refused."
    ),
    schema={
        "type": "object",
        "properties": {
            "kind": {"type": "string", "enum": list(KINDS)},
            "note": {"type": "string", "description": "The note's current name or key."},
            "new_name": {"type": "string", "description": "The new name."},
        },
        "required": ["kind", "note", "new_name"],
    },
    handler=_rename_note,
    scopes={"owner_dm"},
)
