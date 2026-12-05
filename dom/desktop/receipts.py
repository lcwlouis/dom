"""Owner-facing summaries of actual desktop task rows."""

import re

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


def _fenced(text: str) -> str:
    """Worker words in a receipt, marked as data. The chat window escapes an event's text once when it renders it, so
    escaping here too turned "no <h1>" into "no &amp;lt;h1&amp;gt;". Angle brackets become look-alikes instead: nothing
    in the worker's words can open or close a tag anywhere the receipt is shown, and they stay readable."""
    plain = text.replace("<", "\u2039").replace(">", "\u203a")
    return f"{UNTRUSTED_OPEN}\n{plain}\n{UNTRUSTED_CLOSE}"


def describe_task(row: dict, config, *, result: bool = False) -> dict:
    def safe(text: str) -> str:
        return LINK.sub("[link removed]", redact_secrets(text, config))

    task = {
        "id": row["public_id"], "title": shorten(safe(row.get("goal") or row.get("brief") or "Desktop work"), 120),
        "status": row["status"],
    }
    if result:
        if row.get("error"):
            task["reason"] = first_sentence(safe(row["error"]), 180)
        if row.get("result"):
            task["unchecked_result"] = shorten(" ".join(safe(row["result"]).split()), RESULT_CHARS)
    return task


async def record_task_receipt(app, row: dict, *, own_work: bool = False) -> None:
    task = describe_task(row, app.config, result=True)
    label = "Self-directed task" if own_work else "Guest desktop task" if row.get("guest_chat_id") is not None else "Desktop task"
    status = "finished" if task["status"] == "done" else task["status"]
    container = row.get("container")
    where = f" on the {container} desktop" if container and container != "default" else ""
    text = f"{label} #{task['id']}{where} {status}: {task['title']}"
    # The reason and the result are the worker's words about web pages: data in Dom's history, never instructions.
    # Keeping them (not just "done") is what lets Dom answer what a task found.
    if reason := task.get("reason"):
        text += f". Reason: {_fenced(reason)}"
    if result := task.get("unchecked_result"):
        text += f". Worker result (unchecked): {_fenced(result)}"
    await app.store.record_owner_event_once(f"task-report:{task['id']}", text, origin="task-report")
