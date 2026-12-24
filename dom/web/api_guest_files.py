"""JSON API for the guest desktop view on the Files page: the screenshots that tasks for groups and friends sent to their
chats, kept for the owner by dom/desktop/guest_files.py.

It is its own API and its own folder, not another area of the workspace: nothing here can reach `workspace/`, and
nothing in the workspace can reach this. Every path is a task's token (the random one stored with its row, never its
number) and a picture name the store wrote. The reads sit
behind the dashboard's auth and the same-origin check (GUARDED_PREFIX in dom/web/app.py); the delete is a JSON POST. A
picture is served inline as a PNG, or as a download; never as anything a browser could run."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field

from dom import notice
from dom.desktop import guest_files
from dom.desktop.guest_files import GuestFileError
from dom.web.model_settings import _input
from dom.web.shared import owner_app

log = logging.getLogger(__name__)
router = APIRouter()
PREFIX = "/api/guest-files"
GUARDED_PREFIX = PREFIX + "/"
JSON_POSTS = {f"{PREFIX}/delete"}


class Remove(BaseModel):
    model_config = ConfigDict(extra="forbid")

    token: str = Field(pattern=f"^{guest_files.TOKEN.pattern}$")
    name: str | None = Field(default=None, max_length=200)  # one picture; omitted: the whole task's


def _refused(error: GuestFileError) -> HTTPException:
    return HTTPException(404 if str(error).startswith("Not found") else 422, str(error))


@router.get(PREFIX + "/list")
async def list_guest_files(request: Request) -> dict:
    app = owner_app(request)
    days = app.config.desktop.guest.keep_artifacts_days
    # The time limit holds even when no task has run lately. Pictures age on Dom's own clock, like the rest of the page.
    await asyncio.to_thread(guest_files.prune, app.home.root, days, now=app.dispatch.now().timestamp())
    found = await asyncio.to_thread(guest_files.tasks, app.home.root)
    items = []
    for token, files in found.items():
        row = await app.store.desktop_task_by_token(app.owner_id, token) if app.owner_id is not None else None
        items.append({
            "token": token,
            # A task whose row is gone (the database was restored) keeps its pictures until they expire, so they are
            # still listed, with what is left to say about them.
            "task": (row or {}).get("public_id"),
            "chat": (row or {}).get("guest_chat_title") or None,
            "asker": (row or {}).get("guest_asker") or None,
            "brief": notice.shorten((row or {}).get("brief") or "", 200) or None,
            "status": (row or {}).get("status"),
            "when": datetime.fromtimestamp(max(file["modified"] for file in files), timezone.utc).isoformat(),
            "files": [{"name": file["name"], "size": file["size"]} for file in files],
        })
    return {
        "keep_days": days,
        "bytes": guest_files.total_bytes(found),
        "tasks": items,
    }


@router.get(PREFIX + "/raw/{shown}")  # a download link ends in the file's own name, as in api_files.py
@router.get(PREFIX + "/raw")
async def raw_guest_file(
    request: Request, token: str = Query(..., max_length=64), name: str = Query(..., max_length=200), download: bool = False,
) -> Response:
    app = owner_app(request)
    try:
        data = await asyncio.to_thread(
            guest_files.read, app.home.root, token, name, keep_days=app.config.desktop.guest.keep_artifacts_days,
            now=app.dispatch.now().timestamp(),
        )
    except GuestFileError as error:
        raise _refused(error) from None
    if not download:
        return Response(data, media_type="image/png", headers={"Content-Disposition": "inline"})
    disposition = f"attachment; filename=\"{name}\"; filename*=UTF-8''{quote(name, safe='')}"
    return Response(data, media_type="application/octet-stream", headers={"Content-Disposition": disposition})


@router.post(PREFIX + "/delete")
async def delete_guest_file(request: Request) -> dict:
    app = owner_app(request)
    update = await _input(request, Remove)
    try:
        count = await asyncio.to_thread(guest_files.delete, app.home.root, update.token, update.name)
    except GuestFileError as error:
        raise _refused(error) from None
    what = f"the screenshot {update.name}" if update.name else f"the {count} screenshot{'s' if count != 1 else ''} of that task"
    return {"ok": True, "message": f"Deleted {what}."}
