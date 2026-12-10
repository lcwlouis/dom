"""Owner-only JSON API for Goals (R6)."""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from dom.goals import CATEGORIES, MAX_NOTE, MAX_TEXT, RHYTHMS, STATUSES
from dom.notice import shorten
from dom.web.model_settings import _input
from dom.web.shared import PublicRef, owner_app, ref_key

router = APIRouter()
PREFIX = "/api/goals"
JSON_POSTS = {
    f"{PREFIX}/create",
    f"{PREFIX}/update",
    f"{PREFIX}/status",
}


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class GoalCreate(Strict):
    text: str = Field(min_length=1, max_length=MAX_TEXT)
    category: str = Field(default="", max_length=32)
    target_date: str | None = Field(default=None, max_length=16)
    check_in_rhythm: str = Field(default="", max_length=32)


class GoalUpdate(Strict):
    id: PublicRef
    text: str | None = Field(default=None, max_length=MAX_TEXT)
    category: str | None = Field(default=None, max_length=32)
    target_date: str | None = Field(default=None, max_length=16)
    clear_target_date: bool = False
    check_in_rhythm: str | None = Field(default=None, max_length=32)


class GoalStatus(Strict):
    id: PublicRef
    status: Literal["active", "paused", "done", "dropped"]
    note: str = Field(default="", max_length=MAX_NOTE)


def _error_status(message: str) -> int:
    if "not found" in message.lower():
        return 404
    if "at most" in message.lower() or "changed" in message.lower():
        return 409
    return 400


def _public(goal: dict) -> dict:
    """A goal as the page sees it: named by its public id, and so are the reminders linked to it."""
    shown = {key: value for key, value in goal.items() if key != "public_id"}
    shown["id"] = goal["public_id"]
    shown["reminders"] = [{**{k: v for k, v in item.items() if k != "public_id"}, "id": item["public_id"]} for item in goal.get("reminders", [])]
    shown["history"] = [{k: v for k, v in item.items() if k != "goal_id"} for item in goal.get("history", [])]
    return shown


async def _listing(app, status: str | None = None) -> dict:
    return {
        "goals": [_public(goal) for goal in await app.goals.list_all(status=status)],
        "categories": [c for c in CATEGORIES if c],
        "rhythms": [r for r in RHYTHMS if r],
        "statuses": list(STATUSES),
    }


@router.get(PREFIX)
async def read_goals(request: Request, status: str = "") -> dict:
    app = owner_app(request)
    try:
        return await _listing(app, status=status or None)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None


@router.post(PREFIX + "/create")
async def create_goal(request: Request) -> dict:
    app = owner_app(request)
    body = await _input(request, GoalCreate)
    try:
        goal = await app.goals.create(
            body.text,
            category=body.category,
            target_date=body.target_date,
            check_in_rhythm=body.check_in_rhythm,
            source="api",
        )
    except ValueError as exc:
        raise HTTPException(_error_status(str(exc)), str(exc)) from None
    return {"ok": True, "message": f"Added goal #{goal['public_id']}.", "goal": _public(goal), **await _listing(app)}


@router.post(PREFIX + "/update")
async def update_goal(request: Request) -> dict:
    app = owner_app(request)
    body = await _input(request, GoalUpdate)
    target = None if body.clear_target_date else (body.target_date if body.target_date is not None else ...)
    try:
        goal = await app.goals.update(
            await ref_key(app, "g", body.id),
            text=body.text,
            category=body.category,
            target_date=target,
            check_in_rhythm=body.check_in_rhythm,
            source="api",
        )
    except ValueError as exc:
        raise HTTPException(_error_status(str(exc)), str(exc)) from None
    moved = len(goal.get("moved_reminders", ()))
    message = f"Updated goal #{goal['public_id']}." + (
        f" Moved {moved} linked reminder{'s' if moved != 1 else ''} with its date." if moved else "") + "".join(
        f" Didn't move \"{shorten(item['text'], 60)}\": {item['reason']}." for item in goal.get("unmoved_reminders", ()))
    return {"ok": True, "message": message, "goal": _public(goal), **await _listing(app)}


@router.post(PREFIX + "/status")
async def set_goal_status(request: Request) -> dict:
    app = owner_app(request)
    body = await _input(request, GoalStatus)
    try:
        goal = await app.goals.set_status(await ref_key(app, "g", body.id), body.status, note=body.note, source="api")
    except ValueError as exc:
        raise HTTPException(_error_status(str(exc)), str(exc)) from None
    return {"ok": True, "message": f"Goal #{goal['public_id']} marked {body.status}.", "goal": _public(goal), **await _listing(app)}
