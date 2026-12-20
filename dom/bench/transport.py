"""The one door a bench run's model calls go through (spec §3.2).

Dom's `ChatClient` takes an `httpx.AsyncClient`, so the bench hands it one whose transport is `BenchTransport`. It routes
only the candidate's host and port, and passes a live answer through to Dom **as it arrives**: the simulator's
`SimTransport` buffers the whole answer first, which would hide a slow first token or a stall from Dom's own deadlines
(`ChatClient._stream`). Every request is recorded with its chunks and their arrival times, Dom's attribution (kind and
chat), the turn step it started at, and the Dom functions that made it. A foreign host and a call over the case's budget
are refused like an unreachable server; a foreign host is also kept in `violations`, since production swallows most
model errors and the run must still see it.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import sys
from collections import deque
from collections.abc import AsyncIterator, Iterable
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from time import monotonic
from typing import Any, Literal

import httpx

from dom import turn_log, usage
from dom.usage import provider_address

DOM_ROOT = Path(__file__).resolve().parents[1]  # the `dom` package
OVER_BUDGET = "over-call-budget"
Frame = tuple[str, str, int]  # ("dom/llm.py", "ChatClient._stream", 437)


def hash_request(route: str, content: bytes) -> str:
    """The simulator's request hash (tests/between_chats_sim/transport.py), kept in step so `dom/` imports nothing from
    `tests/`."""
    return hashlib.sha256(route.encode() + b"\0" + content).hexdigest()


class RouteViolation(Exception):
    """A request to a host the run may not call."""


@dataclass
class CallRecord:
    """One request as the transport saw it, and what came back."""

    seq: int
    host: str  # host and port, as `provider_address` writes them
    kind: str  # Dom's usage kind (chat, triage, memory ...), "" when the request named none
    chat_id: int | None
    body: Any
    request_hash: str
    step_index: int | None  # len(turn_log steps) as the request started, so provenance can order steps and calls
    frames: list[Frame] = field(default_factory=list)  # innermost first, Dom's own code only
    status: int | None = None
    content_type: str = ""
    chunks: list[tuple[int, bytes]] = field(default_factory=list)  # (ms since the request started, bytes)
    state: Literal["open", "complete", "partial"] = "open"  # partial: closed early, failed or refused
    error: str = ""
    started: float = field(default_factory=monotonic, repr=False)


class RecordingStream(httpx.AsyncByteStream):
    """Yields each chunk of the inner stream the moment it arrives and records it. Closing marks the record complete
    when the stream reached `data: [DONE]` (Dom stops reading there and closes without draining) or its end, else
    partial."""

    def __init__(self, inner: httpx.AsyncByteStream, record: CallRecord):
        self.inner, self.record = inner, record
        self._line = b""  # the unfinished last line, to find [DONE] split across chunks
        self._done = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        try:
            async for piece in self.inner:
                self.record.chunks.append((round((monotonic() - self.record.started) * 1000), piece))
                self._scan(piece)
                yield piece
        except Exception as exc:
            self.record.error = self.record.error or f"{type(exc).__name__}: {exc}"
            raise
        self._done = True

    def _scan(self, piece: bytes) -> None:
        *lines, self._line = (self._line + piece).split(b"\n")
        if any(line.startswith(b"data:") and line[5:].strip() == b"[DONE]" for line in lines):
            self._done = True

    async def aclose(self) -> None:
        try:
            await self.inner.aclose()
        finally:
            self.record.state = "complete" if self._done else "partial"


class _Pieces(httpx.AsyncByteStream):
    """A scripted body: each piece after its delay (seconds)."""

    def __init__(self, pieces: list[bytes], delays: list[float]):
        self.pieces, self.delays = pieces, delays

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for index, piece in enumerate(self.pieces):
            if index < len(self.delays) and self.delays[index] > 0:
                await asyncio.sleep(self.delays[index])
            yield piece


@dataclass
class BenchTransport(httpx.AsyncBaseTransport):
    """`routes`: the addresses (`host[:port]`) the run may call, the candidate's only. `live` sends routed requests to
    `inner`; queued `replies` (a case's pinned or scripted replies, `dom.bench.cases.Reply`) answer first, and in
    `scripted` mode a request with none left is refused. `max_calls` (set per case) caps the calls that go out."""

    routes: Iterable[str]
    mode: Literal["live", "scripted"] = "live"
    inner: httpx.AsyncBaseTransport | None = None
    replies: deque = field(default_factory=deque)
    max_calls: int | None = None
    stack_capture: bool = True
    calls: list[CallRecord] = field(default_factory=list)
    violations: list[RouteViolation] = field(default_factory=list)
    sent: int = 0  # calls that went out (answered by `inner` or a reply)

    @classmethod
    def scripted(cls, routes: Iterable[str], replies: Iterable[Any]) -> BenchTransport:
        return cls(routes, mode="scripted", replies=deque(replies))

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        content = request.content
        address = provider_address(request.url)
        routed = address in set(self.routes)
        ctx = usage._request.get()
        trace = turn_log.current()
        try:
            body = json.loads(content) if content else {}
        except ValueError:
            body = {"_raw": content.decode(errors="replace")}
        record = CallRecord(
            seq=len(self.calls), host=address, kind=ctx.kind if ctx is not None else "",
            chat_id=ctx.chat_id if ctx is not None else None, body=body,
            request_hash=hash_request("chat" if routed else "blocked", content),
            step_index=len(trace.steps) if trace is not None else None,
            frames=_dom_frames(sys._getframe(1)) if self.stack_capture else [],
        )
        self.calls.append(record)
        if not routed:
            violation = RouteViolation(f"blocked: {address} is not a route of this run")
            self.violations.append(violation)
            return self._refuse(record, request, str(violation))
        if self.max_calls is not None and self.sent >= self.max_calls:
            return self._refuse(record, request, OVER_BUDGET)
        if self.replies:
            reply = self.replies.popleft()
        elif self.mode == "scripted" or self.inner is None:
            return self._refuse(record, request, "no scripted reply left" if self.mode == "scripted" else "no live transport")
        else:
            reply = None
        self.sent += 1
        if reply is not None:
            status, headers, stream = _scripted(reply, content)
        else:
            try:
                inner = await self.inner.handle_async_request(request)
            except BaseException as exc:
                record.error, record.state = f"{type(exc).__name__}: {exc}", "partial"
                raise
            status, headers, stream = inner.status_code, inner.headers, inner.stream
        record.status = status
        record.content_type = httpx.Headers(headers).get("content-type", "").split(";")[0].strip()
        return httpx.Response(status, headers=headers, stream=RecordingStream(stream, record), request=request)

    def _refuse(self, record: CallRecord, request: httpx.Request, error: str) -> httpx.Response:
        record.error, record.state = error, "partial"
        raise httpx.ConnectError(error, request=request)

    async def aclose(self) -> None:
        if self.inner is not None:
            await self.inner.aclose()


def _scripted(reply: Any, content: bytes) -> tuple[int, dict, httpx.AsyncByteStream]:
    """A reply as the server would send it: a status reply as given, else an OpenAI-style completion, as one JSON body
    or, for a `stream` reply, as server-sent events with `delays_ms[i]` before chunk *i*. The text is cut into as many
    content chunks as there are delays."""
    status = getattr(reply, "status", None)
    if status is not None:
        body = getattr(reply, "body", None)
        if isinstance(body, str):
            return status, {"content-type": "text/plain"}, _Pieces([body.encode()], [])
        return status, {"content-type": "application/json"}, _Pieces([json.dumps(body or {}).encode()], [])
    text = getattr(reply, "content", None)

    def arguments(call: dict) -> str:
        args = call.get("arguments")
        if isinstance(args, str):
            return args
        # The scripted page is kept as a dict so controls can mutate its fields.
        # Serialize it like the server only when Dom actually asks for JSON text.
        if call["name"] == "draft_plugin" and isinstance(args, dict) and isinstance(args.get("page"), dict):
            for tool in json.loads(content).get("tools") or ():
                fn = tool.get("function") or {}
                page = fn.get("parameters", {}).get("properties", {}).get("page", {})
                if fn.get("name") == "draft_plugin" and page.get("type") == "string":
                    args = {**args, "page": json.dumps(args["page"])}
                    break
        return json.dumps(args or {})

    calls = [
        {"id": f"call_{index}", "type": "function", "function": {
            "name": call["name"],
            "arguments": arguments(call),
        }}
        for index, call in enumerate(getattr(reply, "tool_calls", None) or ())
    ]
    written = (text or "") + "".join(call["function"]["arguments"] for call in calls)
    tokens = {"prompt_tokens": len(content) // 4, "completion_tokens": max(1, len(written) // 4)}
    finish = "tool_calls" if calls else "stop"
    delays = [ms / 1000 for ms in getattr(reply, "delays_ms", None) or ()]
    if not getattr(reply, "stream", False):
        message = {"role": "assistant", "content": text, **({"tool_calls": calls} if calls else {})}
        payload = {"choices": [{"index": 0, "message": message, "finish_reason": finish}], "usage": tokens}
        return 200, {"content-type": "application/json"}, _Pieces([json.dumps(payload).encode()], delays[:1])
    deltas: list[dict] = []
    if text:
        size = -(-len(text) // max(1, len(delays)))
        deltas += [{"content": text[start:start + size]} for start in range(0, len(text), size)]
    deltas += [{"tool_calls": [{"index": index, **call}]} for index, call in enumerate(calls)]
    deltas[:1] = [{"role": "assistant", **delta} for delta in deltas[:1]]
    events = [{"choices": [{"index": 0, "delta": delta, "finish_reason": None}]} for delta in deltas]
    events += [{"choices": [{"index": 0, "delta": {}, "finish_reason": finish}]}, {"choices": [], "usage": tokens}]
    pieces = [f"data: {json.dumps(event)}\n\n".encode() for event in events] + [b"data: [DONE]\n\n"]
    return 200, {"content-type": "text/event-stream"}, _Pieces(pieces, delays)


def _dom_frames(frame) -> list[Frame]:
    """The calling frames under `dom/`, innermost first, as (path, qualname without `.<locals>`, line). The bench's
    own frames are left out: they are not the production expression that made the call."""
    frames = []
    while frame is not None:
        path = _dom_path(frame.f_code.co_filename)
        if path is not None and not path.startswith("dom/bench/"):
            frames.append((path, frame.f_code.co_qualname.replace(".<locals>", ""), frame.f_lineno))
        frame = frame.f_back
    return frames


@lru_cache(maxsize=512)
def _dom_path(filename: str) -> str | None:
    try:
        return "dom/" + Path(filename).resolve().relative_to(DOM_ROOT).as_posix()
    except ValueError:
        return None
