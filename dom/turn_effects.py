"""Confirmed changes that outlive their turn (R3, i144).

A turn that sets, moves or cancels a reminder commits the change the moment the tool runs, but the owner hears of it
only with the reply, which comes later. A crash, a shutdown or a sleep in between used to lose that: the turn's tool
results lived only in memory, so the next start composed the turn again and made the change again (a second reminder),
or overwrote a newer edit with the old request.

Each such call is noted in the store (`turn_effects`) before it runs, with what its object looked like, and finished
with the tool's answer. The note is forgotten once the turn's reply is settled. A note left behind is read, at the
chat's next dispatch, against the durable evidence (the reminder's row as it is now), never by running the tool
again:

- done: the owner is told what was done, in the receipt's own words (#457), or, when the object changed after (a
  newer edit, a cancellation), how it stands now. The stale request is never applied over it.
- not done (the tool refused, or never got to the store): nothing is told, and the turn is answered again as usual.
- unclear (the call started, no answer was kept, and the row changed in a way the request alone doesn't explain): the
  owner is asked once, in plain words, and nothing is redone without him.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from dom.notice import shorten
from dom.owner_time import day_label
from dom.turn_ledger import Receipt, _receipt_line, receipt

log = logging.getLogger(__name__)

# The confirmed changes a turn notes before making them, by tool and action.
JOURNALED: dict[str, frozenset[str]] = {
    "remind": frozenset({"create", "update", "cancel"}),
}

CUT_OFF_LEAD = "sorry, got cut off there."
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
    """What the call's object looks like just before it runs: what its outcome is read against after a cut-off."""
    store = app.store
    if tool == "remind":
        if action == "create":
            return {"active": [row["id"] for row in await store.active_reminders(app.owner_id)]}
        reminder_id = await store.resolve("r", args.get("id"))
        row = await store.get_reminder(app.owner_id, reminder_id) if reminder_id is not None else None
        return {"row": _snapshot(row)} if row is not None else {}
    return {}


def _snapshot(row: dict) -> dict:
    return {key: row[key] for key in ("id", "public_id", "text", "due_at", "status", "repeat", "created_at")}


def _changed(now: dict | None, then: dict) -> bool:
    return now is None or any(now[key] != then[key] for key in ("text", "due_at", "status", "repeat"))


def _due(app, row: dict) -> str:
    return day_label(app.dispatch.reminders.describe(row)["when"], clock=True, year=False)


def _named(text: object) -> str:
    return f'"{shorten(str(text), 100)}"' if text else "that reminder"


async def outcome(app, effect: dict) -> Outcome:
    """What a noted change came to, read from the store as it is now (see the module's note)."""
    if effect["tool"] == "remind":
        return await _reminder(app, effect)
    return Outcome("unclear", "i got cut off partway through a change and can't tell if it went through. want me to "
                              "check and do it again?")


async def _reminder(app, effect: dict) -> Outcome:
    store, action = app.store, effect["action"]
    args = json.loads(effect["arguments"] or "{}")
    past, doing = _VERB["remind", action]
    then = effect["before"].get("row")
    subject = _named(args.get("text") or (then or {}).get("text"))
    if effect["result"] is not None:
        entry = receipt({"name": "remind", "arguments": effect["arguments"]}, effect["result"])
        if entry.outcome != "done":
            return Outcome("not_done", f"couldn't {_INFINITIVE[past]} {subject}.")
        reminder_id = await store.resolve("r", entry.facts.get("id"))
        now = await store.get_reminder(app.owner_id, reminder_id) if reminder_id is not None else None
        return Outcome("done", _since(app, entry, now))
    # Cut off mid-call: no answer was kept, so the reminder's row says whether the change was made.
    if action == "create":
        new = [row for row in await store.active_reminders(app.owner_id) if row["id"] not in effect["before"]["active"]]
        wanted = str(args.get("text") or "").strip()
        made = [row for row in new if row["text"].strip() == wanted]
        if len(made) == 1 and len(new) == 1:
            return Outcome("done", _receipt_line(_as_receipt(app, "create", made[0])))
        if not new:
            return Outcome("not_done", f"didn't get to set {subject}.")
    elif then is not None:
        now = await store.get_reminder(app.owner_id, then["id"])
        if not _changed(now, then):
            return Outcome("not_done", f"didn't get to {_INFINITIVE[past]} {subject}.")
        if action == "cancel" and now is not None and now["status"] == "cancelled" and now["due_at"] == then["due_at"]:
            return Outcome("done", f"cancelled {subject}.")
        if now is not None and now["status"] == "active":
            return Outcome("unclear", f"i got cut off while {doing} {subject} and can't tell if it went through. it's "
                                      f"due {_due(app, now)} now. want me to {_INFINITIVE[past]} it?")
    else:
        return Outcome("not_done", f"didn't get to {_INFINITIVE[past]} {subject}.")
    return Outcome("unclear", f"i got cut off while {doing} {subject} and can't tell if it went through. want me to "
                              f"{_INFINITIVE[past]} it?")


def _as_receipt(app, action: str, row: dict) -> Receipt:
    facts = app.dispatch.reminders.describe(row)
    return Receipt("remind", action, "done", {key: facts[key] for key in ("id", "text", "when", "repeat")}, True)


def _since(app, entry: Receipt, now: dict | None) -> str:
    """A change that went through, told as the receipt says (#457), unless the reminder moved on after it: then how it
    stands now, so the stale change is never told as the current one."""
    subject = _named(entry.facts.get("text") or (now or {}).get("text"))
    if entry.action == "cancel":
        if now is not None and now["status"] == "active":
            return f"cancelled {subject} earlier, but it's back on since: due {_due(app, now)}."
        return _receipt_line(entry)
    past = _VERB["remind", entry.action][0]
    if now is None or now["status"] != "active":
        return f"{past} {subject} earlier, but it's been cancelled since."
    told = entry.facts.get("when")
    if told and datetime.fromisoformat(told) == datetime.fromisoformat(now["due_at"]) and (
        entry.facts.get("text") in (None, now["text"])
    ):
        return _receipt_line(entry)
    return f"{past} {subject} earlier, and it's been changed since: it's due {_due(app, now)} now."


def recovery(outcomes: list[Outcome]) -> str | None:
    """The one message a cut-off turn's changes are told in, or None when none was made or is in doubt (the turn is
    then answered again, as if nothing had happened)."""
    if not any(item.kind != "not_done" for item in outcomes):
        return None
    return "\n".join([CUT_OFF_LEAD, *dict.fromkeys(item.line for item in outcomes)])
