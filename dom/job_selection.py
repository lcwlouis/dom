"""One explicitly requested change to a scheduled job in the owner's current turn."""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass, field
from time import monotonic
from typing import TYPE_CHECKING

from dom.contextual import current_request

if TYPE_CHECKING:
    from dom.tools import Tool, TurnCtx


_GREETING = re.compile(r"(?:hey|hi|hello|ok(?:ay)?|thanks)(?:,? dom)?[.!, ]*", re.I)
_REQUEST = re.compile(
    r"(?:(?:ok(?:ay)?|hey dom|dom)[,!. ]+)?((?:can|could|would|will) you )?(?:please )?(pause|resume|unpause) (.+)",
    re.I,
)
_REF = re.compile(r"#?(j[0-9a-f]{15})", re.ASCII)
_TITLED_REF = re.compile(r"(.+) \(#?(j[0-9a-f]{15})\)", re.ASCII)


def _target(ctx: TurnCtx) -> tuple[str, str] | None:
    msg = ctx.artifact_request
    words = ctx.owner_texts or ()
    if (not ctx.answers_owner_request() or ctx.sender_id != ctx.owner_id or not msg or msg.forwarded or msg.is_command
            or not words or words[-1] != msg.text or any(not _GREETING.fullmatch(text.strip()) for text in words[:-1])):
        return None
    match = _REQUEST.fullmatch(" ".join(msg.text.split()))
    if not match:
        return None
    ask, verb, target = match.groups()
    if "?" in target and (not ask or "?" in target.rstrip("?!.")):
        return None  # "Pause Morning digest?" might be a question about whether to do it.
    target = target.rstrip(".!?").strip().casefold()
    # No relative targets, conditional language, bundled requests or a model's own choice of row.
    if re.search(r"\b(if|unless|instead|then|except|tomorrow|until|don['’]t|never|not|pause|unpause|resume)\b", target):
        return None
    return ("pause" if verb.casefold() == "pause" else "resume"), target


def _matches(rows: list[dict], target: str) -> list[dict]:
    # Account for both readings of "my" and "now" when either word could belong to a title.
    literal = target
    target = re.sub(r"(?:,? (?:please|now)){1,2}$", "", target)
    if titled := _TITLED_REF.fullmatch(target):
        target = titled[1]
    name = re.sub(r"^(?:the|my) ", "", target)
    bare = name.removeprefix("scheduled job ").removeprefix("job ")
    if not titled and (ref := _REF.fullmatch(bare)):
        return [row for row in rows if row["public_id"] == ref[1]]
    if "#" in name or re.search(r"\bj[0-9a-f]{15}\b", name) or re.search(r" after\b|\blater$", bare):
        return []
    choices = {literal, target, name, bare, name.removesuffix(" job"), name.removesuffix(" scheduled job")}
    if choices & {"it", "this", "that", "this one", "that one", "one", "all", "job", "jobs", "them"}:
        return []
    return [row for row in rows if (not titled or row["public_id"] == titled[2])
            and " ".join(row["title"].casefold().split()) in choices]


@dataclass
class JobSelection:
    """Pin once, including an empty or ambiguous result. A later list cannot silently change the target."""

    request: tuple | None = field(default=None, repr=False)
    action: str | None = None
    ref: str | None = None
    stamp: str | None = None
    title: str | None = field(default=None, repr=False)
    expires: float = 0

    async def select(self, ctx: TurnCtx, rows: list[dict] | None = None) -> None:
        if self.request is not None:
            return
        self.request = ctx.request_key()
        target = _target(ctx)
        if not target or not ctx.app.config.jobs.enabled:
            return
        verb, name = target
        matches = _matches(await ctx.store.list_jobs() if rows is None else rows, name)
        if len(matches) == 1 and matches[0]["status"] == ("active" if verb == "pause" else "paused"):
            self.ref, self.stamp = matches[0]["public_id"], matches[0]["updated_at"]
            self.title = matches[0]["title"]
            self.action = verb
            self.expires = monotonic() + 300

    def allowed(self, ctx: TurnCtx) -> str | None:
        if (self.request != ctx.request_key() or monotonic() >= self.expires
                or (ctx.tainted and self.action == "resume") or not _target(ctx)):
            return None
        return self.action

    def schema(self, ctx: TurnCtx, tool: Tool) -> dict:
        offered = tool.openai_schema()
        selected = self.allowed(ctx)
        actions = ["list", selected] if selected else ["list"]
        offered["function"]["parameters"] = {
            **tool.schema, "properties": {"action": {"type": "string", "enum": actions}},
        }
        if selected:
            offered["function"]["description"] = (
                f"List scheduled jobs or {selected} the one job the owner selected. Dom supplies the ID."
            )
        else:
            offered["function"]["description"] = (
                "List scheduled jobs. To pause or resume, ask the owner for a single job by exact title or ID."
            )
        return offered

    async def change(self, ctx: TurnCtx, args: dict) -> dict | str:
        await self.select(ctx)
        action = args["action"]
        if self.allowed(ctx) != action or not self.ref or not self.stamp:
            return "error: No matching job change. Ask the owner to name one active job to pause or paused job to resume."
        if args.keys() - {"action", "job_id"} or args.get("job_id", self.ref) != self.ref:
            return "error: Only the selected job can change. Send the action alone."
        target = _target(ctx)
        stopped = "paused" if action == "pause" else "resumed"
        stale = f"error: The request or job #{self.ref} changed, so it was not {stopped}. Check the jobs list and ask again."
        if not target or not ctx.app.config.jobs.enabled:
            return stale

        # Consume before yielding. Check the title and authorization inside the same transaction as the
        # version check and the write. A second matching job need not change the first job's timestamp.
        self.action = None
        burst = len(ctx.owner_texts or ()) > 1
        stamp = await ctx.owner_request_stamp() if burst else None
        if burst and stamp is None:
            return stale
        if not burst and ctx.owner_words_now is not None and not await ctx.owner_request_stands():
            return stale

        def still_selected(conn: sqlite3.Connection) -> bool:
            if (self.request != ctx.request_key() or _target(ctx) != target or ctx.store.owner_id != ctx.owner_id
                    or not ctx.app.config.jobs.enabled or monotonic() >= self.expires or (ctx.tainted and action == "resume")
                    or current_request(conn, ctx.owner_id, ctx.artifact_request) is None
                    or (stamp is not None and not stamp.stands(conn))):
                return False
            rows = [dict(row) for row in conn.execute("SELECT public_id, title, status FROM jobs")]
            found = _matches(rows, target[1])
            return (len(found) == 1 and found[0]["public_id"] == self.ref
                    and found[0]["status"] == ("active" if action == "pause" else "paused"))

        change = ctx.app.scheduled.pause if action == "pause" else ctx.app.scheduled.resume
        try:
            if not await change(self.ref, expected=self.stamp, guard=still_selected):
                return stale
        except ValueError as exc:
            return f"error: {exc}"
        return {"id": self.ref, "title": self.title, "status": "paused" if action == "pause" else "active"}
