"""Which tools one turn offers the model: the scoped tools it may run, the schemas it reads, and what one step narrows.

The schema of a tool can say more than the tool does (the jobs to pick from, a pinned draft). A call always runs as the
original scoped tool, so nothing here widens what a turn may do."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from time import monotonic
from typing import TYPE_CHECKING, Any

from dom import contextual
from dom.intent import single_chat_message, single_plan, single_shared_tracker
from dom.tools import (
    DESKTOP_TASK_CONTROL, JOBS_TOOL, MESSAGE_CHAT, REMIND_TOOL, Tool, TurnCtx, question_for_turn,
    plain_message_for_turn, reminder_create_schema, single_reminder_subject,
)
from dom.turn_ledger import TurnLedger, reminder_management_requested

if TYPE_CHECKING:
    from dom.actions import RequestedAction

TRACKER_TOOLS = {"draft_plugin", "page_capabilities"}
TASK_TOOLS = TRACKER_TOOLS | {"start_desktop_task"}


def turn_schemas(offered: dict[str, Tool], ctx: TurnCtx) -> list[dict]:
    """Only change what the model reads. Execution always uses the original scoped tools."""
    overrides = {}
    if offered.get("desktop_task_control") is DESKTOP_TASK_CONTROL:
        overrides["desktop_task_control"] = ctx.task_cancel.schema(ctx, DESKTOP_TASK_CONTROL)
    if offered.get("jobs") is JOBS_TOOL:
        overrides["jobs"] = ctx.job_selection.schema(ctx, JOBS_TOOL)
    # A contextual tool is only a schema: its call runs as the tool it is pinned to (`Action.pinned`).
    if ctx.date_only:
        for name in ("remind", "goals"):
            if name in offered:
                overrides[name] = contextual.list_schema(name)
    pointed = [item.schema for item in ctx.contextual if item.tool in offered]
    if "draft_plugin" in offered and "page_capabilities" in offered:
        from dom.plugins.tools import DRAFT_PLUGIN_TOOL, PAGE_CAPABILITIES_TOOL, checked_draft_schema, draft_before_page_check

        check = ctx.page_preflight
        if offered["draft_plugin"] is DRAFT_PLUGIN_TOOL and offered["page_capabilities"] is PAGE_CAPABILITIES_TOOL:
            draft = (checked_draft_schema(*check.needs[1:], money_total=check.money_total)
                     if check.needs and check.matches(ctx, monotonic())
                     else draft_before_page_check())
            overrides["draft_plugin"] = draft
    return [overrides.get(t.name) or t.openai_schema() for t in offered.values()] + pointed


class TurnTools:
    """The tools of one turn. `offered` only ever shrinks; `schemas` is what the model reads of them."""

    def __init__(self, tools: list[Tool], ctx: TurnCtx):
        self.ctx = ctx
        self.offered: dict[str, Tool] = {t.name: t for t in tools if ctx.scope in t.scopes}
        self.single_message = False
        self.single_plan = ("task_mode" in self.offered and ctx.answers_owner_request() and len(ctx.owner_texts or ()) == 1
                            and not ctx.contextual and not ctx.date_only and single_plan(ctx.owner_texts[0]))
        self.single_reminder = self.offered.get("remind") is REMIND_TOOL and single_reminder_subject(ctx) is not None
        self.single_tracker = (TRACKER_TOOLS <= self.offered.keys() and ctx.answers_owner_request()
                               and len(ctx.owner_texts or ()) == 1 and single_shared_tracker(ctx.owner_texts[0]))
        # Only constrain whole, standalone requests. A reminder doesn't ask for a goal, and
        # planning together doesn't ask to contact people or set up alerts.
        if self.single_reminder:
            self.retain({"remind", "search"})
        elif self.single_plan:
            self.retain({"task_mode", "search", "web_search"})
        self.withdrawn: set[str] = set()
        self.schemas: list[dict] = []

    def retain(self, names: set[str]) -> None:
        """Keep the same dictionary shared by the turn and the executor."""
        for name in self.offered.keys() - names:
            del self.offered[name]

    def refresh(self) -> None:
        self.schemas = turn_schemas(self.offered, self.ctx)

    async def open(self) -> None:
        """Look up what the schemas name (jobs, running tasks), then write them."""
        chat = self.offered.get("message_chat")
        if chat and chat.handler is MESSAGE_CHAT.handler:
            question = await question_for_turn(chat, self.ctx)
            self.offered["message_chat"] = question
            standalone = len(self.ctx.owner_texts or ()) == 1 and not self.ctx.contextual and not self.ctx.date_only
            self.single_message = question is not chat or (
                standalone and self.ctx.answers_owner_request() and single_chat_message(self.ctx.owner_texts[0])
            )
            if question is chat and self.single_message:
                self.offered["message_chat"] = plain_message_for_turn(chat, self.ctx)
            # A tracked question already has an answer or timeout. A deadline on that
            # question alone asks for no extra reminder, job or message to the owner.
            if question is not chat and standalone:
                self.retain({"message_chat", "search"})
        if self.offered.get("jobs") is JOBS_TOOL:
            await self.ctx.job_selection.select(self.ctx)
        if self.offered.get("desktop_task_control") is DESKTOP_TASK_CONTROL:
            await self.ctx.task_cancel.select(self.ctx)
        self.refresh()

    async def restrict_for_task(
        self, *, plugin: bool, note_request: bool, resolve: Callable[[], Awaitable[None]],
        wanted: Callable[[], tuple[tuple[RequestedAction, ...], tuple[str, str] | None]],
    ) -> None:
        """Starting a task does not ask for reminders or changes to cross-chat rules. `resolve` settles the same owner
        intent the action verifier uses before any sibling can run; `wanted` is what was asked for by then, and the
        required tool."""
        candidates = {"remind", "between_chats"} if self.ctx.is_owner_dm() else set()
        if plugin:
            candidates.add("message_chat")
            if self.single_tracker:
                # A single page build doesn't call for another deliverable in this chat.
                candidates.update(self.offered.keys() - TRACKER_TOOLS)
            if not note_request:
                candidates.add("propose_memory_edit")
        candidates.intersection_update(self.offered)
        if candidates - {"propose_memory_edit"}:
            await resolve()
        requested, required_tool = wanted()
        kinds = {action.kind for action in requested}
        if plugin and self.single_tracker:
            for action in requested:
                candidates.difference_update(action.tools)
        if required_tool:
            candidates.discard(required_tool[0])
        if "remind" in candidates and ("reminder" in kinds or reminder_management_requested(self.ctx)):
            candidates.discard("remind")
        if "rule" in kinds:
            candidates.discard("between_chats")
        if "send" in kinds:
            candidates.discard("message_chat")
        for name in candidates:
            self.offered.pop(name)
            self.withdrawn.add(name)

    def filed_tools(self, ledger: TurnLedger) -> set[str]:
        """A reworded request in this batch or a later one cannot repeat a single accepted action."""
        if self.single_plan and ledger.match("task_mode", "start"):
            return {"task_mode"}
        if self.single_message and ledger.filed_messages():
            return {"message_chat"}
        # A tracker can be queued or waiting for approval. Its name may change between calls.
        if self.single_tracker and any(
            e.tool == "start_desktop_task" and e.outcome == "pending" and "plugin_name" in e.facts
            for e in ledger.entries
        ):
            return TRACKER_TOOLS
        return set()

    def for_step(
        self, required_tool: tuple[str, str] | None, *, only_required: bool, revision: Any = None, pick: Any = None,
        remind_create: bool = False, reminder_saved: bool = False, filed: set[str] | None = None,
    ) -> tuple[dict[str, Tool], list[dict]]:
        """The tools one step may run, and the schemas it reads. `only_required` narrows both to the required tool, and
        a single reminder needs only its create fields and no more reminder calls after its receipt. Other creates
        see the narrow schema for a correction only. `revision` and `pick` add a draft or a Google item to change."""
        tools, schemas = self.offered, self.schemas
        if required_tool and required_tool[0] == "search" and "web_search" in self.offered:
            tools = {key: tool for key, tool in self.offered.items() if key != "web_search"}
        if only_required and required_tool:
            tools = {required_tool[0]: self.offered[required_tool[0]]}
        if self.single_reminder and reminder_saved:
            tools = {key: tool for key, tool in tools.items() if key != "remind"}
        if filed:
            tools = {key: tool for key, tool in tools.items() if key not in filed}
        if tools is not self.offered:
            schemas = [s for s in schemas if s["function"]["name"] in tools]
        if remind_create or self.single_reminder:
            schemas = [reminder_create_schema(s) if s["function"]["name"] == "remind" else s for s in schemas]
        if revision is not None:
            schemas = revision.schemas(schemas)
        if pick is not None and pick.tool in tools:
            schemas = [*schemas, pick.schema()]
        return tools, schemas
