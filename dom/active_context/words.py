"""Word handling shared by the draft checks, the learning word check and the history search (spec §3.3, V8)."""

from __future__ import annotations

import re
from collections.abc import Iterable
from functools import lru_cache
from pathlib import Path

from dom.active_context.sensitive_words import ORDINARY_PHRASES, SENSITIVE_KINDS, SENSITIVE_PHRASES, TIME_WORDS

STOPWORDS = frozenset({"a", "an", "the", "some", "my", "his", "her", "their", "its", "to", "for", "of", "at", "in", "on"})
LEADING = ("is", "has")
_TOKEN = re.compile(r"[a-z']+")
COMMON_WORDS_PATH = Path(__file__).with_name("common_words.txt")


def tokens(text: str) -> list[str]:
    """Case-folded word tokens, apostrophes kept inside a word."""
    return [token.strip("'") for token in _TOKEN.findall(text.casefold()) if token.strip("'")]


def stem(word: str) -> str:
    """V8's suffix rule: strip "ing", "es", "s" or "ed", keeping a stem of at least 3 letters."""
    for suffix in ("ing", "es", "s", "ed"):
        if word.endswith(suffix) and len(word) - len(suffix) >= 3:
            return word[: -len(suffix)]
    return word


def normalise(predicate: str) -> frozenset[str]:
    """V8's normal form: case-folded, the leading "is"/"has" dropped, stopwords dropped, each token stemmed."""
    words = tokens(predicate)
    if words and words[0] in LEADING:
        words = words[1:]
    return frozenset(stem(word) for word in words if word not in STOPWORDS)


def similar(a: str, b: str, *, cosine: float | None = None) -> bool:
    """Two predicates are duplicates when their normal forms are equal, their Jaccard similarity is at least 0.75, or
    (with an embedding) their cosine is at least 0.9."""
    left, right = normalise(a), normalise(b)
    if left == right:
        return True
    union = left | right
    if union and len(left & right) / len(union) >= 0.75:
        return True
    return cosine is not None and cosine >= 0.9


def _forms(word: str) -> set[str]:
    return {word, stem(word)}


@lru_cache(maxsize=None)
def _list_forms(words: tuple[str, ...]) -> frozenset[str]:
    return frozenset(form for word in words for form in _forms(word))


def hits(text: str, words: Iterable[str]) -> list[str]:
    """The tokens of `text` that match a list word, stems on both sides (Appendix A)."""
    forms = _list_forms(tuple(words))
    return [token for token in tokens(text) if _forms(token) & forms]


_ORDINARY = re.compile(r"\b(?:" + "|".join(ORDINARY_PHRASES) + r")\b")
_SENSITIVE = [(re.compile(r"\b(?:" + "|".join(phrases) + r")\b"), word) for word, phrases in SENSITIVE_PHRASES.items()]


def sensitive_hits(text: str, words: Iterable[str]) -> list[str]:
    """`hits` for a sensitive list, once the exact phrases in which a list word is ordinary (ORDINARY_PHRASES) are
    taken out ("5 March", "phone charging": any other use of the word still hits) and each exact phrase with a
    sensitive sense of an unlisted word (SENSITIVE_PHRASES) is read as the list word it stands for ("I'm ill")."""
    text = _ORDINARY.sub(" ", text.casefold())
    for phrase, word in _SENSITIVE:
        text = phrase.sub(f" {word} ", text)
    return hits(text, words)


def sensitive_kind(text: str) -> str | None:
    """The first sensitive kind whose word list `text` hits, or None."""
    for kind, words in SENSITIVE_KINDS.items():
        if sensitive_hits(text, words):
            return kind
    return None


def time_words(text: str) -> list[str]:
    return hits(text, TIME_WORDS)


@lru_cache(maxsize=1)
def common_words() -> frozenset[str] | None:
    """The bundled common-word list, or None when it is missing (V3 then refuses)."""
    try:
        text = COMMON_WORDS_PATH.read_text(encoding="utf-8")
    except OSError:
        return None
    words = frozenset(line.strip() for line in text.splitlines() if line.strip())
    return words or None


def content_words(text: str) -> list[str]:
    """Tokens that carry meaning: no stopword, no leading verb."""
    return [token for token in tokens(text) if token not in STOPWORDS and token not in LEADING]
