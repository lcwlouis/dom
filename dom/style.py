"""How Dom's replies read against the room: pure functions, no I/O.

`scrub_dashes` rewrites the em and en dashes the room never uses (P1). `RoomStyle` measures how a chat really texts,
and `room_line` says so in the turn note. `too_long` and `repeated_bits` are the reply gates run_turn puts a reply
back on (D24 b, D26 a), and `tells` is the scorer `dom eval tone` prints."""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from statistics import median
from typing import Literal

# Dashes the room never typed: en, em and the horizontal bar.
DASHES = "–—―"
_DASH = f"[{DASHES}]"
# What a dash rewrite never touches: code spans and blocks, and links.
_PROTECTED = re.compile(r"```.*?```|`[^`\n]*`|https?://\S+", re.DOTALL)
_RANGE = re.compile(rf"(?<=\d)\s*{_DASH}\s*(?=\d)")
_COMPOUND = re.compile(r"(?<=[^\W\d_])\u2013(?=[^\W\d_])")  # an unspaced en dash in a word pair: "Jan-Mar"
_ASIDE = re.compile(rf"(?<=\w)\s*{_DASH}\s*([^{DASHES}.!?\n]{{1,80}}?)\s*{_DASH}\s*(?=\w)")
_LINE_START = re.compile(rf"^([ \t]*){_DASH}[ \t]*", re.MULTILINE)
_TRAILING = re.compile(rf"[ \t]*{_DASH}+[ \t]*$", re.MULTILINE)
_CLAUSE = re.compile(rf"[ \t]*{_DASH}+[ \t]*(?=(\S+))")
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
    text = _RANGE.sub("-", text)
    text = _COMPOUND.sub("-", text)
    text = _ASIDE.sub(_aside, text)
    text = _LINE_START.sub(r"\1- ", text)
    text = _TRAILING.sub("...", text)
    return _CLAUSE.sub(_clause_break, text)


def scrub_dashes(text: str) -> str:
    """`text` with every em and en dash rewritten the way the room would type it: a hyphen between digits or inside
    a word pair, commas around a paired aside, a full stop or a comma between clauses (by the next word's case), "- "
    at the start of a line and "..." at its end. Code spans, code blocks and links are left exactly as they are."""
    if not any(dash in text for dash in DASHES):
        return text
    kept: list[str] = []

    def hold(match: re.Match[str]) -> str:
        kept.append(match.group(0))
        return f"\ue000{len(kept) - 1}\ue001"

    text = _scrub_plain(_PROTECTED.sub(hold, text))
    return re.sub(r"\ue000(\d+)\ue001", lambda m: kept[int(m.group(1))], text)


# --- How a room texts -------------------------------------------------------------------------------------------

# Singlish particles, as the Singapore pack glosses them (plan Appendix A). Counted as whole words.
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


def room_style(chat: Sequence[Line], everywhere: Sequence[Line]) -> RoomStyle:
    """The chat's register, else that of all chats, else the measured baseline."""
    return measure_room(chat) or measure_room(everywhere) or BASELINE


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


# --- The reply gates (D24 b, D26 a) -------------------------------------------------------------------------------

LENGTH_FACTOR = 2.0  # D24 (b): put back over twice max(the room's median, the message answered)
BUBBLE_LIMIT = 2  # D24 (b): at most two bubbles, unless the message answered asked two things or more
LONG_QUESTION = 40  # a question this long or longer may get a long answer
_QUESTION = re.compile(r"\?+")


def asks(text: str) -> int:
    """How many questions a message asks, by its question marks."""
    return len(_QUESTION.findall(text))


def bubble_limit(answered: str, most: int) -> int:
    """The bubbles a reply to `answered` may have: two, or `most` when it asked two things or more."""
    return most if asks(answered) >= 2 else BUBBLE_LIMIT


def reply_text(texts: Iterable[str]) -> str:
    return "\n".join(t.strip() for t in texts if t.strip())


def too_long(texts: Sequence[str], answered: str, style: RoomStyle, factor: float = LENGTH_FACTOR) -> bool:
    """Whether a reply (its bubbles' texts) runs over `factor` times the longer of the room's median message and the
    message it answers. A question of LONG_QUESTION characters or more is exempt: it may need a real answer."""
    answered = answered.strip()
    if asks(answered) and len(answered) >= LONG_QUESTION:
        return False
    return len(reply_text(texts)) > factor * max(style.median_length, len(answered))


def length_request(texts: Sequence[str], answered: str, style: RoomStyle) -> str:
    """What the model is told when a reply runs long: the measured sizes, in words."""
    words = len(reply_text(texts).split())
    answered = answered.strip()
    if answered and len(answered) >= style.median_length:
        size = f"the message you're answering is about {max(1, len(answered.split()))} words"
    else:
        size = f"messages here run about {max(1, round(style.median_length / 5))} words"
    return f"{size}; yours is {words}. Say it in about that, one message."


REPEAT_REQUEST = "this reuses a bit you've used a lot lately; say it a new way."
RECENT_BUBBLES = 100  # Dom's last bubbles across chats that a repeat is looked for in
REPEAT_TIMES = 2  # a phrase already used this many times or more is a repeat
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


def phrases(text: str, low: int = 3, high: int = 5) -> set[str]:
    """The 3- to 5-word phrases in a text that are not made only of stop words."""
    words = _words(text)
    found = set()
    for n in range(low, high + 1):
        for i in range(len(words) - n + 1):
            gram = words[i:i + n]
            if not all(w in STOP_WORDS for w in gram):
                found.add(" ".join(gram))
    return found


def repeated_bits(text: str, recent: Sequence[str], times: int = REPEAT_TIMES) -> list[str]:
    """The phrases of `text` (3 to 5 words, not only stop words) that `times` or more of Dom's `recent` bubbles
    already use. The caller never shows them to the model: naming a bit primes it."""
    mine = phrases(text)
    if not mine:
        return []
    counts = Counter(p for bubble in recent for p in phrases(bubble) & mine)
    return sorted(p for p, n in counts.items() if n >= times)


@dataclass(frozen=True)
class TurnStyle:
    """What run_turn checks a reply's style against: the room, Dom's recent bubbles and the message answered."""

    room: RoomStyle
    recent: tuple[str, ...]
    answered: str
    factor: float = LENGTH_FACTOR
    check_length: bool = True  # False in the owner DM while task mode is on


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
    mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
    sx = sum((x - mx) ** 2 for x in xs) ** 0.5
    sy = sum((y - my) ** 2 for y in ys) ** 0.5
    if not sx or not sy:
        return None
    return sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / (sx * sy)


def _median(values: Sequence[float]) -> float | None:
    return median(values) if values else None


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
    }


def tells(lines: Sequence[Line]) -> dict[str, float | None]:
    """The tell scores of Dom against the room in `lines` (oldest first, any number of chats). Rates are shares
    (0 to 1); lengths are characters; `*_delta` is Dom minus the room. Only numbers: no text leaves this function."""
    grouped = turns(lines)
    dom_turns = [t for t in grouped if t[0].who == "dom"]
    human_turns = [t for t in grouped if t[0].who == "human"]
    dom_texts = [line.text for t in dom_turns for line in t if line.text.strip()]
    human_texts = [line.text for t in human_turns for line in t if line.text.strip()]
    dom = _side(dom_texts, [len(t) for t in dom_turns])
    room = _side(human_texts, [len(t) for t in human_turns])

    # Each Dom reply that directly follows a human message in its chat, with the message it answered.
    previous: dict[str, list[Line]] = {}
    answered, replies = [], []
    for turn in grouped:
        before = previous.get(turn[0].chat)
        if turn[0].who == "dom" and before is not None and before[0].who == "human":
            asked = before[-1].text.strip()
            said = reply_text(line.text for line in turn)
            if asked and said:
                answered.append(len(asked))
                replies.append(len(said))
        previous[turn[0].chat] = turn
    ratios = [r / a for a, r in zip(answered, replies)]
    short = [r for a, r in zip(answered, replies) if a <= SHORT]

    # Recycled phrases: a bubble reusing a phrase from two or more of Dom's previous 100 bubbles, as the gate sees it,
    # and the most any one phrase came up on a single day.
    bubbles = [line for t in dom_turns for line in t if line.text.strip()]
    recycled = []
    per_day: dict[object, Counter[str]] = defaultdict(Counter)
    for i, line in enumerate(bubbles):
        recycled.append(bool(repeated_bits(line.text, [b.text for b in bubbles[max(0, i - RECENT_BUBBLES):i]])))
        per_day[line.at.date()].update(phrases(line.text))
    top_daily = max((c.most_common(1)[0][1] for c in per_day.values() if c), default=None)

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
        "top_phrase_per_day": top_daily,
    }
