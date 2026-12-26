"""The Today page's outside sources (0.21): which ones the owner shows there, and one read of one of them.

GET  /api/today/sources  every source: set up or not, shown or not, and a revision of that. Local state only.
POST /api/today/sources  shows or hides one source, given the revision the page showed.
GET  /api/today/feed     rows from one source that is set up and shown, given its revision. Reads that one source only.

A source is shown only with the owner's consent, kept per source in `kv`. Travel and the `.env` services start hidden
and a consent holds only for the owner and the Google connection or settings it was given for. Tasks and shared
calendars start shown: their own Google switch and chosen calendars were already the opt-in. Hiding a source here
changes no Google permission.

The revision moves with the consent, the settings, the connection and the switches. A read is checked against it before
every request it makes and again before anything is returned, so what was read under an earlier one is thrown away.

Owner only. The GETs are fetch-site guarded and the POST is same-origin JSON (dom/web/app.py).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import Field

from dom import today_google, today_mail, today_services
from dom.google import allows
from dom.web.model_settings import _input
from dom.web.shared import StrictTypes, owner_app

if TYPE_CHECKING:
    from dom.telegram.handlers import App

log = logging.getLogger("dom.web")
router = APIRouter()
SOURCES_PATH, FEED_PATH = "/api/today/sources", "/api/today/feed"
GUARDED_GETS = {SOURCES_PATH, FEED_PATH}
JSON_POSTS = {SOURCES_PATH}

LABELS = {
    "travel": "Travel (Gmail)", "tasks": "Google Tasks", "calendars": "Shared calendars",
    "github": "GitHub", "home_assistant": "Home Assistant", "proxmox": "Proxmox",
}
KEYS = tuple(LABELS)
GOOGLE_SWITCHES = {"travel": ("gmail_read",), **today_google.SOURCES}
SHOWN_BY_DEFAULT = ("tasks", "calendars")
CONSENT_PREFIX = "today:source:"
FEED_SECONDS = 20.0  # all of one read, waiting for another tab's included
CHANGED = "This source changed. Refresh to try again."


class _Stale(Exception):
    """The read's permission is no longer the one it started under."""


@dataclass(frozen=True)
class _Source:
    configured: bool
    enabled: bool
    detail: str
    blocked: str  # the feed status while it is not configured
    revision: str
    binding: str  # what a consent given now would be for
    stamp: str  # the service settings read, "" for Google
    saved: str | None  # the consent row as read, for compare-and-swap


class SourceInput(StrictTypes):
    source: Literal[KEYS]  # type: ignore[valid-type]
    revision: str = Field(pattern=r"^[0-9a-f]{32}$")
    enabled: bool


def _digest(*parts: object) -> str:
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


async def _source(app: App, key: str) -> _Source:
    """One source as it stands now. Asks nothing of any service."""
    configured, detail, blocked, bound, moved, stamp = False, "Couldn't check this source.", "failed", None, [], ""
    try:
        if key in GOOGLE_SWITCHES:
            g = app.google
            # Tickets carry the connection and the in-memory epochs, so off-and-on again is not the same as before.
            tickets = [await g.ticket(name) for name in GOOGLE_SWITCHES[key]]
            state = await g.state()
            blocked = "off" if state["status"] == "connected" else "disconnected"
            moved = [[ticket.connection, ticket.switch_epoch, ticket.link_epoch] for ticket in tickets]
            bound = tickets[0].connection
            if key == "travel":
                configured, detail = allows(state, "gmail_read"), today_google.why_not(state, GOOGLE_SWITCHES[key])
            else:
                found = await today_google.status(app, key)
                configured, detail = found["configured"] and found["enabled"], found["detail"]
            if key == "calendars":
                moved.append(await g.shared_calendars())
        else:
            stamp, detail = await today_services.inspect(app, key)
            configured, blocked, bound = bool(stamp), "disconnected", stamp
    except Exception as exc:  # one broken source must not hide the others; its text could quote a setting
        log.warning("today %s status failed: %s", key, type(exc).__name__)
        configured, detail = False, "Couldn't check this source."
    binding = _digest(key, app.owner_id, bound)
    saved = await app.store.kv_get(CONSENT_PREFIX + key)
    try:
        consent = json.loads(saved) if saved is not None else {}
    except ValueError:
        consent = {}
    if not isinstance(consent, dict):
        consent = {}
    if key in SHOWN_BY_DEFAULT:  # a saved "hidden" (or a row that can't be read) holds whatever has changed since
        wanted = saved is None or consent.get("enabled") is True
    else:
        wanted = consent.get("enabled") is True and consent.get("binding") == binding
    if key == "travel" and configured and not wanted and consent.get("enabled") is True:
        detail = "Google reconnected. Show Travel again to read from this account."
    revision = _digest(binding, moved, configured, saved)[:32]
    return _Source(configured, configured and wanted, detail, blocked, revision, binding, stamp, saved)


async def _listing(app: App) -> dict:
    found = await asyncio.gather(*(_source(app, key) for key in KEYS))
    return {"sources": [
        {"key": key, "label": LABELS[key], "configured": source.configured, "enabled": source.enabled,
         "detail": source.detail, "revision": source.revision}
        for key, source in zip(KEYS, found)
    ]}


@router.get(SOURCES_PATH)
async def read_sources(request: Request) -> dict:
    return await _listing(owner_app(request))


@router.post(SOURCES_PATH)
async def save_source(request: Request) -> dict:
    app = owner_app(request)
    body = await _input(request, SourceInput)
    source = await _source(app, body.source)
    if body.revision != source.revision:
        raise HTTPException(409, CHANGED)
    if body.enabled and not source.configured:
        raise HTTPException(409, source.detail or "Set this source up first.")
    row = CONSENT_PREFIX + body.source
    value = json.dumps({"enabled": body.enabled, "binding": source.binding, "nonce": secrets.token_hex(8)})
    if source.saved is None:
        kept = await app.store.kv_claim(row, value)
    else:
        kept = await app.store.kv_swap(row, source.saved, value)
    if not kept:
        raise HTTPException(409, CHANGED)
    app.google.forget_today(body.source)
    return await _listing(app)


async def _read(app: App, key: str, source: _Source, before_read: Callable[[], Awaitable[None]]) -> dict:
    if key == "travel":
        return await today_mail.read(app, before_read)
    if key in GOOGLE_SWITCHES:
        return await today_google.read(app, key, before_read)
    return await today_services.read(app, key, before_read, source.stamp)


def _result(status: str, detail: str) -> dict:
    return {"status": status, "detail": detail, "items": []}


@router.get(FEED_PATH)
async def read_feed(request: Request, source: str = "", revision: str = "") -> dict:
    app = owner_app(request)
    if source not in LABELS:
        raise HTTPException(422, "Choose one of the supported values.")
    allowed = await _source(app, source)
    if revision != allowed.revision:
        raise HTTPException(409, CHANGED)
    if not allowed.configured:
        return _result(allowed.blocked, allowed.detail)
    if not allowed.enabled:
        return _result("off", "Not shown on Today.")

    async def before_read() -> None:
        now = await _source(app, source)
        if not now.enabled or now.revision != allowed.revision:
            raise _Stale

    try:
        try:
            async with asyncio.timeout(FEED_SECONDS):
                result = await _read(app, source, allowed, before_read)
        except _Stale:
            raise
        except TimeoutError:
            result = _result("failed", f"{LABELS[source]} didn't answer in time.")
        except Exception as exc:  # the type only: an exception's text could quote what was read
            log.warning("today %s feed failed: %s", source, type(exc).__name__)
            result = _result("failed", f"Couldn't read {LABELS[source]}. Try again.")
        await before_read()  # the last look, with nothing awaited between it and the answer
    except _Stale:
        raise HTTPException(409, CHANGED) from None
    return result
