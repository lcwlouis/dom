"""JSON API for the Memory pages in layered mode (spec §9): the overview, a page, a fact's drawer, the Inbox, Recent
changes with Undo, Forget, and Dom's own life. Mounted on the Memory router (`dom.web.api_memory`), so every POST
needs the dashboard's auth, a same-origin Origin and a JSON body, and every GET a same-site browser.

Each route answers 404 while layered memory is off or the notes haven't moved: the Markdown pages are the memory then.
"""

from __future__ import annotations

import asyncio
from typing import Any, Literal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from dom import interests, reflection
from dom.memory import dashboard, engine, service
from dom.telegram import owner
from dom.web.model_settings import _input
from dom.web.shared import owner_app

router = APIRouter()
PREFIX = "/api/memory/layered"
GUARDED_GETS = {PREFIX, f"{PREFIX}/page", f"{PREFIX}/fact", f"{PREFIX}/inbox", f"{PREFIX}/dom"}
JSON_POSTS = {f"{PREFIX}/fact", f"{PREFIX}/page", f"{PREFIX}/page/add", f"{PREFIX}/page/merge", f"{PREFIX}/forget",
              f"{PREFIX}/undo", f"{PREFIX}/keep", f"{PREFIX}/inbox", f"{PREFIX}/dom"}
REFUSALS = {
    "looks_secret": "That looks like a password or key, so it can't be shared wider.",
    "widen_needs_owner": "Only you can let more chats see this.",
    "no_such_fact": "That fact is gone.", "no_such_page": "That page is gone.", "not_open": "That card is settled.",
    "nothing_to_file": "There's nothing to file on this card.",
    "fact_changed": "That fact changed since they asked. Keep it here, or open the new version and forget it there.",
    "bad_text": "Write the fact in a line or two (up to 1,000 characters).",
    "same_page": "That's this page.", "different_kinds": "Only pages of the same kind can be merged.",
    "not_mergeable": "You and your groups each have one page; they can't be merged.",
    "two_accounts": "These are two different Telegram accounts, so two people.",
    "already_there": "This page already says that.",
}


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class FactAction(Strict):
    version: str
    id: int
    action: Literal["correct", "layer", "visibility", "confirm", "policy", "move", "retire", "restore"]
    value: str | int | None = Field(default=None)


class PageDefault(Strict):
    id: int
    default_visibility: Literal["owner_dm", "source_chat", "this_group", "any"]


class PageAdd(Strict):
    id: int
    text: str = Field(max_length=2000)
    layer: Literal["hot", "warm"] = "warm"


class PageMerge(Strict):
    id: int  # the page that stays
    other: int  # the page merged into it


class Forget(Strict):
    id: int
    exclude_messages: bool = False


class Undo(Strict):
    unit: int
    partial: bool = False
    expected: list[int] | None = None


class Keep(Strict):
    event: int


class InboxAnswer(Strict):
    id: int
    action: Literal["move", "keep", "accept", "dismiss", "file", "forget"]
    page: int | None = None


class DomAction(Strict):
    action: Literal["remove_reflection", "remove_interest", "copy"]
    id: int | None = None
    text: str | None = Field(default=None, max_length=1000)


async def _ready(request: Request):
    app = owner_app(request)
    if not await service.ready(app):
        raise HTTPException(404, "Layered memory is off.")
    return app


def _refused(error: engine.Refused) -> HTTPException:
    if error.code == "stale_fact":
        return HTTPException(409, "This fact changed since you opened it. Your changes were not saved. Reloading the fact.")
    return HTTPException(422, REFUSALS.get(error.code, f"Dom couldn't do that ({error.code})."))


async def _call(app, fn, *args, write: bool = False):
    try:
        return await (app.store.pac_tx if write else app.store.pac_read)(fn, *args)
    except engine.UndoConflict as conflict:
        raise HTTPException(409, "Something changed it since; undo the later change first.") from conflict
    except engine.Refused as refused:
        raise _refused(refused) from None


def _owner(app) -> int:
    return int(app.config.owner_id)


@router.get(PREFIX)
async def overview(request: Request, library: bool = False) -> dict:
    app = await _ready(request)
    return await _call(app, dashboard.overview, _owner(app), app.config.memory.always_in_mind_tokens, library)


@router.get(PREFIX + "/page")
async def page(request: Request, id: int) -> dict:
    app = await _ready(request)
    return await _call(app, dashboard.page, _owner(app), id)


@router.get(PREFIX + "/fact")
async def fact(request: Request, id: int) -> dict:
    app = await _ready(request)
    return await _call(app, dashboard.fact_detail, _owner(app), id)


@router.post(PREFIX + "/fact")
async def act(request: Request) -> dict:
    app = await _ready(request)
    body = await _input(request, FactAction, 8192)
    unit = await _call(app, dashboard.act, _owner(app), body.id, body.action, body.value, app.config, body.version, write=True)
    await owner.record_event(app, "Changed a memory fact in the dashboard")
    return {"unit": unit}


@router.post(PREFIX + "/page")
async def set_page(request: Request) -> dict:
    app = await _ready(request)
    body = await _input(request, PageDefault, 1024)
    unit = await _call(app, dashboard.set_page_default, _owner(app), body.id, body.default_visibility, app.config,
                       write=True)
    await owner.record_event(app, "Changed who can see a memory page in the dashboard")
    return {"unit": unit}


@router.post(PREFIX + "/page/add")
async def add_fact(request: Request) -> dict:
    app = await _ready(request)
    body = await _input(request, PageAdd, 4096)
    unit = await _call(app, dashboard.add_fact, _owner(app), body.id, body.text, body.layer, app.config, write=True)
    await owner.record_event(app, "Added a memory fact in the dashboard")
    return {"unit": unit, "message": "Added."}


@router.post(PREFIX + "/page/merge")
async def merge_pages(request: Request) -> dict:
    app = await _ready(request)
    body = await _input(request, PageMerge, 1024)
    unit, kept = await _call(app, dashboard.merge_pages, _owner(app), body.id, body.other, write=True)
    await owner.record_event(app, "Merged two memory pages in the dashboard")
    return {"unit": unit, "page": kept, "message": "Merged."}


def _forget_result(unit: int, failed_files: list[str] | None) -> dict:
    if failed_files is None:
        message = "Removed from memory. Cleanup of old notes and backups could not finish."
    elif failed_files:
        message = "Removed from memory. Could not clean up " + ", ".join(failed_files) + "."
    else:
        message = "Forgotten."
    return {"unit": unit, "message": message, "failed_files": failed_files}


@router.post(PREFIX + "/forget")
async def forget(request: Request) -> dict:
    app = await _ready(request)
    body = await _input(request, Forget, 1024)
    try:
        unit, failed_files = await service.forget(app, body.id, exclude_messages=body.exclude_messages)
    except engine.Refused as refused:
        raise _refused(refused) from None
    await owner.record_event(app, "Forgot a memory fact in the dashboard")
    return _forget_result(unit, failed_files)


@router.post(PREFIX + "/undo")
async def undo(request: Request) -> dict:
    app = await _ready(request)
    body = await _input(request, Undo, 256 * 1024)
    unit = await _call(app, dashboard.undo, body.unit, body.partial, body.expected, _owner(app), app.config, write=True)
    await owner.record_event(app, "Undid a memory change in the dashboard")
    return {"unit": unit, "message": "Undone."}


@router.post(PREFIX + "/keep")
async def keep(request: Request) -> dict:
    """Keep in mind: undo one overnight move; Dom asks before moving that fact again (M3)."""
    app = await _ready(request)
    body = await _input(request, Keep, 1024)
    unit = await _call(app, dashboard.keep_in_mind, body.event, write=True)
    await owner.record_event(app, "Kept a memory fact in mind in the dashboard")
    return {"unit": unit, "message": "Kept in mind."}


@router.get(PREFIX + "/inbox")
async def inbox(request: Request) -> dict:
    app = await _ready(request)
    return await _call(app, dashboard.inbox, _owner(app))


@router.post(PREFIX + "/inbox")
async def answer(request: Request) -> dict:
    app = await _ready(request)
    body = await _input(request, InboxAnswer, 1024)
    if body.action == "forget":  # it reaches the old notes too, which a transaction can't
        try:
            unit, failed_files = await service.forget_asked(app, body.id)
        except engine.Refused as refused:
            raise _refused(refused) from None
        result = _forget_result(unit, failed_files)
    else:
        unit = await _call(app, dashboard.resolve, _owner(app), body.id, body.action, body.page, app.dispatch.now(),
                           write=True)
        result = {"unit": unit}
    await owner.record_event(app, "Answered a memory Inbox card in the dashboard")
    return result


@router.get(PREFIX + "/dom")
async def dom_life(request: Request) -> dict:
    """Dom's own page: his feelings about people (never on their pages), his interests (Remove only) and his recent
    journal, whose lines the owner may copy to his own page (M4)."""
    app = await _ready(request)
    journal = await asyncio.to_thread(app.home.scoped(allow_private=False).journal_entries)
    return {
        "reflections": await _call(app, dashboard.reflections),
        "interests": await asyncio.to_thread(interests.shown, app.home.scoped(allow_private=False)),
        "journal": [view for entry in journal[-5:][::-1] if (view := reflection.shown(entry))["entry"]],
    }


@router.post(PREFIX + "/dom")
async def dom_action(request: Request) -> dict[str, Any]:
    app = await _ready(request)
    body = await _input(request, DomAction, 4096)
    if body.action == "remove_reflection" and body.id is not None:
        await _call(app, dashboard.remove_reflection, body.id, write=True)
        await owner.record_event(app, "Removed one of Dom's feelings in the dashboard")
        return {"message": "Removed."}
    if body.action == "remove_interest" and body.text:
        # Read and Remove only (#211 D): the line moves to "Moved on", marked so it never comes back.
        today = app.dispatch.now().astimezone(ZoneInfo(app.config.timezone)).date()
        if not await interests.remove(app, body.text, today):
            raise HTTPException(409, "That interest is no longer there.")
        await owner.record_event(app, "Removed one of Dom's interests in the dashboard")
        return {"message": "Removed."}
    if body.action == "copy" and body.text and body.text.strip():
        journal = await asyncio.to_thread(app.home.scoped(allow_private=False).journal_entries)

        def words(text: str) -> str:
            return "".join(c for c in text.casefold() if c.isalnum())

        proposed = words(body.text)
        if not proposed or any(proposed == words(reflection.shown(entry)["entry"]) for entry in journal):
            raise HTTPException(422, "Write a fact about yourself in your own words.")
        unit = await _call(app, dashboard.copy_to_owner, _owner(app), body.text.strip(), app.config, write=True)
        await owner.record_event(app, "Copied a line from Dom's journal to your memory page")
        return {"unit": unit, "message": "Copied to your page."}
    raise HTTPException(422, "Nothing to do.")

