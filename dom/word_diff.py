"""A small edit to a line shown once, with the changed words marked, in place of the old line and the new one.

`inline_rows` is the one place that decides which a card shows, so Telegram (`marked`) and the dashboard (which gets the
rows as they are) agree. Nothing is lost either way: the kept and dropped runs of an inline row spell the old line, the
kept and written ones the new line.
"""

from __future__ import annotations

import re
from difflib import SequenceMatcher

SIMILARITY = 0.5  # of the two lines' words, the share they must have in common to read as one line edited
# What a Telegram card marks a change with, as `git diff --word-diff` does. A line that already holds one of these is
# shown as two, so no note text can pass for a mark on the card the owner approves.
_MARKS = ("[-", "-]", "{+", "+}")

_CJK = "\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff"  # written without spaces: each character is a word
_PUNCT = "!-/:-@\\[-`{-~\u2010-\u205e\u3001-\u303f\uff01-\uff0f\uff1a-\uff20\uff3b-\uff40\uff5b-\uff65"
_WORD = f"[^\\s{_CJK}{_PUNCT}]"
# Spaces, one CJK character, a word (with the marks inside it: "don't", "3.5", "10:30", "example.org") or one mark.
# Every character falls to one of these, so a line's tokens join back to the line.
_TOKEN = re.compile(f"\\s+|[{_CJK}]|{_WORD}+(?:[.,:'\u2019-]{_WORD}+)*|[{_PUNCT}]")
_NOT_A_WORD = re.compile(f"[\\s{_PUNCT}]")

Run = tuple[str, str]  # ("=" kept, "-" dropped or "+" written; the text)
Row = str | dict[str, list[Run]]  # a diff line as it is, or {"words": runs} for a removed and an added line folded


def word_runs(old: str, new: str) -> list[Run] | None:
    """The two lines as one, in reading order, or None when they should be shown as two: too little in common, only the
    spacing differs, or one of them holds the card's own marks."""
    if old.split() == new.split() or any(mark in line for mark in _MARKS for line in (old, new)):
        return None
    before, after = _TOKEN.findall(old), _TOKEN.findall(new)
    words = [[token for token in tokens if not _NOT_A_WORD.match(token)] for tokens in (before, after)]
    if not all(words) or SequenceMatcher(None, *words, autojunk=False).ratio() < SIMILARITY:
        return None
    runs: list[Run] = []
    dropped = written = ""
    opcodes = SequenceMatcher(str.isspace, before, after, autojunk=False).get_opcodes()
    for index, (tag, i1, i2, j1, j2) in enumerate(opcodes):
        if tag != "equal":
            dropped += "".join(before[i1:i2])
            written += "".join(after[j1:j2])
            continue
        kept = "".join(before[i1:i2])
        # Two words swapped for two others read as one change, not two with a lone space between them.
        if kept.isspace() and dropped and written and index + 1 < len(opcodes) and opcodes[index + 1][0] == "replace":
            dropped += kept
            written += kept
            continue
        runs += [(op, text) for op, text in (("-", dropped), ("+", written), ("=", kept)) if text]
        dropped = written = ""
    return runs + [(op, text) for op, text in (("-", dropped), ("+", written)) if text]


def _fold(removed: list[str], added: list[str]) -> list[Row]:
    """One block of "-" lines and the "+" lines after it, each edited line folded into one row. In order: a removed line
    takes the first added line after the last one taken that reads as its edit; the rest stay as they are."""
    rows: list[Row] = []
    done_removed = done_added = 0
    for i, old in enumerate(removed):
        for j in range(done_added, len(added)):
            if runs := word_runs(old[1:], added[j][1:]):
                rows += [*removed[done_removed:i], *added[done_added:j], {"words": runs}]
                done_removed, done_added = i + 1, j + 1
                break
    return [*rows, *removed[done_removed:], *added[done_added:]]


def inline_rows(lines: list[str]) -> list[Row]:
    """A change's lines ("-" removed, "+" added, with or without a unified diff's headers) as a card shows them. Lines
    only removed or only added, and rewrites, come back as they were, in their order."""
    headed = len(lines) > 2 and lines[0].startswith("--- ") and lines[1].startswith("+++ ") and lines[2].startswith("@@")
    at = 2 if headed else 0  # the file headers start like changed lines
    rows: list[Row] = list(lines[:at])
    while at < len(lines):
        if not lines[at].startswith("-"):
            rows.append(lines[at])
            at += 1
            continue
        middle = at
        while middle < len(lines) and lines[middle].startswith("-"):
            middle += 1
        end = middle
        while end < len(lines) and lines[end].startswith("+"):
            end += 1
        rows += _fold(lines[at:middle], lines[middle:end])
        at = end
    return rows


def marked(row: Row) -> str:
    """A row as a line of a plain-text card: an inline one after "~", its changes as [-dropped-] and {+written+}."""
    if isinstance(row, str):
        return row
    forms = {"=": ("", ""), "-": ("[-", "-]"), "+": ("{+", "+}")}
    return "~" + "".join(f"{forms[op][0]}{text}{forms[op][1]}" for op, text in row["words"])
