"""The sign-in page and routes for the one-time dashboard link (setup mode and a token-only loopback dashboard)."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, Response

from dom.web.auth import same_origin
from dom.web.login import SESSION_TTL, Sessions, cookie_name, redeem_code

FOLDER = Path(__file__).with_name("static") / "login"
ASSETS = {
    "/app/login": ("login.html", "text/html"),
    "/app/login.css": ("login.css", "text/css"),
    "/app/login.js": ("login.js", "text/javascript"),
}
PUBLIC_GETS = frozenset(ASSETS)  # served without a session: the page that asks for the code
PUBLIC_POSTS = frozenset({"/api/login"})  # no session yet: the one-time code is the proof
LOGIN_POSTS = PUBLIC_POSTS | {"/api/logout"}
MAX_BODY = 1024


async def read_body(request: Request, limit: int) -> bytes | None:
    """The request's body, or None when it is larger than `limit`. Read as a stream, so a huge or chunked body is
    never held whole in memory."""
    declared = request.headers.get("Content-Length", "0")
    if not declared.isdigit() or int(declared) > limit:
        return None
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > limit:
            return None
    return body


async def read_json_object(request: Request, limit: int) -> dict:
    """The request's body as a JSON object (an empty body is an empty one). Refused with 400 when it is anything else,
    or larger than `limit`."""
    raw = await read_body(request, limit)
    try:
        data = None if raw is None else ({} if not raw else json.loads(raw))
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise HTTPException(400, "Send a JSON object.")
    return data


def login_router(home: Path, sessions: Callable[[], Sessions | None], next_page: str, public_url: str = "") -> APIRouter:
    router = APIRouter()

    def asset(name: str, media_type: str):
        async def serve() -> FileResponse:
            return FileResponse(FOLDER / name, media_type=media_type)
        return serve

    for path, (name, media_type) in ASSETS.items():
        router.add_api_route(path, asset(name, media_type), methods=["GET", "HEAD"], include_in_schema=False)

    @router.post("/api/login", include_in_schema=False)
    async def login(request: Request) -> Response:
        store = sessions()
        refused = PlainTextResponse("Forbidden", status_code=403)
        # A browser's script posts JSON from this page, with Origin. Anything else is not the login page.
        if store is None or request.headers.get("Content-Type", "").split(";")[0].strip() != "application/json":
            return refused
        if "Origin" not in request.headers or not same_origin(request, "session", public_url):
            return refused
        current = request.cookies.get(cookie_name(request))
        if current and await store.valid(current):
            # Already signed in here (a second open of the link, or a browser that loads it twice): go on, and leave
            # any code unspent.
            return JSONResponse({"next": next_page})
        body = await read_body(request, MAX_BODY)
        try:
            code = json.loads(body).get("code") if body is not None else None
        except (ValueError, AttributeError):
            code = None
        if not redeem_code(home, code):
            return refused
        response = JSONResponse({"next": next_page})
        # Secure only over https: on plain http to this machine, some browsers refuse the cookie.
        response.set_cookie(
            cookie_name(request), await store.create(), max_age=SESSION_TTL, httponly=True, samesite="strict", path="/",
            secure=request.url.scheme == "https",
        )
        return response

    @router.post("/api/logout", include_in_schema=False)
    async def logout(request: Request) -> Response:
        if (store := sessions()) is not None and (session := request.cookies.get(cookie_name(request))):
            await store.revoke(session)
        response = Response(status_code=204)
        response.delete_cookie(cookie_name(request), path="/")
        return response

    return router
