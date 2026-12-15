"""Who may see a structured fact (spec §7; owner decision M1, 8 Dec 2026).

One pure function decides a fact's audience, `effective`, and one decides whether a chat may read it, `visible`.
Prompt assembly, recall, search and the memory pass all ask these two, so the rule lives in code once and no prompt
text is trusted to keep a fact in its chat.

An audience is one of three strings:

* `owner_dm`: only the owner's DM.
* `chat:<id>`: that chat, and the owner's DM.
* `any`: any chat. A fact about a person reaches a chat only while that person is in it.

The floor: a fact takes, at most, the audience of where it was said. Told in the owner's DM, typed on the dashboard,
imported or carried over from the old notes with no tag: the owner's DM only. Told in a friend's DM: that DM. Told in a
group: that group, unless the page is set to "Anywhere". Only the owner's own override on the fact itself widens past
the floor.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

OWNER_DM = "owner_dm"
ANY = "any"
CHAT = "chat:"
DEFAULTS = ("owner_dm", "source_chat", "this_group", "any")
DEFAULT_LABELS = {
    "owner_dm": "Only your DM",
    "source_chat": "Where it was said",
    "this_group": "This group",
    "any": "Anywhere",
}


def chat(chat_id: int | str) -> str:
    return f"{CHAT}{chat_id}"


def is_group_chat(chat_id: str | None) -> bool:
    return bool(chat_id) and str(chat_id).startswith("-")


def valid(audience: object) -> bool:
    """An audience a fact's override may hold."""
    if audience in (OWNER_DM, ANY):
        return True
    if not isinstance(audience, str) or not audience.startswith(CHAT):
        return False
    rest = audience[len(CHAT):]
    return rest.lstrip("-").isdigit()


def narrowest(a: str, b: str) -> str:
    """The audience both allow: two different chats share only the owner's DM."""
    if a == b:
        return a
    if a == ANY:
        return b
    if b == ANY:
        return a
    return OWNER_DM


def presence(audience: str, kind: str, entity_id: int) -> int | None:
    """The person who must be present outside the owner's DM."""
    return entity_id if audience == ANY and kind in ("person", "owner") else None


def wider(a: str, b: str, *, required: int | None = None, resulting: int | None = None) -> bool:
    """Whether `b` reaches somewhere `a` does not (a change from `a` to `b` widens)."""
    if required is not None and b != OWNER_DM and required != resulting:
        return True  # even a single chat could read it while the original person is absent
    return narrowest(a, b) != b


def ceiling(fact: Mapping[str, Any], owner_chat_id: str) -> str:
    """The widest audience a fact may take without the owner: where it was said."""
    source = fact.get("source_chat_id")
    if fact.get("source_kind") != "chat" or source is None or str(source) == str(owner_chat_id):
        return OWNER_DM
    return chat(source)


def effective(fact: Mapping[str, Any], entity: Mapping[str, Any], owner_chat_id: str) -> str:
    """Who may see `fact`, filed on `entity`. The fact's own override wins; otherwise the page's default, bounded by
    the floor."""
    override = fact.get("visibility_override")
    if override:
        return override
    floor = ceiling(fact, owner_chat_id)
    default = entity.get("default_visibility") or "source_chat"
    if default == OWNER_DM:
        return OWNER_DM
    if default == ANY:
        return ANY if is_group_chat(fact.get("source_chat_id")) and floor != OWNER_DM else floor
    if default == "this_group":
        group = entity.get("telegram_chat_id")
        return narrowest(floor, chat(group)) if group else OWNER_DM
    return floor


@dataclass(frozen=True)
class Where:
    """The chat a prompt, a recall or a search is for. `present`: entity ids of the people in it (window senders)."""

    chat_id: str
    scope: str  # "owner_dm", "group" or "friend_dm"
    present: frozenset[int] = field(default_factory=frozenset)

    def __post_init__(self) -> None:
        object.__setattr__(self, "chat_id", str(self.chat_id))


def visible(audience: str, where: Where, entity_kind: str, entity_id: int) -> bool:
    """Whether a fact with `audience`, filed on that page, may be read in `where`."""
    if where.scope == "owner_dm":
        return True
    if audience == OWNER_DM or not audience:
        return False
    if audience.startswith(CHAT):
        return audience[len(CHAT):] == where.chat_id
    if audience == ANY:  # about a person (the owner too): only while they are in the chat
        return presence(audience, entity_kind, entity_id) is None or entity_id in where.present
    return False


def initial_default(kind: str, source_chat_id: str | None, owner_chat_id: str) -> str:
    """A new page's default (M1): a person's is "Where it was said", a group's "This group", the owner's "Only your
    DM"; a place, project, goal or topic page is the owner's when it starts in their DM or an import, else where it
    was said."""
    if kind == "owner":
        return OWNER_DM
    if kind == "person":
        return "source_chat"
    if kind == "group":
        return "this_group"
    if source_chat_id is None or str(source_chat_id) == str(owner_chat_id):
        return OWNER_DM
    return "source_chat"
