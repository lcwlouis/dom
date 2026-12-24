"""JSON API for the Memory page: the file list, a file's text and its save, the soul request, memory imports and
the memory proposals waiting for review.

Every read and check lives in dom/web/shared.py: a file opens only when it is listed, a private
file only in the private scope, HABITS.md never saves. Every POST sits in JSON_POSTS, so it needs the dashboard's
auth, a same-origin Origin and a JSON body, like the settings routes.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import logging
from datetime import date
from typing import Literal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field

from dom import guard, memory_export, memory_import, preferred_name
from dom.home import LOCAL, MAX_SOUL_EDIT, ROOM_GROWTH, WORLD, content_version, has_room
from dom.memory.service import export_extra, ready as memory_layered
from dom.proposals import APPROVE_ALL_MAX, soul_edit_lines
from dom.reminders import reminder_proposal_view
from dom.telegram import owner
from dom.web import api_layered
from dom.web.model_settings import _input
from dom.web.shared import (
    ARCHIVE,
    HABITS,
    IMPORT_SERVICES,
    MAX_SOUL_CHAT,
    MAX_SOUL_TURNS,
    OwnerError,
    _title,
    _memory_file,
    _memory_sections,
    _proposals,
    decide_import_batch,
    entity_labels,
    PublicRef,
    ReviewRef,
    owner_app,
    ref_key,
    soul_chat,
    preview_memory_import,
    run_memory_import,
)

log = logging.getLogger(__name__)


def _today(app) -> date:
    """The owner's local date: a hand edit's pin carries the day on the owner's clock, not the server's."""
    return app.dispatch.now().astimezone(ZoneInfo(app.config.timezone)).date()
router = APIRouter()
PREFIX = "/api/memory"
EXPORT_FILE = f"{PREFIX}/export/dom-memory.zip"  # the link ends in a file name, as in api_files.py
GUARDED_GETS = {f"{PREFIX}/export", EXPORT_FILE, f"{PREFIX}/index/estimate", f"{PREFIX}/index/progress"} | api_layered.GUARDED_GETS
JSON_POSTS = {
    f"{PREFIX}/save", f"{PREFIX}/soul", f"{PREFIX}/import", f"{PREFIX}/import-preview", f"{PREFIX}/import-review", f"{PREFIX}/proposal",
    f"{PREFIX}/index/confirm", f"{PREFIX}/index/cancel", f"{PREFIX}/organize-retry",
    f"{PREFIX}/organize-disputed", f"{PREFIX}/doctor-run", f"{PREFIX}/preferred-name",
} | api_layered.JSON_POSTS  # layered memory's pages (dom/web/api_layered.py), mounted below
MAX_SAVE = 1024 * 1024 + 4096  # a 1 MB file with JSON around it
MAX_IMPORT = memory_import.MAX_DOCUMENT_BYTES * 4 // 3 + 4096  # the document as base64 with JSON around it
EDIT_KINDS = ("soul_edit", "memory_edit", "reminder")  # imports are decided in batches, through /import-review


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Save(Strict):
    file: str = Field(max_length=200)
    version: str = Field(max_length=64)
    content: str


class PreferredName(Strict):
    person: int  # the Telegram user ID of the profile (its notes file is memory/people/<id>.md, which stays)
    name: str = Field(max_length=200)  # checked to preferred_name.MAX_NAME characters once trimmed


class SoulTurn(Strict):
    role: Literal["owner", "dom"]
    text: str


class SoulChat(Strict):
    messages: list[SoulTurn] = Field(max_length=100)  # soul_chat holds the real caps, with a sentence for each


class ImportPreview(Strict):
    filename: str = Field(max_length=255)  # a pasted answer comes as a .txt file, so it meets the same checks
    data: str  # the file's bytes, base64


class ImportDocument(ImportPreview):
    service: str = Field(max_length=20)


class ImportReview(Strict):
    id: PublicRef
    decision: Literal["selected", "all", "reject"]
    selected: list[PublicRef] = Field(default_factory=list, max_length=1000)
    revisions: dict[PublicRef, ReviewRef] = Field(default_factory=dict, max_length=1000)  # each fact's, as shown


class ProposalDecision(Strict):
    id: PublicRef
    decision: Literal["approve", "reject"]
    revision: ReviewRef | None = None  # the version shown; none (a page from before revisions) means review again


class IndexAction(Strict):
    revision: str = Field(min_length=1, max_length=64)


class OrganizeRetry(Strict):
    pass


class DoctorRun(Strict):
    pass


class OrganizeDisputed(Strict):
    """The owner's answer about a fact Dom thinks is already in the notes: "there" (It's there) or "add" (Add it)."""
    id: str = Field(min_length=1, max_length=64)
    decision: Literal["there", "add"]


async def _waiting(app) -> dict:
    """The memory proposals pending: imports grouped by batch, and soul and note edits with their diff."""
    cards = (await _proposals(app))["cards"]
    imports = [
        {"id": card["id"], "service": card["service"],
         "facts": [{"id": fact["public_id"], "text": fact["body"]["text"], "revision": fact["revision"]} for fact in card["facts"]]}
        for card in cards if "facts" in card
    ]
    edits = []
    reminders = []
    for card in cards:
        if card.get("kind") == "soul_edit":
            edits.append({"id": card["public_id"], "kind": "soul_edit", "label": card["label"], "title": card["title"],
                          "revision": card["revision"], "diff": soul_edit_lines(card["body"])})
        elif card.get("kind") == "memory_edit":
            edits.append({"id": card["public_id"], "kind": "memory_edit", "label": card["label"], "title": card["title"],
                          "revision": card["revision"], "file": card["body"]["file"], "diff": card["changes"]})
        elif card.get("kind") == "reminder":
            reminders.append({
                "id": card["public_id"], "kind": "reminder", "label": card["label"], "title": card["title"],
                "revision": card["revision"], **reminder_proposal_view(card["body"], jobs_enabled=app.config.jobs.enabled),
            })
    # Approved imported facts wait here until Dom's downtime organizes them into the notes: some for room in a full
    # note (named), some for the owner's Try again after failing too often, and some for the owner's answer when Dom
    # said a note already holds them and the line he named doesn't (listed, with that line).
    queued = await app.memory_import.waiting()
    return {
        "imports": imports, "edits": edits, "reminders": reminders,
        "organizing": queued["count"], "organizing_full": queued["full"], "organizing_stuck": queued["stuck"],
        "organizing_disputed": await app.memory_import.disputed(),
    }


async def _chat_names(app) -> dict[str, str]:
    known = {c["chat_id"]: c for c in await app.store.list_chats()}
    known.update({c["chat_id"]: c for c in await app.store.list_approved_chats()})
    names = {str(chat_id): _title(chat, app.owner_id) for chat_id, chat in known.items()}
    asked = await app.chat_titles.known()
    return {**names, **{chat_id: title for chat_id, title in asked.items() if names.get(chat_id, chat_id) == chat_id}}


@router.get(PREFIX)
async def read_memory(request: Request) -> dict:
    app = owner_app(request)
    return {
        "sections": [
            {"heading": heading, "archive": heading == ARCHIVE, "files": [{"path": path, "label": label} for path, label in files]}
            for heading, files in await _memory_sections(app) if files
        ],
        # Source tags ({chat -100123}) show in the preview as the chat's name: every chat Dom knows, by ID.
        "chat_names": await _chat_names(app),
        "services": [{"id": key, "label": label} for key, label in IMPORT_SERVICES.items()],
        "export_prompt": memory_import.export_prompt().strip(),  # what the owner pastes into the other assistant
        "max_soul_request": MAX_SOUL_EDIT,
        "max_soul_turns": MAX_SOUL_TURNS,
        "max_soul_chat": MAX_SOUL_CHAT,
        "approve_all_max": APPROVE_ALL_MAX,
        "import_limits": {
            "max_facts": memory_import.MAX_FACTS, "max_fact_length": memory_import.MAX_FACT_LENGTH,
            "max_bytes": memory_import.MAX_DOCUMENT_BYTES,
        },
        "doctor": await app.memory_doctor.summary(),
        **await _waiting(app),
    }


@router.get(PREFIX + "/badges")
async def memory_badges(request: Request) -> dict:
    """Library tab counts without note listings, chat labels, diffs or the contents of any proposal."""
    app = owner_app(request)
    await app.proposals.close_stale()
    layered = await memory_layered(app)

    def counters(conn):
        # Mirror _waiting and shared._import_key: a batch of imported facts is one review card.
        batches = set()
        edits = 0
        for kind, source, batch in conn.execute(
            "SELECT kind, source, json_extract(body_json, '$.import_batch') FROM proposals WHERE status = 'pending'"
        ):
            if kind == "memory_fact" and source.startswith("import:"):
                batches.add((source, batch or ""))
            elif kind in EDIT_KINDS:
                edits += 1
        inbox = conn.execute(
            "SELECT COUNT(*) FROM memory_inbox WHERE state IN ('needs_owner', 'waiting')"
        ).fetchone()[0] if layered else 0
        return edits + len(batches), inbox

    cards, inbox = await app.store.pac_read(counters)
    queued = await app.memory_import.waiting()
    needs_look = await asyncio.to_thread(app.home.scoped(allow_private=True).notes_needing_look)
    review = cards + len(needs_look) + queued["disputed"] + len(queued["full"]) + bool(queued["stuck"])
    return {"review": review, "inbox": inbox}


@router.get(PREFIX + "/core")
async def core_memories(request: Request) -> dict:
    """Every core memory across Dom's notes, private ones included (owner only), with who pinned it and why. The
    owner deletes one by editing its file (/file, /save)."""
    app = owner_app(request)
    items = await asyncio.to_thread(app.home.scoped(allow_private=True).core_memories)
    return {"cap": app.config.core_memory_cap, "items": items}


@router.get(PREFIX + "/index/estimate")
async def index_estimate(request: Request) -> dict:
    """A staged model never starts work until the owner calls /confirm."""
    return await owner_app(request).knowledge.estimate()


@router.get(PREFIX + "/index/progress")
async def index_progress(request: Request) -> dict:
    return await owner_app(request).knowledge.progress()


@router.post(PREFIX + "/index/confirm")
async def index_confirm(request: Request) -> dict:
    app = owner_app(request)
    action = await _input(request, IndexAction, 1024)
    estimate = await app.knowledge.estimate()
    if action.revision != app.knowledge.index_revision or action.revision != estimate["revision"]:
        raise HTTPException(409, "The embedding selection changed. Check the new estimate first.")
    if not estimate["staged"]:
        raise HTTPException(409, "No embedding model change is staged.")
    app.dispatch._spawn(app.knowledge.reindex(revision=action.revision))
    return {"started": True, **estimate}


@router.post(PREFIX + "/index/cancel")
async def index_cancel(request: Request) -> dict:
    app = owner_app(request)
    action = await _input(request, IndexAction, 1024)
    if action.revision != app.knowledge.index_revision:
        raise HTTPException(409, "The embedding selection changed. Check the new estimate first.")
    await app.knowledge.cancel()
    return {"cancelled": True, **await app.knowledge.progress()}


@router.get(PREFIX + "/file")
async def read_file(request: Request, file: str) -> dict:
    file_ = await _memory_file(owner_app(request), file)
    result = {key: file_[key] for key in ("file", "label", "readonly", "limit", "content", "version", "entities")}
    if has_room(file) and (limit := result["limit"]) is not None:
        result.update(soft_limit=limit, limit=limit * ROOM_GROWTH)
    return result


@router.post(PREFIX + "/save")
async def save_file(request: Request) -> dict:
    app = owner_app(request)
    update = await _input(request, Save, MAX_SAVE)
    if update.file == HABITS:
        raise HTTPException(403, "HABITS.md is read-only.")
    listed = await _memory_file(app, update.file)
    if listed["readonly"]:  # the journal archive and the former files are the record: read, never rewritten here
        raise HTTPException(403, f"{listed['label']} is read-only.")
    content = update.content.replace("\r\n", "\n").replace("\r", "\n")
    if update.file == LOCAL:  # read in every chat, groups included: private notes and credentials must not get in
        try:
            await asyncio.to_thread(guard.check_local_private_text, app.config, app.home, [content])
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
    home = app.home.scoped(allow_private=update.file.startswith("private/"))
    try:
        # The owner's own save of a note he has looked at: a note that waited for his look stops waiting.
        result = home.save_memory(update.file, content, update.version, today=_today(app), reconcile=True)
    except (OSError, ValueError):
        log.exception("could not save a dashboard memory file")
        raise HTTPException(500, "Couldn't save this file. Check that Dom can write to it.") from None
    if not result.ok:
        raise HTTPException(422 if result.over_limit else 409, result.error)
    # A note's tags say who may find its lines: the old rows go now, and the index reads the note again.
    await app.knowledge.forget_file(update.file)
    app.dispatch._spawn(app.knowledge.run_background())
    await owner.record_event(app, f"Saved {update.file} in the dashboard")
    return {"message": f"Saved {listed['label']}.", "content": result.content, "version": content_version(result.content),
            "entities": await entity_labels(app, result.content)}


@router.post(PREFIX + "/preferred-name")
async def set_preferred_name(request: Request) -> dict:
    """The name a person goes by in the People list and on note chips. The route's auth is the owner's request."""
    app = owner_app(request)
    update = await _input(request, PreferredName, 2048)
    try:
        saved = await preferred_name.set_preferred_name(app, update.person, update.name)
    except preferred_name.OpError as exc:
        raise HTTPException(exc.status, str(exc)) from None
    return {"message": f"Now called {saved}.", "name": saved}


@router.post(PREFIX + "/soul")
async def soul_conversation(request: Request) -> dict:
    """Dom's next reply in the owner's conversation about SOUL.md and WORLD.md (E117). The page keeps the conversation
    and sends it whole; an edit Dom proposes to either file waits as a soul_edit proposal, decided through /proposal."""
    app = owner_app(request)
    update = await _input(request, SoulChat, MAX_SOUL_CHAT * 6 + 16_384)
    try:
        reply, edit, proposal_id = await soul_chat(app, [(turn.role, turn.text) for turn in update.messages])
    except OwnerError as exc:
        raise HTTPException(422, str(exc)) from None
    proposal = None if edit is None else {
        "id": await app.store.public_id("p", proposal_id), "file": edit["file"],
        "revision": (await app.store.get_proposal(proposal_id))["revision"],  # sent back with the owner's decision
        "diff": soul_edit_lines({"old": edit["old"], "new": edit["new"], **({"file": WORLD} if edit["file"] == "WORLD.md" else {})}),
    }
    return {"reply": reply, "proposal": proposal, **await _waiting(app)}


def _document(data: str) -> bytes:
    try:
        return base64.b64decode(data, validate=True)
    except (binascii.Error, ValueError):
        raise HTTPException(422, "Couldn't read that file. Choose it again.") from None


def _parsed(parsed: memory_import.ParsedFacts) -> dict:
    """The facts an import files (or would file) and what it skips, by reason."""
    return {"facts": [{"text": fact} for fact in parsed.facts], **parsed.counts()}


@router.post(PREFIX + "/import-preview")
async def preview_import(request: Request) -> dict:
    """What /import would file for this document, filing nothing: the sheet shows it before the owner imports."""
    app = owner_app(request)
    update = await _input(request, ImportPreview, MAX_IMPORT)
    try:
        parsed = await preview_memory_import(app, update.filename, _document(update.data))
    except (OSError, ValueError) as exc:
        raise HTTPException(422, str(exc) if isinstance(exc, ValueError) else "Could not read the import or existing notes.") from None
    return _parsed(parsed)


@router.post(PREFIX + "/import")
async def import_document(request: Request) -> dict:
    app = owner_app(request)
    update = await _input(request, ImportDocument, MAX_IMPORT)
    raw = _document(update.data)
    try:
        message, parsed = await run_memory_import(app, update.service.strip().lower(), update.filename, raw)
    except (OSError, ValueError) as exc:
        raise HTTPException(422, str(exc) if isinstance(exc, ValueError) else "Could not read the import or existing notes.") from None
    return {"message": message, "count": len(parsed.facts), "result": _parsed(parsed), **await _waiting(app)}


@router.post(PREFIX + "/import-review")
async def review_import(request: Request) -> dict:
    app = owner_app(request)
    update = await _input(request, ImportReview)
    message, settled, changed = await decide_import_batch(app, update.id, update.decision, update.selected, update.revisions)
    return {"message": message, "settled": settled, "changed": changed, **await _waiting(app)}


@router.post(PREFIX + "/organize-retry")
async def retry_organizing(request: Request) -> dict:
    """The owner's Try again: every approved fact still waiting, held or failed, is tried at Dom's next downtime."""
    app = owner_app(request)
    await _input(request, OrganizeRetry, 1024)
    queued = await app.memory_import.retry()
    message = f"Dom will try {'it' if queued == 1 else 'them'} again at his next downtime." if queued else "Nothing is waiting."
    return {"message": message, **await _waiting(app)}


@router.post(PREFIX + "/organize-disputed")
async def decide_disputed(request: Request) -> dict:
    """The owner's answer about one fact Dom thinks is already in the notes: It's there takes it off the queue, Add it
    queues it again for Dom to write at his next downtime."""
    app = owner_app(request)
    update = await _input(request, OrganizeDisputed, 1024)
    if not await app.memory_import.decide_disputed(update.id, update.decision == "there"):
        raise HTTPException(404, "Already handled.")
    message = "Taken off the queue." if update.decision == "there" else "Dom will add it at his next downtime."
    return {"message": message, **await _waiting(app)}


@router.get(PREFIX + "/doctor")
async def doctor_summary(request: Request) -> dict:
    """The Memory health line: the last check, the fixes and questions it left, the notes almost full."""
    return await owner_app(request).memory_doctor.summary()


@router.post(PREFIX + "/doctor-run")
async def doctor_run(request: Request) -> dict:
    """Run now: the memory doctor checks the notes at once, in the background; the page reads its summary again."""
    app = owner_app(request)
    await _input(request, DoctorRun, 1024)
    if not app.memory_doctor.enabled:
        raise HTTPException(409, "Turn on “Let Dom edit his own memory” in What Dom may do first.")
    started = app.memory_doctor.run_now()
    return {"message": "Dom is checking his notes." if started else "Dom is already checking his notes.",
            "doctor": await app.memory_doctor.summary()}


@router.post(PREFIX + "/proposal")
async def decide_memory_proposal(request: Request) -> dict:
    """Approve or reject one soul or note edit through the proposals store, the way /proposals does."""
    app = owner_app(request)
    update = await _input(request, ProposalDecision)
    key = await ref_key(app, "p", update.id)
    row = next((row for row in await app.proposals.pending() if row["id"] == key), None)
    if row is None or row["kind"] not in EDIT_KINDS:
        raise HTTPException(404, "Already handled.")
    outcome = await app.proposals.decide(key, update.decision == "approve", revision=update.revision)
    if outcome.approval == "changed":  # the re-review path: the current version comes back with the fresh data
        waiting = await _waiting(app)
        current = next((edit for edit in (*waiting["edits"], *waiting["reminders"]) if edit["id"] == update.id), None)
        return {"ok": False, "message": outcome.message, "approval": outcome.approval, "delivery": None,
                "current": current, **waiting}
    if outcome.approval not in ("approved", "rejected"):
        raise HTTPException(409, outcome.message)
    return {"ok": True, "message": outcome.message, "approval": outcome.approval, "delivery": outcome.delivery,
            **await _waiting(app)}


@router.get(EXPORT_FILE)
@router.get(PREFIX + "/export")
async def export_memory(request: Request) -> Response:
    """All of Dom's memory as a zip: owner-only, built off the event loop, and noted as an owner event."""
    app = owner_app(request)
    try:
        data = await asyncio.to_thread(memory_export.build_export, app.home.root, memory_export.MAX_EXPORT_BYTES, await export_extra(app))
    except memory_export.ExportTooLarge as exc:
        raise HTTPException(413, str(exc)) from None
    except OSError:
        log.exception("could not build the memory export")
        raise HTTPException(500, "Couldn't build the export. Check that Dom can read its notes.") from None
    await owner.record_event(app, "Downloaded a memory export from the dashboard")
    name = memory_export.export_name(app.dispatch.now())
    return Response(data, media_type="application/zip", headers={"Content-Disposition": f'attachment; filename="{name}"'})


router.routes.extend(api_layered.router.routes)  # layered memory's pages, when it is on
