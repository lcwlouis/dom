"""Owner-only JSON API for the Between chats log (cross-chat initiative §5.3): one row per thing Dom noticed or did
between his chats, newest first, with where it came from, where it went, why and what became of it."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Literal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Query, Request
from pydantic import Field

from dom import started
from dom.mind import CODE_ASK, describe_rule
from dom.store.store import UNSEND_WINDOW
from dom.telegram import owner
from dom.web.model_settings import _input
from dom.web.shared import Strict, StrictTypes, owner_app

router = APIRouter()
PREFIX = "/api/between-chats"
GUARDED_GETS = {PREFIX, f"{PREFIX}/older"}  # gists and names from other chats: same-site browsers only, like the chat list
JSON_POSTS = {f"{PREFIX}/unsend", f"{PREFIX}/rule/remove", f"{PREFIX}/pass-on", f"{PREFIX}/started",
              f"{PREFIX}/quiet/lift"}
ID = Field(gt=0, lt=2**63)
PAGE = 100  # rows per page of the log


class Unsend(Strict):
    id: int = ID  # the delivery's number


class RemoveRule(Strict):
    id: int = ID


class PassOn(StrictTypes):
    chat_id: int = Field(gt=-(2**63), lt=2**63)
    on: bool


class LiftQuiet(StrictTypes):
    chat_id: int = Field(gt=-(2**63), lt=2**63)


class RateStarted(Strict):
    id: int = ID
    verdict: Literal["good", "not_this"] | None  # None takes it back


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

_FOLLOW_UP_STATES = {
    "open": "Will check back",
    "acting": "Checking back soon",
    "waiting": "Shown to you first",  # carried to their DM: its preview or card in your DM
    "done": "Checked back",
    "dropped": "Not checking back",
}
_SHADOW_FOLLOW_UP_STATES = {
    "open": "Would check back",
    "acting": "Would check back",
    "done": "Would have checked back",
    "dropped": "Would not have checked back",
}
_NEWS_STATES = {
    "open": "Weighing it up",
    "acting": "Will ask you on a card",
    "waiting": "Waiting for your OK",
    "done": "Passed on",
    "dropped": "Not passed on",
}
_SHADOW_NEWS_STATES = {
    "open": "Would weigh it up",
    "acting": "Would ask you on a card",
    "waiting": "Would ask you on a card",
    "done": "Would have asked you on a card",
    "dropped": "Would not have passed it on",
}


# The log's "why" and drop reasons are written for the turn log ("mentioned the owner; Jev: asking (0.79)", "limit").
# The page says them as plain words for the owner: Jev's answer as what it means, without its confidence, and "you".
_DROP_REASONS = {
    "limit": "too many alerts already today", "expired": "it expired", "cancelled": "you cancelled it",
    "refused": "you said no", "answered": "it was answered meanwhile",
}
_JEV_SAYS = {
    "asking": "someone seemed to be asking for you", "urgent": "it looked urgent", "no": "nobody seemed to need you",
    "mention": "you were only mentioned", "later": "not a good time yet", "yes": "it seemed so",
}
_JEV_ANSWER = re.compile(r"\bJev: ([a-z_]+) \(?(?:0|1)\.\d+\)?")
_JEV_ASIDE = re.compile(r"\s*\(Jev:[^)]*\)")  # "not news worth passing on (Jev: no 0.81)": the words already say it
_JEV_SCORES = re.compile(r"\bJev: (still open|news) [01]\.\d+, (?:fits|open) [01]\.\d+,? ?")
_OWNER = ((re.compile(r"\bthe owner's\b"), "your"), (re.compile(r"\bthe owner\b"), "you"),
          (re.compile(r"\bhimself\b"), "yourself"))


def plain(text: str | None) -> str:
    """A log line in the owner's words. Unknown wording passes through, with only "the owner" and Jev's numbers changed."""
    if not text:
        return ""
    text = _DROP_REASONS.get(text, text)
    text = _JEV_ASIDE.sub("", text)
    text = _JEV_SCORES.sub(
        lambda m: "still open and a good time; " if m.group(1) == "still open" else "news worth passing on; ", text)
    text = _JEV_ANSWER.sub(lambda m: _JEV_SAYS.get(m.group(1), f"Dom's read: {m.group(1).replace('_', ' ')}"), text)
    text = text.replace("Jev gave no answer", "Dom couldn't judge it").replace("Jev could not weigh", "Dom couldn't weigh")
    for pattern, words in _OWNER:
        text = pattern.sub(words, text)
    return re.sub(r"(?:;\s*){2,}", "; ", text).strip(" ;,")


def _local(value: str | None, tz: ZoneInfo) -> str | None:
    return datetime.fromisoformat(value).astimezone(tz).strftime("%d %b %H:%M") if value else None


def _row(app, item: dict, tz: ZoneInfo, now: datetime, people: dict[int, list[str]]) -> dict:
    said_by = item["said_by"]
    labels = [] if said_by is None else ["You"] if said_by == app.owner_id else [
        label for label in people.get(said_by, ()) if not label.lstrip("@-").isdigit()
    ]  # a name that is only a number says nothing
    owner_dm = item["source_chat_id"] == app.owner_id
    expired = item["state"] in ("open", "acting", "waiting") and datetime.fromisoformat(item["expires_at"]) <= now
    state = "expired" if expired else item["state"]
    follow_up = item["kind"] == "follow_up"
    news = item["kind"] == "news"
    labels_for = {
        "follow_up": (_FOLLOW_UP_STATES, _SHADOW_FOLLOW_UP_STATES), "news": (_NEWS_STATES, _SHADOW_NEWS_STATES),
    }.get(item["kind"], (_STATES, _SHADOW_STATES))[bool(item["shadow"])]
    label = labels_for.get(item["state"], item["state"])
    carried = [delivery for delivery in item["deliveries"] if delivery["kind"] == "message"]
    # a follow-up's message to their DM is Dom's own, and news is not an answer: neither is the owner's answer
    answers = [] if follow_up or news else carried
    if expired:
        label = ("Would have expired" if item["shadow"] else "Expired without an answer") if item["kind"] == "ask" else "Expired"
    elif follow_up and any(delivery["unsent_at"] is not None for delivery in carried):
        label = "Checked back, then you unsent it"
    elif any(delivery["status"] == "sent" and delivery["unsent_at"] is None for delivery in answers):
        label = "Passed your answer on"
    elif any(delivery["unsent_at"] is not None for delivery in answers):
        label = "Your answer was unsent"
    elif any(delivery["status"] in ("queued", "sending", "awaiting_approval") for delivery in answers):
        label = "Passing your answer on"
    return {
        "id": item["id"],
        "kind": item["kind"],
        "what": "Asked for you" if item["gist"] == CODE_ASK else item["gist"],
        "who": labels[0] if labels else "",
        "source": "Your DM" if owner_dm else item["chat_title"] or item["source_title"],
        "source_scope": item["source_scope"],
        "chat_id": item["source_chat_id"],
        "source_msg_id": item["source_msg_id"],
        "target": "Your DM" if item["kind"] == "ask" else _target(app, item, people),
        "due": _local(item["due_at"], tz) if follow_up else None,
        "why": plain(item["why"]),
        "state": state,
        "state_label": label,
        "drop_reason": plain(item["drop_reason"]),
        "shadow": bool(item["shadow"]),
        "at": _local(item["created_at"], tz),
        "updated_at": _local(item["updated_at"], tz),
        "deliveries": [{
            "id": delivery["id"], "kind": delivery["kind"], "status": delivery["status"],
            "drop_reason": plain(delivery["drop_reason"]), "at": _local(delivery["updated_at"], tz),
            "to": "Your DM" if delivery["kind"] != "message" else delivery["target_title"] or "",
            "unsent_at": _local(delivery["unsent_at"], tz),
            "may_unsend": delivery["kind"] == "message" and delivery["status"] == "sent" and delivery["unsent_at"] is None
            and now - datetime.fromisoformat(delivery["updated_at"]) < UNSEND_WINDOW,
        } for delivery in item["deliveries"]],
    }


def _target(app, item: dict, people: dict[int, list[str]]) -> str:
    """Where a follow-up or news goes: the chat by its title (a friend's DM by their name); the owner's DM is "Your DM"."""
    target = item.get("target_chat_id")
    if target is None:
        return ""
    if target == app.owner_id:
        return "Your DM"
    if target == item["source_chat_id"]:
        return "the same chat"
    if title := item["target_title"]:
        return title
    labels = people.get(target) if target > 0 else None
    return f"{labels[0]}'s DM" if labels else ""


async def _rows(app, before: int | None) -> dict:
    """One page of the log, newest first: the rows older than `before` (the newest when None), and `next_before`, the
    last row's number, when older ones remain."""
    tz = ZoneInfo(app.config.timezone)
    now = app.dispatch.now()
    items = await app.store.mind_log(PAGE + 1, before)
    page = items[:PAGE]
    people = await app.store.person_labels_many(
        person for item in page for person in (item["said_by"], item["target_chat_id"])
        if person and person > 0 and person != app.owner_id
    )
    return {
        "items": [_row(app, item, tz, now, people) for item in page],
        "next_before": page[-1]["id"] if len(items) > PAGE else None,
    }


async def _chats(app) -> list[dict]:
    """Every approved chat other than the owner's DM, with its own switch: the log may show none of its rows."""
    chats = []
    for chat in await app.store.list_approved_chats():
        chat_id = int(chat["chat_id"])
        if chat_id == app.owner_id:
            continue  # nothing is passed on from the owner's own DM, so there is no switch to draw
        chats.append({
            "chat_id": chat_id, "title": owner.display_title(chat, app.owner_id),
            "scope": app.store.scope_for(chat_id, chat["chat_type"]), "pass_on": bool(chat["may_pass_on"]),
        })
    return chats


async def _started(app) -> list[dict]:
    """What Dom started on his own in any chat, for the owner to rate: the newest, and all he turned down."""
    tz = ZoneInfo(app.config.timezone)
    return [
        {
            "id": row["id"], "kind": row["kind"],
            "chat": owner.display_title({"chat_id": row["chat_id"], "title": row["chat_title"]}, app.owner_id),
            "text": " ".join((row["text"] or row["gist"]).split())[:400], "at": _local(row["sent_at"], tz),
            "verdict": row["verdict"],
            "asked": " ".join((row["asked"] or "").split())[:200] if row["verdict"] == "not_this" else "",
        }
        for row in await app.store.started_log(started.LOG_SIZE)
    ]


async def _quiet(app) -> list[dict]:
    """The chats that told Dom to be quiet, while that pauses his openers."""
    tz = ZoneInfo(app.config.timezone)
    titles = {int(chat["chat_id"]): owner.display_title(chat, app.owner_id) for chat in await app.store.list_approved_chats()}
    return [
        {"chat_id": row["chat_id"], "chat": titles[row["chat_id"]], "until": _local(row["until"], tz),
         "asked": " ".join((row["asked"] or "").split())[:200]}
        for row in await app.started.pauses() if row["chat_id"] in titles
    ]


async def _view(app) -> dict:
    tz = ZoneInfo(app.config.timezone)
    rules = []
    current = await app.store.mind_rules()
    people = await app.store.person_labels_many(rule["person_id"] for rule in current if rule["person_id"] is not None)
    for rule in current:
        labels = people.get(rule["person_id"])
        rules.append({
            "id": rule["id"], "text": describe_rule(rule, {"person": labels[0] if labels else "someone"}),
            "source": rule["source"], "at": _local(rule["created_at"], tz),
        })
    return {
        "pings": app.config.between_chats.pings,
        "follow_ups": app.config.between_chats.follow_ups,
        "pass_on": app.config.between_chats.pass_on,
        "rules": rules,
        "chats": await _chats(app),
        "started": await _started(app),
        "quiet": await _quiet(app),
        **await _rows(app, None),
    }


@router.get(PREFIX)
async def read_between_chats(request: Request) -> dict:
    return await _view(owner_app(request))


@router.get(PREFIX + "/older")
async def read_older(request: Request, before: int = Query(ge=1, lt=2**63)) -> dict:
    """The page of rows older than `before`: the `next_before` of the page the owner is looking at."""
    return await _rows(owner_app(request), before)


@router.post(PREFIX + "/unsend")
async def unsend(request: Request) -> dict:
    """Take back a message Dom sent to another chat, as the preview's Unsend button does."""
    app = owner_app(request)
    update = await _input(request, Unsend)
    message = await app.dispatch.cross_chat.unsend(update.id)
    return {"ok": message.startswith("Unsent."), "message": message, **await _view(app)}


@router.post(PREFIX + "/rule/remove")
async def remove_rule(request: Request) -> dict:
    app = owner_app(request)
    update = await _input(request, RemoveRule)
    removed = await app.store.revoke_mind_rule(update.id, app.dispatch.now())
    return {"ok": removed, "message": "Removed." if removed else "Already removed.", **await _view(app)}


@router.post(PREFIX + "/pass-on")
async def set_pass_on(request: Request) -> dict:
    """The chat's own switch: may what is said there be carried elsewhere in Dom's words."""
    app = owner_app(request)
    update = await _input(request, PassOn)
    changed = await app.store.set_may_pass_on(update.chat_id, update.on)
    message = ("Dom may pass things on from there." if update.on else "Dom won't put what's said there in his words.") \
        if changed else "That chat is gone."
    return {"ok": changed, "message": message, **await _view(app)}


@router.post(PREFIX + "/started")
async def rate_started(request: Request) -> dict:
    """Good or Not this on something Dom started, as the buttons under it in the owner's DM; null takes it back."""
    app = owner_app(request)
    update = await _input(request, RateStarted)
    ok, message = await app.started.rate(update.id, update.verdict)
    return {"ok": ok, "message": message, **await _view(app)}


@router.post(PREFIX + "/quiet/lift")
async def lift_quiet(request: Request) -> dict:
    """Let Dom text a chat first again before its pause is over."""
    app = owner_app(request)
    update = await _input(request, LiftQuiet)
    ok = await app.started.lift(update.chat_id)
    message = "He may text first there again." if ok else "That pause is already over."
    return {"ok": ok, "message": message, **await _view(app)}
