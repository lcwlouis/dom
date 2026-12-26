"""The authenticated owner dashboard and its in-process Uvicorn server."""

from __future__ import annotations

import asyncio
import logging
import re
from contextlib import asynccontextmanager, nullcontext
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse

from dom import artifacts
from dom.web import APP_INDEX, NOT_BUILT, api_artifacts
from dom.web.assets import BUNDLE, BUNDLE_CACHE, FONT, DashboardFiles
from dom.web.api import GUARDED_GETS as HOME_GETS, router as api_router
from dom.web.api_access import GUARDED_GETS as ACCESS_GETS, JSON_POSTS as ACCESS_POSTS, router as access_router
from dom.web.api_chats import GUARDED_GETS as CHAT_GETS, JSON_POSTS as CHAT_POSTS, STICKER_PREVIEWS, STICKER_SETS, router as chats_router
from dom.web.assistant_settings import JSON_POSTS as ASSISTANT_POSTS, router as assistant_router
from dom.google import CALLBACK_PATH, PICKER_PATH
from dom.web.api_files import GUARDED_PREFIX as FILES_GET_PREFIX, JSON_POSTS as FILES_POSTS, router as files_router
from dom.web.api_guest_files import GUARDED_PREFIX as GUEST_FILES_GET_PREFIX, JSON_POSTS as GUEST_FILES_POSTS, router as guest_files_router
from dom.web.api_google import JSON_POSTS as GOOGLE_POSTS, router as google_router
from dom.web.api_goals import JSON_POSTS as GOALS_POSTS, router as goals_router
from dom.web.api_media import GUARDED_PREFIX as MEDIA_GET_PREFIX, JSON_POSTS as MEDIA_POSTS, router as media_router
from dom.web.api_world import GUARDED_PREFIX as WORLD_GET_PREFIX, JSON_POSTS as WORLD_POSTS, router as world_router
from dom.web.api_memory import GUARDED_GETS as MEMORY_GETS, JSON_POSTS as MEMORY_POSTS, router as memory_router
from dom.web.api_activities import JSON_POSTS as ACTIVITY_POSTS, router as activities_router
from dom.web.api_between import GUARDED_GETS as BETWEEN_GETS, JSON_POSTS as BETWEEN_POSTS, router as between_router
from dom.web.api_onboarding import GUARDED_GETS as ONBOARDING_GETS, JSON_POSTS as ONBOARDING_POSTS, router as onboarding_router
from dom.web.api_noticings import JSON_POSTS as NOTICINGS_POSTS, router as noticings_router
from dom.web.api_search import GUARDED_GETS as SEARCH_GETS, router as search_router
from dom.web.api_system import JSON_POSTS as SYSTEM_POSTS, router as system_router
from dom.web.api_today import GUARDED_GETS as TODAY_GETS, JSON_POSTS as TODAY_POSTS, router as today_router
from dom.web.api_talk import (
    GUARDED_GETS as TALK_GETS, GUARDED_PREFIX as TRACE_GET_PREFIX, JSON_POSTS as TALK_POSTS, router as talk_router,
)
from dom.web.api_waiting import JSON_POSTS as WAITING_POSTS, router as waiting_router
from dom.web.api_work import JSON_POSTS as WORK_POSTS, router as work_router
from dom.web.api_jobs import (
    GUARDED_GETS as JOBS_GETS, GUARDED_PREFIX as JOBS_GET_PREFIX, JSON_POSTS as JOBS_POSTS, router as jobs_router,
)
from dom.web.auth import Auth, KeysUnavailable, fetch_site_ok, request_origin, same_origin
from dom.web.login import StoreSessions
from dom.web.login_page import LOGIN_POSTS, PUBLIC_GETS, PUBLIC_POSTS, login_router
from dom.web.desktop import VIEWER_JSON_POSTS, VNC_PATH, VNC_SOCKET, router as desktop_router
from dom.web.google_picker import PICKER_HEADERS, router as picker_router
from dom.web.model_settings import JSON_POSTS, is_json, router as model_settings_router
from dom.web.provider_settings import JSON_POSTS as PROVIDER_POSTS, router as provider_settings_router
from dom.web.services_settings import JSON_POSTS as SERVICES_POSTS, router as services_settings_router
from dom.web.spend_settings import JSON_POSTS as SPEND_POSTS, router as spend_settings_router
from dom.web.studio_settings import JSON_POSTS as STUDIO_POSTS, router as studio_settings_router
from dom.web.redirects import router as redirects_router

if TYPE_CHECKING:
    from dom.telegram.handlers import App

log = logging.getLogger("dom.web")
STATIC = Path(__file__).with_name("static")

SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; object-src 'none'; base-uri 'none'; "
        "frame-ancestors 'none'; form-action 'self'"
    ),
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}
# Marks the one 403 that means the sign-in or session ran out. The dashboard clears its private screens only on this
# header (web/src/lib/api.ts): the other plain-text refusals below (wrong origin, wrong fetch site) and a route's JSON 403
# are refusals of one request, not a lapse.
EXPIRED_HEADERS = {"X-Dom-Session": "expired"}
UNVERIFIED_HEADERS = {**SECURITY_HEADERS, "X-Dom-Session": "unverified"}  # the sign-in couldn't be checked: try again, not signed out
VNC_HEADERS = {
    **SECURITY_HEADERS,
    "Content-Security-Policy": (
        "default-src 'self'; object-src 'none'; base-uri 'none'; form-action 'none'; "
        "frame-ancestors 'self'; frame-src 'none'; worker-src 'none'; "
        "img-src 'self' data: blob:; media-src 'self' data: blob:"
    ),
    "X-Frame-Options": "SAMEORIGIN",
}


def loopback_hosts(port: int) -> frozenset[str]:
    """The Host headers a page served from this machine has. Anything else is a DNS-rebinding attempt."""
    return frozenset({f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}"})


def dashboard_hosts(port: int, public_url: str) -> frozenset[str]:
    """Loopback plus the host of the owner's own `web.public_url` (e.g. a Tailscale Serve name that proxies to loopback).
    Its pages' origin is that URL's (auth.request_origin)."""
    public = urlsplit(public_url.strip()).netloc.lower() if public_url.strip() else ""
    return loopback_hosts(port) | ({public} if public else set())


def create_app(dom: App, auth: Auth, *, hosts: frozenset[str] | None = None, login_home: Path | None = None) -> FastAPI:
    """`hosts` limits the Host header (a dashboard on loopback). `login_home` turns on the one-time sign-in link,
    which needs a token-only loopback dashboard."""
    web = FastAPI(openapi_url=None, docs_url=None, redoc_url=None, redirect_slashes=False)
    login = login_home is not None and auth.cookie_ok

    @web.middleware("http")
    async def protect(request: Request, call_next):
        if hosts is not None and request.headers.get("Host", "").lower() not in hosts:
            return PlainTextResponse("Bad host", status_code=400, headers=SECURITY_HEADERS)
        try:
            identity = await auth.authenticate(request)
        except KeysUnavailable:
            return PlainTextResponse("Couldn't check your sign-in. Try again.", status_code=503, headers=UNVERIFIED_HEADERS)
        if identity is None and login and (
            request.method in ("GET", "HEAD") and request.url.path in PUBLIC_GETS
            or request.method == "POST" and request.url.path in PUBLIC_POSTS
        ):
            response = await call_next(request)  # the sign-in page and its one POST: the code is what proves it
        elif identity is None and not (auth.token_only and request.method == "GET" and request.url.path == CALLBACK_PATH):
            if login and request.method == "GET" and request.headers.get("Sec-Fetch-Mode") == "navigate" and request.url.path.startswith("/app"):
                # A page opened in the browser: the sign-in page says how to get a link. The app's own requests get the 403.
                response = RedirectResponse("/app/login", status_code=303)
            else:
                response = PlainTextResponse("Forbidden", status_code=403, headers=EXPIRED_HEADERS)
        elif identity is None:
            # A token-only dashboard has no Access cookie to carry on Google's redirect, so on this one GET path it
            # skips the identity check. The callback authenticates itself: the single-use, unexpired state must match
            # the HttpOnly cookie that only an authenticated owner's connect request set (dom/google.py,
            # dom/web/api_google.py). With Access configured the callback needs an Access identity like any request.
            response = await call_next(request)
        elif (
            request.url.path in HOME_GETS | MEMORY_GETS | SEARCH_GETS | ONBOARDING_GETS | TALK_GETS | JOBS_GETS | CHAT_GETS | BETWEEN_GETS | ACCESS_GETS | TODAY_GETS
            or request.url.path == STICKER_PREVIEWS
            or request.url.path.startswith((
                api_artifacts.PREFIX, MEDIA_GET_PREFIX, TRACE_GET_PREFIX, WORLD_GET_PREFIX, FILES_GET_PREFIX, GUEST_FILES_GET_PREFIX, JOBS_GET_PREFIX,
                f"{STICKER_PREVIEWS}/", f"{STICKER_SETS}/",
            ))
        ) and not fetch_site_ok(request, identity):
            response = PlainTextResponse("Forbidden", status_code=403)
        elif request.method not in ("GET", "HEAD") and not (
            request.method == "POST"
            and (api_artifacts.WRITE_PATH.fullmatch(request.url.path) or request.url.path in (
                JSON_POSTS | PROVIDER_POSTS | STUDIO_POSTS | SPEND_POSTS | SERVICES_POSTS | VIEWER_JSON_POSTS | CHAT_POSTS
                | MEMORY_POSTS | ACTIVITY_POSTS | WORK_POSTS | JOBS_POSTS | WAITING_POSTS | SYSTEM_POSTS | GOALS_POSTS | NOTICINGS_POSTS | MEDIA_POSTS | BETWEEN_POSTS
                | WORLD_POSTS | TALK_POSTS | ACCESS_POSTS | GOOGLE_POSTS | ASSISTANT_POSTS | FILES_POSTS | GUEST_FILES_POSTS
                | ONBOARDING_POSTS | TODAY_POSTS | (LOGIN_POSTS if login else set())
            ))
            and is_json(request) and "Origin" in request.headers
            and same_origin(request, identity, auth.public_url)
        ):
            response = PlainTextResponse("Forbidden", status_code=403)
        else:
            response = await call_next(request)
        if identity and request.url.path.startswith(VNC_PATH) and response.status_code < 300:
            response.headers.update(VNC_HEADERS)
            origin = request_origin(request, identity, auth.public_url)
            if origin is not None:
                scheme, host, port = origin
                if re.fullmatch(r"[a-zA-Z0-9.:-]+", host):
                    authority = f"[{host}]" if ":" in host else host
                    socket_scheme = "wss" if scheme == "https" else "ws"
                    response.headers["Content-Security-Policy"] += (
                        f"; connect-src 'self' {socket_scheme}://{authority}:{port}{VNC_SOCKET}"
                    )
        else:
            response.headers.update(SECURITY_HEADERS)
            if identity and response.status_code in (200, 304) and (
                BUNDLE.fullmatch(request.url.path) or FONT.fullmatch(request.url.path)
            ):
                response.headers["Cache-Control"] = BUNDLE_CACHE
            if identity and request.url.path == PICKER_PATH and response.status_code < 300:
                response.headers.update(PICKER_HEADERS)  # the one page that loads Google's Picker
        return response

    @web.exception_handler(artifacts.ArtifactError)
    async def artifact_error(request: Request, error: artifacts.ArtifactError):
        return JSONResponse({"detail": str(error)}, status_code=error.status)

    @web.exception_handler(Exception)
    async def server_error(request: Request, error: Exception):
        return PlainTextResponse("Internal server error", status_code=500, headers=SECURITY_HEADERS)

    web.state.dom = dom
    web.state.auth = auth
    if login:
        web.include_router(login_router(login_home, lambda: auth.sessions, "/app", auth.public_url))
    web.include_router(redirects_router)
    web.include_router(onboarding_router)
    web.include_router(today_router)
    web.include_router(api_router)
    web.include_router(access_router)
    web.include_router(google_router)
    web.include_router(picker_router)
    web.include_router(chats_router)
    web.include_router(memory_router)
    web.include_router(activities_router)
    web.include_router(media_router)
    web.include_router(world_router)
    web.include_router(search_router)
    web.include_router(work_router)
    web.include_router(jobs_router)
    web.include_router(api_artifacts.router)
    web.include_router(files_router)
    web.include_router(guest_files_router)
    web.include_router(waiting_router)
    web.include_router(goals_router)
    web.include_router(noticings_router)
    web.include_router(between_router)
    web.include_router(system_router)
    web.include_router(talk_router)
    web.include_router(desktop_router)
    web.include_router(model_settings_router)
    web.include_router(provider_settings_router)
    web.include_router(studio_settings_router)
    web.include_router(spend_settings_router)
    web.include_router(assistant_router)
    web.include_router(services_settings_router)
    web.mount("/static", DashboardFiles(directory=STATIC), name="static")

    return web


class DashboardServer(uvicorn.Server):
    # Telegram polling owns SIGINT and SIGTERM in the shared process.
    def capture_signals(self):
        return nullcontext()


async def _serve(server: DashboardServer, listener) -> None:
    try:
        await server.serve(sockets=[listener])
    except SystemExit as exit_:  # uvicorn calls sys.exit when it fails to start; that must not stop Dom
        raise RuntimeError(f"uvicorn exited with status {exit_.code}") from None


def _report_exit(server: DashboardServer, task: asyncio.Task) -> None:
    if task.cancelled():
        return
    if (error := task.exception()) is not None:
        log.error("Dashboard stopped: %s: %s. Dom keeps running without it.", type(error).__name__, error)
    elif not server.should_exit:
        log.error("Dashboard stopped unexpectedly. Dom keeps running without it.")


@asynccontextmanager
async def serving(dom: App, auth: Auth | None, *, carried_session: str | None = None):
    """Run the dashboard. `carried_session` is the hash of a setup-mode session that stays signed in after handover."""
    if auth is None:
        yield
        return
    settings = dom.config.web
    if not settings.bind.strip():
        raise ValueError("web.bind must name a listening address.")
    if auth.cookie_ok:
        auth.sessions = StoreSessions(dom.store, auth.dev_token)
        if carried_session:
            await auth.sessions.adopt(carried_session)
    if not APP_INDEX.is_file():
        log.warning("%s Until then /app shows only that.", NOT_BUILT)
    server = DashboardServer(uvicorn.Config(
        create_app(
            dom, auth, hosts=dashboard_hosts(settings.port, settings.public_url) if auth.token_only else None, login_home=dom.config.home,
        ), host=settings.bind, port=settings.port,
        proxy_headers=False, access_log=False, timeout_graceful_shutdown=10,
        server_header=False, date_header=False,
    ))
    try:
        bound = server.config.bind_socket()  # uvicorn exits the process on failure
    except (OSError, SystemExit) as error:
        log.error(
            "Dashboard not started: cannot listen on %s:%s (%s). Dom keeps running without it.",
            settings.bind, settings.port, error,
        )
        yield
        return
    with bound as listener:
        task = asyncio.create_task(_serve(server, listener))
        task.add_done_callback(partial(_report_exit, server))
        try:
            yield
        finally:
            server.should_exit = True
            await asyncio.wait({task})
