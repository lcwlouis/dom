"""The first beat: something small within about two seconds when the full reply will take a while.

Before Dom's real answer is ready, a reaction on the message shows he is there. It is the emoji Jev already picked for
the message in the triage call, so it costs nothing extra. Only DMs get one: a group's reply is screened for leaks before
it goes out, and a reaction there would be public first. A beat is chosen by rules (`choose`): never when the answer will
be quick, never twice within `GAP`, and not on every slow turn. `DEADLINE` bounds it from the moment it is chosen, and
`SETTLE` is the most a ready reply waits for it.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from random import Random
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from dom.triage import Triage

GAP = timedelta(seconds=90)  # per chat: a beat never follows another this closely, so it never feels needy
SLOW_CHANCE = 0.5  # a turn that will take a while but is not heavy
HEAVY_CHANCE = 0.9  # a long task, a deep question, or one that needs a skill
DEADLINE = 3.0  # seconds, end to end: a slow Telegram call never leaves a reaction landing long after
SETTLE = 1.0  # seconds a ready reply waits for a beat still on its way; then the beat is dropped, not awaited


def heavy(verdict: Triage) -> bool:
    return verdict.likely_long or verdict.skill is not None or verdict.effort_level == "deep"


def slow(verdict: Triage) -> bool:
    """Whether the answer will take more than about three seconds: anything Jev does not call small talk."""
    return heavy(verdict) or verdict.effort_level != "off"


def choose(
    verdict: Triage, *, scope: str, reactions: bool, rng: Random, last: datetime | None, now: datetime,
) -> bool:
    """Whether this message gets a beat: a reaction with the emoji Jev picked. Only a DM gets one. `reactions` is whether
    Telegram takes reactions here. The dice are drawn last."""
    if scope not in ("owner_dm", "friend_dm") or not reactions or not verdict.emoji:
        return False
    if verdict.confident and verdict.action in ("ignore", "react"):
        return False  # no answer is coming, so there is nothing to wait for
    if not slow(verdict) or (last is not None and now - last < GAP):
        return False
    return rng.random() < (HEAVY_CHANCE if heavy(verdict) else SLOW_CHANCE)
