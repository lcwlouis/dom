"""The apps origin (plugins-as-builds spec §7): approved plugins' pages, on a listener and hostname of their own.

It is a separate FastAPI app with three routes and nothing of the dashboard's: no owner API, no static files, no
cookies, no Cloudflare Access. Its public hostname is not the dashboard's, so nothing a page does can be same-origin
with the dashboard. Off unless `[plugins.pages]` is enabled with an `origin`.

- `GET /o/<ticket>`: the owner opens a page with a single-use ticket (10 minutes) the dashboard or his DM gave him.
  It becomes a session (in memory: a restart ends every session) and the shell (dom.plugins.pages.shell_document)
  with a single-use frame URL.
- `GET /f/<token>`: the frame's document, once, built from exactly the approved bytes, with FRAME_CSP and the CSP
  sandbox directive as headers.
- `POST /api/call`: one of the plugin's own tools offered in the session's chat scope, by the same path Dom's own calls
  take (dom.plugins.tools.run_tool: scope, 4 KB of args, private notes, the leak check, the approved hash). The
  session is the `X-Dom-Session` header, never a cookie. 30 calls a minute per session.

Every answer is bare: a 404 says nothing about why.
"""

from __future__ import annotations

import json
import logging
import secrets
import time
from collections import deque
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from functools import partial
from urllib.parse import urlsplit

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

from dom.plugins import pages
from dom.plugins.manifest import Plugin
from dom.plugins.tools import run_tool
from dom.tools import TurnCtx

log = logging.getLogger(__name__)

TICKET_SECONDS = 600
FRAME_SECONDS = 60
SESSION_SECONDS = 3600
CALLS_PER_MINUTE = 30
CALL_BODY_BYTES = 8192
CALL_RESULT = 16 * 1024
MAX_PENDING = 500  # tickets, frames and sessions each: the oldest go first
HEADERS = {
    "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer",
    "Cross-Origin-Opener-Policy": "same-origin", "Cross-Origin-Resource-Policy": "same-origin",
    "X-DNS-Prefetch-Control": "off",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=(), usb=(), serial=(), bluetooth=(), "
                          "display-capture=(), clipboard-read=(), publickey-credentials-get=()",
}


@dataclass
class Session:
    plugin: str
    digest: str
    scope: str
    chat_id: int
    sender_id: int | None
    viewer: dict
    expires: float
    calls: deque = field(default_factory=deque)


class Pages:
    """Tickets, frames and sessions, in memory, each single-use or short-lived."""

    def __init__(self, app, *, clock=time.monotonic):
        self.app = app
        self.clock = clock
        settings = app.config.plugins.pages
        # Pinned at start, after `problem` passed: a config reloaded later can't move links, the Origin check or the
        # policies to a hostname that wasn't checked (the listener's own bind and port are fixed at start too).
        self._origin = settings.origin if settings.enabled and settings.origin else None
        self.tickets: dict[str, tuple[str, str, float]] = {}
        self.frames: dict[str, tuple[str, float]] = {}  # frame token: session token
        self.sessions: dict[str, Session] = {}

    @property
    def origin(self) -> str | None:
        return self._origin

    def _prune(self) -> None:
        now = self.clock()
        for table, expiry in ((self.tickets, lambda item: item[2]), (self.frames, lambda item: item[1]),
                              (self.sessions, lambda item: item.expires)):
            for key in [key for key, item in table.items() if expiry(item) <= now]:
                del table[key]
            while len(table) > MAX_PENDING:
                del table[next(iter(table))]

    async def _approved(self, name: str, digest: str | None = None) -> Plugin | None:
        for plugin in await self.app.plugins.approved():
            if plugin.manifest.name == name and (digest is None or plugin.hash == digest):
                return plugin if plugin.manifest.page is not None else None
        return None

    async def owner_link(self, name: str) -> str:
        """A single-use link that opens the approved plugin's page for the owner. ValueError says why there is none."""
        if self.origin is None:
            raise ValueError("Plugin pages are off. Set [plugins.pages] enabled and origin first.")
        plugin = await self._approved(name)
        if plugin is None:
            raise ValueError("That plugin isn't approved or has no page.")
        if "owner_dm" not in plugin.manifest.page.scopes:
            raise ValueError("That page isn't offered in your DM.")
        self._prune()
        ticket = secrets.token_urlsafe(24)
        self.tickets[ticket] = (name, plugin.hash, self.clock() + TICKET_SECONDS)
        return f"{self.origin}/o/{ticket}"

    async def open_owner(self, ticket: str) -> str | None:
        """The shell for a ticket, once: a new owner session in the owner's DM scope. None for anything else."""
        self._prune()
        found = self.tickets.pop(ticket, None)
        owner = self.app.owner_id
        if found is None or owner is None or self.origin is None:
            return None
        name, digest, _ = found
        plugin = await self._approved(name, digest)
        if plugin is None:
            return None
        viewer = {"scope": "owner_dm", "owner": True, "id": "owner"}
        return self._shell(plugin, Session(name, digest, "owner_dm", owner, owner, viewer,
                                           self.clock() + SESSION_SECONDS))

    def _shell(self, plugin: Plugin, session: Session) -> str:
        token, frame = secrets.token_urlsafe(32), secrets.token_urlsafe(24)
        self.sessions[token] = session
        self.frames[frame] = (token, self.clock() + FRAME_SECONDS)
        config = {"call": "/api/call", "viewer": session.viewer, "headers": {"X-Dom-Session": token}}
        return pages.shell_document(plugin.manifest.page.title, f"/f/{frame}", config)

    async def frame(self, token: str) -> str | None:
        """The frame's document for its session, once."""
        self._prune()
        found = self.frames.pop(token, None)
        session = self.sessions.get(found[0]) if found else None
        if session is None:
            return None
        plugin = await self._approved(session.plugin, session.digest)
        if plugin is None:
            return None
        try:
            return pages.frame_document(plugin)
        except ValueError:
            return None

    async def call(self, token: str, tool_name: object, args: object) -> tuple[int, dict]:
        self._prune()
        session = self.sessions.get(token)
        if session is None:
            return 404, {"ok": False, "error": "This page has expired. Open it again."}
        now = self.clock()
        while session.calls and session.calls[0] <= now - 60:
            session.calls.popleft()
        if len(session.calls) >= CALLS_PER_MINUTE:
            return 429, {"ok": False, "error": "Too many calls. Wait a minute."}
        session.calls.append(now)
        plugin = await self._approved(session.plugin, session.digest)
        if plugin is None:
            self.sessions.pop(token, None)
            return 404, {"ok": False, "error": "This plugin changed or is off. Open it again."}
        tool = pages.callable_tools(plugin, session.scope).get(tool_name) if isinstance(tool_name, str) else None
        if tool is None:
            return 200, {"ok": False, "error": "This tool is not offered here."}
        app = self.app
        ctx = TurnCtx(scope=session.scope, chat_id=session.chat_id, sender_id=session.sender_id, home=app.home,
                      store=app.store, owner_id=app.owner_id, app=app)
        kind, text = await run_tool(app, plugin, tool, args if isinstance(args, dict) else None, ctx)
        if kind == "ok":
            return 200, {"ok": True, "result": text[:CALL_RESULT]}
        if kind == "busy":  # one plugin process at a time: the shell waits and tries again
            return 503, {"ok": False, "busy": True, "error": "The plugin is busy. Try again."}
        return 200, {"ok": False, "error": text[:300] or "The call failed."}


def _bare(status: int) -> Response:
    return Response(status_code=status, headers=HEADERS)


def create_pages_app(pages_state: Pages) -> FastAPI:
    # No slash redirects: a redirect would be built from the request's Host header, and would take a frame load past
    # the shell's frame-src path.
    web = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False)

    @web.middleware("http")
    async def headers(request: Request, call_next):
        try:
            response = await call_next(request)
        except Exception:  # bare, with the headers: never Starlette's own error page
            log.exception("plugin pages: a request failed")
            return _bare(500)
        for name, value in HEADERS.items():
            response.headers.setdefault(name, value)
        if "set-cookie" in response.headers:  # never: nothing here sets one, and nothing may
            del response.headers["set-cookie"]
        return response

    @web.exception_handler(404)
    async def missing(request: Request, exc) -> Response:
        return _bare(404)

    @web.exception_handler(405)
    async def method(request: Request, exc) -> Response:
        return _bare(405)

    @web.get("/o/{ticket}")
    async def open_owner(ticket: str) -> Response:
        shell = await pages_state.open_owner(ticket)
        if shell is None:
            return _bare(404)
        return Response(shell, media_type="text/html; charset=utf-8",
                        headers={"Content-Security-Policy": pages.shell_csp(f"{pages_state.origin}/f/")})

    @web.get("/f/{token}")
    async def frame(token: str) -> Response:
        document = await pages_state.frame(token)
        if document is None:
            return _bare(404)
        policy = f"{pages.FRAME_CSP}; frame-ancestors {pages_state.origin}; sandbox {pages.SANDBOX}"
        return Response(document, media_type="text/html; charset=utf-8", headers={"Content-Security-Policy": policy})

    @web.post("/api/call")
    async def call(request: Request) -> Response:
        if request.headers.get("content-type", "").split(";")[0].strip() != "application/json":
            return _bare(415)
        if urlsplit(request.headers.get("origin") or "").geturl() != pages_state.origin:
            return _bare(403)  # the shell's own fetch says its origin; anything else isn't the shell
        size = request.headers.get("content-length")
        if size is None or not size.isdigit() or not 0 < int(size) <= CALL_BODY_BYTES:
            return _bare(413)
        body = await request.body()
        if len(body) > CALL_BODY_BYTES:
            return _bare(413)
        try:
            data = json.loads(body)
        except ValueError:
            return _bare(400)
        if not isinstance(data, dict):
            return _bare(400)
        status, answer = await pages_state.call(request.headers.get("x-dom-session") or "", data.get("tool"),
                                                data.get("args", {}))
        return JSONResponse(answer, status_code=status)

    return web


class PagesServer(uvicorn.Server):
    def capture_signals(self):  # Telegram polling owns the signals in the shared process
        from contextlib import nullcontext

        return nullcontext()


def _report_exit(dom, server: PagesServer, task) -> None:
    dom.pages = None  # nothing hands out links to a listener that is gone
    if task.cancelled():
        return
    if (error := task.exception()) is not None:
        log.error("Plugin pages stopped: %s: %s. Dom keeps running without them.", type(error).__name__, error)
    elif not server.should_exit:
        log.error("Plugin pages stopped unexpectedly. Dom keeps running without them.")


def problem(config) -> str | None:
    """Why the pages listener must not start with this config, or None."""
    settings = config.plugins.pages
    if not settings.enabled:
        return "off"
    if not settings.origin:
        return "plugins.pages.origin is not set"
    dashboard = urlsplit(config.web.public_url or "").hostname
    if dashboard and dashboard == urlsplit(settings.origin).hostname:
        return "plugins.pages.origin must be a hostname of its own, not the dashboard's"
    if config.web.enabled and config.web.port == settings.port:  # whatever the binds: they can overlap
        return "plugins.pages.port must differ from the dashboard's"
    if not dashboard:
        log.warning("Plugin pages: web.public_url isn't set, so Dom can't check that plugins.pages.origin is a hostname "
                    "of its own. Make sure it isn't the dashboard's.")
    return None


@asynccontextmanager
async def serving_pages(dom):
    """Serve plugin pages while Dom runs, when `[plugins.pages]` allows it. Sets `dom.pages` (None when off)."""
    import asyncio

    dom.pages = None
    why = problem(dom.config)
    if why is not None:
        if why != "off":
            log.error("Plugin pages not started: %s.", why)
        yield
        return
    state = Pages(dom)
    settings = dom.config.plugins.pages
    server = PagesServer(uvicorn.Config(
        create_pages_app(state), host=settings.bind, port=settings.port, proxy_headers=False, access_log=False,
        timeout_graceful_shutdown=5, server_header=False, date_header=False,
    ))
    try:
        bound = server.config.bind_socket()
    except (OSError, SystemExit) as error:
        log.error("Plugin pages not started: cannot listen on %s:%s (%s).", settings.bind, settings.port, error)
        yield
        return
    dom.pages = state
    with bound as listener:
        async def serve() -> None:
            try:
                await server.serve(sockets=[listener])
            except SystemExit as exit_:
                raise RuntimeError(f"uvicorn exited with status {exit_.code}") from None

        task = asyncio.create_task(serve())
        task.add_done_callback(partial(_report_exit, dom, server))
        try:
            yield
        finally:
            dom.pages = None
            server.should_exit = True
            await asyncio.wait({task})
