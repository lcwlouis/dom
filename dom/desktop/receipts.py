"""Owner-facing summaries of actual desktop task rows."""

import re

from dom import projects
from dom.desktop import revisions
from dom.desktop.tools import UNTRUSTED_CLOSE, UNTRUSTED_OPEN
from dom.notice import first_sentence, shorten
from dom.secrets import redact_secrets

LINK = re.compile(
    r"\b[a-z][a-z0-9+.-]*://\S+|www\.\S+"
    r"|(?:[^\W_](?:[\w-]*[^\W_])?\.)+(?:xn--[a-z0-9-]+|[^\W\d_]{2,})\b(?::\d+)?(?:/\S*)?"
    r"|@\w+",
    re.IGNORECASE,
)


RESULT_CHARS = 700  # of a worker's result kept in a receipt: enough for what it found, not just its first sentence

# Only fixed, public explanations may leave a failed model call. The normal
# provider chain has already run, so these stops get a local report.
MODEL_STOPS = {
    "model_deadline": "The desktop task reached its time limit waiting for the first model reply.",
    "model_timeout": "The desktop model timed out.",
    "model_unavailable": "The desktop model was unavailable.",
    "model_budget": "The desktop model provider refused the request due to its spending limit.",
}


def _fenced(text: str) -> str:
    """Worker words in a receipt, marked as data. The chat window escapes an event's text once when it renders it, so
    escaping here too turned "no <h1>" into "no &amp;lt;h1&amp;gt;". Angle brackets become look-alikes instead: nothing
    in the worker's words can open or close a tag anywhere the receipt is shown, and they stay readable."""
    plain = text.replace("<", "\u2039").replace(">", "\u203a")
    return f"{UNTRUSTED_OPEN}\n{plain}\n{UNTRUSTED_CLOSE}"


# What a task reads as wherever it is shown. `status` is the row's lifecycle (a task that ended with a report is `done`
# there); `outcome` is how that report says it went. Partial and blocked work is never shown as done.
SHORT_OF_DONE = ("partial", "blocked")
STATUS_LABELS = {"done": "Done", "partial": "Partly done", "blocked": "Blocked", "cancelled": "Cancelled"}


def shown_status(row: dict) -> str:
    outcome = row.get("outcome")
    return outcome if outcome in SHORT_OF_DONE and row["status"] in ("done", "failed") else row["status"]


def extension_note(row: dict) -> str:
    """What the final report says about a budget the task extended by itself, or nothing."""
    added = row.get("auto_extra_steps")
    if not added:
        return ""
    # A custom starting budget may have been split at 100. Older rows only
    # record the total, so avoid guessing how many grants made up that total.
    base = row.get("steps_budget") or added
    if base > 50 and base + added > 100:
        return f"It added {added} steps without asking."
    times = "twice" if added > base else "once"
    return f"It extended itself {times} without asking (+{added} steps)."


def report_footer(row: dict, ref: str) -> str:
    """The line under Dom's own report of a task: what code knows and his words must not be trusted to say. A build
    adds its receipt, one check a line."""
    parts = []
    if (status := shown_status(row)) in SHORT_OF_DONE:
        parts.append(f"Task #{ref}: {STATUS_LABELS[status].lower()}.")
    if items := revisions.history(row):
        item = items[-1]
        parts.append(f"Revision {item['number']} (attempt {item['attempt']}) was {revisions.state(row, item)}.")
    if note := extension_note(row):
        parts.append(note)
    footer = " ".join(parts)
    if (receipt := projects.receipt_of(row)) is not None:
        lines = [f"Receipt for {receipt.get('project')}, checked by Dom's code:", *projects.receipt_lines(receipt)]
        footer = "\n".join(filter(None, [footer, *lines]))
    return footer


def describe_task(row: dict, config, *, result: bool = False) -> dict:
    def safe(text: str) -> str:
        return LINK.sub("[link removed]", redact_secrets(text, config))

    task = {
        "id": row["public_id"], "title": shorten(safe(row.get("goal") or row.get("brief") or "Desktop work"), 120),
        "status": shown_status(row),
    }
    if items := revisions.history(row):
        task["revisions"] = [dict(item, delta=safe(item["delta"]), state=revisions.state(row, item)) for item in items]
    if row.get("project"):
        task["project"] = row["project"]
        if (receipt := projects.receipt_of(row)) is not None:
            task["checks"] = projects.summary(receipt)  # what Dom's code checked, never the engine's claim
    if result:
        if row.get("error"):
            task["reason"] = first_sentence(safe(row["error"]), 180)
        if row.get("result"):
            task["unchecked_result"] = shorten(" ".join(safe(row["result"]).split()), RESULT_CHARS)
    return task


async def record_task_receipt(app, row: dict, *, own_work: bool = False) -> None:
    task = describe_task(row, app.config, result=True)
    label = "Self-directed task" if own_work else "Guest desktop task" if row.get("guest_chat_id") is not None else "Desktop task"
    if row.get("project"):
        label = f"Build on {row['project']}"
    status = {"done": "finished", "partial": "ended partly done", "blocked": "ended blocked"}.get(task["status"], task["status"])
    container = row.get("container")
    where = f" on the {container} desktop" if container and container != "default" else ""
    text = f"{label} #{task['id']}{where} {status}: {task['title']}"
    for item in task.get("revisions", []):
        text += f". Revision {item['number']} (attempt {item['attempt']}) {item['state']}"
    if note := extension_note(row):
        text += f". {note.rstrip('.')}"
    if (receipt := projects.receipt_of(row)) is not None:
        # Dom's own code wrote these: the only words a reply may take "built", "tests pass" or "runs" from.
        text += ". Receipt, checked by Dom's code: " + " ".join(projects.receipt_lines(receipt, names=False))
    elif row.get("project") and row["status"] in ("done", "failed"):
        text += ". No receipt: Dom's code could not check it, so nothing is claimed built or passing"
    # The reason and the result are the worker's words about web pages: data in Dom's history, never instructions.
    # Keeping them (not just "done") is what lets Dom answer what a task found.
    if reason := task.get("reason"):
        text += f". Reason: {_fenced(reason)}"
    if result := task.get("unchecked_result"):
        text += f". Worker result (unchecked): {_fenced(result)}"
    await app.store.record_owner_event_once(f"task-report:{task['id']}", text, origin="task-report")
