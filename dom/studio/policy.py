"""Rolling studio quotas and the media actions allowed in each chat."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Collection, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from math import ceil, floor
from typing import TYPE_CHECKING, Literal

from dom.config import StudioConfig, StudioFallback, StudioLimits, StudioTier
from dom.store import Store
from dom.traits import Preset

if TYPE_CHECKING:
    from dom.studio.events import EventDays

Kind = Literal["voice", "video_note", "photo", "special"]
SWITCH = {"voice": "voice", "video_note": "video_notes", "photo": "images", "special": "special"}
Spontaneity = Literal["rarely", "sometimes", "often"]
# How readily Dom adds media on his own (studio.spontaneity): the lead of the turn note, a multiplier on every
# per-chat limit (gaps divide by it), and (when studio.proactive is on) how readily good-moment nudges fire. The
# global daily total, the switches and the spend caps stay as they are.
SPONTANEITY_SCALE: dict[Spontaneity, float] = {"rarely": 0.5, "sometimes": 1.0, "often": 2.0}


@dataclass(frozen=True)
class NudgePace:
    """Good-moment nudge eagerness for one spontaneity level: DM draw, group draw, and minimum spacing per chat."""

    dm_chance: float
    group_chance: float
    spacing: timedelta

    def chance(self, scope: str) -> float:
        return self.group_chance if scope == "group" else self.dm_chance


NUDGE_PACE: dict[Spontaneity, NudgePace] = {
    "rarely": NudgePace(dm_chance=0.20, group_chance=0.10, spacing=timedelta(hours=6)),
    "sometimes": NudgePace(dm_chance=0.35, group_chance=0.15, spacing=timedelta(hours=4)),
    "often": NudgePace(dm_chance=0.50, group_chance=0.25, spacing=timedelta(hours=3)),
}
STUDIO_LEADS: dict[Spontaneity, str] = {
    "rarely": "Most replies stay text. Keep these for the rare moment one truly adds something; when in doubt, send text.",
    "sometimes": "Most replies stay text. Use these sparingly when they add something.",
    "often": "Send one when it fits: a voice note or a photo now and then makes you feel real. "
             "Quick back-and-forth can stay text.",
}
STUDIO_RULES = (
    "Never speak private details aloud, describe the machinery behind these actions, or use media in a private reply. "
    "These are fields of your final JSON answer, next to \"bubbles\": they are not tools, so never call a tool named "
    "image, photo, voice or video_note. Writing [photo] or similar in a bubble sends nothing."
)
STUDIO_NOTE = f"{STUDIO_LEADS['sometimes']} {STUDIO_RULES}"  # today's wording, and the default level
UNAVAILABLE_NOTE = (
    "You can't send voice notes, video notes or photos right now. Never write one out as text or promise one; "
    "if asked, say not right now, in your own words."
)
# Why a kind is held back, when that is this chat's own doing, so Dom never explains it by saying he only does text.
HELD_BACK = (
    "Not right now, and why: {why}. If asked for one, give that reason in your own words; never say you can't make them "
    "or only do text."
)
HELD_NAMES: dict[Kind, str] = {"voice": "voice notes", "video_note": "round videos", "photo": "photos"}
ACTION_NOTES = {
    "voice": '"voice": spoken text (up to 600 characters)',
    "video_note": '"video_note": {"text": spoken text up to 200 characters, "scene": where you are and what is around you, '
                  'up to 200 characters; each note is filmed in a fresh scene} '
                  '(a round Telegram video message, also called a telebubble / video bubble)',
    "photo": '"image": a scene up to 300 characters (a selfie anywhere, or a scene in cyberspace; leave clothing to the outfit)',
    "special": '"video_note": {"text": spoken text up to 120 characters, "scene": as above, "special": true} '
               "for a milestone, birthday or an explicit request",
}


SCENE_LIMIT = 300  # the longest scene the studio's image endpoint and the cloud image path take
# A video note is animated as a talking head from its still, so the still needs a face the animator can find and move:
# a mirror selfie with the phone over the face, or a figure too small to see, gives a note whose face barely moves.
STILL_FRAMING = "Facing the camera, face clearly visible, nothing covering it."


def still_scene(scene: str) -> str:
    """The prompt for a video note's still: the scene, shortened to leave room, then the framing it must keep."""
    room = SCENE_LIMIT - len(STILL_FRAMING) - 1
    return f"{' '.join(scene.split())[:room].rstrip()} {STILL_FRAMING}"


# Each studio switch in config.toml, its plain name, and the kinds it turns on (the profile photo uses the local
# studio's portrait endpoint, so only the studio serves it).
SWITCH_LABELS = {
    "voice": "voice notes", "video_notes": "round video notes", "images": "photos", "special": "special video notes",
    "profile_photo_follows_preset": "the profile photo",
}
SWITCH_KINDS: dict[str, tuple[Kind, ...]] = {
    "voice": ("voice",), "video_notes": ("video_note",), "images": ("photo",), "special": ("special",),
    "profile_photo_follows_preset": (),
}


def backups(config: StudioConfig, kind: Kind) -> tuple[StudioFallback, ...]:
    """The cloud backups that may serve a kind; a Gemini voice runs only on a key confirmed as paid."""
    if kind == "photo":
        return config.image_fallbacks
    if kind == "voice":
        return tuple(p for p in config.voice_fallbacks if p.provider != "gemini_tts" or p.paid)
    return config.video_fallbacks  # everyday and special video notes


def local(config: StudioConfig) -> bool:
    """The local studio is set up: switched on with an address."""
    return config.enabled and bool(config.base_url)


def servable(config: StudioConfig, kind: Kind) -> bool:
    return local(config) or bool(backups(config, kind))


def switch_servable(
    config: StudioConfig, switch: str, has_key: Callable[[str], bool], *, studio_up: bool = True,
) -> bool:
    """Whether anything set up can serve a studio switch: the local studio (unless `studio_up` says it is not answering),
    or a cloud backup for its kind whose key variable holds a value. `has_key` reads .env, so callers run this off the
    event loop."""
    return (studio_up and local(config)) or any(
        has_key(backup.api_key_env) for kind in SWITCH_KINDS[switch] for backup in backups(config, kind))


def unserved(config: StudioConfig, has_key: Callable[[str], bool], *, studio_up: bool = True) -> list[str]:
    """The switches that are on although nothing set up can serve them; Dom sends text in their place."""
    return [label for switch, label in SWITCH_LABELS.items()
            if getattr(config, switch) and not switch_servable(config, switch, has_key, studio_up=studio_up)]


def enabled(config: StudioConfig, scope: str, kind: Kind) -> bool:
    return ((kind != "special" or scope == "owner_dm") and getattr(config, SWITCH[kind])
            and servable(config, kind))


def outfits(config: StudioConfig, preset: Preset | None) -> tuple[str, ...]:
    if preset is not None and preset.outfits:
        return preset.outfits
    return (config.default_outfit,) if config.default_outfit else ()


# The good-moment nudge (v0.9.5, dom.studio.moments): what it names, and why now, by moment. It leads the studio note;
# the rules above still follow it.
NUDGE_NAMES: dict[Kind, str] = {"voice": "a voice note", "photo": "a photo", "video_note": "a round video note"}
NUDGE_WHY = {
    "greeting": "it's a hello, or the first time you're talking here today",
    "day": "they asked what you're up to, so you can show or tell them",
    "photo": "they shared a photo, so you can share one back",
    "relaxed": "the chat is easy-going and you haven't sent one here in a while",
    "opener": "you're texting first, so you can open with one of what you're up to right now, as you are today",
}
NUDGE_WITHDRAWN = (
    "This turn looked something up, so the good-moment note about media no longer applies: answer in text."
)


def nudge_line(moment: str, offered: Iterable[str]) -> str:
    """The nudge for a good moment, naming the kinds on offer (special notes are for milestones, never nudged); empty
    when none is."""
    names = [name for kind, name in NUDGE_NAMES.items() if kind in offered]
    if not names:
        return ""
    what = names[0] if len(names) == 1 else f"{', '.join(names[:-1])} or {names[-1]}"
    return (
        f"This is a good moment for {what}: {NUDGE_WHY[moment]}. Send one with this message unless it would feel off. "
        "A voice note is spoken, so it doesn't count as a long text: any bubbles with it can stay short, or be left out. "
        "Don't say in it what your bubbles already say."
    )


def turn_note(
    remaining: dict[Kind, int], wardrobe: tuple[str, ...], event: str = "", spontaneity: Spontaneity = "sometimes",
    nudge: str = "",
) -> str:
    """The studio part of the turn note. A good-moment `nudge` (nudge_line) leads it, before the level's lead and the
    rules."""
    if not remaining:
        return ""
    lines = [nudge] if nudge else []
    lines += [f"{STUDIO_LEADS[spontaneity]} {STUDIO_RULES}", "At most one of these per reply."]
    if event:
        lines.append(event)
    for kind, count in remaining.items():
        lines.append(f"Optional action {ACTION_NOTES[kind]} ({count} left in its rolling limit).")
    if wardrobe and any(kind != "voice" for kind in remaining):
        lines.append(f'Optional "outfit" for photos or video notes: {", ".join(wardrobe)}.')
    return "\n".join(lines)


GAP_FIELDS: dict[Kind, str] = {
    "voice": "voice_gap_minutes", "video_note": "video_gap_minutes", "photo": "image_gap_minutes",
    "special": "special_gap_minutes",
}


@dataclass(frozen=True)
class Standing:
    """Where a chat stands against its studio limits: what is left of each kind (counting the global daily total, but
    not the gaps or the switches), how much of the global total is left, when each kind's gap ends if it hasn't, and
    the part of `left` that is only there because of an event day (the item would pass the normal limits)."""

    left: dict[Kind, int]
    daily_left: int
    gaps: dict[Kind, datetime]
    normal: dict[Kind, int]  # what is left under the normal limits alone, with no event day
    used: dict[Kind, int] = field(default_factory=dict)  # this chat's items of each kind inside its rolling window

    @property
    def next_at(self) -> datetime | None:
        """When every kind is free of its gap, if any gap is running."""
        return max(self.gaps.values(), default=None)


def scaled(limit: int, scale: float) -> int:
    """A per-chat limit under the spontaneity multiplier: rounded down, never to zero from a limit the owner left on
    (a zero limit stays off)."""
    return limit if limit <= 0 or scale == 1.0 else max(1, floor(limit * scale + 1e-9))


def windows(tier: StudioTier, scale: float = 1.0) -> dict[Kind, tuple[int, timedelta]]:
    """Each kind's cap (under the spontaneity multiplier) and rolling window; a daily video or image limit wins when set."""
    day, week = timedelta(days=1), timedelta(days=7)
    caps = {
        "voice": (tier.voice_daily, day),
        "video_note": (tier.video_weekly, week) if tier.video_daily is None else (tier.video_daily, day),
        "photo": (tier.image_weekly, week) if tier.image_daily is None else (tier.image_daily, day),
        "special": (tier.special_daily, day),
    }
    return {kind: (scaled(cap, scale), window) for kind, (cap, window) in caps.items()}


def gap_minutes(tier: StudioTier, kind: Kind, scale: float = 1.0) -> int:
    """A kind's gap in minutes: the divisor of the spontaneity multiplier lengthens it for rarely, shortens it for often."""
    own = getattr(tier, GAP_FIELDS[kind])
    minutes = tier.gap_minutes if own is None else own
    return minutes if scale == 1.0 else round(minutes / scale)


def gap_ends(
    tier: StudioTier, rows: list[tuple[str, datetime]], now: datetime, scale: float = 1.0,
) -> dict[Kind, datetime]:
    """When each kind's minimum gap ends, for the kinds still waiting. A kind with a gap of its own is spaced only from
    its own last item. The kinds without one share the general `gap_minutes` and are spaced from each other, so a
    config that sets no per-kind gap behaves as it always did: any media holds back the next."""
    shared = {kind for kind in GAP_FIELDS if getattr(tier, GAP_FIELDS[kind]) is None}
    ends = {}
    for kind in GAP_FIELDS:
        lane = shared if kind in shared else {kind}
        last = max((stamp for item, stamp in rows if item in lane), default=None)
        if last is not None and (end := last + timedelta(minutes=gap_minutes(tier, kind, scale))) > now:
            ends[kind] = end
    return ends


def _about(wait: timedelta) -> str:
    """A wait in plain words, rounded up, so Dom never names a moment that is still too early."""
    minutes = ceil(wait.total_seconds() / 60)
    if minutes <= 90:
        return f"{max(5, ceil(minutes / 5) * 5)} minutes"
    hours = ceil(minutes / 60)
    return f"{hours} hours" if hours < 48 else f"{ceil(hours / 24)} days"


def held_back(where: Standing, kinds: Collection[Kind], now: datetime, *, sending: bool = False) -> str:
    """Why each of `kinds`, which could be made but isn't on offer, is held back, or "". Only this chat's own sends count:
    one on its way, the gap since the last one, or its own limit. The global daily total is other chats' doing and an
    event day's spent extras are the owner's budget, so neither is given, nor is a wait that would end on one of them."""
    if sending:
        return HELD_BACK.format(why="one is already on its way here")
    if where.daily_left <= 0:
        return ""
    reasons: dict[str, list[str]] = {}
    for kind, name in HELD_NAMES.items():
        if kind not in kinds:
            continue
        if kind == "video_note" and where.left[kind] <= 0 and "special" in kinds and where.left["special"] > 0:
            kind = "special"  # asked for a round video, he can still send a special one once its gap ends
        if where.left[kind] <= 0:
            if where.used.get(kind):
                reasons.setdefault("you have sent as many here as you can for now", []).append(name)
        elif kind in where.gaps and where.normal[kind] > 0:
            wait = _about(where.gaps[kind] - now)
            reasons.setdefault(f"you sent something here already, free again in about {wait}", []).append(name)
    if not reasons:
        return ""
    return HELD_BACK.format(why="; ".join(f"{', '.join(names)}: {why}" for why, names in reasons.items()))


def boosted(limit: int, boost: float) -> int:
    """A limit under an event day's multiplier: rounded down, so it never passes the owner's ceiling, and never below
    the normal limit."""
    return max(limit, floor(limit * boost + 1e-9))


def event_limit(configured: int, scale: float, boost: float, ceiling: float) -> int:
    """A per-chat limit on an event day: the spontaneity-scaled limit under the day's multiplier, held to the owner's
    event ceiling on the limit as configured, so a level and an event day never stack past it (a limit of 2 with a 2x
    ceiling is 4 at most, at any level), and never below the scaled limit."""
    now = scaled(configured, scale)
    return min(boosted(now, boost), max(now, floor(configured * ceiling + 1e-9)))


def standing(
    limits: StudioLimits, scope: str, total: int, rows: list[tuple[str, datetime]], now: datetime,
    boost: float = 1.0, spontaneity: Spontaneity = "sometimes", ceiling: float | None = None,
    *, ignore_daily_budget: bool = False,
) -> Standing:
    """`total` is the studio items sent across all chats in the last 24 hours (plus any in flight); `rows` is this
    chat's rolling week of deliveries. `boost` is the event-day multiplier on every limit (1 when there is none): `left`
    counts what the boosted limits allow, `normal` what the usual ones do. `spontaneity` scales every per-chat limit and
    gap; the global daily total is the owner's ceiling and is never scaled, so no level raises past it. When
    `ignore_daily_budget` is True (local Studio exempt from budget), per-chat frequency limits, spontaneity and cooldown
    gaps still apply while the global daily budget cap does not clamp them."""
    tier, scale = getattr(limits, scope), SPONTANEITY_SCALE[spontaneity]
    ceiling = max(boost, 1.0) if ceiling is None else max(ceiling, 1.0)
    configured = windows(tier)
    daily_normal = max(limits.daily - total, 0)
    daily_boosted = max(boosted(limits.daily, boost) - total, 0)
    left, normal, used = {}, {}, {}
    for kind, (cap, window) in windows(tier, scale).items():
        count = used[kind] = sum(item == kind and stamp > now - window for item, stamp in rows)
        chat_normal = max(cap - count, 0)
        chat_boosted = max(event_limit(configured[kind][0], scale, boost, ceiling) - count, 0)
        normal[kind] = chat_normal if ignore_daily_budget else min(chat_normal, daily_normal)
        left[kind] = chat_boosted if ignore_daily_budget else min(chat_boosted, daily_boosted)
    return Standing(left, max(daily_boosted, 1) if ignore_daily_budget else daily_boosted, gap_ends(tier, rows, now, scale), normal, used)


class StudioQuota:
    def __init__(self, store: Store, events: EventDays | None = None):
        self.store = store
        self.events = events
        self._lock = asyncio.Lock()
        self._pending: set[int] = set()
        self._daily_slots: set[int] = set()  # non-exempt jobs, plus exempt jobs that move to cloud
        self._stills: set[int] = set()  # extra items made within a video's reservation

    def _ceiling(self, config: StudioConfig) -> float:
        """The owner's event-day maximum multiplier (1 with no event days)."""
        return 1.0 if self.events is None else config.event_day_max_multiplier

    async def _boost(self, now: datetime) -> float:
        return 1.0 if self.events is None else await self.events.multiplier(now)

    @staticmethod
    def _ignore_budget(config: StudioConfig) -> bool:
        return bool(config.local_exempt_from_budget and local(config))

    async def _remaining(self, config: StudioConfig, scope: str, chat_id: int, now: datetime) -> dict[Kind, int]:
        if not any(enabled(config, scope, kind) for kind in SWITCH) or chat_id in self._pending:
            return {}
        total, rows = await self.store.studio_usage(chat_id, now)
        now_standing = standing(
            config.limits, scope, total + len(self._pending) + len(self._stills), rows, now,
            await self._boost(now), config.spontaneity,
            self._ceiling(config), ignore_daily_budget=self._ignore_budget(config),
        )
        result = {}
        for kind, left in now_standing.left.items():
            if left <= 0 or kind in now_standing.gaps or not enabled(config, scope, kind):
                continue
            # Past its normal limit, an item (an event day's extra) also has to fit the month's unused budget.
            if now_standing.normal[kind] <= 0 and not (self.events is not None and await self.events.may_extra(kind)):
                continue
            result[kind] = left
        return result

    def sending(self, chat_id: int) -> bool:
        """A studio item for this chat is reserved and on its way."""
        return chat_id in self._pending

    async def standing(self, config: StudioConfig, scope: str, chat_id: int, now: datetime) -> Standing:
        """Where a chat stands now, for the dashboard. It reserves nothing and takes no lock: a reply in flight still
        counts toward the global total."""
        total, rows = await self.store.studio_usage(chat_id, now)
        return standing(
            config.limits, scope, total + len(self._pending) + len(self._stills), rows, now,
            await self._boost(now), config.spontaneity,
            self._ceiling(config), ignore_daily_budget=self._ignore_budget(config),
        )

    @asynccontextmanager
    async def reserve_still(self, config: StudioConfig, scope: str, chat_id: int, now: datetime):
        """Hold a second slot until this frame has been counted or abandoned. Never lock during a render."""
        async with self._lock:
            accepted = (chat_id in self._pending and chat_id not in self._stills
                        and (await self.standing(config, scope, chat_id, now)).daily_left > 0)
            if accepted:
                self._stills.add(chat_id)
        try:
            yield accepted
        finally:
            if accepted:
                self._stills.discard(chat_id)

    async def cloud_daily_allowed(self, config: StudioConfig, scope: str, chat_id: int, now: datetime) -> bool:
        """Claim the daily slot before a local-exempt job starts paid work. A recheck reuses the same slot."""
        async with self._lock:
            if chat_id not in self._pending:
                return False
            total, rows = await self.store.studio_usage(chat_id, now)
            # Even this chat's pending still is extra, separate from the eventual video or voice delivery.
            other = len(self._daily_slots - {chat_id}) + len(self._stills)
            if standing(
                config.limits, scope, total + other, rows, now, await self._boost(now), config.spontaneity,
                self._ceiling(config), ignore_daily_budget=False,
            ).daily_left <= 0:
                return False
            self._daily_slots.add(chat_id)
            return True

    async def remaining(self, config: StudioConfig, scope: str, chat_id: int, now: datetime) -> dict[Kind, int]:
        async with self._lock:
            return await self._remaining(config, scope, chat_id, now)

    @asynccontextmanager
    async def reserve(self, config: StudioConfig, scope: str, chat_id: int, kind: Kind, now: datetime):
        # Reservations cover the request and the Telegram write. The lock covers only the quota lookup.
        async with self._lock:
            accepted = kind in await self._remaining(config, scope, chat_id, now)
            if accepted:
                self._pending.add(chat_id)
                if not self._ignore_budget(config):
                    self._daily_slots.add(chat_id)
        try:
            yield accepted
        finally:
            if accepted:
                self._daily_slots.discard(chat_id)
                self._pending.discard(chat_id)
