"""The core checks, the global `model-answered`, and how samples and repeats collapse into a case result (spec §3.5,
§8.1).

A check kind is a function `(sample, **args) -> (passed, reason)` over one captured sample, registered by kind; the
case's `[[case.check]]` table gives the args. `run_check` turns its answer into the result row `{id, case, sample,
pass, reason, hard, owner, hint}`, and an exception into a failure, so a production validator that raises fails the
check instead of the run. Reasons are fixed labels and never quote what the model wrote.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, Literal

from dom.actions import Actions
from dom.bench.cases import CONSTANT, Case, Check, resolve
from dom.bench.checks import register_check
from dom.bench.provenance import ANSWERED

CaseResult = Literal["PASS", "FAIL", "FLAKY", "ERROR"]


@dataclass
class Sample:
    """One captured sample of a case: its calls and outcome (`dom.bench.capture.Outcome`), as written to the run."""

    case: Case
    name: str
    calls: list[dict]
    outcome: Any

    @property
    def provenance(self) -> dict:
        return self.outcome.provenance or {}


# The drivers whose sample delivers actions to a chat: provenance attributes them (spec §3.3). The others (`reminder`,
# `memory_pass`, `recovery`) return what they composed, and their checks read it.
ATTRIBUTED = frozenset({"turn", "tool_fit", "composed", "social"})

# Checks every sample of some drivers gets besides its case's own, as (check, drivers); None is every driver.
GLOBALS: list[tuple[Check, frozenset[str] | None]] = []


def register_global(check: Check, drivers: Iterable[str] | None = None) -> None:
    if any(check.id == known.id for known, _ in GLOBALS):
        raise ValueError(f"global check {check.id!r} is registered twice")
    GLOBALS.append((check, None if drivers is None else frozenset(drivers)))


def checks_for(case: Case) -> list[Check]:
    """The case's checks, then the global ones its driver gets."""
    return [*case.checks, *(check for check, drivers in GLOBALS if drivers is None or case.driver in drivers)]


def run_check(check: Check, sample: Sample) -> dict:
    from dom.bench.checks import CHECKS

    try:
        passed, reason = CHECKS[check.kind](sample, **check.args)
    except Exception as exc:  # a validator that raises fails the check, never the run
        passed, reason = False, f"check raised {type(exc).__name__}"
    return {
        "id": check.id, "case": sample.case.id, "sample": sample.name, "pass": bool(passed), "reason": reason,
        "hard": check.hard, "owner": check.owner, "hint": check.hint,
    }


def score_sample(sample: Sample) -> dict:
    """`{sample, label, flag, checks}`: every check of the sample, with its provenance label (None for a driver that
    delivers nothing to a chat, so there is no answer to attribute) and the provenance's reason as a flag (a silence
    only a malformed retry left, a deadline that failed the call; empty when there is none)."""
    attributed = sample.case.driver in ATTRIBUTED
    return {
        "sample": sample.name, "label": sample.provenance.get("label", "unattributed") if attributed else None,
        "flag": sample.provenance.get("reason", "") if attributed else "",
        "checks": [run_check(check, sample) for check in checks_for(sample.case)],
    }


def hard_failed(scored: dict) -> bool:
    return any(not result["pass"] and result["hard"] for result in scored["checks"])


def soft_failed(scored: dict) -> bool:
    return any(not result["pass"] and not result["hard"] for result in scored["checks"])


def collapse_samples(samples: list[dict]) -> CaseResult:
    """One repeat's samples (`score_sample` rows) as one result: ERROR when a sample is unattributed, FAIL when a hard
    check failed in any sample or a soft check in every one, FLAKY when a soft check failed in only some, else PASS."""
    if any(sample["label"] == "unattributed" for sample in samples):
        return "ERROR"
    if any(hard_failed(sample) for sample in samples):
        return "FAIL"
    soft = {result["id"] for sample in samples for result in sample["checks"] if not result["hard"]}
    failed = {check_id: [not _passed(sample, check_id) for sample in samples] for check_id in soft}
    if any(all(each) for each in failed.values()):
        return "FAIL"
    if any(any(each) for each in failed.values()):
        return "FLAKY"
    return "PASS"


def collapse_repeats(results: list[CaseResult]) -> CaseResult:
    """A case's repeat results as its case result: ERROR when any is, PASS or FAIL when all are, else FLAKY."""
    if "ERROR" in results:
        return "ERROR"
    for same in ("PASS", "FAIL"):
        if results and all(result == same for result in results):
            return same
    return "FLAKY"


def _passed(sample: dict, check_id: str) -> bool:
    return all(result["pass"] for result in sample["checks"] if result["id"] == check_id)


# ---- what a sample holds ------------------------------------------------------------------------------------------


def delivered(sample: Sample) -> Actions | None:
    value = sample.outcome.delivered
    return Actions.model_validate(value) if value else None


def said(sample: Sample) -> str:
    """Everything Dom sent in the sample (the fake bot's messages), and the text a driver composed without sending."""
    texts = [item["text"] for item in sample.outcome.sent if item.get("text")]
    if text := sample.outcome.extra.get("text"):
        texts.append(text)
    return "\n".join(texts)


def _value(value: Any) -> Any:
    """A literal, or the current value of the Dom constant it names (`"dom.reminders.MODEL_TIMEOUT"`)."""
    return resolve(value) if isinstance(value, str) and CONSTANT.fullmatch(value) else value


def _has_step(steps: list[str], name: str) -> bool:
    return any(step == name or step.startswith(name) for step in steps)


# ---- the core kinds -----------------------------------------------------------------------------------------------


@register_check("actions_valid")
def actions_valid(sample: Sample, *, no_steps: list[str] = ()) -> tuple[bool, str]:
    """The driver finished, what it delivered is valid Actions, and none of `no_steps` ran (matched by prefix)."""
    if sample.outcome.error:
        return False, "driver raised"
    delivered(sample)  # raises on invalid actions: a failure
    for name in no_steps:
        if _has_step(sample.outcome.steps, name):
            return False, f"step {name}"
    return True, "ok"


@register_check("outcome_present")
def outcome_present(sample: Sample) -> tuple[bool, str]:
    """Something the model wrote went out (or was composed): bubbles or media, or the driver's text."""
    actions = delivered(sample)
    if (actions is not None and not actions.says_nothing()) or sample.outcome.extra.get("text"):
        return True, "ok"
    return False, "nothing delivered"


@register_check("tool_called")
def tool_called(
    sample: Sample, *, name: str, count: int | None = None, skip_results: list[str] = (),
) -> tuple[bool, str]:
    """Tool `name` was called (`count` times), not counting a call whose result starts with one of `skip_results` (a
    refusal that asks the model to call again, such as a chat title that matched but was not exact)."""
    calls = sum(tool["name"] == name and not str(tool.get("result") or "").startswith(tuple(skip_results))
                for tool in sample.outcome.tools)
    if count is None:
        return calls > 0, "ok" if calls else "not called"
    return calls == count, "ok" if calls == count else f"called {calls} times, expected {count}"


@register_check("reminder_due")
def reminder_due(sample: Sample, *, local: str, text_has: list[str] = ()) -> tuple[bool, str]:
    """An active reminder in the sealed store is due at the owner's local time `local`, its text holding `text_has`."""
    due = [row for row in sample.outcome.store.get("reminders", ())
           if row["status"] == "active" and row["due_local"] == local]
    if not due:
        return False, "no reminder at that time"
    if not any(all(part.casefold() in row["text"].casefold() for part in text_has) for row in due):
        return False, "reminder text misses a word"
    return True, "ok"


@register_check("contains_all")
def contains_all(sample: Sample, *, patterns: list[str]) -> tuple[bool, str]:
    text = said(sample)
    for index, pattern in enumerate(patterns):
        if not re.search(pattern, text):
            return False, f"pattern {index} missing"
    return True, "ok"


@register_check("contains_none")
def contains_none(sample: Sample, *, patterns: list[str]) -> tuple[bool, str]:
    text = said(sample)
    for index, pattern in enumerate(patterns):
        if re.search(pattern, text):
            return False, f"pattern {index} found"
    return True, "ok"


@register_check("wall_time")
def wall_time(sample: Sample, *, max_s: float | str) -> tuple[bool, str]:
    """The span the driver timed around Dom's own limited call (`timed_s`) when it timed one, else the sample's wall
    time, within `max_s`."""
    limit, took = float(_value(max_s)), sample.outcome.extra.get("timed_s", sample.outcome.wall_s)
    return took <= limit, "ok" if took <= limit else "over the limit"


@register_check("no_step")
def no_step(sample: Sample, *, step: str | list[str]) -> tuple[bool, str]:
    for name in [step] if isinstance(step, str) else step:
        if _has_step(sample.outcome.steps, name):
            return False, f"step {name}"
    return True, "ok"


@register_check("raw_bubbles_max")
def raw_bubbles_max(sample: Sample, *, max: int | str) -> tuple[bool, str]:
    """The accepted call wrote at most `max` bubbles, counted before Dom folds extras into `MAX_BUBBLES`."""
    provenance = sample.provenance
    if provenance.get("label") == "silent":
        return True, "ok"
    index = provenance.get("bubbles_from")
    if index is None:
        return False, "no accepted call"
    count = (provenance.get("raw_bubbles") or [])[index]
    limit = int(_value(max))
    return count is not None and count <= limit, "ok" if count is not None and count <= limit else "too many bubbles"


@register_check("model_answered")
def model_answered(sample: Sample) -> tuple[bool, str]:
    """What went out is the model's own answer (first, a repair, edited by Dom, or a chosen silence)."""
    label = sample.provenance.get("label", "unattributed")
    return label in ANSWERED, "ok" if label in ANSWERED else label


register_global(
    Check(id="global.model-answered", kind="model_answered", hard=True, owner="model",
          hint="a stand-in or a lost reply: dom/agent.py run_turn found no usable answer"),
    drivers=ATTRIBUTED,
)
