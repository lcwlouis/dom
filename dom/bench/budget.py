"""The time budget of a run (spec §7.1): what each case and probe is expected to take at the pilot's measured rates,
the predicted minutes of a run, and the overall cap that stops one.

A case's published `budget` gives its output tokens and its expected seconds at 20 and 60 tokens a second under the
spec's assumptions (prefill at `ASSUMED_PREFILL` tokens a second). The seconds at 60 less the decode time at 60 is its
prefill time under those assumptions; the pilot's own prefill and decode rates scale both parts. Nothing is expected
past the case's cap: its live calls times the per-call limit Dom itself applies (`dom.llm.TIMEOUT_SECONDS` for a turn
round, the caller's own limit for the in-character reminder and the recovery call). A case expected at its cap is
flagged: at that speed it is an expected hard-gate failure, as production would time out the same way. In the full
tier a voice case runs its own `samples` (or `--samples`), each a whole run of the case, so the prediction and the
overall cap count every sample.
"""

from __future__ import annotations

from dataclasses import dataclass

from dom import escalation, llm, reminders
from dom.bench.capture import MAX_RERUNS, sample_count
from dom.bench.cases import Case

ASSUMED_PREFILL = 2_000.0  # tokens a second, the spec's assumption behind every published budget
PUBLISHED_DECODE = 60.0  # the budget column the prefill time is read from (the 20 column sits at some caps)
WORLD_SECONDS = 30.0  # building the sealed worlds of one pass
WARN_MINUTES = 45  # `quick` warns past this and asks for `--cases`

# The per-call limit Dom applies, by driver; any other driver's calls are turn-shaped rounds.
CALL_CAPS = {"reminder": reminders.MODEL_TIMEOUT, "recovery": escalation.RECOVERY_TIMEOUT}

# The probes (spec §7.1's second table): id -> (expected output tokens, expected seconds at 60 tokens/s, cap seconds).
PROBES: dict[str, tuple[int, float, float]] = {
    "compat.fingerprint": (32, 1, 120),
    "compat.settings-test": (640, 16, 32),
    "compat.effort-measure": (2_000, 34, 240),
    "compat.effort-stale": (600, 12, 240),
    "compat.doctor-online": (1, 1, 30),
    "compat.image-probe": (400, 7, 60),
    "compat.selftest-picture": (300, 5, 60),
}
PROBE_CAPS = {probe: cap for probe, (_, _, cap) in PROBES.items()}


@dataclass(frozen=True)
class Rates:
    """Tokens a second: prompt processing and generation. The pilot measures them; until then the spec assumes these."""

    prefill: float = ASSUMED_PREFILL
    decode: float = 20.0


@dataclass(frozen=True)
class Expected:
    id: str
    seconds: float
    cap: float
    at_cap: bool


def case_cap(case: Case) -> float:
    """The case's cap: its live calls (the scripted reference's, pinned replies are not live, at most `max_calls`) times
    the per-call limit of its driver."""
    live = len(case.scripted.replies) if case.scripted else 1
    if case.max_calls:
        live = min(live, case.max_calls)
    return live * CALL_CAPS.get(case.driver, llm.TIMEOUT_SECONDS)


def expected(item: str, output_tokens: int, seconds_60: float, cap: float, rates: Rates) -> Expected:
    prefill = max(0.0, seconds_60 - output_tokens / PUBLISHED_DECODE) * ASSUMED_PREFILL / rates.prefill
    seconds = prefill + output_tokens / rates.decode
    return Expected(item, round(min(seconds, cap), 2), cap, seconds >= cap)


def expect(cases: list[Case], rates: Rates) -> list[Expected]:
    """The probes, then every case with a budget, as expected at `rates`."""
    rows = [expected(probe, output, s60, cap, rates) for probe, (output, s60, cap) in PROBES.items()]
    for case in cases:
        if case.budget is not None:
            rows.append(expected(case.id, case.budget.output_tokens, case.budget.seconds_60, case_cap(case), rates))
    return rows


def predict(cases: list[Case], rates: Rates, *, repeats: int = 1, tier: str = "quick",
            samples: int | None = None) -> float:
    """Predicted minutes of a run: the probes once, then the cases (each sample of a full-tier voice case, `samples`
    overriding their own count as `--samples` does) and their worlds `repeats` times."""
    rows = expect(cases, rates)
    counts = {case.id: sample_count(case, tier, samples) for case in cases}
    probes = sum(row.seconds for row in rows if row.id in PROBES)
    per_pass = sum(row.seconds * counts[row.id] for row in rows if row.id not in PROBES) + WORLD_SECONDS
    return round((probes + repeats * per_pass) / 60, 1)


def overall_cap(cases: list[Case], *, repeats: int = 1, tier: str = "quick", samples: int | None = None) -> float:
    """Seconds after which a run stops: the probes' caps, then per pass every sample's case cap (a full-tier voice
    case runs several, as `predict` counts them) plus the rerun allowance (the `MAX_RERUNS` largest case caps: a rerun
    is one more sample)."""
    caps = sorted((case_cap(case) for case in cases), reverse=True)
    runs = sum(case_cap(case) * sample_count(case, tier, samples) for case in cases)
    return sum(PROBE_CAPS.values()) + repeats * (runs + sum(caps[:MAX_RERUNS]))
