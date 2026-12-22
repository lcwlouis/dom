"""Canonical personality sliders, the global and per-chat presets and reflection drift."""

from __future__ import annotations

import asyncio
import json
import logging
import random
import re
from collections.abc import Collection
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from importlib import resources
from math import isfinite
from typing import TYPE_CHECKING

from dom.config import OUTFIT_NAME
from dom.home import Home, PrivateAccessError, parse_front_matter

if TYPE_CHECKING:
    from dom.store import Store

log = logging.getLogger(__name__)
NAMES = ("sarcasm", "playfulness", "humor", "formality", "empathy", "enthusiasm", "slang", "emoji")
MAX_OVERLAY = 800
GLOBAL_PRESET_KEY = "preset:global"
# Everywhere can be "auto": Dom picks his own preset each day. The picks are kept as JSON in the kv store.
AUTO = "auto"
AUTO_PICKS_KEY = "preset:auto"
ASSISTANT = "assistant"  # task-driven, never a vibe
# Task mode: in the owner's DM Dom wears the assistant preset for an important task. It is one kv entry that expires
# after a quiet stretch, kept apart from the daily pick so it never touches `switch_vibe` or the pick.
TASK_KEY = "preset:task"
TASK_QUIET = timedelta(minutes=30)
MAX_REASON = 160
CLASSIC = "classic"  # the base preset: the pick when no preset suits the mood
# Dom's daily pick is a table: a preset lists the journal moods it suits (`moods:` in its front matter) and tonight's
# mood picks from those. A preset without `moods` (an owner's own, such as a joke preset) stays in the pick as a rare
# wildcard beside the matches, so it is never lost and never takes over.
MOOD_WEIGHT = 6.0
WILDCARD_WEIGHT = 0.5
RECENT = timedelta(days=2)  # a matching preset worn in this long is passed over when another one matches too
MAX_PICKS = 30  # picks kept: the history on Home, and what the two-day rule looks at
SEEDED_KEY = "presets:seeded"
# The starter presets before moods existed. A home whose copy is still byte-for-byte this one has never been edited.
UNEDITED_CLASSIC = "---\ntitle: Classic\ndescription: Dom's usual voice.\ntraits:\n---\n"
LEGACY_STARTERS = (ASSISTANT, CLASSIC)  # in homes from before `presets:seeded`: present or deliberately deleted


def numeric(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (float, int, str)):
        return None
    try:
        number = float(value)
    except (ValueError, OverflowError):
        return None
    return number if isfinite(number) else None


def _name(key: object) -> str | None:
    """The canonical slider name for a front matter or form key, or None when it names no slider."""
    if not isinstance(key, str):
        return None
    name = key.removesuffix("_level")
    name = "slang" if name == "singlish" else name
    return name if name in NAMES else None


def normalise(raw: dict) -> dict[str, float]:
    if not isinstance(raw, dict):
        return {}
    result = {}
    for key, value in raw.items():
        number = numeric(value)
        if (name := _name(key)) is not None and number is not None:
            result[name] = min(0.95, max(0.05, number))
    return result


def validate_overrides(raw: dict) -> dict[str, float] | None:
    """Per-chat slider edits from the dashboard: normalise them, or None when any key or value is not a slider."""
    if not isinstance(raw, dict) or not raw:
        return None
    if any(_name(key) is None or numeric(value) is None for key, value in raw.items()):
        return None
    return normalise(raw)


def decode(raw: str | None) -> dict:
    try:
        data = json.loads(raw or "{}")
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


@dataclass(frozen=True)
class Preset:
    name: str
    title: str
    description: str
    traits: dict[str, float]
    overlay: str
    outfits: tuple[str, ...] = ()
    picked: str = ""  # why Dom picked it himself today; empty when somebody set it
    moods: tuple[str, ...] = ()  # the journal moods it suits; empty: a wildcard in the daily pick


def load_preset(home: Home, name: str) -> Preset | None:
    try:
        item = home.preset(name)
    except (OSError, PrivateAccessError, ValueError):
        item = None
    if item is None:
        log.warning("unknown preset %r; ignoring it", name)
        return None
    meta, body = item
    overlay = body.strip()
    if len(overlay) > MAX_OVERLAY:
        log.warning("preset %r overlay truncated to %s characters", name, MAX_OVERLAY)
    outfits = tuple(dict.fromkeys(item for item in _listed(meta.get("outfits")) if re.fullmatch(OUTFIT_NAME, item)))
    moods = tuple(dict.fromkeys(item.lower() for item in _listed(meta.get("moods")) if re.fullmatch(r"[A-Za-z][A-Za-z ]*", item)))
    return Preset(
        name, str(meta.get("title") or name), str(meta.get("description") or ""),
        normalise(meta.get("traits", {})), overlay[:MAX_OVERLAY], outfits=outfits, moods=moods,
    )


def _listed(raw: object) -> list[str]:
    """The items of a front matter list written as `[a, b]` (the minimal parser keeps it as one string)."""
    if not isinstance(raw, str) or not (raw.startswith("[") and raw.endswith("]")):
        return []
    return [item.strip().strip("'\"") for item in raw[1:-1].split(",")]


@dataclass(frozen=True)
class Vibe:
    """The preset used everywhere right now and who chose it: `auto` (Dom), `locked` (the owner) or `none`."""

    mode: str
    preset: Preset | None = None
    reason: str = ""
    source: str = ""  # auto only: "reflection" or "switch"
    since: datetime | None = None


async def for_chat(home: Home, store: Store, chat_id: int, now: datetime | None = None) -> tuple[dict[str, float], Preset | None]:
    meta, _ = await asyncio.to_thread(home.scoped(allow_private=False).soul)
    sliders = normalise(meta.get("traits", {}))
    drift = decode(await store.kv_get("traits:drift"))
    sliders = normalise({name: value + (numeric(drift.get(name)) or 0) for name, value in sliders.items()})
    name, overrides = await store.get_chat_personality(chat_id)
    shared = (await vibe(home, store, now)).preset
    own = await asyncio.to_thread(load_preset, home, name) if name else None
    if not name and await task_mode(store, chat_id, now) is not None:  # a pinned preset always wins
        shared = await asyncio.to_thread(load_preset, home, ASSISTANT) or shared
    for layer in (shared, own):
        if layer is not None:
            sliders.update(layer.traits)
    sliders.update(normalise(decode(overrides)))
    return sliders, own or shared


async def global_preset_name(store: Store) -> str:
    return await store.kv_get(GLOBAL_PRESET_KEY) or ""


async def effective(home: Home, store: Store, chat_id: int) -> dict[str, float]:
    sliders, _ = await for_chat(home, store, chat_id)
    return sliders


# ---- the starter presets ------------------------------------------------------------------------

def _starter_presets() -> dict[str, str]:
    with resources.as_file(resources.files("dom") / "starter_home" / "presets") as folder:
        return {path.stem: path.read_text(encoding="utf-8") for path in sorted(folder.glob("*.md"))}


async def seed_starter_presets(home: Home, store: Store) -> list[str]:
    """Bring a home up to this version's starter presets, once each, and return the names added.

    A starter preset that is missing and was never seeded is copied in and recorded in the kv list `presets:seeded`,
    so one the owner later deletes is never put back. A home from before the list holds `assistant` and `classic`
    already (or the owner removed them), so those count as seeded. `classic` gains its `moods` only while it is still
    the unedited starter file; an edited one is left alone until the owner taps "Add the moods" (`add_classic_moods`)."""
    raw = decode_list(await store.kv_get(SEEDED_KEY))
    seeded = raw if raw is not None else list(LEGACY_STARTERS)
    present = set(home.preset_names())
    added = []
    for name, text in _starter_presets().items():
        if name in present or name in seeded:
            continue
        home.write_preset(name, text)
        seeded.append(name)
        added.append(name)
    for name in present:
        if name not in seeded:
            seeded.append(name)  # a preset the owner made with a starter's name: theirs, never overwritten
    classic = _starter_presets().get(CLASSIC)
    if classic is not None and CLASSIC in present:
        current = await asyncio.to_thread(_read_preset_text, home, CLASSIC)
        if current == UNEDITED_CLASSIC:
            home.write_preset(CLASSIC, classic)
    if raw is None or set(seeded) != set(raw):
        await store.kv_set(SEEDED_KEY, json.dumps(sorted(set(seeded))))
    return added


def _read_preset_text(home: Home, name: str) -> str | None:
    try:
        return home.scoped(allow_private=False).read(f"presets/{name}.md")
    except (OSError, PrivateAccessError, ValueError):
        return None


def decode_list(raw: str | None) -> list[str] | None:
    """A stored JSON list of names, or None when nothing usable is stored."""
    try:
        data = json.loads(raw or "")
    except ValueError:
        return None
    return [item for item in data if isinstance(item, str)] if isinstance(data, list) else None


def classic_without_moods(home: Home) -> bool:
    """True when `classic` is installed but lists no moods (an owner-edited copy), so the daily pick treats it as a wildcard."""
    preset = load_preset(home, CLASSIC) if CLASSIC in home.preset_names() else None
    return preset is not None and not preset.moods


class MoodsRefused(ValueError):
    """Why the moods were not added to `classic`, in words for the owner."""


def add_classic_moods(home: Home) -> None:
    """Give an owner's own `classic` the starter's `moods:` line, and change nothing else in it.

    The one place an owner file changes at the owner's tap: the line goes in just before the front matter closes, every
    other byte stays, and the file is replaced atomically. Refused when `classic` is missing, already has a `moods` key
    (even an empty one), or has no front matter that can be read."""
    text = _read_preset_text(home, CLASSIC)
    if not text:
        raise MoodsRefused("There is no Classic preset to add the moods to.")
    if not text.startswith("---\n") or "\n---" not in text[4:]:
        raise MoodsRefused("Classic's front matter can't be read, so Dom left it alone. Add a moods line by hand (docs/guides/persona-and-presets.md).")
    if "moods" in home.preset(CLASSIC)[0]:
        raise MoodsRefused("Classic already has a moods line, so Dom left it alone.")
    starter = parse_front_matter(_starter_presets()[CLASSIC])[0]["moods"]
    end = 4 + text[4:].index("\n---")  # where the closing line starts, as parse_front_matter finds it
    home.write_preset(CLASSIC, f"{text[:end]}\nmoods: {starter}{text[end:]}")


# ---- Dom's own daily pick (`auto`) --------------------------------------------------------------

def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def vibe_choices(home: Home) -> list[Preset]:
    """The presets Dom may pick for himself: every installed one that loads, except the assistant preset."""
    return [
        preset for name in home.preset_names()
        if name not in (ASSISTANT, AUTO) and (preset := load_preset(home, name)) is not None
    ]


def mood_choice(
    choices: list[Preset], mood: str | None, recent: Collection[str] = (), rng: random.Random | None = None,
) -> Preset | None:
    """The preset for a night's mood: one that lists the mood, else `classic`. One not worn lately is preferred among
    the matches. Presets without `moods` join as rare wildcards, and nothing is chosen from an empty list."""
    mood = " ".join((mood or "").lower().split())
    matches = [preset for preset in choices if mood and mood in preset.moods]
    if not matches:
        matches = [preset for preset in choices if preset.name == CLASSIC]
    matches = [preset for preset in matches if preset.name not in recent] or matches
    wildcards = [preset for preset in choices if not preset.moods and preset not in matches]
    pool = [*matches, *wildcards]
    weights = [MOOD_WEIGHT] * len(matches) + [WILDCARD_WEIGHT] * len(wildcards)
    return (rng or random).choices(pool, weights)[0] if pool else None


def clean_reason(value: object) -> str:
    return " ".join(value.split())[:MAX_REASON] if isinstance(value, str) else ""


async def _picks(store: Store) -> list[dict]:
    """Stored picks, oldest first: {"name", "reason", "source", "since"} with `since` as a datetime."""
    try:
        raw = json.loads(await store.kv_get(AUTO_PICKS_KEY) or "[]")
    except ValueError:
        return []
    picks = []
    for item in raw if isinstance(raw, list) else []:
        try:
            since = datetime.fromisoformat(item["since"])
            ok = isinstance(item["name"], str) and isinstance(item["reason"], str) and isinstance(item["source"], str)
        except (KeyError, TypeError, ValueError):
            continue
        if ok:
            picks.append({**item, "since": since if since.tzinfo else since.replace(tzinfo=timezone.utc)})
    return sorted(picks, key=lambda pick: pick["since"])


def _in_force(picks: list[dict], now: datetime) -> dict | None:
    return next((pick for pick in reversed(picks) if pick["since"] <= now), None)


async def record_pick(
    store: Store, preset: Preset, reason: str, source: str, *, since: datetime | None = None, now: datetime | None = None,
    mood: str = "",
) -> None:
    """Remember a pick that takes effect at `since` (default: now). The last MAX_PICKS are kept, in force or not."""
    now = now or _utc_now()
    picks = await _picks(store)
    picks.append({"name": preset.name, "reason": clean_reason(reason), "source": source, "since": since or now, "mood": mood})
    picks.sort(key=lambda pick: pick["since"])
    await store.kv_set(AUTO_PICKS_KEY, json.dumps([{**pick, "since": pick["since"].isoformat()} for pick in picks[-MAX_PICKS:]]))


async def pick_for_mood(
    home: Home, store: Store, mood: str | None, *, since: datetime | None = None, now: datetime | None = None,
    rng: random.Random | None = None,
) -> Preset | None:
    """Pick the preset that suits `mood` from the table, remember it (from `since`, default now), and return it.
    None when no preset can be picked. Presets worn in the two days before it starts are passed over."""
    now = now or _utc_now()
    start = since or now
    recent = {pick["name"] for pick in await _picks(store) if start - RECENT <= pick["since"] < start}
    chosen = mood_choice(vibe_choices(home), mood, recent, rng)
    if chosen is None:
        return None
    reason = f"you're feeling {mood} today" if mood else ""  # with no mood there is nothing to say about the pick
    await record_pick(store, chosen, reason, "reflection", since=since, now=now, mood=mood or "")
    return chosen


async def pick_history(home: Home, store: Store, now: datetime, days: int = 7) -> list[dict]:
    """The picks that started in the last `days` days, newest first, for the dashboard: when, which preset, the mood, who."""
    history = []
    for pick in reversed(await _picks(store)):
        if not now - timedelta(days=days) <= pick["since"] <= now:
            continue
        preset = await asyncio.to_thread(load_preset, home, pick["name"])
        history.append({
            "since": pick["since"], "name": pick["name"], "title": preset.title if preset else pick["name"],
            "mood": pick.get("mood") if isinstance(pick.get("mood"), str) else "", "source": pick["source"],
        })
    return history


async def ensure_pick(home: Home, store: Store, mood: str | None, now: datetime | None = None) -> bool:
    """When Everywhere becomes `auto` with no pick from the last day, pick for `mood` now. False if nothing can be picked."""
    now = now or _utc_now()
    current = _in_force(await _picks(store), now)
    if current is not None and now - current["since"] < timedelta(days=1) and load_preset(home, current["name"]):
        return True
    return await pick_for_mood(home, store, mood, now=now) is not None


async def vibe(home: Home, store: Store, now: datetime | None = None) -> Vibe:
    name = await global_preset_name(store)
    if name != AUTO:
        return Vibe("locked" if name else "none", await asyncio.to_thread(load_preset, home, name) if name else None)
    pick = _in_force(await _picks(store), now or _utc_now())
    if pick is None:
        return Vibe("auto")
    preset = await asyncio.to_thread(load_preset, home, pick["name"])
    if preset is not None:
        preset = replace(preset, picked=pick["reason"])
    return Vibe("auto", preset, pick["reason"], pick["source"], pick["since"])


class SwitchRefused(ValueError):
    """Why Dom cannot change his vibe right now, in words he can act on."""


async def switch_blocker(home: Home, store: Store, chat_id: int, now: datetime) -> str | None:
    """Why `switch_vibe` is refused in this chat whatever it is called with, or None when a call could succeed.

    The state-dependent refusals live here only, so the tool and the turn note (which tells Dom up front, so he
    stops making refused calls) can never disagree."""
    current = await vibe(home, store, now)
    if current.mode != "auto":
        return "the owner has fixed your preset, so you cannot switch"
    if (await store.get_chat_personality(chat_id))[0]:
        return "this chat has its own preset, so switching would change nothing here"
    if await task_mode(store, chat_id, now) is not None:
        return "you are in task mode here; finish the task first, then switch"
    if current.source == "switch":
        return "you already switched today; wait for tomorrow's pick"
    if not any(current.preset is None or preset.name != current.preset.name for preset in vibe_choices(home)):
        return "there is no other vibe to switch to"
    return None


async def switch_vibe(home: Home, store: Store, chat_id: int, name: object, reason: object, now: datetime) -> Preset:
    """Dom's one extra switch of the day. Only in `auto`, only in a chat without its own preset, once per pick."""
    if (blocked := await switch_blocker(home, store, chat_id, now)) is not None:
        raise SwitchRefused(blocked)
    current = await vibe(home, store, now)
    reason = clean_reason(reason)
    if not reason:
        raise SwitchRefused("give a short reason")
    chosen = next((preset for preset in vibe_choices(home) if preset.name == name), None)
    if chosen is None:
        raise SwitchRefused(f"choose one of: {', '.join(preset.name for preset in vibe_choices(home))}")
    if current.preset is not None and current.preset.name == chosen.name:
        raise SwitchRefused("that is already your vibe")
    await record_pick(store, chosen, reason, "switch", now=now)
    return chosen


# ---- task mode (assistant preset for an important task, owner DM only) -------------------------

@dataclass(frozen=True)
class TaskMode:
    reason: str
    since: datetime
    until: datetime  # moves forward while the owner keeps talking


class TaskRefused(ValueError):
    """Why Dom cannot go into task mode, in words he can act on."""


def _aware(moment: datetime) -> datetime:
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


async def task_mode(store: Store, chat_id: int, now: datetime | None = None) -> TaskMode | None:
    """The task mode in force right now in this chat. Only the owner's DM can be in it, whatever the stored state."""
    if store.scope_for(chat_id, "private") != "owner_dm":
        return None
    raw = decode(await store.kv_get(TASK_KEY))
    try:
        task = TaskMode(str(raw["reason"]), _aware(datetime.fromisoformat(raw["since"])), _aware(datetime.fromisoformat(raw["until"])))
    except (KeyError, TypeError, ValueError):
        return None
    return task if task.until > (now or _utc_now()) else None


async def _save_task(store: Store, task: TaskMode) -> None:
    await store.kv_set(TASK_KEY, json.dumps({"reason": task.reason, "since": task.since.isoformat(), "until": task.until.isoformat()}))


async def start_task_mode(home: Home, store: Store, chat_id: int, reason: object, now: datetime) -> TaskMode:
    """Put the owner's DM into assistant mode, or keep it there and push its end back. Never in another chat, and
    never over a preset the owner pinned on the chat."""
    if store.scope_for(chat_id, "private") != "owner_dm":
        raise TaskRefused("task mode is only for the owner's DM")
    if (await store.get_chat_personality(chat_id))[0]:
        raise TaskRefused("this chat has its own preset, so task mode would change nothing here")
    if load_preset(home, ASSISTANT) is None:
        raise TaskRefused("there is no assistant preset installed")
    reason = clean_reason(reason)
    if not reason:
        raise TaskRefused("give a short reason")
    current = await task_mode(store, chat_id, now)
    task = TaskMode(reason, current.since if current else now, now + TASK_QUIET)
    await _save_task(store, task)
    return task


async def keep_task_mode(store: Store, task: TaskMode, now: datetime) -> None:
    """The owner is still talking: the quiet period starts again."""
    await _save_task(store, replace(task, until=now + TASK_QUIET))


async def end_task_mode(store: Store, chat_id: int, now: datetime) -> bool:
    """Back to the vibe in force. False when task mode was not on."""
    if await task_mode(store, chat_id, now) is None:
        return False
    await store.kv_set(TASK_KEY, "")
    return True
