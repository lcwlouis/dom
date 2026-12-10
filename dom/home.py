"""The instance home (DOM_HOME): layout, bounded memory files, the private/ boundary."""

from __future__ import annotations

import json
import logging
import re
import shutil
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from hashlib import sha256
from tempfile import NamedTemporaryFile
from threading import Lock
from importlib import resources
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from fnmatch import fnmatchcase
from glob import escape as glob_escape
from pathlib import Path, PurePosixPath
from typing import Any, Literal

from dom import notes

log = logging.getLogger(__name__)

# Character limits, keyed by path pattern relative to the home.
LIMITS: dict[str, int] = {
    "memory/MEMORY.md": 2200,
    "memory/WORLD.md": 2400,
    "memory/HABITS.md": 1000,
    "memory/LOCAL.md": 8000,
    "memory/people/*.md": 1000,
    "memory/chats/*.md": 1000,
    "memory/places/*.md": 1400,
    "memory/projects/*.md": 1400,
    "memory/goals/*.md": 1400,
    "private/USER.md": 1375,
    "private/NOTES.md": 2200,
}
# Place, project and goal notes have room: their limit is soft. When a write needs room, the oldest lines move to the
# note's archive (its former file) instead of the write being refused (`make_room`). Entity notes are not loaded whole
# into prompts (Dom reaches them through the knowledge index), so the limit governs how much a note holds at once.
ROOM_NOTES = ("memory/places/*.md", "memory/projects/*.md", "memory/goals/*.md")
# Who may make room. Only the owner's own writes move lines to an archive: the import organizer, a memory edit or
# fact the owner approved, and his dashboard save (`owner_side=True`). A group's or a friend's memory pass never
# moves the owner's lines out of a note: its write is refused for size as before, and its
# new line waits until an owner-side write or a tidy-up makes room. There is no setting for this.
ROOM_GROWTH = 2  # a note whose every movable line is recent may grow to this many times its limit
RECENT = timedelta(days=30)  # a line first seen this recently is recent (the memory doctor's record, `LineDates`)
WORLD = "memory/WORLD.md"  # Dom's life sheet: owned by Dom, hand edits by the owner are pinned (docs/reference/memory-files.md)
LOCAL = "memory/LOCAL.md"  # the owner's everyday-local-knowledge pack (docs/reference/memory-files.md): read in every chat, edited on the dashboard
MAX_SOUL = 6000  # characters in SOUL.md after an approved edit
MAX_SOUL_EDIT = 2000  # characters in the old or the new text of one soul edit
# Writable through memory_write but not size-bounded (never loaded into chat prompts).
UNBOUNDED = {"memory/JOURNAL.md", "private/JOURNAL.md"}
JOURNAL_LIVE = 30  # entries kept in JOURNAL.md; older ones move to the monthly archive
ARCHIVE_DIRS = {False: "memory/journal", True: "private/journal"}
_ARCHIVE_FILE = re.compile(r"^(?:memory|private)/journal/(?:\d{4}-\d{2}|\d{4}|RECENT)\.md$")
# Note files whose lines carry source tags (a source chat, or `any`).
_TAGGED = ("memory/people/*.md", "memory/chats/*.md", "memory/places/*.md", "memory/projects/*.md", "memory/goals/*.md")
# Note files the owner's hand edits pin.
_NOTE_FILES = (
    "memory/MEMORY.md", "memory/WORLD.md", "memory/people/*.md", "memory/chats/*.md", "memory/places/*.md",
    "memory/projects/*.md", "memory/goals/*.md", "private/USER.md", "private/NOTES.md",
)
_MEMORY_WRITE_LOCK = Lock()
_JOURNAL_HEADING = re.compile(r"^## \d{4}-\d{2}-\d{2}[ \t\r]*$", re.MULTILINE)
# Every bullet mark a model may start a line with: dashes, stars and the dot kinds.
_BULLET_PREFIX = re.compile(r"^(?:[-*+]\s+|[•·◦▪‣●]\s*)+")
# A numbered list's mark ("1." or "1)"). A lone one may be the fact's own words ("10. Dez", "1. FC Köln"), so only an
# add whose lines are numbered 1, 2, 3 … loses it.
_NUMBERED = re.compile(r"^(\d{1,3})[.)]\s+")



class PrivateAccessError(PermissionError):
    """Raised when private/ is touched through a Home that was not opened for it."""


@dataclass(frozen=True)
class WriteResult:
    ok: bool
    content: str
    error: str | None = None
    over_limit: bool = False
    moved: tuple[str, ...] = ()  # lines the write moved to the note's archive to make room, as the note held them
    added: tuple[str, ...] = ()
    removed: tuple[str, ...] = ()
    kept: tuple[str, ...] = ()  # lines a remove was refused for by its `removable` check


class LineDates:
    """The day each note line was first seen, by `notes.seen_key`: the memory doctor keeps this record (its `seen`
    state) and shares it here after each run and at start-up. Every Home scoped from the app's reads the same record,
    so the write path tells old lines from recent ones without a database call under the memory lock. Lines the
    memory pass adds are marked with their day too (`mark`), so they read as recent even while the doctor is off.
    Making room (`make_room`) treats a line with no day as new; the tidy-up guard (`Home.recently_saved`) as old."""

    def __init__(self) -> None:
        self._days: dict[str, str] = {}
        self._written: dict[str, str] = {}  # lines this process added, kept across the doctor's `replace`

    def mark(self, rel: str, raw: str, day: date) -> None:
        self._written[notes.seen_key(rel, notes.fact_text(raw))] = day.isoformat()

    def replace(self, days: Mapping[str, str]) -> None:
        self._days = {key: day for key, day in days.items() if isinstance(key, str) and isinstance(day, str)}

    def first_seen(self, rel: str, raw: str) -> date | None:
        key = notes.seen_key(rel, notes.fact_text(raw))
        day = self._written.get(key) or self._days.get(key)
        try:
            return date.fromisoformat(day) if day else None
        except ValueError:
            return None


def limit_for(rel: str) -> int | None:
    if notes.is_former(rel):
        return None  # a former file is the record of what changed: written by code, never by a model's edit
    for pattern, limit in LIMITS.items():
        if fnmatchcase(rel, pattern):
            return limit
    return None


def content_version(content: str) -> str:
    return sha256(content.encode("utf-8")).hexdigest()


def has_room(rel: str) -> bool:
    """A note whose oldest lines move to its archive when it needs room: a place, project or goal note."""
    return not notes.is_former(rel) and any(fnmatchcase(rel, pattern) for pattern in ROOM_NOTES)


def make_room(
    rel: str, current: str, new: str, limit: int, today: date, first_seen: Callable[[str, str], date | None],
) -> tuple[str, list[str]] | None:
    """`new` with lines moved out so it fits, and the lines moved, in note order; None when it can't fit.

    Only a line the note already held may move (never one this write adds or changes, never a core memory, never a
    heading), oldest first by its first-seen day (`first_seen`; no day means new since the doctor looked, so recent),
    then by its place in the note (lines are appended, so earlier is older). Lines that are not recent move until the
    note is within `limit`. When every line still movable is recent, the note may stay past `limit` up to
    ROOM_GROWTH times it; past that the oldest recent lines move too. None when even moving every movable line leaves
    the note past ROOM_GROWTH times `limit`."""
    lines = new.split("\n")
    held = Counter(current.split("\n"))
    movable = []
    for index, raw in enumerate(lines):
        if held[raw] <= 0:
            continue  # added or changed by this write
        held[raw] -= 1
        if notes.is_bullet(raw) and not notes.blank_body(raw) and notes.parse_line(raw).core is None:
            movable.append(index)
    days = {index: first_seen(rel, lines[index]) or today for index in movable}
    order = sorted(movable, key=lambda index: (days[index], index))
    moved: set[int] = set()

    def size() -> int:
        return notes.visible_len("\n".join(line for index, line in enumerate(lines) if index not in moved))

    used = size()
    for index in order:
        if used <= limit or today - days[index] < RECENT:
            break  # in order of age: every line left is recent
        moved.add(index)
        used = size()
    for index in order:
        if used <= limit * ROOM_GROWTH:
            break
        if index not in moved:
            moved.add(index)
            used = size()
    if used > limit * ROOM_GROWTH:
        return None
    kept = "\n".join(line for index, line in enumerate(lines) if index not in moved)
    return kept, [lines[index] for index in sorted(moved)]


def _bullet(line: str) -> str:
    """A line as one note bullet: its indent, then `- `, whatever bullet shape (or none) the text came with."""
    body = line.lstrip()
    return f"{line[:len(line) - len(body)]}- {_BULLET_PREFIX.sub('', body)}"


def _unique_lines(lines: list[str], fresh: Iterable[int], taken: Iterable[str]) -> list[str]:
    """`lines` without each fresh bullet (by index) that repeats a line in `taken`, a line of `lines` that isn't fresh,
    or an earlier fresh one."""
    fresh = set(fresh)
    seen = {line.rstrip() for line in taken} | {line.rstrip() for i, line in enumerate(lines) if i not in fresh}
    out = []
    for index, line in enumerate(lines):
        if index in fresh and notes.is_bullet(line):
            if line.rstrip() in seen:
                continue
            seen.add(line.rstrip())
        out.append(line)
    return out


@dataclass
class _Staged:
    """One note's change held by a staged Home (`Home.staged`) until it commits."""
    before: str  # the note as it was on disk when the stage first wrote to it
    text: str
    former: list[tuple[str, str]]
    today: date


class LayeredFacts:
    """Where Dom's memory lives once layered memory is ready: `facts` (`dom.memory.known.Facts`) is set then
    (`dom.memory.service.start`), and the guards that compare outgoing text with what he privately knows read the facts
    instead of the frozen private notes. None while the notes are his memory. Shared by every scoped copy of a Home."""

    def __init__(self) -> None:
        self.facts: Any = None


class Home:
    def __init__(self, root: Path, allow_private: bool = False, dates: LineDates | None = None,
                 layered: LayeredFacts | None = None):
        self.root = Path(root)
        self.allow_private = allow_private
        self.dates = dates if dates is not None else LineDates()
        self.layered = layered if layered is not None else LayeredFacts()
        self._stage: dict[str, _Staged] | None = None
        self._stage_marks: list[tuple[str, str, date]] = []

    def staged(self) -> Home:
        """A Home whose note writes are held, not written: each write sees the ones before it, and `commit_staged`
        writes them all or none. The memory pass's tidy-up uses it, so a refused part of a merge can't let the
        removals that went with it through."""
        home = Home(self.root, self.allow_private, self.dates, self.layered)
        home._stage = {}
        return home

    def commit_staged(self) -> bool:
        """Write every held change. False, with nothing written, when a note changed on disk since the stage read it."""
        assert self._stage is not None, "not a staged Home"
        with _MEMORY_WRITE_LOCK:
            if any(self._current(rel, staged=False) != change.before for rel, change in self._stage.items()):
                return False
            for rel, change in self._stage.items():
                # Only the note's own lines that left it are archived: a line an earlier write of the stage added and a
                # later one replaced never reached the note (and the crash record would refuse it).
                # Each such line as many times as it left: held before, less what the final text still holds.
                gone = (Counter(line.rstrip() for line in change.before.split("\n"))
                        - Counter(line.rstrip() for line in change.text.split("\n")))
                former = []
                for line, why in change.former:
                    if gone[line.rstrip()]:
                        gone[line.rstrip()] -= 1
                        former.append((line, why))
                self._write_note(rel, change.before, change.text, former, change.today)
            for rel, line, day in self._stage_marks:
                self.dates.mark(rel, line, day)
        self._stage, self._stage_marks = {}, []
        return True

    def scoped(self, allow_private: bool) -> Home:
        return Home(self.root, allow_private, self.dates, self.layered)

    def _resolve(self, rel: str) -> Path:
        pure = PurePosixPath(rel)
        if not rel or pure.is_absolute() or ".." in pure.parts or "\\" in rel:
            raise ValueError(f"invalid path: {rel!r}")
        # Judge the real location: a symlink must not smuggle private/ content (or anything
        # outside the home) through a public-looking name.
        root = self.root.resolve()
        real = root.joinpath(*pure.parts).resolve()
        try:
            inside = real.relative_to(root)
        except ValueError:
            raise ValueError(f"{rel} points outside the home") from None
        if (pure.parts[0] == "private" or inside.parts[:1] == ("private",)) and not self.allow_private:
            raise PrivateAccessError(f"{rel} is not available in this scope")
        return real

    def read(self, rel: str) -> str:
        path = self._resolve(rel)
        if self._stage and rel in self._stage:
            return self._stage[rel].text
        return path.read_text() if path.is_file() else ""

    def recently_saved(self, rel: str, raw: str, now: datetime) -> bool:
        """Whether a line was saved in the last day: by the doctor's record or the memory pass's own adds. A line with
        no recorded day is old for the write path (the file's mtime is no guide: one unrelated add made every line in
        it look new)."""
        seen = self.dates.first_seen(rel, raw)
        if seen is None:
            return False
        return seen >= (now - timedelta(days=1)).date()

    def memory_write(
        self,
        rel: str,
        op: Literal["add", "replace", "remove"],
        text: str,
        old: str | None = None,
        *,
        source: str | None = None,
        entities: tuple[str, ...] = (),
        today: date | None = None,
        owner_side: bool = False,
        hold_dated_plans: Callable[[str], bool] | None = None,
        protect_recent: datetime | None = None,
        removable: Callable[[str, list[str]], bool] | None = None,
    ) -> WriteResult:
        """`source` marks a write that came from the memory pass: the chat the facts came from. Such a write cannot
        pin a line (core marks in its text are dropped) and its lines get that chat's source tag unless it says `{any}`.
        `owner_side` marks the owner's own write, the only kind that may move lines to an archive (see ROOM_GROWTH).
        `hold_dated_plans` refuses a replace or remove that touches a dated plan (notes.dated_plan) it holds: the memory pass
        asks the owner about it instead (dom.memory_doctor.queue_dated_plan). `removable` refuses a remove unless every
        line it gives up passes, given the lines of the note that stay."""
        # Proposal decisions run in the store worker. Serialize their edits with memory passes.
        with _MEMORY_WRITE_LOCK:
            day = today or date.today()
            result = self._memory_write(
                rel, op, text, old, source, entities, day, owner_side, hold_dated_plans, protect_recent, removable,
            )
            if result.ok:
                for line in result.added:
                    if self._stage is not None:
                        self._stage_marks.append((rel, line, day))
                    else:
                        self.dates.mark(rel, line, day)
            return result

    @contextmanager
    def writes_held(self) -> Iterator[None]:
        """Hold every note write (the memory lock) while the block runs, so what it reads of the notes stays true until
        it ends: the import organizer's check that a known fact's line is still there, through the transaction that
        takes the fact off its queue. Short and synchronous only: never across an await, a network or a model call."""
        with _MEMORY_WRITE_LOCK:
            yield

    def _memory_write(
        self,
        rel: str,
        op: Literal["add", "replace", "remove"],
        text: str,
        old: str | None,
        source: str | None,
        entities: tuple[str, ...],
        today: date,
        owner_side: bool,
        hold_dated_plans: Callable[[str], bool] | None = None,
        protect_recent: datetime | None = None,
        removable: Callable[[str, list[str]], bool] | None = None,
    ) -> WriteResult:
        try:
            path = self._resolve(rel)
        except ValueError as exc:  # traversal; PrivateAccessError still propagates
            return WriteResult(False, "", str(exc))
        limit = limit_for(rel)
        if limit is None and rel not in UNBOUNDED:
            return WriteResult(False, "", f"{rel} is not a writable memory file")
        if path != self.root.resolve().joinpath(*PurePosixPath(rel).parts):
            return WriteResult(False, "", f"{rel} is a link; memory files must be regular files")
        current = self._current(rel)
        former: list[tuple[str, str]] = []

        if op == "add":
            parts = [part.strip() for part in text.splitlines()]
            listed = [_NUMBERED.match(_BULLET_PREFIX.sub("", part)) for part in parts if part]
            if len(listed) > 1 and [int(m.group(1)) if m else 0 for m in listed] == list(range(1, len(listed) + 1)):
                parts = [_NUMBERED.sub("", _BULLET_PREFIX.sub("", part)) for part in parts]
            line = self._shaped(rel, "\n".join(_bullet(part) for part in parts), source, entities)
            if not text.strip() or any(notes.blank_body(part) for part in line.splitlines()):
                return WriteResult(False, current, "add needs `text`")
            fresh = line.split("\n")
            fresh = _unique_lines(fresh, range(len(fresh)), current.split("\n"))  # an exact repeat is already there
            if not fresh:
                return WriteResult(True, current)
            line = "\n".join(fresh)
            new = f"{current.rstrip(chr(10))}\n{line}" if current.strip() else line
        elif op in ("replace", "remove"):
            if not old or not old.strip():
                return WriteResult(False, current, f"{op} needs `old`")
            count = current.count(old)
            if count != 1:
                return WriteResult(False, current, f"`old` must match exactly once, found {count}")
            start = current.index(old)
            end = start + len(old.rstrip("\n"))  # a trailing line break in `old` belongs to no line's text
            lines = current.split("\n")
            first, last = current.count("\n", 0, start), current.count("\n", 0, end)
            touched = lines[first:last + 1]
            if any(notes.parse_line(line).core is not None for line in touched):
                return WriteResult(False, current, "that line is a core memory (pinned); leave it as it is")
            if source is not None and any(_foreign(line, source, rel) for line in touched):
                return WriteResult(False, current, "that line belongs to another chat's notes")
            if hold_dated_plans and any(notes.dated_plan(line) and hold_dated_plans(line) for line in touched):
                return WriteResult(False, current, "the owner needs to settle a dated plan before it can change")
            if protect_recent is not None and any(self.recently_saved(rel, line, protect_recent) for line in touched):
                return WriteResult(False, current, "a recent note is protected from automatic tidy-up")
            if op == "replace":
                line_start = current.rfind("\n", 0, start) + 1
                line_end = current.find("\n", end)
                before, after = current[line_start:start], current[end:len(current) if line_end == -1 else line_end]
                if source is not None:  # the new line's tag comes from `text` alone, never from what the old line carried
                    before, after = notes.strip_meta(before), notes.strip_meta(after)
                # A bullet stays a bullet, whatever shape (or none) the replacement came in. Only a line the write
                # changes is reshaped: a line it keeps as it was (a whole-file rewrite keeps most) stays as written,
                # and a line loses its bullet-less shape only when every line it replaces was a bullet.
                bullets = any(line.strip() for line in touched) and all(
                    notes.is_bullet(line) for line in touched if line.strip() and not line.lstrip().startswith("#"))
                keep = Counter(line.rstrip() for line in touched)  # each line the write keeps, as often as it was there
                replaced, fresh = [], []
                for line in (before + text + after).split("\n"):
                    if keep[line.rstrip()]:
                        keep[line.rstrip()] -= 1
                    else:
                        fresh.append(len(replaced))
                        if line.strip() and not line.lstrip().startswith("#") and (
                                bullets or _BULLET_PREFIX.match(line.lstrip())):
                            line = _bullet(line)
                    replaced.append(self._shaped(rel, line, source, entities))
                if any(line.strip() and notes.blank_body(line) for line in replaced):
                    return WriteResult(False, current, "replace needs `text`")
                replaced = _unique_lines(replaced, fresh, lines[:first] + lines[last + 1:])
                lines[first:last + 1] = replaced
                former = [(line, "replaced") for line in _missing_lines("\n".join(touched), replaced)]
            else:
                del lines[first:last + 1]
                gone = tuple(line for line in touched if line.strip())
                if removable is not None and not all(removable(line, lines) for line in gone):
                    return WriteResult(False, current, "nothing the owner said touches that line and no other line "
                                       "repeats it, so it stays", kept=gone)
                former = [(line, "removed") for line in gone]
            new = "\n".join(lines)
        else:
            return WriteResult(False, current, f"unknown op {op!r}")

        return self._save_memory_text(rel, current, new, limit, former, today, owner_side=owner_side)

    @staticmethod
    def _shaped(rel: str, text: str, source: str | None, entities: tuple[str, ...] = ()) -> str:
        """Text the memory pass wrote, as the file keeps it: no core marks, and no source tag except in the people and
        chat notes, where each line is tagged with the chat it came from (or `{any}` when the pass says it is general)."""
        if source is None:
            return text
        tagged = any(fnmatchcase(rel, pattern) for pattern in _TAGGED)
        out = []
        for raw in text.split("\n"):
            if not raw.strip():
                out.append(raw)
                continue
            line = notes.parse_line(raw)
            tag = (notes.ANY if line.source == notes.ANY else source) if tagged else None
            refs = notes.normalize_entities((*line.entities, *entities))
            out.append(notes.format_line(notes.Line(line.body, tag, entities=refs)))
        return "\n".join(out)

    def _save_memory_text(
        self, rel: str, current: str, new: str, limit: int | None,
        former: list[tuple[str, str]] = (), today: date | None = None, *,
        owner_side: bool = False, reconciles: tuple[Path, ...] = (),
    ) -> WriteResult:
        """Every note write ends here. A place, project or goal note that would go past its limit makes room by
        moving its oldest lines to its archive in the same change (`make_room`), when the write is the owner's own
        (`owner_side`, see ROOM_GROWTH) and the note doesn't need his look (`needs_look`); otherwise it refuses.
        `reconciles`: the set-aside records the owner's dashboard save settles (`save_memory`)."""
        if rel == "memory/MEMORY.md" and notes.chat_tagged(new):
            return WriteResult(False, current, "MEMORY.md is read in every chat, so its lines can't be tagged to one chat")
        today = today or date.today()
        moved: list[str] = []
        acknowledging = bool(reconciles) and new == current
        # Shrinking is always allowed so a file that is already over its limit can be pruned. Tags are free (D18).
        size, before = notes.visible_len(new), notes.visible_len(current)
        if limit is not None and size > limit and size >= before and not acknowledging:
            refused = f"over limit: {size} > {limit} characters; merge or remove entries first"
            room = None
            if has_room(rel) and owner_side:
                if set(self.needs_look(rel)) - set(reconciles):
                    refused += (f"; no more lines move to {notes.former_rel(rel)} until the owner looks at {rel} "
                                "(an interrupted move into its archive needs a look)")
                else:
                    room = make_room(rel, current, new, limit, today, self.dates.first_seen)
                    if room is None:
                        refused = (f"over limit: past {limit * ROOM_GROWTH} characters even with every older line moved "
                                   "to the archive; merge or remove entries first")
            if room is None:
                return WriteResult(False, current, refused, over_limit=True)
            new, moved = room
            former = [*former, *((line, notes.ARCHIVED) for line in moved)]
        if not acknowledging:
            self._commit(rel, current, new, list(former), today)
        for record in reconciles:  # kept, under a name that no longer flags the note
            record.replace(record.with_name(record.name.replace(notes.UNSETTLED, notes.SETTLED, 1)))
        return WriteResult(
            True, new, moved=tuple(moved), added=tuple(_missing_lines(new, current.split("\n"))),
            removed=tuple(_missing_lines(current, new.split("\n"))),
        )

    def _commit(self, rel: str, current: str, new: str, former: list[tuple[str, str]], today: date) -> None:
        """Write a note change, or hold it when this Home is staged (`staged`)."""
        if self._stage is None:
            self._write_note(rel, current, new, former, today)
            return
        change = self._stage.setdefault(rel, _Staged(current, current, [], today))
        change.text, change.today = new, today
        change.former.extend(former)

    def _write_note(self, rel: str, current: str, new: str, former: list[tuple[str, str]], today: date) -> None:
        """Write a note, and the lines it gives up (`former`: each line and why) to its `<file>.former.md`, newest last,
        so nothing in a note vanishes silently. Both files change as one: the change is written down first
        (`notes.pending_rel`), then the former file, then the note, then the record goes. A crash midway leaves the
        record, and `_settle` finishes the change before anything reads or writes the note again."""
        if not former:
            self._write_regular(rel, new)
            return
        # A full-file save can replace lines and make room in the same write. Recovery must be able to account
        # for every line that left the note, including any replacements the caller didn't list.
        still_held = [*new.split("\n"), *(line for line, _ in former)]
        former.extend((line, "replaced") for line in _missing_lines(current, still_held))
        former_rel = notes.former_rel(rel)
        before = self._read_regular(former_rel)
        after = _appended(before, [notes.former_line(line, today, reason) for line, reason in former])
        record = {"note": rel, "archive": former_rel, "before": current, "text": new,
                  "former_before": before, "former": after}
        pending = notes.pending_rel(rel)
        self._write_regular(pending, json.dumps(record))
        self._write_regular(former_rel, after)
        self._write_regular(rel, new)
        self._regular_path(pending).unlink(missing_ok=True)

    def _settle(self, rel: str) -> None:
        """Finish a note change a crash cut short (see `_commit`), or keep every copy when that can't be done safely.

        Nothing is written from a record that isn't one `_commit` could have written for this note (`_record_problem`):
        one that can't be read, or one that can but doesn't hold together, is set aside with both files left exactly as
        they are. A record that holds together finishes the change only when both files are exactly in a state the
        change passes through: the former file as it found it and the note as it found it (nothing written yet), or
        the former file as it left it and the note as it found or left it. Anything else means a hand edit since
        (outside Dom, while he was down): then neither file is overwritten or cut, and every line only the change held
        is kept (`_keep_every_line`; a duplicate is acceptable, a lost line never is). A set-aside record is kept
        (`notes.unsettled_rel`), and the note waits for the owner's look (`needs_look`). Called under the memory lock."""
        pending = self._regular_path(notes.pending_rel(rel))
        if not pending.is_file():
            return
        try:
            record = json.loads(pending.read_text())
        except ValueError as error:  # unreadable: both files stay as they are
            self._set_aside(rel, pending, f"its record could not be read ({type(error).__name__})")
            return
        if problem := _record_problem(rel, record):  # read, but not a change of this note: both files stay as they are
            self._set_aside(rel, pending, f"its record doesn't hold together ({problem})")
            return
        former_rel = notes.former_rel(rel)
        text, former = self._read_regular(rel), self._read_regular(former_rel)
        found = text == record["before"]
        if former == record["former_before"] and found:
            self._write_regular(former_rel, record["former"])
            self._write_regular(rel, record["text"])
        elif former == record["former"] and (found or text == record["text"]):
            self._write_regular(rel, record["text"])
        else:
            self._keep_every_line(rel, record, text, former)
            self._set_aside(rel, pending, "the note or its archive changed since")
            return
        pending.unlink(missing_ok=True)
        log.info("finished an interrupted change of %s", rel)

    def _keep_every_line(self, rel: str, record: dict[str, str], text: str, former: str) -> None:
        """Add to the former file each line only an unsettled change held (see `_settle`) that neither file holds now:
        a line it moved out of the note, as the change wrote it, and a line it added to the note, marked notes.KEPT. A
        line the note held before the change and doesn't now was removed by hand: that edit stands."""
        in_note = set(text.split("\n"))
        held = former.split("\n")
        held_raw = {(notes.parse_former(line) or (line,))[0] for line in held}
        before = Counter(record["former_before"].split("\n"))
        missing: list[str] = []
        for line in record["former"].split("\n"):
            if before[line] > 0:
                before[line] -= 1
                continue
            raw = (notes.parse_former(line) or (line,))[0]
            if line.strip() and line not in held and raw not in in_note:
                missing.append(line)
        today = date.today()
        had = set(record["before"].split("\n"))
        for line in record["text"].split("\n"):
            if line.strip() and line not in had and line not in in_note and line not in held_raw:
                missing.append(notes.former_line(line, today, notes.KEPT))
        if missing:
            self._write_regular(notes.former_rel(rel), _appended(former, missing))
            log.warning("kept %d line(s) of an interrupted change of %s in %s", len(missing), rel, notes.former_rel(rel))

    def _set_aside(self, rel: str, pending: Path, why: str) -> None:
        """Keep a change record recovery can't use under a name that flags its note for the owner (`needs_look`)."""
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        aside = notes.unsettled_rel(rel, stamp)
        pending.replace(self._regular_path(aside))
        log.warning("%s needs a look: an interrupted change of it was left as it is (%s). Its record is kept as %s; "
                    "no more lines move to its archive until the owner saves the note on the dashboard", rel, why, aside)

    def needs_look(self, rel: str) -> tuple[Path, ...]:
        """The set-aside change records that flag a note for the owner's look (see `_settle`): while there is one, no
        more lines move to its archive. His dashboard save of the note settles them (`save_memory`)."""
        note = self._regular_path(rel)
        if not note.parent.is_dir():
            return ()
        pattern = f"{glob_escape(note.name.removesuffix('.md'))}{notes.UNSETTLED}*.json"
        return tuple(path for path in sorted(note.parent.glob(pattern)) if path.is_file() and not path.is_symlink())

    def notes_needing_look(self) -> list[str]:
        """Every note this Home can read that waits for the owner's look (see `needs_look`)."""
        found: list[str] = []
        for folder in self._note_folders():
            try:
                base = self._regular_path(folder)
            except ValueError:
                continue
            if base.is_dir():
                for path in sorted(base.glob(f"*{notes.UNSETTLED}*.json")):
                    rel = f"{folder}/{path.name.split(notes.UNSETTLED, 1)[0]}.md"
                    if path.is_file() and rel not in found:
                        found.append(rel)
        return found

    def _read_regular(self, rel: str) -> str:
        path = self._regular_path(rel)
        return path.read_text() if path.is_file() else ""

    def _current(self, rel: str, *, staged: bool = True) -> str:
        """A note's text for a write, after finishing any change of it a crash cut short. Called under the memory lock.
        A staged Home reads its own held change first."""
        if staged and self._stage is not None and rel in self._stage:
            return self._stage[rel].text
        self._settle(rel)
        return self._read_regular(rel)

    def settle_changes(self) -> int:
        """At start-up: finish every note change a crash cut short (see `_commit`). Returns how many there were."""
        found = 0
        with _MEMORY_WRITE_LOCK:
            for folder in self._note_folders():
                try:
                    base = self._regular_path(folder)
                except ValueError:
                    continue
                if not base.is_dir():
                    continue
                for pending in sorted(base.glob("*.pending.json")):
                    if pending.is_file() and not pending.is_symlink():
                        self._settle(f"{folder}/{pending.name.removesuffix('.pending.json')}.md")
                        found += 1
        return found

    def _note_folders(self) -> tuple[str, ...]:
        folders = ("memory", "memory/people", "memory/chats", "memory/places", "memory/projects", "memory/goals")
        return (*folders, *(("private",) if self.allow_private else ()))

    def save_memory(
        self, rel: str, text: str, expected: str, *, pin: bool = True, today: date | None = None,
        reconcile: bool = False, archive_replaced: bool = False,
    ) -> WriteResult:
        """Save an owner's full-file edit if it is based on the current text. With `pin`, a note line the owner
        added or changed becomes a core memory (D18). Every save is the owner's (his dashboard, or an edit he
        approved), so a place, project or goal note makes room. With `reconcile` (his dashboard save, after he has
        looked at the note), a note that waited for his look (`needs_look`) stops waiting; a flag raised by this very
        save's recovery is not his to settle yet, so only the ones there before it count. Approved proposals use
        `archive_replaced` to keep the old lines of edited notes in their former files."""
        with _MEMORY_WRITE_LOCK:
            if rel == "memory/HABITS.md":
                return WriteResult(False, "", "HABITS.md is read-only.")
            limit = MAX_SOUL if rel == "SOUL.md" else limit_for(rel)
            if limit is None and rel not in UNBOUNDED:
                return WriteResult(False, "", f"{rel} is not a writable memory file")
            looked = self.needs_look(rel) if reconcile else ()
            current = self._current(rel)
            if content_version(current) != expected:
                return WriteResult(False, current, "This file changed since you opened it. Discard to reload it.")
            if rel == "SOUL.md" and len(text) > MAX_SOUL:
                return WriteResult(False, current, f"over limit: {len(text)} > {MAX_SOUL} characters", over_limit=True)
            is_note = any(fnmatchcase(rel, pattern) for pattern in _NOTE_FILES)
            if pin and is_note:
                text = _pin_hand_edits(current, text, today or date.today())
            former = ([(line, "replaced") for line in _missing_lines(current, text.split("\n"))]
                      if archive_replaced and is_note else [])
            return self._save_memory_text(rel, current, text, limit, former, today, owner_side=True, reconciles=looked)

    def note_rels(self) -> list[str]:
        """Every note file this Home can read, MEMORY.md first."""
        people, chats = self.list_memory_notes()
        rels = ["memory/MEMORY.md", WORLD, *people, *chats, *self.list_entity_notes()]
        return rels + (["private/USER.md", "private/NOTES.md"] if self.allow_private else [])

    def core_memories(self) -> list[dict[str, str]]:
        """All core memories in the notes this Home can read, one entry per line."""
        found = []
        for rel in self.note_rels():
            for raw in self.read(rel).split("\n"):
                line = notes.parse_line(raw)
                if (core := line.core) is None:
                    continue
                found.append({
                    "file": rel, "text": line.body, "source": line.source or notes.ANY,
                    "by": core.by, "day": core.day, "why": core.why,
                    "raw": raw,  # the exact line, so the dashboard changes this line and not a twin with the same text
                })
        return found

    def pin_line(self, rel: str, old: str, why: str, cap: int, today: date, source: str | None = None) -> WriteResult:
        """Dom marks one existing line a core memory. At `cap` core memories (the owner's count too) he must unpin first."""
        with _MEMORY_WRITE_LOCK:
            found = self._unique_line(rel, old)
            if isinstance(found, WriteResult):
                return found
            current, lines, index = found
            line = notes.parse_line(lines[index])
            if source is not None and _foreign(lines[index], source, rel):
                return WriteResult(False, current, "that line belongs to another chat's notes")
            if line.core is not None:
                return WriteResult(False, current, "that line is already a core memory")
            if self._core_count() >= cap:
                return WriteResult(False, current, f"core memories are full ({cap}); unpin one of your own first")
            lines[index] = notes.format_line(notes.Line(line.body, line.source, notes.Core("dom", today.isoformat(), why), line.entities))
            return self._save_memory_text(rel, current, "\n".join(lines), limit_for(rel))

    def _core_count(self) -> int:
        """How many core memories there are, counting a staged Home's held changes."""
        every = self.scoped(True)  # the cap counts the owner's private pins too, whatever this Home may read
        if not self._stage:
            return len(every.core_memories())
        return len([
            raw for rel in dict.fromkeys([*every.note_rels(), *self._stage])
            for raw in (self._stage[rel].text if rel in self._stage else every.read(rel)).split("\n")
            if notes.parse_line(raw).core is not None
        ])

    def unpin_line(self, rel: str, old: str, source: str | None = None) -> WriteResult:
        """Dom lets go of one of his own core memories. The owner's pins are not his to remove."""
        with _MEMORY_WRITE_LOCK:
            found = self._unique_line(rel, old)
            if isinstance(found, WriteResult):
                return found
            current, lines, index = found
            line = notes.parse_line(lines[index])
            if source is not None and _foreign(lines[index], source, rel):
                return WriteResult(False, current, "that line belongs to another chat's notes")
            if line.core is None:
                return WriteResult(False, current, "that line is not a core memory")
            if line.core.by != "dom":
                return WriteResult(False, current, "the owner pinned that line; only the owner can unpin it")
            lines[index] = notes.format_line(notes.Line(line.body, line.source, entities=line.entities))
            return self._save_memory_text(rel, current, "\n".join(lines), limit_for(rel))

    def _unique_line(self, rel: str, old: str) -> tuple[str, list[str], int] | WriteResult:
        try:
            self._regular_path(rel)
        except ValueError as exc:
            return WriteResult(False, "", str(exc))
        if notes.is_former(rel) or not any(fnmatchcase(rel, pattern) for pattern in _NOTE_FILES):
            return WriteResult(False, "", f"{rel} cannot hold core memories")
        current = self._current(rel)
        if not old or not old.strip() or current.count(old) != 1:
            return WriteResult(False, current, f"`old` must match exactly once, found {current.count(old) if old and old.strip() else 0}")
        lines = current.split("\n")
        return current, lines, current.count("\n", 0, current.index(old))

    def sweep_expired(self, today: date) -> int:
        """Move lines whose `(until DATE)` has passed to the former file. Core memories never expire. An archived line
        (moved to make room, `make_room`) expires the same way: its mark turns from `archived` to `expired`, so search
        stops finding it."""
        moved = 0
        with _MEMORY_WRITE_LOCK:
            for rel in self.former_files():
                note = notes.live_rel(rel)
                if not has_room(note):
                    continue
                self._settle(note)
                lines = self._read_regular(rel).split("\n")
                gone = 0
                for index, raw in enumerate(lines):
                    former = notes.parse_former(raw)
                    if former is not None and former[2] == notes.ARCHIVED and notes.expired_until(former[0], today):
                        lines[index] = notes.former_line(former[0], today, "expired")
                        gone += 1
                if gone:
                    self._write_regular(rel, "\n".join(lines))
                    moved += gone
            for rel in self.note_rels():
                try:
                    current = self._current(rel)
                except ValueError:
                    continue
                lines = current.split("\n")
                gone = [line for line in lines if notes.expired_until(line, today) and notes.parse_line(line).core is None]
                if not gone:
                    continue
                kept = [line for line in lines if line not in gone]
                self._commit(rel, current, "\n".join(kept), [(line, "expired") for line in gone], today)
                moved += len(gone)
        return moved

    def journal_archive_files(self, private: bool) -> list[str]:
        """The month and year files of one journal's archive, oldest first (not RECENT.md)."""
        try:
            folder = self._resolve(ARCHIVE_DIRS[private])
        except ValueError:
            return []
        if not folder.is_dir() or folder.is_symlink():
            return []
        names = sorted(p.name for p in folder.glob("*.md") if p.is_file() and not p.is_symlink() and p.stem[:1].isdigit())
        return [f"{ARCHIVE_DIRS[private]}/{name}" for name in names]

    def core_days(self) -> frozenset[str]:
        """The days core memories were pinned: search never fades what happened then."""
        return frozenset(item["day"] for item in self.core_memories())

    def update_archive(self, rel: str, change: Callable[[str], str]) -> None:
        """Rewrite one journal archive file (`memory|private/journal/YYYY-MM.md` or `YYYY.md`) under the memory lock."""
        if not _ARCHIVE_FILE.match(rel):
            raise ValueError(f"{rel} is not a journal archive file")
        with _MEMORY_WRITE_LOCK:
            current = self.read(rel)
            updated = change(current)
            if updated != current:
                self._write_regular(rel, updated)

    def private_text_files(self) -> list[str]:
        """Every file holding the owner's private text: the private notes, the live journal and its archive
        (month and year files, summaries included). Guards compare public text against all of them."""
        if not self.allow_private:
            raise PrivateAccessError("private files need a private-scoped home")
        base = self.root / ARCHIVE_DIRS[True]
        archive = sorted(
            f"{ARCHIVE_DIRS[True]}/{p.name}" for p in base.glob("*.md")
            if p.is_file() and not p.is_symlink() and not p.name.endswith(".former.md")
        ) if base.is_dir() and not base.is_symlink() else []
        return ["private/USER.md", "private/NOTES.md", "private/JOURNAL.md", *archive]

    def list_memory_notes(self) -> tuple[list[str], list[str]]:
        """List regular per-person and per-chat Markdown notes in the public Home scope."""
        home = self.scoped(allow_private=False)

        def names(directory: str) -> list[str]:
            try:
                folder = home._regular_path(directory)
                return sorted(f"{directory}/{p.name}" for p in folder.glob("*.md") if not p.is_symlink() and p.is_file() and not notes.is_former(p.name))
            except (OSError, ValueError):
                return []

        return names("memory/people"), names("memory/chats")

    def former_files(self) -> list[str]:
        """Every `.former.md` file beside the notes, private ones too when this Home is private-scoped."""
        found = []
        for folder in self._note_folders():
            try:
                base = self._regular_path(folder)
            except ValueError:
                continue
            if base.is_dir():
                found.extend(
                    f"{folder}/{p.name}" for p in sorted(base.glob("*.former.md")) if p.is_file() and not p.is_symlink()
                )
        return found

    def list_entity_notes(self) -> list[str]:
        """Place, project and goal notes, excluding their read-only former siblings."""
        home = self.scoped(allow_private=False)
        found = []
        for directory in ("memory/places", "memory/projects", "memory/goals"):
            try:
                folder = home._regular_path(directory)
                found.extend(
                    f"{directory}/{p.name}" for p in sorted(folder.glob("*.md"))
                    if p.is_file() and not p.is_symlink() and not notes.is_former(p.name)
                )
            except (OSError, ValueError):
                continue
        return found

    def read_memory_file(self, rel: str) -> str:
        path = self._regular_path(rel)
        return path.read_text() if path.is_file() else ""

    def move_chat_notes(self, old_chat_id: int | str, new_chat_id: int | str) -> bool:
        """Copy a migrated group's chat notes file to the new chat id when the destination is empty.
        Leaves the old file intact so any in-flight pass on the old id never loses its file."""
        old_id, new_id = str(old_chat_id), str(new_chat_id)
        if old_id == new_id:
            return False
        moved = False
        with _MEMORY_WRITE_LOCK:
            home = self.scoped(allow_private=False)
            old_path = home._regular_path(f"memory/chats/{old_id}.md")
            new_path = home._regular_path(f"memory/chats/{new_id}.md")
            if old_path.is_file() and not (new_path.exists() and new_path.read_text(encoding="utf-8").strip()):
                home._write_regular(f"memory/chats/{new_id}.md", notes.retag(old_path.read_text(encoding="utf-8"), old_id, new_id))
                moved = True
            # Lines other notes tagged to the old chat id now belong to the new one, whether or not it had chat notes.
            for rel in (*home.list_memory_notes()[0], *home.list_entity_notes()):
                text = home.read_memory_file(rel)
                if (retagged := notes.retag(text, old_id, new_id)) != text:
                    home._write_regular(rel, retagged)
                    moved = True
        return moved

    def _regular_path(self, rel: str) -> Path:
        path = self._resolve(rel)
        if path != self.root.resolve().joinpath(*PurePosixPath(rel).parts):
            raise ValueError(f"{rel} is a link; expected a regular file")
        return path

    def _write_regular(self, rel: str, content: str | bytes) -> None:
        path = self._regular_path(rel)
        path.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=path.parent, delete=False) as temp:
            pending = Path(temp.name)
            try:
                temp.write(content.encode("utf-8") if isinstance(content, str) else content)
                temp.close()
                pending.replace(path)
            finally:
                pending.unlink(missing_ok=True)

    def write_file(self, rel: str, content: str | bytes) -> None:
        """Write a regular file in the home as a temporary file moved into place, so a cancelled write leaves the old one."""
        self._write_regular(rel, content)

    def write_sticker_sets(self, names: list[str]) -> None:
        self.scoped(allow_private=False)._write_regular("stickers.toml", f"sets = {json.dumps(names)}\n")

    def write_sticker_descriptions(self, descriptions: Mapping[str, object]) -> None:
        content = json.dumps(descriptions, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
        self.scoped(allow_private=False)._write_regular("sticker_descriptions.json", content)

    def write_sticker_names(self, names: Mapping[str, Mapping[str, str]]) -> None:
        content = json.dumps(names, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
        self.scoped(allow_private=False)._write_regular("sticker_names.json", content)

    def edited_soul(self, old: str, new: str) -> str | None:
        """SOUL.md with `old` replaced by `new`, or None unless `old` occurs in it exactly once."""
        current = self.scoped(allow_private=False).read("SOUL.md")
        first = current.find(old) if old else -1
        if first == -1 or current.find(old, first + 1) != -1:
            return None
        return current[:first] + new + current[first + len(old):]

    def replace_soul(self, old: str, new: str) -> None:
        with _MEMORY_WRITE_LOCK:
            edited = self.edited_soul(old, new)
            if edited is None:
                raise ValueError("SOUL.md must contain the old text exactly once")
            if len(edited) > MAX_SOUL:
                raise ValueError(f"SOUL.md cannot exceed {MAX_SOUL} characters")
            self.scoped(allow_private=False)._write_regular("SOUL.md", edited)

    def journal_entries(self, *, private: bool = False) -> list[str]:
        return _split_journal(self.read(_journal_path(private)))[1]

    def append_journal(self, day: date, body: str, *, private: bool = False) -> None:
        """Add a day's entry. The live file keeps the last JOURNAL_LIVE entries; older ones move, oldest first and
        one at a time, to the monthly archive. Each move writes the archive before it trims the live file, so an
        interruption leaves the entry in one place or both, never neither, and a later call finishes the move."""
        with _MEMORY_WRITE_LOCK:
            rel = _journal_path(private)
            heading = f"## {day.isoformat()}"
            preamble, entries = _split_journal(self.read(rel))
            entries = [entry for entry in entries if entry.splitlines()[0].rstrip() != heading]
            entries.append(f"{heading}\n{body}")
            self._write_regular(rel, _join_journal(preamble, entries))
            while len(entries) > JOURNAL_LIVE:
                self._archive_entry(entries[0], private)
                entries = entries[1:]
                self._write_regular(rel, _join_journal(preamble, entries))

    def _archive_entry(self, entry: str, private: bool) -> None:
        heading = entry.splitlines()[0].rstrip()
        rel = f"{ARCHIVE_DIRS[private]}/{heading[3:10]}.md"
        preamble, entries = _split_journal(self.read(rel))
        if any(item.splitlines()[0].rstrip() == heading for item in entries):
            return  # already archived by an interrupted earlier move
        entries = sorted([*entries, entry], key=lambda item: item.splitlines()[0])
        self._write_regular(rel, _join_journal(preamble or f"# Journal {heading[3:10]}", entries))

    def write_habits_line(self, start: time, end: time) -> None:
        home = self.scoped(allow_private=False)
        rel = "memory/HABITS.md"
        path = home._resolve(rel)
        content = path.read_bytes().decode("utf-8") if path.is_file() else ""
        window = f'"{start:%H:%M}-{end:%H:%M}"'
        matches = list(re.finditer(r"^([ \t]*(?:[-*][ \t]*)?sleep[ \t]*:[ \t]*)[^\r\n]*", content, re.MULTILINE))
        if matches:
            line = matches[-1]  # the parser uses the last value of a repeated key
            content = content[:line.end(1)] + window + content[line.end():]
        else:
            newline = "\r\n" if "\r\n" in content else "\n"
            separator = newline if content and not content.endswith("\n") else ""
            content += f"{separator}sleep: {window}{newline}"
        home._write_regular(rel, content)

    def preset_names(self) -> list[str]:
        try:
            return sorted(path.stem for path in self.scoped(allow_private=False)._resolve("presets").glob("*.md"))
        except (PrivateAccessError, ValueError):
            return []

    def preset(self, name: str) -> tuple[dict[str, Any], str] | None:
        if not name or "/" in name or "\\" in name or name in (".", ".."):
            return None
        path = self.scoped(allow_private=False)._resolve(f"presets/{name}.md")
        return parse_front_matter(path.read_text(encoding="utf-8")) if path.is_file() else None

    def write_preset(self, name: str, content: str) -> None:
        if not name or "/" in name or "\\" in name or name in (".", ".."):
            raise ValueError("expected a preset filename without its extension")
        self.scoped(allow_private=False)._write_regular(f"presets/{name}.md", content)

    def soul(self) -> tuple[dict[str, Any], str]:
        return parse_front_matter(self.read("SOUL.md"))


def _journal_path(private: bool) -> str:
    return "private/JOURNAL.md" if private else "memory/JOURNAL.md"


def _join_journal(preamble: str, entries: list[str]) -> str:
    return "\n\n".join(filter(None, [preamble, *entries])) + "\n"


def _appended(former: str, lines: list[str]) -> str:
    """A former file's text with `lines` added at its end (see `Home._commit`)."""
    return "\n".join(filter(None, [former.rstrip("\n"), *lines])) + "\n"


def _missing_lines(before: str, kept: Iterable[str]) -> Iterator[str]:
    """Each line that left the note, in note order. The former file stores lines without trailing whitespace."""
    remaining = Counter(line.rstrip() for line in kept)
    for raw in before.split("\n"):
        line = raw.rstrip()
        if not line:
            continue
        if remaining[line]:
            remaining[line] -= 1
        else:
            yield line


_RECORD_FIELDS = frozenset({"note", "archive", "before", "text", "former_before", "former"})


def _record_problem(rel: str, record: object) -> str | None:
    """Why a change record (see `Home._commit`) isn't one `_commit` could have written for the note `rel`; None when
    it is. It must have exactly the record's fields, each text; name this note and its archive; and add to the archive
    it found (`former_before`) only former lines (`notes.parse_former`), each a line the note held before (`before`),
    while every line the change takes out of the note (in `before`, not in `text`) is among them. So finishing it can
    only move the note's own lines into its archive: never cut the archive, never drop a line, never make one up."""
    if not isinstance(record, dict) or set(record) != _RECORD_FIELDS:
        return "not the fields of a change record"
    if not all(isinstance(record[name], str) for name in _RECORD_FIELDS):
        return "a field that isn't text"
    if record["note"] != rel or record["archive"] != notes.former_rel(rel):
        return "it names another note or archive"
    head, after = record["former_before"].rstrip("\n"), record["former"]
    added = after.removeprefix(f"{head}\n" if head else "").removesuffix("\n").split("\n")
    if _appended(head, added) != after or any(notes.parse_former(line) is None for line in added):
        return "its archive isn't the archive it found with former lines added"
    archived = Counter(notes.parse_former(line)[0] for line in added)
    held = Counter(line.rstrip() for line in record["before"].split("\n") if line.strip())
    if archived - held:
        return "it archives a line the note didn't hold"
    if held - Counter(line.rstrip() for line in record["text"].split("\n") if line.strip()) - archived:
        return "it takes a line out of the note without archiving it"
    return None


def _foreign(line: str, source: str, rel: str) -> bool:
    """A line the writing chat (`source`) didn't write, so it may not rewrite or remove it: one tagged to another chat,
    and in a place, project or goal note every line not tagged to this chat. An untagged line there is the owner's,
    and an `{any}` line may be his too (he shares his lines with every chat that way), so a chat's memory pass, its
    size-limit follow-up included, never touches either."""
    tag = notes.parse_line(line).source
    if notes.ENTITY_NOTE.fullmatch(rel) is not None:
        return notes.is_bullet(line) and tag != source
    return tag not in (None, notes.ANY, source)


def _pin_hand_edits(current: str, text: str, today: date) -> str:
    """Mark each bullet the owner added or reworded as their core memory. Lines that only had a tag edited stay as typed."""
    before = set(current.split("\n"))
    bodies = {notes.parse_line(raw).body for raw in before}
    out = []
    for raw in text.split("\n"):
        if raw in before or not notes.is_bullet(raw) or notes.parse_line(raw).body in bodies:
            out.append(raw)
            continue
        line = notes.parse_line(raw)
        out.append(notes.format_line(notes.Line(line.body, line.source, notes.Core("owner", today.isoformat()), line.entities)))
    return "\n".join(out)


def _split_journal(text: str) -> tuple[str, list[str]]:
    starts = [match.start() for match in _JOURNAL_HEADING.finditer(text)]
    bounds = [*starts, len(text)]
    return text[:bounds[0]].rstrip(), [text[start:end].rstrip() for start, end in zip(starts, bounds[1:])]


def _scalar(value: str) -> Any:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    if value.lower() in ("true", "false"):
        return value.lower() == "true"
    for cast in (int, float):
        try:
            return cast(value)
        except ValueError:
            pass
    return value


def parse_front_matter(text: str) -> tuple[dict[str, Any], str]:
    """Minimal YAML: flat ``key: value`` lines plus one-level nested maps."""
    if not text.startswith("---\n"):
        return {}, text
    head, sep, body = text[4:].partition("\n---")
    if not sep:
        return {}, text
    body = body.lstrip("\n") if body.startswith("\n") else body
    meta: dict[str, Any] = {}
    nested: dict[str, Any] | None = None
    for line in head.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        key, _, value = line.strip().partition(":")
        if line[0] in " \t" and nested is not None:
            nested[key.strip()] = _scalar(value)
        elif value.strip():
            meta[key.strip()] = _scalar(value)
            nested = None
        else:
            nested = meta[key.strip()] = {}
    return meta, body


def local_timezone() -> str:
    """The machine's IANA timezone name (TZ, then /etc/localtime), or "UTC" if it can't be told."""
    import os
    from zoneinfo import ZoneInfo

    candidates = [os.environ.get("TZ", "")]
    try:
        link = os.readlink("/etc/localtime")
        candidates.append(link.split("zoneinfo/", 1)[1] if "zoneinfo/" in link else "")
    except OSError:
        pass
    for name in candidates:
        name = name.lstrip(":")
        if name:
            try:
                ZoneInfo(name)
                return name
            except Exception:
                continue
    return "UTC"


def init_home(target: Path, timezone: str | None = None) -> None:
    """Copy the starter kit into ``target``. Refuses a non-empty directory. Sets ``timezone`` in
    config.toml (default: this machine's timezone)."""
    target = Path(target)
    if target.exists() and any(target.iterdir()):
        raise FileExistsError(f"{target} is not empty")
    with resources.as_file(resources.files("dom") / "starter_home") as starter:
        shutil.copytree(starter, target, dirs_exist_ok=True)
    config = target / "config.toml"
    tz = timezone or local_timezone()
    config.write_text(re.sub(r'(?m)^timezone = ".*"$', f'timezone = "{tz}"', config.read_text(), count=1))
