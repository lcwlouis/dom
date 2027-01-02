"""The chat window: it grows until the prompt reaches a token budget, then one trim drops the oldest messages.

The model host caches prompt prefixes, so a window that slides by one message per turn forces everything after the
cached system prefix to be recomputed every turn. Here the window's start is a stored message that only moves at a
trim, and a trim happens only when the whole prompt has reached `window_budget_tokens`; it then drops the oldest
messages until about `window_keep_tokens` are left. The start is kept per chat in the kv store (the first kept
message's row id and time), so it survives restarts and does not move when messages are edited or deleted.

How big the prompt is comes from the model itself: after each turn the first chat call's reported `input_tokens`
minus the estimated size of the window it carried is the prompt's fixed part (system prefix, tools, notes), kept
with the start. The window's current size is that plus an estimate for every message now in it. Messages are
estimated at one token per three UTF-8 bytes (plain text over-counts a little, CJK and emoji come out right).

A fresh start (`/fresh`, or the dashboard) moves the whole chat's window start to now with a per-chat floor: nothing
is deleted and search still finds the earlier messages, they just leave the prompt. The floor applies to every forum
topic of the chat, and an undo puts back the floor it replaced.

A trim never drops a message the memory pass has not read yet: it waits (`Window.blocked`) while the caller starts
the pass, so the pass rewrites the notes and the trim moves the window start in the same turn.

In a group the prompt also leaves out Dom's own older messages (`group_own_history`), since a window full of his own
lines teaches him to repeat them. They stay in `Window.rows`, flagged `prompt_hidden`, so code that reads the window
(whether a message replies to him, triage) still sees them, and nothing is deleted. Hiding "all but his last N" afresh
each turn would change an earlier part of the prompt every time he speaks and lose the cached prefix, so it is a stored
cut instead: his messages with a row id below it are hidden. The cut is chosen so that his last N stay, and chosen
again only when the window trims, after a fresh start or its undo, when N changes, and the first time a window has
none. Between those moments it holds still: everything he says after it stays in the prompt, so he sees N of his own
messages right after a trim and more as the window grows toward the next one. When more than `RECUT_FACTOR` times N of
his messages are visible again, the cut moves anyway without dropping anything (counted as a trim, one cache miss),
since a busy group can go days between trims. Hidden messages cost no tokens, so a
trim comes later, and when moving the cut alone brings the prompt down to `window_keep_tokens` the trim drops nothing.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from dom.models import StoredMessage

if TYPE_CHECKING:
    from dom.config import Config
    from dom.store import Store
    from dom.store.reading import TopicRows

log = logging.getLogger("dom.window")
MIN_KEPT = 4  # a trim never leaves fewer messages than this, however large they are
DEFAULT_FIXED = 6000  # tokens beyond the window until a real prompt has been measured
FRAMING_BYTES = 100  # the <msg ...> markup around one message
RECUT_FACTOR = 3  # between trims, once more than this many times `group_own_history` of Dom's own messages are visible again, the cut moves (one cache miss)
FETCH_FACTOR = 2  # rows read per allowed message, so a window far past the cap is still seen as too long


def estimate_tokens(message: StoredMessage) -> int:
    size = FRAMING_BYTES + sum(
        len(part.encode()) for part in (message.text, message.media_json, message.sender_name, message.sender_handle) if part
    )
    return -(-size // 3)


def _prompt_tokens(messages: list[StoredMessage]) -> int:
    """The estimated size of the messages the prompt carries: a hidden one costs nothing."""
    return sum(estimate_tokens(message) for message in messages if not message.prompt_hidden)


def _own_limit(chat_id: int, config: Config) -> int:
    """How many of Dom's own messages a cut keeps here; 0 hides none. Only groups (negative chat ids) hide any."""
    return max(0, config.group_own_history) if chat_id < 0 else 0


def _pick_cut(rows: list[StoredMessage], limit: int) -> int:
    """The row id below which Dom's messages are hidden so that his last `limit` stay; 0 when none need hiding."""
    own = [message.id for message in rows if message.role == "assistant"]
    return own[-limit] if limit and len(own) > limit else 0


def _hide(rows: list[StoredMessage], cut: int) -> list[StoredMessage]:
    return [
        message.model_copy(update={"prompt_hidden": True}) if message.role == "assistant" and message.id < cut else message
        for message in rows
    ]


def _key(chat_id: int, thread_id: int | None = None) -> str:
    return f"window:{chat_id}" if thread_id is None else f"window:{chat_id}:{thread_id}"


@dataclass(frozen=True)
class Window:
    rows: list[StoredMessage]  # everything from the window's start, the ones the prompt leaves out flagged
    tokens: int  # estimated prompt size with the rows the prompt carries
    blocked: bool = False  # a trim is due but would drop messages the memory pass has not read
    trim_seq: int = 0  # increments on every trim so the prompt cache knows when to swap notes


def _floor_key(chat_id: int) -> str:
    return f"fresh:{chat_id}"


def _undo_key(chat_id: int) -> str:
    return f"fresh-undo:{chat_id}"


async def _floor(store: Store, chat_id: int, *, strict: bool = False) -> tuple[int, str] | None:
    try:
        raw = json.loads(await store.kv_get(_floor_key(chat_id)) or "null")
        return (int(raw["id"]), str(raw["at"])) if raw else None
    except (ValueError, TypeError, KeyError):
        if strict:
            raise
        return None


async def fresh_floor(store: Store, chat_id: int, *, strict: bool = False) -> tuple[int, str] | None:
    """The chat's fresh-start floor, `(row id, time)`: what came before it Dom no longer reads anywhere in the chat.
    `strict`: a floor that can't be read raises instead of counting as none."""
    return await _floor(store, chat_id, strict=strict)


async def start_fresh(store: Store, chat_id: int, first_id: int, at: str) -> None:
    """Make `first_id` (the row of the fresh-start event) the first message the model reads in this chat. The floor
    it replaces is kept for one undo."""
    previous = await store.kv_get(_floor_key(chat_id))
    await store.kv_set_many({
        _undo_key(chat_id): previous or "null",
        _floor_key(chat_id): json.dumps({"id": first_id, "at": at}),
    })
    await _renew_notes(store, chat_id)


async def undo_fresh(store: Store, chat_id: int) -> bool:
    """Put back the floor the last fresh start replaced. False when there is nothing to undo."""
    previous = await store.kv_get(_undo_key(chat_id))
    if previous is None:
        return False
    if previous == "null":
        await store.kv_delete(_floor_key(chat_id))
    else:
        await store.kv_set(_floor_key(chat_id), previous)
    await store.kv_delete(_undo_key(chat_id))
    await _renew_notes(store, chat_id)
    return True


async def _renew_notes(store: Store, chat_id: int) -> None:
    """The window changed under the prompt cache, as a trim would: the next prompt takes fresh notes."""
    state = await _state(store, chat_id)
    await _save(store, chat_id, replace(state, trims=state.trims + 1))


@dataclass(frozen=True)
class _State:
    """What the kv store keeps for one window."""

    start: tuple[int, str] | None = None
    fixed: int = DEFAULT_FIXED
    trims: int = 0
    cut: int = 0  # Dom's messages with a row id below this are hidden
    cut_for: str = ""  # the trim count, fresh-start floor and limit the cut was chosen under


async def _state(store: Store, chat_id: int, thread_id: int | None = None) -> _State:
    try:
        raw = json.loads(await store.kv_get(_key(chat_id, thread_id)) or "{}")
        return _State(
            (int(raw["id"]), str(raw["at"])) if "id" in raw else None,
            max(0, int(raw.get("fixed", DEFAULT_FIXED))), max(0, int(raw.get("trims", 0))),
            int(raw.get("cut", 0)), str(raw.get("cut_for", "")),
        )
    except (ValueError, TypeError, AttributeError, KeyError):
        return _State()


async def _save(store: Store, chat_id: int, state: _State, thread_id: int | None = None) -> None:
    raw: dict[str, int | str] = {"fixed": state.fixed}
    if state.start is not None:
        raw.update(id=state.start[0], at=state.start[1])
    if state.trims:
        raw["trims"] = state.trims
    if state.cut_for:
        raw.update(cut=state.cut, cut_for=state.cut_for)
    await store.kv_set(_key(chat_id, thread_id), json.dumps(raw))


def _drop_count(rows: list[StoredMessage], tokens: int, config: Config) -> int:
    """How many of the oldest messages bring the window down to the watermark (and to 60% of the message cap)."""
    excess, keep_rows, dropped = tokens - config.window_keep_tokens, config.window_size * 3 // 5, 0
    for message in rows[: max(0, len(rows) - MIN_KEPT)]:
        if excess <= 0 and len(rows) - dropped <= keep_rows:
            break
        excess -= _prompt_tokens([message])
        dropped += 1
    return dropped


@dataclass(frozen=True)
class _Read:
    rows: list[StoredMessage]  # from the window's start, hidden ones flagged
    tokens: int  # estimated prompt size with them
    state: _State  # with the cut these rows were read under
    floor: int  # the fresh-start floor's row id, 0 without one
    moved: bool  # the stored cut was out of date, so a new one was picked and not saved yet


def _cut_mark(trims: int, floor: int, limit: int) -> str:
    return f"{trims}:{floor}:{limit}"


async def _read(
    store: Store, chat_id: int, config: Config, through_id: int | None, thread_id: int | None, topic_rows: TopicRows | None = None,
) -> _Read:
    state = await _state(store, chat_id, thread_id)
    start, floor = state.start, await _floor(store, chat_id)
    if floor is not None and (start is None or floor[0] > start[0]):
        start = floor
    limit = config.window_size * (FETCH_FACTOR if start else 1)  # with no start yet, begin from the newest `window_size`
    rows = await store.get_window_from(
        chat_id, start, limit, through_id=through_id, thread_id=thread_id, filter_thread=True, topic_rows=topic_rows,
    )
    floor_id, own, moved = floor[0] if floor else 0, _own_limit(chat_id, config), False
    if own and state.cut_for != (mark := _cut_mark(state.trims, floor_id, own)):
        state, moved = replace(state, cut=_pick_cut(rows, own), cut_for=mark), True
    if own:
        rows = _hide(rows, state.cut)
    return _Read(rows, state.fixed + _prompt_tokens(rows), state, floor_id, moved)


async def peek(store: Store, chat_id: int, config: Config, thread_id: int | None = None) -> tuple[Window, int]:
    """The window as it stands (a forum topic's own, or the chat's with no topic), with its fixed part (everything in
    the prompt but the messages). Reads only: it never trims or saves a cut, so the dashboard can show a chat's context
    without moving it."""
    read = await _read(store, chat_id, config, None, thread_id)
    return Window(read.rows, read.tokens, trim_seq=read.state.trims), read.state.fixed


async def preview(
    store: Store, chat_id: int, config: Config, thread_id: int | None = None, *, topic_rows: TopicRows | None = None,
) -> tuple[Window, int, Window]:
    """Stored history and next-turn estimate from one read, without advancing the window."""
    read = await _read(store, chat_id, config, None, thread_id, topic_rows)
    held = Window(read.rows, read.tokens, trim_seq=read.state.trims)
    return held, read.state.fixed, await _prepare(store, chat_id, config, thread_id, read, persist=False)


async def load(
    store: Store, chat_id: int, config: Config, *, through_id: int | None = None, thread_id: int | None = None,
) -> Window:
    """The messages the model reads for this chat (or forum topic), trimming first if the prompt has reached its budget."""
    read = await _read(store, chat_id, config, through_id, thread_id)
    return await _prepare(store, chat_id, config, thread_id, read, persist=True)


async def _prepare(store: Store, chat_id: int, config: Config, thread_id: int | None, read: _Read, *, persist: bool) -> Window:
    rows, tokens, state = read.rows, read.tokens, read.state
    if persist and read.moved:
        await _save(store, chat_id, state, thread_id)
    held = Window(rows, tokens, trim_seq=state.trims)
    own = _own_limit(chat_id, config)
    over = tokens >= config.window_budget_tokens or len(rows) > config.window_size
    visible_own = sum(1 for message in rows if message.role == "assistant" and not message.prompt_hidden)
    if not over and visible_own <= own * RECUT_FACTOR:
        return held
    cut = _pick_cut(rows, own)  # a trim moves the cut up, and only what it leaves visible still has to fit
    moves = bool(own) and cut != state.cut
    if own:
        rows = _hide([message.model_copy(update={"prompt_hidden": False}) for message in rows], cut)
        tokens = state.fixed + _prompt_tokens(rows)
    dropped = _drop_count(rows, tokens, config) if over else 0  # a re-cut alone drops nothing
    if not dropped and not moves:
        return held
    cursor = await store.get_memory_cursor(chat_id)
    if any(m.role != "event" and m.msg_id is not None and m.msg_id > cursor for m in rows[:dropped]):
        return replace(held, blocked=True)
    first, trims = rows[dropped], state.trims + 1
    kept = replace(state, start=(first.id, first.created_at), trims=trims)
    if own:
        kept = replace(kept, cut=cut, cut_for=_cut_mark(trims, read.floor, own))
    if persist:
        await _save(store, chat_id, kept, thread_id)
        log.info("trimmed chat %s: dropped %d messages (about %d tokens)", chat_id, dropped, held.tokens)
    return Window(rows[dropped:], tokens - _prompt_tokens(rows[:dropped]), trim_seq=trims)


async def measure(
    store: Store, chat_id: int, sent: list[StoredMessage], prompt_tokens: int, *, thread_id: int | None = None,
) -> None:
    """Remember how much of a real prompt was not the window: its reported size minus the window's estimate."""
    if prompt_tokens <= 0:
        return
    state = await _state(store, chat_id, thread_id)
    if state.start is None and sent:  # the first turn of a chat: from here the window starts where this one did
        state = replace(state, start=(sent[0].id, sent[0].created_at))
    await _save(store, chat_id, replace(state, fixed=max(0, prompt_tokens - _prompt_tokens(sent))), thread_id)
