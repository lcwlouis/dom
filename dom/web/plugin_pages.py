"""The apps origin (plugins-as-builds spec §7): approved plugins' pages, on a listener and hostname of their own.

It is a separate FastAPI app with nothing of the dashboard's: no owner API, no static files, no
cookies, no Cloudflare Access. Its public hostname is not the dashboard's, so nothing a page does can be same-origin
with the dashboard. Off unless `[plugins.pages]` is enabled with an `origin`.

- `GET /o/<ticket>`: a single-use ticket (10 minutes) becomes a session (in memory: a restart ends every session) and
  the shell (dom.plugins.pages.shell_document) with a single-use frame URL. The owner gets tickets from the
  dashboard's Open page; anyone else gets one from `/api/open`.
- `GET /m` and `POST /api/open`: a page shared into a chat (`Pages.share`, a Mini App direct link with the share id as
  its start parameter) opens as a Telegram Mini App. `/m` sends the viewer's signed Telegram sign-in to `/api/open`,
  which gives a ticket only when the sign-in is Telegram's for this bot (HMAC with the bot token) and at most 10 minutes
  old, the share is live, the plugin approved and its page offered in that chat's scope, the chat approved, and the
  viewer in it (the friend or the owner in a DM; a member, asked of Telegram, in a group). A share is pinned to the
  chat it was first opened from, so a forwarded link opens nothing elsewhere. A viewer is known to the page only by an
  id that differs per plugin and chat.
- `GET /f/<token>`: the frame's document, once, built from exactly the approved bytes, with FRAME_CSP and the CSP
  sandbox directive as headers.
- `POST /api/call`: one of the plugin's own tools offered in the session's chat scope, by the same path Dom's own calls
  take (dom.plugins.tools.run_tool: scope, 4 KB of args, private notes, the leak check, the approved hash). The
  session is the `X-Dom-Session` header, never a cookie. 30 calls a minute per viewer and 120 per chat.
- `POST /api/send`: a page with `send = true` posts a PNG, JPEG, PDF or CSV it made into the session's own chat (the
  request has no target), checked by content, images re-encoded, and held back on a private note or the chat's leak
  check. 3 per viewer in 10 minutes, 10 per chat an hour.
- `POST /api/confirm`: only the shell has the session header. After review it exchanges the declared submission
  for a one-use grant for /api/call. The local picker never sends a file or its metadata.
- Legacy stored files expire separately. Template sessions cannot use any file storage or posting route.

Every answer is bare: a 404 or 403 says nothing about why.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import hmac
import json
import logging
import re
import secrets
import time
from collections import deque
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from functools import partial
from urllib.parse import parse_qsl, urlsplit

import uvicorn
from aiogram.utils.web_app import check_webapp_signature
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

from dom import guard
from dom.plugins import page_media, pages, uploads
from dom.plugins.manifest import Plugin
from dom.plugins.tools import run_tool
from dom.plugins.trial import LINK_PUNCTUATION
from dom.tools import TurnCtx
from dom.usage import ModelCallSkipped, check_model_allowed, model_request

log = logging.getLogger(__name__)

TICKET_SECONDS = 600
FRAME_SECONDS = 60
SESSION_SECONDS = 3600
CALLS_PER_MINUTE = 30  # per viewer, across their sessions
CHAT_CALLS_PER_MINUTE = 120
PAGE_CALLS_PER_MINUTE = 240  # every page together, so pages can't keep Dom's own plugin calls busy
OPENS_PER_SHARE = 20  # a minute, counted only for viewers who passed every check
USER_OPENS_PER_MINUTE = 10  # per signed-in Telegram user, whatever they open
MEMBER_CHECKS_PER_MINUTE = 60  # every chat together: what signed-in users can make Dom ask Telegram
SESSIONS_PER_VIEWER = 3  # open pages per viewer of a plugin; the oldest closes
SEND_BYTES = 2 * 1024 * 1024
SEND_BODY_BYTES = SEND_BYTES * 4 // 3 + 4096  # base64, and the caption and name
CAPTION_CHARS = 200
SENDS_PER_VIEWER = 3
SEND_VIEWER_SECONDS = 600
SENDS_PER_CHAT = 10
SEND_CHAT_SECONDS = 3600
LEAK_TEXT = 20_000  # characters of a file's text Jev reads; the private-text check reads all of it
MEDIA_WAITING = 4  # files waiting to be checked (one at a time) before more are turned away as busy
HELD_NOTICES_PER_HOUR = 3  # per chat: more held posts are logged, not each told to the owner
UPLOADS_PER_VIEWER = 5  # an hour
UPLOAD_CHECKS_PER_VIEWER = 2 * UPLOADS_PER_VIEWER  # bound decoding work even for rejected files
UPLOAD_BODY_BYTES = uploads.FILE_BYTES * 4 // 3 + 1024  # base64
UPLOAD_ID = re.compile(r"[A-Za-z0-9_-]{22}")
DOWNLOAD_SECONDS = 120
DOWNLOAD_CSP = "sandbox; default-src 'none'"
LIVE_SHARES_PER_CHAT = 5
SHARE_DAYS = 7
INIT_DATA_SECONDS = 600  # how old a Telegram sign-in may be
INIT_DATA_FUTURE = 60  # clock skew allowed the other way
INIT_DATA_BYTES = 4096
MEMBER_SECONDS = 600  # a group member stays one this long before Telegram is asked again
VIEWER_KEY = "plugin-pages:viewer-key"
SHARE_ID = re.compile(r"[A-Za-z0-9_-]{22}")
MEMBER_STATUSES = {"creator", "administrator", "member"}
CHAT_TYPES = {"owner_dm": {"sender", "private"}, "friend_dm": {"sender", "private"}, "group": {"group", "supergroup"}}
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


class BusyError(Exception):
    """Too many files are waiting to be checked."""


@dataclass
class Session:
    plugin: str
    digest: str
    scope: str
    chat_id: int
    sender_id: int | None
    viewer: dict
    expires: float
    share: str | None = None  # checked live again on every call
    telegram: bool = False  # opened in Telegram, whose web client frames it
    template: bool = False
    confirmation: pages.Confirmation = field(default_factory=pages.Confirmation)


@dataclass
class Ticket:
    session: Session
    expires: float


class Pages:
    """Tickets, frames and sessions, in memory, each single-use or short-lived."""

    def __init__(self, app, *, clock=time.monotonic, wall=time.time):
        self.app = app
        self.clock = clock
        self.wall = wall
        settings = app.config.plugins.pages
        # Pinned at start, after `problem` passed: a config reloaded later can't move links, the Origin check or the
        # policies to a hostname that wasn't checked (the listener's own bind and port are fixed at start too).
        self._origin = settings.origin if settings.enabled and settings.origin else None
        self.mini_app = settings.mini_app if self._origin else ""
        self.tickets: dict[str, Ticket] = {}
        self.frames: dict[str, tuple[str, float]] = {}  # frame token: session token
        self.sessions: dict[str, Session] = {}
        self.windows: dict[tuple, deque] = {}  # rate limits: the times of the last minute's hits
        self.members: dict[tuple[int, int], float] = {}  # (chat, user): until when Telegram's "member" holds
        self.seen: dict[str, float] = {}  # sign-ins already used, by hash: each open needs a fresh one from Telegram
        self.downloads: dict[str, tuple[dict, float]] = {}  # single-use PDF links: the upload's row
        self._viewer_key: bytes | None = None
        self._key_lock = asyncio.Lock()
        self._media = asyncio.Semaphore(1)  # a PDF can take seconds and hundreds of MB to read: one at a time
        self._media_waiting = 0

    @property
    def origin(self) -> str | None:
        return self._origin

    def _prune(self) -> None:
        now = self.clock()
        for table, expiry in ((self.tickets, lambda item: item.expires), (self.frames, lambda item: item[1]),
                              (self.sessions, lambda item: item.expires), (self.members, lambda item: item),
                              (self.seen, lambda item: item), (self.downloads, lambda item: item[1])):
            for key in [key for key, item in table.items() if expiry(item) <= now]:
                del table[key]
            while len(table) > MAX_PENDING:
                del table[next(iter(table))]
        for key in [key for key, hits in self.windows.items() if not hits or hits[-1] <= now - SEND_CHAT_SECONDS]:
            del self.windows[key]
        while len(self.windows) > 4 * MAX_PENDING:
            del self.windows[next(iter(self.windows))]

    def _over(self, key: tuple, limit: int, seconds: int = 60) -> bool:
        """Count a hit against `key`; True (and not counted) when it already had `limit` in the last `seconds`."""
        now = self.clock()
        hits = self.windows.setdefault(key, deque())
        while hits and hits[0] <= now - seconds:
            hits.popleft()
        if len(hits) >= limit:
            if len(hits) == limit:  # said once a window, not on every refused call
                log.warning("plugin pages: %s reached its limit of %s in %s s", key[0], limit, seconds)
                hits.append(now)
            return True
        hits.append(now)
        return False

    async def viewer_id(self, plugin: str, chat_id: int, user_id: int) -> str:
        """The page's id for a viewer: the same in one plugin and chat, unlinkable across them, never their Telegram
        id. Keyed by a secret of Dom's own, kept in kv."""
        async with self._key_lock:  # one key, even when the first two opens come at once
            if self._viewer_key is None:
                key = await self.app.store.kv_get(VIEWER_KEY)
                if not key:
                    key = secrets.token_hex(32)
                    await self.app.store.kv_set(VIEWER_KEY, key)
                self._viewer_key = bytes.fromhex(key)
        return hmac.new(self._viewer_key, f"{plugin}\n{chat_id}\n{user_id}".encode(), hashlib.sha256).hexdigest()[:32]

    async def _approved(self, name: str, digest: str | None = None) -> Plugin | None:
        for plugin in await self.app.plugins.approved():
            if plugin.manifest.name == name and (digest is None or plugin.hash == digest):
                return plugin if plugin.manifest.page is not None else None
        return None

    async def owner_link(self, name: str, *, share_id: str | None = None) -> str:
        """A single-use link that opens the approved plugin's page for the owner. ValueError says why there is none."""
        if self.origin is None:
            raise ValueError("Plugin pages are off. Set [plugins.pages] enabled and origin first.")
        plugin = await self._approved(name)
        if plugin is None:
            raise ValueError("That plugin isn't approved or has no page.")
        owner = self.app.owner_id
        if owner is None:
            raise ValueError("Dom has no owner yet.")
        scope, chat = "owner_dm", owner
        if share_id is not None:
            # The dashboard authenticates the owner. Only the live share can select a group.
            share = await self._live_share(share_id) if SHARE_ID.fullmatch(share_id) else None
            if (not share or share["plugin"] != name or share["scope"] != "group"
                    or "group" not in plugin.manifest.page.scopes):
                raise ValueError("That group page is no longer shared.")
            scope, chat = "group", int(share["chat_id"])
            if chat >= 0 or not await self._chat_approved(chat):
                raise ValueError("That group isn't approved.")
            if self._over(("user opens", owner), USER_OPENS_PER_MINUTE):
                raise ValueError("Too many page opens. Try again in a minute.")
            # Ask again on each dashboard launch, even after a recent Telegram open.
            self.members.pop((chat, owner), None)
            if await self._in_chat(chat, scope, owner) is not True:
                raise ValueError("Telegram couldn't confirm you're a member of this group.")
            if self._over(("share opens", share_id), OPENS_PER_SHARE):
                raise ValueError("Too many page opens. Try again in a minute.")
        elif "owner_dm" not in plugin.manifest.page.scopes:
            raise ValueError("That page isn't offered in your DM.")
        viewer = {"scope": scope, "owner": True, "id": await self.viewer_id(name, chat, owner)}
        session = Session(name, plugin.hash, scope, chat, owner, viewer, 0, share=share_id)
        return f"{self.origin}/o/{self._ticket(session)}"

    def _ticket(self, session: Session) -> str:
        self._prune()
        ticket = secrets.token_urlsafe(24)
        self.tickets[ticket] = Ticket(session, self.clock() + TICKET_SECONDS)
        return ticket

    async def open(self, ticket: str) -> tuple[str, Session] | None:
        """The shell for a ticket, once, and its new session. None for anything else."""
        self._prune()
        found = self.tickets.pop(ticket, None)
        if found is None or self.origin is None:
            return None
        session = found.session
        plugin = await self._approved(session.plugin, session.digest)
        if plugin is None or await self._still_allowed(session) is not True:
            return None
        mine = [token for token, other in self.sessions.items()
                if (other.plugin, other.viewer["id"]) == (session.plugin, session.viewer["id"])]
        for token in mine[:max(0, len(mine) - SESSIONS_PER_VIEWER + 1)]:  # oldest first: a viewer can't crowd others out
            del self.sessions[token]
        session.expires = self.clock() + SESSION_SECONDS
        token, frame = secrets.token_urlsafe(32), secrets.token_urlsafe(24)
        self.sessions[token] = session
        session.template = plugin.manifest.page.uploads
        if not session.template:
            self.frames[frame] = (token, self.clock() + FRAME_SECONDS)
        config = {"call": "/api/call", "viewer": session.viewer, "headers": {"X-Dom-Session": token}}
        if plugin.manifest.page.send and not session.template:
            config["send"] = "/api/send"
        audience = "Your private chat"
        if session.scope == "group" and (session.template or not session.telegram):
            chat = await self.app.store.get_chat_auth_status(str(session.chat_id))
            audience = f"Everyone in group {chat.get('title') or session.chat_id} ({session.chat_id})"
        if session.template:
            config.update(pages.intake_config(plugin, audience), confirm="/api/confirm")
        banner = audience if session.scope == "group" and not session.telegram else None
        return pages.shell_document(plugin.manifest.page.title, f"/f/{frame}", config, audience=banner), session

    async def frame(self, token: str) -> tuple[str, Session] | None:
        """The frame's document for its session, once."""
        self._prune()
        found = self.frames.pop(token, None)
        session = self.sessions.get(found[0]) if found else None
        if session is None:
            return None
        plugin = await self._approved(session.plugin, session.digest)
        if plugin is None or await self._still_allowed(session) is not True:
            return None
        try:
            return pages.frame_document(plugin), session
        except ValueError:
            return None

    # ---- shares: a page in a chat, opened as a Telegram Mini App --------------------------------------------------

    async def share(self, name: str, chat_id: int, scope: str, posted_by: str) -> tuple[str, str, bool]:
        """Share an approved plugin's page into an approved chat: (its Mini App link, the share id, whether the share is
        new rather than the plugin's live one there, given another week). ValueError says why there is none."""
        if self.origin is None:
            raise ValueError("Plugin pages are off. Set [plugins.pages] enabled and origin first.")
        if not self.mini_app:
            raise ValueError("Pages can't be shared yet: the Telegram Mini App isn't set up ([plugins.pages] mini_app).")
        plugin = await self._approved(name)
        if plugin is None:
            raise ValueError("That plugin isn't approved or has no page.")
        if scope not in plugin.manifest.page.scopes:
            raise ValueError("That page isn't offered in this chat.")
        if (await self.app.store.get_chat_auth_status(str(chat_id)))["authorization_status"] != "approved":
            raise ValueError("Pages can only be shared into a chat you approved.")
        now = datetime.now(timezone.utc)
        share = await self.app.store.create_plugin_share(
            secrets.token_urlsafe(16), name, chat_id, scope, posted_by, now.isoformat(),
            (now + timedelta(days=SHARE_DAYS)).isoformat(), live_limit=LIVE_SHARES_PER_CHAT,
        )
        if share is None:
            raise ValueError(f"This chat already has {LIVE_SHARES_PER_CHAT} live shared pages. Stop one first.")
        share_id, new = share
        return f"{self.mini_app}?startapp={share_id}", share_id, new

    async def stop_share(self, share: str) -> bool:
        stopped = await self.app.store.stop_plugin_share(share)
        for token in [token for token, session in self.sessions.items() if session.share == share]:
            del self.sessions[token]
        return stopped

    async def _live_share(self, share: str) -> dict | None:
        row = await self.app.store.plugin_share(share)
        if row is None or row["revoked_at"] is not None:
            return None
        try:
            if datetime.fromisoformat(row["expires_at"]) <= datetime.now(timezone.utc):
                return None
        except ValueError:
            return None
        return row

    def _signed_in(self, init_data: object) -> dict | None:
        """The fields of a Telegram Mini App sign-in made for this bot in the last 10 minutes, or None."""
        token = getattr(self.app.bot, "token", None)
        if not isinstance(init_data, str) or not token or not 0 < len(init_data.encode()) <= INIT_DATA_BYTES:
            return None
        try:
            pairs = parse_qsl(init_data, strict_parsing=True, max_num_fields=32)
        except ValueError:
            return None
        fields = dict(pairs)
        if len(fields) != len(pairs) or not check_webapp_signature(token, init_data):
            return None  # a key given twice could be read one way here and signed another
        try:
            age = self.wall() - int(fields.get("auth_date", ""))
            user = json.loads(fields.get("user", ""))
        except ValueError:
            return None
        if not -INIT_DATA_FUTURE <= age <= INIT_DATA_SECONDS or not isinstance(user, dict):
            return None
        if not isinstance(user.get("id"), int) or isinstance(user.get("id"), bool):
            return None
        return {**fields, "user_id": user["id"]}

    async def _in_chat(self, chat: int, scope: str, user: int) -> bool | None:
        """Whether the user is in the chat now; None when Telegram may not be asked again this minute."""
        owner = self.app.owner_id
        if scope == "owner_dm":
            return owner is not None and user == owner == chat
        if scope == "friend_dm":
            return user == chat
        if self.members.get((chat, user), 0) > self.clock():
            return True
        if self._over(("member checks",), MEMBER_CHECKS_PER_MINUTE):
            return None
        try:
            member = await self.app.bot.get_chat_member(chat_id=chat, user_id=user)
        except Exception as error:  # Telegram can't say: not a member, for now
            log.warning("plugin pages: could not check a member of chat %s: %s", chat, type(error).__name__)
            return False
        status = str(getattr(member, "status", ""))
        status = getattr(getattr(member, "status", None), "value", status)
        if status in MEMBER_STATUSES or (status == "restricted" and getattr(member, "is_member", False) is True):
            self.members[(chat, user)] = self.clock() + MEMBER_SECONDS
            return True
        return False

    async def _chat_approved(self, chat: int) -> bool:
        return (await self.app.store.get_chat_auth_status(str(chat)))["authorization_status"] == "approved"

    async def _still_allowed(self, session: Session) -> bool | None:
        """A shared page's session holds while its share is live, its chat approved and its viewer in the chat (asked
        of Telegram again once the 10 minutes are up). None when Telegram may not be asked this minute."""
        if session.share is None:
            return True
        if not session.telegram and self.app.owner_id != session.sender_id:
            return False
        if await self._live_share(session.share) is None or not await self._chat_approved(session.chat_id):
            return False
        return await self._in_chat(session.chat_id, session.scope, session.sender_id)

    async def open_share(self, init_data: object) -> tuple[int, str | None]:
        """(200, a ticket) for a viewer allowed to open the share their Mini App sign-in names; (403 or 429, None).
        Only HMAC work happens before the sign-in passes, and every later limit is counted per signed-in user or only
        for viewers who passed, so nobody can use up the opens of a chat they aren't in."""
        self._prune()
        if self.origin is None or not self.mini_app:
            return 403, None
        fields = self._signed_in(init_data)
        if fields is None or fields["hash"] in self.seen:
            return 403, None
        self.seen[fields["hash"]] = self.clock() + INIT_DATA_SECONDS + INIT_DATA_FUTURE
        user, share_id = fields["user_id"], fields.get("start_param", "")
        if self._over(("user opens", user), USER_OPENS_PER_MINUTE):
            return 429, None
        if not SHARE_ID.fullmatch(share_id) or not fields.get("chat_instance"):
            return 403, None
        share = await self._live_share(share_id)
        if share is None:
            return 403, None
        plugin = await self._approved(share["plugin"])
        chat, scope = int(share["chat_id"]), share["scope"]
        if (plugin is None or scope not in plugin.manifest.page.scopes or fields.get("chat_type") not in CHAT_TYPES[scope]
                or not await self._chat_approved(chat)):
            return 403, None
        member = await self._in_chat(chat, scope, user)
        if member is not True:
            return (429 if member is None else 403), None
        if self._over(("share opens", share_id), OPENS_PER_SHARE):
            return 429, None
        if not await self.app.store.pin_share_chat_instance(share_id, fields["chat_instance"]):
            return 403, None
        owner = user == self.app.owner_id
        viewer = {"scope": scope, "owner": owner, "id": await self.viewer_id(plugin.manifest.name, chat, user)}
        return 200, self._ticket(Session(plugin.manifest.name, plugin.hash, scope, chat, user, viewer, 0,
                                         share=share_id, telegram=True))

    async def send(self, token: str, data: object, caption: object, name: object) -> tuple[int, dict]:
        """Post an image or file a `send = true` page made into the session's own chat, never another: the request
        names no chat. Checked by content, images re-encoded, the caption and the file's text held back when they
        match a private note or the chat's leak check says so (spec §7)."""
        self._prune()
        session = self.sessions.get(token)
        if session is None:
            return 404, {"ok": False, "error": "This page has expired. Open it again."}
        plugin = await self._approved(session.plugin, session.digest)
        if plugin is None or plugin.manifest.page.uploads or not plugin.manifest.page.send:
            return 403, {"ok": False, "error": "This page can't post into the chat."}
        allowed = await self._still_allowed(session)
        if not allowed:
            if allowed is False:
                self.sessions.pop(token, None)
            return (404, {"ok": False, "error": "This page was stopped or changed. Open it again."}) if allowed is False \
                else (429, {"ok": False, "error": "Too many tries. Wait a minute."})
        if not isinstance(data, str) or not isinstance(caption, str) or not isinstance(name, str) or len(name) > 100:
            return 400, {"ok": False, "error": "Send a file and, if you like, a caption."}
        caption = " ".join(caption.split())
        if len(caption) > CAPTION_CHARS:
            return 400, {"ok": False, "error": f"A caption can be at most {CAPTION_CHARS} characters."}
        try:
            raw = base64.b64decode(data, validate=True)
        except (binascii.Error, ValueError):
            return 400, {"ok": False, "error": "The file didn't arrive whole."}
        if len(raw) > SEND_BYTES:
            return 413, {"ok": False, "error": "Files can be at most 2 MB."}
        busy = (429, {"ok": False, "error": "Too many posts from this page just now. Try again later."})
        if self._over(("viewer sends", session.plugin, session.viewer["id"]), SENDS_PER_VIEWER, SEND_VIEWER_SECONDS):
            return busy
        try:
            media = await self.checked(page_media.prepare_send, raw, name)
        except ValueError as error:
            return 415, {"ok": False, "error": str(error)}
        except BusyError:
            return 503, {"ok": False, "busy": True, "error": "Dom is busy checking other files. Try again soon."}
        title = plugin.manifest.page.title
        if await self._held(session, title, caption, media.text):
            return 200, {"ok": False, "error": "Not posted: it looked like it held private information."}
        if self._over(("chat sends", session.chat_id), SENDS_PER_CHAT, SEND_CHAT_SECONDS):  # only posts that would go
            return busy
        return await self._post(session, title, caption, media)

    async def checked(self, check, *args):
        """Run a file check in a thread, one at a time; BusyError when too many are already waiting."""
        if self._media_waiting >= MEDIA_WAITING:
            raise BusyError
        self._media_waiting += 1
        try:
            async with self._media:
                return await asyncio.to_thread(check, *args)
        finally:
            self._media_waiting -= 1

    async def _held(self, session: Session, title: str, caption: str, text: str) -> bool:
        """Whether a send must not go out: never in the owner's own DM; elsewhere, a private note anywhere in the
        caption or the file's text, or, while the leak check is on, a score at the cutoff or no score at all."""
        if session.scope == "owner_dm":
            return False
        app, texts = self.app, [item for item in (caption, text) if item]
        if not texts:
            return False
        try:
            await asyncio.to_thread(guard.check_local_private_text, app.config, app.home, texts)
        except ValueError:
            held = True
        else:
            held = False
            if app.config.leak_cutoff is not None and app.jev is None:  # no Jev endpoint: as if Jev gave no score
                held = True
            elif app.config.leak_cutoff is not None:
                dispatch = getattr(app, "dispatch", None)

                async def allowed() -> bool:
                    return dispatch is None or await dispatch.model_allowed(session.chat_id)

                try:
                    with model_request("guard", session.chat_id, allowed):
                        await check_model_allowed()
                        score = await guard.chat_leak_score(app, app.jev, session.chat_id,
                                                            "\n".join(texts)[:LEAK_TEXT])
                except ModelCallSkipped:
                    score = None
                except Exception as error:  # an unanswered check holds it, as a missing score does
                    log.warning("plugin pages: the leak check failed: %s", type(error).__name__)
                    score = None
                held = score is None or score >= app.config.leak_cutoff
        if held:
            chat = (await app.store.get_chat_auth_status(str(session.chat_id)))["title"] or str(session.chat_id)
            if self._over(("held notices", session.chat_id), HELD_NOTICES_PER_HOUR, 3600):
                log.warning("plugin pages: held another post from the %s page in chat %s", title, session.chat_id)
            else:
                await guard.notify_held(app, f"Held back a file the {title} page tried to post in {chat}\n\n{caption}")
        return held

    async def _post(self, session: Session, title: str, caption: str, media) -> tuple[int, dict]:
        from aiogram.types import BufferedInputFile

        from dom.telegram.executor import FloodBudget, retry_telegram

        app = self.app
        # The chat isn't told who asked (spec §7: the viewer isn't named), and the caption makes no links, mentions or
        # commands; the owner's activity says who, since a member could post through a page's session by hand.
        caption = caption.translate(LINK_PUNCTUATION)
        text = f"{caption}\nFrom the {title} page" if caption else f"From the {title} page"
        upload = BufferedInputFile(media.data, filename=media.filename)
        method = app.bot.send_photo if media.kind in page_media.IMAGES else app.bot.send_document
        try:
            await retry_telegram(lambda: method(session.chat_id, upload, caption=text), sleep=app.sleep,
                                 budget=FloodBudget())
        except Exception as error:
            log.warning("plugin pages: a page's post to chat %s failed: %s", session.chat_id, type(error).__name__)
            return 502, {"ok": False, "error": "Not posted: Telegram didn't take it. Try again later."}
        chat = (await app.store.get_chat_auth_status(str(session.chat_id)))["title"] or str(session.chat_id)
        who = (await app.store.people_names()).get(str(session.sender_id)) or f"user {session.sender_id}"
        await app.store.record_owner_event(f"The {title} page posted a {media.kind.upper()} in {chat} for {who}")
        return 200, {"ok": True}

    # ---- uploads: viewers' images and PDFs for a page with `uploads = true` ----------------------------------------

    async def _uploading(self, token: str) -> tuple[Session | None, tuple[int, dict] | None]:
        """The session of a live page that takes uploads, under the same call limits as its tool calls, or why not."""
        self._prune()
        session = self.sessions.get(token)
        if session is None:
            return None, (404, {"ok": False, "error": "This page has expired. Open it again."})
        if (self._over(("viewer calls", session.plugin, session.viewer["id"]), CALLS_PER_MINUTE)
                or self._over(("chat calls", session.chat_id), CHAT_CALLS_PER_MINUTE)
                or self._over(("page calls",), PAGE_CALLS_PER_MINUTE)):
            return None, (429, {"ok": False, "error": "Too many calls. Wait a minute."})
        plugin = await self._approved(session.plugin, session.digest)
        if (session.template or plugin is None or not plugin.manifest.page.uploads
                or plugin.manifest.page.fields or plugin.manifest.page.read):
            return None, (403, {"ok": False, "error": "This page takes no uploads."})
        allowed = await self._still_allowed(session)
        if allowed is None:
            return None, (429, {"ok": False, "error": "Too many calls. Wait a minute."})
        if not allowed:
            self.sessions.pop(token, None)
            return None, (404, {"ok": False, "error": "This page was stopped or changed. Open it again."})
        return session, None

    @staticmethod
    def _item(row: dict, session: Session) -> dict:
        return {"id": row["id"], "kind": row["kind"], "mine": row["viewer"] == session.viewer["id"],
                "at": row["created_at"]}

    async def _upload_row(self, session: Session, upload_id: object) -> dict | None:
        """The upload, when it is this plugin's in this chat (and not expired)."""
        if not isinstance(upload_id, str) or not UPLOAD_ID.fullmatch(upload_id):
            return None
        await uploads.expire(self.app)
        row = await self.app.store.plugin_upload(upload_id)
        if row is None or (row["plugin"], row["chat_id"]) != (session.plugin, str(session.chat_id)):
            return None
        return row

    async def upload(self, token: str, data: object) -> tuple[int, dict]:
        session, refused = await self._uploading(token)
        if refused:
            return refused
        if not isinstance(data, str):
            return 400, {"ok": False, "error": "Send a file."}
        try:
            raw = base64.b64decode(data, validate=True)
        except (binascii.Error, ValueError):
            return 400, {"ok": False, "error": "The file didn't arrive whole."}
        too_big = (413, {"ok": False, "error": f"Files can be at most {uploads.FILE_BYTES // (1024 * 1024)} MB."})
        if not raw:
            return 400, {"ok": False, "error": "That file is empty. Choose another file."}
        if len(raw) > uploads.FILE_BYTES:
            return too_big
        full = (413, {"ok": False, "error": f"This chat's uploads are full ({uploads.CHAT_BYTES // (1024 * 1024)} MB). "
                                            "Delete some first."})
        await uploads.expire(self.app)
        held = await self.app.store.plugin_uploads(session.plugin, session.chat_id)
        if sum(row["size"] for row in held) + len(raw) > uploads.CHAT_BYTES:  # before any decoding; save checks again
            return full
        viewer = (session.plugin, session.viewer["id"])
        if self._over(("upload checks", *viewer), UPLOAD_CHECKS_PER_VIEWER, 3600):
            return 429, {"ok": False, "error": "Too many upload attempts. Try again in an hour."}
        try:
            media = await self.checked(page_media.prepare_upload, raw)
        except ValueError as error:
            return 415, {"ok": False, "error": str(error)}
        except BusyError:
            return 503, {"ok": False, "busy": True, "error": "Dom is busy checking other files. Try again soon."}
        if len(media.data) > uploads.FILE_BYTES:  # a rebuilt file can come out larger
            return too_big
        # A valid upload reserves a slot before saving, without racing another viewer session.
        if self._over(("viewer uploads", *viewer), UPLOADS_PER_VIEWER, 3600):
            return 429, {"ok": False, "error": "That's a lot of uploads. Try again in an hour."}
        try:
            row = await uploads.save(self.app, session.plugin, session.chat_id, session.viewer["id"], media.kind,
                                     media.data)
        except LookupError:
            return 404, {"ok": False, "error": "This page was stopped or changed. Open it again."}
        if row is None:
            return full
        return 200, {"ok": True, "upload": self._item(row, session)}

    async def list_uploads(self, token: str) -> tuple[int, dict]:
        session, refused = await self._uploading(token)
        if refused:
            return refused
        await uploads.expire(self.app)
        rows = await self.app.store.plugin_uploads(session.plugin, session.chat_id)
        return 200, {"ok": True, "uploads": [self._item(row, session) for row in rows]}

    async def get_upload(self, token: str, upload_id: object) -> tuple[int, dict]:
        """An image as a `data:` URL, or a PDF as a single-use download link."""
        session, refused = await self._uploading(token)
        if refused:
            return refused
        row = await self._upload_row(session, upload_id)
        if row is not None and row["kind"] == "pdf":
            link = secrets.token_urlsafe(24)
            self.downloads[link] = (row, self.clock() + DOWNLOAD_SECONDS)
            return 200, {"ok": True, "link": f"/d/{link}"}
        data = await uploads.read(self.app, row) if row is not None else None
        if data is None:
            return 404, {"ok": False, "error": "That upload is gone."}
        encoded = base64.b64encode(data).decode("ascii")
        return 200, {"ok": True, "data": f"data:image/{row['kind']};base64,{encoded}"}

    async def delete_upload(self, token: str, upload_id: object) -> tuple[int, dict]:
        session, refused = await self._uploading(token)
        if refused:
            return refused
        row = await self._upload_row(session, upload_id)
        if row is None or row["viewer"] != session.viewer["id"]:  # only the uploader deletes their own
            return 404, {"ok": False, "error": "That upload is gone, or isn't yours."}
        await uploads.delete(self.app, row)
        return 200, {"ok": True}

    async def download(self, link: str) -> bytes | None:
        """A PDF upload's bytes for its single-use link, once."""
        self._prune()
        found = self.downloads.pop(link, None)
        if found is None:
            return None
        row = await self.app.store.plugin_upload(found[0]["id"])  # deleted or expired since: nothing
        return await uploads.read(self.app, row) if row is not None else None

    async def call(self, token: str, tool_name: object, args: object, *, confirm=False,
                   confirmation=None) -> tuple[int, dict]:
        self._prune()
        session = self.sessions.get(token)
        if session is None:
            return 404, {"ok": False, "error": "This page has expired. Open it again."}
        if (self._over(("viewer calls", session.plugin, session.viewer["id"]), CALLS_PER_MINUTE)
                or self._over(("chat calls", session.chat_id), CHAT_CALLS_PER_MINUTE)
                or self._over(("page calls",), PAGE_CALLS_PER_MINUTE)):
            return 429, {"ok": False, "error": "Too many calls. Wait a minute."}
        plugin = await self._approved(session.plugin, session.digest)
        allowed = await self._still_allowed(session) if plugin is not None else False
        if allowed is None:
            return 429, {"ok": False, "error": "Too many calls. Wait a minute."}
        if not allowed:
            self.sessions.pop(token, None)
            return 404, {"ok": False, "error": "This page was stopped or changed. Open it again."}
        if self.sessions.get(token) is not session or self.clock() >= session.expires:
            return 403, {"ok": False, "error": "This page expired."}
        page = plugin.manifest.page
        refused = 403, {"ok": False, "error": "Confirm the declared fields in Dom's sheet."}
        if confirm:
            grant = session.confirmation.issue(page, tool_name, args, self.clock())
            return (200, {"ok": True, "confirmation": grant}) if grant else refused
        if page.uploads:
            args = session.confirmation.redeem(page, tool_name, args, confirmation, self.clock())
            if args is None:
                return refused
        tool = pages.callable_tools(plugin, session.scope).get(tool_name) if isinstance(tool_name, str) else None
        if tool is None:
            return 200, {"ok": False, "error": "This tool is not offered here."}
        app = self.app
        ctx = TurnCtx(scope=session.scope, chat_id=session.chat_id, sender_id=session.sender_id, home=app.home,
                      store=app.store, owner_id=app.owner_id, app=app)
        kind, text = await run_tool(app, plugin, tool, args if isinstance(args, dict) else None, ctx)
        if kind == "ok":
            result = text[:CALL_RESULT]
            if page.uploads:
                result = session.confirmation.present(page, result)
            return 200, {"ok": True, "result": result}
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

    def ancestors(session: Session, *own: str) -> str:
        found = [*own, pages.TELEGRAM_ANCESTORS] if session.telegram else list(own)
        return " ".join(found) or "'none'"

    @web.get("/o/{ticket}")
    async def open_ticket(ticket: str) -> Response:
        found = await pages_state.open(ticket)
        if found is None:
            return _bare(404)
        shell, session = found
        policy = pages.shell_csp(f"{pages_state.origin}/f/", ancestors(session), uploads=session.template)
        return Response(shell, media_type="text/html; charset=utf-8", headers={"Content-Security-Policy": policy})

    @web.get("/f/{token}")
    async def frame(token: str) -> Response:
        found = await pages_state.frame(token)
        if found is None:
            return _bare(404)
        document, session = found
        policy = f"{pages.FRAME_CSP}; frame-ancestors {ancestors(session, pages_state.origin)}; sandbox {pages.SANDBOX}"
        return Response(document, media_type="text/html; charset=utf-8", headers={"Content-Security-Policy": policy})

    @web.get("/m")
    async def mini_app() -> Response:
        if not pages_state.mini_app:
            return _bare(404)
        return Response(pages.mini_app_document(), media_type="text/html; charset=utf-8",
                        headers={"Content-Security-Policy": pages.mini_app_csp()})

    async def json_body(request: Request, limit: int = CALL_BODY_BYTES) -> dict | Response:
        if request.headers.get("content-type", "").split(";")[0].strip() != "application/json":
            return _bare(415)
        if urlsplit(request.headers.get("origin") or "").geturl() != pages_state.origin:
            return _bare(403)  # Dom's own pages' fetches say their origin; anything else isn't them
        size = request.headers.get("content-length")
        if size is None or not size.isdigit() or not 0 < int(size) <= limit:
            return _bare(413)
        body = await request.body()
        if len(body) > limit:
            return _bare(413)
        try:
            data = json.loads(body)
        except ValueError:
            return _bare(400)
        return data if isinstance(data, dict) else _bare(400)

    @web.post("/api/open")
    async def open_share(request: Request) -> Response:
        data = await json_body(request)
        if isinstance(data, Response):
            return data
        status, ticket = await pages_state.open_share(data.get("init_data"))
        return JSONResponse({"ticket": ticket}) if ticket else _bare(status)

    @web.post("/api/send")
    async def send(request: Request) -> Response:
        data = await json_body(request, SEND_BODY_BYTES)
        if isinstance(data, Response):
            return data
        if not set(data) <= {"data", "caption", "name"}:  # no target: a page posts only into its own chat
            return _bare(400)
        status, answer = await pages_state.send(request.headers.get("x-dom-session") or "", data.get("data"),
                                                data.get("caption", ""), data.get("name", ""))
        return JSONResponse(answer, status_code=status)

    @web.post("/api/upload")
    async def upload(request: Request) -> Response:
        data = await json_body(request, UPLOAD_BODY_BYTES)
        if isinstance(data, Response):
            return data
        status, answer = await pages_state.upload(request.headers.get("x-dom-session") or "", data.get("data"))
        return JSONResponse(answer, status_code=status)

    @web.post("/api/uploads")
    async def list_uploads(request: Request) -> Response:
        data = await json_body(request)
        if isinstance(data, Response):
            return data
        status, answer = await pages_state.list_uploads(request.headers.get("x-dom-session") or "")
        return JSONResponse(answer, status_code=status)

    @web.post("/api/upload/get")
    async def get_upload(request: Request) -> Response:
        data = await json_body(request)
        if isinstance(data, Response):
            return data
        status, answer = await pages_state.get_upload(request.headers.get("x-dom-session") or "", data.get("id"))
        return JSONResponse(answer, status_code=status)

    @web.post("/api/upload/delete")
    async def delete_upload(request: Request) -> Response:
        data = await json_body(request)
        if isinstance(data, Response):
            return data
        status, answer = await pages_state.delete_upload(request.headers.get("x-dom-session") or "", data.get("id"))
        return JSONResponse(answer, status_code=status)

    @web.get("/d/{link}")
    async def download(link: str) -> Response:
        data = await pages_state.download(link)
        if data is None:
            return _bare(404)
        return Response(data, media_type="application/pdf", headers={
            "Content-Disposition": 'attachment; filename="upload.pdf"', "Content-Security-Policy": DOWNLOAD_CSP,
            # Telegram's own downloader may fetch it from its web client's origin; the link is secret and single-use.
            "Cross-Origin-Resource-Policy": "cross-origin"})

    @web.post("/api/confirm")
    @web.post("/api/call")
    async def call(request: Request) -> Response:
        data = await json_body(request)
        if isinstance(data, Response):
            return data
        confirm = request.url.path == "/api/confirm"
        if set(data) - ({"tool", "args"} if confirm else {"tool", "args", "confirmation"}):
            return _bare(403)
        status, answer = await pages_state.call(request.headers.get("x-dom-session") or "", data.get("tool"),
                                                data.get("args", {}), confirm=confirm,
                                                confirmation=data.get("confirmation"))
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
    """Serve plugin pages while Dom runs, when `[plugins.pages]` allows it. Sets `dom.pages` (None when off). Old
    uploads are swept hourly either way, so they still go after 30 days while pages are off."""
    sweeper = asyncio.create_task(uploads.sweeping(dom))
    try:
        async with _serving(dom):
            yield
    finally:
        sweeper.cancel()
        await asyncio.gather(sweeper, return_exceptions=True)


@asynccontextmanager
async def _serving(dom):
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
