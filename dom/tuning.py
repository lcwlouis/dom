"""Per-model reply hints: a few vetted lines a chat model may be given at the tail of a normal reply's prompt.

A small fixed catalogue (`CATALOGUE`) of behaviour-only lines. An owner turns at most two on for one chat provider
with a `tuning` table (`dom.config.TuningPin`), which `dom bench tailor` prints after it has measured that they
help. Nothing here writes a prompt: a hint is chosen from the catalogue by id, and no text from a person, a config
value or a model is ever inserted. It never replaces SOUL, the frame, a tool, a policy or a spending or disclosure
check.

The pin holds only while it names exactly what it was measured on: the catalogue version, the endpoint's address, model
and reasoning effort, and what the server says it is serving. Anything missing, changed or unreadable means stock: the
request is the same bytes as with no `tuning` table. Only a server on the owner's own network can be proven, from its
own `/models` entry, so a hosted endpoint is always stock. A provider with no `tuning` table costs no request at all.

`dom.prompt.build_messages` marks where the lines go (`SLOT_KEY`, an offset in the last message's text, after the
cached parts), and `dom.llm.ChatClient` inserts them into a copy for its own provider, so one provider's hints never
reach another's request.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from time import monotonic
from types import MappingProxyType

import httpx

from dom.config import AUTO_EFFORT, ProviderEndpoint
from dom.usage import is_local_url

log = logging.getLogger("dom.tuning")

SLOT_KEY = "tuning_slot"  # dropped from every request by dom.adapters.PRIVATE_MESSAGE_KEYS
HEADING = "Reply habits for this turn:"
CATALOGUE_VERSION = 1  # bumped with any change to a hint's words: a pin for another version is stock


@dataclass(frozen=True)
class Hint:
    id: str
    text: str


CATALOGUE: MappingProxyType[str, Hint] = MappingProxyType({hint.id: hint for hint in (
    Hint("terse-replies",
         "Answer in one short bubble unless the message asks for detail or for several things."),
    Hint("close-conversations",
         "When the newest message only closes things off (a goodbye, goodnight, ok or a laugh), stay silent or only "
         "react. Don't add another line or a question."),
    Hint("tools-before-claims",
         "Before you say something is saved, set, sent or checked, call the tool for it and read its result."),
    Hint("json-after-tools",
         "Once tool results are back, write the reply's JSON object and nothing before or after it."),
)})

IDENTITY_SECONDS = 300  # how long a proven answer is trusted before the server is asked again
UNPROVEN_SECONDS = 60  # a server that could not be read is asked again sooner
IDENTITY_TIMEOUT = 3
MAX_LIST_BYTES = 1_000_000
# Names that point at whatever is loaded: never proof of what a model is by themselves.
FLOATING_NAMES = frozenset({"default", "auto", "chat", "local", "latest", "model"})
_WEIGHT_FIELDS = ("n_params", "size", "n_vocab", "n_embd", "n_ctx_train")  # llama.cpp's `meta`

_seen: dict[tuple[str, str, str | None], tuple[float, str | None]] = {}
_told: set[tuple[str, str, str]] = set()


def digest(*parts: str) -> str:
    return "sha256:" + hashlib.sha256("\n".join(parts).encode()).hexdigest()


def route_digest(base_url: str, model: str, reasoning_effort: str | None) -> str:
    """What a pin was measured on, as config names it. Unset is auto, which is how the chat route runs it."""
    return digest(base_url.rstrip("/"), model, reasoning_effort or AUTO_EFFORT)


def block(hints: tuple[str, ...]) -> str:
    return "\n".join([HEADING, *(f"- {CATALOGUE[name].text}" for name in hints)])


def apply(messages: list[dict], hints: tuple[str, ...]) -> list[dict]:
    """A copy of `messages` with the hints' lines at the marked slot. `messages` and its dicts are not changed."""
    out = []
    for message in messages:
        offset, content = message.get(SLOT_KEY), message.get("content")
        if type(offset) is int and isinstance(content, str) and 0 <= offset <= len(content):
            message = {key: value for key, value in message.items() if key != SLOT_KEY}
            message["content"] = f"{content[:offset]}{block(hints)}\n\n{content[offset:]}"
        out.append(message)
    return out


def unmarked(messages: list[dict]) -> list[dict]:
    """`messages` without the slot mark (itself when there is none), so a call with no hints is the stock call."""
    if not any(SLOT_KEY in message for message in messages):
        return messages
    return [{key: value for key, value in message.items() if key != SLOT_KEY} for message in messages]


# ---- what the server is serving -------------------------------------------------------------------------------------


def entry_identity(entry: object) -> str | None:
    """A digest of what one `/models` entry says is loaded, or None when it proves nothing: it needs the weights' own
    root (vLLM) or their metadata (llama.cpp). Only the digest is kept, so a path on the server is never stored."""
    if not isinstance(entry, dict):
        return None
    root = entry.get("root")
    root = root if isinstance(root, str) and root.strip().lower() not in {"", *FLOATING_NAMES} else None
    meta = entry.get("meta")
    weights = {key: meta[key] for key in _WEIGHT_FIELDS if type(meta.get(key)) is int} if isinstance(meta, dict) else {}
    if root is None and not {"n_params", "size"} & weights.keys():
        return None
    shown = {key: entry.get(key) for key in ("id", "parent", "owned_by", "max_model_len")}
    return digest(json.dumps({**shown, "root": root, "weights": weights}, sort_keys=True, default=str))


async def read_identity(http: httpx.AsyncClient, base_url: str, model: str, api_key: str | None) -> str | None:
    """What the server at `base_url` serves under `model` right now, as a digest, or None when it can't be proven. One
    GET of its own model list, on the address and with the key the chat calls already use."""
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    try:
        async with asyncio.timeout(IDENTITY_TIMEOUT):
            async with http.stream(
                "GET", base_url.rstrip("/") + "/models", headers=headers, follow_redirects=False,
                timeout=httpx.Timeout(IDENTITY_TIMEOUT),
            ) as response:
                if response.status_code != 200:
                    return None
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    body.extend(chunk)
                    if len(body) > MAX_LIST_BYTES:
                        return None
        entries = [entry for entry in json.loads(body)["data"] if isinstance(entry, dict) and entry.get("id") == model]
    except (TimeoutError, httpx.HTTPError, httpx.InvalidURL, OSError, ValueError, KeyError, TypeError):
        return None
    return entry_identity(entries[0]) if len(entries) == 1 else None


async def _current_identity(http: httpx.AsyncClient, base_url: str, model: str, api_key: str | None) -> str | None:
    key = (base_url.rstrip("/"), model, api_key)
    held = _seen.get(key)
    if held is not None and monotonic() < held[0]:
        return held[1]
    found = await read_identity(http, base_url, model, api_key)
    _seen[key] = (monotonic() + (IDENTITY_SECONDS if found else UNPROVEN_SECONDS), found)
    return found


@contextmanager
def proven(base_url: str, model: str, api_key: str | None, identity: str) -> Iterator[None]:
    """For `dom bench tailor`, which reads the identity itself before and after a run: while this lasts, the server is
    not asked again, so the cases' captured calls are the chat calls only."""
    key = (base_url.rstrip("/"), model, api_key)
    _seen[key] = (float("inf"), identity)
    try:
        yield
    finally:
        _seen.pop(key, None)


def forget() -> None:
    _seen.clear()
    _told.clear()


# ---- the runtime ----------------------------------------------------------------------------------------------------


def _stale(endpoint: ProviderEndpoint) -> str | None:
    """Why the endpoint's pin can't apply to it, from config alone (no request), or None."""
    pin = endpoint.tuning
    if pin.catalogue != CATALOGUE_VERSION or any(name not in CATALOGUE for name in pin.hints):
        return "the hint catalogue changed"
    if pin.route != route_digest(endpoint.base_url, endpoint.model, endpoint.reasoning_effort):
        return "the address, model or reasoning effort changed"
    if not is_local_url(endpoint.base_url):
        return "only a model server on your own network can be proven"
    return None


async def active_hints(http: httpx.AsyncClient, endpoint: ProviderEndpoint, api_key: str | None) -> tuple[str, ...]:
    """The hints to give this provider's reply now: its pinned ones, or none."""
    if endpoint.tuning is None:
        return ()
    reason = _stale(endpoint)
    if reason is None:
        found = await _current_identity(http, endpoint.base_url, endpoint.model, api_key)
        if found != endpoint.tuning.identity:
            reason = "the server's model could not be read" if found is None else "the server serves something else"
    if reason is None:
        return endpoint.tuning.hints
    if (seen := (endpoint.model, endpoint.tuning.route, reason)) not in _told:
        _told.add(seen)
        log.warning("model %s: reply hints are off (%s); run dom bench tailor again", endpoint.model, reason)
    return ()


async def tuned(
    http: httpx.AsyncClient, endpoint: ProviderEndpoint, api_key: str | None, messages: list[dict],
) -> list[dict]:
    """`messages` as this provider is sent, traced and hashed: a normal reply's without the slot mark, with the hints
    in its place when the provider has a pin that holds. Any other messages are returned as they are, at no cost."""
    if not any(SLOT_KEY in message for message in messages):
        return messages
    hints = await active_hints(http, endpoint, api_key)
    return apply(messages, hints) if hints else unmarked(messages)
