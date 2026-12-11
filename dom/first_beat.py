"""The first beat: something small within about two seconds when the full reply will take a while.

Before Dom's real answer is ready, a reaction on the message (usually) or a tiny line in his voice (sometimes, in the
owner's DM only) shows he is there. Only DMs get one: a group's reply is screened for leaks before it goes out, and a
reaction there would be public before that. The reaction is the emoji Jev already picked for the message in the triage
call, so it costs nothing extra. The line comes from the home chat model with a tiny prompt and thinking off, and goes
out only if it is, whole, one of the holding phrases in `PHRASES`, which is what keeps it from stating a fact, promising
an action or answering the question. A beat is chosen by rules (`choose`): never when the answer will be quick, never
twice within `GAP`, and not on every slow turn. `DEADLINE` bounds it from the moment it is chosen.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from random import Random
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from dom.triage import Triage

Kind = Literal["reaction", "line"]
GAP = timedelta(seconds=90)  # per chat: a beat never follows another this closely, so it never feels needy
SLOW_CHANCE = 0.5  # a turn that will take a while but is not heavy
HEAVY_CHANCE = 0.9  # a long task, a deep question, or one that needs a skill
LINE_CHANCE = 0.3  # of the beats that go out in the owner's DM, how many are a line instead of a reaction
LINE_TIMEOUT = 1.2  # seconds the home model gets for the line; past that the beat is a reaction, or nothing
LINE_TOKENS = 12
DEADLINE = 3.0  # seconds, end to end: a slow model or a Telegram flood wait never holds the real reply for long

# The only lines that go out, whole. Each is a hold-up sound or a filler: no verb that promises (check, look, send,
# remind), no yes or no, no number, no name, and no bare "ok", which would read as agreeing to something. One ASCII space
# between words; a line may end in one short run of punctuation. Anything else is dropped.
_SOUNDS = (
    "ah aha ahh damn eh ha haha heh hm hmm hmmm huh lmao lmfao lol mm mmm oh ohh ooh oof uh uhh um umm wait well wow yo"
).split()
_LINES = (
    "hold on, hold up, wait wait, wait a sec, hold on a sec, one sec, one moment, gimme a sec, gimme a moment, "
    "lemme think, let me think, wait lemme think, hold on lemme think, one sec lemme think, hmm lemme think, "
    "hmm let me think, hmm wait, hmm hold on, hmm one sec, hmm ok, hmm okay, ooh ok, ooh okay, ooh nice, ooh wait, "
    "oh ok, oh okay, oh wait, oh nice, oh hold on, ah ok, ah okay, ah wait, lmao ok, lmao okay, lmao wait, "
    "lmao hold on, lol ok, lol okay, lol wait, lol hold on, haha ok, haha wait, haha hold on, wow ok, damn ok, "
    "huh wait, uh wait, um wait, hm wait, hm ok, ooh hold on"
).split(", ")
PHRASES = frozenset([*_SOUNDS, *_LINES])
_LINE = re.compile(r"([a-z]+(?: [a-z]+)*)(?:\.{1,3}|…|[!?]{1,3})?")  # a phrase, then at most one short ending

SYSTEM = (
    "You are Dom, texting a friend. They just sent a message and your full answer will take a few seconds. Send one "
    "tiny holding line in your own voice, 1 to 4 words, lowercase, like: hmm / wait lemme think / ooh ok / lmao ok / "
    "hold on. Never answer, never state a fact, never promise or offer to do anything, no emoji, no numbers. If the "
    "message is serious, sad or urgent, or you are unsure, write only: -"
)


def heavy(verdict: Triage) -> bool:
    return verdict.likely_long or verdict.skill is not None or verdict.effort_level == "deep"


def slow(verdict: Triage) -> bool:
    """Whether the answer will take more than about three seconds: anything Jev does not call small talk."""
    return heavy(verdict) or verdict.effort_level != "off"


def choose(
    verdict: Triage, *, scope: str, reactions: bool, line_possible: bool, rng: Random, last: datetime | None,
    now: datetime,
) -> Kind | None:
    """The beat for this message, or None. Only a DM gets one: a group's reply is screened for leaks before it goes
    out, and a reaction there would be public first. A line is for the owner's DM alone. `reactions` is whether Telegram
    takes reactions here; `line_possible` whether the home model can write a line with thinking off. The dice are drawn
    last."""
    if scope not in ("owner_dm", "friend_dm"):
        return None
    if verdict.confident and verdict.action in ("ignore", "react"):
        return None  # no answer is coming, so there is nothing to wait for
    if not slow(verdict) or (last is not None and now - last < GAP):
        return None
    owner_dm = scope == "owner_dm"
    kinds: list[Kind] = [*(["reaction"] if reactions and verdict.emoji else []), *(["line"] if owner_dm and line_possible else [])]
    if not kinds or rng.random() >= (HEAVY_CHANCE if heavy(verdict) else SLOW_CHANCE):
        return None
    if kinds == ["reaction"] or kinds == ["line"]:
        return kinds[0]
    return "line" if rng.random() < LINE_CHANCE else "reaction"


def messages(card: str, text: str) -> list[dict]:
    return [
        {"role": "system", "content": f"{SYSTEM}\n\nWho you are:\n{card}" if card else SYSTEM},
        {"role": "user", "content": text[:600]},
    ]


def clean(line: str | None) -> str | None:
    """The model's line if it is, whole, one of the holding phrases (`PHRASES`) with at most a short ending, else None
    (which includes its "-"). One ASCII space between words: any other space, digit, symbol or word drops it."""
    if not line:
        return None
    line = line.strip(" \t\r\n").strip("\"'`").lower()
    match = _LINE.fullmatch(line)
    return line if match is not None and match.group(1) in PHRASES else None


def same(line: str, bubble: str) -> bool:
    """Whether a reply's bubble is just the beat said again: the same holding phrase, nothing more. A bubble that
    carries anything else, a digit included, is the answer and stays."""
    said, again = clean(line), clean(bubble)
    return said is not None and again is not None and _LINE.fullmatch(said).group(1) == _LINE.fullmatch(again).group(1)


def note(line: str) -> str:
    return (
        f'You already texted "{line}" as a quick first beat while this answer was coming. It is in the chat. Carry on '
        "from it: do not say it again and do not mention that you were thinking."
    )
