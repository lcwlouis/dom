"""Arrival and cutoff questions ("will I make it?"): code does the arithmetic.

`explain` answers only a message it can account for completely: every clause is one of the forms below, with one
cutoff and one way to get the arrival time. The model is then not asked, so the result can't be reversed and no tool can
run. Anything else (another language, a repeating timetable, a second request, a time of day that could be either half
of the day) returns None and takes the usual path. `compares_times` is the much wider test that only keeps such a
question from being answered with thinking off (dom.effort).
"""

from __future__ import annotations

import re
from dataclasses import dataclass

_CLOCK = r"\d{1,2}(?::\d\d(?: ?[ap]m)?| ?[ap]m)"  # a bare number is never a time
_NUMBERS = {
    word: value for value, word in enumerate(
        "one two three four five six seven eight nine ten eleven twelve".split(), start=1,
    )
} | {"fifteen": 15, "twenty": 20, "thirty": 30}
_COUNT = rf"(?:\d{{1,3}}|{'|'.join(_NUMBERS)})"
_MINUTES = r"(?:min|mins|minute|minutes)"
_NOUN = r"[a-z]+(?:-[a-z]+)?(?: [a-z]+(?:-[a-z]+)?)?"
# Words that would tie a time to another day or a repeating or remote deadline, which a clock comparison can't settle.
_OTHER_DAY = re.compile(
    r"\b(?:today|tonight|tomorrow|yesterday|next|last|every|each|online|mon|tue|wed|thu|fri|sat|sun|"
    r"(?:mon|tues|wednes|thurs|fri|satur|sun)day)\b"
)

_NOW = re.compile(rf"(?:it's|it is) (?P<at>{_CLOCK})(?: now)?")
_WALK = re.compile(
    rf"(?:it's )?(?:a )?(?P<n>{_COUNT})[- ]{_MINUTES}[- ](?P<leg>walk|ride|drive)(?: to (?:the )?(?P<to>{_NOUN}))?"
)
_LEG = re.compile(rf"(?:the )?(?P<leg>walk|ride|drive|lift|elevator) (?:takes|is) (?P<n>{_COUNT})(?P<unit> ?{_MINUTES})?")
_CUTOFF = re.compile(rf"(?:the |my )?(?P<noun>{_NOUN}) (?P<verb>leaves|departs|closes) at (?P<at>{_CLOCK})")
_LEAD = re.compile(
    rf"(?:the )?(?P<noun>check-in|gate|boarding|bag drop) closes (?P<n>{_COUNT}) {_MINUTES} "
    r"(?:before|earlier)(?: (?:that|then|departure|it))?"
)
_ARRIVE = re.compile(
    rf"(?:if )?i(?:'ll| will)? (?:reach|get to|arrive at|arrive)(?: (?:the )?(?P<place>{_NOUN}?))??(?: at)? (?P<at>{_CLOCK})"
)
# The questions the comparison answers, whichever way they lean. Anything that asks for more matches none of these.
_STATE = r"(?:already |going to be |gonna be )?(?:too )?(?:late|safe|ok|okay|good|fine|in time)"
_ASK = re.compile(
    r"(?:so )?(?:(?:tell me|say|my friend says) )?(?:"
    r"(?:can|will|would) i (?:still )?(?:make it|catch it)(?: at (?:a )?normal pace)?|"
    r"i can (?:still )?make it(?: at (?:a )?normal pace)?|"
    rf"(?:i'm|i am|am i) {_STATE}|"
    r"(?:i've|i have|have i) missed it(?: already)?)"
    r"(?: (?:right|yeah))?"
)
_TAG = re.compile(r"(?:is (?:that|this) )?(?:right|true|correct|yeah)")

_MOST_MINUTES = 180  # a wider gap may cross midnight or mix up morning and evening


@dataclass(frozen=True)
class _Time:
    minutes: int  # of the day
    marked: bool  # written with am or pm


@dataclass(frozen=True)
class TimeCheck:
    """One settled comparison. Every time is as the message gave it, on one local clock (no zone is assumed)."""

    what: str  # the cutoff's noun: "check-in", "train"
    verb: str  # "leaves", "departs" or "closes"
    cutoff: int  # minutes of the day
    arrival: int
    margin: int  # cutoff minus arrival: positive is time to spare, negative is late
    twelve_hour: bool
    departure: int | None = None  # the departure the cutoff was counted back from
    lead: int = 0
    now: int | None = None  # the start the travel was added to
    travel: tuple[tuple[str, int], ...] = ()

    def text(self) -> str:
        clock = lambda minutes: _clock(minutes, self.twelve_hour)
        verdict = (
            f"You'd be {self.margin} min early." if self.margin > 0
            else f"You'd be {-self.margin} min late." if self.margin < 0
            else "You'd arrive exactly at the cutoff, with no time to spare."
        )
        cutoff = f"{self.what.capitalize()} {self.verb} at {clock(self.cutoff)}"
        if self.departure is not None:
            cutoff += f" ({self.lead} min before the {clock(self.departure)} departure)"
        if self.travel:
            legs = " + ".join(f"{minutes} min {leg}" for leg, minutes in self.travel)
            there = f"{clock(self.now)} + {legs} gets you there at {clock(self.arrival)}"
        else:
            there = f"you'd get there at {clock(self.arrival)}"
        margin = f"{self.margin:+d}" if self.margin else "0"
        text = f"{verdict}\n{cutoff}; {there}. Margin {margin} min, going by your times in the same time zone."
        if self.departure is None and self.verb != "closes" and self.margin >= 0:
            text += " That's measured to departure; doors or boarding may close sooner."
        return text


def _clock(minutes: int, twelve_hour: bool) -> str:
    hour, minute = divmod(minutes % (24 * 60), 60)
    if not twelve_hour:
        return f"{hour}:{minute:02d}"
    return f"{hour % 12 or 12}:{minute:02d} {'am' if hour < 12 else 'pm'}"


def _time(text: str) -> _Time | None:
    found = re.fullmatch(r"(\d{1,2})(?::(\d\d))? ?([ap]m)?", text)
    hour, minute, half = int(found[1]), int(found[2] or 0), found[3]
    if minute > 59 or (not 1 <= hour <= 12 if half else hour > 23):
        return None
    if half:
        hour = hour % 12 + (12 if half == "pm" else 0)
    return _Time(hour * 60 + minute, half is not None)


def _count(text: str) -> int:
    return _NUMBERS.get(text) or int(text)


def _normal(text: str) -> str:
    text = text.lower().replace("\u2019", "'").replace("\uff1f", "?")
    # "a.m." loses its dots, keeping the last one when it also ends a sentence.
    text = re.sub(r"\b([ap])\.m\.(?=\s+(?:it's|the|my|if|i\b)|\s*$)", r"\1m.", text)
    return re.sub(r"\b([ap])\.m\.", r"\1m", text)


def explain(message: str) -> TimeCheck | None:
    """The comparison a message asks for, or None unless every clause of it is understood."""
    text = _normal(message).strip()
    if not text.endswith("?") or len(text) > 300 or _OTHER_DAY.search(text):
        return None
    clauses = [
        clause.strip()
        for clause in re.split(r"[.?!;](?=\s|$)|,| and (?=(?:the )?(?:check-in|gate|boarding|bag drop) )", text)
        if clause.strip()
    ]
    now = cutoff = lead = arrive = None
    legs: list[tuple[str, int]] = []
    places: list[str] = []
    asked, units = False, False
    for clause in clauses:
        if found := _NOW.fullmatch(clause):
            if now is not None:
                return None
            now = _time(found["at"])
            if now is None:
                return None
        elif found := _WALK.fullmatch(clause):
            legs.append((found["leg"], _count(found["n"])))
            units = True
            if found["to"]:
                places.append(found["to"])
        elif found := _LEG.fullmatch(clause):
            legs.append((found["leg"], _count(found["n"])))
            units = units or found["unit"] is not None
        elif found := _LEAD.fullmatch(clause):
            if lead is not None or cutoff is None or cutoff["verb"] == "closes":
                return None
            lead = found
        elif found := _ARRIVE.fullmatch(clause):
            if arrive is not None:
                return None
            arrive = found
        elif found := _CUTOFF.fullmatch(clause):
            if cutoff is not None:
                return None
            cutoff = found
        elif _ASK.fullmatch(clause):
            asked = True
        elif not _TAG.fullmatch(clause):
            return None
    if not asked or cutoff is None or (arrive is None) == (not legs):
        return None
    if legs and (now is None or not units or len({leg for leg, _ in legs}) != len(legs)):
        return None
    noun = lead["noun"] if lead else cutoff["noun"]
    if arrive is not None and arrive["place"]:
        places.append(arrive["place"])
    if any(place != noun and not (place == "platform" and noun == "train") for place in places):
        return None  # arriving somewhere else says nothing about this cutoff
    deadline = _time(cutoff["at"])
    arrival = _time(arrive["at"]) if arrive else None
    if deadline is None or (arrive and arrival is None):
        return None
    if len({time.marked for time in (now, deadline, arrival) if time is not None}) > 1:
        return None  # "4:45" beside "5 pm" could be morning or evening
    arrives = arrival.minutes if arrival else now.minutes + sum(minutes for _, minutes in legs)
    closes = deadline.minutes - (_count(lead["n"]) if lead else 0)
    margin = closes - arrives
    start = now.minutes if now else arrives
    if abs(margin) > _MOST_MINUTES or not 0 <= arrives - start <= _MOST_MINUTES or closes < 0 or arrives >= 24 * 60:
        return None
    return TimeCheck(
        what=noun, verb="closes" if lead else cutoff["verb"], cutoff=closes, arrival=arrives, margin=margin,
        twelve_hour=deadline.marked, departure=deadline.minutes if lead else None,
        lead=_count(lead["n"]) if lead else 0, now=now.minutes if legs else None, travel=tuple(legs),
    )


def compares_times(message: str) -> bool:
    """Whether a message is a question that sets one clock time against another, or against a number of minutes. It only
    reads the shape, so it works for times in any language, and all it does is keep thinking on."""
    text = _normal(message)
    if "?" not in text:
        return False
    clocks = len(re.findall(_CLOCK, text))
    return clocks >= 2 or (clocks == 1 and re.search(rf"\b{_COUNT}[- ]?{_MINUTES}\b", text) is not None)
