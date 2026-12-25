"""Scheduled jobs: what they need, the switch and budgets, and three draft jobs to start from.

The terminal and the dashboard run the first two steps. The drafts are proposals the owner approves in the dashboard
(`draft_jobs`), so no setup step ever writes a job into a live database.
"""

from __future__ import annotations

import httpx

from dom import doctor
from dom.config import JobsConfig
from dom.onboarding.engine import (
    Changes, Choice, Context, Field, Notice, SetupError, SetupStep, StepState, TestResult, Values, edit_config,
)
from dom.onboarding.steps.models import _probe as probe_model, _state as model_state
from dom.scheduled import JobSpec, schedule_label
from dom.web.model_settings import MAX_JOB_SPEND_USD

SLEEP_NOTICE = Notice("jobs.sleep", "Dom waits until he's awake for a job scheduled in his sleep hours.")

# Fictional-safe starting points. Each becomes a pending draft the owner previews and approves; none runs by itself.
TEMPLATES: dict[str, JobSpec] = {
    "headlines": JobSpec(
        title="Weekday headlines", days=31, at="08:00", queries=["top news headlines {today}"],
        instruction="Look up today's top news headlines and send three short bullet points.",
    ),
    "currency": JobSpec(
        title="Currency rate alert", days=31, at="09:00", queries=["USD EUR exchange rate today"],
        instruction=(
            "Look up the USD to EUR rate. Send a message only if it moved more than 1% since yesterday. "
            "Otherwise send nothing."
        ),
    ),
    "stretch": JobSpec(
        title="Stretch nudge", days=31, at="15:00", queries=[],
        instruction="Send one friendly line reminding me to stand up and stretch.",
    ),
}
TEMPLATE_LABELS = {"headlines": "Weekday headlines at 08:00", "currency": "A currency rate, only if it moves more than 1%", "stretch": "A stretch nudge"}


def missing(ctx: Context) -> list[str]:
    out = []
    if not model_state(ctx, "triage").configured:
        out.append("Jev (the decisions model)")
    if not doctor.search_ready(ctx.config):
        out.append("a web search route")
    return out


def _prereq_state(ctx: Context) -> StepState:
    lacking = missing(ctx)
    if lacking:
        return StepState(False, f"Jobs need {' and '.join(lacking)}. Set up Models and Search first.")
    return StepState(True, "Jev and a web search route are set up.")


async def _prereq_probe(ctx: Context, _values: Values) -> TestResult:
    lines: list[str] = []
    worst = "ok"
    for label, role in (("Jev", "triage"), ("Web search", "search")):
        if role not in ctx.config.models:
            lines.append(f"{label}: not set up.")
            worst = "warn"
            continue
        try:
            result = await probe_model(ctx, role, {})
        except (SetupError, ValueError, OSError, httpx.HTTPError) as exc:
            lines.append(f"{label}: {exc if isinstance(exc, SetupError) else 'the check failed. Check its URL, model and key.'}")
            worst = "warn"  # jobs pause until this is fixed; the switch can still be set
            continue
        lines.append(f"{label}: {result.detail or result.status}")
        if result.status != "ok":
            worst = "warn"
    return TestResult(worst, " ".join(lines))  # type: ignore[arg-type]


def _limit(text: str, label: str) -> float | str:
    text = text.strip().lower()
    if text == "unlimited":
        return "unlimited"
    try:
        amount = round(float(text), 4)
        if not text.isascii() or "_" in text or (float(text) > 0 and amount == 0):
            raise ValueError
    except ValueError:
        raise SetupError(f"Enter an amount in USD for {label}, or unlimited.") from None
    if amount > MAX_JOB_SPEND_USD:
        raise SetupError(f"Enter {label} as at most ${MAX_JOB_SPEND_USD:,.0f}, or unlimited.")
    return amount


def _switch_fields(ctx: Context, _values: Values) -> list[Field]:
    jobs = ctx.config.jobs
    return [
        Field("enabled", "Run scheduled jobs", "bool", "yes" if jobs.enabled else "no", (Choice("yes", "On"), Choice("no", "Off"))),
        Field(
            "day_usd", "Daily budget in USD", "number", str(jobs.day_usd),
            help="Previews count toward this. 0 blocks every run; unlimited removes the cap.",
        ),
        Field("run_usd", "Budget for one run in USD", "number", str(jobs.run_usd), help="Per scheduled slot or preview. unlimited removes the cap."),
    ]


def _checked(ctx: Context, values: Values) -> JobsConfig:
    if values.get("enabled") not in ("yes", "no"):
        raise SetupError("Choose On or Off for scheduled jobs.")
    day_usd = _limit(values["day_usd"], "the daily budget")
    run_usd = _limit(values["run_usd"], "one run")
    try:
        return JobsConfig(
            enabled=values["enabled"] == "yes", day_usd=day_usd, run_usd=run_usd,
            active_limit=ctx.config.jobs.active_limit,
        )
    except ValueError:
        raise SetupError("Enter amounts of 0 or more, or unlimited.") from None


def _save_switch(ctx: Context, values: Values) -> Changes:
    jobs = _checked(ctx, values)

    def mutate(document) -> None:
        for name in ("enabled", "day_usd", "run_usd"):
            if getattr(jobs, name) != getattr(ctx.config.jobs, name):
                if "jobs" not in document:
                    document["jobs"] = {}
                document["jobs"][name] = getattr(jobs, name)

    return Changes(edit_config(ctx.home, mutate, expected=ctx.config))


def _switch_state(ctx: Context) -> StepState:
    jobs = ctx.config.jobs
    if not jobs.enabled:
        return StepState(False, "Off.")
    return StepState(True, f"On, {_money(jobs.day_usd)} a day, {_money(jobs.run_usd)} a run.")


def _money(amount: float | str) -> str:
    return amount if isinstance(amount, str) else f"${amount:.2f}"


PREREQ = SetupStep(
    "jobs.prereq", "jobs", "What jobs need", lambda _ctx, _values: [], _prereq_state,
    lambda _ctx, _values: Changes(), lambda _ctx, _values: None, _prereq_probe, tier="optional",
)
SWITCH = SetupStep(
    "jobs.switch", "jobs", "Switch and budgets", _switch_fields, _switch_state, _save_switch,
    lambda ctx, values: _checked(ctx, values), tier="optional", notices_once=(SLEEP_NOTICE,),
)


def template_rows() -> list[dict]:
    return [{"id": key, "title": TEMPLATE_LABELS[key], "schedule": schedule_label(spec.days, spec.at)} for key, spec in TEMPLATES.items()]
