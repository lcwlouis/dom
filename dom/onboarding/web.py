"""The step engine as JSON, for the browser renderer.

The same `Step` objects the terminal walks. A secret field is write-only: its value comes in once, in a POST body, and
no payload here ever carries a stored or typed secret back.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

from dom import doctor
from dom.config import load_config
from dom.onboarding.engine import Context, Field, SetupError, Step, TestResult, Values, mark_answered, safe_text
from dom.onboarding.modules import FIRST_RUN_STEPS, REGISTRY
from dom.onboarding.status import ONLINE_INTERVAL

# Steps whose save is live at once (a note file, the habits file, an archive): no restart needed after them.
TAKES_EFFECT_AT_ONCE = frozenset({"soul", "basics.sleep", "backups"})
STEPS: dict[str, Step] = {step.id: step for module in REGISTRY.values() for step in module.steps}


def context(home: Path, surface: str, running_pid: Callable[[Path], int | None], *, own_port: int = 0) -> Context:
    config = load_config(home)
    return Context(home, config, running_pid, surface=surface, first_run=config.owner_id is None, own_port=own_port)


def field_json(item: Field) -> dict:
    return {
        "name": item.name, "label": item.label, "kind": item.kind, "default": item.default,
        "choices": [{"value": choice.value, "label": choice.label} for choice in item.choices],
        "help": item.help, "required": item.required, "keeps_current": item.keeps_current, "refreshes": item.refreshes,
    }


def step_json(ctx: Context, step: Step, values: Values | None = None) -> dict:
    state = step.current(ctx)
    module = REGISTRY[step.module]
    available = ctx.surface in step.surfaces
    return {
        "id": step.id, "module": step.module, "title": getattr(step, "title", step.id), "tier": step.tier,
        "available": available,
        # Where the step can't run, the owner is told what to run on the host instead.
        "command": "" if available else module.command,
        "configured": state.configured, "detail": state.detail, "secrets_set": sorted(state.secrets_set),
        "fields": [field_json(item) for item in step.fields(ctx, values)] if available else [],
        "notices": [{"id": notice.id, "text": notice.text} for notice in step.notices_once],
    }


def steps_json(ctx: Context, module: str | None) -> dict:
    """The first-run steps in order, or one module's steps."""
    if module is None:
        steps = FIRST_RUN_STEPS
    elif (chosen := REGISTRY.get(module)) and chosen.steps:
        steps = chosen.steps
    else:
        raise SetupError("Unknown setup module.")
    return {"module": module, "steps": [step_json(ctx, step) for step in steps]}


class ProbeLimited(SetupError):
    def __init__(self, wait: int):
        super().__init__(f"This was checked a moment ago. Try again in {wait} seconds.")
        self.wait = wait


class ProbeLimit:
    """The dashboard's wizard checks the live services at most once per step in ONLINE_INTERVAL seconds, like the
    checklist's Check button, so a signed-in caller can't keep firing paid provider calls. The answer is remembered for
    the exact values it checked: asking again with them (a test, then the save) costs nothing, and different values wait.
    A saved result is never reused for what the save changed. Only values' hashes are kept, never the values."""

    def __init__(self, interval: float = ONLINE_INTERVAL, clock: Callable[[], float] = time.monotonic):
        self._interval, self._clock = interval, clock
        self._last: dict[tuple[str, str], tuple[float, str, TestResult | None]] = {}
        self._lock = asyncio.Lock()  # a burst of requests waits for the first one's answer

    def clear(self) -> None:
        self._last.clear()

    async def test(self, ctx: Context, step: Step, values: Values, *, offline: bool) -> TestResult:
        if offline or getattr(step, "probe", None) is None:
            return await step.test(ctx, values, offline=offline)
        key = (str(ctx.home), step.id)
        inputs = hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()
        async with self._lock:
            now = self._clock()
            if (hit := self._last.get(key)) and now - hit[0] < self._interval:
                if hit[1] == inputs and hit[2] is not None:
                    return hit[2]
                raise ProbeLimited(math.ceil(self._interval - (now - hit[0])))
            result = await step.test(ctx, values, offline=offline)
            self._last[key] = (self._clock(), inputs, result)
            return result

    def saved(self, ctx: Context, step: Step) -> None:
        """A save changed what the step would say: its answer isn't reused, and the interval keeps running."""
        key = (str(ctx.home), step.id)
        if hit := self._last.get(key):
            self._last[key] = (hit[0], hit[1], None)


PROBES = ProbeLimit()


def _step(step_id: object) -> Step:
    step = STEPS.get(step_id) if isinstance(step_id, str) else None
    if step is None:
        raise SetupError("Unknown setup step.")
    return step


def _values(values: object) -> Values:
    if not isinstance(values, dict) or not all(isinstance(key, str) and isinstance(item, str) for key, item in values.items()):
        raise SetupError("Enter a text value for each field.")
    return dict(values)


def fields_json(ctx: Context, step_id: object, values: object) -> dict:
    """A step's fields for the answers so far, which can change what is asked (the chat provider's own fields)."""
    step = _step(step_id)
    if ctx.surface not in step.surfaces:
        return {"fields": []}
    return {"fields": [field_json(item) for item in step.fields(ctx, _values(values))]}


def test_json(result: TestResult) -> dict:
    return {
        "status": result.status, "detail": result.detail, "checked": result.checked, "field": result.field,
        "confirmation": result.confirmation, "bot": result.bot_username,
        "notices": [{"id": notice.id, "text": notice.text} for notice in result.notices],
    }


async def run_test(
    ctx: Context, step_id: object, values: object, *, offline: bool = False, limit: ProbeLimit | None = None,
) -> dict:
    step, values = _step(step_id), _values(values)
    return test_json(await (limit.test(ctx, step, values, offline=offline) if limit else step.test(ctx, values, offline=offline)))


async def run_apply(
    ctx: Context, step_id: object, values: object, *, confirmed: bool, offline: bool = False, threaded: bool = False,
    limit: ProbeLimit | None = None,
) -> dict:
    """Test, then save. A failed test saves nothing. A step that needs a confirmation (a different Telegram bot) is
    saved only when the request says the owner confirmed it."""
    step, values = _step(step_id), _values(values)
    result = await (limit.test(ctx, step, values, offline=offline) if limit else step.test(ctx, values, offline=offline))
    payload = {"ok": False, "changed": False, "detail": "", "test": test_json(result)}
    if result.status == "fail":
        return payload | {"detail": result.detail}
    if result.confirmation and not confirmed:
        return payload | {"detail": result.confirmation, "needs_confirmation": True}
    if confirmed:
        ctx = replace(ctx, confirmed=ctx.confirmed | {step.id})
    try:
        # A step that writes a file or a database copy must not stall the loop that serves the bot and the dashboard.
        changes = await asyncio.to_thread(step.apply, ctx, values) if threaded else step.apply(ctx, values)
    except SetupError as exc:
        return payload | {"detail": safe_text(str(exc), ctx.config)}
    mark_answered(ctx.home, step.id)  # so a later `dom setup` shows this step as set instead of asking it again
    if limit and changes.changed:
        limit.saved(ctx, step)
    return payload | {"ok": True, "changed": changes.changed, "detail": changes.detail}


def missing_required(ctx: Context) -> list[str]:
    """Titles of the required steps that are not set up, for the Start step to list."""
    return [
        getattr(step, "title", step.id) for module in REGISTRY.values() if module.tier == "required"
        for step in module.steps if not step.current(ctx).configured
    ]


def required_failures(home: Path, ctx: Context) -> list[str]:
    """What stops Dom starting: a required step not set up, or a failing offline check in a required module."""
    modules = {module.id for module in REGISTRY.values() if module.tier == "required"}
    failing = [f"{check.name}: {check.detail}" for check in doctor.collect(home, modules=modules) if check.status == "fail"]
    return [safe_text(line, ctx.config) for line in (*missing_required(ctx), *failing)]


def handover_state(ctx: Context) -> str:
    """How the dashboard continues after Dom starts: `local` (token-only on this machine), `access` or `off`."""
    web = ctx.config.web
    if not web.enabled:
        return "off"
    return "access" if web.access_team else "local"


def claim_state(home: Path, claimed: bool, *, bot: str = "", show_code: bool = False) -> dict:
    """Whether the owner has claimed Dom, and the line to send when not. The code is shown only to a session that
    reached this machine's own dashboard."""
    line = ""
    if not claimed and show_code:
        try:
            line = f"/claim {(home / '.claim').read_text().strip()}"
        except OSError:
            line = ""
    return {"bot": bot, "claimed": claimed, "claim_line": line}
