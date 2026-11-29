"""Whether a note line carries a fact, by content: the check the import organizer uses before it lets a fact leave
its queue, and `dom memory requeue-import` uses to find approved facts that never reached a note.

A fact's distinctive tokens are its words without stop words (function words and the generic verbs a note line starts
with, such as "has", "likes" or "prefers"), lightly stemmed, with month names as numbers and numbers without leading
zeros, so "Dentist on 5 December at 10:00" and a reminder "Dentist" due 2026-12-05T10:00 share every token. A line's
coverage of a fact is the share of the fact's distinctive tokens the line holds. A word a negation governs ("not",
"never", "can't"… and the next two distinctive words) matches only a word negated the same way, so "Does not drink
coffee" is not held by "Drinks coffee", while "Likes tea but not coffee" still holds "Likes tea".
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable
from dataclasses import dataclass

# A line carries a fact when it holds at least 70% of the fact's distinctive tokens. Losing a fact is worse than
# trying it again: a false "carries" drops an approved fact silently, while a false "doesn't" only leaves it queued
# (retried a few times, then shown on the Memory page). So a fact of one, two or three distinctive tokens needs all of
# them, and a longer one may lose under a third of its words to rewording ("Reads mysteries every night" for "Reads
# mysteries at night" passes; "Plays tennis on Sundays" for "Plays chess on Sundays" holds 2 of 3 and fails).
CARRIES = 0.7
# Below CARRIES but at or above PARTLY the line holds part of the fact (some of its words survived a rewrite); below
# PARTLY nothing of it is there. Only `dom memory requeue-import` tells these two apart.
PARTLY = 0.4

_TOKEN = re.compile(r"[^\W\d_]+|\d+")
_APOSTROPHES = re.compile(r"['’]")
_NEGATIONS = frozenset({
    "not", "no", "never", "nor", "neither", "without", "cannot", "dont", "doesnt", "didnt", "isnt", "arent", "wasnt",
    "werent", "cant", "couldnt", "wont", "wouldnt", "shouldnt", "havent", "hasnt", "hadnt",
})
_STOP = _NEGATIONS | frozenset({
    "a", "about", "after", "again", "all", "also", "always", "am", "an", "and", "any", "are", "around", "as", "at",
    "be", "because", "been", "being", "both", "but", "by", "called", "can", "could", "currently", "did", "do", "does",
    "during", "each", "enjoy", "enjoys", "etc", "every", "for", "from", "generally", "get", "gets", "go", "goes",
    "going", "got", "had", "has", "have", "having", "he", "her", "here", "hers", "him", "his", "how", "i", "if", "in",
    "into", "is", "it", "its", "just", "keeps", "like", "liked", "likes", "lived", "lives", "living", "love", "loved",
    "loves", "me", "mine", "more",
    "most", "much", "my", "myself", "named", "of", "often", "on", "once", "one", "only", "or", "other", "our", "out",
    "over", "own", "owner", "pm", "prefer", "prefers", "preferred", "really", "s", "she", "should", "so", "some",
    "sometimes", "still", "such", "than", "that", "the", "their", "them", "then", "there", "these", "they", "this",
    "those", "to", "too", "typically", "up", "used", "uses", "using", "usually", "very", "wants", "was", "we", "were",
    "what", "when", "where", "which", "while", "who", "whom", "why", "will", "with", "worked", "working", "works",
    "would", "you", "your", "user",
})
_MONTHS = {
    name: str(number)
    for number, names in enumerate((
        ("january", "jan"), ("february", "feb"), ("march", "mar"), ("april", "apr"), ("may",), ("june", "jun"),
        ("july", "jul"), ("august", "aug"), ("september", "sep", "sept"), ("october", "oct"), ("november", "nov"),
        ("december", "dec"),
    ), 1)
    for name in names
}
_SUFFIXES = (("ies", "y"), ("ing", ""), ("ed", ""), ("es", ""), ("s", ""))


NEGATION_REACH = 2  # the distinctive words after a negation that it governs


@dataclass(frozen=True)
class Tokens:
    words: frozenset[str]  # the distinctive tokens (every token when the text has none)
    negated: frozenset[str] = frozenset()  # the ones a negation governs


def _stem(word: str) -> str:
    if word.isdigit():
        return word.lstrip("0") or "0"
    for suffix, keep in _SUFFIXES:
        if word.endswith(suffix) and len(word) - len(suffix) >= 3 and not (suffix == "s" and word.endswith("ss")):
            word = word[: -len(suffix)] + keep
            break
    return word[:-1] if len(word) > 3 and word.endswith("e") else word


def tokens(text: str) -> Tokens:
    raw = _TOKEN.findall(_APOSTROPHES.sub("", text.casefold()))
    words: list[str] = []
    negated: set[str] = set()
    reach = 0
    for word in raw:
        if word in _NEGATIONS:
            reach = NEGATION_REACH
        elif word not in _STOP:
            words.append(stem := _stem(_MONTHS.get(word, word)))
            if reach:
                negated.add(stem)
                reach -= 1
    if not words:  # a fact of stop words only ("Likes it") is compared by all its words
        return Tokens(frozenset(_stem(word) for word in raw))
    return Tokens(frozenset(words), frozenset(negated))


def _same(a: str, b: str) -> bool:
    """Two stems for one word: equal, or one a longer form of the other ("allergy" and "allergic", "child" and
    "children"): a shared start of at least five letters that misses at most two of the shorter one's."""
    if a == b:
        return True
    if a.isdigit() or b.isdigit() or min(len(a), len(b)) < 5:
        return False
    common = 0
    for x, y in zip(a, b):
        if x != y:
            break
        common += 1
    return common >= 5 and min(len(a), len(b)) - common <= 2


def coverage(fact: Tokens | str, line: Tokens | str) -> float:
    """The share of the fact's distinctive tokens the line holds, each negated the same way in both."""
    fact = tokens(fact) if isinstance(fact, str) else fact
    line = tokens(line) if isinstance(line, str) else line
    if not fact.words:
        return 0.0
    rest = [word for word in line.words if len(word) >= 5]
    found = 0
    if any(word.isdigit() and word not in line.words for word in fact.words):
        # A date, time or count the line doesn't repeat makes it another fact: the line holds part of it at most.
        return min(PARTLY, sum(word in line.words for word in fact.words) / len(fact.words))
    for word in fact.words:
        negated = word in fact.negated
        if word in line.words:
            found += (word in line.negated) == negated
        elif len(word) >= 5:
            found += any(_same(word, other) and (other in line.negated) == negated for other in rest)
    return found / len(fact.words)


def join(parts: Iterable[Tokens]) -> Tokens:
    """What several lines hold together (a fact the plan split over a note line and a reminder)."""
    parts = list(parts)
    return Tokens(frozenset().union(*(part.words for part in parts)), frozenset().union(*(part.negated for part in parts)))


def carries(fact: Tokens | str, line: Tokens | str) -> bool:
    return coverage(fact, line) >= CARRIES


def shortest(fact: Tokens | str) -> int:
    """The length of the shortest text that could carry the fact: its shortest distinctive tokens, as many as CARRIES
    needs, one space apart (a long one may be matched by a five-letter form of it). No line for it can be shorter,
    however it is condensed."""
    fact = tokens(fact) if isinstance(fact, str) else fact
    words = sorted(min(len(word), 5) for word in fact.words)
    needed = math.ceil(CARRIES * len(words) - 1e-9)
    return sum(words[:needed]) + max(needed - 1, 0)


def best(fact: Tokens | str, lines: Iterable[Tokens]) -> float:
    """The highest coverage of the fact by any of the lines."""
    fact = tokens(fact) if isinstance(fact, str) else fact
    return max((coverage(fact, line) for line in lines), default=0.0)
