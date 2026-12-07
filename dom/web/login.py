"""One-time dashboard login links and the session cookie they open.

`dom dashboard-link` writes the hash and expiry of a random code to `<home>/.dashboard-login` (0600) and prints the
code once, in the link's URL fragment. The login page reads the fragment and posts the code as JSON. The code works
once, expires, and locks out after a few wrong tries. A session is a random id whose hash is kept server-side.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import hmac
import json
import os
import secrets
import tempfile
import time
from pathlib import Path
from typing import Protocol

LOGIN_FILE = ".dashboard-login"
LOCK_FILE = ".dashboard-login.lock"
COOKIE = "dom_session"  # the cookie's name starts with this; cookie_name adds the port
CODE_TTL = 600  # seconds a link works
MAX_MISSES = 5  # wrong codes before login stays locked until a new link is made
MAX_CODE_LENGTH = 200
SESSION_TTL = 14 * 86400  # sliding: a session in use is renewed
RENEW_AFTER = 3600  # a session is renewed at most this often
SESSION_KEY = "dashboard_session:"  # kv key prefix; the rest is the session id's hash



@contextlib.contextmanager
def _locked(home: Path):
    """One lock for every process and thread that touches the login file: `dom dashboard-link` mints in its own process
    while the running server redeems, and a redemption must not write back state a new link has replaced."""
    descriptor = os.open(home / LOCK_FILE, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        os.close(descriptor)  # closing releases the lock


def cookie_name(request) -> str:
    """The session cookie's name for the port this request came in on. Browsers key cookies by host, not port, so two
    Doms on one machine (a test one and the real one) would otherwise sign each other out."""
    return f"{COOKIE}_{request.url.port or (443 if request.url.scheme == 'https' else 80)}"


def digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _write(path: Path, data: dict) -> None:
    descriptor, name = tempfile.mkstemp(dir=path.parent, prefix=f"{path.name}.")
    try:
        with os.fdopen(descriptor, "w") as handle:
            json.dump(data, handle)
        os.replace(name, path)
    except BaseException:
        Path(name).unlink(missing_ok=True)
        raise


def mint_code(home: Path, *, now: float | None = None) -> str:
    """Replace any earlier link with a new code and return it. Only its hash is kept."""
    code = secrets.token_urlsafe(32)
    with _locked(home):
        _write(home / LOGIN_FILE, {"hash": digest(code), "expires": (time.time() if now is None else now) + CODE_TTL, "misses": 0})
    return code


def redeem_code(home: Path, code: object, *, now: float | None = None) -> bool:
    """True once for the live code. A wrong code counts as a miss; after MAX_MISSES nothing works until a new link."""
    path = home / LOGIN_FILE
    now = time.time() if now is None else now
    with _locked(home):
        try:
            state = json.loads(path.read_text())
            expected, expires, misses = state["hash"], float(state["expires"]), int(state["misses"])
        except (OSError, ValueError, KeyError, TypeError):
            return False
        if now >= expires:
            path.unlink(missing_ok=True)
            return False
        if misses >= MAX_MISSES:
            return False
        if isinstance(code, str) and len(code) <= MAX_CODE_LENGTH and hmac.compare_digest(expected, digest(code)):
            path.unlink(missing_ok=True)
            return True
        state["misses"] = misses + 1
        _write(path, state)
        return False


class Sessions(Protocol):
    async def create(self) -> str: ...
    async def valid(self, session_id: str) -> bool: ...
    async def revoke(self, session_id: str) -> None: ...


class MemorySessions:
    """Sessions of the setup server: gone when it closes, except one carried over at handover."""

    def __init__(self, *, clock=time.time):
        self._clock = clock
        self._expires: dict[str, float] = {}

    async def create(self) -> str:
        session_id = secrets.token_urlsafe(32)
        self._expires[digest(session_id)] = self._clock() + SESSION_TTL
        return session_id

    async def valid(self, session_id: str) -> bool:
        key = digest(session_id)
        expires = self._expires.get(key)
        if expires is None or self._clock() >= expires:
            self._expires.pop(key, None)
            return False
        if expires - self._clock() < SESSION_TTL - RENEW_AFTER:
            self._expires[key] = self._clock() + SESSION_TTL
        return True

    async def revoke(self, session_id: str) -> None:
        self._expires.pop(digest(session_id), None)

    def carried(self, session_id: str) -> str | None:
        """The hash of one live session, for the real dashboard to keep honouring after handover."""
        key = digest(session_id)
        return key if self._expires.get(key, 0) > self._clock() else None


class StoreSessions:
    """Sessions of the running dashboard, kept in the store so a restart doesn't sign the owner out. Each entry is
    bound to the dashboard token's fingerprint, so rotating the token drops every session."""

    def __init__(self, store, token: bytes, *, clock=time.time):
        self._store = store
        self._bound = digest(token.decode("utf-8", "replace"))[:16]
        self._clock = clock

    async def create(self) -> str:
        session_id = secrets.token_urlsafe(32)
        await self._save(digest(session_id))
        return session_id

    async def adopt(self, hashed: str) -> None:
        await self._save(hashed)

    async def _save(self, hashed: str) -> None:
        await self._store.kv_set(SESSION_KEY + hashed, f"{self._clock() + SESSION_TTL:.0f}:{self._bound}")

    async def valid(self, session_id: str) -> bool:
        hashed = digest(session_id)
        value = await self._store.kv_get(SESSION_KEY + hashed)
        try:
            expires, _, bound = (value or "").partition(":")
            live = float(expires) > self._clock() and hmac.compare_digest(bound, self._bound)
        except ValueError:
            live = False
        if not live:
            return False
        if float(expires) - self._clock() < SESSION_TTL - RENEW_AFTER:
            await self._save(hashed)
        return True

    async def revoke(self, session_id: str) -> None:
        await self._store.kv_delete(SESSION_KEY + digest(session_id))
