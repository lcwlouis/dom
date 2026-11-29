"""The code checks every new predicate passes (spec §3.3): drafts, owner edits and entries the owner adds.

Each check returns its stage code when it refuses, so an event records "V3" and never the text. V5's pinned-Jev
question is asked by the caller after these pass (`ActiveContext._jev_sensitive`); everything here is code.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field

from dom.active_context import words as W
from dom.active_context.seeds import BUSY, MAX_FAMILIES, MAX_SPECIFICS

SHAPE = re.compile(r"^(is|has) [a-z' -]+$")
REASONS = {
    "V1": "isn't a short sentence starting with 'is' or 'has'",
    "V2": "has a name Dom knows",
    "V3": "copies your words",
    "V4": "has a private term",
    "V5": "mentions something sensitive",
    "V6": "says a time",
    "V7": "looks like a secret",
    "V8": "is already on the list",
    "V9": "has no family it can join",
}


@dataclass(frozen=True)
class Entry:
    id: int
    family: str
    level: str
    predicate: str
    status: str
    parent_id: int | None = None
    merged_into: int | None = None


@dataclass
class CheckInputs:
    sources: Sequence[str] = ()                      # the source texts (V3); empty when they are gone
    names: frozenset[str] | None = frozenset()      # known person and entity names; None: the read failed
    private: tuple[frozenset[str], bool] = (frozenset(), True)  # private terms and whether the set is complete
    common: frozenset[str] | None = None             # None: the common-word list is missing
    entries: Sequence[Entry] = ()                    # every entry, any status (V8)
    secret_check: Callable[[str], bool] | None = None  # True when clean; raising means the config is unreadable
    skip: frozenset[str] = field(default_factory=frozenset)  # stages to skip (V8 when editing an entry against itself)
    self_id: int | None = None


@dataclass(frozen=True)
class Refusal:
    stage: str
    duplicate: int | None = None  # V8: the entry it duplicates

    @property
    def reason(self) -> str:
        return REASONS.get(self.stage, self.stage)


def _whole(term: str, text: str) -> bool:
    term = term.casefold().strip()
    return bool(term) and re.search(rf"(?<![a-z0-9']){re.escape(term)}(?![a-z0-9'])", text) is not None


def _runs(text: str, n: int = 3) -> set[tuple[str, ...]]:
    tokens = W.tokens(text)
    return {tuple(tokens[i:i + n]) for i in range(len(tokens) - n + 1)}


def check_shape(predicate: str) -> bool:
    words = predicate.split(" ")
    return bool(SHAPE.match(predicate)) and 2 <= len(words) <= 8 and len(predicate) <= 48 and "  " not in predicate


def duplicate_of(predicate: str, entries: Iterable[Entry], *, self_id: int | None = None) -> Entry | None:
    for entry in entries:
        if entry.id != self_id and W.similar(predicate, entry.predicate):
            return entry
    return None


def code_checks(predicate: str, inputs: CheckInputs) -> Refusal | None:
    """V1-V4 and V6-V8 in order, and V5's word lists; the first refusal wins."""
    text = predicate.casefold()
    if not check_shape(predicate):
        return Refusal("V1")
    tokens = W.tokens(predicate)
    if inputs.names is None:
        return Refusal("V2")
    name_words = {word for name in inputs.names for word in W.tokens(name)} - W.STOPWORDS
    if any(token in name_words for token in tokens if token not in W.LEADING):
        return Refusal("V2")
    if any(_whole(name, text) for name in inputs.names if " " in name.strip()):
        return Refusal("V2")
    if inputs.common is None:
        return Refusal("V3")
    own = _runs(predicate)
    source_tokens: set[str] = set()
    for source in inputs.sources:
        if own & _runs(source):
            return Refusal("V3")
        source_tokens.update(W.tokens(source))
    if any(token in source_tokens and token not in inputs.common for token in W.content_words(predicate)):
        return Refusal("V3")
    terms, complete = inputs.private
    if not complete:
        return Refusal("V4")
    if any(_whole(term, text) for term in terms):
        return Refusal("V4")
    if W.sensitive_kind(predicate) is not None:
        return Refusal("V5")
    if W.time_words(predicate):
        return Refusal("V6")
    if inputs.secret_check is not None:
        try:
            if not inputs.secret_check(predicate):
                return Refusal("V7")
        except (OSError, ValueError):
            return Refusal("V7")
    if "V8" not in inputs.skip and (dup := duplicate_of(predicate, inputs.entries, self_id=inputs.self_id)):
        return Refusal("V8", dup.id)
    return None


def family_check(family: str, entries: Sequence[Entry], *, new_general: str | None = None) -> Refusal | None:
    """V9: an existing family other than busy with room, or "new" (with a general predicate) while under 12 families."""
    active = [entry for entry in entries if entry.status == "active"]
    families = {entry.family for entry in active if entry.level == "general"}
    if family == "new":
        if not new_general or len(families) >= MAX_FAMILIES:
            return Refusal("V9")
        return None
    if family == BUSY or family not in families:
        return Refusal("V9")
    if sum(1 for entry in active if entry.family == family and entry.level == "specific") >= MAX_SPECIFICS:
        return Refusal("V9")
    return None
