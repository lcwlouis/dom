"""Room style (Stage 2): how each group texts, and how Dom fits in.

A group's profile is measured from its last 14 days (at most 300 of the people's messages) with dom.style's pure
measures, kept in memory for ten minutes, and never stored or edited: it is rebuilt from the messages. It feeds the turn
note's line (`note_line`, which describes and never instructs). Each turn also measures, from the window already in
memory, how much of the talking Dom does and how lively the room is now: Jev sees that as one line of its state
(`state_line`), and the over-share rule (`hold_back`) holds Dom back when he is well over his share and nobody asked him.
The owner's DM and friends' DMs keep dom.style.room_line."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Literal, Protocol

from dom.models import StoredMessage
from dom.style import (
    BASELINE, ENERGY_WINDOW, PARTICLES, SLANG, Line, RoomStyle, Share, dom_share, emoji_share, energy_label,
    media_shares, measure_room, punctuation, top_emoji, usual_quarter,
)
from dom.triage import Triage

PROFILE_DAYS = 14
PROFILE_HUMANS = 300  # the most of the people's messages a profile reads
PROFILE_TTL = timedelta(minutes=10)
STATE_LAST = 20  # Jev's state line counts Dom's share of the last 20 messages
OVER_SHARE = 1.5  # owner decision 7: held back when over 1.5 fair shares in the last hour, unless addressed
OVER_SHARE_CONFIDENCE = 0.85  # over his share, a reply verdict counts only at this confidence or more
SHARE_WINDOW = timedelta(hours=1)
WORD_MIN = 0.03  # a slang word or particle is named when this share of messages or more use it
_VOCABULARY = {word for words in SLANG.values() for word in words} | set(PARTICLES)
_WORD = re.compile(r"[\w']+")
Energy = Literal["low", "normal", "high"]


@dataclass(frozen=True)
class RoomProfile:
    """A group's measured register: how its people text, never who they are."""

    style: RoomStyle  # length, bursts, casing, particles and laughs, as the DM line measures them
    emoji_share: float | None = None
    top_emoji: tuple[str, ...] = ()
    words: tuple[str, ...] = ()  # the fixed-list slang words and particles the room uses most, most used first
    full_stop: float | None = None
    double_bang: float | None = None
    ellipsis: float | None = None
    sticker_gif: float | None = None  # stickers and GIFs, of all the people's messages
    usual_quarter: float | None = None  # the people's messages in an active quarter-hour, usually
    measured: int = 0

    @classmethod
    def baseline(cls) -> RoomProfile:
        return cls(style=BASELINE)


def _recent_humans(lines: Sequence[Line], most: int) -> list[Line]:
    """`lines` from the `most`-th newest message of the people onward."""
    seen = 0
    for index in range(len(lines) - 1, -1, -1):
        if lines[index].who == "human":
            seen += 1
            if seen == most:
                return list(lines[index:])
    return list(lines)


def common_words(texts: Sequence[str], n: int = 2) -> tuple[str, ...]:
    """The slang words and particles (fixed lists, owner decision 4) that WORD_MIN of the messages or more use."""
    if not texts:
        return ()
    used = Counter(word for t in texts for word in dict.fromkeys(w.lower() for w in _WORD.findall(t)) if word in _VOCABULARY)
    return tuple(word for word, count in used.most_common() if count / len(texts) >= WORD_MIN)[:n]


def build_profile(lines: Sequence[Line]) -> RoomProfile | None:
    """The profile of the people in `lines` (oldest first), from their last PROFILE_HUMANS messages; None with fewer
    than dom.style.ROOM_MINIMUM typed messages."""
    lines = _recent_humans(lines, PROFILE_HUMANS)
    typed = [line for line in lines if line.text.strip() or not line.media]
    style = measure_room(typed, sample=PROFILE_HUMANS)
    if style is None:
        return None
    texts = [line.text for line in typed if line.who == "human" and line.text.strip()]
    marks = punctuation(texts)
    media = media_shares(lines)
    return RoomProfile(
        style=style,
        emoji_share=emoji_share(texts),
        top_emoji=tuple(top_emoji(texts, 2)),
        words=common_words(texts),
        full_stop=marks.get("full_stop"),
        double_bang=marks.get("double_bang"),
        ellipsis=marks.get("ellipsis"),
        sticker_gif=(media["sticker"] + media["gif"]) if media else None,
        usual_quarter=usual_quarter(lines, lines[-1].at) if lines else None,
        measured=style.measured,
    )


def note_line(profile: RoomProfile, energy: Energy | None) -> str:
    """The turn note's line for a group. Length, bursts and casing always; everything else only when the group is
    clearly unlike most (a plain group gets a short line). It describes; it never instructs."""
    style = profile.style
    size = round(style.median_length / 5) * 5 or 5
    length = "short" if style.median_length < 45 else "medium" if style.median_length < 100 else "long"
    parts = [
        f"{length} messages (about {size} characters)",
        "mostly one at a time" if style.single_share >= 0.65
        else "often a few in a row" if style.single_share >= 0.4 else "usually several in a row",
        "usually capitalised" if style.capital_share >= 0.65
        else "usually lowercase" if style.capital_share <= 0.35 else "capitalised about half the time",
    ]
    if profile.emoji_share is not None and profile.emoji_share >= 0.15:
        shown = f" ({' '.join(profile.top_emoji)})" if profile.top_emoji else ""
        parts.append(f"emoji in about 1 in {max(1, round(1 / profile.emoji_share))}{shown}")
    if profile.sticker_gif is not None and profile.sticker_gif >= 0.1:
        parts.append("sends stickers and GIFs often")
    if profile.words:
        parts.append("says " + " and ".join(profile.words))
    elif style.particle_rate >= 15:
        parts.append("Singlish particles common")
    laughs = sorted(((share, kind) for kind, share in style.laughs.items() if share >= 0.05), reverse=True)
    if laughs:
        parts.append("laughs with " + " and ".join(kind for _, kind in laughs[:2]))
    if profile.full_stop is not None:
        if profile.full_stop <= 0.1:
            parts.append("rarely ends with a full stop")
        elif profile.full_stop >= 0.4:
            parts.append("often ends with a full stop")
    if profile.double_bang is not None and profile.double_bang >= 0.1:
        parts.append('often "!!"')
    if profile.ellipsis is not None and profile.ellipsis >= 0.15:
        parts.append('often trails off with "..."')
    if energy == "high":
        parts.append("lively right now")
    elif energy == "low":
        parts.append("quiet right now")
    return "this room: " + ", ".join(parts) + "."


# --- Each turn, from the window -------------------------------------------------------------------------------------

def window_lines(rows: Sequence[StoredMessage]) -> list[Line]:
    """The window's chat messages as dom.style lines (events, which are the owner's commands, left out)."""
    lines = []
    for m in rows:
        if m.role not in ("user", "assistant"):
            continue
        try:
            at = datetime.fromisoformat(m.created_at)
        except (TypeError, ValueError):
            continue
        if at.tzinfo is None:
            at = at.replace(tzinfo=timezone.utc)
        who = "dom" if m.role == "assistant" else "bot" if m.is_bot else "human"
        lines.append(Line(who=who, sender=m.sender_user_id, text=m.text or "", at=at, chat=str(m.chat_id)))
    return lines


def energy_now(lines: Sequence[Line], now: datetime, usual: float | None) -> Energy | None:
    """The people's messages in the last quarter-hour against the room's usual one: low, normal or high."""
    if not usual:
        return None
    recent = sum(1 for line in lines if line.who == "human" and now - ENERGY_WINDOW < line.at <= now)
    return energy_label(recent / usual)


def hour_share(lines: Sequence[Line], now: datetime) -> Share:
    """Dom's share of the last hour's messages."""
    return dom_share(lines, since=now - SHARE_WINDOW)


def state_line(lines: Sequence[Line], now: datetime, *, usual_quarter: float | None) -> str:
    """One line of Jev's state for a group: how much of the recent talking Dom did, how many people are in it, and
    whether the room is winding down or lively."""
    said = [line for line in lines if line.who != "bot"][-STATE_LAST:]
    mine = sum(1 for line in said if line.who == "dom")
    people = len({line.sender for line in said if line.who == "human"})
    talking = "1 person is talking" if people == 1 else f"about {people} people are talking"
    out = f"Dom sent {mine} of the last {len(said)} messages here; {talking}"
    energy = energy_now(lines, now, usual_quarter)
    if energy == "low":
        out += "; the room is winding down"
    elif energy == "high":
        out += "; the room is lively"
    return out + "."


def reply_note(state: str) -> str:
    """The turn note's guidance for answering in a group, which holds with or without a triage verdict. `state` is
    `state_line`'s measure of how much Dom has been talking, or "" when it couldn't be taken."""
    measured = f" {state}" if state else ""
    return (
        'group manners: silence is the default here ({"no_response":true}). Stay out when people are talking between '
        "themselves, the point is already answered, it is only an acknowledgment or the chat is winding down. Answer "
        "when someone seeks your input by name, tags you, replies with a question or clearly follows up with you. "
        "A passing mention or a closing thanks needs no reply. Speak up with "
        "fresh, useful help or an important correction. The more you have already said, the higher that bar. One short "
        "message is your whole turn for a point: once you have made it, leave it to them, and put no reaction, sticker "
        "or GIF on top of words unless they ask for one. If someone tells you to stop, stop." + measured
    )


def hold_back(triage: Triage, *, addressed: bool, share: Share) -> Literal["react", "skip"] | None:
    """The over-share rule (room style §4.3). In a group where Dom is not addressed and his share of the last hour is
    more than OVER_SHARE fair shares, a verdict that would have him reply (a reply, or any verdict Jev was unsure of)
    counts only as a reply at OVER_SHARE_CONFIDENCE or more: below it he reacts when Jev gave an emoji, else stays out.
    A confident ignore or react stands as it is. None when the rule doesn't apply. The owner's quiet directive is
    checked before this and wins."""
    if addressed or not share.over(OVER_SHARE):
        return None
    if triage.confident and triage.action in ("ignore", "react"):
        return None  # he wasn't going to reply anyway: the verdict stands
    if triage.action == "reply" and triage.confidence is not None and triage.confidence >= OVER_SHARE_CONFIDENCE:
        return None
    return "react" if triage.emoji else "skip"


def hold_follow_up(confidence: float, *, addressed: bool, share: Share) -> bool:
    """The over-share rule on a think-more follow-up (adaptive effort §3.6): when Dom is over OVER_SHARE fair shares of
    the last hour and wasn't addressed, it goes out only when Jev's gate was at least OVER_SHARE_CONFIDENCE sure."""
    return not addressed and share.over(OVER_SHARE) and confidence < OVER_SHARE_CONFIDENCE


# --- The profile cache ---------------------------------------------------------------------------------------------

class GroupLines(Protocol):
    async def group_style_lines(self, chat_id: int | str | None, since: str) -> list[Line]: ...


class RoomProfiles:
    """Each group's profile for PROFILE_TTL, else every group's together (a group with too few messages), else the
    baseline."""

    def __init__(self) -> None:
        self._kept: dict[str | None, tuple[datetime, RoomProfile | None]] = {}

    async def _measure(self, store: GroupLines, chat_id: str | None, now: datetime) -> RoomProfile | None:
        kept = self._kept.get(chat_id)
        if kept is not None and now - kept[0] < PROFILE_TTL:
            return kept[1]
        since = (now - timedelta(days=PROFILE_DAYS)).isoformat()
        profile = build_profile(await store.group_style_lines(None if chat_id is None else int(chat_id), since))
        self._kept[chat_id] = (now, profile)
        return profile

    async def get(self, store: GroupLines, chat_id: int | str, now: datetime) -> RoomProfile:
        own = await self._measure(store, str(chat_id), now)
        if own is not None:
            return own
        every = await self._measure(store, None, now)
        # Every group's messages together say how people text here, but nothing about this room's pace.
        return replace(every, usual_quarter=None) if every is not None else RoomProfile.baseline()

