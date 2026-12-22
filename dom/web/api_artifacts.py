"""Private, immutable document versions. Downloads are always attachments, never runnable previews."""
from __future__ import annotations

import re
from urllib.parse import quote

from fastapi import APIRouter, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field

from dom import artifacts, secret_guard
from dom.web.model_settings import _input
from dom.web.shared import owner_app

PREFIX = "/api/artifacts/"
WRITE_PATH = re.compile(PREFIX + r"[a-f0-9]{32}/(?:edit|restore|delete)")
router = APIRouter(prefix="/api/artifacts")


class Base(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    base_version: int = Field(ge=1, le=artifacts.MAX_VERSIONS)


class Save(Base):
    operation_id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,128}$")


class Edit(Save):
    body: str


class Restore(Save):
    version: int = Field(ge=1, le=artifacts.MAX_VERSIONS)


@router.get("/list")
async def listing(request: Request) -> dict:
    app = owner_app(request)
    return {"items": await artifacts.listing(app.store, app.owner_id)}


@router.get("/{key}")
async def read(
    request: Request, key: str, version: int | None = Query(None, ge=1, le=artifacts.MAX_VERSIONS), metadata: bool = False,
) -> dict:
    app = owner_app(request)
    return await artifacts.get(app.store, app.owner_id, key, version, metadata=metadata)


_SUFFIXES = {
    "py": "py", "python": "py", "javascript": "js", "typescript": "ts", "json": "json",
    "sql": "sql", "rust": "rs", "go": "go", "css": "css", "java": "java", "ruby": "rb", "swift": "swift",
}


@router.get("/{key}/download")
async def download(request: Request, key: str, version: int = Query(ge=1, le=artifacts.MAX_VERSIONS)) -> Response:
    doc = await read(request, key, version)
    ext = "md" if doc["kind"] == "markdown" else _SUFFIXES.get((doc["language"] or "").lower(), "txt")
    title = re.sub(r"[^\w -]", "_", doc["title"])[:72].strip() or "draft"
    name = quote(f"{title}-v{version}.{ext}", safe="")
    return Response(doc["body"].encode(), media_type="application/octet-stream", headers={
        "Content-Disposition": f"attachment; filename=artifact-v{version}.{ext}; filename*=UTF-8''{name}",
    })


@router.post("/{key}/edit")
async def edit(request: Request, key: str) -> dict:
    app = owner_app(request)
    change = await _input(request, Edit, 6 * artifacts.MAX_BODY_BYTES + 2048)
    if (await secret_guard.masked(app, change.body))[1]:
        raise artifacts.ArtifactError(422, "Remove credentials before saving this draft.")
    return await artifacts.revise(app.store, app.owner_id, key, change.base_version,
                                  change.body, "web-" + change.operation_id, "owner")


@router.post("/{key}/restore")
async def restore(request: Request, key: str) -> dict:
    app = owner_app(request)
    change = await _input(request, Restore)
    return await artifacts.restore(app.store, app.owner_id, key, change.base_version,
                                   change.version, "web-" + change.operation_id)


@router.post("/{key}/delete")
async def delete(request: Request, key: str) -> dict:
    app = owner_app(request)
    change = await _input(request, Base)
    await artifacts.delete(app.store, app.owner_id, key, change.base_version)
    return {"ok": True}
