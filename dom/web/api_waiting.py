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
from pydantic import BaseModel, ConfigDict, Field

from dom.plugins.manifest import NETWORK_NOTICE
from dom.plugins.trial import STORAGE_NOTICE, test_run_detail
from dom.proposals import APPROVE_ALL_KINDS, APPROVE_ALL_MAX, MEMORY_FILES, desktop_task_detail, soul_edit_lines
from dom.public_id import GONE
from dom.reminders import import_proposal_detail
from dom.telegram import owner
from dom.web.model_settings import _input
from dom.web.shared import WHO, PublicRef, _proposals, decide_import_batch, linked_ref, owner_app, ref_key

router = APIRouter()
PREFIX = "/api/waiting"
JSON_POSTS = {
    f"{PREFIX}/decide", f"{PREFIX}/approve-all", f"{PREFIX}/chat", f"{PREFIX}/import", f"{PREFIX}/delete", f"{PREFIX}/cancel-send",
}
ID = Field(gt=0, lt=2**63)  # a pending send's number (not a proposal's: proposals are named by public ids)
KINDS = (
    "soul_edit", "skill", "plugin", "memory_fact", "memory_edit", "lan_address", "cross_chat", "chat_approval",
    "activity_draft", "activity_level", "reminder", "desktop_task",
)


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Filtered(Strict):
    kind: str = Field(default="", max_length=40)
    source: str = Field(default="", max_length=80)


class Decide(Filtered):
    id: PublicRef
    decision: Literal["approve", "reject"]


class ApproveAll(Filtered):
    ids: list[PublicRef] = Field(min_length=1, max_length=APPROVE_ALL_MAX)  # the proposals on screen; anything newer is left alone


class ChatDecision(Filtered):
    chat_id: int = Field(gt=-(2**63), lt=2**63)
    decision: Literal["approve", "ignore"]


class ImportDecision(Filtered):
    id: PublicRef
    decision: Literal["selected", "all", "reject"]
    selected: list[PublicRef] = Field(default_factory=list, max_length=1000)


class CancelSend(Filtered):
    id: int = ID  # the pending send's number (not its proposal's)


class Delete(Filtered):
    id: PublicRef
    expected: str = Field(max_length=64)  # the settled proposal's created-at stamp


def _trial(result: dict | None) -> dict | None:
    if not result:
        return None
    return {
        "label": result["label"], "elapsed_ms": result["elapsed_ms"],
        "failed": bool(result["error"]), "detail": test_run_detail(result),
    }


def _card(row: dict) -> dict:
    """One pending proposal: its label and title, and the part of its body that kind shows."""
    body, kind = row["body"], row["kind"]
    card = {"type": "proposal", "id": row["public_id"], "kind": kind, "label": row["label"], "title": row["title"]}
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
        card |= {"text": import_proposal_detail(body), "can_approve": not body["unavailable"],
                 "unavailable": body["unavailable"]}
    else:
        card["text"] = f"{body.get('file', '')}: {body.get('text', '')}"
        if kind == "memory_fact":
            # The note's path, as a memory edit names it, so the page groups edits and facts to one note together.
            card["file"] = MEMORY_FILES.get(body.get("file", ""), body.get("file", ""))
    return card


async def _view(app, kind: str = "", source: str = "", linked: int | None = None) -> dict:
    data = await _proposals(app, kind, source, linked)
    cards = [
        {"type": "import", "id": card["id"], "service": card["service"], "facts": [{"id": fact["public_id"], "text": fact["body"]["text"]} for fact in card["facts"]]}
        if "facts" in card else _card(card)
        for card in data["cards"]
    ]
    desktop_permissions = await app.desktop_permissions.pending_requests() if not kind and not source else []
    secret_requests = await app.secret_requests.pending_list() if not kind and not source else []
    return {
        "linked": await linked_ref(app, "p", linked),
        "count": data["count"] + len(desktop_permissions) + len(secret_requests),
        "kind": kind, "source": source, "kinds": list(KINDS), "approve_all_kinds": list(APPROVE_ALL_KINDS),
        "approve_all_max": APPROVE_ALL_MAX,
        "sources": data["sources"],
        "chats": data["pending_chats"], "sending": data["sending"], "cards": cards,
        "desktop_permissions": desktop_permissions,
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
    app = owner_app(request)
    update = await _input(request, Decide)
    message = await app.proposals.decide(await ref_key(app, "p", update.id), update.decision == "approve")
    return {"ok": message in ("Approved", "Rejected"), "message": message, **await _view(app, update.kind, update.source)}


@router.post(PREFIX + "/approve-all")
async def approve_all(request: Request) -> dict:
    """Approve the listed memory edits and facts (`approve_all_kinds`) in one request, oldest first. The answer lists
    `approved` ids, `failed` ({id, message}: still pending) and `skipped` ({id, reason}); `ok` means none failed."""
    app = owner_app(request)
    update = await _input(request, ApproveAll)
    resolved = {ref: await app.store.resolve("p", ref) for ref in update.ids}
    result = await app.proposals.approve_batch([key for key in resolved.values() if key is not None])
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
    if result["failed"]:
        message += f" {len(result['failed'])} still pending: {result['failed'][0]['message']}"
    return {"ok": not result["failed"], "message": message, **result, **await _view(app, update.kind, update.source)}


@router.post(PREFIX + "/chat")
async def decide_chat(request: Request) -> dict:
    app = owner_app(request)
    update = await _input(request, ChatDecision)
    chat, label = await owner.decide_pending_chat(app, update.chat_id, update.decision, WHO)
    message = f"{label}: {owner.display_title(chat, app.owner_id)}" if chat is not None else "Already handled."
    return {"ok": chat is not None, "message": message, **await _view(app, update.kind, update.source)}


@router.post(PREFIX + "/import")
async def decide_import(request: Request) -> dict:
    app = owner_app(request)
    update = await _input(request, ImportDecision)
    message, _ = await decide_import_batch(app, update.id, update.decision, update.selected)
    ok = message != "Already handled." and "still pending" not in message
    return {"ok": ok, "message": message, **await _view(app, update.kind, update.source)}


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
