"""Small per-turn hints alongside the original tool results. Never a source of authority."""

from __future__ import annotations

import json
from dataclasses import dataclass, field

from dom.turn_ledger import Receipt

# These queries have no refresh semantics within one uninterrupted sequence of reads.
# A write, status poll, capability check, or unknown tool ends the sequence.
_LOOKUPS = {
    "search": {"run"}, "web_search": {"run"}, "own_code": {"list", "read", "search", "changelog"},
    "gmail": {"search", "read"}, "drive": {"list", "read"}, "calendar": {"list", "freebusy", "calendars"},
    "contacts": {"lookup"},
}


SKIPPED_PENDING = "Duplicate request skipped. Use the earlier receipt. No new action was taken."
SKIPPED_READ = "Duplicate lookup skipped. Use the earlier result or change the query."
SKIPPED_FAILURE = "Duplicate refused call skipped. Correct the arguments or explain the failure."
SKIPPED_RESULTS = (SKIPPED_PENDING, SKIPPED_READ, SKIPPED_FAILURE)


def feedback(entry: Receipt) -> str:
    # Only controlled vocabulary goes in the trusted note. In particular never
    # interpolate model-supplied names or arguments, or strings from outside.
    if entry.facts.get("uncertain"):
        return "uncertain, verify before retrying, do not claim completion"
    if entry.outcome == "refused":
        return "refused, correct the input or explain the limit"
    if entry.facts.get("timing_report"):
        return "report measured timings, keep median distinct from mean, no client or network diagnosis"
    if entry.outcome == "pending":
        if entry.tool == "message_chat" and "question" in entry.facts:
            state = ("question needs the owner's approval on the card" if entry.facts.get("held")
                     else "question queued for delivery after the undo window")
            return (f"{state}. Nobody has been asked yet. Report only that status. After delivery, the owner gets "
                    "the friend's choice or a notice after the deadline if no answer is confirmed. "
                    "Never promise a reply time")
        if entry.tool == "message_chat" and entry.facts.get("held"):
            return ("message drafted, pending the owner's approval. Report that it needs their OK. "
                    "Both card delivery and recipient delivery are unconfirmed. Do not repeat")
        if entry.tool == "start_desktop_task" and "plugin_name" in entry.facts and not entry.facts.get("held_task"):
            return "build already queued, report that now, do not check its page or draft it again"
        return "pending, do not repeat or claim completion"
    if entry.facts.get("hits") == 0:
        return "no matches, change the query or report none"
    if entry.mutation:
        return "result, report only the change confirmed above"
    return "result, use it if sufficient"


def _build_name(key: tuple[str, str]) -> str | None:
    if key[0] != "draft_plugin":
        return None
    try:
        args = json.loads(key[1])
    except (ValueError, RecursionError):
        return None
    if isinstance(args, dict) and isinstance(args.get("name"), str):
        return args["name"]
    return None


@dataclass
class RepetitionGuard:
    """One composition only. Never replay data or manufacture a second receipt."""

    reads: set[tuple[str, str]] = field(default_factory=set)
    requests: set[tuple[str, str]] = field(default_factory=set)
    builds: set[str] = field(default_factory=set)  # one outstanding build or start card per plugin
    last_failure: tuple[str, str] | None = None
    invalid: set[tuple[str, str]] = field(default_factory=set)  # reminder calls refused before any write

    def skip(self, key: tuple[str, str]) -> str | None:
        if key in self.requests or (self.builds and _build_name(key) in self.builds):
            return SKIPPED_PENDING
        if key in self.reads:
            return SKIPPED_READ
        if key == self.last_failure or key in self.invalid:
            return SKIPPED_FAILURE
        return None

    def observe(self, key: tuple[str, str], entry: Receipt) -> None:
        lookup = entry.action in _LOOKUPS.get(entry.tool, ())
        if not lookup:
            self.reads.clear()
        self.last_failure = None
        if entry.mutation and entry.outcome == "done":
            self.invalid.clear()  # what was refused may stand now (a cancel freed a slot)
        if entry.facts.get("invalid"):
            self.invalid.add(key)
        if entry.facts.get("uncertain"):
            self.requests.add(key)
        elif entry.outcome == "refused":
            # Page checks are single use. A fresh preflight must permit retrying
            # the same draft, and an approval/access check must still run.
            if lookup:
                # A failed follow-up may require refreshing the original listing.
                self.reads.clear()
                self.last_failure = key
        elif lookup:
            self.reads.add(key)
        elif entry.outcome == "pending" and (entry.mutation or entry.tool in {
            "message_chat", "tell_owner", "start_desktop_task", "propose_job",
        }):
            self.requests.add(key)
            if name := _build_name(key):
                self.builds.add(name)
