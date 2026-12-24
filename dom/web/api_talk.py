"""JSON API for the Talk page (the owner DM, written to from the dashboard) and the debug traces it shows.

`GET /api/talk` is the page's poll: the newest messages on the first call, then only those after the cursor, plus
whether Dom is composing. `chat` opens another approved chat (one line per message,
with who wrote it, and the chat's event notes); the first page lists the chats to pick from. `POST /api/talk/note`
adds the owner's note to another chat's context: an event in that chat's history, which Dom reads on his next turn
there and nobody in the chat sees. `POST /api/talk/send` sends one message through dom.talk: text, with a photo or a file as
base64, the body bounded to what the largest file needs. The trace reads (`/api/traces/...`)
serve what dom.tracer stored for any chat: the dashboard is the owner's, and E102 makes traces full everywhere. Every
read here is same-site only (GUARDED_GETS, GUARDED_PREFIX), and the POST sits in JSON_POSTS.
"""

from __future__ import annotations

import asyncio
import base64
import html
import binascii
import json
import logging
import re
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from dom import artifacts, side_threads, talk, turn_log
from dom.models import GENERATED_MEDIA
from dom.telegram import owner
from dom.tracer import redact_text
from dom.web.api import _line
from dom.web.home_presence import preview as _preview
from dom.web.model_settings import _input
from dom.web.shared import WHO, _title, owner_app

# A task report keeps the worker's words wrapped as untrusted data for Dom's history; the page shows them plain.
_UNTRUSTED = re.compile(r"<untrusted_tool_result>\n?(.*?)\n?</untrusted_tool_result>", re.S)

router = APIRouter()
log = logging.getLogger("dom.web")

GUARDED_GETS = {"/api/talk"}
GUARDED_PREFIX = "/api/traces/"  # reads under it are same-site only: they hold full prompts and replies
JSON_POSTS = {"/api/talk/send", "/api/talk/note"}
FIRST_PAGE = 40
MAX_SEND = talk.MAX_FILE_BYTES * 4 // 3 + 32 * 1024  # the largest file as base64, with the caption and JSON around it
MAX_NOTE = 500
NOTE_PREFIX = "The owner added a note on the dashboard: "


class Send(BaseModel):
    artifact_id: str | None = Field(None, pattern=r"^[0-9a-f]{32}$")
    artifact_version: int | None = Field(None, strict=True, ge=1, le=100)
    model_config = ConfigDict(extra="forbid")
    text: str = ""  # its limit is talk.MAX_TEXT, checked with the owner's wording in talk.py; the body is bounded above
    photo: str | None = Field(None, max_length=11_000_000)  # base64, at most 8 MB decoded
    mime: str | None = Field(None, max_length=40)
    file: str | None = Field(None, max_length=MAX_SEND)  # base64, at most 20 MB decoded, as a document
    name: str | None = Field(None, max_length=255)  # the file's name
    thread: int | None = None  # a side thread of the DM to write in, a reply chain or a topic (dom.side_threads)
    request_id: str | None = Field(None, pattern=r"^[a-f0-9]{32}$")
    side_from: int | None = None  # the DM message to start a side thread from


class Note(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    chat_id: int
    text: str = Field(max_length=MAX_NOTE)


def _media(row) -> dict | None:
    try:
        media = json.loads(row.media_json) if row.media_json else None
    except ValueError:
        return None
    if not isinstance(media, dict) or not media.get("kind"):
        return None
    kept = row.role == "assistant" and media["kind"] in GENERATED_MEDIA and (media.get("file") or media.get("file_id"))
    emoji = media.get("emoji")
    return {
        "kind": media["kind"],
        "url": f"/api/media/files/{row.chat_id}/{row.msg_id}" if kept and row.msg_id is not None else None,
        "description": media.get("description") or None,
        "emoji": emoji if isinstance(emoji, str) and emoji else None,  # a sticker's
    }


def _message(row, full: bool = True, turns: dict[int, dict] | None = None) -> dict:
    """One row as the page shows it. The owner's DM in full; any other chat one line per message with who wrote it,
    (the dashboard is not a place to read friends' chats), and its event notes whole: they
    are Dom's own context, not what anyone wrote."""
    if row.role == "event":
        return {
            "id": row.id, "msg_id": None, "kind": "event", "mine": False,
            "who": "Task report" if row.origin == "task-report" else "Note",
            "text": _UNTRUSTED.sub(lambda m: html.unescape(m.group(1)), row.text) if row.origin == "task-report" else row.text,
            "at": row.created_at, "origin": None, "edited": False, "media": None,
        }
    mine = row.role == "assistant"
    media = _media(row)
    if media and not full:  # another chat: what kind of media it was, never the file, its description or script
        media = {"kind": media["kind"], "url": None, "description": None, "emoji": None}
    return {
        "id": row.id, "msg_id": row.msg_id, "kind": "message", "mine": mine,
        "who": "Dom" if mine else "You" if full else (row.sender_name or "Someone"),
        "text": row.text if full else _line(row), "at": row.created_at,
        "origin": "dashboard" if row.origin == "dashboard-artifact" else row.origin, "edited": row.is_edited, "media": media,
        # The owner's DM only: on Dom's messages, the turn that sent them (model, tokens, cost, time and lane).
        **({"turn": (turns or {}).get(row.id)} if full and mine else {}),
    }


TURN_LEAD_HOURS = 6  # how long before a message the turn that sent it may have started
TURN_SLACK_MS = 2000  # a bubble saved just after the turn's clock stopped still belongs to it


def _tokens(calls: list[dict], key: str) -> int | None:
    values = [call.get(key) for call in calls if isinstance(call.get(key), int)]
    return sum(values) if values else None


async def _message_turns(app, chat_id: int, rows) -> dict[int, dict]:
    """The turn behind each of Dom's messages on this page, by message row id: the chat's latest turn that started
    before the message and was still running when it was saved, looked up per message. Model, tokens (in, cached, out)
    over the turn's own calls (not the work recorded after it), its cost from the usage rows linked to it (None for a
    turn from before they were linked), how long it took and the lane it ran in. A message no turn covers (a reminder,
    an opener before the turn log) has none."""
    sent = [(row.id, row.created_at) for row in rows if row.role == "assistant"]
    if not sent:
        return {}
    try:
        stamps = [datetime.fromisoformat(at).astimezone(timezone.utc).isoformat() for _, at in sent]
        turns = await app.store.turns_for_messages(chat_id, stamps, lead_hours=TURN_LEAD_HOURS, slack_ms=TURN_SLACK_MS)
    except Exception as error:  # a bad stamp or a store error: the bubbles go without it
        log.warning("could not match chat %s messages to their turns (%s)", chat_id, type(error).__name__)
        return {}
    found: dict[int, dict] = {}
    for (row_id, _), turn in zip(sent, turns):
        if turn is None:
            continue
        try:
            calls = [
                call for call in json.loads(turn["model_calls"] or "[]") if isinstance(call, dict) and not call.get("after")
            ]
            visits = turn_log.visits_in(json.loads(turn["trace"] or "[]"))
            # Turns from before the fast lane have no lane in their visits: they ran in the one lane there was.
            lane = visits[-1].get("lane", "main") if visits else None
        except (ValueError, TypeError, AttributeError):  # a row written by hand or damaged: the turn shows without them
            calls, lane = [], None
        found[row_id] = {
            "id": turn["id"], "model": turn["model"], "fallback": bool(turn["fallback"]), "calls": turn["calls"],
            "input_tokens": _tokens(calls, "input_tokens"), "cached_tokens": _tokens(calls, "cached_tokens"),
            "output_tokens": _tokens(calls, "output_tokens"),
            "cost_usd": round(turn["cost_usd"], 6) if turn["cost_usd"] is not None else None,
            "cost_estimated": bool(turn["cost_estimated"]),
            "duration_ms": turn["duration_ms"], "first_bubble_ms": turn["first_bubble_ms"], "lane": lane,
        }
    return found


async def _approved(app) -> list[dict]:
    """The approved chats to pick from, the owner's DM first."""
    rows = await app.store.list_approved_chats()
    chats = [{
        "id": int(row["chat_id"]), "title": _title(row, app.owner_id),
        "scope": app.store.scope_for(int(row["chat_id"]), "group" if int(row["chat_id"]) < 0 else "private"),
    } for row in rows]
    owner = [chat for chat in chats if chat["id"] == app.owner_id] or [{"id": app.owner_id, "title": "Your DM", "scope": "owner_dm"}]
    return owner + [chat for chat in chats if chat["id"] != app.owner_id]


def _side_thread(row: dict, full: bool) -> dict:
    """A side thread as the page shows it: under its anchor as a chip, and atop its own panel. In another chat its
    name and summary are one line, as that chat's messages are."""
    title, summary = row["title"], row["summary"]
    if not full:
        title, summary = _preview(title, 60), (_preview(summary, 120) if summary else None)
    return {
        "id": row["thread_id"], "title": title, "summary": summary, "anchor_msg_id": row["anchor_msg_id"],
        "messages": row.get("messages", 0), "last_at": row.get("last_at"), "kind": row["kind"],
    }


async def _chat(app, chat: int | None) -> dict:
    """The chat asked for (the owner's DM when none is), which must be an approved one; 404 otherwise."""
    if chat is None or chat == app.owner_id:
        return {"id": app.owner_id, "title": "Your DM", "scope": "owner_dm"}
    resolved = int(await app.store.resolve_chat_id(chat))
    found = next((row for row in await _approved(app) if row["id"] == resolved), None)
    if found is None:
        raise HTTPException(404, "Unknown chat.")
    return found


async def _listed_id(app, chat: int | None) -> int:
    """The id of the chat `_chat` would find, or its 404, without loading every room: the page polls this."""
    if chat is None or chat == app.owner_id:
        return app.owner_id
    resolved = int(await app.store.resolve_chat_id(chat))
    if resolved != app.owner_id and not await app.store.is_listed_chat(resolved):
        raise HTTPException(404, "Unknown chat.")
    return resolved


@router.get("/api/talk")
async def read_talk(
    request: Request,
    chat: int | None = Query(None),
    after: int | None = Query(None, ge=0),
    before: int | None = Query(None, ge=1),
    message: int | None = Query(None, ge=1, le=2**63 - 1),
    trace: bool = False,
    trace_after: int | None = Query(None, ge=0),
    thread: int | None = Query(None),
    side_from: int | None = Query(None),
    request_id: str | None = Query(None, pattern=r"^[a-f0-9]{32}$"),
) -> dict:
    """The owner DM, or another approved chat with `chat`. No cursor: the newest page, with the chats to pick from.
    `after`: what came since (the poll). `before`: an older page. With `trace`, the trace parts beside them: from the
    oldest message shown, or after `trace_after`, the page's own trace cursor, so a part written long after its
    messages still arrives. The main chat leaves its side threads' messages out and lists the threads; `thread` reads
    one of them instead, with the message it started from."""
    app = owner_app(request)
    chat_id = await _listed_id(app, chat)
    full = chat_id == app.owner_id
    if side_from is not None:
        preview = await _new_side_thread(app, chat_id, full, side_from)
        if not request_id:
            return preview
        async with app.ingest_locks[chat_id]:
            receipt = await talk.first_reply(app, chat_id, side_from, request_id)
        if receipt is None:
            return preview
        thread = receipt.thread
    side = await side_threads.row(app.store, chat_id, thread) if thread is not None else None
    if thread is not None and side is None:
        raise HTTPException(404, "No such side thread in this chat.")
    view = thread if thread is not None else "main"
    has_more = False
    if message is not None and after is None and before is None:
        if not full:
            raise HTTPException(404, "Message unavailable.")
        rows = await app.store.get_chat_messages_after(chat_id, message - 1, limit=FIRST_PAGE,
                                                       include_reports=True, thread=view)
        if not rows or rows[0].id != message:
            raise HTTPException(404, "Message unavailable.")
        older, _ = await app.store.get_recent_chat_messages(chat_id, 1, before_id=message, include_reports=True, thread=view)
        has_more = bool(older)
    elif after is not None:
        rows = await app.store.get_chat_messages_after(
            chat_id, after, include_events=not full, include_reports=full, thread=view,
        )
    else:
        newest, cursor = await app.store.get_recent_chat_messages(
            chat_id, FIRST_PAGE, before_id=before, include_events=not full, include_reports=full, thread=view,
        )
        rows, has_more = list(reversed(newest)), cursor is not None
    turns = await _message_turns(app, chat_id, rows) if full else None
    data: dict = {
        "chat_id": chat_id,
        "full": full,
        "messages": [_message(row, full, turns) for row in rows],
        "has_more": has_more,
        "typing": app.dispatch.turn_running(chat_id) or (chat_id == app.owner_id and app.talk_commands_running > 0),
        "traced": app.traces is not None,
    }
    card_ids = [row.msg_id for row in rows if row.role == "assistant" and row.origin == "artifact" and row.msg_id]
    if full and card_ids:
        cards = await artifacts.card_metadata(app.store, chat_id, card_ids)
        for item in data["messages"]:
            if card := cards.get(item["msg_id"]):
                item["artifact"] = card
    if side is not None:
        anchor = await app.store.get_message(chat_id, side["anchor_msg_id"]) if side["anchor_msg_id"] is not None else None
        data["thread"] = {
            **_side_thread(side, full),
            "anchor": _message(anchor, full) if anchor is not None and not anchor.is_deleted else None,
        }
    else:
        data["side_threads"] = [_side_thread(row, full) for row in await side_threads.listed(app.store, chat_id)]
    if after is None and before is None:
        data["chats"] = await _approved(app)
    if trace and app.traces is not None:
        if trace_after is not None:
            data["turns"] = await app.traces.store.summaries(chat_id, after_id=trace_after)
        else:
            since = datetime.fromisoformat(rows[0].created_at) - timedelta(minutes=5) if rows else (
                datetime.now(timezone.utc) - timedelta(minutes=5)
            )
            data["turns"] = await app.traces.store.summaries(chat_id, since)
    return data


async def _new_side_thread(app, chat_id: int, full: bool, side_from: int) -> dict:
    """A side thread about to start from one of the DM's main-chat messages: the panel shows that message until the
    first message goes (POST /api/talk/send with `side_from`), which makes the thread."""
    anchor = await app.store.get_message(chat_id, side_from) if full else None
    if anchor is None or anchor.is_deleted or anchor.role not in ("user", "assistant") or anchor.thread_id is not None:
        raise HTTPException(404, "No such message in your DM's main chat.")
    return {
        "chat_id": chat_id, "full": full, "messages": [], "has_more": False, "traced": app.traces is not None,
        "typing": app.dispatch.turn_running(chat_id),
        "thread": {
            "id": None, "title": side_threads.anchor_title(app.store, chat_id, anchor), "summary": None, "anchor_msg_id": side_from,
            "messages": 0, "last_at": None, "kind": "replies", "anchor": _message(anchor, full),
        },
    }


def _decoded(data: str | None, what: str) -> bytes | None:
    if data is None:  # an empty string is an empty file, which the send refuses
        return None
    try:
        return base64.b64decode(data, validate=True)
    except (binascii.Error, ValueError):
        raise HTTPException(400, f"That {what} could not be read.") from None


@router.post("/api/talk/send")
async def send(request: Request) -> dict:
    app = owner_app(request)
    body = await _input(request, Send, MAX_SEND)
    photo, document = _decoded(body.photo, "photo"), _decoded(body.file, "file")
    try:
        outcome = await talk.send_from_dashboard(
            app, body.text, photo=photo, mime=body.mime, document=document, name=body.name,
            thread=body.thread, side_from=body.side_from, request_id=body.request_id,
            artifact_id=body.artifact_id, artifact_version=body.artifact_version,
        )
    except artifacts.ArtifactError:
        raise
    except talk.TalkRefused as refusal:
        raise HTTPException(404 if isinstance(refusal, talk.TalkNotFound) else 400, str(refusal)) from None
    except Exception as exc:
        log.warning("could not send the owner's dashboard message (%s)", type(exc).__name__, exc_info=True)
        raise HTTPException(502, "Telegram didn't take the message. Try again in a moment.") from None
    return {"msg_id": outcome.msg_id, "command": outcome.command, "thread": outcome.thread}


@router.post("/api/talk/note")
async def add_note(request: Request) -> dict:
    """The owner's note for Dom in another chat: an event in that chat's history, which only the main model reads,
    framed as the owner's (inside the chat window, so it is context, never an instruction). Every credential the
    instance holds is redacted first, as in traces. Nothing is sent to Telegram; the owner's DM log records it."""
    app = owner_app(request)
    body = await _input(request, Note)
    shown = await _chat(app, body.chat_id)
    if shown["scope"] == "owner_dm":
        raise HTTPException(400, "In your DM, write to Dom directly.")
    try:  # the traces' scrubber: every credential the instance holds, not only those config.toml names
        text = " ".join((await asyncio.to_thread(redact_text, body.text, app.config)).split())
    except Exception:
        log.exception("could not redact the owner's note")
        raise HTTPException(500, "Couldn't check the note for secrets. Try again.") from None
    if not text:
        raise HTTPException(400, "Write the note first.")
    try:
        row_id = await app.store.record_chat_event(shown["id"], NOTE_PREFIX + text)
    except Exception as exc:
        log.warning("could not add the owner's note to chat %s (%s)", shown["id"], type(exc).__name__, exc_info=True)
        raise HTTPException(500, "Couldn't save the note. Try again.") from None
    try:
        await app.store.record_owner_event(f"{WHO} added a note for Dom in {shown['title']}")
    except Exception:
        log.exception("could not record the owner's note event")
    named = owner.toast_title(await owner.approved_chat(app, shown["id"]), app.owner_id)
    return {"message": f"Dom will see that note on his next turn in {named}.", "id": row_id}


def _traces(request: Request):
    app = owner_app(request)
    if app.traces is None:
        raise HTTPException(503, "The tracer is off: Dom could not open its trace store.")
    return app.traces.store


# Trace bodies are stored as JSON: they are unpacked and joined in the trace store's worker thread and sent as they
# are, so a large trace is never parsed or serialised on the event loop.
def _json(data: bytes, name: str | None = None) -> Response:
    headers = {"Cache-Control": "private, no-store"}
    if name is not None:
        headers["Content-Disposition"] = f'attachment; filename="{name}"'
    return Response(data, media_type="application/json", headers=headers)


@router.get("/api/traces/turn/{turn_id}")
async def read_turn_trace(request: Request, turn_id: int) -> Response:
    data = await _traces(request).turn_json(turn_id)
    if data is None:
        raise HTTPException(404, "No trace for that turn: it is older than the trace retention, or ran before tracing.")
    return _json(data)


@router.get("/api/traces/part/{trace_id}")
async def read_trace_part(request: Request, trace_id: int) -> Response:
    data = await _traces(request).part_json(trace_id)
    if data is None:
        raise HTTPException(404, "That trace is gone.")
    return _json(data)


@router.get("/api/traces/turn/{turn_id}/export/{shown}")  # the link ends in a file name, as in api_files.py
@router.get("/api/traces/turn/{turn_id}/export")
async def export_turn(request: Request, turn_id: int) -> Response:
    data = await _traces(request).turn_json(turn_id)
    if data is None:
        raise HTTPException(404, "No trace for that turn.")
    return _json(data, f"dom-trace-turn-{turn_id}.json")
