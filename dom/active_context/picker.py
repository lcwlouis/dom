"""Turn the read call's answers into a pick (spec §3.2). Pure code: each answer is used only by its own `choice` and
`confidence`, never by summed probabilities, and a missing confidence counts as 0."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from dom.active_context.seeds import BUSY

CONFIDENT = 0.8
NO_CHANGE_FLOOR = 0.5

Outcome = Literal["unchanged", "clear", "busy", "stage2"]


def confidence(answer: dict | None) -> float:
    value = answer.get("confidence") if isinstance(answer, dict) else None
    return float(value) if type(value) in (int, float) and 0 <= value <= 1 else 0.0


def choice(answer: dict | None) -> str | None:
    value = answer.get("choice") if isinstance(answer, dict) else None
    return value if isinstance(value, str) else None


def confident(answer: dict | None, value: str | None = None, floor: float = CONFIDENT) -> bool:
    return (value is None or choice(answer) == value) and confidence(answer) >= floor


@dataclass(frozen=True)
class Stage1:
    outcome: Outcome
    family: str | None = None       # stage2: the family to ask about
    draft: bool = False             # busy with a none_fits draft queued (step 5)
    reason: str = ""                # a code for the event and Health: subject, no_change, done, sensitive, unsure…


def stage1(answers: dict[str, dict | None]) -> Stage1:
    """Steps 1-6 of §3.2 up to the second question."""
    if not confident(answers.get("subject"), "owner_now"):
        return Stage1("unchanged", reason="subject")
    family = answers.get("family")
    picked = choice(family)
    if picked == "no_change":
        if confidence(family) >= NO_CHANGE_FLOOR:
            return Stage1("unchanged", reason="no_change")
        return Stage1("clear", reason="no_change_low")
    if picked == "done":
        return Stage1("clear", reason="done") if confident(family) else Stage1("unchanged", reason="done_low")
    # From here the answer would set a pick: only a confident `none` lets it through (S1).
    if not confident(answers.get("sensitive"), "none"):
        return Stage1("busy", reason="sensitive")
    if picked and picked.startswith("f_") and confident(family):
        name = picked[2:]
        if name == BUSY:
            return Stage1("busy", reason="busy")
        return Stage1("stage2", family=name)
    if picked == "none_fits" and confident(family):
        return Stage1("busy", draft=True, reason="none_fits")
    return Stage1("busy", reason="unsure")


@dataclass(frozen=True)
class Stage2:
    entry: int | None   # the specific entry picked, or None for the family's general entry
    draft: bool = False  # `other`: a draft under the family is queued
    reason: str = ""


def stage2(answer: dict | None) -> Stage2:
    picked = choice(answer)
    if picked and picked.startswith("e") and picked[1:].isdigit() and confident(answer):
        return Stage2(int(picked[1:]), reason="entry")
    if picked == "other" and confident(answer):
        return Stage2(None, draft=True, reason="other")
    return Stage2(None, reason="general" if picked == "general" else "fallback")
