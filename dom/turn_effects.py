"""Recover writes interrupted between a tool call and the owner's reply.

SQLite writes bind the turn to the affected row in the same transaction. Files and Calendar record
the write boundary and the evidence needed to check persisted state. A Telegram send binds the
durable proposal; the delivery worker separately records whether delivery was confirmed.

A settled reply consumes its journal. On restart, a committed change is reported, a write proved
unstarted can be attempted again, and an ambiguous write is surfaced without repeating it. A tell
that fails repeatedly, or that is too old to bring up in chat, goes to the owner's events.
"""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal

from dom.mind import describe_rule
from dom.notice import shorten
from dom.owner_time import day_label
from dom.turn_ledger import Receipt, _receipt_line, receipt

log = logging.getLogger(__name__)

# The confirmed changes a turn notes before making them, by tool and action.
JOURNALED: dict[str, frozenset[str]] = {
    "remind": frozenset({"create", "update", "cancel"}),
    "between_chats": frozenset({"add", "remove", "drop"}),
    "jobs": frozenset({"pause", "resume"}),
    "goals": frozenset({"create", "update", "set_status", "note", "link_reminder", "unlink_reminder"}),
    "files": frozenset({"write", "fill", "combine", "send", "move", "delete"}),
    "calendar": frozenset({"create_calendar", "add", "move", "delete"}),
    "message_chat": frozenset({"run"}),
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


def job_run_outcome(run: dict) -> Outcome:
    """Classify an interrupted scheduled run by its dispatch checkpoint and Telegram receipts."""
    if run["state"] == "delivering":
        expected = run["delivery_expected"]
        received = len(json.loads(run["delivery_ids"]))
        if expected and received == expected:
            return Outcome("done", "Telegram confirmed delivery before Dom was interrupted")
        if received:
            return Outcome("unclear", f"delivery uncertain after an interruption. Telegram confirmed {received} of "
                           f"{expected} messages")
        return Outcome("unclear", "delivery uncertain after an interruption. The message may have been sent")
    if run.get("draft_json") or not run["work_started"]:
        return Outcome("not_done")
    return Outcome("unclear", "work outcome uncertain after an interruption. Dom did not send a result or repeat the work")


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
    if name == "message_chat":
        return "run", args  # the tool does not take an action argument
    action = args.get("action", "create" if name == "remind" else None)
    if not isinstance(action, str):
        return None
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


def journal_arguments(tool: str, action: str, arguments: str) -> str:
    if tool in {"files", "calendar", "message_chat", "jobs"}:
        return json.dumps({"action": action})
    return arguments


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _due(app, due_at: str) -> str:
    return day_label(_local(app, due_at), clock=True, year=False)


def _named(text: object) -> str:
    return f'"{shorten(str(text), 100)}"' if text else "that reminder"


async def outcome(app, effect: dict) -> Outcome:
    """What a noted change came to (see the module's note). Its binding says whether it committed and to which object;
    the object as it stands now says what became of it since."""
    if effect["tool"] == "remind":
        return await _reminder(app, effect)
    tool, action = effect["tool"], effect["action"]
    if tool == "jobs":
        made = receipt_for(app, effect)
        if made is None:
            return Outcome("not_done", "didn't get to change that scheduled job.")
        line = _receipt_line(made)
        current = await app.store.get_job(effect["object_id"])
        if current is None or current["public_id"] != made.facts["id"]:
            line += " it's been deleted since."
        elif current["status"] != made.facts["status"]:
            line += f" it's {current['status']} now."
        return Outcome("done", line)
    if tool == "desktop_revision":
        from dom.desktop.revisions import history, state
        bound = effect["object"]
        if not bound:
            return Outcome("unclear", "the task change wasn't queued. please check the task before trying again.")
        if bound.get("card"):
            card = await app.store.get_proposal(effect["object_id"])
            status = card["status"] if card else "unavailable"
            return Outcome("done", f"the change approval for #{bound['ref']} is {status}.")
        row = await app.store.get_desktop_task(app.owner_id, effect["object_id"])
        if row and row["public_id"] == bound["ref"]:
            for item in history(row):
                if item["number"] == bound["number"]:
                    return Outcome("done", f"revision {item['number']} for #{bound['ref']} was {state(row, item)}.")
        return Outcome("unclear", "the revised task is no longer available.")
    if tool == "between_chats" and action == "drop":
        return await _dropped(app, effect)
    if tool in {"goals", "between_chats", "message_chat", "files", "calendar"}:
        made = receipt_for(app, effect)
        if tool == "message_chat" and effect["object_id"] is not None:
            return await _message(app, effect)
        if made is not None:
            line = _receipt_line(made)
            line = line if line.endswith(".") else line + "."
            if tool == "goals":
                current = await app.store.get_goal(effect["object_id"])
                if current is None:
                    line += " it's been deleted since."
                elif current["status"] != effect["object"]["status"]:
                    line += f" it's {current['status']} now."
                elif current["target_date"] != effect["object"]["target_date"]:
                    date = current["target_date"]
                    line += f" it's now due {day_label(date, year=False)}." if date else " it no longer has a due date."
            if tool == "between_chats" and action == "add":
                if not any(row["id"] == effect["object_id"] for row in await app.store.mind_rules()):
                    line += " it has since been removed."
            return Outcome("done", line)
        checkpoint = effect["object"] or {}
        if tool == "files" and checkpoint.get("pending"):
            from dom.files_tools import recover_file
            return await recover_file(app, action, checkpoint)
        if tool == "calendar" and checkpoint.get("approval_effect"):
            if result := checkpoint.get("approval_result"):
                return Outcome("unclear" if result.startswith(("error:", "uncertain:")) else "done", result)
            return Outcome("unclear", "the approved calendar change started separately. check its outcome before retrying.")
        if tool == "calendar" and checkpoint.get("pending"):
            from dom.google_tools import recover_calendar
            return await recover_calendar(app, action, checkpoint)
        label = {"goals": "change your goal", "between_chats": "change that rule",
                 "message_chat": "queue that message", "files": "change that file",
                 "calendar": "change your calendar"}[tool]
        return Outcome("not_done", f"didn't get to {label}.")
    return Outcome("unclear", "i got cut off partway through a change and can't tell if it went through. want me to "
                              "check and do it again?")


def receipt_for(app, effect: dict) -> Receipt | None:
    """The `Receipt` a confirmed change produced when it committed, or None when uncommitted or of an unknown kind."""
    tool, action = effect["tool"], effect["action"]
    then = effect["object"]
    if then and then.get("line") and not then.get("pending"):
        return Receipt(tool, action, "done", {"result": then["line"]}, True)
    if tool in {"files", "calendar"} and effect.get("result"):
        made = receipt({"name": tool, "arguments": effect["arguments"]}, effect["result"])
        return made if made.mutation and made.outcome == "done" else None
    if effect["object_id"] is None or not then:
        return None
    if tool == "remind":
        return Receipt("remind", action, "done", {
            "text": then["text"], "when": _local(app, then["due_at"]), "repeat": then["repeat"],
            "already_set": then.get("already_set", False),
        }, True)
    if tool == "jobs":
        return Receipt(tool, action, "done", {"id": then["public_id"], "status": then["status"]}, True)
    if tool == "goals":
        facts = {"id": then["public_id"], "text": then["text"], "status": then["status"]}
        if action == "update" and "target_date" in json.loads(effect["arguments"]):
            facts.update(target_date=then["target_date"], reminders_moved=[])
        return Receipt(tool, action, "done", facts, True)
    if tool == "between_chats":
        if action == "drop":
            gist = then.get("gist") or ""
            line = f'dropped the follow-up "{shorten(gist, 100)}", so no checking back on it.'
        elif action == "remove":
            line = f"removed rule #{effect['object_id']}."
        else:
            line = f"saved rule #{effect['object_id']}: {describe_rule(then, {})}"
        if effect.get("result"):
            made = receipt({"name": tool, "arguments": effect["arguments"]}, effect["result"])
            if made.outcome == "done":
                return made
        return Receipt(tool, action, "done", {"result": line}, True)
    if tool == "message_chat" and effect.get("result"):
        return Receipt(tool, action, "pending", {"result": effect["result"]}, True)
    return None


async def _message(app, effect: dict) -> Outcome:
    row = await app.store.cross_chat_item(effect["object_id"])
    target = shorten(effect["object"]["target_title"], 80)
    if row is None or row["status"] == "sending" or row["drop_reason"] == "may not have been sent":
        return Outcome("unclear", f'i can\'t confirm whether the message to "{target}" went out. i haven\'t resent it.')
    if row["status"] == "sent":
        return Outcome("done", f'the message to "{target}" was sent.')
    if row["status"] == "dropped":
        return Outcome("done", f'the message to "{target}" was dropped ({row["drop_reason"]}).')
    if row["status"] == "awaiting_approval":
        return Outcome("done", f'the message to "{target}" is waiting for your approval.')
    return Outcome("done", f'the message to "{target}" is queued.')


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
