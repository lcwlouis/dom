"""Private caching for the dashboard's fingerprinted Vite scripts, styles and fonts only. Fonts are never gzipped."""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import re
from functools import lru_cache
from pathlib import Path

from starlette.datastructures import Headers
from starlette.responses import FileResponse, Response
from starlette.staticfiles import NotModifiedResponse, StaticFiles
from starlette.types import Scope

BUNDLE = re.compile(r"/static/app/assets/[a-zA-Z0-9_-]+-[a-zA-Z0-9_-]{8}\.(?:js|css)")
FONT = re.compile(r"/static/app/assets/[a-zA-Z0-9_-]+-[a-zA-Z0-9_-]{8}\.woff2")
BUNDLE_CACHE = f"private, max-age={365 * 24 * 60 * 60}, immutable"
_QUALITY = re.compile(r"q\s*=\s*(0(?:\.[0-9]{0,3})?|1(?:\.0{0,3})?)")


def _encoding(headers: Headers) -> str | None:
    """Explicit preferences override '*'. Identity is a fallback unless explicitly weighted."""
    weights = {}
    for line in headers.getlist("accept-encoding"):
        for item in line.lower().split(","):
            name, sep, quality = item.strip().partition(";")
            match = _QUALITY.fullmatch(quality.strip())
            weights[name.strip()] = float(match[1]) if match else (0 if sep else 1)
    compressed = weights.get("gzip", weights.get("*", 0))
    plain = weights.get("identity", 0 if weights.get("*") == 0 else None)
    if plain == 0:
        return "gzip" if compressed else None
    if "range" in headers or not compressed or (plain is not None and plain > compressed):
        return "identity"
    return "gzip"


@lru_cache(maxsize=64)
def _compressed(path: str, etag: str) -> tuple[bytes, str]:
    """Key by the resolved build file and its current validator. Never store request or user data."""
    data = gzip.compress(Path(path).read_bytes(), compresslevel=4, mtime=0)
    return data, f'"{hashlib.sha256(data).hexdigest()}"'


class DashboardFiles(StaticFiles):
    """Let StaticFiles resolve and check each file even if we have compressed it previously."""

    def __init__(self, *, directory: Path):
        super().__init__(directory=directory)
        self._compression = asyncio.Lock()

    async def get_response(self, path: str, scope: Scope) -> Response:
        if not BUNDLE.fullmatch(scope["path"]):
            return await super().get_response(path, scope)
        # Choose the representation before evaluating validators. FileResponse still sees
        # the original scope for byte ranges when it is sent.
        response = await super().get_response(path, {**scope, "headers": []})
        if not isinstance(response, FileResponse):
            return response
        headers = Headers(scope=scope)
        encoding = _encoding(headers)
        if encoding is None:
            return Response(status_code=406, headers={"Vary": "Accept-Encoding"})
        if encoding == "gzip":
            # Serialize concurrent cold requests, and keep file reads and deflate off the bot loop.
            tag = response.headers["etag"]
            async with self._compression:
                body, validator = await asyncio.to_thread(_compressed, str(response.path), tag)
            response = Response(b"" if scope["method"] == "HEAD" else body, headers={
                "Content-Length": str(len(body)),
                "Content-Encoding": "gzip",
                "Content-Type": response.headers["content-type"],
                "Last-Modified": response.headers["last-modified"],
                "ETag": validator,
            })
        response.headers["Vary"] = "Accept-Encoding"
        if self.is_not_modified(response.headers, headers):
            return NotModifiedResponse(response.headers)
        return response

# Optional cold-start hints only. The browser router is authoritative. Never
# interpolate request data into a URL or guess whether Memory has migrated.
_PAGE_CHUNKS = {
    "today": "Home", "work": "Desk", "work/reminders": "Reminders", "work/jobs": "Jobs",
    "today/between": "BetweenChats", "work/own-work": "OwnWork", "work/briefs": "Briefs",
    "work/files": "Files", "work/library": "Library", "chats": "Chats", "waiting": "Waiting",
    "memory/inbox": "LayeredMemory", "memory/dom": "LayeredMemory", "secret": "SecretEntry",
    "onboarding": "Onboarding", "memory/activities": "Activities", "memory/carried": "Carried", "search": "Search",
    "system": "Settings", "system/access": "Access", "system/setup": "Setup",
    "system/usage": "Usage", "system/spend": "Spend", "system/context": "Context",
    "system/plugins": "Plugins", "system/turns": "Turns",
}


def page_hint(index: Path, page: str) -> dict[str, str]:
    """Let a deep link load its page chunk alongside the shell, even after an in-place rebuild."""
    name = _PAGE_CHUNKS.get(page.rstrip("/"))
    if name:
        for path in (index.parent / "assets").glob(f"{name}-*.js"):
            url = f"/static/app/assets/{path.name}"
            if BUNDLE.fullmatch(url):
                return {"Link": f"<{url}>; rel=modulepreload; crossorigin"}
    return {}
