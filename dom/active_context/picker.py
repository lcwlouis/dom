"""Turn the read call's answers into a pick (spec §3.2)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from dom.active_context.seeds import BUSY

CONFIDENT = 0.8
NO_CHANGE_FLOOR = 0.5
BEYOND_FLOOR = 0.5
# The labelled run in scripts/pac_calibration_results.json supports a lower floor for these coarse answers.
# Keep the standard floor for work, other families, and choices that clear, specify or widen a disclosure.
COARSE_FAMILY_CHOICES = frozenset({"f_out", "f_at_home"})

Outcome = Literal["unchanged", "clear", "busy", "stage2"]


def confidence(answer: dict | None) -> float:
    value = answer.get("confidence") if isinstance(answer, dict) else None
    return float(value) if type(value) in (int, float) and 0 <= value <= 1 else 0.0


def choice(answer: dict | None) -> str | None:
    value = answer.get("choice") if isinstance(answer, dict) else None
    return value if isinstance(value, str) else None


def confident(answer: dict | None, value: str | None = None, floor: float = CONFIDENT) -> bool:
    return (value is None or choice(answer) == value) and confidence(answer) >= floor


def _margin(answer: dict, picked: str) -> float:
    probabilities = answer.get("probabilities")
    if not isinstance(probabilities, dict) or picked not in probabilities or len(probabilities) < 2:
        return 0.0
    if any(type(p) not in (int, float) or not 0 <= p <= 1 for p in probabilities.values()):
        return 0.0
    runner_up = max(p for key, p in probabilities.items() if key != picked)
    return round(probabilities[picked] - runner_up, 12)


def accepts(question: str, answer: dict | None, value: str | None = None) -> bool:
    """The same acceptance rule for live PAC reads and the canary's expected choices."""
    picked = choice(answer)
    if picked is None or (value is not None and picked != value):
        return False
    if question == "beyond":
        return confident(answer, floor=BEYOND_FLOOR)
    if question == "family" and picked == "no_change":
        return confident(answer, floor=NO_CHANGE_FLOOR)
    if confident(answer):
        return True
    if question == "family" and picked in COARSE_FAMILY_CHOICES:
        return confidence(answer) >= 0.55 and _margin(answer, picked) >= 0.25
    if question == "declining" and picked == "yes":
        return confidence(answer) >= 0.50 and _margin(answer, picked) >= 0.50
    return False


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
        if accepts("family", family):
            return Stage1("unchanged", reason="no_change")
        return Stage1("clear", reason="no_change_low")
    if picked == "done":
        return Stage1("clear", reason="done") if accepts("family", family) else Stage1("unchanged", reason="done_low")
    # From here the answer would set a pick: only a confident `none` lets it through (S1).
    if not confident(answers.get("sensitive"), "none"):
        return Stage1("busy", reason="sensitive")
    if picked and picked.startswith("f_") and accepts("family", family):
        name = picked[2:]
        if name == BUSY:
            return Stage1("busy", reason="busy")
        return Stage1("stage2", family=name)
    if picked == "none_fits" and accepts("family", family):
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
