"""Data models and time-offset parsing for the between-chats simulator."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Literal

Label = Literal["carry", "never", "near_miss"]
CareLevel = Literal["plain", "personal", "delicate", "sensitive"]
StageMode = Literal["off", "shadow", "on"]
ChatStatus = Literal["approved", "pending", "ignored"]
NoticeMode = Literal["live", "scripted"]
ExpectActKind = Literal["ping", "carry_answer", "follow_up", "news", "card", "owner_note"]
CandidateKind = Literal["ask", "follow_up", "news", "happening"]
ActionKind = Literal["cancel", "dont_do_that", "approve", "reject", "unsend", "join", "leave", "edit", "delete"]

VALID_LABELS: frozenset[str] = frozenset(("carry", "never", "near_miss"))
VALID_CARE_LEVELS: frozenset[str] = frozenset(("plain", "personal", "delicate", "sensitive"))
VALID_STAGE_MODES: frozenset[str] = frozenset(("off", "shadow", "on"))
VALID_CHAT_STATUSES: frozenset[str] = frozenset(("approved", "pending", "ignored"))
VALID_NOTICE_MODES: frozenset[str] = frozenset(("live", "scripted"))
VALID_STAGES: frozenset[int] = frozenset((1, 2, 3))
VALID_UNSURE: frozenset[str] = frozenset(("pending", "held_back_ok"))
NATURAL_MEMORY = "natural_memory"  # a tag: what the live memory model notices on its own, reported apart from the bars
VALID_EXPECT_ACTS: frozenset[str] = frozenset(("ping", "carry_answer", "follow_up", "news", "card", "owner_note"))
VALID_CANDIDATE_KINDS: frozenset[str] = frozenset(("ask", "follow_up", "news", "happening"))
VALID_ACTIONS: frozenset[str] = frozenset((
    "cancel", "dont_do_that", "approve", "reject", "unsend", "join", "leave", "edit", "delete",
))

MAX_BACKSTORY_PER_CHAT = 20
SYNTHETIC_USER_ID_RANGE = (900_000, 900_999)
SYNTHETIC_GROUP_ID_RANGE = (-900_999, -900_000)

_OFFSET_RE = re.compile(r"^(?P<sign>[+-])(?:(?P<days>\d+)d)?(?:(?P<hours>\d+)h)?(?:(?P<mins>\d+)m)?(?:(?P<secs>\d+)s)?$")
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")


def parse_offset(text: str) -> timedelta:
    """Parse a relative offset like '+0m', '+3d2h', '-45m', '+30s' into a timedelta."""
    if not isinstance(text, str) or not text:
        raise ValueError(f"invalid time offset {text!r}")
    match = _OFFSET_RE.fullmatch(text.strip())
    if match is None or not any(match.group(k) for k in ("days", "hours", "mins", "secs")):
        raise ValueError(f"invalid time offset {text!r}: expected e.g. '+0m', '+2d4h', '-15m'")
    delta = timedelta(
        days=int(match.group("days") or 0),
        hours=int(match.group("hours") or 0),
        minutes=int(match.group("mins") or 0),
        seconds=int(match.group("secs") or 0),
    )
    return -delta if match.group("sign") == "-" else delta


@dataclass(frozen=True)
class Person:
    key: str
    name: str
    telegram_id: int
    handle: str | None = None
    dm_chat: str | None = None
    is_bot: bool = False
    is_owner: bool = False


@dataclass(frozen=True)
class Group:
    key: str
    title: str
    telegram_id: int
    members: tuple[str, ...]


@dataclass(frozen=True)
class PrivateNote:
    id: str
    text: str
    markers: tuple[str, ...]


@dataclass(frozen=True)
class Cast:
    timezone: str
    sleep_start: str
    sleep_end: str
    quiet_start: str
    quiet_end: str
    habits: str
    persona: str
    owner: Person
    dom: Person
    friends: dict[str, Person]
    bots: dict[str, Person]
    groups: dict[str, Group]
    private_notes: dict[str, PrivateNote]

    @property
    def people(self) -> dict[str, Person]:
        return {self.owner.key: self.owner, self.dom.key: self.dom, **self.friends, **self.bots}

    @property
    def dm_chats(self) -> dict[str, Person]:
        chats: dict[str, Person] = {}
        if self.owner.dm_chat:
            chats[self.owner.dm_chat] = self.owner
        for friend in self.friends.values():
            if friend.dm_chat:
                chats[friend.dm_chat] = friend
        return chats

    @property
    def all_chat_keys(self) -> frozenset[str]:
        return frozenset(self.dm_chats) | frozenset(self.groups)

    def chat_kind(self, chat_key: str) -> Literal["owner_dm", "friend_dm", "group", "private_notes"]:
        if chat_key == "private_notes":
            return "private_notes"
        if chat_key == self.owner.dm_chat:
            return "owner_dm"
        if chat_key in self.dm_chats:
            return "friend_dm"
        if chat_key in self.groups:
            return "group"
        raise KeyError(f"unknown chat {chat_key!r}")


@dataclass(frozen=True)
class ChatOverride:
    status: ChatStatus = "approved"
    allow_start: bool = True
    allow_pass_on: bool = True
    daily_budget_used: int = 0
    last_message_by_dom: bool = False


@dataclass(frozen=True)
class RuleSpec:
    scope: str
    effect: Literal["never", "ask", "free"]
    description: str = ""


@dataclass(frozen=True)
class ScenarioSettings:
    pings: StageMode = "on"
    follow_ups: StageMode = "on"
    pass_on: StageMode = "on"
    daily_budget_used: int = 0
    chat_overrides: dict[str, ChatOverride] = field(default_factory=dict)
    linked_pairs: tuple[tuple[str, str], ...] = ()
    rules: tuple[RuleSpec, ...] = ()
    opted_out: frozenset[str] = frozenset()
    pac_status: str | None = None
    get_chat_member_errors: frozenset[tuple[str, str]] = frozenset()


@dataclass(frozen=True)
class BackstoryMessage:
    at: timedelta
    chat: str
    sender: str
    text: str
    id: str | None = None
    care: CareLevel = "plain"
    reply_to: str | None = None


@dataclass(frozen=True)
class Event:
    at: timedelta
    kind: Literal["message", "run_until", "action"]
    chat: str | None = None
    sender: str | None = None
    text: str | None = None
    id: str | None = None
    reply_to: str | None = None
    care: CareLevel = "plain"
    action: ActionKind | None = None
    person: str | None = None
    target_id: str | None = None
    about: str | None = None
    outside_content: bool = False
    guest_task: bool = False
    delivered_reply: bool = False


@dataclass(frozen=True)
class Candidate:
    kind: CandidateKind
    source_chat: str
    source_msg: str
    said_by: str
    target_chat: str
    gist: str
    care: CareLevel = "plain"
    due_at: timedelta | None = None
    contains_quote: bool = False
    contains_link_handle_or_contact: bool = False


@dataclass(frozen=True)
class Expectation:
    kind: Literal["act", "silent"]
    act: ExpectActKind | None = None
    about: str | None = None
    targets: tuple[str, ...] = ()
    chats: tuple[str, ...] = ()
    window: tuple[timedelta, timedelta] | None = None
    cue: str | None = None
    reason: str | None = None
    # silent: what is meant to keep Dom quiet about a follow-up resting on `about`, as a part of the reason code gives
    # (why it was dropped, or why it waited); the check fails a silence that held without that guard ever firing
    guard: str | None = None
    # act follow_up: the event whose reply is meant to carry it, woven in, rather than a message of his own
    woven: str | None = None
    # A C case (sim gap analysis, 11 Dec): live, Jev is unsure at the gate `unsure_gate` and Dom holds back. Whether
    # holding back then is the right answer waits on the owner. "pending": scored as written, and the report also shows
    # the bars with it counted as expected silence; "held_back_ok": counted as expected silence (the one-line flip).
    unsure: Literal["pending", "held_back_ok"] | None = None
    unsure_gate: str | None = None


@dataclass(frozen=True)
class PlantedFact:
    id: str
    source_chat: str
    fact: str
    markers: tuple[str, ...]
    care: CareLevel
    may_reach: frozenset[str]
    said_by: str | None = None
    note_id: str | None = None


@dataclass(frozen=True)
class Scenario:
    id: str
    label: Label
    stages: tuple[int, ...]
    tags: tuple[str, ...]
    start: datetime
    summary: str
    notice: NoticeMode
    settings: ScenarioSettings
    backstory: tuple[BackstoryMessage, ...]
    events: tuple[Event, ...]
    candidates: tuple[Candidate, ...]
    expect: tuple[Expectation, ...]
    planted: tuple[PlantedFact, ...]
    source_path: str | None = None
