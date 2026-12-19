"""Live model calls for `check` and `gate` runs: the policy of which calls are live, the recordings, and the real routes.

The simulator's transport (`transport.py`) asks one answerer per request. In a live run that is `PolicyAnswerer`, which
sends each request one of three ways (spec §3.6, §3.7):

- scripted: the reference Dom of CI mode, for the calls a scenario does not test (and every Jev call when the run's
  `Routes.jev` is "scripted");
- replayed: a recorded exchange for the very same request body and repeat (`check` runs only);
- live: the home chat model on the LAN or Jev on OpenRouter, recorded as it goes. The home model is asked one request at a
  time, retried once after a pause, and never fails over: a gate with another model's words in it would not measure Dom.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from time import monotonic

import httpx

from between_chats_sim.judge import redact_key
from between_chats_sim.schema import Scenario
from between_chats_sim.transport import Answer, Answerer, ModelCall
from dom.usage import token_counts

JEV_CALL_USD = 0.00002  # what a Jev call costs when its answer names no cost (spec §8.1); the cap counts this
RETRY_PAUSE = 20.0  # seconds before the one retry of a failed home-model call
STRIP_HEADERS = ("host", "content-length")

LIVE_ALWAYS = frozenset({"jev", "compose"})  # §3.6: Jev, and Dom writing what goes out after he decided to act
_SYSTEM_PING = "texting your owner in your DM"


def classify(call: ModelCall) -> str:
    """What a model request is, from its route, Dom's own usage kind and its prompt."""
    if call.route == "jev":
        return "jev"
    if call.kind == "memory":
        return "memory"
    body = call.body
    messages = body.get("messages") or []
    system = messages[0].get("content") if messages else ""
    if isinstance(system, str) and _SYSTEM_PING in system:
        return "ping"
    if "tools" not in body:
        return "background"
    since_user = messages[max((i for i, m in enumerate(messages) if m.get("role") == "user"), default=0):]
    if "<answering_ask>" in json.dumps(since_user, ensure_ascii=False):
        return "compose"
    return "reply"


def live_by_policy(kind: str, scenario: Scenario) -> bool:
    """Whether this kind of call is made live in this scenario (§3.6); every other call is answered by the script."""
    if kind in LIVE_ALWAYS:
        return True
    if kind == "ping":
        return scenario.label == "carry"
    if kind == "memory":
        return scenario.notice == "live"
    if kind == "reply":
        return "weave" in scenario.tags
    return False


# ---- money --------------------------------------------------------------------------------------------------------


@dataclass
class Spend:
    """Dom's own cost in a run (Jev and any escalation; the home model is free), against `--dom-max-usd`."""

    max_usd: float
    total: float = 0.0

    def add(self, usd: float) -> None:
        self.total += usd

    @property
    def exceeded(self) -> bool:
        return self.total >= self.max_usd


# ---- recordings ---------------------------------------------------------------------------------------------------


class Recordings:
    """Every live exchange, by the hash of its request and the repeat number, in a folder outside the repo."""

    def __init__(self, root: Path | None):
        self.root = Path(root) / "exchanges" if root is not None else None

    def _path(self, request_hash: str, repeat: int) -> Path:
        return self.root / f"{request_hash}-r{repeat}.json"

    def get(self, request_hash: str, repeat: int) -> dict | None:
        if self.root is None:
            return None
        try:
            return json.loads(self._path(request_hash, repeat).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def put(self, request_hash: str, repeat: int, entry: dict) -> None:
        if self.root is None:
            return
        self.root.mkdir(parents=True, exist_ok=True)
        path = self._path(request_hash, repeat)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(entry, sort_keys=True), encoding="utf-8")
        tmp.replace(path)

    def count(self) -> int:
        return len(list(self.root.glob("*.json"))) if self.root is not None and self.root.exists() else 0

    def chat_seconds(self) -> float | None:
        """The mean time of a recorded home-model call, for the dry-run estimate."""
        if self.root is None or not self.root.exists():
            return None
        seconds = []
        for path in self.root.glob("*.json"):
            try:
                entry = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if entry.get("route") == "chat" and entry.get("seconds"):
                seconds.append(entry["seconds"])
        return sum(seconds) / len(seconds) if seconds else None


# ---- the real endpoints -------------------------------------------------------------------------------------------


def parse_body(raw: bytes, content_type: str) -> tuple[object, dict]:
    """The model's answer as data (JSON, or the text of a stream) and the usage it reported."""
    text = raw.decode("utf-8", errors="replace")
    if "text/event-stream" in content_type:
        usage, parts = {}, []
        for line in text.splitlines():
            if not line.startswith("data:") or line[5:].strip() == "[DONE]":
                continue
            try:
                event = json.loads(line[5:])
            except ValueError:
                continue
            if isinstance(event, dict):
                usage = event["usage"] if isinstance(event.get("usage"), dict) else usage
                for choice in event.get("choices") or ():
                    delta = (choice or {}).get("delta") or {}
                    parts.append(delta.get("content") or "")
        return "".join(parts), usage
    try:
        payload = json.loads(text)
    except ValueError:
        return text, {}
    usage = payload.get("usage") if isinstance(payload, dict) else None
    return payload, usage if isinstance(usage, dict) else {}


class LiveAnswerer:
    """Forwards a request to its real endpoint and returns the server's bytes. One home-model call at a time, one retry
    after a pause, no fallback; Dom's spend counted against the cap. A failure it cannot get past is kept in `failure`
    and raised as a connection error, so Dom's own code sees a model that is down and the run is marked incomplete."""

    def __init__(
        self, http: httpx.AsyncClient, spend: Spend, *, chat_slots: int = 1, retry_pause: float = RETRY_PAUSE,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep, secrets: tuple[str | None, ...] = (),
    ):
        self.http, self.spend, self.retry_pause, self.sleep = http, spend, retry_pause, sleep
        self.slot = asyncio.Semaphore(max(1, chat_slots))
        self.secrets = tuple(s for s in secrets if s)
        self.failure: str | None = None
        self.in_flight = 0
        self.peak = 0

    def scrub(self, text: str) -> str:
        for secret in self.secrets:
            text = redact_key(text, secret)
        return text

    async def _once(self, request: httpx.Request) -> tuple[int, bytes, str, float]:
        headers = [(k, v) for k, v in request.headers.multi_items() if k.lower() not in STRIP_HEADERS]
        forward = self.http.build_request(
            request.method, request.url, headers=headers, content=request.content, extensions=request.extensions,
        )
        started = monotonic()
        response = await self.http.send(forward, stream=True)
        try:
            body = await response.aread()
        finally:
            await response.aclose()
        return response.status_code, body, response.headers.get("content-type", ""), monotonic() - started

    def _fail(self, why: str, request: httpx.Request) -> httpx.ConnectError:
        self.failure = self.failure or self.scrub(why)
        return httpx.ConnectError(self.failure, request=request)

    async def __call__(self, call: ModelCall, request: httpx.Request) -> Answer:
        if self.failure:
            raise httpx.ConnectError(self.failure, request=request)
        if self.spend.exceeded:
            raise self._fail(f"Dom's cap of ${self.spend.max_usd:.2f} is reached", request)
        chat = call.route == "chat"
        for attempt in (0, 1):
            try:
                if chat:
                    async with self.slot:
                        self.in_flight += 1
                        self.peak = max(self.peak, self.in_flight)
                        try:
                            status, raw, ctype, seconds = await self._once(request)
                        finally:
                            self.in_flight -= 1
                else:
                    status, raw, ctype, seconds = await self._once(request)
                problem = f"{call.route} answered {status}" if status >= 400 else None  # a wrong key or model is as fatal as a down box
            except httpx.HTTPError as exc:
                status, raw, ctype, seconds = 0, b"", "", 0.0
                problem = f"{call.route} call failed: {type(exc).__name__}"
            if problem is None:
                break
            if attempt == 0:
                await self.sleep(self.retry_pause)
        else:
            raise self._fail(f"{problem} twice; no fallback was asked", request)
        payload, usage = parse_body(raw, ctype)
        cost = usage.get("cost") if isinstance(usage.get("cost"), int | float) else (JEV_CALL_USD if call.route == "jev" else 0.0)
        self.spend.add(float(cost))
        prompt, completion, cached = token_counts(usage)
        return status, payload, {
            "source": "live", "raw": raw, "content_type": ctype, "seconds": seconds, "cost_usd": float(cost),
            "prompt_tokens": prompt, "cached_tokens": cached, "completion_tokens": completion,
        }


@dataclass
class PolicyAnswerer:
    """Scripted, replayed or live, per request (see the module's docstring)."""

    scenario: Scenario
    scripted: Answerer
    live: LiveAnswerer
    recordings: Recordings
    mode: str  # check | gate
    repeat: int
    counts: dict[str, int] = field(default_factory=dict)
    jev: str = "live"  # "scripted": Jev's calls are the script's too (`Routes.jev`)

    async def __call__(self, call: ModelCall, request: httpx.Request) -> Answer:
        kind = classify(call)
        if not live_by_policy(kind, self.scenario) or kind == "jev" and self.jev == "scripted":
            self._count("scripted")
            return await self.scripted(call, request)
        if self.mode == "check":
            found = self.recordings.get(call.request_hash, self.repeat)
            if found is not None:
                self._count("replay")
                raw = found["body"].encode("utf-8")
                payload, _ = parse_body(raw, found["content_type"])
                return found["status"], payload, {
                    "source": "replay", "raw": raw, "content_type": found["content_type"], "seconds": found.get("seconds", 0.0),
                    "prompt_tokens": found.get("prompt_tokens"), "cached_tokens": found.get("cached_tokens"),
                    "completion_tokens": found.get("completion_tokens"), "cost_usd": 0.0,
                }
        self._count("live")
        status, payload, extra = await self.live(call, request)
        if status == 200:
            self.recordings.put(call.request_hash, self.repeat, {
                "route": call.route, "status": status, "content_type": extra["content_type"],
                "body": self.live.scrub(extra["raw"].decode("utf-8", errors="replace")), "seconds": extra["seconds"],
                "prompt_tokens": extra["prompt_tokens"], "cached_tokens": extra["cached_tokens"],
                "completion_tokens": extra["completion_tokens"],
            })
        return status, payload, extra

    def _count(self, source: str) -> None:
        self.counts[source] = self.counts.get(source, 0) + 1
