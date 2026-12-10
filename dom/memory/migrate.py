"""The one-time move from the Markdown notes to layered memory (spec §3): lossless, idempotent, inspectable.

`plan` reads the notes and decides where every line goes, changing nothing; the dry run prints its counts. `apply`
writes the plan in one transaction as one `migration` change unit and marks the database migrated, so a restart never
runs it twice. Before it writes, `backup` copies every note file it reads, untouched, into
`memory/_pre_redesign_backup/<stamp>/` (private notes into `private/_pre_redesign_backup/<stamp>/`). The note files
themselves are left as they were; Forget later scrubs a forgotten fact's lines from them and from the backup
(`scrub_notes`). An interrupted note change is finished first, and a note still waiting for the owner's look stops the
move (`Blocked`) until he has looked.

Nothing is dropped: a line that is not a bullet, or a note whose name Dom doesn't recognise, is parked in the Inbox as
"Not filed"; a line that overflowed a note (`archived`) comes back as current; an old replaced or expired line comes
back as Archive only. The same words twice on one page with one audience become one fact (keeping the strongest pin);
with different audiences they stay separate facts, so no chat loses a line. The import queue is left exactly as it
is: the importer files it.

Each moved line is remembered by a short digest, so `catch_up` (every start while layered memory is on) moves the
lines written to the notes since, once each, and never brings back a fact the owner forgot.

Where lines go and who sees them (spec §3.2). Every audience is what the line reached before the move, never wider:

| Note | Page | Layer | Who sees it |
|---|---|---|---|
| `private/USER.md` | You | Always in mind | Only your DM |
| `private/NOTES.md` | You | Always in mind while the budget allows, then Recalled | Only your DM |
| `memory/MEMORY.md` | Shared notes (with its "About Dom" lines) | Always in mind | Anywhere, or its chat |
| `memory/people/<id>.md` | that person (the owner's: You) | Recalled (Always in mind when pinned) | its tag, untagged is Anywhere (while that person is in the chat) |
| `memory/chats/<id>.md` | that group (a DM's: that person) | Recalled (pinned: Always in mind) | that chat, narrowed by its tag; the owner's own: Only your DM |
| `memory/places|projects|goals/*.md` | that place, project or goal | Recalled (pinned: Always in mind) | its tag, untagged is Only your DM |
| Dom's own place (`dom_places`) | none: it stays on his life page, as its note | | |
| a former file | as its note | Archive only (overflow: Recalled) | as its note for places, projects and goals (searchable before); Only your DM for the rest (never shown before) |
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
from collections import Counter
from dataclasses import dataclass, field
from hashlib import sha256
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from dom import notes
from dom.fsutil import write_atomic
from dom.home import _MEMORY_WRITE_LOCK, Home, has_room, parse_front_matter
from dom.memory import db, engine
from dom.memory import visibility as vis

MIGRATED_KEY = "memory:migrated_v2"
BACKUP_DIR = "memory/_pre_redesign_backup"
PRIVATE_BACKUP_DIR = "private/_pre_redesign_backup"
LINES_KEY = "memory:migrated_lines"  # digests of the note lines already moved (`catch_up`)
GENERAL_TOPIC = ("topic", "general", "Shared notes")
SHARED_HOT_TOKENS = 800  # spec §11.2: about 800 tokens of Always in mind are shared by every chat
_ENTITY_DIRS = {"places": "place", "projects": "project", "goals": "goal"}
_AS_OF = re.compile(r"\s*\(as of ([^)]*)\)", re.IGNORECASE)
_UNTIL = re.compile(r"\s*\(until (\d{4}-\d{2}-\d{2})\)")
_ISO_MONTH = re.compile(r"^\d{4}-\d{2}(?:-\d{2})?$")
_HEADING = re.compile(r"^\s{0,3}#{1,6}(?:\s+(.*))?$")  # "#1 rule: …" is a line, not a heading
_STAGED_KEY = "import:staged"
_DOCTOR_KEY = "memory-doctor"


@dataclass
class PlannedFact:
    page: tuple[str, str, str]  # kind, key, label
    text: str
    file: str
    layer: str
    status: str = "current"
    policy: str = "auto"
    override: str | None = None
    confirmed: bool = False
    valid_from: str | None = None
    valid_until: str | None = None
    kind: str = "fact"
    links: tuple[str, ...] = ()
    created_at: str | None = None
    why: str = ""
    heading: str = ""
    keys: list[str] = field(default_factory=list)  # digests of the note lines it came from (`_line_key`)
    lines: int = 1  # note lines it stands for (the same words twice on one page with one audience are one fact)


@dataclass
class Unfiled:
    file: str
    line: str
    why: str
    key: str


_LAYER_HEAT = {"hot": 2, "warm": 1, "cold": 0}


@dataclass
class Plan:
    facts: list[PlannedFact] = field(default_factory=list)
    unfiled: list[Unfiled] = field(default_factory=list)
    imports: list[dict[str, Any]] = field(default_factory=list)
    files: list[str] = field(default_factory=list)
    skipped: int = 0  # entries beside the notes that aren't note files: sub-folders, links (never read)
    lines_in: int = 0  # bullets and prose lines read (headings and blank lines aside)
    headings: int = 0
    dom_places: int = 0  # Dom's own place notes, left on his life page (`dom_places`)
    labels: dict[str, str] = field(default_factory=dict)  # "person:<id>" or "chat:<id>" -> its name

    def counts(self) -> dict[str, Any]:
        layers = Counter(f.layer for f in self.facts)
        pages = {f.page[:2] for f in self.facts}
        return {
            "files": len(self.files),
            "files_skipped": self.skipped,
            "lines_read": self.lines_in,
            "headings_skipped": self.headings,
            "facts": len(self.facts),
            "always_in_mind": layers["hot"],
            "recalled": layers["warm"],
            "archive_only": layers["cold"],
            "pages": len(pages),
            "owner_pins": sum(1 for f in self.facts if f.confirmed),
            "owner_pins_ask": sum(1 for f in self.facts if f.confirmed and f.policy == "ask"),
            "private_owner_dm": sum(1 for f in self.facts if f.file.startswith("private/") and f.override == vis.OWNER_DM),
            "private_total": sum(1 for f in self.facts if f.file.startswith("private/")),
            "former_lines": sum(f.lines for f in self.facts if notes.is_former(f.file)),
            "past_plans": sum(1 for f in self.facts if f.status == "past"),
            "duplicates": sum(f.lines - 1 for f in self.facts),
            "not_filed": len(self.unfiled),
            "import_queue": len(self.imports),
            "dom_places": self.dom_places,
            "lost": self.lines_in - sum(f.lines for f in self.facts) - len(self.unfiled),
        }


def tokens(text: str) -> int:
    """A rough token count (about four characters each, plus the line's own marks): what the budget measures."""
    return (len(text) + 3) // 4 + 3


# ---- reading the notes --------------------------------------------------------------


_FOLDERS = ("people", "chats", *_ENTITY_DIRS)


def legacy_files(home: Path) -> tuple[list[str], int]:
    """Every note file the migration reads, as home-relative paths, each live note before its former file (a former
    file whose note is gone is read too), and how many other entries sit among the notes unread (sub-folders, links).
    The change records beside the notes (`*.json`) are not notes."""
    found: list[str] = []
    skipped = 0
    for rel in ("private/USER.md", "private/NOTES.md", "memory/MEMORY.md"):
        found.extend(r for r in (rel, notes.former_rel(rel)) if _readable(home / r))
    for folder in _FOLDERS:
        base = home / "memory" / folder
        if base.is_symlink():
            skipped += 1
            continue
        if not base.is_dir():
            continue
        names: list[str] = []
        for path in sorted(base.iterdir()):
            if path.name.startswith(".") or (path.suffix != ".md" and not path.is_dir()):
                continue
            if _readable(path) and path.suffix == ".md":
                names.append(path.name)
            else:
                skipped += 1
        formers = {name for name in names if notes.is_former(name)}
        for name in names:
            if notes.is_former(name):
                continue
            found.append(f"memory/{folder}/{name}")
            if (former := notes.former_rel(name)) in formers:
                found.append(f"memory/{folder}/{former}")
                formers.discard(former)
        found.extend(f"memory/{folder}/{name}" for name in sorted(formers))
    return found, skipped


def _readable(path: Path) -> bool:
    return path.is_file() and not path.is_symlink()


WORLD = "memory/WORLD.md"
PLACE_PHOTOS = "media/places"  # `dom.place_photos.FOLDER`
ADDED_PLACES = "memory/WORLD.places.json"  # JSON list of the slugs the owner added on Dom's life page; never in a prompt


def added_places(home: Path) -> list[str]:
    """The places the owner added on Dom's life page (`ADDED_PLACES`); an unreadable file is none."""
    try:
        found = json.loads((home / ADDED_PLACES).read_text(encoding="utf-8")) if _readable(home / ADDED_PLACES) else []
    except (OSError, ValueError):
        return []
    return [slug for slug in found if isinstance(slug, str)] if isinstance(found, list) else []


def dom_places(home: Path) -> frozenset[str]:
    """The place notes that are Dom's own, not the owner's: the places his life sheet names (`{entities place:<slug>}`
    in WORLD.md), the places with a reference photo (only his places have one), and the places the owner added on his
    life page (`ADDED_PLACES`, kept beside the sheet so no prompt is told them). They live on his life page, never as
    the owner's pages. A place note none of these names is the owner's, as before."""
    found: set[str] = set(added_places(home))
    if _readable(world := home / WORLD):
        for raw in world.read_text(encoding="utf-8", errors="replace").split("\n"):
            found.update(ref.partition(":")[2] for ref in notes.parse_line(raw).entities if ref.startswith("place:"))
    photos = home / PLACE_PHOTOS
    if photos.is_dir() and not photos.is_symlink():
        found.update(path.stem for path in photos.glob("*.jpg") if _readable(path))
    return frozenset(_slug(slug) for slug in found if slug)


def _dom_place_note(rel: str, own: frozenset[str]) -> bool:
    parts = notes.live_rel(rel).split("/")
    return len(parts) == 3 and parts[1] == "places" and _slug(parts[2].removesuffix(".md")) in own


def _page_for(rel: str, owner_id: int, labels: dict[str, str]) -> tuple[str, str, str] | None:
    live = notes.live_rel(rel)
    if live in ("private/USER.md", "private/NOTES.md"):
        return ("owner", "owner", "You")
    if live == "memory/MEMORY.md":
        return GENERAL_TOPIC
    parts = live.split("/")
    if len(parts) != 3:
        return None
    folder, stem = parts[1], parts[2].removesuffix(".md")
    if folder == "people":
        if stem.isdigit():
            if int(stem) == owner_id:
                return ("owner", "owner", "You")
            return ("person", stem, labels.get(f"person:{stem}") or f"Person {stem}")
        return ("person", f"named_{_slug(stem)}", stem)  # `relabel_pages` names it after the move
    if folder == "chats":
        if stem.lstrip("-").isdigit():
            if stem.startswith("-"):
                return ("group", stem, labels.get(f"chat:{stem}") or f"Group {stem}")
            if int(stem) == owner_id:
                return ("owner", "owner", "You")
            return ("person", stem, labels.get(f"person:{stem}") or f"Person {stem}")
        return None
    if folder in _ENTITY_DIRS:
        return (_ENTITY_DIRS[folder], _slug(stem), stem.replace("-", " ").strip().capitalize() or stem)
    return None


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:64] or "untitled"


def _audience(rel: str, source: str | None, owner_id: int) -> str:
    """Who saw a line before the move, never wider (spec §3.2)."""
    live = notes.live_rel(rel)
    owner_chat = vis.chat(str(owner_id))

    def own(audience: str) -> str:
        return vis.OWNER_DM if audience == owner_chat else audience

    tagged = vis.chat(source) if source is not None and source != notes.ANY else None
    if live.startswith("private/"):
        return vis.OWNER_DM
    if notes.is_former(rel) and not has_room(live):
        return vis.OWNER_DM  # this archive was never read into any chat
    if live.startswith("memory/chats/"):
        note = own(vis.chat(live.split("/")[2].removesuffix(".md")))
        return own(vis.narrowest(note, own(tagged))) if tagged else note
    if tagged:
        return own(tagged)
    if source == notes.ANY:
        return vis.ANY
    if notes.ENTITY_NOTE.fullmatch(live):  # an untagged place, project or goal line is the owner's
        return vis.OWNER_DM
    return vis.ANY  # MEMORY.md and people notes: untagged lines are shared today


def _dates(body: str, today: date) -> tuple[str, str | None, str | None, str, str]:
    """The line's words with `(as of …)` and `(until …)` lifted out into fields, its kind and its status."""
    valid_from = valid_until = None
    if match := _AS_OF.search(body):
        value = match.group(1).strip()
        if _ISO_MONTH.match(value):
            valid_from = value
            body = body[:match.start()] + body[match.end():]
    if (match := _UNTIL.search(body)) and _date(match.group(1)) is not None:  # an impossible date stays in the words
        valid_until = match.group(1)
        body = body[:match.start()] + body[match.end():]
    kind = "plan" if valid_until else "fact"
    status = "past" if valid_until and date.fromisoformat(valid_until) < today else "current"
    return " ".join(body.split()), valid_from, valid_until, kind, status


def _date(value: str) -> date | None:
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _line_key(rel: str, raw: str) -> str:
    """A short digest of one note line, to know it has moved. Not its words."""
    return sha256(f"{rel}\n{raw.strip()}".encode("utf-8")).hexdigest()[:20]


def _entity_refs(line: notes.Line, own: frozenset[str] = frozenset()) -> tuple[str, ...]:
    """The pages a line links to; never one of Dom's own places (`dom_places`), which has no page."""
    return tuple(
        ref for ref in line.entities
        if ref.split(":", 1)[0] in ("person", "place", "project", "goal")
        and not (ref.startswith("place:") and _slug(ref.partition(":")[2]) in own)
    )


def plan(home: Path, conn: sqlite3.Connection, owner_id: int, *, today: date, hot_budget: int) -> Plan:
    """Where every note line goes. Reads only."""
    out = Plan()
    labels = out.labels = _labels(conn)
    seen = _seen_days(conn)
    hot_used = {"owner": 0, "shared": 0}
    same: dict[tuple[Any, ...], PlannedFact] = {}
    out.files, out.skipped = legacy_files(home)
    own = dom_places(home)
    for rel in out.files:
        if _dom_place_note(rel, own):
            out.dom_places += not notes.is_former(rel)
            continue  # Dom's own place: its note stays on his life page
        page = _page_for(rel, owner_id, labels)
        # A note's YAML front matter (`---`, `telegram_user_id: …`) says whose note it is: never a line to move.
        _, text = parse_front_matter((home / rel).read_text(encoding="utf-8", errors="replace"))
        former_file = notes.is_former(rel)
        heading = ""
        for raw in text.split("\n"):
            if not raw.strip():
                continue
            if match := _HEADING.match(raw):
                out.headings += 1
                heading = (match.group(1) or "").strip()
                continue
            key = _line_key(rel, raw)
            out.lines_in += 1
            if page is None:
                out.unfiled.append(Unfiled(rel, db.normalise_text(notes.strip_meta(raw)) or raw.strip(),
                                           f"Dom didn't recognise the note {rel}, so he couldn't tell whose this is", key))
                continue
            parsed = _parse(rel, raw, today)
            if parsed is None:
                if notes.is_bullet(raw) and notes.blank_body(raw):
                    out.lines_in -= 1  # an empty bullet holds nothing
                    continue
                out.unfiled.append(Unfiled(rel, notes.strip_meta(raw).strip() or raw.strip(),
                                           f"This line in {rel} isn't a list item, so Dom couldn't tell what it is", key))
                continue
            line, body, valid_from, valid_until, kind, status, reason = parsed
            fact = PlannedFact(
                page=page, text=body, file=rel, layer="warm", status=status, kind=kind, valid_from=valid_from,
                valid_until=valid_until, override=_audience(rel, line.source, owner_id), links=_entity_refs(line, own),
                created_at=seen.get(notes.seen_key(notes.live_rel(rel), notes.fact_text(raw))), heading=heading,
                keys=[key],
            )
            if line.core is not None:
                fact.why = line.core.why
                if line.core.by == "owner":
                    fact.confirmed, fact.policy = True, "ask"
            if former_file:
                if reason in (notes.ARCHIVED, notes.KEPT):
                    fact.layer = "warm"
                else:
                    fact.layer, fact.status = "cold", ("past" if "expir" in reason else "replaced")
            elif fact.status != "past":
                live = notes.live_rel(rel)
                if line.core is not None or live == "private/USER.md":
                    fact.layer = "hot"
                elif live == "private/NOTES.md":
                    if hot_used["owner"] + tokens(body) <= hot_budget:
                        fact.layer = "hot"
                elif live == "memory/MEMORY.md":
                    if fact.override != vis.ANY or hot_used["shared"] + tokens(body) <= SHARED_HOT_TOKENS:
                        fact.layer = "hot"
            # Only a true twin folds: the same words, audience, kind and dates. Plans worded alike with different
            # end dates stay apart, or upkeep would age out the later one with the earlier.
            twin_key = (page[:2], db.normalise_text(body).casefold(), fact.override, fact.status, fact.kind,
                        fact.valid_from, fact.valid_until)
            if (twin := same.get(twin_key)) is not None:
                _fold(twin, fact)
                continue
            same[twin_key] = fact
            if fact.layer == "hot":
                hot_used["shared" if fact.override == vis.ANY else "owner"] += tokens(body)
            out.facts.append(fact)
    out.imports = _staged(conn)
    return out


def _parse(rel: str, raw: str, today: date) -> tuple[notes.Line, str, str | None, str | None, str, str, str] | None:
    """A note line as a fact: its parsed line, its words, dates, kind and status, and its former-file reason. None
    for a line that is not a bullet or holds nothing."""
    reason = ""
    if notes.is_former(rel) and (former := notes.parse_former(raw)) is not None:
        raw, _, reason = former
    if not notes.is_bullet(raw) or notes.blank_body(raw):
        return None
    line = notes.parse_line(raw)
    body, valid_from, valid_until, kind, status = _dates(notes.fact_text(line.body), today)
    if not body:
        return None
    return line, body, valid_from, valid_until, kind, status, reason


def _fold(kept: PlannedFact, twin: PlannedFact) -> None:
    """The same words, kind and dates on the same page for the same audience: one fact, with the strongest pin of the
    two."""
    kept.lines += 1
    kept.keys.extend(twin.keys)
    if twin.confirmed:
        kept.confirmed = True
    if twin.policy == "ask":
        kept.policy = "ask"
    if _LAYER_HEAT[twin.layer] > _LAYER_HEAT[kept.layer]:
        kept.layer = twin.layer
    kept.why = kept.why or twin.why
    kept.links = tuple(dict.fromkeys((*kept.links, *twin.links)))


def _labels(conn: sqlite3.Connection) -> dict[str, str]:
    out: dict[str, str] = {}
    try:
        for uid, preferred, display, handle in conn.execute(
            "SELECT telegram_user_id, preferred_name, display_name, current_handle FROM people_identities "
            "WHERE telegram_user_id IS NOT NULL",
        ):
            out[f"person:{uid}"] = preferred or display or handle or ""
        for chat_id, title in conn.execute("SELECT chat_id, title FROM chats"):
            out[f"chat:{chat_id}"] = title or ""
    except sqlite3.Error:
        pass
    return {k: v for k, v in out.items() if v}


# A page still named by a number or a note's file name: what the move, or a page made before the name was known, gave it.
PLACEHOLDER_LABEL = re.compile(r"(?:Person|Group|DM) -?\d+|handle_\S+|-?\d+")
_NOTE_NAME_KEYS = ("preferred_name", "display_name", "name", "title")
_HANDLE_SUFFIX = re.compile(r"\s*\(@[^)]*\)\s*$")


def _note_identity(meta: dict[str, Any]) -> tuple[set[str], set[str]]:
    """The ids and handles a note's front matter says it is about (`telegram_user_id`, `chat_id`, `person_key`,
    `current_handle`, `known_handles`), lowercased handles without their @."""
    ids = {str(meta[key]) for key in ("telegram_user_id", "telegram_chat_id", "chat_id") if meta.get(key) not in (None, "", "null")}
    person_key = str(meta.get("person_key") or "")
    if person_key.startswith("uid_"):
        ids.add(person_key.removeprefix("uid_"))
    handles = {str(meta.get("current_handle") or "")}
    known = meta.get("known_handles")
    if isinstance(known, str):  # the minimal front matter reader keeps a list as its text: ["@a", "@b"]
        handles.update(re.findall(r"@?[A-Za-z0-9_]+", known))
    if person_key.startswith("handle_"):
        handles.add(person_key.removeprefix("handle_"))
    return ids, {h.lstrip("@").lower() for h in handles if h.strip("@ ")}


def _note_name(home: Path, rel: str, *, page_id: str = "", handle: str = "") -> str:
    """The name a person's or chat's note gives itself, for the page with id `page_id` (or handle `handle`): its front
    matter's `preferred_name` (then `display_name`, `name`, `title`) only when the front matter names that same id or
    handle, else its `# Name` heading (a handle after the name is dropped). A note whose front matter names someone
    else gives nothing. Empty when it has none, or only a number."""
    path = home / rel
    if not _readable(path):
        return ""
    meta, body = parse_front_matter(path.read_text(encoding="utf-8", errors="replace"))
    ids, handles = _note_identity(meta)
    matches = (page_id and page_id in ids) or (handle and handle.lower() in handles)
    if (ids or handles) and not matches:
        return ""  # the front matter is about another person or chat: nothing in this note names the page
    found = [meta.get(key) for key in _NOTE_NAME_KEYS] if matches else []
    for raw in body.split("\n"):
        if raw.strip():
            if (heading := _HEADING.match(raw)) is not None:
                found.append(_HANDLE_SUFFIX.sub("", heading.group(1) or ""))
            break
    for name in found:
        name = " ".join(str(name).split()) if isinstance(name, str) else ""
        if name and not PLACEHOLDER_LABEL.fullmatch(name):
            return name[:120]
    return ""


def _page_handle(key: str, label: str) -> str:
    """The handle a page is known by while it has no name: its label "handle_x", or "@x" that `relabel_pages` gave
    it (only when it matches the page's own key, so a name the owner typed is never taken for one)."""
    if label.startswith("handle_"):
        return label.removeprefix("handle_")
    if label.startswith("@") and key == f"named_{_slug('handle_' + label[1:])}":
        return label[1:]
    return ""


def _known_name(home: Path, kind: str, key: str, label: str, labels: dict[str, str]) -> str:
    if kind == "group":
        found = (lambda: labels.get(f"chat:{key}", ""), lambda: _note_name(home, f"memory/chats/{key}.md", page_id=key))
    elif key.isdigit():
        found = (
            lambda: labels.get(f"person:{key}", ""), lambda: _note_name(home, f"memory/people/{key}.md", page_id=key),
            lambda: _note_name(home, f"memory/chats/{key}.md", page_id=key),
        )
    elif handle := _page_handle(key, label):  # a person known by handle only: their note is named after it
        found = (lambda: _note_name(home, f"memory/people/handle_{handle}.md", handle=handle), lambda: f"@{handle}")
    else:
        return ""
    return next((name for get in found if (name := get()) and not PLACEHOLDER_LABEL.fullmatch(name)), "")


def relabel_pages(home: Path, conn: sqlite3.Connection) -> int:
    """Person and group pages still named by a number or a note's file name ("Person <id>", "Group <id>",
    "handle_x") take the name Dom knows now: the people and chats tables first, then the note's own front matter (only
    when it names the same id or handle) or heading, else `@x` for a handle. `@x` stays a placeholder, so a name
    learned later still replaces it. Any other label is left alone, so a name the owner gave stays. Runs every start
    and changes nothing Dom knows, so it is not a change unit. Returns how many changed."""
    labels = _labels(conn)
    changed = 0
    rows = conn.execute(
        "SELECT id, kind, entity_key, label FROM memory_entities WHERE kind IN ('person', 'group') "
        "AND merged_into_id IS NULL",
    ).fetchall()
    for entity_id, kind, key, label in rows:
        label, key = str(label or ""), str(key)
        if not (PLACEHOLDER_LABEL.fullmatch(label) or _page_handle(key, label)):
            continue
        if (name := _known_name(home, kind, key, label, labels)) and name != label:
            conn.execute("UPDATE memory_entities SET label = ?, updated_at = ? WHERE id = ?", (name, db.now(), entity_id))
            changed += 1
    return changed


def _kv(conn: sqlite3.Connection, key: str) -> str | None:
    try:
        row = conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
    except sqlite3.Error:
        return None
    return row[0] if row else None


def _seen_days(conn: sqlite3.Connection) -> dict[str, str]:
    """The memory doctor's first-seen day of each line, to date migrated facts (spec §3.2)."""
    try:
        state = json.loads(_kv(conn, _DOCTOR_KEY) or "{}")
    except ValueError:
        return {}
    seen = state.get("seen") if isinstance(state, dict) else None
    if not isinstance(seen, dict):
        return {}
    out = {}
    for key, day in seen.items():
        if isinstance(day, str):
            try:
                out[key] = datetime.combine(date.fromisoformat(day), datetime.min.time(), timezone.utc).isoformat()
            except ValueError:
                continue
    return out


def _staged(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    try:
        items = json.loads(_kv(conn, _STAGED_KEY) or "[]")
    except ValueError:
        return []
    return [item for item in items if isinstance(item, dict) and isinstance(item.get("text"), str)
            and item["text"].strip()] if isinstance(items, list) else []


# ---- the dry run ---------------------------------------------------------------------


REPORT_LABELS = {
    "files": "note files read",
    "files_skipped": "other entries beside the notes, not read (folders, links)",
    "lines_read": "lines read (headings and blank lines aside)",
    "headings_skipped": "headings (kept in the backup, not facts)",
    "facts": "facts",
    "always_in_mind": "  in Always in mind",
    "recalled": "  in Recalled when needed",
    "archive_only": "  in Archive only",
    "pages": "pages",
    "owner_pins": "your pinned lines",
    "owner_pins_ask": "  set so Dom asks before moving them",
    "private_total": "lines from your private notes",
    "private_owner_dm": "  kept to your DM only",
    "former_lines": "lines from former files",
    "past_plans": "plans whose date has passed (moved to Past)",
    "duplicates": "repeated lines (same page, same words, same audience: one fact)",
    "not_filed": "lines Dom couldn't place (parked in the Inbox as Not filed)",
    "import_queue": "facts waiting in the import queue (left there for the importer)",
    "dom_places": "Dom's own places (left on his life page, not your pages)",
    "lost": "lines lost",
}


def report(result: Plan) -> str:
    """Counts only, never a fact's words: safe to paste anywhere."""
    counts = result.counts()
    width = max(len(label) for label in REPORT_LABELS.values())
    return "\n".join(f"{REPORT_LABELS[key]:<{width}}  {value}" for key, value in counts.items())


def dry_run(home: Path, owner_id: int, *, today: date, hot_budget: int) -> Plan:
    """Read the notes and state.db read-only (any schema version) and plan."""
    path = home / "state.db"
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True) if path.exists() else sqlite3.connect(":memory:")
    try:
        return plan(home, conn, owner_id, today=today, hot_budget=hot_budget)
    finally:
        conn.close()


# ---- the real run --------------------------------------------------------------------


def migrated(conn: sqlite3.Connection) -> bool:
    return _kv(conn, MIGRATED_KEY) is not None


def backup(home: Path, files: list[str], stamp: str) -> tuple[Path, Path]:
    """An untouched copy of every note the migration reads: public notes under `memory/`, private ones under
    `private/` and owner-only (0600), so a backup never widens who can read a note."""
    public, private = home / BACKUP_DIR / stamp, home / PRIVATE_BACKUP_DIR / stamp
    for rel in files:
        secret = rel.startswith("private/")
        dest = (private if secret else public) / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        write_atomic(dest, (home / rel).read_bytes(), mode=0o600 if secret else 0o644)
    return public, private


def remove_backup(home: Path, stamp: str) -> None:
    for folder in (BACKUP_DIR, PRIVATE_BACKUP_DIR):
        shutil.rmtree(home / folder / stamp, ignore_errors=True)


def _write(conn: sqlite3.Connection, unit: engine.Unit, result: Plan, owner_id: int) -> set[str]:
    """Every planned fact and parked line, in `unit`. Returns the digests of the lines it moved."""
    owner_chat = str(owner_id)
    owner_page = db.owner_entity(conn, owner_id)
    pages: dict[tuple[str, str], int] = {("owner", "owner"): owner_page}

    def page_id(kind: str, key: str, label: str) -> int:
        if (kind, key) not in pages:
            pages[(kind, key)] = db.ensure_entity(
                conn, kind, key, label, owner_chat,
                telegram_user_id=int(key) if kind == "person" and key.isdigit() else None,
                telegram_chat_id=key if kind in ("group", "person") and key.lstrip("-").isdigit() else None,
            )
        return pages[(kind, key)]

    def ref_page(ref: str) -> int | None:
        kind, key = ref.split(":", 1)
        if kind == "person":
            if not key.isdigit():
                return None
            if int(key) == owner_id:
                return owner_page
            return page_id("person", key, result.labels.get(f"person:{key}") or f"Person {key}")
        return page_id(kind, key, key.replace("-", " ").capitalize())

    moved: set[str] = set()
    for fact in result.facts:
        entity_id = page_id(*fact.page)
        links = [p for ref in fact.links if (p := ref_page(ref)) is not None]
        try:
            unit.add(
                entity_id, fact.text, voice="said", source_kind="migration", layer=fact.layer, status=fact.status,
                policy=fact.policy, override=fact.override, confirmed=fact.confirmed, valid_from=fact.valid_from,
                valid_until=fact.valid_until, kind=fact.kind, links=links, created_at=fact.created_at, dedupe=False,
                excerpt=fact.file + (f" › {fact.heading}" if fact.heading else ""),
                reason=f"From {fact.file}" + (f" (pinned by Dom: {fact.why})" if fact.why else ""),
            )
        except engine.Refused:
            unit.inbox_create("unfiled", fact.text[:1000], f"Could not be filed from {fact.file}",
                              payload=json.dumps({"file": fact.file}))
        moved.update(fact.keys)
    for item in result.unfiled:
        unit.inbox_create("unfiled", item.line[:1000] or "(empty line)", item.why, payload=json.dumps({"file": item.file}))
        moved.add(item.key)
    return moved


def _set_kv(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO kv (key, value, updated_at) VALUES (?, ?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value, "
        "updated_at = excluded.updated_at",
        (key, value, db.now()),
    )


def _moved_keys(conn: sqlite3.Connection) -> set[str]:
    try:
        keys = json.loads(_kv(conn, LINES_KEY) or "[]")
    except ValueError:
        return set()
    return {k for k in keys if isinstance(k, str)} if isinstance(keys, list) else set()


def apply(conn: sqlite3.Connection, result: Plan, owner_id: int, *, stamp: str) -> int:
    """Write the plan inside the caller's transaction, as one `migration` unit. Idempotent: a migrated database is
    left alone and 0 is returned. The import queue is not touched."""
    if migrated(conn):
        return 0
    unit = engine.open_unit(conn, "migration", "Moved to layered memory",
                            reason=f"{len(result.facts)} facts from {len(result.files)} note files")
    moved = _write(conn, unit, result, owner_id)
    _set_kv(conn, MIGRATED_KEY, stamp)
    _set_kv(conn, LINES_KEY, json.dumps(sorted(moved)))
    return unit.id


def catch_up(home: Path, conn: sqlite3.Connection, owner_id: int, *, today: date, hot_budget: int) -> int:
    """Lines written to the notes since the move (layered memory switched off for a while, or an edit by hand),
    each moved once, as one `migration` unit. A line moved before is never moved again, so a fact the owner forgot
    or changed since stays as he left it. Returns how many facts and parked lines it moved."""
    if not migrated(conn):
        return 0
    done = _moved_keys(conn)
    result = plan(home, conn, owner_id, today=today, hot_budget=hot_budget)
    result.facts = [f for f in result.facts if not done.intersection(f.keys)]
    result.unfiled = [u for u in result.unfiled if u.key not in done]
    count = len(result.facts) + len(result.unfiled)
    if not count:
        return 0
    unit = engine.open_unit(conn, "migration", "Moved notes written since the move",
                            reason=f"{count} lines written to the notes after the move")
    done |= _write(conn, unit, result, owner_id)
    _set_kv(conn, LINES_KEY, json.dumps(sorted(done)))
    return count


DOM_PLACES_LABEL = "Dom's own places moved to his life page"
DOM_PLACE_REASON = "Dom's own place: its note stays on his life page, not your pages"


# Lines the move filed on a page and nothing touched since: no later change, no chat said them again, no Inbox card
# or newer fact points at them. Anything else is the owner's memory now, so it stays (and keeps its page).
_UNTOUCHED_MOVED = (
    "SELECT f.id FROM memory_facts f WHERE f.about_entity_id = ? AND f.source_kind = 'migration' "
    "AND NOT EXISTS (SELECT 1 FROM memory_events e JOIN memory_change_units u ON u.id = e.unit_id "
    "  WHERE e.fact_id = f.id AND u.actor != 'migration') "
    "AND NOT EXISTS (SELECT 1 FROM memory_fact_sources s WHERE s.fact_id = f.id AND s.message_id IS NOT NULL) "
    "AND NOT EXISTS (SELECT 1 FROM memory_inbox i WHERE i.target_fact_id = f.id) "
    "AND NOT EXISTS (SELECT 1 FROM memory_facts g WHERE g.superseded_by_fact_id = f.id) "
    "ORDER BY f.id"
)


def _kept_by_owner(conn: sqlite3.Connection, page: int) -> bool:
    """The owner undid an earlier move of this page: it stays theirs, so upkeep never moves it again."""
    return conn.execute(
        "SELECT 1 FROM memory_events e JOIN memory_change_units u ON u.id = e.unit_id "
        "WHERE u.label = ? AND e.undone_by_unit_id IS NOT NULL "
        "AND (e.entity_id = ? OR json_extract(e.before_json, '$.about_entity_id') = ?) LIMIT 1",
        (DOM_PLACES_LABEL, page, page),
    ).fetchone() is not None


def move_dom_places(conn: sqlite3.Connection, own: frozenset[str]) -> int:
    """Dom's own places that an earlier move filed as the owner's pages, before it knew better (owner decision F):
    the lines that came from each place's note leave the owner's pages (the note still holds them, on Dom's life
    page), facts elsewhere stop linking to it, Inbox cards for lines of its note close, and the page goes once nothing
    else is on it. A fact a chat or the owner put on the page since, or a moved line someone touched since, is the
    owner's memory, so it and its page stay; so does a page whose earlier move the owner undid. One `doctor` unit, undone whole from Recent changes. Returns how many pages it touched."""
    if not own:
        return 0
    marks = ", ".join("?" for _ in own)
    pages = [row[0] for row in conn.execute(
        f"SELECT id FROM memory_entities WHERE kind = 'place' AND merged_into_id IS NULL AND entity_key IN ({marks}) "
        "ORDER BY id", tuple(own),
    )]
    if not pages:
        return 0
    unit = engine.open_unit(conn, "doctor", DOM_PLACES_LABEL, reason=DOM_PLACE_REASON)
    touched = 0
    for page in pages:
        entity = db.entity_row(conn, page)
        assert entity is not None
        note = f"memory/places/{entity['entity_key']}"
        logged = unit.seq
        if _kept_by_owner(conn, page):
            continue
        for (fact_id,) in conn.execute(_UNTOUCHED_MOVED, (page,)).fetchall():
            unit.drop(fact_id, summary=f"Moved to Dom's life page ({entity['label']}): {{text}}", reason=DOM_PLACE_REASON)
        for (fact_id,) in conn.execute(
            "SELECT fact_id FROM memory_fact_links WHERE entity_id = ? ORDER BY fact_id", (page,),
        ).fetchall():
            unit.unlink(fact_id, page, reason=DOM_PLACE_REASON)
        for (card,) in conn.execute(  # prose lines of the place's own note, parked by the move
            "SELECT id FROM memory_inbox WHERE kind = 'unfiled' AND state IN ('needs_owner', 'waiting', 'refused') "
            "AND json_extract(payload_json, '$.file') IN (?, ?) ORDER BY id", (f"{note}.md", f"{note}.former.md"),
        ).fetchall():
            unit.inbox_resolve(card, "dismissed", reason=DOM_PLACE_REASON)
        if not engine.page_in_use(conn, page):
            unit.drop_page(page, summary="Moved to Dom's life page: {label}", reason=DOM_PLACE_REASON)
        touched += unit.seq > logged
    engine.drop_if_empty(unit)
    return touched


FRONT_MATTER_DONE = "memory:front_matter_dismissed"  # kv: the clean-up ran once; an undo of it is the owner's choice
FRONT_MATTER_LABEL = "Note header lines taken out of the Inbox"
FRONT_MATTER_REASON = "A note's header (its front matter) only says whose note it is: nothing to remember"


def dismiss_front_matter(home: Path, conn: sqlite3.Connection) -> int:
    """Inbox cards an earlier move parked for the header lines of a note (its YAML front matter: `---`,
    `telegram_user_id: null`), before it skipped them. A card closes only when its words are exactly a header line of
    the note it came from, as that note reads now; anything else stays for the owner. One `doctor` unit, undone whole
    from Recent changes. It runs once (`FRONT_MATTER_DONE`), so a later start never closes cards the owner brought back
    with an undo. Returns how many closed."""
    if _kv(conn, FRONT_MATTER_DONE) is not None:
        return 0
    _set_kv(conn, FRONT_MATTER_DONE, db.now())
    cards = conn.execute(
        "SELECT id, proposed_text, json_extract(payload_json, '$.file') FROM memory_inbox WHERE kind = 'unfiled' "
        "AND state IN ('needs_owner', 'waiting', 'refused') AND json_extract(payload_json, '$.file') IS NOT NULL "
        "ORDER BY id",
    ).fetchall()
    headers: dict[str, set[str]] = {}
    unit, closed = None, 0
    for card, text, rel in cards:
        rel = str(rel)
        if rel not in headers:
            headers[rel] = _front_matter_lines(home, rel)
        if text.strip() in headers[rel]:
            unit = unit or engine.open_unit(conn, "doctor", FRONT_MATTER_LABEL, reason=FRONT_MATTER_REASON)
            unit.inbox_resolve(card, "dismissed", reason=FRONT_MATTER_REASON)
            closed += 1
    return closed


def _front_matter_lines(home: Path, rel: str) -> set[str]:
    """The words a move before the fix parked for each line of `rel`'s front matter (`parse_front_matter`'s fences
    included), in each form `plan` gave them; empty when the note has none or can't be read."""
    root = home.resolve()
    path = (root / rel).resolve()
    try:
        if not path.is_relative_to(root) or not path.is_file():
            return set()
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return set()
    if not text.startswith("---\n"):
        return set()
    head, sep, _ = text[4:].partition("\n---")
    if not sep:
        return set()
    lines = {"---"}
    for raw in head.split("\n"):
        if raw.strip():
            lines |= {raw.strip(), notes.strip_meta(raw).strip(), db.normalise_text(notes.strip_meta(raw))}
    return lines


class Blocked(ValueError):
    """A note still waits for the owner's look (a change Dom couldn't finish safely): the move waits too."""


def settle(home: Path) -> None:
    """Finish every interrupted note change first; refuse while one waits for the owner's look."""
    notes_home = Home(home, allow_private=True)
    notes_home.settle_changes()
    if waiting := notes_home.notes_needing_look():
        raise Blocked("these notes wait for your look in the dashboard first: " + ", ".join(waiting))


def run(home: Path, store: Any, owner_id: int, *, today: date, hot_budget: int) -> dict[str, Any]:
    """Back up, then migrate, once. Synchronous: callers hold the store's lock or run it from the CLI with Dom
    stopped. Returns the plan's counts and where the backups went ({} when already migrated). Raises `Blocked`
    while a note waits for the owner's look."""
    conn = store._conn
    if migrated(conn):
        return {}
    settle(home)
    result = plan(home, conn, owner_id, today=today, hot_budget=hot_budget)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    try:
        public, private = backup(home, result.files, stamp)
        with store._tx() as tx:
            apply(tx, result, owner_id, stamp=stamp)
    except BaseException:
        remove_backup(home, stamp)
        raise
    return {**result.counts(), "backup": str(public.relative_to(home)), "private_backup": str(private.relative_to(home))}


# ---- Forget reaches the old notes too ---------------------------------------------------------


def wordings_for(conn: sqlite3.Connection, fact_id: int) -> set[str]:
    """Every wording a fact has had, read before Forget deletes it, for `scrub_notes`."""
    fact = db.fact_row(conn, fact_id)
    return engine._wordings(conn, fact) if fact is not None else set()


def scrub_notes(home: Path, wordings: set[str], *, today: date | None = None) -> int:
    """Remove from the old note files, their former files and the move's backups every line that moved as one of
    `wordings` (M6: a forgotten fact is gone everywhere, not only from the tables). Returns how many lines went.
    Other lines, and each file's permissions, are kept."""
    wanted = {db.normalise_text(w).casefold() for w in wordings if w}
    if not wanted:
        return 0
    today = today or date.today()
    files, _ = legacy_files(home)
    targets = [(home / rel, rel) for rel in files]
    for folder in (BACKUP_DIR, PRIVATE_BACKUP_DIR):
        base = home / folder
        if base.is_dir() and not base.is_symlink():
            for path in sorted(base.rglob("*.md")):
                if _readable(path):
                    parts = path.relative_to(base).parts
                    targets.append((path, "/".join(parts[1:])))
    removed = 0
    with _MEMORY_WRITE_LOCK:
        for path, rel in targets:
            text = path.read_text(encoding="utf-8", errors="replace")
            kept = []
            for raw in text.split("\n"):
                parsed = _parse(rel, raw, today)
                if parsed is not None and db.normalise_text(parsed[1]).casefold() in wanted:
                    removed += 1
                    continue
                kept.append(raw)
            if len(kept) != len(text.split("\n")):
                write_atomic(path, "\n".join(kept).encode("utf-8"), mode=stat_mode(path))
    return removed


def stat_mode(path: Path) -> int:
    return os.stat(path).st_mode & 0o777
