"""Confirmed changes that outlive their turn (R3, i144).

A turn that sets, moves or cancels a reminder, or calls off a follow-up, commits the change the moment the tool runs,
but the owner hears of it only with the reply, which comes later. A crash, a shutdown or a sleep in between used to
lose that: the turn's tool results lived only in memory, so the next start composed the turn again and made the change
again (a second reminder), or overwrote a newer edit with the old request.

Each such call is noted in the store (`turn_effects`) before it runs and finished with the tool's answer. The reminder
or follow-up the tool writes is bound to the note inside that write's own transaction (`Store.bind_effect`), so the
note says exactly which object the change made, or that it made none: nothing is inferred from lists or text. The note
is forgotten once the turn's reply is settled. A note left behind is read at the chat's next dispatch, never by running
the tool again:

- committed (bound): the owner is told what was done, in the receipt's own words (#457), and what became of it since
  (cancelled, gone off, changed, deleted). The stale request is never applied over a newer state.
- not committed (nothing bound, whether the tool refused or never got to its write): nothing is told, and the turn is
  answered again as usual.
- a change of a kind with no binding is unclear: the owner is asked once, in plain words.

The telling message is tried twice at most; a refused one, or one about a change older than TELL_WITHIN, is put among
the owner's events instead, so a chat is never held up by it.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal

from dom.notice import shorten
from dom.owner_time import day_label
from dom.turn_ledger import Receipt, _receipt_line

log = logging.getLogger(__name__)

# The confirmed changes a turn notes before making them, by tool and action.
JOURNALED: dict[str, frozenset[str]] = {
    "remind": frozenset({"create", "update", "cancel"}),
    "between_chats": frozenset({"drop"}),
}

CUT_OFF_LEAD = "sorry, got cut off there."
ASK_AGAIN = "if there was more in that message, send it again and i'll get to it."
TELL_WITHIN = timedelta(hours=24)  # an older cut-off change goes to the owner's events, not into the chat
MAX_TELL_ATTEMPTS = 2  # the telling message, and one more try: then the owner hears it among his events
_VERB = {("remind", "create"): ("set", "setting"), ("remind", "update"): ("moved", "moving"),
         ("remind", "cancel"): ("cancelled", "cancelling")}
_INFINITIVE = {"set": "set", "moved": "move", "cancelled": "cancel"}

Kind = Literal["done", "not_done", "unclear"]


@dataclass(frozen=True)
class Outcome:
    kind: Kind
    line: str = ""  # what the owner is told (done), or asked (unclear); for not_done, said only beside the others


def journaled(name: str, arguments: str) -> tuple[str, dict] | None:
    """The action and arguments of a call that makes a confirmed change, or None for any other call."""
    actions = JOURNALED.get(name)
    if actions is None:
        return None
    try:
        args = json.loads(arguments or "{}")
    except (ValueError, TypeError):
        return None
    if not isinstance(args, dict):
        return None
    action = args.get("action", "create" if name == "remind" else None)
    return (action, args) if action in actions else None


async def before(app, tool: str, action: str, args: dict) -> dict[str, Any]:
    """What the call's object looked like just before it ran, when it names one (a move or a cancel): for the owner's
    words only. Which object the change made, if any, is never read from here but from its binding (`object_id`)."""
    if tool == "remind" and action in ("update", "cancel"):
        store = app.store
        reminder_id = await store.resolve("r", args.get("id"))
        row = await store.get_reminder(app.owner_id, reminder_id) if reminder_id is not None else None
        return {"text": row["text"]} if row is not None else {}
    return {}


def _due(app, due_at: str) -> str:
    return day_label(_local(app, due_at), clock=True, year=False)


def _named(text: object) -> str:
    return f'"{shorten(str(text), 100)}"' if text else "that reminder"


async def outcome(app, effect: dict) -> Outcome:
    """What a noted change came to (see the module's note). Its binding says whether it committed and to which object;
    the object as it stands now says what became of it since."""
    if effect["tool"] == "remind":
        return await _reminder(app, effect)
    if effect["tool"] == "between_chats":
        return await _dropped(app, effect)
    return Outcome("unclear", "i got cut off partway through a change and can't tell if it went through. want me to "
                              "check and do it again?")


def receipt_for(app, effect: dict) -> Receipt | None:
    """The `Receipt` a confirmed change produced when it committed, or None when uncommitted or of an unknown kind."""
    if effect["object_id"] is None or not effect.get("object"):
        return None
    if effect["tool"] == "remind":
        then = effect["object"]
        return Receipt("remind", effect["action"], "done", {
            "text": then["text"], "when": _local(app, then["due_at"]), "repeat": then["repeat"],
        }, True)
    if effect["tool"] == "between_chats":
        gist = effect["object"].get("gist") or ""
        return Receipt("between_chats", "drop", "done", {
            "result": f'dropped the follow-up "{shorten(gist, 100)}".', "text": gist,
        }, True)
    return None


async def _reminder(app, effect: dict) -> Outcome:
    action = effect["action"]
    args = json.loads(effect["arguments"] or "{}")
    past, _ = _VERB["remind", action]
    subject = _named(args.get("text") or effect["before"].get("text"))
    made = receipt_for(app, effect)
    if made is None:  # no reminder write committed under this change, whatever the tool said
        return Outcome("not_done", f"couldn't {_INFINITIVE[past]} {subject}." if effect["result"] is not None
                       else f"didn't get to {_INFINITIVE[past]} {subject}.")
    then = effect["object"]
    line = _receipt_line(made)
    now = await app.store.get_reminder(app.owner_id, effect["object_id"])
    return Outcome("done", f"{line} {since}" if (since := _since(app, action, then, now)) else line)


def _local(app, due_at: str) -> str:
    return datetime.fromisoformat(due_at).astimezone(app.dispatch.reminders._tz).isoformat()


def _since(app, action: str, then: dict, now: dict | None) -> str:
    """What became of the reminder after the change, when anything did: the change is never told as how it stands now
    when it isn't. A terminal state stays what it is: gone off is not cancelled, and neither is brought back."""
    if now is None:
        return "it's been deleted since."
    if action == "cancel":
        return f"it's back on since: due {_due(app, now['due_at'])}." if now["status"] == "active" else ""
    if now["status"] == "done":
        return "it's already gone off."
    if now["status"] != "active":
        return "it's been cancelled since."
    if now["due_at"] != then["due_at"] or now["text"] != then["text"]:
        return f"it's been changed since: it's due {_due(app, now['due_at'])} now."
    return ""


async def _dropped(app, effect: dict) -> Outcome:
    """A follow-up called off: the one its binding names, which the drop closed in its own commit; never whichever
    follow-up happens to be closed now."""
    if effect["object_id"] is None:
        return Outcome("not_done", "couldn't drop that follow-up." if effect["result"] is not None
                       else "didn't get to drop that follow-up.")
    gist = effect["object"].get("gist") or ""
    return Outcome("done", f'dropped the follow-up "{shorten(gist, 100)}", so no checking back on it.')


def stale(effect: dict, now: datetime) -> bool:
    """Too old to tell in the chat as news: after a long outage the owner hears it among his events instead."""
    return now - datetime.fromisoformat(effect["started_at"]) > TELL_WITHIN


def recovery(outcomes: list[Outcome], *, more: bool = False) -> str | None:
    """The one message a cut-off turn's changes are told in, or None when none was made or is in doubt (the turn is
    then answered again, as if nothing had happened). `more`: the owner's message may have asked something besides,
    which this message does not answer."""
    if not any(item.kind != "not_done" for item in outcomes):
        return None
    return "\n".join([CUT_OFF_LEAD, *dict.fromkeys(item.line for item in outcomes), *([ASK_AGAIN] if more else [])])
