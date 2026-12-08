"""JSON API for the Memory pages in layered mode (spec §9): the overview, a page, a fact's drawer, the Inbox, Recent
changes with Undo, Forget, and Dom's own life. Mounted on the Memory router (`dom.web.api_memory`), so every POST
needs the dashboard's auth, a same-origin Origin and a JSON body, and every GET a same-site browser.

Each route answers 404 while layered memory is off or the notes haven't moved: the Markdown pages are the memory then.
"""

from __future__ import annotations

import asyncio
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from dom.memory import dashboard, engine, service
from dom.telegram import owner
from dom.web.model_settings import _input
from dom.web.shared import owner_app

router = APIRouter()
PREFIX = "/api/memory/layered"
GUARDED_GETS = {PREFIX, f"{PREFIX}/page", f"{PREFIX}/fact", f"{PREFIX}/inbox", f"{PREFIX}/dom"}
JSON_POSTS = {f"{PREFIX}/fact", f"{PREFIX}/page", f"{PREFIX}/forget", f"{PREFIX}/undo", f"{PREFIX}/keep",
              f"{PREFIX}/inbox", f"{PREFIX}/dom"}
INTERESTS = "memory/INTERESTS.md"  # read-only here: Remove only (#211)
REFUSALS = {
    "looks_secret": "That looks like a password or key, so it can't be shared wider.",
    "widen_needs_owner": "Only you can let more chats see this.",
    "no_such_fact": "That fact is gone.", "no_such_page": "That page is gone.", "not_open": "That card is settled.",
    "nothing_to_file": "There's nothing to file on this card.",
}


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class FactAction(Strict):
    id: int
    action: Literal["correct", "layer", "visibility", "confirm", "policy", "move", "retire", "restore"]
    value: str | int | None = Field(default=None)


class PageDefault(Strict):
    id: int
    default_visibility: Literal["owner_dm", "source_chat", "this_group", "any"]


class Forget(Strict):
    id: int
    exclude_messages: bool = False


class Undo(Strict):
    unit: int
    partial: bool = False


class Keep(Strict):
    event: int


class InboxAnswer(Strict):
    id: int
    action: Literal["move", "keep", "accept", "dismiss", "file"]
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
async def overview(request: Request) -> dict:
    app = await _ready(request)
    return await _call(app, dashboard.overview, _owner(app), app.config.memory.always_in_mind_tokens)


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
    unit = await _call(app, dashboard.act, _owner(app), body.id, body.action, body.value, app.config, write=True)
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


@router.post(PREFIX + "/forget")
async def forget(request: Request) -> dict:
    app = await _ready(request)
    body = await _input(request, Forget, 1024)
    try:
        unit = await service.forget(app, body.id, exclude_messages=body.exclude_messages)
    except engine.Refused as refused:
        raise _refused(refused) from None
    await owner.record_event(app, "Forgot a memory fact in the dashboard")
    return {"unit": unit, "message": "Forgotten."}


@router.post(PREFIX + "/undo")
async def undo(request: Request) -> dict:
    app = await _ready(request)
    body = await _input(request, Undo, 1024)
    unit = await _call(app, dashboard.undo, body.unit, body.partial, write=True)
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
    unit = await _call(app, dashboard.resolve, _owner(app), body.id, body.action, body.page, app.dispatch.now(), write=True)
    await owner.record_event(app, "Answered a memory Inbox card in the dashboard")
    return {"unit": unit}


def _interests(app) -> list[str]:
    path = app.home.root / INTERESTS
    if not path.is_file() or path.is_symlink():
        return []
    return [line for line in path.read_text(encoding="utf-8").split("\n") if line.strip().startswith("- ")]


@router.get(PREFIX + "/dom")
async def dom_life(request: Request) -> dict:
    """Dom's own page: his feelings about people (never on their pages), his interests (Remove only) and his recent
    journal, whose lines the owner may copy to his own page (M4)."""
    app = await _ready(request)
    journal = await asyncio.to_thread(app.home.scoped(allow_private=False).journal_entries)
    return {
        "reflections": await _call(app, dashboard.reflections),
        "interests": await asyncio.to_thread(_interests, app),
        "journal": [entry.strip() for entry in journal[-5:]][::-1],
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
        def remove() -> bool:
            from dom.fsutil import write_atomic
            from dom.home import _MEMORY_WRITE_LOCK  # the lock Dom's own memory writes hold: his write can't be lost

            path = app.home.root / INTERESTS
            with _MEMORY_WRITE_LOCK:
                if not path.is_file() or path.is_symlink():
                    return False
                lines = path.read_text(encoding="utf-8").split("\n")
                if body.text not in lines:
                    return False
                lines.remove(body.text)
                write_atomic(path, "\n".join(lines).encode("utf-8"))  # 0o600, like every home file
            return True

        if not await asyncio.to_thread(remove):
            raise HTTPException(409, "That interest is no longer there.")
        await owner.record_event(app, "Removed one of Dom's interests in the dashboard")
        return {"message": "Removed."}
    if body.action == "copy" and body.text and body.text.strip():
        unit = await _call(app, dashboard.copy_to_owner, _owner(app), body.text.strip(), app.config, write=True)
        await owner.record_event(app, "Copied a line from Dom's journal to your memory page")
        return {"unit": unit, "message": "Copied to your page."}
    raise HTTPException(422, "Nothing to do.")

