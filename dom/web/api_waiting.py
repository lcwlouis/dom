"""JSON API for the "Waiting for you" page: every pending proposal, chat approval and import, and the settled ones.

Approve all takes the ids on screen and approves only memory edits and facts. Every read and decision lives in dom/web/shared.py: the same proposals store decides, a
stranger's chat is approved or ignored through dom.telegram.owner, an import is decided in batches, and a settled
proposal is deleted only with its created-at stamp. Every POST sits in JSON_POSTS, so it needs the dashboard's auth, a
same-origin Origin and a JSON body. Each write answers `{ok, message, ...fresh page data}`; the page filter
(kind, source) rides along so the answer keeps it. Only what the page shows leaves here.
"""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from dom.desktop import inspect_events
from dom.plugins.manifest import NETWORK_NOTICE
from dom.plugins.trial import STORAGE_NOTICE, test_run_detail
from dom.presence import read_habits
from dom.proposals import (
    APPROVE_ALL_KINDS,
    APPROVE_ALL_MAX,
    MEMORY_FILES,
    desktop_task_detail,
    opener_leak_line,
    opener_leak_status,
    soul_edit_lines,
)
from dom.public_id import GONE
from dom.reminders import reminder_proposal_view
from dom.scheduled import in_sleep_hours, schedule_label
from dom.telegram import owner
from dom.web.model_settings import _input
from dom.web.shared import WHO, PublicRef, ReviewRef, _proposals, decide_import_batch, linked_ref, owner_app, ref_key, source_label

router = APIRouter()
PREFIX = "/api/waiting"
JSON_POSTS = {
    f"{PREFIX}/decide", f"{PREFIX}/approve-all", f"{PREFIX}/chat", f"{PREFIX}/import", f"{PREFIX}/delete", f"{PREFIX}/cancel-send",
    f"{PREFIX}/job/edit", f"{PREFIX}/job/preview", f"{PREFIX}/reminder/to-job",
}
ID = Field(gt=0, lt=2**63)  # a pending send's number (not a proposal's: proposals are named by public ids)
KINDS = (
    "soul_edit", "skill", "plugin", "memory_fact", "memory_edit", "lan_address", "cross_chat", "chat_approval",
    "activity_draft", "activity_level", "reminder", "desktop_task", "job",
)


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Filtered(Strict):
    kind: str = Field(default="", max_length=40)
    source: str = Field(default="", max_length=80)


class Decide(Filtered):
    id: PublicRef
    decision: Literal["approve", "reject"]
    revision: ReviewRef | None = None  # the card's, as shown; none (a page from before revisions) means review again


class ApproveAll(Filtered):
    ids: list[PublicRef] = Field(min_length=1, max_length=APPROVE_ALL_MAX)  # the proposals on screen; anything newer is left alone
    revisions: dict[PublicRef, ReviewRef] = Field(default_factory=dict, max_length=APPROVE_ALL_MAX)  # each one's, as shown


class ChatDecision(Filtered):
    chat_id: int = Field(gt=-(2**63), lt=2**63)
    decision: Literal["approve", "ignore"]


class ImportDecision(Filtered):
    id: PublicRef
    decision: Literal["selected", "all", "reject"]
    selected: list[PublicRef] = Field(default_factory=list, max_length=1000)
    revisions: dict[PublicRef, ReviewRef] = Field(default_factory=dict, max_length=1000)  # each fact's, as shown


class CancelSend(Filtered):
    id: int = ID  # the pending send's number (not its proposal's)


class Delete(Filtered):
    id: PublicRef
    expected: str = Field(max_length=64)  # the settled proposal's created-at stamp


class JobEdit(Filtered):
    id: PublicRef
    title: str = Field(max_length=120)
    instruction: str = Field(max_length=2000)
    queries: list[str] = Field(default_factory=list, max_length=2)
    days: int = Field(ge=0, le=127)
    at: str = Field(max_length=16)


class JobPreview(Filtered):
    id: PublicRef


class ReminderToJob(Filtered):
    id: PublicRef


def _trial(result: dict | None) -> dict | None:
    if not result:
        return None
    return {
        "label": result["label"], "elapsed_ms": result["elapsed_ms"],
        "failed": bool(result["error"]), "detail": test_run_detail(result),
    }


def _card(app, row: dict, *, sleep_start, sleep_end) -> dict:
    """One pending proposal: its label and title, and the part of its body that kind shows."""
    body, kind = row["body"], row["kind"]
    card = {
        "type": "proposal", "id": row["public_id"], "kind": kind, "label": row["label"], "title": row["title"],
        "revision": row["revision"],  # sent back with a decision, so only this version can be approved
    }
    if kind == "soul_edit":
        card["diff"] = soul_edit_lines(body)
    elif kind == "skill":
        card |= {"description": body["description"], "text": body["body"], "diff": row.get("changes", [])}
    elif kind == "plugin":
        card |= {
            "description": body["description"], "network": bool(body.get("network")), "storage": bool(body.get("storage")),
            "test_run": _trial(body.get("test_run")), "review": row["review_path"],
        }
    elif kind == "lan_address":
        card |= {
            "old": body["old"], "new": body["new"], "address_name": body.get("name") or "",
            "places": body.get("places") or [], "macs": body.get("macs") or [],
        }
    elif kind == "cross_chat":
        card |= {"text": body["text"], "reason": body["reason"], "leak_score": body.get("leak_score")}
        if isinstance(body.get("opener"), dict):  # an opener Dom asks about (K2): its leak check ran when it was written
            card["opener"] = {"leak": opener_leak_line(body), "leak_status": opener_leak_status(body)}
    elif kind == "desktop_task":
        card["text"] = desktop_task_detail(body)
    elif kind == "memory_edit":
        card |= {"file": body["file"], "diff": row.get("changes", [])}
    elif kind == "activity_draft":
        card |= {"text": f"The owner {body.get('predicate', '')}", "family": body.get("family", ""),
                 "entry_id": body.get("entry_id"), "rev": body.get("rev", 0), "new_family": bool(body.get("new_family"))}
    elif kind == "activity_level":
        card |= {"text": f"The owner {body.get('predicate', '')}", "chat_id": body.get("chat_id"),
                 "entry_id": body.get("entry_id")}
    elif kind == "reminder":
        card |= reminder_proposal_view(body, jobs_enabled=app.config.jobs.enabled)
    elif kind == "job":
        days = int(body.get("days") or 0)
        queries = list(body.get("queries") or [])
        at = str(body.get("at") or "09:00")
        setup_issue = app.scheduled.setup_issue(queries)
        unavailable = ""
        if not app.config.jobs.enabled:
            unavailable = "Turn on scheduled jobs in Settings to run this."
        elif days <= 0:
            unavailable = "Pick at least one day before approving."
        elif setup_issue:
            unavailable = setup_issue
        preview = body.get("preview")
        cost = preview.get("cost") if isinstance(preview, dict) and preview.get("state") in ("preview", "nothing", "held") else None
        card |= {
            "instruction": str(body.get("instruction") or ""),
            "queries": queries,
            "days": days,
            "at": at,
            "schedule": schedule_label(days, at),
            "can_approve": not unavailable,
            "unavailable": unavailable,
            "jobs_enabled": app.config.jobs.enabled,
            "in_sleep_hours": in_sleep_hours(at, sleep_start, sleep_end),
            "estimated_cost": cost,
            "preview": preview if isinstance(preview, dict) else None,
        }
    else:
        card["text"] = f"{body.get('file', '')}: {body.get('text', '')}"
        if kind == "memory_fact":
            # The note's path, as a memory edit names it, so the page groups edits and facts to one note together.
            card["file"] = MEMORY_FILES.get(body.get("file", ""), body.get("file", ""))
    return card


async def _view(app, kind: str = "", source: str = "", linked: int | None = None) -> dict:
    data = await _proposals(app, kind, source, linked)
    queue = data["queue"]
    habits = read_habits(app.home)
    sleep_start, sleep_end = habits.sleep_start, habits.sleep_end
    cards = [
        {"type": "import", "id": card["id"], "service": card["service"],
         "facts": [{"id": fact["public_id"], "text": fact["body"]["text"], "revision": fact["revision"]} for fact in card["facts"]]}
        if "facts" in card else _card(app, card, sleep_start=sleep_start, sleep_end=sleep_end)
        for card in data["cards"]
    ]
    desktop_permissions = await app.desktop_permissions.pending_requests() if not kind and not source else []
    active_builds: list[dict] = []
    if not kind and not source and app.owner_id is not None:
        raw_perms = await app.store.pending_desktop_permission_requests() if desktop_permissions else []
        task_ids = {row["task_id"] for row in raw_perms if row.get("task_id")}
        tasks_by_id: dict[int, dict] = {}
        for tid in task_ids:
            task_row = await app.store.get_desktop_task(app.owner_id, tid)
            if task_row is not None:
                tasks_by_id[tid] = task_row
        perm_task_map = {row["id"]: tasks_by_id.get(row["task_id"]) for row in raw_perms if row.get("task_id")}
        for perm in desktop_permissions:
            task_row = perm_task_map.get(perm["id"])
            if task_row is not None:
                perm["task"] = {
                    "id": task_row["public_id"],
                    "attempt": int(task_row.get("attempt") or 1),
                    "status": task_row["status"],
                    "brief": task_row["brief"],
                }
        if app.desktop_worker is not None:
            for task_row in await app.store.desktop_tasks(app.owner_id, active=True):
                if task_row.get("project") or task_row.get("build_json"):
                    att = int(task_row.get("attempt") or 1)
                    obs = await inspect_events.recent(app.store, task_row["id"], att, chat_id=app.owner_id)
                    summary = inspect_events.build_inspect_summary(obs, attempt=att, now=app.dispatch.now())
                    active_builds.append({
                        "id": task_row["public_id"],
                        "attempt": att,
                        "status": task_row["status"],
                        "brief": task_row["brief"],
                        "project": task_row.get("project"),
                        "container": task_row.get("container") or "default",
                        "headline": summary["headline"],
                        "last_at": summary["last_at"],
                    })
    secret_requests = await app.secret_requests.pending_list() if not kind and not source else []
    return {
        "linked": await linked_ref(app, "p", linked),
        "count": queue["count"], "decisions": queue["decisions"],
        "automatic_sends": queue["automatic_sends"], "as_of": queue["as_of"],
        "kind": kind, "source": source, "kinds": list(KINDS), "approve_all_kinds": list(APPROVE_ALL_KINDS),
        "approve_all_max": APPROVE_ALL_MAX,
        "jobs_enabled": app.config.jobs.enabled,
        "sleep_hours": {"start": sleep_start.strftime("%H:%M"), "end": sleep_end.strftime("%H:%M")},
        "timezone": app.config.timezone,
        "sources": data["sources"],
        "source_labels": {source: source_label(source) for source in data["sources"]},
        "chats": data["pending_chats"], "sending": data["sending"], "cards": cards,
        "desktop_permissions": desktop_permissions,
        "active_builds": active_builds,
        "secret_requests": secret_requests,
        "settled": [
            {"id": row["public_id"], "label": row["label"], "status": row["status"], "outcome": row["outcome"], "title": row["title"], "created_at": row["created_at"]}
            for row in data["settled"]
        ],
        "notices": {"network": NETWORK_NOTICE, "storage": STORAGE_NOTICE},
    }


@router.get(PREFIX)
async def read_waiting(
    request: Request, kind: str = "", source: str = "", id: PublicRef | None = None,
) -> dict:
    """The page; `id` (from a ?proposal= link) also brings that proposal under Settled when it is older than the latest."""
    app = owner_app(request)
    return await _view(app, kind[:40], source[:80], await ref_key(app, "p", id))


@router.post(PREFIX + "/decide")
async def decide(request: Request) -> dict:
    """Approve or reject the version of a proposal the page showed (`revision`). `approval` says what the decision did
    and `delivery` what carrying it out did, apart from it (dom/proposals.py `Decision`): an approved message that
    could not be queued is approved, with a failed delivery. `approval: "changed"` decided nothing: `current` is the
    proposal as it stands now, for a fresh review (None once it is no longer pending)."""
    app = owner_app(request)
    update = await _input(request, Decide)
    outcome = await app.proposals.decide(await ref_key(app, "p", update.id), update.decision == "approve", revision=update.revision)
    view = await _view(app, update.kind, update.source)
    current = next((card for card in view["cards"] if card["id"] == update.id), None) if outcome.approval == "changed" else None
    return {
        "ok": outcome.approval in ("approved", "rejected"), "message": outcome.message,
        "approval": outcome.approval, "delivery": outcome.delivery, "current": current, **view,
    }


@router.post(PREFIX + "/approve-all")
async def approve_all(request: Request) -> dict:
    """Approve the listed memory edits and facts (`approve_all_kinds`) in one request, oldest first. The answer lists
    `approved` ids, `failed` ({id, message}: still pending) and `skipped` ({id, reason}); `ok` means none failed."""
    app = owner_app(request)
    update = await _input(request, ApproveAll)
    resolved = {ref: await app.store.resolve("p", ref) for ref in update.ids}
    # Each proposal is approved only as the version the page showed; one without its revision is reviewed again.
    revisions = {key: update.revisions.get(ref) for ref, key in resolved.items() if key is not None}
    result = await app.proposals.approve_batch([key for key in resolved.values() if key is not None], revisions)
    refs = await app.store.public_ids("p", [*result["approved"], *(item["id"] for item in (*result["failed"], *result["skipped"]))])
    result = {
        "approved": [refs.get(key, GONE) for key in result["approved"]],
        "failed": [{**item, "id": refs.get(item["id"], GONE)} for item in result["failed"]],
        # An id that names nothing is reported under the id the page sent, never under a key this code made up.
        "skipped": [*({**item, "id": refs.get(item["id"], GONE)} for item in result["skipped"]),
                    *({"id": ref, "reason": "already handled"} for ref, key in resolved.items() if key is None)],
    }
    message = f"Approved {len(result['approved'])}."
    if result["skipped"]:
        message += f" {len(result['skipped'])} skipped."
    if changed := sum(bool(item.get("changed")) for item in result["skipped"]):
        message += f" {changed} changed since you looked: review {'it' if changed == 1 else 'them'} again."
    if result["failed"]:
        message += f" {len(result['failed'])} still pending: {result['failed'][0]['message']}"
    return {"ok": not result["failed"], "message": message, **result, **await _view(app, update.kind, update.source)}


@router.post(PREFIX + "/chat")
async def decide_chat(request: Request) -> dict:
    app = owner_app(request)
    update = await _input(request, ChatDecision)
    chat, label = await owner.decide_pending_chat(app, update.chat_id, update.decision, WHO)
    message = f"{label}: {owner.toast_title(chat, app.owner_id)}" if chat is not None else "Already handled."
    return {"ok": chat is not None, "message": message, **await _view(app, update.kind, update.source)}


@router.post(PREFIX + "/import")
async def decide_import(request: Request) -> dict:
    app = owner_app(request)
    update = await _input(request, ImportDecision)
    message, _, changed = await decide_import_batch(app, update.id, update.decision, update.selected, update.revisions)
    ok = message != "Already handled." and "still pending" not in message
    return {"ok": ok, "message": message, "changed": changed, **await _view(app, update.kind, update.source)}


@router.post(PREFIX + "/cancel-send")
async def cancel_send(request: Request) -> dict:
    """Cancel a message Dom drafted that is waiting out its undo window. One already sent says so (`ok: false`)."""
    app = owner_app(request)
    update = await _input(request, CancelSend)
    message = await app.dispatch.cross_chat.cancel_send(update.id)
    return {"ok": message.startswith("Cancelled."), "message": message, **await _view(app, update.kind, update.source)}


@router.post(PREFIX + "/delete")
async def delete_settled(request: Request) -> dict:
    app = owner_app(request)
    update = await _input(request, Delete)
    ok, message = await app.proposals.delete(await ref_key(app, "p", update.id), update.expected)
    if not ok:
        raise HTTPException(404 if "not found" in message else 409, message)
    return {"ok": True, "message": message, **await _view(app, update.kind, update.source)}


@router.post(PREFIX + "/job/edit")
async def edit_job(request: Request) -> dict:
    """Save edited fields on a pending job card, re-validating and clearing any stale preview."""
    app = owner_app(request)
    update = await _input(request, JobEdit, 16_384)
    key = await ref_key(app, "p", update.id)
    try:
        await app.proposals.edit_job(key, {
            "title": update.title,
            "instruction": update.instruction,
            "queries": update.queries,
            "days": update.days,
            "at": update.at,
        })
    except ValidationError as exc:
        detail = "; ".join(err["msg"] for err in exc.errors()[:3])
        raise HTTPException(422, detail) from None
    except LookupError as exc:
        raise HTTPException(409, str(exc)) from None
    return {"ok": True, "message": "Saved job draft.", **await _view(app, update.kind, update.source)}


@router.post(PREFIX + "/job/preview")
async def preview_job(request: Request) -> dict:
    """Run a non-delivering preview of a pending job card and attach its result and cost."""
    app = owner_app(request)
    update = await _input(request, JobPreview)
    key = await ref_key(app, "p", update.id)
    try:
        result = await app.proposals.preview_job(key)
    except LookupError as exc:
        raise HTTPException(409, str(exc)) from None
    state = result["state"]
    if state == "preview":
        ok, message = True, "Preview ready."
    elif state == "nothing":
        ok, message = True, "Preview: nothing to send for today's results."
    elif state == "held":
        ok, message = False, f"Preview held: {result['detail']}"
    else:
        ok, message = False, result["detail"] or f"Preview {state}."
    return {"ok": ok, "message": message, "preview": result, **await _view(app, update.kind, update.source)}


@router.post(PREFIX + "/reminder/to-job")
async def reminder_to_job(request: Request) -> dict:
    """Convert a pending imported reminder card into a pending job card (the fact stays filed in notes)."""
    app = owner_app(request)
    update = await _input(request, ReminderToJob)
    key = await ref_key(app, "p", update.id)
    try:
        job_id, title = await app.proposals.convert_reminder_to_job(key)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from None
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None
    kind = "" if update.kind == "reminder" else update.kind
    return {
        "ok": True,
        "message": f"Created job card: {title}",
        "job_id": job_id,
        **await _view(app, kind, update.source),
    }
