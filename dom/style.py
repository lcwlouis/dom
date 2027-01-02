"""How Dom's replies read against the room: pure functions, no I/O.

`scrub_dashes` rewrites the em and en dashes the room never uses (P1). `RoomStyle` measures how a chat really texts,
and `room_line` says so in the turn note. `too_long` and `repeated_bits` are the reply gates run_turn puts a reply
back on (D24 b, D26 a), and `tells` is the scorer `dom eval tone` prints."""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from statistics import StatisticsError, correlation, median
from typing import Literal

# Dashes the room never typed: figure, en, em and the horizontal bar.
DASHES = "\u2012\u2013\u2014\u2015"
_DASH = f"[{DASHES}]"
_SP = r"[^\S\r\n]"  # a space within a line, a non-breaking one included
_DASHES = rf"{_DASH}(?:{_SP}*{_DASH})*"  # a run of dashes, spaced or not ("hmm \u2014 \u2014 ok")
# What a dash rewrite never touches: code spans and blocks, and links, with a scheme or without one ("www.x.test/a",
# "x.test/a": a dotted host followed by a path).
_PROTECTED = re.compile(
    r"```.*?```|`[^`\n]*`|https?://\S+|(?<![^\s(])www\.\S+|(?<![^\s(])(?:[^\W_](?:[\w-]*[^\W_])?\.)+[^\W\d_]{2,}/\S*",
    re.DOTALL,
)
# A range between numbers, past a unit or a currency sign: "3\u20135", "5% \u2014 10%", "$5 \u2014 $10".
_RANGE = re.compile(rf"(?<=\d)([%\u00b0\u2030]?){_SP}*{_DASHES}{_SP}*(?=[$\u00a2\u00a3\u00a5\u20ac\u20b9\u20a9\u20b1]?\d)")
_MINUS = re.compile(rf"(?<![^\W_]){_DASH}(?=\d)")  # a minus sign: "it's \u20135 outside", "balance: \u201320"
_COMPOUND = re.compile(r"(?<=[^\W\d_])\u2013(?=[^\W\d_])")  # an unspaced en dash in a word pair: "Jan-Mar"
_DAY = (
    r"(?:Mon(?:day)?|Tue(?:s|sday)?|Wed(?:nesday)?|Thu(?:rs|rsday)?|Fri(?:day)?|Sat(?:urday)?|Sun(?:day)?|Jan(?:uary)?|Feb(?:ruary)?"
    r"|Mar(?:ch)?|Apr(?:il)?|May|June?|July?|Aug(?:ust)?|Sep(?:t|tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)"
)
# From one day or month to another: "Mon 28\u2013Thu 31 Dec", "28 Dec \u2013 Fri". A full stop there reads as two days.
_DAYS = re.compile(rf"\b({_DAY}{_SP}+\d{{1,2}}|\d{{1,2}}{_SP}+{_DAY}|{_DAY}){_SP}*\u2013{_SP}*(?={_DAY}\b)")
_ASIDE = re.compile(
    rf"(?<=\w){_SP}*{_DASH}{_SP}*([^\s{DASHES}.!?][^{DASHES}.!?\n]{{0,79}}?){_SP}*{_DASH}{_SP}*(?=\w)"
)
_LINE_START = re.compile(rf"^({_SP}*){_DASHES}{_SP}*", re.MULTILINE)
_TRAILING = re.compile(rf"{_SP}*{_DASHES}{_SP}*(?=\r?$)", re.MULTILINE)
_CLAUSE = re.compile(rf"{_SP}*{_DASHES}{_SP}*(?=(\S+))")
_PRONOUN_I = re.compile(r"I(?:['\u2019]|\b)")  # "I" is capitalised anywhere: it starts no sentence


_PUNCTUATION = ",.!?;:\u2026"


def _after_punctuation(match: re.Match[str]) -> bool:
    return match.start() > 0 and match.string[match.start() - 1] in _PUNCTUATION


def _clause_break(match: re.Match[str]) -> str:
    """A dash between clauses: a full stop before a capital, else a comma; just a space after punctuation already
    there (a dash after "wait," leaves "wait, no")."""
    if _after_punctuation(match):
        return " "
    word = match.group(1)
    return ". " if word[0].isupper() and not _PRONOUN_I.match(word) else ", "


def _aside(match: re.Match[str]) -> str:
    return f", {match.group(1).strip()}, "


def _scrub_plain(text: str) -> str:
    text = _RANGE.sub(r"\1-", text)
    text = _MINUS.sub("-", text)
    text = _COMPOUND.sub("-", text)
    text = _DAYS.sub(r"\1 to ", text)
    text = _ASIDE.sub(_aside, text)
    text = _LINE_START.sub(r"\1- ", text)
    text = _TRAILING.sub("...", text)
    return _CLAUSE.sub(_clause_break, text)


def scrub_dashes(text: str) -> str:
    """`text` with every em and en dash rewritten the way the room would type it: a hyphen between digits or inside
    a word pair and as a minus sign, commas around a paired aside, a full stop or a comma between clauses (by the
    next word's case), "- " at the start of a line and "..." at its end. Code spans, code blocks and links are left
    exactly as they are."""
    if not any(dash in text for dash in DASHES):
        return text
    kept: list[str] = []

    def hold(match: re.Match[str]) -> str:
        kept.append(match.group(0))
        return f"\ue000{len(kept) - 1}\ue001"

    text = _scrub_plain(_PROTECTED.sub(hold, text))
    return re.sub(r"\ue000(\d+)\ue001", lambda m: kept[int(m.group(1))], text)


# --- How a room texts -------------------------------------------------------------------------------------------

# Singlish particles counted in a room's messages, as whole words (the Singapore pack glosses lah, lor and mah).
PARTICLES = ("lah", "lor", "leh", "meh", "hor", "sia", "mah")
_PARTICLE = re.compile(r"\b(?:" + "|".join(PARTICLES) + r")\b", re.IGNORECASE)
LAUGHS = {
    "lol": re.compile(r"\blo+l+\b", re.IGNORECASE),
    "lmao": re.compile(r"\blmf?ao+\b", re.IGNORECASE),
    "haha": re.compile(r"\b(?:ha){2,}h?\b|\bhehe+\b", re.IGNORECASE),
    "😂": re.compile("[\U0001F602\U0001F923]"),
    "💀": re.compile("\U0001F480"),
}
ROOM_SAMPLE = 50  # a chat's register is measured on its last 50 human messages
ROOM_MINIMUM = 15  # with fewer, it falls back to all chats, then to the measured baseline
TURN_GAP = timedelta(minutes=5)  # messages from one sender further apart than this are separate turns


@dataclass(frozen=True)
class Line:
    """One message in a chat, as the style measures see it: who wrote it, and nothing that names them."""

    who: Literal["dom", "human", "bot"]
    sender: int | None
    text: str
    at: datetime
    chat: str = ""
    media: str | None = None  # the media kind ("sticker", "animation", "photo"...), never the file; text "" if bare


def _starts_capital(text: str) -> bool | None:
    """Whether a message starts with a capital; None when it starts with no letter (an emoji, a number)."""
    first = text.lstrip()[:1]
    return first.isupper() if first.isalpha() else None


def turns(lines: Sequence[Line]) -> list[list[Line]]:
    """The lines grouped into turns: a run of messages from one person (or of Dom's bubbles) in one chat, with no one
    else between them and no gap over TURN_GAP. A turn is a reply's bubbles, or a person's burst of messages."""
    grouped: list[list[Line]] = []
    last: dict[str, list[Line]] = {}
    for line in lines:
        run = last.get(line.chat)
        prev = run[-1] if run else None
        if prev is not None and prev.who == line.who and prev.sender == line.sender and line.at - prev.at <= TURN_GAP:
            run.append(line)
            continue
        run = [line]
        last[line.chat] = run
        grouped.append(run)
    return grouped


def laughter(texts: Sequence[str]) -> dict[str, float]:
    """The share of messages that laugh each way, by kind."""
    if not texts:
        return {}
    return {kind: sum(1 for t in texts if pattern.search(t)) / len(texts) for kind, pattern in LAUGHS.items()}


def particle_rate(texts: Sequence[str]) -> float:
    """Singlish particles per 100 messages."""
    return 100 * sum(len(_PARTICLE.findall(t)) for t in texts) / len(texts) if texts else 0.0


def capital_share(texts: Iterable[str]) -> float | None:
    """The share of messages that start with a capital, among those that start with a letter."""
    starts = [s for s in map(_starts_capital, texts) if s is not None]
    return sum(starts) / len(starts) if starts else None


@dataclass(frozen=True)
class RoomStyle:
    """A chat's measured register: how its people text, never who they are."""

    median_length: float  # characters
    single_share: float  # turns that are one message
    capital_share: float  # messages that start with a capital, of those that start with a letter
    particle_rate: float  # Singlish particles per 100 messages
    laughs: dict[str, float] = field(default_factory=dict)  # share of messages laughing each way
    measured: int = 0  # human messages measured; 0 for the baseline


# The humans in Dom's chats over the 24-hour study (2026-11-27, 348 messages): median 29 characters, 78% of turns one
# message, 34% starting lowercase, 3 particles, "lol" in 10.3% of messages and a trailing skull in 0.3%.
BASELINE = RoomStyle(
    median_length=29, single_share=0.78, capital_share=0.66, particle_rate=100 * 3 / 348,
    laughs={"lol": 0.103, "💀": 0.003},
)


def measure_room(lines: Sequence[Line], sample: int = ROOM_SAMPLE) -> RoomStyle | None:
    """The register of the humans in `lines` (one chat or several, oldest first), from their last `sample` messages
    with text; None when there are fewer than ROOM_MINIMUM. It counts everyone's messages, never one sender's."""
    human_turns = [t for t in turns(lines) if t[0].who == "human"]
    texts: list[str] = []
    sizes: list[int] = []
    for turn in reversed(human_turns):
        said = [line.text for line in turn if line.text.strip()]
        if not said:
            continue
        said = said[-(sample - len(texts)):]
        texts[:0] = said
        sizes.append(len(said))
        if len(texts) >= sample:
            break
    if len(texts) < ROOM_MINIMUM:
        return None
    capitals = capital_share(texts)
    return RoomStyle(
        median_length=median(len(t.strip()) for t in texts),
        single_share=sum(1 for n in sizes if n == 1) / len(sizes),
        capital_share=BASELINE.capital_share if capitals is None else capitals,
        particle_rate=particle_rate(texts),
        laughs=laughter(texts),
        measured=len(texts),
    )


def room_line(style: RoomStyle) -> str:
    """One line for the turn note that describes how the room texts. It describes; it never instructs."""
    size = round(style.median_length / 5) * 5 or 5
    length = "short" if style.median_length < 45 else "medium" if style.median_length < 100 else "long"
    pace = (
        "mostly one at a time" if style.single_share >= 0.65
        else "often a few in a row" if style.single_share >= 0.4 else "usually several in a row"
    )
    casing = (
        "usually capitalised" if style.capital_share >= 0.65
        else "usually lowercase" if style.capital_share <= 0.35 else "capitalised about half the time"
    )
    particles = (
        "Singlish particles rare" if style.particle_rate < 3
        else "some Singlish particles" if style.particle_rate < 15 else "Singlish particles common"
    )
    parts = [f"{length} messages (about {size} characters)", pace, casing, particles]
    laughs = sorted(((share, kind) for kind, share in style.laughs.items() if share >= 0.03), reverse=True)
    if laughs:
        parts.append("laughs with " + " and ".join(kind for _, kind in laughs[:2]))
    return "this room: " + ", ".join(parts) + "."


# --- Room style measures (Stage 2, R1) -------------------------------------------------------------------------
# Each counts the whole group's messages, never one sender's. Pure: the profile that reads them is dom.room_style.

# An emoji as one cluster: a keycap, a flag (two regional indicators), or a pictograph with its selector, skin tone
# and (for a subdivision flag) up to six tag characters and the cancel tag, joined by zero-width joiners ("👨‍👩‍👧" is
# one). A symbol that is text by default ("✓", "★", "♪", "©") counts only with the emoji selector (U+FE0F).
_EMOJI_DEFAULT = (
    "\u231A\u231B\u23E9-\u23EC\u23F0\u23F3\u25FD\u25FE\u2614\u2615\u2648-\u2653\u267F\u2693\u26A1\u26AA\u26AB"
    "\u26BD\u26BE\u26C4\u26C5\u26CE\u26D4\u26EA\u26F2\u26F3\u26F5\u26FA\u26FD\u2705\u270A\u270B\u2728\u274C"
    "\u274E\u2753-\u2755\u2757\u2795-\u2797\u27B0\u27BF\u2B1B\u2B1C\u2B50\u2B55"
    "\U0001F004\U0001F0CF\U0001F18E\U0001F191-\U0001F19A\U0001F201\U0001F21A\U0001F22F\U0001F232-\U0001F236"
    "\U0001F238-\U0001F23A\U0001F250\U0001F251\U0001F300-\U0001F3FA\U0001F400-\U0001FAFF"
)
_TEXT_DEFAULT = "\u00A9\u00AE\u203C-\u3299\U0001F000-\U0001F2FF"
_ONE_EMOJI = (
    f"(?:[{_EMOJI_DEFAULT}]\uFE0F?|[{_TEXT_DEFAULT}]\uFE0F)[\U0001F3FB-\U0001F3FF]?"
    "(?:[\U000E0020-\U000E007E]{1,6}\U000E007F)?"
)
_EMOJI = re.compile(f"[0-9#*]\uFE0F?\u20E3|[\U0001F1E6-\U0001F1FF]{{2}}|{_ONE_EMOJI}(?:\u200D{_ONE_EMOJI})*")
# Chat shorthand by family (owner decision 4: fixed lists, never words learned from a group). Particles have their own
# measure (PARTICLES).
SLANG = {
    "shorthand": ("ngl", "tbh", "idk", "rn", "imo", "fr", "nvm", "btw", "omg", "smh", "ikr", "lmk", "wyd", "hbu", "jk",
                  "brb", "istg", "fyi", "tmr", "tmrw"),
    "spelling": ("u", "ur", "pls", "plz", "thx", "abt", "cuz", "bc", "sth", "smth", "wanna", "gonna", "gotta"),
    "address": ("bro", "bruh", "dude", "sis", "bestie", "fam"),
    "singlish": ("sia", "wah", "walao", "alamak", "shiok", "paiseh", "sian", "bojio", "jialat", "kiasu", "chope"),
}
# Words that are other words when capitalised ("U-turn", "BC", "Sia" the singer, "UR"), so they count in lowercase only.
_LOWERCASE_ONLY = frozenset(("u", "ur", "bc", "rn", "fr", "sia"))
_SLANG = {
    family: re.compile(
        r"(?<![\w'.-])(?:"
        + "|".join(w if w in _LOWERCASE_ONLY else f"(?i:{w})" for w in words)
        + r")(?![\w'-]|\.\w)"
    )
    for family, words in SLANG.items()
}
REACH_WITHIN = timedelta(minutes=10)  # Dom's turn reached someone when a person spoke within this after it
QUICK = timedelta(minutes=1)  # a message this soon after the one before is quick
ENERGY_WINDOW = timedelta(minutes=15)  # "energy now" counts the last 15 minutes against the usual active 15
ENERGY_MIN_BUCKETS = 4  # the usual needs this many active quarter-hours before now
ENERGY_LOW, ENERGY_HIGH = 0.5, 2.0  # at or under half the usual is low, at or over twice is high


def emoji(text: str) -> list[str]:
    """The emoji in `text`, one entry per cluster, in order."""
    return _EMOJI.findall(text)


def emoji_only(text: str) -> bool:
    """Whether a message is nothing but emoji (and spaces)."""
    return bool(emoji(text)) and not _EMOJI.sub("", text).strip()


def emoji_share(texts: Sequence[str]) -> float | None:
    """The share of messages with an emoji."""
    return _share(bool(emoji(t)) for t in texts)


def emoji_only_share(texts: Sequence[str]) -> float | None:
    return _share(emoji_only(t) for t in texts)


def top_emoji(texts: Iterable[str], n: int = 3) -> list[str]:
    """The `n` emoji used most, ties in the order first used."""
    counts = Counter(e for t in texts for e in emoji(t))
    return [e for e, _ in counts.most_common(n)]


def slang(texts: Sequence[str]) -> dict[str, float]:
    """The share of messages using each slang family (SLANG), as whole words."""
    if not texts:
        return {}
    return {family: sum(1 for t in texts if pattern.search(t)) / len(texts) for family, pattern in _SLANG.items()}


def punctuation(texts: Sequence[str]) -> dict[str, float]:
    """The share of messages ending in a full stop (not an ellipsis), asking a question, with "!!", and with "..."."""
    if not texts:
        return {}
    said = [t.strip() for t in texts]
    count = len(said)
    return {
        "full_stop": sum(1 for t in said if t.endswith(".") and not t.endswith("..")) / count,
        "question": sum(1 for t in said if "?" in t) / count,
        "double_bang": sum(1 for t in said if "!!" in t) / count,
        "ellipsis": sum(1 for t in said if "..." in t or "…" in t) / count,
    }


def length_p90(texts: Sequence[str]) -> int | None:
    """The 90th percentile message length in characters (nearest rank)."""
    sizes = sorted(len(t.strip()) for t in texts)
    return sizes[max(0, -(-9 * len(sizes) // 10) - 1)] if sizes else None


def media_shares(lines: Sequence[Line]) -> dict[str, float]:
    """The share of the people's messages that are a sticker or a GIF, of all their messages (media included)."""
    people = [line for line in lines if line.who == "human"]
    if not people:
        return {}
    return {
        "sticker": sum(1 for line in people if line.media == "sticker") / len(people),
        "gif": sum(1 for line in people if line.media == "animation") / len(people),
    }


def pace(lines: Sequence[Line]) -> dict[str, float | None]:
    """How fast the people talk: their messages per active clock hour, the median gap inside one person's burst
    (seconds), and the share of messages within QUICK of the message before them in the chat."""
    people = [line for line in lines if line.who == "human"]
    hours = {line.at.replace(minute=0, second=0, microsecond=0) for line in people}
    gaps = [
        (b.at - a.at).total_seconds()
        for turn in turns(lines) if turn[0].who == "human" for a, b in zip(turn, turn[1:])
    ]
    quick: list[bool] = []
    previous: dict[str, Line] = {}
    for line in lines:
        before = previous.get(line.chat)
        previous[line.chat] = line
        if line.who == "human" and before is not None:
            quick.append(line.at - before.at <= QUICK)
    return {
        "per_active_hour": len(people) / len(hours) if hours else None,
        "burst_gap": _median(gaps),
        "quick_share": _share(quick),
    }


def usual_quarter(lines: Sequence[Line], until: datetime) -> float | None:
    """How many messages the people usually send in an active 15 minutes up to `until`: the median, over their
    messages, of the messages within 7.5 minutes either side of each, so a burst counts whole whichever quarter-hour
    mark it crosses. None with fewer than ENERGY_MIN_BUCKETS active quarter-hours of history."""
    times = [line.at for line in lines if line.who == "human" and line.at <= until]
    if len({int(at.timestamp() // ENERGY_WINDOW.total_seconds()) for at in times}) < ENERGY_MIN_BUCKETS:
        return None
    half = ENERGY_WINDOW / 2
    counts, low, high = [], 0, 0
    for at in times:
        while times[low] < at - half:
            low += 1
        while high < len(times) and times[high] <= at + half:
            high += 1
        counts.append(high - low)
    return median(counts)


def energy_ratio(lines: Sequence[Line], now: datetime) -> float | None:
    """The people's messages in the last ENERGY_WINDOW against their usual active 15 minutes before it."""
    start = now - ENERGY_WINDOW
    usual = usual_quarter(lines, start)
    if usual is None:
        return None
    return sum(1 for line in lines if line.who == "human" and start < line.at <= now) / usual


def energy_label(ratio: float | None) -> Literal["low", "normal", "high"] | None:
    if ratio is None:
        return None
    return "low" if ratio <= ENERGY_LOW else "high" if ratio >= ENERGY_HIGH else "normal"


@dataclass(frozen=True)
class Share:
    """Dom's share of a stretch of a chat: his messages, everyone's (other bots left out), and the people who spoke."""

    dom: int
    total: int
    people: int

    @property
    def fraction(self) -> float:
        return self.dom / self.total if self.total else 0.0

    @property
    def fair(self) -> float:
        """A fair share: one over everyone who could speak, Dom included."""
        return 1 / (self.people + 1)

    def over(self, factor: float) -> bool:
        """Whether Dom's share is more than `factor` times a fair one."""
        return self.fraction > factor * self.fair


def dom_share(lines: Sequence[Line], *, since: datetime | None = None, last: int | None = None) -> Share:
    """Dom's share of the messages since `since`, or of the last `last` (oldest first, one chat)."""
    said = [line for line in lines if line.who != "bot" and (since is None or line.at >= since)]
    if last is not None:
        said = said[-last:] if last else []
    return Share(
        dom=sum(1 for line in said if line.who == "dom"),
        total=len(said),
        people=len({line.sender for line in said if line.who == "human"}),
    )


def dom_reach(lines: Sequence[Line]) -> float | None:
    """The share of Dom's turns (a reply's bubbles together) that someone answered: a person spoke in the chat within
    REACH_WITHIN of the turn. A turn less than REACH_WITHIN before the chat's last message can't be judged yet."""
    reached: list[bool] = []
    grouped = turns(lines)
    last = {line.chat: line.at for line in lines}
    for i, turn in enumerate(grouped):
        if turn[0].who != "dom":
            continue
        end = turn[-1].at
        if last[turn[0].chat] - end < REACH_WITHIN and not any(
            t[0].chat == turn[0].chat and t[0].who == "human" for t in grouped[i + 1:]
        ):
            continue
        after = next((t[0] for t in grouped[i + 1:] if t[0].chat == turn[0].chat and t[0].who == "human"), None)
        reached.append(after is not None and after.at - end <= REACH_WITHIN)
    return _share(reached)


# --- The reply gates (D24 b, D26 a) -------------------------------------------------------------------------------

LENGTH_FACTOR = 2.0  # D24 (b): put back over twice max(the room's median, the messages answered)
BUBBLE_LIMIT = 2  # D24 (b): at most two bubbles, unless the messages answered asked two things or more
LONG_QUESTION = 40  # a question this long or longer may get a long answer
SHORT_REPLY = 80  # a reply under this is never put back for length: a second pass only costs it its words
_QUESTION = re.compile(r"\?+")
# A request for detail, question mark or not: "tell me everything", "explain how it works", "walk me through it". Only
# the imperative forms: "explain" or "describe" opening a sentence or after "pls"/"can you", never "i can't explain it"
# or "hard to describe", and nothing that reads as chatter ("go over the bridge", "the whole thing", "tell me about it").
# Asking for a plan or a list is asking for detail too ("gimme an itinerary", "plan our saturday", "list the options"),
# but only as a request: never "gimme a sec", "i plan to sleep", "did you get the plan" or "he can recommend".
_LEAD_IN = r"(?:^|(?<=[.!?,;:\n])\s*|\b(?:pls|plz|please|can|could|would|will)\s+(?:you\s+)?)"
# For those, "can", "could", "would" and "will" only lead a request when it is "you" they ask.
_ASK_LEAD = (r"(?:^|(?<=[.!?,;:\n])\s*|\b(?:pls|plz|please)\s+|\b(?:can|could|would|will)\s+(?:you|u)\s+"
             r"(?:(?:pls|plz|please|also)\s+)?)")
_THING = (r"(?:itinerar(?:y|ies)|plan|list|options|ideas|recommendations|recs|suggestions|steps|guide|recipe|schedule|"
          r"breakdown|rundown|summary|details|deets|tips|directions)")
_WORDS_BEFORE = r"(?:[\w'-]+\s+){0,4}?"  # "a full 3 day" itinerary
_DETAIL = re.compile(
    rf"{_LEAD_IN}(?:explain|describe|elaborate)\b"
    rf"|{_ASK_LEAD}(?:recommend|suggest)\b"
    rf"|{_ASK_LEAD}plan\s+(?:a|an|our|my|the|out|us|me|this|for)\b(?![^.!?\n]*\b(?:is|was|sounds|seems)\b)"
    rf"|{_ASK_LEAD}list\s+(?:out|all|down|the|some|a\s+few|\d+)\b"
    rf"|\bgimme\b(?!\s+(?:a\s+)?(?:sec|secs|second|min|mins|minute|moment|bit)\b)\s+{_WORDS_BEFORE}{_THING}\b"
    rf"|{_ASK_LEAD}(?:give|send|get|share)\s+(?:me|us)\s+{_WORDS_BEFORE}{_THING}\b"
    rf"|{_ASK_LEAD}(?:give|make|draft|write|share|(?:(?:i|we)\s+)?(?:need|want))\s+(?:(?:me|us)\s+)?(?:a|an|some|any)\s+{_WORDS_BEFORE}{_THING}\b"
    r"|\bitinerar(?:y|ies)\b(?=\s*(?:\?|$|for\b|pls\b|plz\b|please\b))"
    r"|\btell\s+(?:me|us)\s+(?:everything|more|all\s+about|the\s+(?:whole|full)\s+story)\b"
    r"|\b(?:walk|take|talk|run)\s+(?:me|us)\s+through\b|\bbreak\s+(?:it|this|that)\s+down\b|\bin\s+(?:detail|depth)\b"
    r"|\bgive\s+(?:me|us)\s+(?:a|the)\s+(?:rundown|summary|breakdown|overview)\b"
    r"|\bhow\s+does\s+\S+(?:\s+\S+){0,2}\s+work\b(?!\s+\w)",
    re.IGNORECASE | re.MULTILINE,
)


def asks(text: str) -> int:
    """How many questions the messages answered ask, by their question marks."""
    return len(_QUESTION.findall(text))


# A question, marked or not: "what is this", "where's that", "what bird is this". Unmarked, it takes a question word or
# verb with its subject: "what a day", "how nice", "is ok" and "do it" ask nothing.
_ASKING = re.compile(
    r"\?|(?:^|(?<=[.!,\n])\s*)(?:"
    r"(?:what|who|where|which|why|how)(?:'?s\s+(?:this|that|it|the|in)\b"
    r"|\b[^.!,\n]{0,30}?\b(?:is|are|was|were|do|does|did|can)\s+(?:this|that|these|those|it|he|she|they|you|u|i|we|the)\b)"
    r"|(?:what|which)\s+(?:kind|type|sort|breed|species)\b"
    r"|(?:is|are|does)\s+(?:this|that|it|these|those|he|she|they)\b"
    r"|(?:is|are|can|do)\s+(?:you|u)\b"
    r")",
    re.IGNORECASE | re.MULTILINE,
)


def is_question(text: str) -> bool:
    return bool(_ASKING.search(text.strip().replace("\u2019", "'")))


def asks_for_detail(text: str) -> bool:
    """Whether the messages answered ask for a long answer: a real question of LONG_QUESTION characters or more, or a
    request for detail ("tell me everything", "explain how X works"), with a question mark or not."""
    text = text.strip()
    return bool(asks(text) and len(text) >= LONG_QUESTION or _DETAIL.search(text))


def bubble_limit(answered: str, most: int) -> int:
    """The bubbles a reply to `answered` may have: two, or `most` when it asked two things or more."""
    return most if asks(answered) >= 2 else BUBBLE_LIMIT


def reply_text(texts: Iterable[str]) -> str:
    return "\n".join(t.strip() for t in texts if t.strip())


def too_long(texts: Sequence[str], answered: str, style: RoomStyle, factor: float = LENGTH_FACTOR) -> bool:
    """Whether a reply (its bubbles' texts) runs over `factor` times the longer of the room's median message and the
    messages it answers (every unread one, joined). A request for detail is exempt, as it may need a real answer, and
    so is a reply under SHORT_REPLY characters."""
    answered = answered.strip()
    if asks_for_detail(answered) or len(reply_text(texts)) < SHORT_REPLY:
        return False
    return len(reply_text(texts)) > factor * max(style.median_length, len(answered))


def length_request(texts: Sequence[str], answered: str, style: RoomStyle) -> str:
    """What the model is told when a reply runs long: the measured sizes, in words."""
    words = len(reply_text(texts).split())
    answered = answered.strip()
    if answered and len(answered) >= style.median_length:
        size = f"what you're answering is about {max(1, len(answered.split()))} words"
    else:
        size = f"messages here run about {max(1, round(style.median_length / 5))} words"
    return (
        f"{size}; yours is {words}. Say it in about that, one message, unless they asked for the detail. "
        'Keep any "maybe" or "looks like", and your closing question if you asked one.'
    )


REPEAT_REQUEST = "this reuses a bit you've used a lot lately; say it a new way."
RECENT_BUBBLES = 100  # Dom's last bubbles across chats that a repeat is looked for in
REPEAT_TIMES = 2  # a phrase already used this many times or more is a repeat
BIT_WORDS = 2  # a phrase is a bit only with this many words or more that are not stop words
_WORD = re.compile(r"[a-z0-9]+(?:'[a-z]+)?")
# Words that never make a phrase a bit by themselves: "i don't know", "it is what", "and then i".
STOP_WORDS = frozenset("""
a an the and or but so if then than that this these those there here it its it's is are was were be been being am
i i'm i'll i've i'd me my mine you you're your yours u ur we we're our us he she him her his they them their what
which who whom whose when where why how do does did doing done don't doesn't didn't not no yes yeah ya to of in on
at by for with from up down out over about into just also too very really still even only all any some more most
can can't could would should will won't shall may might must have has had having get got go going gonna wanna like
oh ok okay lol haha one way thing things now well as s t know think mean say said see want need let tell feel sure
right good
""".split())


def _words(text: str) -> list[str]:
    return _WORD.findall(text.lower().replace("’", "'"))


def _content(words: Iterable[str]) -> str:
    """The words that are not stop words, in order, with a space on each side so a match is whole words."""
    return " " + " ".join(w for w in words if w not in STOP_WORDS) + " "


def content_words(text: str) -> str:
    """A text's words that are not stop words, spaced so that `in` matches whole words."""
    return _content(_words(text))


def phrases(text: str, low: int = 3, high: int = 5) -> set[str]:
    """The 3- to 5-word phrases in a text with at least BIT_WORDS words that are not stop words ("a lot of" and
    "i don't know what" never are)."""
    words = _words(text)
    found = set()
    for n in range(low, high + 1):
        for i in range(len(words) - n + 1):
            gram = words[i:i + n]
            if sum(w not in STOP_WORDS for w in gram) >= BIT_WORDS:
                found.add(" ".join(gram))
    return found


def repeated_bits(text: str, recent: Sequence[str], times: int = REPEAT_TIMES, *, topic: str = "") -> list[str]:
    """The phrases of `text` (see `phrases`) that `times` or more of Dom's `recent` bubbles already use. A phrase whose
    words (stop words aside) the messages answered, `topic`, also hold is the subject of the chat, never a bit: "at
    the hawker centre" when they asked about the hawker centre. The caller never shows them to the model: naming a
    bit primes it."""
    mine = phrases(text)
    if topic and mine:
        said = _content(_words(topic))
        mine = {p for p in mine if _content(p.split()) not in said}
    if not mine:
        return []
    counts = Counter(p for bubble in recent for p in phrases(bubble) & mine)
    return sorted(p for p, n in counts.items() if n >= times)


SAID_AGAIN = 0.6  # this share of a voice note's words already in the text, and it only says the text again


def says_again(spoken: str, written: str) -> bool:
    """Whether a voice note would only say what the text already says: most of its words, the small ones aside."""
    said = set(_words(spoken))
    said = said - STOP_WORDS or said
    return len(said & set(_words(written))) >= SAID_AGAIN * len(said)


@dataclass
class TurnStyle:
    """What run_turn checks a reply's style against: the room, Dom's recent bubbles and the messages answered (every
    unread human message the turn answers, joined)."""

    room: RoomStyle
    recent: tuple[str, ...]
    answered: str
    factor: float = LENGTH_FACTOR
    check_length: bool = True  # False in the owner DM while task mode is on
    # Asked about a worn bit before it is put back: True lets it through, as a joke this chat shares (dom.companion).
    shared: Callable[[list[str]], Awaitable[bool]] | None = None


# --- The tell scorer (dom eval tone) -----------------------------------------------------------------------------

_NOT_X_Y = re.compile(
    r"\bnot\s+(?:just\s+|only\s+|really\s+)?[^.,;:!?\n]{1,50}?[,;:]\s*(?:it's|its|it\s+is|that's|thats|but|just|more)\b",
    re.IGNORECASE,
)
SHORT = 20  # "a message of 20 characters or less"


def _share(flags: Iterable[bool]) -> float | None:
    flags = list(flags)
    return sum(flags) / len(flags) if flags else None


def _correlation(xs: Sequence[float], ys: Sequence[float]) -> float | None:
    if len(xs) < 3:
        return None
    try:
        return correlation(xs, ys)
    except StatisticsError:  # one side never varies
        return None


def _median(values: Sequence[float]) -> float | None:
    return median(values) if values else None


# Everyday local things, as W7's Singapore pack names them (its "Everyday" section; a test checks every entry is in
# dom/packs/SG.md). Slang and particles are counted by their own rows, and words that are as plain in any English
# ("Christmas", "weather", "grab", "orchard") are left out, so the rate measures a reference that is local.
LOCAL_TERMS = (
    "kopitiam", "hawker", "kopi", "kosong", "peng", "chicken rice", "laksa", "char kway teow", "nasi lemak",
    "bak chor mee", "prata", "kaya toast", "mrt", "lrt", "gojek", "simplygo", "erp", "coe", "hdb", "void deck",
    "bto", "gst", "cpf", "paynow", "psle", "ite", "nsf", "nsman", "ippt", "national service", "chinese new year",
    "hari raya", "vesak", "deepavali", "national day", "sgt", "marina bay", "sentosa", "east coast park",
    "changi", "jurong", "tampines", "bugis",
)
_LOCAL_TERM = re.compile(
    r"\b(?:" + "|".join(r"\s+".join(map(re.escape, term.split())) for term in LOCAL_TERMS) + r")\b", re.IGNORECASE,
)


def local_reference(text: str) -> bool:
    """Whether `text` names an everyday local thing (LOCAL_TERMS)."""
    return _LOCAL_TERM.search(text) is not None


def _side(texts: list[str], sizes: list[int]) -> dict[str, float | None]:
    capitals = capital_share(texts)
    return {
        "messages": len(texts),
        "median_length": _median([len(t.strip()) for t in texts]),
        "dash_rate": _share(any(d in t for d in DASHES) for t in texts),
        "messages_per_turn": sum(sizes) / len(sizes) if sizes else None,
        "single_share": _share(n == 1 for n in sizes),
        "lowercase_start": None if capitals is None else 1 - capitals,
        "trailing_skull": _share(t.rstrip().endswith("\U0001F480") for t in texts),
        "not_x_y": _share(bool(_NOT_X_Y.search(t)) for t in texts),
        "particles_per_100": particle_rate(texts) if texts else None,
        **{f"laugh_{kind}": share for kind, share in laughter(texts).items()},
        "p90_length": length_p90(texts),
        **punctuation(texts),
        "emoji_share": emoji_share(texts),
        "emoji_only": emoji_only_share(texts),
        **{f"slang_{family}": share for family, share in slang(texts).items()},
    }


def tells(lines: Sequence[Line], now: datetime | None = None) -> dict[str, float | None]:
    """The tell scores of Dom against the room in `lines` (oldest first, any number of chats). Rates are shares
    (0 to 1); lengths are characters; `*_delta` is Dom minus the room. Only numbers: no text leaves this function.
    A bare media message (a sticker with no caption) counts only in the media, share, reach and pace rows; with `now`
    the energy and the last hour's share are measured too."""
    everything = lines
    lines = [line for line in lines if line.text.strip() or not line.media]
    grouped = turns(lines)
    dom_turns = [t for t in grouped if t[0].who == "dom"]
    human_turns = [t for t in grouped if t[0].who == "human"]
    dom_texts = [line.text for t in dom_turns for line in t if line.text.strip()]
    human_texts = [line.text for t in human_turns for line in t if line.text.strip()]
    dom = _side(dom_texts, [len(t) for t in dom_turns])
    room = _side(human_texts, [len(t) for t in human_turns])

    # Each Dom reply that directly follows a human message in its chat, with the message it answered; and every Dom
    # bubble with the human turn its reply follows (the topic the repeat gate leaves alone).
    previous: dict[str, list[Line]] = {}
    answered, replies = [], []
    bubbles: list[tuple[Line, str]] = []
    for turn in grouped:
        before = previous.get(turn[0].chat)
        follows_human = before is not None and before[0].who == "human"
        if turn[0].who == "dom":
            topic = reply_text(line.text for line in before) if follows_human else ""
            bubbles += [(line, topic) for line in turn if line.text.strip()]
            asked = before[-1].text.strip() if follows_human else ""
            said = reply_text(line.text for line in turn)
            if asked and said:
                answered.append(len(asked))
                replies.append(len(said))
        previous[turn[0].chat] = turn
    ratios = [r / a for a, r in zip(answered, replies)]
    short = [r for a, r in zip(answered, replies) if a <= SHORT]

    # Recycled phrases: a bubble reusing a phrase from two or more of Dom's previous 100 bubbles, as the gate sees it,
    # and the most any one phrase came up on a single day.
    recycled = []
    per_day: dict[object, Counter[str]] = defaultdict(Counter)
    for i, (line, topic) in enumerate(bubbles):
        earlier = [b.text for b, _ in bubbles[max(0, i - RECENT_BUBBLES):i]]
        recycled.append(bool(repeated_bits(line.text, earlier, topic=topic)))
        per_day[line.at.date()].update(phrases(line.text))
    top_daily = max((c.most_common(1)[0][1] for c in per_day.values() if c), default=None)
    hour = dom_share(everything, since=now - timedelta(hours=1)) if now is not None else Share(0, 0, 0)

    def delta(key: str) -> float | None:
        a, b = dom.get(key), room.get(key)
        return None if a is None or b is None else a - b

    return {
        **{f"dom_{k}": v for k, v in dom.items()},
        **{f"room_{k}": v for k, v in room.items()},
        "replies_measured": len(replies),
        "median_reply_ratio": _median(ratios),
        "length_correlation": _correlation(answered, replies),
        "median_reply_to_short": _median(short),
        "lowercase_start_delta": delta("lowercase_start"),
        "particles_delta": delta("particles_per_100"),
        "recycled_rate": _share(recycled),
        "local_reference_rate": _share(local_reference(reply_text(line.text for line in t)) for t in dom_turns),
        "top_phrase_per_day": top_daily,
        **{f"room_{kind}_share": value for kind, value in media_shares(everything).items()},
        **{f"room_messages_{key}" if key == "per_active_hour" else f"room_{key}": value
           for key, value in pace(everything).items()},
        "room_energy_ratio": energy_ratio(everything, now) if now is not None else None,
        "dom_share_last_50": dom_share(everything, last=50).fraction if everything else None,
        "dom_share_hour": hour.fraction if hour.total else None,
        "fair_share_hour": hour.fair if hour.total else None,
        "dom_reach": dom_reach(everything),
    }
