"""JSON API for chats on the dashboard (Talk's switcher and chat info, and All chats): every approved chat with its
presence, preset and sliders, the everywhere preset and vibe, and the sticker sets.

Each write runs the same dom.telegram.owner function the Telegram buttons use, so every
check and owner event is shared. A write answers with its message and the fresh page data. A write that did nothing
(an unknown chat, a preset that is gone) is a 4xx carrying that message. `/api/chats` carries only counts and titles;
`/api/chats/list`, the switcher, adds each chat's last line, one line as the conversation shows it. A chat's recent
messages are their own read: the owner's DM in full, every other chat one line per message, as Home shows Dom's
replies; the dashboard is not a place to read friends' chats.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Literal

from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from dom import tracer, traits
from dom.plugins import uploads
from dom.mind import switch_for
from dom.reachability import check_reachability
from dom.telegram import owner
from dom.traits import NAMES
from dom.web import owner_queue
from dom.web.api import _line, _local, _when, chat_summary
from dom.web.api_talk import _media, _message_turns
from dom.web.chat_photos import ChatPhotos
from dom.web.model_settings import _input
from dom.web.shared import WHO, _chats, _title, owner_app, presence_rows
from dom.web.studio_settings import MediaStanding, media_standing

router = APIRouter()
log = logging.getLogger("dom.web")
STICKER_PREVIEWS = "/api/stickers/previews"
STICKER_SETS = "/api/stickers/sets"
CHAT_LIST = "/api/chats/list"
CHAT_PHOTO = "/api/chats/photo"
GUARDED_GETS = {CHAT_LIST, CHAT_PHOTO}
JSON_POSTS = {
    "/api/chats/action", "/api/chats/preset", "/api/chats/traits", "/api/chats/traits/reset",
    "/api/chats/reachability", "/api/chats/hide", "/api/chats/forget", "/api/chats/fresh", "/api/chats/check-back",
    "/api/stickers", "/api/stickers/refresh", "/api/stickers/name", "/api/presets/classic-moods",
}
ChatId = int


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)  # no coercion: true is not a slider value


class ChatAction(Strict):
    chat_id: ChatId
    action: Literal["wake", "sleep", "leave"]


class PresetUpdate(Strict):
    chat_id: ChatId | Literal["all"]
    preset: str = Field(max_length=64)  # "" clears it; "auto" is for everywhere only


class TraitsUpdate(Strict):
    chat_id: ChatId
    traits: dict[str, int | float] = Field(min_length=1, max_length=len(NAMES))


class TraitsReset(Strict):
    chat_id: ChatId


class FreshStart(Strict):
    chat_id: ChatId
    undo: bool = False


class StickerChange(Strict):
    action: Literal["add", "remove"]
    name: str = Field(min_length=1, max_length=200)


class StickerName(Strict):
    set: str = Field(min_length=1, max_length=64)
    index: int | None = None  # a sticker of the set by its place, as the set's detail lists them; none names the set
    name: str = Field(max_length=200)  # blank clears it; Dom's code checks its own, shorter limit


class Nothing(Strict):
    pass


class CheckBack(Strict):
    chat_id: ChatId
    on: bool


class ChatHide(Strict):
    chat_id: ChatId
    hidden: bool = True


class ChatForget(Strict):
    chat_id: ChatId
    delete_history: bool = False
    confirm: bool = False


async def _unreachable_rows(app, *, include_hidden: bool = False) -> list[dict]:
    now = app.dispatch.now()
    tz = app.dispatch.presence.tz
    rows = await app.store.list_unreachable_chats(include_hidden=include_hidden)
    return [
        {
            "id": int(row["chat_id"]),
            "title": _title(row, app.owner_id),
            "scope": app.store.scope_for(
                row["chat_id"], row["chat_type"] or ("group" if int(row["chat_id"]) < 0 else "private"),
            ),
            "prior_status": row["authorization_status"],
            "reason": row["unreachable_reason"],
            "since": _when(_local(row["unreachable_at"], tz), now.astimezone(tz)) if row["unreachable_at"] else "",
            "hidden": row["hidden"],
        }
        for row in rows
    ]


def _checks_back(rules: list[dict], chat_id: int) -> bool:
    """Whether Dom may check back in this chat: no switch says never for it, for everywhere, or (in a friend's DM)
    for that person."""
    return switch_for(rules, "never", "follow_up", chat_id, chat_id if chat_id > 0 else None) is None


async def _view(app) -> dict:
    data = await _chats(app)
    now = app.dispatch.now()
    tz = app.dispatch.presence.tz
    vibe = data["vibe"]
    rules = await app.store.mind_rules()
    return {
        "chats": [
            {
                "id": row["id"], "title": row["title"], "scope": row["scope"], "state": row["state"], "until": row["when"],
                "unread": row["unread"],
                "preset": {"name": row["preset"].name, "title": row["preset"].title} if row["preset"] else None,
                "own_preset": row["own_preset"],
                "task": {"reason": row["task"].reason, "until": row["task_until"]} if row["task"] else None,
                "sliders": [{"name": name, "value": round(value, 2), "custom": custom} for name, value, custom in row["sliders"]],
                "check_back": _checks_back(rules, row["id"]),
            }
            for row in data["rows"]
        ],
        "unreachable": await _unreachable_rows(app),
        "presets": [{"name": item.name, "title": item.title, "description": item.description} for item in data["presets"]],
        "everywhere": data["everywhere"],
        "pending": data["pending"],
        "vibe": {
            "mode": vibe.mode, "title": vibe.preset.title if vibe.preset else "",
            "description": vibe.preset.description if vibe.preset else "", "reason": vibe.reason, "source": vibe.source,
            "since": _when(vibe.since.astimezone(tz), now.astimezone(tz)) if vibe.since else "",
        },
        "stickers": data["stickers"],
    }


@router.get("/api/chats")
async def read_chats(request: Request) -> dict:
    return await _view(owner_app(request))


def _list_title(chat: dict, owner_id: int) -> str:
    """The chat's name as the list shows it: never its id, which shared._title falls back to for a chat with no name."""
    if chat["id"] == owner_id:
        return "Your DM"
    title = chat["title"]
    if title == str(chat["id"]) or title.endswith(f" {chat['id']}"):
        return "A group with no name" if chat["id"] < 0 else "A friend's DM"
    return title


@router.get(CHAT_PHOTO)
async def chat_photo(request: Request, chat_id: int) -> Response:
    """Only the owner's switcher can request a thumbnail, and only for a listed conversation."""
    app = owner_app(request)
    if chat_id == app.owner_id or not await app.store.is_listed_chat(chat_id):
        raise HTTPException(404, "Unknown chat.")
    state = request.app.state
    if not hasattr(state, "chat_photos"):
        state.chat_photos = ChatPhotos()
    photo = await state.chat_photos.read(app.bot, chat_id)
    if photo and not await app.store.is_listed_chat(chat_id):
        raise HTTPException(404, "Unknown chat.")
    return Response(photo, media_type="image/jpeg") if photo else Response(status_code=204)


@router.get(CHAT_LIST)
async def list_chats(request: Request, panel: bool = True) -> dict:
    """The chat switcher: every approved chat with its presence, unread count and last line, the owner's DM first and
    then the most recent. A last line is what the conversation itself shows for that chat: the owner's DM and any other
    chat as one line (`_line`), with who wrote it; a private-scope message never reaches another chat's line (the
    store hides it). `more` counts the chats Dom can't reach, and the hidden ones, which live on All chats."""
    app = owner_app(request)
    rows = await presence_rows(app)
    if not any(row["id"] == app.owner_id for row in rows):
        rows.insert(0, {"id": app.owner_id, "title": "Your DM", "scope": "owner_dm", "state": "offline", "when": ""})
    chats, order = [], {}
    for row in rows:
        chat_id = row["id"]
        unread = 0 if chat_id == app.owner_id else (await app.store.get_unread(chat_id))[0]
        newest, _ = await app.store.get_recent_chat_messages(chat_id, 1)
        last = newest[0] if newest else None
        own = chat_id == app.owner_id
        order[chat_id] = (last.created_at, last.id) if last is not None else ("", 0)
        chats.append({
            "id": chat_id, "title": _list_title(row, app.owner_id), "scope": row["scope"],
            "state": row["state"], "until": row["when"], "unread": unread,
            "typing": app.dispatch.turn_running(chat_id),
            "last": {
                "who": "Dom" if last.role == "assistant" else "You" if own else (last.sender_name or "Someone"),
                "text": _line(last), "at": last.created_at,
            } if last is not None else None,
        })
    owner_dm = [chat for chat in chats if chat["id"] == app.owner_id]
    others = sorted(
        (chat for chat in chats if chat["id"] != app.owner_id),
        key=lambda chat: order[chat["id"]], reverse=True,
    )
    gone = await app.store.list_unreachable_chats(include_hidden=True)
    # A side panel failure must not prevent the list from dropping revoked rooms.
    summary = None
    if panel:
        try:
            async with asyncio.timeout(2):
                now = app.dispatch.now().astimezone(app.dispatch.presence.tz)
                queue = await owner_queue.read(app, summaries=True)
                queue.pop("sending")
                vibe = await traits.vibe(app.home, app.store, now)
                summary = await chat_summary(app, rows, now, queue=queue, vibe=vibe)
        except Exception:
            log.exception("could not load the DM panel")
    return {
        "summary": summary,
        "chats": owner_dm + others,
        "more": {"unreachable": sum(not row["hidden"] for row in gone), "hidden": sum(bool(row["hidden"]) for row in gone)},
    }


@router.get("/api/chats/unreachable")
async def read_unreachable_chats(request: Request, include_hidden: bool = Query(False)) -> dict:
    app = owner_app(request)
    return {"unreachable": await _unreachable_rows(app, include_hidden=include_hidden)}


@router.post("/api/chats/reachability")
async def run_reachability(request: Request) -> dict:
    app = owner_app(request)
    await _input(request, Nothing)
    summary = await check_reachability(app)
    message = f"Checked {summary['checked']} chat{'s' * (summary['checked'] != 1)}; {summary['unreachable']} not reachable."
    return {"message": message, "summary": summary, **await _view(app)}


@router.post("/api/chats/hide")
async def hide_chat(request: Request) -> dict:
    app = owner_app(request)
    update = await _input(request, ChatHide)
    if update.chat_id == app.owner_id:
        raise HTTPException(409, "Cannot hide your own DM.")
    if not await app.store.hide_chat(update.chat_id, update.hidden):
        raise HTTPException(404, "Unknown chat, or one Dom can still reach.")
    label = "Hid" if update.hidden else "Restored"
    await owner.record_event(app, f"{WHO} {label.lower()} chat {update.chat_id}")
    return await _done(app, f"{label} chat.")


@router.post("/api/chats/forget")
async def forget_chat(request: Request) -> dict:
    app = owner_app(request)
    update = await _input(request, ChatForget)
    if update.chat_id == app.owner_id:
        raise HTTPException(409, "Cannot forget your own DM.")
    if update.delete_history and not update.confirm:
        raise HTTPException(422, "Confirm history deletion before forgetting this chat's messages.")
    # Before the forget drops the migration records; never the supergroup an old group became.
    aliases = await app.store.chat_ids_merged_into(update.chat_id)
    if not await app.store.forget_chat(update.chat_id, delete_history=update.delete_history):
        raise HTTPException(404, "Unknown chat, or one Dom can still reach.")
    await uploads.sweep(app)  # its plugin pages' uploads: the forget deleted their rows
    detail = " and deleted its history" if update.delete_history else " (history kept)"
    if update.delete_history:
        try:  # its debug traces hold its messages too, under every id it had
            if app.traces is not None:
                await app.traces.forget(aliases)
            else:  # the tracer did not open: traces.db may still hold this chat
                await tracer.forget_stored(app.store.home, aliases)
        except Exception:
            log.exception("could not delete the traces of forgotten chat %s", update.chat_id)
            try:
                tracer.save_pending_forget(app.store.home, aliases)
            except OSError:
                log.exception("could not save the pending trace deletion for chat %s", update.chat_id)
            await owner.record_event(app, f"{WHO} forgot chat {update.chat_id}{detail}, but its debug traces were not deleted")
            raise HTTPException(
                500, "Forgot the chat and its history, but its debug traces were not deleted. Dom will delete them "
                "the next time he starts; until then they are in traces.db.",
            ) from None
    await owner.record_event(app, f"{WHO} forgot chat {update.chat_id}{detail}")
    return await _done(app, f"Forgot chat{detail}.")


RECENT_MESSAGES = 20


async def _scope(app, chat_id: int) -> str:
    """The scope of an approved or unreachable chat; 404 for one the bot has no row for."""
    chat = next((row for row in (await _chats(app))["rows"] if row["id"] == chat_id), None)
    if chat is not None:
        return chat["scope"]
    unreachable = await app.store.list_unreachable_chats(include_hidden=True)
    match = next((row for row in unreachable if int(row["chat_id"]) == chat_id), None)
    if match is None:
        raise HTTPException(404, "Unknown chat.")
    return app.store.scope_for(chat_id, match["chat_type"] or ("group" if chat_id < 0 else "private"))


@router.get("/api/chats/{chat_id}/media")
async def read_media_standing(request: Request, chat_id: int) -> MediaStanding:
    """What studio media this chat has used and has left, against the limits of its own scope (owner DM, friend DM or
    group) and its own deliveries. Owner only, like every dashboard route."""
    app = owner_app(request)
    return await media_standing(app, await _scope(app, chat_id), chat_id)


@router.get("/api/chats/{chat_id}/messages")
async def read_messages(
    request: Request,
    chat_id: int,
    limit: int = Query(RECENT_MESSAGES, ge=1, le=100),
    before: int | None = Query(None, ge=1),
) -> dict:
    app = owner_app(request)
    scope = await _scope(app, chat_id)
    full = scope == "owner_dm"
    tz = app.dispatch.presence.tz
    now = app.dispatch.now().astimezone(tz)
    rows, next_before = await app.store.get_recent_chat_messages(chat_id, limit, before_id=before)
    turns = await _message_turns(app, chat_id, rows) if full else {}
    return {
        "chat_id": chat_id,
        "full": full,
        "messages": [{
            "id": row.id,
            "who": "Dom" if row.role == "assistant" else "You" if full else (row.sender_name or "Someone"),
            "mine": row.role == "assistant",
            "text": row.text if full else _line(row),
            "at": _when(_local(row.created_at, tz), now),
            # The owner's DM only: what the bubbles need (the exact time, where it was written, any media) and, on
            # Dom's messages, the turn that sent them.
            **({
                "iso": row.created_at, "origin": row.origin, "edited": bool(row.is_edited), "media": _media(row),
                "turn": turns.get(row.id),
            } if full else {}),
        } for row in rows],
        "next_before": next_before,
        "has_more": next_before is not None,
    }


async def _done(app, message: str) -> dict:
    return {"message": message, **await _view(app)}


@router.post("/api/chats/action")
async def chat_action(request: Request) -> dict:
    app = owner_app(request)
    update = await _input(request, ChatAction)
    if update.action == "leave":
        message, left = await owner.leave_chat(app, update.chat_id, WHO)
        if not left:
            raise HTTPException(409, message[:1].upper() + message[1:])
        return await _done(app, message)
    result = await owner.override_chat(app, update.chat_id, f"/{update.action}", WHO)
    if result is None:
        raise HTTPException(404, "Unknown chat.")
    return await _done(app, result.message)


@router.post("/api/chats/preset")
async def set_preset(request: Request) -> dict:
    app = owner_app(request)
    update = await _input(request, PresetUpdate)
    if update.chat_id == "all":
        message = await owner.set_global_preset(app, update.preset, WHO)
    else:
        chat = await owner.approved_chat(app, update.chat_id)
        message = await owner.set_preset(app, chat, update.preset) if chat is not None else None
    if message is None:
        raise HTTPException(422, "Preset or chat unavailable.")
    return await _done(app, message)


@router.post("/api/presets/classic-moods")
async def add_classic_moods(request: Request) -> dict:
    """The Home notice's "Add the moods" button: the one tap that changes an owner's Classic file (traits.add_classic_moods)."""
    app = owner_app(request)
    await _input(request, Nothing)
    try:
        await asyncio.to_thread(traits.add_classic_moods, app.home)
    except traits.MoodsRefused as exc:
        raise HTTPException(409, str(exc)) from exc
    except OSError:
        log.exception("could not add the moods to the Classic preset")
        raise HTTPException(500, "Couldn't save Classic. Nothing was changed.") from None
    log.info("the owner added the moods to the Classic preset")
    return {"message": "Added the moods to Classic."}


@router.post("/api/chats/traits")
async def set_traits(request: Request) -> dict:
    app = owner_app(request)
    update = await _input(request, TraitsUpdate)
    chat = await owner.approved_chat(app, update.chat_id)
    message = await owner.set_traits(app, chat, update.traits) if chat is not None else None
    if message is None:
        raise HTTPException(422, "Traits or chat unavailable.")
    return await _done(app, message)


@router.post("/api/chats/traits/reset")
async def reset_traits(request: Request) -> dict:
    app = owner_app(request)
    update = await _input(request, TraitsReset)
    chat = await owner.approved_chat(app, update.chat_id)
    message = await owner.reset_traits(app, chat) if chat is not None else None
    if message is None:
        raise HTTPException(422, "Traits or chat unavailable.")
    return await _done(app, message)


@router.post("/api/chats/fresh")
async def fresh_start(request: Request) -> dict:
    """Start any approved chat's window from now, or undo the last start. Nothing is deleted; Dom is told in that chat."""
    app = owner_app(request)
    update = await _input(request, FreshStart)
    message = await owner.fresh_start(app, update.chat_id, WHO, undo=update.undo)
    if message is None:
        raise HTTPException(404, "Unknown chat.")
    return await _done(app, message)


@router.post("/api/chats/check-back")
async def set_check_back(request: Request) -> dict:
    """The chat's own follow-up switch (cross-chat initiative §5.4): off saves a rule for this chat alone that Dom
    never checks back there, enforced in code (dom.follow_ups); on revokes it. Listed on Between chats as well."""
    app = owner_app(request)
    update = await _input(request, CheckBack)
    if (chat := await owner.approved_chat(app, update.chat_id)) is None:
        raise HTTPException(404, "Unknown chat.")
    chat_id, now = int(chat["chat_id"]), app.dispatch.now()
    if update.on:
        await app.store.revoke_chat_switches(chat_id, "follow_up", now)
        message = "Dom may check back here."
        if not _checks_back(await app.store.mind_rules(), chat_id):
            message = "Another rule still stops it: one about everything here, everywhere or this person. See Between chats."
    else:
        await app.store.add_mind_rule(now, scope="chat", effect="never", kind="follow_up", chat_id=chat_id,
                                      source="dashboard")
        message = "Dom won't check back here."
    return await _done(app, message)


@router.post("/api/stickers")
async def change_stickers(request: Request) -> dict:
    app = owner_app(request)
    update = await _input(request, StickerChange)
    before = app.stickers.names()
    message = await owner.change_sticker_set(app, update.action, update.name)
    return {**await _done(app, message), "changed": app.stickers.names() != before}


@router.post("/api/stickers/refresh")
async def refresh_stickers(request: Request) -> dict:
    app = owner_app(request)
    await _input(request, Nothing)
    return await _done(app, await owner.refresh_sticker_descriptions(app))


@router.get(STICKER_PREVIEWS)
async def sticker_previews(request: Request) -> dict:
    names, pending = owner_app(request).stickers.dashboard_previews()
    return {"previews": {name: f"{STICKER_PREVIEWS}/{name}" for name in names}, "pending": pending}


@router.get(f"{STICKER_PREVIEWS}/{{name}}")
async def sticker_preview(request: Request, name: str) -> Response:
    data = owner_app(request).stickers.preview(name)
    if data is None:
        raise HTTPException(404, "No sticker preview available.")
    return Response(data, media_type="image/webp")  # dashboard middleware supplies no-store


@router.post("/api/stickers/name")
async def name_sticker(request: Request) -> dict:
    """The owner's own name for a listed set or one of its stickers, which wins over Dom's description. Answers with
    the set's fresh detail."""
    app = owner_app(request)
    update = await _input(request, StickerName)
    try:
        message = await owner.name_sticker(app, update.set, update.index, update.name)
    except ValueError as error:
        raise HTTPException(400, str(error)) from None
    except OSError:
        raise HTTPException(500, "Couldn't save sticker names.") from None
    return {"message": message, **_sticker_set(app, update.set)}


@router.get(f"{STICKER_SETS}/{{name}}")
async def sticker_set_detail(request: Request, name: str) -> dict:
    return _sticker_set(owner_app(request), name)


def _sticker_set(app, name: str) -> dict:
    detail = app.stickers.dashboard_set(name)
    if detail is None:
        raise HTTPException(404, "Sticker set is not listed.")
    rows = detail["stickers"]
    return {
        **detail,
        "stickers": None if rows is None else [
            {**row, "thumbnail": f"{STICKER_SETS}/{name}/thumbnail/{index}" if row["thumbnail"] else None}
            for index, row in enumerate(rows)
        ],
    }


@router.get(f"{STICKER_SETS}/{{name}}/thumbnail/{{index}}")
async def sticker_thumbnail(request: Request, name: str, index: int) -> Response:
    data = owner_app(request).stickers.thumbnail(name, index)
    if data is None:
        raise HTTPException(404, "No sticker thumbnail available.")
    return Response(data, media_type="image/webp")
