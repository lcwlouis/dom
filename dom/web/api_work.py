"""JSON API for the Work destination: the desk, Dom's own work and skills, reminders and briefs.

Every read and check lives in dom/web/desktop.py and dom/web/shared.py: the same store, worker and owner
functions, so a delete still needs the row's stamp or hash, a stopped computer stays stopped while a task runs, and
a skill name is validated. Every POST sits in JSON_POSTS, so it needs the dashboard's auth, a same-origin Origin and a
JSON body. Each write answers `{ok, message, ...fresh page data}` so the page never shows stale rows.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import date as Date, datetime
from typing import Literal

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator

from dom import projects, skills
from dom.briefs import list_briefs, markdown_blocks
from dom.owner_time import day_label
from dom.reminders import IMPORTANCE, REPEATS, NoSuchLocalTime, PastReminderTime, TooManyReminders
from dom.store.proposals import ReminderKeyReused
from dom.telegram import owner
from dom.desktop import inspect_events, inspection
from dom.desktop.receipts import describe_task
from dom.desktop.receipts import shown_status
from dom.desktop.worker import ACTIVE as DESKTOP_ACTIVE
from dom.web.desktop import _context, _lane, resume_handoff, run_computer_action
from dom.web.model_settings import _input
from dom.web.shared import PublicRef, _own_work, _reminders, _skills, linked_ref, owner_app, own_work_file, ref_key

log = logging.getLogger(__name__)
router = APIRouter()
PREFIX = "/api/work"
JSON_POSTS = {
    f"{PREFIX}/desk/computer", f"{PREFIX}/desk/done", f"{PREFIX}/desk/delete", f"{PREFIX}/desk/cancel",
    f"{PREFIX}/own/cancel", f"{PREFIX}/own/delete", f"{PREFIX}/skills/action",
    f"{PREFIX}/reminders/cancel", f"{PREFIX}/reminders/delete", f"{PREFIX}/reminders/bulk",
    f"{PREFIX}/reminders/reinstate", f"{PREFIX}/reminders/create",
}
MAX_BULK = 100
MAX_REMINDER_TEXT = 1000
MIN_KEY = 16  # a form's own random key; anything shorter could collide with another submit
SHOWN_RESULT = 4000  # a task's result and error are short by construction; this only bounds a hostile row


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Computer(Strict):
    action: Literal["start", "stop"]
    container: str = Field(default="", max_length=64)


class Done(Strict):
    task_id: PublicRef
    steps: int = Field(ge=0, lt=2**31)


class Remove(Strict):
    id: PublicRef
    expected: str = Field(max_length=64)


class Cancel(Strict):
    id: PublicRef


class CancelReminder(Cancel):
    expected: str | None = Field(default=None, min_length=1, max_length=64)


class Reinstate(Remove):
    when: str = Field(default="", max_length=40)  # a new local time, for a one-off whose own has passed


class NewReminder(Strict):
    """A reminder as the dashboard's form describes it. `preview` checks it and shows the first time it will fire,
    saving nothing; saving needs `key`, which the form makes once and repeats on every retry of the same submit."""
    text: str = Field(min_length=1, max_length=MAX_REMINDER_TEXT)
    date: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")  # YYYY-MM-DD, exactly: nothing is read as a date that was not typed as one
    time: str = Field(pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")  # HH:MM, exactly: no seconds and no offset to drop
    timezone: str = Field(default="", max_length=64)  # an IANA name; empty is the owner's own
    repeat: Literal[*REPEATS] = ""
    importance: Literal[*IMPORTANCE] = "normal"
    key: str = Field(default="", max_length=64, pattern=r"^[A-Za-z0-9_-]*$")
    preview: bool = False

    @field_validator("date")
    @classmethod
    def _real_date(cls, value: str) -> str:
        Date.fromisoformat(value)
        return value


class Bulk(Strict):
    """Several reminders at once, after one confirm. Each item names its row's created-at stamp, as a single one does."""
    action: Literal["cancel", "delete", "reinstate"]
    items: list[Remove] = Field(min_length=1, max_length=MAX_BULK)


class SkillAction(Strict):
    name: str = Field(max_length=64)
    action: Literal["retire", "restore", "delete"]
    expected: str = Field(default="", max_length=128)  # the skill's hash, for delete


def _status(message: str) -> int:
    """A missing row is a 404, any other refusal a 409."""
    return 404 if "not found" in message else 409


def _short(text: str | None) -> str:
    return (text or "")[:SHOWN_RESULT]


# --- desk -------------------------------------------------------------------------------------------------------


def _receipt_fields(row: dict) -> dict:
    """Keep the final checks separate from the worker's last activity event."""
    receipt = projects.receipt_of(row) if row.get("project") else None
    if receipt is None:
        return {"receipt_lines": []}
    checks = []
    tests = receipt.get("tests")
    if isinstance(tests, dict):
        if tests.get("timed_out"):
            checks.append("Tests timed out")
        elif tests.get("exit") is not None:
            checks.append("Tests passed" if projects.tests_pass(receipt) else "Tests failed")
        else:
            checks.append("Tests unavailable")
    plugin = receipt.get("plugin")
    acceptance = plugin.get("acceptance") if isinstance(plugin, dict) else None
    if isinstance(acceptance, dict):
        result = acceptance.get("result")
        if result in ("passed", "failed", "skipped", "unverified"):
            checks.append(f"Acceptance {result}")
        ran = acceptance.get("ran")
        if result == "passed" and isinstance(ran, list) and "record_order" in ran:
            checks.append("List order verified")
    safe_receipt = {key: value for key, value in receipt.items() if key != "manifest"}
    return {"receipt_lines": projects.receipt_lines(safe_receipt, names=False), "final_checks": checks}


async def _inspect_payload(app, row: dict, *, requested_attempt: int | None = None) -> dict:
    active_attempt = int(row.get("attempt") or 1)
    target_attempt = requested_attempt if (requested_attempt is not None and requested_attempt >= 1) else active_attempt
    observations = (
        await inspect_events.recent(app.store, row["id"], target_attempt, chat_id=app.owner_id)
        if app.owner_id is not None else []
    )
    summary = inspect_events.build_inspect_summary(
        observations, attempt=target_attempt, now=app.dispatch.now(),
    )
    summary["changes"] = inspect_events.draft_changes(observations) if row.get("project") or row.get("build_json") else []
    summary["prior_failures"] = (
        await inspect_events.prior_failures(app.store, app.owner_id, row["id"], target_attempt)
        if target_attempt <= active_attempt else []
    )
    if row.get("revisions_json") and row["revisions_json"] != "[]":
        summary["revisions"] = [item for item in describe_task(row, app.config).get("revisions", [])
                                if item["attempt"] == target_attempt]
    summary["active_attempt"] = active_attempt
    summary["is_active_attempt"] = target_attempt == active_attempt
    return summary


def _headless(row: dict) -> bool:
    return (projects.build_snapshot(row) or {}).get("engine") == projects.SUBSCRIPTION


def _task(row: dict | None, *, inspect_payload: dict | None = None) -> dict | None:
    if row is None:
        return None
    return {
        **{key: row[key] for key in ("status", "steps", "brief", "error", "created_at")},
        "id": row["public_id"],
        "attempt": int(row.get("attempt") or 1),
        "container": row.get("container") or "default",
        "started_at": row.get("started_at"),
        "project": row.get("project"),
        "is_build": bool(row.get("project") or row.get("build_json")),
        "headless": _headless(row),
        **_budget(row),
        **_guest(row),
        **({"inspect": inspect_payload} if inspect_payload is not None else {}),
    }


def _guest(row: dict) -> dict:
    """Who a task was for, when a group or a friend asked for it (and the owner allowed it); empty for the owner's own."""
    return {"guest_chat": row.get("guest_chat_title") or "", "guest_asker": row.get("guest_asker") or ""} if row.get("guest_chat_id") is not None else {}


def _budget(row: dict) -> dict:
    """The step budget a task started with (None on tasks older than v0.8.3), the steps added since, and how many of
    those it added by itself."""
    budget = row.get("steps_budget")
    extra = row.get("extra_steps") or 0
    return {
        "steps_budget": budget, "extra_steps": extra,
        "auto_extra_steps": row.get("auto_extra_steps") or 0,
        "total_steps_budget": (budget + extra) if budget is not None else None,
    }


async def _desk(app, lane, focus: int | None = None, *, attempt: int | None = None) -> dict:
    """The desk's page data. `focus` is a task a link names (a Telegram notice's ?task=): an older one than the
    history holds is added to it, so the page can open it; one that is gone, or still active, adds nothing."""
    state = await _context(app, lane)
    history = state["history"]["rows"]  # _context already read it
    active_row = state["task"]
    if focus is not None and (not active_row or active_row["id"] != focus) and all(row["id"] != focus for row in history):
        row = await app.store.get_desktop_task(app.owner_id, focus) if app.owner_id is not None else None
        if row is not None and row["status"] not in DESKTOP_ACTIVE:
            history = [*history, {**row, "finished_local": ""}]
    active_inspect = await _inspect_payload(app, active_row) if active_row is not None else None
    focused_inspect = None
    if (
        focus is not None
        and attempt is not None
        and active_row is not None
        and active_row["id"] == focus
        and attempt != int(active_row.get("attempt") or 1)
    ):
        focused_inspect = await _inspect_payload(app, active_row, requested_attempt=attempt)
    focus_history_inspect = None
    if focus is not None and (active_row is None or active_row["id"] != focus):
        focused_row = next((row for row in history if row["id"] == focus), None)
        if focused_row is not None:
            focus_history_inspect = await _inspect_payload(app, focused_row, requested_attempt=attempt)
    return {
        "linked": await linked_ref(app, "d", focus),
        "focused_inspect": focused_inspect,
        "enabled": state["enabled"],
        "status": state["status"],
        "startup": state["startup"],
        "container": state["container"],
        "on_this_machine": state["local"],
        "error": state["error"],
        "handoff_host": state["handoff_host"],
        "task": _task(active_row, inspect_payload=active_inspect),
        "viewer": f"/desktop/vnc/index.html{state['q']}" if state["enabled"] else "",
        "containers": [{
            "name": item["name"], "host": item["host"], "status": item["status"], "state": item["state"],
            "tone": item["tone"], "detail": item["detail"], "selected": item["selected"],
            "task": None if item["task"] is None else {
                "id": item["task"]["public_id"],
                "status": item["task"]["status"],
                "attempt": int(item["task"].get("attempt") or 1),
                "brief": item["task"]["brief"],
            },
        } for item in state["containers"]],
        "hosts": [{
            "name": host["name"], "running": host["running"], "max_containers": host["max_containers"], "memory_floor": host["memory_floor"],
        } for host in state["hosts"]],
        "history": [{
            "id": row["public_id"], "status": shown_status(row), "container": row["container"], "steps": row["steps"],
            "attempt": int(row.get("attempt") or 1), "project": row.get("project"),
            "is_build": bool(row.get("project") or row.get("build_json")),
            "headless": _headless(row),
            **_receipt_fields(row),
            **_budget(row), **_guest(row), "brief": row["brief"], "result": _short(row.get("result")), "error": _short(row.get("error")),
            "finished": row["finished_local"], "created_at": row["created_at"],
            "finished_at": row.get("finished_at"),
            **({"inspect": focus_history_inspect} if focus_history_inspect is not None and row["id"] == focus else {}),
        } for row in history],
    }


@router.get(PREFIX + "/desk")
async def read_desk(
    request: Request,
    container: str = "",
    task: PublicRef | None = None,
    attempt: int | None = Query(default=None, ge=1, lt=2**31),
    screen: bool = False,
    screen_key: str | None = Query(default=None, pattern="^[0-9a-f]{32}$"),
) -> dict:
    app = owner_app(request)
    focus = await ref_key(app, "d", task)
    if not container and focus is not None and app.owner_id is not None and app.desktop_worker is not None:
        focus_row = await app.store.get_desktop_task(app.owner_id, focus)
        if (
            focus_row is not None
            and focus_row["status"] in DESKTOP_ACTIVE
            and focus_row["container"] in app.desktop_worker.lanes
        ):
            container = focus_row["container"]
    desk = await _desk(app, _lane(app, container), focus, attempt=attempt)
    active = desk["task"]
    if (screen and focus is not None and app.owner_id is not None and active and active["status"] == "running"
            and active["attempt"] == attempt and not active["headless"]):
        shot = await inspection.read_screen(app, focus, attempt, public_id=active["id"], seen=screen_key)
        if shot:
            desk["screen"] = {**shot, "taskId": active["id"], "attempt": attempt}
    return desk


@router.post(PREFIX + "/desk/computer")
async def desk_computer(request: Request) -> dict:
    app = owner_app(request)
    update = await _input(request, Computer)
    lane = _lane(app, update.container)
    if lane is None:
        raise HTTPException(409, "The desktop is off.")
    message = await run_computer_action(app, lane, update.action)
    ok = message in ("Computer ready.", "Stopping the computer.")
    return {"ok": ok, "message": message, **await _desk(app, lane)}


@router.post(PREFIX + "/desk/done")
async def desk_done(request: Request) -> dict:
    app = owner_app(request)
    update = await _input(request, Done)
    message, lane = await resume_handoff(app, await ref_key(app, "d", update.task_id), update.steps)
    return {"ok": message == "Task resumed.", "message": message, **await _desk(app, lane)}


@router.post(PREFIX + "/desk/cancel")
async def desk_cancel(request: Request) -> dict:
    """Stop an active desktop task, as the Telegram card's Cancel does: the worker records it and reports to Dom."""
    app = owner_app(request)
    update = await _input(request, Cancel)
    if app.desktop_worker is None or app.owner_id is None:
        raise HTTPException(409, "The desktop is off.")
    key = await ref_key(app, "d", update.id)
    cancelled = await app.desktop_worker.cancel(app.owner_id, key)
    ref = await app.store.public_id("d", key)  # a number from an old tab never comes back as one
    message = f"Cancelled desktop task #{ref}." if cancelled else f"Desktop task #{ref} had already finished."
    return {"ok": cancelled, "message": message, **await _desk(app, _lane(app, ""))}


@router.post(PREFIX + "/desk/delete")
async def desk_delete(request: Request) -> dict:
    app = owner_app(request)
    update = await _input(request, Remove)
    ok, message = await owner.delete_desktop_task(app, await ref_key(app, "d", update.id), update.expected)
    if not ok:
        raise HTTPException(_status(message), message)
    return {"ok": True, "message": message, **await _desk(app, _lane(app, ""))}


# --- own work and skills ----------------------------------------------------------------------------------------


async def _own(app, focus: int | None = None, *, skills: bool = True) -> dict:
    state = await _own_work(app, focus=focus)
    settings = state["settings"]
    guard = state["guard"]
    return {
        "linked": await linked_ref(app, "s", focus),
        "enabled": settings.enabled,
        "active": state["active"],
        "delay_hours": settings.delay_hours,
        "guard": None if guard is None else {"ok": bool(guard.get("ok")), "detail": str(guard.get("detail", "")), "at": guard["at_local"]},
        "tasks": [{
            "id": row["public_id"], "goal": row["goal"], "why": row["why"], "status": shown_status(row), "tools": row["tools"],
            "sites": row["sites"], "minutes": row["minutes"], "steps_budget": row["steps_budget"], "steps": row["steps"],
            "announced": row["announced_local"], "starts": row["not_before_local"], "finished": row["finished_local"],
            "result": _short(row.get("result")), "error": _short(row.get("error")), "files": row["files"],
            "announced_at": row["announced_at"], "finished_at": row.get("finished_at"), "build": row["build"],
        } for row in state["rows"]],
        "skills": [{key: skill[key] for key in ("name", "description", "body", "hash", "retired")}
                   for skill in (await _skills(app))["rows"]] if skills else [],
    }


@router.get(PREFIX + "/own")
async def read_own(request: Request, own: PublicRef | None = None, skills: bool = True) -> dict:
    app = owner_app(request)
    return await _own(app, await ref_key(app, "s", own), skills=skills)


@router.get(PREFIX + "/own/{ref}/files/{name}")
async def own_file(request: Request, ref: PublicRef, name: str):
    return await own_work_file(request, ref, name)


@router.post(PREFIX + "/own/cancel")
async def cancel_own(request: Request) -> dict:
    app = owner_app(request)
    update = await _input(request, Cancel)
    key = await ref_key(app, "s", update.id)
    cancelled = await app.self_work.cancel(key)
    ref = await app.store.public_id("s", key)
    message = f"Cancelled task #{ref}." if cancelled else f"Task #{ref} had already finished."
    return {"ok": cancelled, "message": message, **await _own(app)}


@router.post(PREFIX + "/own/delete")
async def delete_own(request: Request) -> dict:
    app = owner_app(request)
    update = await _input(request, Remove)
    ok, message = await app.self_work.delete(await ref_key(app, "s", update.id), update.expected)
    if not ok:
        raise HTTPException(_status(message), message)
    return {"ok": True, "message": message, **await _own(app)}


@router.post(PREFIX + "/skills/action")
async def skill_action(request: Request) -> dict:
    app = owner_app(request)
    update = await _input(request, SkillAction)
    try:
        skills._validate_name(update.name)
    except ValueError:
        raise HTTPException(404, "Skill not found.") from None
    if update.action == "delete":
        ok, message = await owner.delete_skill(app, update.name, update.expected)
    else:
        handler = {"retire": owner.retire_skill, "restore": owner.restore_skill}[update.action]
        ok, message = await handler(app, update.name)
    if not ok:
        raise HTTPException(_status(message), message)
    return {"ok": True, "message": message, **await _own(app)}


# --- reminders --------------------------------------------------------------------------------------------------


HISTORY_SHOWN = 50  # done and cancelled reminders listed after every active one


async def _reminder_rows(app, focus: int | None = None) -> dict:
    """The reminders the page lists: every active one, then the newest done and cancelled ones, with `total` so the
    page can say when history is cut. `needs_time`: a settled one-off whose time has passed, which comes back only
    with a new time."""
    now = app.dispatch.now()
    limit = len(await app.dispatch.reminders.active()) + HISTORY_SHOWN  # the list puts active ones first
    total = await app.store.count_reminders(app.owner_id) if app.owner_id is not None else 0
    return {"timezone": app.config.timezone, "now": now.isoformat(),
            "linked": await linked_ref(app, "r", focus), "total": total, "reminders": [{
        "id": row["public_id"], "due": row["due_local"], "due_at": row["due_at_local"],
        "importance": row["importance"], "repeat": row["repeat"],
        "status": row["status"], "undeliverable": bool(row["undeliverable"]), "text": row["text"],
        "created_at": row["created_at"],
        "needs_time": row["status"] != "active" and not row["repeat"] and datetime.fromisoformat(row["due_at"]) <= now,
    } for row in (await _reminders(app, focus=focus, limit=limit))["rows"]]}


@router.get(PREFIX + "/reminders")
async def read_reminders(request: Request, id: PublicRef | None = None) -> dict:  # noqa: A002 (the link's ?id=)
    app = owner_app(request)
    return await _reminder_rows(app, await ref_key(app, "r", id))


def _refused(exc: ValueError, new: NewReminder, zone: str) -> HTTPException:
    """What the owner reads when a reminder can't be made: Dom's remind tool refuses for the same reasons."""
    if isinstance(exc, PastReminderTime):
        return HTTPException(422, "That day has already gone. Pick today or a later date." if exc.earlier_day
                             else "That time has already passed. Pick a time later than now.")
    if isinstance(exc, NoSuchLocalTime):
        return HTTPException(422, f"{new.time} doesn't exist on {Date.fromisoformat(new.date):%d %b %Y} in {zone}: the clocks skip it. "
                                  "Pick a time just before or after.")
    return HTTPException(409 if isinstance(exc, TooManyReminders) else 422, str(exc))


@router.post(PREFIX + "/reminders/create")
async def create_reminder(request: Request) -> dict:
    """Preview or create a reminder through the same `Reminders.plan` and `schedule` the remind tool uses, so it is
    stored, fired, listed, edited and deleted as one made in Telegram. A repeated `key` gives back the first one."""
    app = owner_app(request)
    new = await _input(request, NewReminder)
    reminders = app.dispatch.reminders
    if not new.preview and len(new.key) < MIN_KEY:
        raise HTTPException(422, "A key of at least 16 characters is needed to save a reminder.")
    when, zone, tz = f"{new.date}T{new.time}", new.timezone, None
    try:
        tz = reminders.zone(zone)
        if not new.preview and (
            made := await reminders.made_with(new.key, when, new.text, new.importance, new.repeat, zone)
        ) is not None:
            return await _made(app, made, tz, created=False)  # a retry, whatever the clock says now
        if await reminders.holds(new.text):
            raise HTTPException(422, "This reads like an instruction for Dom, and a reminder is sent word for word. "
                                     "Write it as a note to yourself.")
        if new.preview:
            _, due, _ = reminders.plan(when, new.text, new.importance, new.repeat, zone)
        else:
            made, due, created = await reminders.place(
                when, new.text, new.importance, new.repeat, zone=zone, key=new.key)
    except ReminderKeyReused:
        raise HTTPException(409, "This form was already used for a different reminder. Start a new one.") from None
    except ValueError as exc:
        raise _refused(exc, new, getattr(tz, "key", zone)) from None
    if not new.preview:
        return await _made(app, made, tz, created=created)
    local = due.astimezone(tz)
    notes = ["That time happens twice when the clocks go back. Dom will use the first."] if reminders.is_ambiguous(when, tz) else []
    return {
        "ok": True, "preview": True, "message": f"Dom will remind you {day_label(local, clock=True)}.",
        "text": new.text.strip(), "importance": new.importance, "repeat": new.repeat, "timezone": tz.key,
        "next": local.isoformat(), "day": day_label(local, clock=True), "notes": notes,
    }


async def _made(app, reminder_id: int, tz, *, created: bool) -> dict:
    """The answer for a reminder a key names: new, or the one a retry already made. It is shown as the list shows
    it, with its next time in the zone the form picked."""
    row = await app.store.get_reminder(app.owner_id, reminder_id)
    if row is None:
        raise HTTPException(409, "That reminder was set already and has since been deleted. Start a new one.")
    due = datetime.fromisoformat(row["due_at"]).astimezone(tz)
    return {
        "ok": True, "preview": False, "created": created,
        "message": f"Reminder set for {day_label(due, clock=True)}." if created else "That reminder was set already.",
        "reminder": {**app.dispatch.reminders.describe(row), "created_at": row["created_at"], "next": due.isoformat(),
                     "timezone": tz.key},
        **await _reminder_rows(app),
    }


@router.post(PREFIX + "/reminders/cancel")
async def cancel_reminder(request: Request) -> dict:
    app = owner_app(request)
    update = await _input(request, CancelReminder)
    key = await ref_key(app, "r", update.id)
    changed = await app.dispatch.reminders.cancel(key, update.expected)
    ref = await app.store.public_id("r", key)
    message = f"Cancelled reminder #{ref}." if changed else f"Reminder #{ref} is no longer active."
    if not changed and update.expected:
        message = "This reminder changed or is no longer active. Review the refreshed list."
    return {"ok": bool(changed), "message": message, **await _reminder_rows(app)}


@router.post(PREFIX + "/reminders/delete")
async def delete_reminder(request: Request) -> dict:
    app = owner_app(request)
    update = await _input(request, Remove)
    ok, message = await app.dispatch.reminders.delete(await ref_key(app, "r", update.id), update.expected)
    if not ok:
        raise HTTPException(_status(message), message)
    return {"ok": True, "message": message, **await _reminder_rows(app)}


@router.post(PREFIX + "/reminders/reinstate")
async def reinstate_reminder(request: Request) -> dict:
    app = owner_app(request)
    update = await _input(request, Reinstate)
    ok, message = await app.dispatch.reminders.reinstate(await ref_key(app, "r", update.id), update.expected, update.when)
    if not ok:
        raise HTTPException(_status(message), message)
    return {"ok": True, "message": message, **await _reminder_rows(app)}


@router.post(PREFIX + "/reminders/bulk")
async def bulk_reminders(request: Request) -> dict:
    """Cancel, reinstate or delete the selected reminders one by one, as their single routes do; one that cannot be
    (gone, changed, being delivered, a one-off past its time) is reported and the rest still go ahead."""
    app = owner_app(request)
    update = await _input(request, Bulk)
    reminders = app.dispatch.reminders
    stamps = {}
    for item in update.items:
        reminder_id = await ref_key(app, "r", item.id)
        # Old numeric links and public IDs can name the same row. Keep each missing ref distinct.
        stamps[reminder_id or item.id] = (reminder_id, item.id, item.expected)
    failed: list[str] = []
    for reminder_id, ref, expected in stamps.values():
        if update.action == "cancel":
            if not await reminders.cancel(reminder_id, expected):
                failed.append(f"Reminder #{ref} is no longer active or has changed.")
            continue
        ok, message = await (reminders.delete if update.action == "delete" else reminders.reinstate)(reminder_id, expected)
        if not ok:
            failed.append(f"Reminder #{ref}: {message}" if update.action == "reinstate" else message)
    done = len(stamps) - len(failed)
    verb = {"cancel": "Cancelled", "delete": "Deleted", "reinstate": "Reinstated"}[update.action]
    message = f"{verb} {done} of {len(stamps)} reminders." + (" " + " ".join(failed) if failed else "")
    if not failed:
        message = f"{verb} {done} reminder{'' if done == 1 else 's'}."
    return {"ok": not failed, "message": message, **await _reminder_rows(app)}


# --- briefs -----------------------------------------------------------------------------------------------------


@router.get(PREFIX + "/briefs")
async def read_briefs(request: Request) -> dict:
    app = owner_app(request)
    try:
        briefs = await asyncio.to_thread(list_briefs, app.home)
    except (OSError, ValueError, RuntimeError):
        log.exception("could not read the briefs folder")
        raise HTTPException(500, "Could not read the briefs folder.") from None
    return {"briefs": [{
        "filename": brief.filename, "title": brief.title, "markdown": brief.markdown,
        "blocks": [
            {"kind": kind, "lines": lines, "language": language} for kind, lines, language in markdown_blocks(brief.markdown)
        ],
    } for brief in briefs]}
