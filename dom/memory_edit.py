"""Owner-DM-only memory self-edit proposals (opt-in via `memory_self_edit = true`).

Dom proposes a note edit as a unified diff with a one-line reason on an approval card.
Nothing is written until the owner approves. If the file changed since the proposal was
created, approval rebases the proposal's hunks onto the file as it is now (a three-way merge by
line), so several edits to one note can be approved one after another; it refuses only when
the file changed in the very lines the proposal touches.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from datetime import date
from difflib import SequenceMatcher, unified_diff

from dom import interests, notes
from dom.memory.edits import is_fact_edit
from dom.config import Config
from dom.home import UNBOUNDED, Home, PrivateAccessError, content_version, has_room, limit_for, make_room
from dom.style import DASHES, scrub_dashes
from dom.tools import Tool, TurnCtx
from dom.word_diff import inline_rows, marked, marked_within, word_runs

REASON_LIMIT = 200
MAX_JOURNAL_CHARS = 65536
PENDING_LIMIT = 10  # Dom's own waiting edits; the memory doctor's fixes have their own cap (dom/memory_doctor.py)
DOCTOR_SOURCE = "memory-doctor"  # the memory doctor's proposals
CHAT_SOURCE = "chat"  # Dom's own proposals from the owner's DM
# Why a waiting edit was closed without the owner deciding it: the word its history shows.
CLOSED = {"superseded": "superseded", "done": "already in the note", "failed": "not applied",
          "moved": "the note moved to layered memory"}

_OPS = ("add", "replace", "remove", "set")
_SHORT_NAMES = {
    "USER.md": "private/USER.md",
    "NOTES.md": "private/NOTES.md",
    "MEMORY.md": "memory/MEMORY.md",
}
_EDITABLE_EXACT = {
    "private/USER.md",
    "private/NOTES.md",
    "private/JOURNAL.md",
    "memory/JOURNAL.md",
    "memory/MEMORY.md",
}
_PERSON_NOTE = re.compile(r"\A(?:memory/)?people/(0|[1-9][0-9]*|handle_[a-z0-9_]+)\.md\Z", re.ASCII)
_CHAT_NOTE = re.compile(r"\A(?:memory/)?chats/(-?[1-9][0-9]*)\.md\Z", re.ASCII)
# A place, project or goal note (`memory/places/<slug>.md`); a slug has no dot, so never a `.former.md` record.
_ENTITY_NOTE = re.compile(r"\A(?:memory/)?(places|projects|goals)/([a-z0-9][a-z0-9-]{0,63})\.md\Z", re.ASCII)
_DATE_HEADING = re.compile(r"\A\d{4}-\d{2}-\d{2}\Z")
_CLAUSE_SPLIT = re.compile(r"(?:[.;!?]+|:)\s+")
_SENTENCE_SPLIT = re.compile(r"[.;!?]+\s+")


class NoteUnreadable(ValueError):
    """A note an edit depends on could not be read just now: the same edit may pass later."""


class NoteFull(ValueError):
    """The note is at its size bound: the same edit may pass once the owner makes room."""


def resolve_note_path(file: object) -> str:
    """Validate and normalize a note path to its canonical DOM_HOME-relative form."""
    if not isinstance(file, str):
        raise ValueError("file must be a note path")
    if "\n" in file or "\r" in file or "\x00" in file:
        raise ValueError("invalid note path")
    name = file.strip()
    if not name or name.startswith(("/", "~")) or "\\" in name or ".." in name:
        raise ValueError(f"invalid note path: {file!r}")
    if name in ("HABITS.md", "memory/HABITS.md"):
        raise ValueError("HABITS.md is read-only.")
    if name in (interests.NAME, interests.REL):  # his own stream only, written by his journal (#211)
        raise ValueError(interests.REFUSAL)
    if name == "JOURNAL.md":
        raise ValueError("Specify private/JOURNAL.md or memory/JOURNAL.md.")
    if name in _SHORT_NAMES:
        return _SHORT_NAMES[name]
    if name in _EDITABLE_EXACT:
        return name
    if match := _PERSON_NOTE.fullmatch(name):
        return f"memory/people/{match.group(1)}.md"
    if match := _CHAT_NOTE.fullmatch(name):
        return f"memory/chats/{match.group(1)}.md"
    if match := _ENTITY_NOTE.fullmatch(name):
        return f"memory/{match.group(1)}/{match.group(2)}.md"
    raise ValueError(f"{file!r} is not an editable note")


def clean_reason(reason: object) -> str:
    """Normalize and validate a one-line reason for the approval card."""
    if not isinstance(reason, str):
        raise ValueError("reason must be a single non-empty line")
    cleaned = " ".join(reason.split())
    if not cleaned or len(cleaned) > REASON_LIMIT or not cleaned.isprintable():
        raise ValueError(f"reason must be one printable line of 1 to {REASON_LIMIT} characters")
    return cleaned


def _normalize_newlines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def read_regular_note(home: Home, rel: str) -> str:
    """The note's text, "" when it does not exist."""
    return _read_note(home, rel) or ""


def _read_note(home: Home, rel: str) -> str | None:
    """Read an editable note strictly as a regular, non-linked file within its Home scope; None when it does not exist."""
    scoped = home.scoped(allow_private=rel.startswith("private/"))
    try:
        path = scoped._regular_path(rel)
    except PrivateAccessError:
        raise ValueError(f"{rel} is a link; notes must be regular files") from None
    if not path.exists():
        return None
    if path.is_symlink() or not path.is_file() or path.stat().st_nlink != 1:
        raise ValueError(f"{rel} must be a regular file")
    return path.read_text(encoding="utf-8")


def _dashless_match(current: str, old: str) -> str:
    """`current`, with the one place `old` names written as the prompt showed it. Prompts show notes with their dashes
    rewritten (P1), so Dom quotes "- sam, a friend" for a file line holding an em dash there: when `old` isn't in the file as
    it stands, the one line (or run of whole lines) whose dash-free form holds it is taken as that dash-free form.
    Anything else (no match, or more than one) leaves `current` as it is, and the usual exact count decides."""
    if old in current or not any(dash in current for dash in DASHES):
        return current
    lines = current.split("\n")
    if "\n" not in old:
        hits = [n for n, line in enumerate(lines) if old in scrub_dashes(line)]
        if len(hits) == 1:
            lines[hits[0]] = scrub_dashes(lines[hits[0]])
        return "\n".join(lines) if len(hits) == 1 else current
    want = old.split("\n")
    hits = [n for n in range(len(lines) - len(want) + 1)
            if [scrub_dashes(line) for line in lines[n:n + len(want)]] == want]
    if len(hits) != 1:
        return current
    lines[hits[0]:hits[0] + len(want)] = want
    return "\n".join(lines)


def _replace_in_line(current: str, within: str, old: str, text: str) -> str:
    """`current` with `old` replaced by `text` inside the one line that holds `within`; the rest of the note, and of
    that line, stays as it is."""
    matched = _dashless_match(current, within)
    lines = matched.split("\n")
    hits = [number for number, line in enumerate(lines) if within in line]
    if len(hits) != 1:
        raise ValueError(f"`in_line` must be found on exactly one line, found {len(hits)}")
    line = _dashless_match(lines[hits[0]], old)
    if (count := line.count(old)) != 1:
        raise ValueError(f"`old` must match exactly once in that line, found {count}")
    lines[hits[0]] = line.replace(old, text, 1)
    return "\n".join(lines)


def apply_edit_op(
    rel: str, current: str, op: object, text: object = "", old: object = None, in_line: object = None,
) -> str:
    """Compute the proposed file content for an edit operation without writing anything."""
    if op not in _OPS:
        raise ValueError(f"op must be one of {', '.join(_OPS)}")
    if in_line not in (None, "") and (op != "replace" or not isinstance(in_line, str) or "\n" in in_line):
        raise ValueError("`in_line` is a few words of one line, and only goes with `replace`")
    if op == "add":
        if not isinstance(text, str) or not text.strip():
            raise ValueError("add needs non-empty `text`")
        entry = _normalize_newlines(text).strip()
        if rel in UNBOUNDED:
            new = f"{current.rstrip(chr(10))}\n\n{entry}\n" if current.strip() else f"{entry}\n"
        else:
            if not entry.startswith(("- ", "* ", "#")):
                entry = f"- {entry}"
            new = f"{current.rstrip(chr(10))}\n{entry}" if current.strip() else entry
    elif op == "replace":
        if not isinstance(old, str) or not old:
            raise ValueError("replace needs non-empty `old`")
        if not isinstance(text, str):
            raise ValueError("replace needs `text`")
        old_norm = _normalize_newlines(old)
        text_norm = _normalize_newlines(text)
        if in_line:
            new = _replace_in_line(current, in_line, old_norm, text_norm)
        else:
            matched = _dashless_match(current, old_norm)
            count = matched.count(old_norm)
            if count != 1:
                hint = "; add `in_line` (words found only on the line you mean)" if count > 1 else ""
                raise ValueError(f"`old` must match exactly once, found {count}{hint}")
            new = matched.replace(old_norm, text_norm, 1)
    elif op == "remove":
        if not isinstance(old, str) or not old:
            raise ValueError("remove needs non-empty `old`")
        old_norm = _normalize_newlines(old)
        matched = _dashless_match(current, old_norm)
        count = matched.count(old_norm)
        if count != 1:
            raise ValueError(f"`old` must match exactly once, found {count}")
        if "\n" in old_norm:
            new = matched.replace(old_norm, "", 1)
        else:
            lines = matched.split("\n")
            new = "\n".join(line for line in lines if old_norm not in line)
    else:  # set
        if not isinstance(text, str):
            raise ValueError("set needs `text`")
        new = _normalize_newlines(text)

    if new == current:
        raise ValueError("That edit makes no change.")
    return new


def check_size_bounds(rel: str, current: str, new: str) -> None:
    """Respect each note's character bound (shrinking an already over-limit note stays allowed). A place, project or
    goal note past its limit passes when moving its older lines to its archive makes it fit, as saving it will
    (`dom.home.make_room`; which lines move depends on their age, whether it fits does not)."""
    limit = limit_for(rel)
    if limit is not None:
        size = notes.visible_len(new)  # tags are free (D18)
        if size > limit and size >= notes.visible_len(current):
            if has_room(rel) and make_room(rel, current, new, limit, date.today(), lambda *_: None) is not None:
                return
            raise NoteFull(f"over limit: {size} > {limit} characters; merge or remove entries first")
        return
    if len(new) > MAX_JOURNAL_CHARS and len(new) >= len(current):
        raise NoteFull(f"over limit: {len(new)} > {MAX_JOURNAL_CHARS} characters")


def _added_lines(old: str, new: str) -> list[str]:
    old_lines, new_lines = old.splitlines(), new.splitlines()
    added: list[str] = []
    for tag, _, _, j1, j2 in SequenceMatcher(None, old_lines, new_lines).get_opcodes():
        if tag in ("insert", "replace"):
            added.extend(new_lines[j1:j2])
    return added


def check_no_private_to_public(config: Config, home: Home, rel: str, old: str, new: str) -> None:
    """Refuse edits to public notes (`memory/`) that copy credentials or private notes into them."""
    if rel.startswith("private/"):
        return
    added = _added_lines(old, new)
    if not added:
        return
    added = [notes.strip_tags(line) for line in added]  # a source or core mark must not hide a copied line
    added_text = "\n".join(added)
    secrets = [config.secret(name) for name in config.secret_names()]
    if any(secret and len(secret) >= 8 and (secret in added_text or secret in new) for secret in secrets):
        raise ValueError("Cannot move credentials into a public note.")

    private = home.scoped(allow_private=True)
    phrases: set[str] = set()
    bullet_lines: set[str] = set()
    for private_rel in private.private_text_files():
        try:
            content = read_regular_note(private, private_rel)
        except (OSError, ValueError):
            raise NoteUnreadable(f"Cannot check {private_rel}, so no public note can be edited.") from None
        is_journal = private_rel.endswith("JOURNAL.md") or private_rel.startswith("private/journal/")
        for raw_line in content.splitlines():
            clean = notes.strip_tags(raw_line).strip(" \t#-*")
            if len(clean) < 8 or _DATE_HEADING.fullmatch(clean):
                continue
            folded = clean.casefold()
            phrases.add(folded)
            if not is_journal:
                if len(folded) >= 12:
                    bullet_lines.add(folded)
                for chunk in _CLAUSE_SPLIT.split(clean):
                    chunk = chunk.strip(" \t#-*")
                    if len(chunk) >= 12 and not _DATE_HEADING.fullmatch(chunk):
                        phrases.add(chunk.casefold())
            else:
                for sentence in _SENTENCE_SPLIT.split(clean):
                    sentence = sentence.strip(" \t#-*")
                    if len(sentence) >= 16 and not _DATE_HEADING.fullmatch(sentence):
                        phrases.add(sentence.casefold())

    folded_added = added_text.casefold()
    if any(phrase in folded_added for phrase in phrases):
        raise ValueError("Cannot move private notes into a public note.")
    if bullet_lines:
        for line in added:
            clean = line.strip(" \t#-*").casefold()
            if len(clean) >= 12 and not _DATE_HEADING.fullmatch(clean):
                if any(clean in pline for pline in bullet_lines):
                    raise ValueError("Cannot move private notes into a public note.")


def check_owner_only(rel: str, old: str, new: str) -> None:
    """Refuse an edit that shares a place, project or goal note's line with other chats. An untagged line there is
    the owner's alone; a `{any}` or `{chat <id>}` tag is the owner's own call on the dashboard, never an edit's. A
    changed line may keep the tag of the line it replaces, so editing a line already shared stays possible."""
    if not notes.ENTITY_NOTE.fullmatch(rel):
        return
    old_lines, new_lines = old.split("\n"), new.split("\n")
    for tag, i1, i2, j1, j2 in SequenceMatcher(None, old_lines, new_lines).get_opcodes():
        if tag not in ("insert", "replace"):
            continue
        before = Counter(source for line in old_lines[i1:i2] if (source := notes.parse_line(line).source) is not None)
        after = Counter(source for line in new_lines[j1:j2] if (source := notes.parse_line(line).source) is not None)
        if after - before:
            raise ValueError(f"{rel} is yours alone: an edit can't share its lines with other chats ({{any}} or a "
                             "chat tag). Leave the line untagged.")


# A reason that says text goes. "Dropped" is left out: it as often reports what an earlier card lost.
_REMOVAL = re.compile(
    r"\b(?:remov(?:e|es|ed|ing|al)|delet(?:e|es|ed|ing|ion)|drop(?:s|ping)?|trim(?:s|med|ming)?|cut(?:s|ting)?|"
    r"shorten(?:s|ed|ing)?|strip(?:s|ped|ping)?|forget(?:s|ting)?|no longer|take[sn]? out|taking out)\b"
    r"|删|去掉|移除|不再|忘", re.IGNORECASE)  # Chinese has no word boundaries
_ELLIPSIS = re.compile(r"(?:\u2026|\.\.\.)\Z")
_LIST_MARK = re.compile(r"\A[ \t]*[-*][ \t]+")


def _words_of(line: str) -> str:
    """A note line's own words: no bullet, tags or dash spelling, single spaces."""
    return " ".join(_LIST_MARK.sub("", scrub_dashes(notes.strip_tags(line))).split())


def _unclosed(text: str) -> int:
    return max(text.count("(") - text.count(")"), 0) + max(text.count("[") - text.count("]"), 0)


def _cut(old: str, new: str) -> tuple[str, bool] | None:
    """Whether the line `new` is the line `old` with its end cut off, other changes before the cut allowed: what was
    lost, and whether the cut is plainly broken (inside a word, at a "…", or leaving a bracket open). None when the
    two lines end alike, end differently in new words, or `new` isn't a version of `old` at all."""
    if new.startswith("\u2026") and not old.startswith("\u2026") and (piece := new.strip("\u2026 ")) in old and piece != old:
        return old.replace(piece, "", 1).strip(), True  # a window from the middle of the line, cut mark and all
    marked = bool(_ELLIPSIS.search(new)) and not _ELLIPSIS.search(old)
    if marked:
        new = _ELLIPSIS.sub("", new).rstrip()
    old_words, new_words = old.split(), new.split()
    if not old_words or not new_words:
        return None
    matcher = SequenceMatcher(None, old_words, new_words, autojunk=False)
    opcodes = matcher.get_opcodes()
    shared = sum(size for _, _, size in matcher.get_matching_blocks())
    tag, i1, i2, j1, j2 = opcodes[-1]
    inside = False
    if tag == "delete":
        lost = " ".join(old_words[i1:])
    elif tag == "replace" and j2 - j1 <= i2 - i1:
        at, last = i1 + (j2 - j1) - 1, new_words[j2 - 1]
        word = old_words[at]
        if len(last) >= len(word) or not word.startswith(last):
            return None
        rest, after = word[len(last):], old_words[at + 1:]
        if not after and len(rest) <= 2:
            return None  # the last word, a letter or two shorter: a correction ("cats" to "cat")
        inside = bool(after) and rest[0].isalnum() and last[-1].isalnum()
        lost = " ".join([rest, *after])
        shared += 1
    else:
        return None
    if shared * 2 < len(new_words) or not any(char.isalnum() for char in lost):
        return None  # mostly other words: a rewrite, not this line cut short
    return lost, marked or inside or _unclosed(new) > _unclosed(old)


def _shared_words(first: str, second: str) -> int:
    matcher = SequenceMatcher(None, first.split(), second.split(), autojunk=False)
    return sum(size for _, _, size in matcher.get_matching_blocks())


def check_no_cut_lines(current: str, new: str, reason: str) -> None:
    """Refuse an edit of Dom's that cuts the end off a line it rewrites: a line retyped from a shortened copy. A cut
    that is plainly broken is always refused; any other only when the reason doesn't say text is being removed. Text
    that moved to another line isn't lost. The message quotes no note text, since refusals are logged."""
    old_lines, new_lines = current.splitlines(), new.splitlines()
    old_whole = " ".join(map(_words_of, old_lines))
    new_whole = " ".join(map(_words_of, new_lines))
    for tag, i1, i2, j1, j2 in SequenceMatcher(None, old_lines, new_lines, autojunk=False).get_opcodes():
        if tag != "replace":
            continue
        replacements = [_words_of(line) for line in new_lines[j1:j2]]
        for old in map(_words_of, old_lines[i1:i2]):
            if old in replacements or not replacements:
                continue
            closest = max(replacements, key=lambda line: _shared_words(old, line))
            if (found := _cut(old, closest)) is None:
                continue
            lost, broken = found
            if new_whole.count(lost) >= old_whole.count(lost):
                continue
            if broken or not _REMOVAL.search(reason):
                why = "leaves a line cut off mid-way" if broken else "drops the end of a line without saying so"
                raise ValueError(
                    f"That edit {why} ({len(lost)} characters lost). Don't retype the line: use replace with "
                    "`old` = only the exact words that change and `text` = the new words. `search` gives whole "
                    "note lines. If the end really should go, say so in the reason (\"Remove ...\")."
                )


MAX_DIFF_CHARS = 6000  # a full rewrite of a bounded note fits; a huge journal rewrite does not


def memory_diff(rel: str, old: str, new: str) -> list[str]:
    """Unified diff lines for a proposed note edit."""
    return list(unified_diff(old.splitlines(), new.splitlines(), fromfile=f"a/{rel}", tofile=f"b/{rel}", lineterm=""))


def prepare_proposal(config: Config, home: Home, body: dict) -> tuple[str, dict]:
    """Validate a `memory_edit` proposal and build its normalized title and body."""
    rel = resolve_note_path(body.get("file"))
    reason = clean_reason(body.get("reason"))
    existing = _read_note(home, rel)
    current = existing or ""
    version = content_version(current)
    if body.get("expected_version", version) != version:
        raise ValueError(f"{rel} changed before the edit could be filed.")
    if "op" in body:
        new = apply_edit_op(rel, current, body.get("op"), body.get("text", ""), body.get("old"), body.get("in_line"))
    elif isinstance(body.get("new"), str):
        new = _normalize_newlines(body["new"])
        if new == current:
            raise ValueError("That edit makes no change.")
    else:
        raise ValueError("A memory edit needs `op` (add, replace, remove, set) or `new` text.")
    check_size_bounds(rel, current, new)
    if rel == "memory/MEMORY.md" and notes.chat_tagged(new):  # read in every chat: no approval card for a line it would refuse
        raise ValueError("MEMORY.md is read in every chat, so its lines can't be tagged to one chat.")
    check_owner_only(rel, current, new)
    check_no_private_to_public(config, home, rel, current, new)
    diff = "\n".join(memory_diff(rel, current, new))
    if not diff:
        raise ValueError("That edit makes no visible change.")
    if len(diff) > MAX_DIFF_CHARS:
        raise ValueError("That edit is too big to review on one card; propose a smaller change.")
    if "op" in body:  # Dom's own edit, written by hand; the memory doctor's are built by code from whole lines
        check_no_cut_lines(current, new, reason)
    title = f"{rel}: {reason}"
    normalized = {
        "file": rel,
        "reason": reason,
        "old": current,
        "new": new,
        "version": version,
        "existed": existing is not None,  # a note deleted since is not brought back by a stale edit
        "diff": diff,
    }
    return title, normalized


def _hunks(base: list[str], other: list[str]) -> list[tuple[int, int, list[str]]]:
    """The changes from `base` to `other` as (start, end, replacement) over base line indexes. A replacement of n lines
    by n lines is n one-line edits, so a neighbour's change to the next line never hides that this line is done."""
    matcher = SequenceMatcher(None, base, other, autojunk=False)
    hunks: list[tuple[int, int, list[str]]] = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        if tag == "replace" and i2 - i1 == j2 - j1:
            hunks += [(i1 + k, i1 + k + 1, other[j1 + k:j1 + k + 1]) for k in range(i2 - i1)]
        else:
            hunks.append((i1, i2, other[j1:j2]))
    return hunks


def _contains(lines: list[str], part: list[str]) -> bool:
    return any(lines[i:i + len(part)] == part for i in range(len(lines) - len(part) + 1))


def _overlap(first: list[str], second: list[str]) -> bool:
    """Whether the end of one run of lines is the start of the other (`[X, Y]` and `[Y, Z]`)."""
    return any(first[-k:] == second[:k] or second[-k:] == first[:k] for k in range(1, min(len(first), len(second)) + 1))


def rebase_edit(base: str, proposed: str, current: str) -> str | None:
    """Replay the change `base` -> `proposed` onto `current`, which also changed from `base` since.

    Edits are compared by what they say, not where the diff put their boundaries. Hunks that touch different base lines
    merge. A hunk whose lines the file already holds is applied once. Two insertions at one place keep both, the file's
    first, unless one reads as a part of the other or they share lines where they join (`[X, Y]` and `[Y, Z]`):
    whether that is the same edit or a repeat cannot be told, so the proposal is refused. Returns None when both sides changed the same lines differently."""
    base_lines, proposed_lines, current_lines = base.splitlines(), proposed.splitlines(), current.splitlines()
    ours = _hunks(base_lines, current_lines)
    theirs = []
    for start, end, lines in _hunks(base_lines, proposed_lines):
        if any(o[:2] == (start, end) and o[2] == lines for o in ours):
            continue  # already in the file
        if start == end:
            here = [o[2] for o in ours if o[0] == o[1] == start]
            if any(_contains(held, lines) or _contains(lines, held) or _overlap(held, lines) for held in here):
                return None  # ambiguous: the same insertion, a repeat of part of one, or two that share lines at their join
        if any(start < o_end and o_start < end for o_start, o_end, _ in ours):
            return None
        theirs.append((start, end, lines))
    merged: list[str] = []
    position = 0
    for start, end, lines in sorted([*ours, *theirs], key=lambda hunk: hunk[:2]):  # stable: the file's hunk first on a tie
        merged += base_lines[position:start] + lines
        position = end
    merged += base_lines[position:]
    changed = current != base
    trailing_newline = current.endswith("\n") if changed else proposed.endswith("\n")
    return "\n".join(merged) + ("\n" if trailing_newline and merged else "")


def _touched(old: str, new: str) -> tuple[set[str], set[str]]:
    """The lines an edit rewrites or removes, and the lines it writes; blank lines, rules and headings don't count."""
    before, after = old.splitlines(), new.splitlines()
    removed: set[str] = set()
    added: set[str] = set()
    for start, end, lines in _hunks(before, after):
        removed.update(before[start:end])
        added.update(lines)

    def counted(lines: set[str]) -> set[str]:
        return {line.strip() for line in lines
                if any(char.isalnum() for char in line) and not line.lstrip().startswith("#")}

    return counted(removed), counted(added)


def same_lines(first: dict, second: dict) -> bool:
    """Whether two memory edit bodies change the same line of the same note (or both write the same new line); for
    edits to layered memory's facts, the same fact (or both add the same words to one page)."""
    from dom.memory.edits import is_fact_edit

    if is_fact_edit(first) or is_fact_edit(second):
        if not (is_fact_edit(first) and is_fact_edit(second)):
            return False
        if first["fact"] is not None:
            return first["fact"] == second["fact"]
        return second["fact"] is None and (first["page"], first["new"]) == (second["page"], second["new"])
    if first.get("file") != second.get("file"):
        return False
    values = [body.get(key) for body in (first, second) for key in ("old", "new")]
    if not all(isinstance(value, str) for value in values):
        return False
    (removed, added), (other_removed, other_added) = _touched(*values[:2]), _touched(*values[2:])
    return bool(removed & other_removed or added & other_added)


def overtaken(home: Home, body: dict) -> str | None:
    """Why a waiting edit can no longer be approved: "done" when the note already holds every change, "superseded"
    when the note changed in the very lines it touches or was deleted. None while it can still be approved, and when
    that can't be told now (the note unreadable)."""
    old, new, version = body.get("old"), body.get("new"), body.get("version")
    if not isinstance(old, str) or not isinstance(new, str) or not isinstance(version, str):
        return None
    try:
        existing = _read_note(home, resolve_note_path(body.get("file")))
    except (OSError, ValueError):
        return None
    if existing is None and body.get("existed", bool(old)):
        return "superseded"
    current = existing or ""
    if content_version(current) == version:
        return None
    rebased = rebase_edit(old, new, current)
    if rebased is None:
        return "superseded"
    return "done" if rebased == current else None


def apply_proposal(config: Config, home: Home, body: dict) -> None:
    """Apply an approved `memory_edit` proposal after re-checking path, version, privacy and bounds."""
    if not config.memory_self_edit:
        raise ValueError("memory self-edit is turned off")
    rel = resolve_note_path(body.get("file"))
    old = body.get("old")
    new = body.get("new")
    version = body.get("version")
    if not isinstance(old, str) or not isinstance(new, str) or not isinstance(version, str):
        raise ValueError("Malformed memory edit proposal.")
    existing = _read_note(home, rel)
    # A proposal filed before `existed` was saved proves the note was there by a non-empty base.
    if existing is None and body.get("existed", bool(old)):
        raise ValueError(f"{rel} was deleted since this proposal was created.")
    current = existing or ""
    current_version = content_version(current)
    if current_version != version:
        new = rebase_edit(old, new, current)
        if new is None:
            raise ValueError(f"{rel} changed since this proposal was created.")
        if new == current:
            return  # every hunk is already in the file
    check_size_bounds(rel, current, new)
    check_no_private_to_public(config, home, rel, current, new)
    scoped = home.scoped(allow_private=rel.startswith("private/"))
    try:
        result = scoped.save_memory(rel, new, current_version, pin=False, archive_replaced=True)
    except PrivateAccessError:
        raise ValueError(f"{rel} is a link; notes must be regular files") from None
    if not result.ok:
        if result.error and "changed since" in result.error:  # written to between the read and the save
            raise NoteUnreadable(f"{rel} changed just now; approve it again.")
        raise ValueError(f"{rel}: {result.error}")


def format_summary(heading: str, body: dict) -> str:
    """Format a `memory_edit` proposal for Telegram cards and /proposals: its diff, with a small edit to a line shown as
    one line with the changed words marked (dom/word_diff.py)."""
    diff = body.get("diff") or "\n".join(memory_diff(body["file"], body["old"], body["new"]))
    return f"{heading}\n\n" + "\n".join(map(marked, inline_rows(diff.split("\n")))) if diff else heading


CARD_LINE = 300  # characters of a line the card's summary quotes
_BULLET_MARK = re.compile(r"^\s*[-*]\s+")


def _clip(text: str) -> str:
    return text if len(text) <= CARD_LINE else text[:CARD_LINE - 1].rstrip() + "…"


def _card_summary(removed: list[str], added: list[str]) -> str:
    """One plain line for what a card changes: the line (or the words) going, coming or changing, or a count."""
    removed, added = [_BULLET_MARK.sub("", line) for line in removed], [_BULLET_MARK.sub("", line) for line in added]
    if not removed or not added:
        lines, verb = (removed, "Removing") if removed else (added, "Adding")
        return f"{verb}: {_clip(lines[0])}" if len(lines) == 1 else f"{verb} {len(lines)} lines"
    if len(removed) > 1 or len(added) > 1:
        return f"Removing {len(removed)} line{'s' * (len(removed) > 1)}, adding {len(added)}"
    old, new = removed[0], added[0]
    if old == new:
        return f"Changing the tags on: {_clip(old)}"
    if (runs := word_runs(old, new)) and len(dropped := [t for op, t in runs if op == "-"]) == 1 == len(
        written := [t for op, t in runs if op == "+"]
    ):
        return f"Changing: {_clip(dropped[0])} → {_clip(written[0])}"
    if runs and (text := marked_within(runs, CARD_LINE)):
        return f"Changing: {text}"
    return f"Changing: {_clip(old)} → {_clip(new)}"


def card_text(heading: str, body: dict) -> tuple[str, int]:
    """A `memory_edit` card for Telegram and where its diff block starts: the heading and a plain summary of the
    change, then the change as diff lines (the line going "-", the line coming "+", one unchanged line around each, no
    `{entities}` tags) for a `diff` code block, which Telegram clients colour."""
    rows: list[str] = []
    removed: list[str] = []
    added: list[str] = []
    for line in list(unified_diff(body["old"].splitlines(), body["new"].splitlines(), n=1, lineterm=""))[2:]:
        if line.startswith("@@"):
            if rows:
                rows.append("@@")
            continue
        line = notes.strip_entities(line)
        rows.append(line)
        (removed if line[0] == "-" else added if line[0] == "+" else []).append(line[1:])
    summary = _card_summary(removed, added)
    head = f"{heading}\n\n{summary}\n"
    return head + "\n".join(rows), len(head)


NO_CARD = (
    "no card for this. The memory pass applies what he just told you himself after this chat, or asks him once on its "
    "own card if it is unsure, so there is nothing for him to tap. Don't mention a card, and don't say it is saved: "
    "answer him naturally."
)


_WORD = re.compile(r"[^\W_]+(?:['\u2019][^\W_]+)*")


def _substitutes_said_words(before: str, after: str, said: str) -> bool:
    """Whether `after` is `before` with only some runs of words swapped for words from `said`: every other word stays,
    in the same order, and every swapped-in word is one he said. Words moved, dropped or added beside his ("Cedar
    invoices Maple" turned round as the day moves to Thursday, a "not" put in) make it something more."""
    old, new = _WORD.findall(before.casefold()), _WORD.findall(after.casefold())
    said_words, said_topics = set(_WORD.findall(said.casefold())), notes.topic_words(said)

    def from_him(word: str) -> bool:
        return word in said_words or bool(topics := notes.topic_words(word)) and topics <= said_topics

    spans = [op for op in SequenceMatcher(None, old, new, autojunk=False).get_opcodes() if op[0] != "equal"]
    return bool(spans) and all(
        tag == "replace" and all(from_him(word) for word in new[j1:j2]) for tag, _, _, j1, j2 in spans
    )


def stated_by_owner(body: dict, texts: tuple[str, ...], op: object = None) -> bool:
    """Whether this edit only puts into a line the new words the owner just stated himself ("I moved to Tampines"), so
    the memory pass handles that same change and a card from the turn would ask twice (G-2). Only a replace is
    refused (`op`: a fact's `correct`, a note's `replace`), and only when it is a plain substitution of words he said
    (`_substitutes_said_words`). A typo fix on a line that merely mentions Tampines adds other words, an edit that
    also reorders or drops words changes more than he said, a `set` or an addition or removal is his to decide, and
    with a doubt the edit goes through as a card: a card is safe, a silent refusal leaves a wrong line."""
    from dom.memory_pass import stated_changes

    if not (stated := stated_changes(texts)):
        return False
    if is_fact_edit(body):
        if body.get("op") != "correct":
            return False
        before, after = str(body.get("old", "")), str(body.get("new", ""))
    else:
        if op != "replace":
            return False
        lines = _changed_lines(body)
        before = " ".join(line[1:] for line in lines if line[0] == "-")
        after = " ".join(line[1:] for line in lines if line[0] == "+")
        if not before or not after:
            return False
    return _substitutes_said_words(before, after, " ".join(stated))


# One change, one approval item (R3-1): the owner correcting himself in his DM is the memory pass's to apply, once
# Jev says the correction is his own, or to ask about once as a Disputed card. A card from the turn too would ask
# twice, and stay waiting on the old words after the pass had applied the change.
async def _propose_memory_edit(args: dict, ctx: TurnCtx) -> str:
    app = ctx.app
    if app is None or not ctx.is_owner_dm():
        return "error: memory edits can only be proposed in the owner's DM"
    if not app.config.memory_self_edit:
        return "error: memory self-edit is turned off"
    payload = {key: args[key] for key in ("file", "op", "text", "old", "in_line", "fact", "reason") if key in args}
    replaced: list[dict] = []
    try:
        proposal_id = await app.proposals.create(
            "memory_edit", "", payload, CHAT_SOURCE, replaced=replaced, owner_texts=ctx.owner_texts or (),
        )
    except (OSError, ValueError) as error:
        return f"error: {error}"
    answer = {"id": await app.store.public_id("p", proposal_id), "status": "waiting for the owner's approval"}
    if replaced:
        answer["replaced"] = [
            {"id": row["public_id"], "changes": _changed_lines(json.loads(row["body_json"]))} for row in replaced
        ]
        answer["note"] = (
            "Each replaced card waited on the same lines and is now closed. If it held a change that still applies "
            "and this card lacks, propose one edit that holds both."
        )
    return json.dumps(answer, ensure_ascii=False)


def _changed_lines(body: dict) -> list[str]:
    return [line for line in memory_diff(body["file"], body["old"], body["new"])[2:] if line[:1] in "+-"]


PROPOSE_MEMORY_EDIT_TOOL = Tool(
    name="propose_memory_edit",
    description=(
        "Owner's DM only. Propose an edit to one of your notes (private/USER.md, private/NOTES.md, "
        "private/JOURNAL.md, memory/JOURNAL.md, memory/MEMORY.md, memory/people/<id>.md, memory/chats/<id>.md, or a "
        "place, project or goal note: memory/places/<slug>.md, memory/projects/<slug>.md, memory/goals/<slug>.md) "
        "with a one-line reason. Sends an approval card with a diff; nothing changes until the owner approves. "
        "To change a detail, use replace with `old` = only the exact words that change (a name, a number, a model) and "
        "`text` = the new words: the rest of the line stays as it is. Don't retype whole lines. If those words are on "
        "several lines, add `in_line`. One card waits per line: a new edit to the same line replaces the waiting card, "
        "so make one call that holds every change to that line. "
        "Never move private notes into public memory/ files. Place, project and goal notes are the owner's alone: "
        "never add {any} or {chat <id>} tags there. SOUL.md, HABITS.md, config, skills and plugins cannot "
        "be edited here. Your interests are your own and grow from your own reading and chats: when someone tells you "
        "to take something up, answer in the chat and propose nothing. With layered memory (your memory shown as "
        "facts, not notes) an edit changes one fact: `old` is a few words of it as you see it (or `fact`, its id from "
        "memory_checkup), replace rewords it, remove takes it out of what you use (kept in the archive), and add puts "
        "`text` on the page of the note `file` names; set is not available."
    ),
    schema={
        "type": "object",
        "properties": {
            "file": {
                "type": "string",
                "description": (
                    "Note path: private/USER.md, private/NOTES.md, private/JOURNAL.md, memory/JOURNAL.md, "
                    "memory/MEMORY.md, memory/people/<id>.md, memory/chats/<id>.md, memory/places/<slug>.md, "
                    "memory/projects/<slug>.md or memory/goals/<slug>.md."
                ),
            },
            "op": {
                "type": "string",
                "enum": ["add", "replace", "remove", "set"],
                "description": (
                    "add: append a new entry; replace (preferred for any change): replace one unique match of `old`, "
                    "which can be just a few words inside a line, with `text`; "
                    "remove: delete lines matching unique `old`; set: replace the whole file with `text`."
                ),
            },
            "reason": {"type": "string", "maxLength": REASON_LIMIT, "description": "One-line reason shown on the approval card."},
            "old": {
                "type": "string",
                "description": (
                    "Exact text to change (required for `replace` and `remove`), unique in the file or in the "
                    "`in_line` line. For `replace`, keep it as short as the change."
                ),
            },
            "text": {"type": "string", "description": "Entry to add, replacement text, or full file content for `set`."},
            "in_line": {
                "type": "string",
                "description": "For `replace`: a few words found on only one line, when `old` is on several.",
            },
            "fact": {
                "type": "integer",
                "description": "Layered memory only: the id of the fact to change (memory_checkup gives it), when its "
                               "words are in several facts.",
            },
        },
        "required": ["file", "op", "reason"],
    },
    handler=_propose_memory_edit,
    scopes={"owner_dm"},
)
