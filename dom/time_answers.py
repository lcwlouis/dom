"""Arrival and cutoff questions ("will I make it?"): code does the arithmetic.

`explain` answers only a message it can account for completely: every clause is one of the forms below, with one
cutoff and one way to get the arrival time. The times are clock times, minutes counted from now, or a fixed interval
after a stated departure. The model is then not asked, so the result can't be reversed and no tool can run. Anything
else (another language, a second request, a time of day that could be either half of the day) returns None and takes the usual path. `compares_times` is the much wider test that only keeps such a
question from being answered with thinking off (dom.effort).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

_CLOCK = r"\d{1,2}(?::\d\d(?: ?[ap]m)?| ?[ap]m)"  # a bare number is never a time
_NUMBERS = {
    word: value for value, word in enumerate(
        "one two three four five six seven eight nine ten eleven twelve".split(), start=1,
    )
} | {"fifteen": 15, "twenty": 20, "thirty": 30}
_COUNT = rf"(?:\d{{1,3}}|{'|'.join(_NUMBERS)})"
_MINUTES = r"(?:min|mins|minute|minutes)"
_NOUN = r"[a-z]+(?:-[a-z]+)?(?: [a-z]+(?:-[a-z]+)?)?"
_VEHICLE = r"(?:bus|train|tram|ferry)"
# Where someone heads to catch it, besides the thing itself.
_BOARDS_AT = {"train": ("platform", "station"), "bus": ("stop",), "tram": ("stop",), "ferry": ("pier", "terminal")}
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
_TO = re.compile(rf"(?:it's |i'm )?(?P<n>{_COUNT}) {_MINUTES} (?:away|to (?:the )?(?P<to>{_NOUN}))")
# "train in three": only a vehicle may go without a verb (or without "minutes"), since "boarding in three" is no cutoff.
_IN = re.compile(
    rf"(?:the |my )?(?:(?P<vehicle>{_VEHICLE})|(?P<noun>{_NOUN}) (?P<verb>leaves|departs|closes)) "
    rf"in (?P<n>{_COUNT})(?P<unit> {_MINUTES})?"
)
_EVERY = re.compile(
    rf"(?:the )?(?P<noun>{_VEHICLE}|buses|trains|trams|ferries) (?:come|comes|run|runs|leave|leaves) "
    rf"every (?P<n>{_COUNT}) {_MINUTES}"
)
_LEFT = re.compile(rf"(?:a |the |one )?(?P<noun>{_VEHICLE}) left at (?P<at>{_CLOCK})")
_ASK_NEXT = re.compile(
    r"(?:so )?(?:(?:tell me|say) )?(?:(?:i've|i have|have i) missed|(?:i'll|i will|will i|can i|do i) (?:catch|make)) "
    rf"the (?:very )?next (?:one|{_VEHICLE})(?: after the (?P<after>\d{{1,2}}:\d\d))?(?: (?:right|yeah))?"
)
# The questions the comparison answers, whichever way they lean. Anything that asks for more matches none of these.
_STATE = r"(?:already |going to be |gonna be )?(?:too )?(?:late|safe|ok|okay|good|fine|in time)"
_ASK = re.compile(
    r"(?:so )?(?:(?:tell me|say|my friend says) )?(?:"
    r"(?:can|will|would|do) i (?:still )?(?:make it|catch it)(?: at (?:a )?normal pace)?|"
    r"i can (?:still )?make it(?: at (?:a )?normal pace)?|"
    rf"(?:i'm|i am|am i) {_STATE}|"
    r"(?:i've|i have|have i) missed it(?: already)?|"
    r"(?:(?:there's )?no way i(?: can|'ll)?|i won't|(?:i'm|i am) not (?:going to|gonna)) (?:make|catch) it)"
    r"(?: (?:right|yeah))?"
)
_TAG = re.compile(r"(?:is (?:that|this) )?(?:right|true|correct|yeah)|am i")
_DEMAND = re.compile(r"(?:so )?(?:tell me|say) ")  # asks without a question mark

_MOST_MINUTES = 180  # a wider gap may cross midnight or mix up morning and evening


@dataclass(frozen=True)
class _Time:
    minutes: int  # of the day
    marked: bool  # written with am or pm


@dataclass(frozen=True)
class TimeCheck:
    """One settled comparison. `cutoff` and `arrival` are minutes of the day as the message gave them, on one local clock
    (no zone is assumed), or for "from_now" minutes counted from the moment of asking."""

    what: str  # the cutoff's noun: "check-in", "train"
    verb: str  # "leaves", "departs" or "closes"
    cutoff: int
    arrival: int
    margin: int  # cutoff minus arrival: positive is time to spare, negative is late
    kind: Literal["clock", "from_now", "interval"] = "clock"
    twelve_hour: bool = False
    departure: int | None = None  # the departure the cutoff was counted back from
    lead: int = 0
    now: int | None = None  # the start the travel was added to
    travel: tuple[tuple[str, int], ...] = ()
    every: int = 0  # the interval, and the departure it counts from
    last: int = 0

    def text(self) -> str:
        clock = lambda minutes: _clock(minutes, self.twelve_hour)
        verdict = (
            f"You'd be {self.margin} min early." if self.margin > 0
            else f"You'd be {-self.margin} min late." if self.margin < 0
            else "You'd arrive exactly at the cutoff, with no time to spare."
        )
        departs = self.departure is None and self.verb != "closes" and self.margin >= 0
        caveat = " That's to departure. Doors or boarding may close sooner." if departs else ""
        if self.kind == "interval":
            text = (
                f"{verdict} On that {self.every}-minute schedule the {self.what} after {clock(self.last)} "
                f"is due at {clock(self.cutoff)}. You'd arrive at {clock(self.arrival)}."
            )
            if self.margin < 0:
                following = self.cutoff - self.margin // self.every * self.every
                tomorrow = " tomorrow" if following >= 24 * 60 else ""
                if following == self.arrival:
                    text += " That's right when another one is due, with no time to spare."
                else:
                    text += f" The next one after you arrive is due at {clock(following)}{tomorrow}."
            return text + caveat
        subject = self.what.capitalize() if self.what in {"check-in", "boarding", "bag drop"} else f"The {self.what}"
        cutoff = f"{subject} {self.verb}"
        if self.kind == "from_now":
            parts = " + ".join(str(minutes) for _, minutes in self.travel)
            takes = f"{parts} = {self.arrival}" if len(self.travel) > 1 else parts
            return f"{verdict} {cutoff} in {self.cutoff} min and getting there takes {takes} min.{caveat}"
        cutoff += f" at {clock(self.cutoff)}"
        if self.departure is not None:
            cutoff += f" ({self.lead} min before the {clock(self.departure)} departure)"
        if self.travel:
            legs = " + ".join(f"{minutes} min {leg}" for leg, minutes in self.travel)
            there = f"{clock(self.now)} + {legs} gets you there at {clock(self.arrival)}"
        else:
            there = f"You'd get there at {clock(self.arrival)}"
        return f"{verdict} {cutoff}. {there}.{caveat}"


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


def _heads_for(noun: str, places: list[str]) -> bool:
    """Whether every place named is where this cutoff is: arriving somewhere else says nothing about it."""
    return all(place == noun or place in _BOARDS_AT.get(noun, ()) for place in places)


def _next_departure(clauses: list[str]) -> TimeCheck | None:
    """"Every N minutes, one left at T, I get there at A: the next one?": the departure after T against A."""
    every = left = arrive = ask = None
    for clause in clauses:
        if every is None and (found := _EVERY.fullmatch(clause)):
            every = found
        elif left is None and (found := _LEFT.fullmatch(clause)):
            left = found
        elif arrive is None and (found := _ARRIVE.fullmatch(clause)):
            arrive = found
        elif ask is None and (found := _ASK_NEXT.fullmatch(clause)):
            ask = found
        elif not _TAG.fullmatch(clause):
            return None
    if every is None or left is None or arrive is None or ask is None:
        return None
    noun = left["noun"]
    if every["noun"] not in (noun, f"{noun}s", f"{noun}es", f"{noun[:-1]}ies"):
        return None
    if arrive["place"] and not _heads_for(noun, [arrive["place"]]):
        return None
    last, arrival, interval = _time(left["at"]), _time(arrive["at"]), _count(every["n"])
    if last is None or arrival is None or last.marked != arrival.marked or not 0 < interval <= _MOST_MINUTES:
        return None
    if ask["after"] and ask["after"] != _clock(last.minutes, last.marked).split()[0]:
        return None  # "after the 6:10" beside a 6:04 departure
    due = last.minutes + interval
    if not 0 <= arrival.minutes - last.minutes <= _MOST_MINUTES or due >= 24 * 60:
        return None
    return TimeCheck(
        what=noun, verb="leaves", cutoff=due, arrival=arrival.minutes, margin=due - arrival.minutes, kind="interval",
        twelve_hour=last.marked, every=interval, last=last.minutes,
    )


def explain(message: str) -> TimeCheck | None:
    """The comparison a message asks for, or None unless every clause of it is understood."""
    text = _normal(message).strip()
    if len(text) > 300:
        return None
    clauses = [
        clause.strip()
        for clause in re.split(r"[.?!;](?=\s|$)|,| and (?=(?:the )?(?:check-in|gate|boarding|bag drop) )", text)
        if clause.strip()
    ]
    if not text.endswith("?") and not any(_DEMAND.match(clause) for clause in clauses):
        return None
    if (check := _next_departure(clauses)) is not None:
        return check
    if _OTHER_DAY.search(text):
        return None
    now = cutoff = lead = arrive = soon = None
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
        elif found := _TO.fullmatch(clause):
            legs.append((found["to"] or "away", _count(found["n"])))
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
        elif found := _IN.fullmatch(clause):
            if soon is not None:
                return None
            soon = found
            units = units or found["unit"] is not None
        elif _ASK.fullmatch(clause):
            asked = True
        elif not _TAG.fullmatch(clause):
            return None
    if not asked or (cutoff is None) == (soon is None) or (arrive is None) == (not legs):
        return None
    if legs and (not units or len({leg for leg, _ in legs}) != len(legs)):
        return None
    travel = sum(minutes for _, minutes in legs)
    if soon is not None:
        noun = soon["vehicle"] or soon["noun"]
        closes = _count(soon["n"])
        if now is not None or lead is not None or not legs or not _heads_for(noun, places):
            return None
        if max(closes, travel) > _MOST_MINUTES or not (soon["unit"] or re.fullmatch(_VEHICLE, noun)):
            # "flight leaves in 3" may be hours; a local bus or train "in three" is minutes
            return None
        return TimeCheck(
            what=noun, verb=soon["verb"] or "leaves", cutoff=closes, arrival=travel, margin=closes - travel,
            kind="from_now", travel=tuple(legs),
        )
    if legs and now is None:
        return None
    noun = lead["noun"] if lead else cutoff["noun"]
    if arrive is not None and arrive["place"]:
        places.append(arrive["place"])
    if not _heads_for(noun, places):
        return None
    deadline = _time(cutoff["at"])
    arrival = _time(arrive["at"]) if arrive else None
    if deadline is None or (arrive and arrival is None):
        return None
    if len({time.marked for time in (now, deadline, arrival) if time is not None}) > 1:
        return None  # "4:45" beside "5 pm" could be morning or evening
    arrives = arrival.minutes if arrival else now.minutes + travel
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
    """Whether a message asks to set one time against another: two clock times, a clock time and a number of minutes, or
    two amounts of time ("five minutes away, it goes in three"). It only reads the shape, and all it does is keep
    thinking on, so it is much wider than `explain`."""
    text = _normal(message)
    if "?" not in text and re.search(rf"(?:^|[.,!;] ){_DEMAND.pattern}", text) is None:
        return False
    clocks = len(re.findall(_CLOCK, text))
    minutes = rf"\b{_COUNT}[- ]?{_MINUTES}\b"
    if clocks >= 2:
        return True
    if re.search(minutes, text) is None:
        return False
    return clocks == 1 or len(re.findall(rf"{minutes}|\bin {_COUNT}\b", text)) >= 2
