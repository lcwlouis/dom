"""JSON API for Today → Jobs: owner-approved scheduled jobs, their run history and previews.

Every route is owner-only behind the dashboard's auth middleware and the same-origin `Sec-Fetch-Site` check
(`GUARDED_GETS`, `GUARDED_PREFIX` in dom/web/app.py); every POST sits in `JSON_POSTS` so it also needs a same-origin
`Origin` header and a JSON body. Each write answers `{ok, message, ...fresh page data}` so the page never shows stale
rows.
"""

from __future__ import annotations

import asyncio
import json
import re
from datetime import datetime, time, timedelta, timezone
from typing import TYPE_CHECKING, Annotated
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from dom.deletion import STALE_MESSAGE
from dom.presence import Habits, read_habits
from dom.scheduled import JobSpec, shown_detail
from dom.scheduled_send import WINDOW, scheduled
from dom.telegram import owner
from dom.web.model_settings import _input
from dom.web.shared import owner_app

if TYPE_CHECKING:
    from dom.telegram.handlers import App

router = APIRouter()
PREFIX = "/api/work/jobs"
GUARDED_GETS = {PREFIX}
GUARDED_PREFIX = PREFIX + "/"
JSON_POSTS = {
    f"{PREFIX}/create",
    f"{PREFIX}/update",
    f"{PREFIX}/pause",
    f"{PREFIX}/resume",
    f"{PREFIX}/delete",
    f"{PREFIX}/preview",
}
_JOB_ID_RE = re.compile(r"^j[0-9a-f]{15}$")
JobRef = Annotated[str, StringConstraints(pattern=r"^j[0-9a-f]{15}$")]
RUNS_LIMIT = 20


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class JobUpdate(JobSpec):
    id: JobRef
    expected: str = Field(min_length=1, max_length=64)


class JobRevision(Strict):
    id: JobRef
    expected: str = Field(min_length=1, max_length=64)


def _in_sleep(clock: str, habits: Habits) -> bool:
    at = time.fromisoformat(clock)
    start, end = habits.sleep_start, habits.sleep_end
    if start == end:
        return False
    if start < end:
        return start <= at < end
    return at >= start or at < end


def _run_view(run: dict, tz: ZoneInfo) -> dict:
    stamp = run.get("finished_at") or run["started_at"]
    local_at = datetime.fromisoformat(stamp).astimezone(tz)
    retry_at = datetime.fromisoformat(run["retry_at"]).astimezone(tz).strftime("%H:%M") if run.get("retry_at") else None
    return {
        "id": run["id"],
        "slot": run["slot"],
        "is_preview": run["slot"].startswith("preview:"),
        "state": run["state"],
        "detail": shown_detail(run["detail"]),
        "output": run["output"],
        "turn_id": run["turn_id"],
        "cost_usd": round(float(run["cost_usd"] or 0.0), 6),
        "started_at": run["started_at"],
        "finished_at": run["finished_at"],
        "time": f"{local_at:%a %d %b, %H:%M}",
        "retry_at": retry_at,
    }


def _avg_cost(runs: list[dict]) -> float | None:
    scheduled_priced = [
        float(run["cost_usd"]) for run in runs
        if not run["slot"].startswith("preview:")
        and run["state"] in ("sent", "nothing", "held", "failed", "blocked")
        and float(run["cost_usd"] or 0.0) > 0
    ][:5]
    sample = scheduled_priced or [
        float(run["cost_usd"]) for run in runs
        if run["slot"].startswith("preview:") and float(run["cost_usd"] or 0.0) > 0
    ][:5]
    if not sample:
        return None
    return round(sum(sample) / len(sample), 4)


def _next_schedule(
    job: dict, now: datetime, tz: ZoneInfo, today_run: dict | None, enabled_since: datetime | None,
) -> tuple[str | None, str | None, bool, bool, str | None]:
    """Compute next run label, ISO timestamp, whether moving later today waits for the next scheduled day,
    whether today's slot is already settled/active, and today's slot state."""
    today = now.astimezone(tz).date()
    today_matches = bool(job["days"] & (1 << today.weekday()))
    today_due = scheduled(today, job["at"], tz)
    today_slot_done = today_run is not None and today_run["state"] != "deferred"
    today_slot_state = today_run["state"] if today_slot_done else None
    if job["status"] != "active":
        return None, None, False, today_slot_done, today_slot_state

    since = datetime.fromisoformat(job["active_since"] or job["created_at"])
    if enabled_since is not None:
        since = max(since, enabled_since)

    waits_for_tomorrow = today_matches and today_slot_done and today_due > now
    next_due: datetime | None = None

    if today_matches and not today_slot_done:
        if today_run is not None and today_run["state"] == "deferred":
            if now - today_due < WINDOW and today_due >= since:
                next_due = datetime.fromisoformat(today_run["retry_at"]) if today_run.get("retry_at") else today_due
        elif today_due > now:
            next_due = today_due
        elif now - today_due < WINDOW and today_due >= since:
            next_due = today_due

    if next_due is None:
        for offset in range(1, 8):
            candidate = today + timedelta(days=offset)
            if job["days"] & (1 << candidate.weekday()):
                next_due = scheduled(candidate, job["at"], tz)
                break

    if next_due is None:
        return None, None, waits_for_tomorrow, today_slot_done, today_slot_state

    local_next = next_due.astimezone(tz)
    if local_next.date() == today:
        label = f"Today {local_next:%H:%M}"
    elif local_next.date() == today + timedelta(days=1):
        label = f"Tomorrow {local_next:%H:%M}"
    else:
        label = f"{local_next:%a %d %b, %H:%M}"
    return label, local_next.isoformat(timespec="seconds"), waits_for_tomorrow, today_slot_done, today_slot_state


async def _enabled_since(app: App) -> datetime | None:
    if app.scheduled._enabled_since is not None:
        return app.scheduled._enabled_since
    raw = await app.store.kv_get("jobs:enabled_since")
    return datetime.fromisoformat(raw) if raw else None


async def _outside_content(app: App, job: dict) -> str:
    """Whether the job's card said its words came from outside content ("read", "imported" or "held"), kept after approval."""
    if job["proposal_id"] is None:
        return ""
    card = await app.store.get_proposal(job["proposal_id"])
    try:
        mark = json.loads(card["body_json"]).get("outside_content") if card is not None else None
    except ValueError:
        return ""
    if not mark:
        return ""
    return mark if mark in ("imported", "held") else "read"


async def _jobs_page(app: App, focus: str | None = None) -> dict:
    tz = ZoneInfo(app.config.timezone)
    now = app.dispatch.now().astimezone(timezone.utc)
    now_local = now.astimezone(tz)
    today_iso = now_local.date().isoformat()
    habits = await asyncio.to_thread(read_habits, app.home)
    enabled_since = await _enabled_since(app)
    jobs_cfg = app.config.jobs
    rows = await app.store.list_jobs()
    spent_today = round(await app.scheduled.spent_today(), 6)
    search = app.search_client
    search_ok = search is not None and search.available
    jev_ok = app.jev is not None
    linked: str | None = None
    items: list[dict] = []
    active_count = 0

    for job in rows:
        if job["status"] == "active":
            active_count += 1
        if focus and job["public_id"] == focus:
            linked = job["public_id"]
        runs = await app.store.job_runs(job["id"], limit=RUNS_LIMIT)
        today_run = next((run for run in runs if run["slot"] == today_iso), None)
        if today_run is None:
            today_run = await app.store.job_run(job["id"], today_iso)
        last_scheduled = next((run for run in runs if not run["slot"].startswith("preview:")), None)
        next_run, next_run_iso, waits_for_tomorrow, today_slot_done, today_slot_state = _next_schedule(
            job, now, tz, today_run, enabled_since,
        )
        items.append({
            "id": job["public_id"],
            "title": job["title"],
            "instruction": job["instruction"],
            "queries": job["queries"],
            "days": job["days"],
            "at": job["at"],
            "status": job["status"],
            "paused_reason": job["paused_reason"],
            "failures": job["failures"],
            "source": job["source"],
            "outside_content": await _outside_content(app, job),
            "created_at": job["created_at"],
            "updated_at": job["updated_at"],
            "in_sleep": _in_sleep(job["at"], habits),
            "next_run": next_run,
            "next_run_iso": next_run_iso,
            "waits_for_tomorrow": waits_for_tomorrow,
            "today_slot_done": today_slot_done,
            "today_slot_state": today_slot_state,
            "avg_cost": _avg_cost(runs),
            "last_run": _run_view(last_scheduled, tz) if last_scheduled is not None else None,
        })

    return {
        "enabled": jobs_cfg.enabled,
        "timezone": app.config.timezone,
        "now_local_time": f"{now_local:%H:%M}",
        "now_weekday": now_local.weekday(),
        "setup": {"jev": jev_ok, "search": search_ok},
        "sleep": {"start": habits.sleep_start.strftime("%H:%M"), "end": habits.sleep_end.strftime("%H:%M")},
        "budget": {
            "day_usd": jobs_cfg.day_usd,
            "run_usd": jobs_cfg.run_usd,
            "active_limit": jobs_cfg.active_limit,
            "active_count": active_count,
            "spent_today": spent_today,
        },
        "jobs": items,
        "linked": linked,
    }


@router.get(PREFIX)
async def read_jobs(request: Request, id: str | None = None) -> dict:  # noqa: A002 (matches ?id= deep link)
    app = owner_app(request)
    focus = id if id and _JOB_ID_RE.fullmatch(id) else None
    return await _jobs_page(app, focus=focus)


@router.get(PREFIX + "/{job_id}/runs")
async def read_job_runs(request: Request, job_id: str) -> dict:
    app = owner_app(request)
    if not _JOB_ID_RE.fullmatch(job_id):
        raise HTTPException(404, "Job not found.")
    job = await app.store.get_job(job_id)
    if job is None:
        raise HTTPException(404, "Job not found.")
    tz = ZoneInfo(app.config.timezone)
    runs = await app.store.job_runs(job["id"], limit=RUNS_LIMIT)
    return {"job_id": job["public_id"], "runs": [_run_view(run, tz) for run in runs]}


@router.post(PREFIX + "/create")
async def create_job(request: Request) -> dict:
    app = owner_app(request)
    spec = await _input(request, JobSpec)
    try:
        created = await app.scheduled.create(spec, source="dashboard")
    except ValueError as error:
        raise HTTPException(409, str(error)) from None
    await owner.record_event(app, f"Created scheduled job #{created['public_id']} ({created['title']}).")
    return {
        "ok": True,
        "message": f"Created job “{created['title']}”.",
        "job_id": created["public_id"],
        **await _jobs_page(app, focus=created["public_id"]),
    }


@router.post(PREFIX + "/update")
async def update_job(request: Request) -> dict:
    app = owner_app(request)
    edit = await _input(request, JobUpdate)
    existing = await app.store.get_job(edit.id)
    if existing is None:
        raise HTTPException(404, "Job not found.")
    spec = JobSpec.model_validate(edit.model_dump(exclude={"id", "expected"}))
    try:
        changed = await app.scheduled.update(edit.id, edit.expected, spec)
    except ValueError as error:
        raise HTTPException(409, str(error)) from None
    if not changed:
        if await app.store.get_job(edit.id) is None:
            raise HTTPException(404, "Job not found.")
        raise HTTPException(409, STALE_MESSAGE)
    page = await _jobs_page(app, focus=edit.id)
    saved_job = next((item for item in page["jobs"] if item["id"] == edit.id), None)
    message = f"Saved “{spec.title}”."
    if saved_job and saved_job["waits_for_tomorrow"]:
        message += " Today's slot already ran, so the new time starts on the next scheduled day."
    return {"ok": True, "message": message, **page}


@router.post(PREFIX + "/pause")
async def pause_job(request: Request) -> dict:
    app = owner_app(request)
    action = await _input(request, JobRevision)
    job = await app.store.get_job(action.id)
    if job is None:
        raise HTTPException(404, "Job not found.")
    if job["status"] == "paused":
        return {"ok": False, "message": f"“{job['title']}” is already paused.", **await _jobs_page(app)}
    changed = await app.scheduled.pause(action.id, action.expected)
    if not changed:
        raise HTTPException(409, STALE_MESSAGE)
    return {"ok": True, "message": f"Paused “{job['title']}”.", **await _jobs_page(app)}


@router.post(PREFIX + "/resume")
async def resume_job(request: Request) -> dict:
    app = owner_app(request)
    action = await _input(request, JobRevision)
    job = await app.store.get_job(action.id)
    if job is None:
        raise HTTPException(404, "Job not found.")
    if job["status"] == "active":
        return {"ok": False, "message": f"“{job['title']}” is already active.", **await _jobs_page(app)}
    try:
        changed = await app.scheduled.resume(action.id, action.expected)
    except ValueError as error:
        raise HTTPException(409, str(error)) from None
    if not changed:
        raise HTTPException(409, STALE_MESSAGE)
    return {"ok": True, "message": f"Resumed “{job['title']}”.", **await _jobs_page(app)}


@router.post(PREFIX + "/delete")
async def delete_job(request: Request) -> dict:
    app = owner_app(request)
    remove = await _input(request, JobRevision)
    ok, message = await app.scheduled.delete(remove.id, remove.expected)
    if not ok:
        raise HTTPException(404 if "not found" in message.lower() else 409, message)
    return {"ok": True, "message": message, **await _jobs_page(app)}


@router.post(PREFIX + "/preview")
async def preview_job(request: Request) -> dict:
    app = owner_app(request)
    action = await _input(request, JobRevision)
    job = await app.store.get_job(action.id)
    if job is None:
        raise HTTPException(404, "Job not found.")
    if job["updated_at"] != action.expected:
        raise HTTPException(409, STALE_MESSAGE)
    result = await app.scheduled.preview(action.id, expected=action.expected)
    if result["state"] == "stale":
        raise HTTPException(409, STALE_MESSAGE)
    return {
        "ok": result["state"] == "preview",
        "state": result["state"],
        "text": result["text"],
        "cost": round(float(result["cost"] or 0.0), 6),
        "detail": shown_detail(result["detail"]),
        **await _jobs_page(app),
    }
