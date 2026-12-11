"""The first beat: something small within about two seconds when the full reply will take a while.

Before Dom's real answer is ready, a reaction on the message (usually) or a tiny line in his voice (sometimes, in the
owner's DM only) shows he is there. The reaction is the emoji Jev already picked for the message in the triage call, so
it costs nothing extra. The line comes from the home chat model with a tiny prompt and thinking off, and goes out only
if every word of it is a filler word from `FILLER`, which is what keeps it from stating a fact, promising an action or
answering the question. A beat is chosen by rules (`choose`): never when the answer will be quick, never twice within
`GAP`, and not on every slow turn.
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
MAX_WORDS = 4
MAX_CHARS = 28

# The only words a line may be made of. Every one is a hold-up sound or a filler: no verb that promises (check, look,
# send, remind), no yes or no, no number, no name. A line with any other word is dropped.
FILLER = frozenset("""
a ah ahh ahhh alright aight and bruh damn em eh ha haha heh hm hmm hmmm hold huh k lmao lmfao lol me moment nice
oh ohh ok okay on ooh oof one sec so think thinking uh uhh um umm up wait well wow yo gimme give lemme let mm mmm
""".split())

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
    verdict: Triage, *, owner_dm: bool, addressed: bool, reactions: bool, line_possible: bool, rng: Random,
    last: datetime | None, now: datetime,
) -> Kind | None:
    """The beat for this message, or None. `addressed` is a group message that mentions Dom or replies to him, the only
    group turn known to get an answer; a group beat is a reaction and never a line. `reactions` is whether Telegram
    takes reactions here; `line_possible` whether a home model can write a line in time. The dice are drawn last."""
    if verdict.confident and verdict.action in ("ignore", "react"):
        return None  # no answer is coming, so there is nothing to wait for
    if not owner_dm and not (addressed and verdict.action == "reply" and verdict.confident):
        return None
    if not slow(verdict) or (last is not None and now - last < GAP):
        return None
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
    """The model's line if it is only filler words, else None (which includes its "-")."""
    if not line:
        return None
    line = line.strip().strip("\"'`").strip().lower()
    if "\n" in line or len(line) > MAX_CHARS:
        return None
    words = re.findall(r"[a-z]+", line)
    if not words or len(words) > MAX_WORDS or any(word not in FILLER for word in words):
        return None
    if re.sub(r"[a-z\s]", "", line).strip(".!…,") not in ("", "?"):  # only a trailing ... or ! or ? may remain
        return None
    return line


def same(line: str, bubble: str) -> bool:
    """Whether a reply's bubble is just the beat said again."""
    def plain(text: str) -> str:
        return re.sub(r"[^a-z]+", " ", text.lower()).strip()
    return plain(line) == plain(bubble)


def note(line: str) -> str:
    return (
        f'You already texted "{line}" as a quick first beat while this answer was coming. It is in the chat. Carry on '
        "from it: do not say it again and do not mention that you were thinking."
    )
