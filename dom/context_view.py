"""What Dom's prompt holds, for the dashboard's Context page: read-only, and measured from the same code that builds it.

Two things are shown. The capability sheet each scope is sent (`capabilities.sheet`), and per approved chat the real
size of its context: the window's messages against the token budget, the notes and system parts loaded, and how the
provider's prompt cache did over the chat's last turns. The cached prefix is the system message; it should hold byte for
byte from turn to turn, and only a settings change, an update, a note refresh or a trim may move it, so each turn's
recorded hash is compared with the one before it.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from typing import TYPE_CHECKING

from dom import capabilities, side_threads, window
from dom.memory import prompt as memory_prompt
from dom.models import Scope
from dom.prompt import prefix_blocks
from dom.tools import enabled_tools
from dom.turn_log import prompt_hash

if TYPE_CHECKING:
    from dom.store.reading import TopicRows
    from dom.telegram.handlers import App

SCOPES: tuple[Scope, ...] = ("owner_dm", "friend_dm", "group")
SCOPE_LABELS = {"owner_dm": "Your DM", "friend_dm": "A friend's DM", "group": "A group"}
CACHE_TURNS = 30  # how many of a chat's latest turns the cache series covers
BATCH_TOPICS = 8  # on a 6,000-message fixture, separate reads were faster with two or four topics


def _percent(part: int | None, whole: int | None) -> float | None:
    return round(100 * part / whole, 1) if part is not None and whole else None


def cache_series(rows: list[dict]) -> dict:
    """How the prompt cache did over a chat's turns (rows are newest first): each turn's first chat call, oldest first,
    with whether the prefix (system message, tools) matches the call before it."""
    calls = []
    for row in reversed(rows):
        chat = [call for call in json.loads(row["model_calls"]) if call.get("kind") == "chat"]
        if chat:
            calls.append((row["at"], chat[0]))
    series, previous = [], None
    for at, call in calls:
        series.append({
            "at": at, "input_tokens": call.get("input_tokens"), "cached_tokens": call.get("cached_tokens"),
            "cached_percent": _percent(call.get("cached_tokens"), call.get("input_tokens")),
            "system_hash": call.get("system_hash"), "tools_hash": call.get("tools_hash"),
            "system_moved": previous is not None and call.get("system_hash") != previous.get("system_hash"),
            "tools_moved": previous is not None and call.get("tools_hash") != previous.get("tools_hash"),
        })
        previous = call
    measured = [point for point in series if point["cached_percent"] is not None]
    return {
        "turns": len(series),
        "system_moves": sum(point["system_moved"] for point in series),
        "tools_moves": sum(point["tools_moved"] for point in series),
        "moved_turns": sum(point["system_moved"] or point["tools_moved"] for point in series),  # a turn where both moved counts once
        "cached_percent": _percent(
            sum(point["cached_tokens"] for point in measured), sum(point["input_tokens"] for point in measured),
        ),
        "series": series,
    }


async def _sheets(app: App) -> list[dict]:
    sheets = []
    # One plugin scan for the three scopes; each still keeps only the tools its own scope may see.
    inventory = getattr(getattr(app, "plugins", None), "inventory", None)
    async with inventory() if inventory is not None else contextlib.nullcontext():
        for scope in SCOPES:
            text = await capabilities.sheet(app, scope, await enabled_tools(app, scope))
            sheets.append({"scope": scope, "label": SCOPE_LABELS[scope], "text": text, "chars": len(text)})
    return sheets


async def _window(
    app: App, chat_id: int, thread_id: int | None, label: str | None, topic_rows: TopicRows | None = None,
) -> dict:
    """One window the model reads: the chat's, or one forum topic's (each keeps its own start and measured fixed part)."""
    config = app.config
    view, fixed, projected = await window.preview(app.store, chat_id, config, thread_id, topic_rows=topic_rows)
    shown = [m for m in view.rows if not m.prompt_hidden]
    spoken = [m for m in shown if m.role != "event"]
    return {
        "thread_id": thread_id, "label": label,
        "messages": len(spoken), "events": len(shown) - len(spoken),
        "first_at": view.rows[0].created_at if view.rows else None,
        "last_at": view.rows[-1].created_at if view.rows else None,
        "tokens": view.tokens, "fixed_tokens": fixed, "trims": view.trim_seq,
        "percent": _percent(view.tokens, config.window_budget_tokens),
        "next_tokens": projected.tokens, "trim_blocked": projected.blocked,
    }


async def _windows(app: App, chat_id: int) -> list[dict]:
    """The chat's window, then one per forum topic or side thread it has messages in. The chat's own window is named
    only when topics exist, and left out when it is empty beside them (a forum's messages all sit in topics)."""
    topics = await app.store.chat_topics(chat_id)
    sides = {row["thread_id"]: row["title"] for row in await side_threads.listed(app.store, chat_id)}
    main = await _window(app, chat_id, None, "General" if topics else None)
    windows = [main] if main["messages"] or main["events"] or not topics else []
    # A few individual previews are cheaper than gathering IDs for every topic up front.
    rows = None
    if len(topics) >= BATCH_TOPICS:
        floor = await window.fresh_floor(app.store, chat_id)
        rows = await app.store.topic_rows(chat_id, topics, app.config.window_size * window.FETCH_FACTOR, floor)
    for topic in topics:
        label = f"Side thread: {sides[topic]}" if topic in sides else f"Topic {topic}"
        windows.append(await _window(app, chat_id, topic, label, rows))
    return windows


class _Prefixes:
    """The system message's parts for one page request. They read SOUL.md, MEMORY.md, HABITS.md and the skills from
    disk, so they are built off the event loop, once for each scope and memory snapshot, and shared by every chat
    that has the same."""

    def __init__(self, app: App, sheets: dict[Scope, str]):
        self.app, self.sheets = app, sheets
        self._built: dict[tuple[Scope, str | None], list[tuple[str, str]]] = {}

    async def blocks(self, scope: Scope, memory: str | None) -> list[tuple[str, str]]:
        key = (scope, memory)
        if key not in self._built:
            self._built[key] = await asyncio.to_thread(prefix_blocks, self.app.home, memory, self.sheets[scope])
        return self._built[key]


def _note_name(key: str) -> str:
    """A loaded note as the owner reads it: a file by its path, layered memory's blocks by what they are."""
    if key == memory_prompt.CHAT_KEY:  # the shared part of Always in mind is the prefix's own row
        return "Always in mind, this chat only"
    if key.startswith(memory_prompt.PAGE_PREFIX):  # "page:<entity id>:<label>"
        return f"Page: {key[len(memory_prompt.PAGE_PREFIX):].partition(':')[2] or 'unnamed'}"
    return key


async def _chat(app: App, row: dict, prefixes: _Prefixes, title: str) -> dict:
    chat_id = int(row["chat_id"])
    scope = app.store.scope_for(chat_id, "private" if chat_id > 0 else "group")
    config = app.config
    memory, files, captured = app.dispatch.prompt_cache.loaded(chat_id, scope)
    blocks = await prefixes.blocks(scope, memory)
    prefix = "\n\n".join(text for _, text in blocks)
    turns = await app.store.chat_turns(str(chat_id), limit=CACHE_TURNS)
    cache = cache_series(turns)
    last = cache["series"][-1] if cache["series"] else None
    prefix_hash = prompt_hash([{"role": "system", "content": prefix}])  # the same hash the Turn log keeps per call
    active = None
    if scope != "owner_dm" and (turn := await app.active_context.recipient_turn(chat_id)) is not None:
        # The per-turn tail's <active_context> block, beside the budget: it never sits in the cached prefix (PAC §12).
        active = {"text": turn.block, "chars": len(turn.block)}
    return {
        "chat_id": str(chat_id), "title": title, "scope": scope,
        "windows": await _windows(app, chat_id),
        "prefix": {
            "chars": len(prefix),
            # What the model would be sent as its system message now; the last turn's hash tells whether it still is.
            "hash": prefix_hash,
            "matches_last_turn": last is not None and last["system_hash"] == prefix_hash,
            "parts": [{"name": name, "chars": len(text)} for name, text in blocks],
        },
        "notes": {
            "captured_at": captured.isoformat() if captured is not None else None,
            "files": [{"name": _note_name(name), "chars": len(text)} for name, text in files.items()],
        },
        "cache": cache,
        "active_context": active,
    }


async def read(app: App, title) -> dict:
    """The Context page's data. `title(chat_row)` names a chat for display."""
    sheets = await _sheets(app)
    by_scope = {sheet["scope"]: sheet["text"] for sheet in sheets}
    config = app.config
    prefixes = _Prefixes(app, by_scope)
    chats = [await _chat(app, row, prefixes, title(row)) for row in await app.store.list_approved_chats()]
    return {
        "budget": {
            "budget_tokens": config.window_budget_tokens, "keep_tokens": config.window_keep_tokens,
            "max_messages": config.window_size,
        },
        "capabilities": sheets,
        "chats": chats,
    }
