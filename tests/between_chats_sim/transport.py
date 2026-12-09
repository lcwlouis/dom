"""The one door Dom's model calls go through in a simulator run.

Dom's clients (`ChatClient`, `JevClient`) take an `httpx.AsyncClient`, so the simulator hands them one whose transport is
this class. It sees every request, names the route (the home chat model, Jev, or a host that must never be called),
notes which chat it was for (from the `model_request` context Dom already sets), and asks an *answerer* for the reply:
the scripted model in CI, recordings and the real endpoints in a live run (`live.py`). Nothing here knows which.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import httpx

from dom import usage


@dataclass
class ModelCall:
    """One model request and what answered it."""

    seq: int
    at: datetime  # the simulated clock
    route: str  # chat | jev | blocked
    host: str
    chat_id: int | None  # the chat the request was made for (Dom's own attribution), None when it names none
    kind: str  # Dom's usage kind: chat, triage, memory, guard ...
    body: dict
    request_hash: str
    status: int | None = None
    answer: Any = None
    source: str = ""  # scripted | live | replay
    seconds: float = 0.0
    cost_usd: float = 0.0
    prompt_tokens: int | None = None
    cached_tokens: int | None = None
    completion_tokens: int | None = None
    error: str = ""
    raw: bytes | None = None  # the body exactly as the server sent it (kept in memory, for replay), when there was one
    content_type: str = ""

    def text(self) -> str:
        """Everything the model was shown, as one string (for scans)."""
        return json.dumps(self.body, ensure_ascii=False, sort_keys=True)


Answer = tuple[int, Any, dict]  # status, JSON body, extra facts (source, seconds, cost_usd, tokens ...)
Answerer = Callable[[ModelCall, httpx.Request], Awaitable[Answer]]  # the call as noted, and the request as Dom made it


def hash_request(route: str, content: bytes) -> str:
    return hashlib.sha256(route.encode() + b"\0" + content).hexdigest()


class RouteViolation(Exception):
    """A request to a host the run may not call."""


@dataclass
class SimTransport(httpx.AsyncBaseTransport):
    routes: dict[str, str]  # host -> "chat" | "jev"
    answerer: Answerer
    now: Callable[[], datetime]
    calls: list[ModelCall] = field(default_factory=list)
    violations: list[str] = field(default_factory=list)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        content = request.content
        route = self.routes.get(request.url.host or "")
        ctx = usage._request.get()
        try:
            body = json.loads(content) if content else {}
        except ValueError:
            body = {"_raw": content.decode(errors="replace")}
        call = ModelCall(
            seq=len(self.calls), at=self.now(), route=route or "blocked", host=request.url.host or "",
            chat_id=ctx.chat_id if ctx is not None else None, kind=ctx.kind if ctx is not None else "",
            body=body, request_hash=hash_request(route or "blocked", content),
        )
        self.calls.append(call)
        if route is None:
            call.error = f"blocked: {request.url.host} is not a route of this run"
            self.violations.append(call.error)
            raise httpx.ConnectError(call.error, request=request)
        try:
            status, payload, extra = await self.answerer(call, request)
        except httpx.HTTPError as exc:
            call.error = f"{type(exc).__name__}: {exc}"
            call.source = call.source or "live"
            raise httpx.ConnectError(call.error, request=request) from exc
        call.status, call.answer = status, payload
        call.source = extra.get("source", call.source)
        call.seconds = extra.get("seconds", 0.0)
        call.cost_usd = extra.get("cost_usd", 0.0)
        call.prompt_tokens, call.cached_tokens = extra.get("prompt_tokens"), extra.get("cached_tokens")
        call.completion_tokens = extra.get("completion_tokens")
        if "raw" in extra:  # a recorded or live body, kept as the server sent it (a stream stays a stream)
            call.raw, call.content_type = extra["raw"], extra.get("content_type") or "application/json"
            return httpx.Response(status, content=call.raw, headers={"content-type": call.content_type}, request=request)
        return httpx.Response(status, json=payload, request=request)
