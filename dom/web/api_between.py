"""Owner-only JSON API for the Between chats log (cross-chat initiative §5.3): one row per thing Dom noticed or did
between his chats, newest first, with where it came from, where it went, why and what became of it."""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Request

from dom.mind import CODE_ASK
from dom.web.shared import owner_app

router = APIRouter()
PREFIX = "/api/between-chats"
GUARDED_GETS = {PREFIX}  # gists and names from other chats: same-site browsers only, like the chat list

_STATES = {
    "open": "Telling you",
    "acting": "Telling you",
    "waiting": "Told you, no answer yet",
    "done": "Closed",
    "dropped": "Not sent",
}
_SHADOW_STATES = {
    "open": "Would have told you",
    "acting": "Would have told you",
    "waiting": "Would have told you",
    "done": "Would have told you, then closed",
    "dropped": "Would not have sent it",
}


def _local(value: str | None, tz: ZoneInfo) -> str | None:
    return datetime.fromisoformat(value).astimezone(tz).strftime("%d %b %H:%M") if value else None


async def _row(app, item: dict, tz: ZoneInfo, now: datetime) -> dict:
    labels = await app.store.person_labels(item["said_by"]) if item["said_by"] is not None else []
    expired = item["state"] in ("open", "acting", "waiting") and datetime.fromisoformat(item["expires_at"]) <= now
    state = "expired" if expired else item["state"]
    label = (_SHADOW_STATES if item["shadow"] else _STATES).get(item["state"], item["state"])
    if expired:
        label = "Would have expired" if item["shadow"] else "Expired without an answer"
    return {
        "id": item["id"],
        "kind": item["kind"],
        "what": "Asked for you" if item["gist"] == CODE_ASK else item["gist"],
        "who": labels[0] if labels else "",
        "source": item["chat_title"] or item["source_title"],
        "source_scope": item["source_scope"],
        "source_msg_id": item["source_msg_id"],
        "target": "Your DM" if item["kind"] == "ask" else "",
        "why": item["why"],
        "state": state,
        "state_label": label,
        "drop_reason": item["drop_reason"],
        "shadow": bool(item["shadow"]),
        "at": _local(item["created_at"], tz),
        "updated_at": _local(item["updated_at"], tz),
        "deliveries": [{
            "kind": delivery["kind"], "status": delivery["status"], "drop_reason": delivery["drop_reason"],
            "at": _local(delivery["updated_at"], tz),
        } for delivery in item["deliveries"]],
    }


@router.get(PREFIX)
async def read_between_chats(request: Request) -> dict:
    app = owner_app(request)
    tz = ZoneInfo(app.config.timezone)
    now = app.dispatch.now()
    config = app.config.between_chats
    return {
        "pings": config.pings,
        "items": [await _row(app, item, tz, now) for item in await app.store.mind_log()],
    }
