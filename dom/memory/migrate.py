"""The one-time move from the Markdown notes to layered memory (spec §3): lossless, idempotent, inspectable.

`plan` reads the notes and the old import queue and decides where every line goes, changing nothing; the dry run
prints its counts. `apply` writes the plan in one transaction as one `migration` change unit and marks the database
migrated, so a restart never runs it twice. Before it writes, `backup` copies every note file it reads, untouched,
into `memory/_pre_redesign_backup/<stamp>/`. The note files themselves are left exactly as they were.

Nothing is dropped: a line that is not a bullet is parked in the Inbox as "Not filed", a line that overflowed a note
(`archived`) comes back as current, and an old replaced or expired line comes back as Archive only.

Where lines go and who sees them (spec §3.2):

| Note | Page | Layer | Who sees it |
|---|---|---|---|
| `private/USER.md` | You | Always in mind | Only your DM |
| `private/NOTES.md` | You | Always in mind while the budget allows, then Recalled | Only your DM |
| `memory/MEMORY.md` | Shared notes (Dom's "About Dom" lines go to his own page) | Always in mind | Anywhere, or its chat |
| `memory/people/<id>.md` | that person | Recalled (Always in mind when pinned) | its tag, untagged is Anywhere |
| `memory/chats/<id>.md` | that group (a DM's: that person) | Recalled (pinned: Always in mind) | that chat |
| `memory/places|projects|goals/*.md` | that place, project or goal | Recalled (pinned: Always in mind) | its tag, untagged is Only your DM |
"""

from __future__ import annotations

import json
import re
import shutil
import sqlite3
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from dom import notes
from dom.fsutil import write_atomic
from dom.memory import db, engine
from dom.memory import visibility as vis

MIGRATED_KEY = "memory:migrated_v2"
BACKUP_DIR = "memory/_pre_redesign_backup"
GENERAL_TOPIC = ("topic", "general", "Shared notes")
SHARED_HOT_TOKENS = 800  # spec §11.2: about 800 tokens of Always in mind are shared by every chat
_ENTITY_DIRS = {"places": "place", "projects": "project", "goals": "goal"}
_AS_OF = re.compile(r"\s*\(as of ([^)]*)\)", re.IGNORECASE)
_UNTIL = re.compile(r"\s*\(until (\d{4}-\d{2}-\d{2})\)")
_ISO_MONTH = re.compile(r"^\d{4}-\d{2}(?:-\d{2})?$")
_HEADING = re.compile(r"^\s{0,3}#{1,6}\s*(.*)$")
_ABOUT_DOM = re.compile(r"^about dom\b", re.IGNORECASE)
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


@dataclass
class Plan:
    facts: list[PlannedFact] = field(default_factory=list)
    unfiled: list[tuple[str, str]] = field(default_factory=list)  # (file, line)
    reflections: list[tuple[str, str]] = field(default_factory=list)  # (file, text)
    imports: list[dict[str, Any]] = field(default_factory=list)
    files: list[str] = field(default_factory=list)
    lines_in: int = 0  # bullets and prose lines read (headings and blank lines aside)
    headings: int = 0
    labels: dict[str, str] = field(default_factory=dict)  # "person:<id>" or "chat:<id>" -> its name

    def counts(self) -> dict[str, Any]:
        layers = Counter(f.layer for f in self.facts)
        pages = {f.page[:2] for f in self.facts}
        return {
            "files": len(self.files),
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
            "former_lines": sum(1 for f in self.facts if notes.is_former(f.file)),
            "past_plans": sum(1 for f in self.facts if f.status == "past"),
            "not_filed": len(self.unfiled),
            "dom_own": len(self.reflections),
            "import_queue": len(self.imports),
            "lost": self.lines_in - len(self.facts) - len(self.unfiled) - len(self.reflections),
        }


def tokens(text: str) -> int:
    """A rough token count (about four characters each, plus the line's own marks): what the budget measures."""
    return (len(text) + 3) // 4 + 3


# ---- reading the notes --------------------------------------------------------------


def legacy_files(home: Path) -> list[str]:
    """Every note file the migration reads, as home-relative paths, live notes before their former files."""
    found: list[str] = []
    for rel in ("private/USER.md", "private/NOTES.md", "memory/MEMORY.md"):
        found.append(rel)
    for folder in ("people", "chats", *_ENTITY_DIRS):
        base = home / "memory" / folder
        if base.is_dir() and not base.is_symlink():
            found.extend(
                f"memory/{folder}/{p.name}" for p in sorted(base.glob("*.md"))
                if p.is_file() and not p.is_symlink() and not notes.is_former(p.name)
            )
    with_former = []
    for rel in found:
        with_former.append(rel)
        with_former.append(notes.former_rel(rel))
    return [rel for rel in with_former if _readable(home / rel)]


def _readable(path: Path) -> bool:
    return path.is_file() and not path.is_symlink()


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
        return ("person", f"named_{_slug(stem)}", stem)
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


def _audience(rel: str, source: str | None, page_kind: str) -> str:
    """Who saw a line before the move, kept exactly (spec §3.2)."""
    live = notes.live_rel(rel)
    if live.startswith("private/"):
        return vis.OWNER_DM
    if live.startswith("memory/chats/"):
        return vis.chat(live.split("/")[2].removesuffix(".md"))
    if source is not None and source != notes.ANY:
        return vis.chat(source)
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
    if match := _UNTIL.search(body):
        valid_until = match.group(1)
        body = body[:match.start()] + body[match.end():]
    kind = "plan" if valid_until else "fact"
    status = "current"
    if valid_until:
        try:
            if date.fromisoformat(valid_until) < today:
                status = "past"
        except ValueError:
            valid_until, kind = None, "fact"
    return " ".join(body.split()), valid_from, valid_until, kind, status


def _entity_refs(line: notes.Line) -> tuple[str, ...]:
    return tuple(ref for ref in line.entities if ref.split(":", 1)[0] in ("person", "place", "project", "goal"))


def plan(home: Path, conn: sqlite3.Connection, owner_id: int, *, today: date, hot_budget: int) -> Plan:
    """Where every note line goes. Reads only."""
    out = Plan()
    labels = out.labels = _labels(conn)
    seen = _seen_days(conn)
    hot_used = {"owner": 0, "shared": 0}
    for rel in legacy_files(home):
        page = _page_for(rel, owner_id, labels)
        if page is None:
            continue
        out.files.append(rel)
        text = (home / rel).read_text(encoding="utf-8", errors="replace")
        former_file = notes.is_former(rel)
        heading = ""
        for raw in text.split("\n"):
            if not raw.strip():
                continue
            if match := _HEADING.match(raw):
                out.headings += 1
                heading = match.group(1).strip()
                continue
            out.lines_in += 1
            reason = ""
            if former_file:
                parsed = notes.parse_former(raw)
                if parsed is not None:
                    raw, _, reason = parsed
            if not notes.is_bullet(raw) or notes.blank_body(raw):
                if notes.blank_body(raw) and notes.is_bullet(raw):
                    out.lines_in -= 1  # an empty bullet holds nothing
                    continue
                out.unfiled.append((rel, notes.strip_meta(raw).strip()))
                continue
            line = notes.parse_line(raw)
            body, valid_from, valid_until, kind, status = _dates(notes.fact_text(line.body), today)
            if not body:
                out.unfiled.append((rel, raw.strip()))
                continue
            if notes.live_rel(rel) == "memory/MEMORY.md" and _ABOUT_DOM.match(heading):
                out.reflections.append((rel, body))
                continue
            fact = PlannedFact(
                page=page, text=body, file=rel, layer="warm", status=status, kind=kind, valid_from=valid_from,
                valid_until=valid_until, override=_audience(rel, line.source, page[0]), links=_entity_refs(line),
                created_at=seen.get(notes.seen_key(notes.live_rel(rel), notes.fact_text(raw))),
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
                out.facts.append(fact)
                continue
            if fact.status == "past":
                out.facts.append(fact)
                continue
            live = notes.live_rel(rel)
            if line.core is not None or live == "private/USER.md":
                fact.layer = "hot"
            elif live == "private/NOTES.md":
                if hot_used["owner"] + tokens(body) <= hot_budget:
                    fact.layer = "hot"
            elif live == "memory/MEMORY.md":
                if fact.override != vis.ANY or hot_used["shared"] + tokens(body) <= SHARED_HOT_TOKENS:
                    fact.layer = "hot"
            if fact.layer == "hot":
                hot_used["shared" if fact.override == vis.ANY else "owner"] += tokens(body)
            out.facts.append(fact)
    out.imports = _staged(conn)
    return out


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
    "not_filed": "lines that are not bullets (parked in the Inbox as Not filed)",
    "dom_own": "lines about Dom himself (moved to his own page)",
    "import_queue": "facts waiting in the import queue (moved to the Inbox)",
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


def backup(home: Path, files: list[str], stamp: str) -> Path:
    """An untouched copy of every note the migration reads. Private notes stay owner-only (0600)."""
    target = home / BACKUP_DIR / stamp
    for rel in files:
        dest = target / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        write_atomic(dest, (home / rel).read_bytes(), mode=0o600 if rel.startswith("private/") else 0o644)
    return target


def apply(conn: sqlite3.Connection, result: Plan, owner_id: int, *, stamp: str) -> int:
    """Write the plan inside the caller's transaction, as one `migration` unit. Idempotent: a migrated database is
    left alone and 0 is returned."""
    if migrated(conn):
        return 0
    owner_chat = str(owner_id)
    unit = engine.open_unit(conn, "migration", "Moved to layered memory",
                            reason=f"{len(result.facts)} facts from {len(result.files)} note files")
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
            if int(key) == owner_id:
                return owner_page
            return page_id("person", key, result.labels.get(f"person:{key}") or f"Person {key}")
        return page_id(kind, key, key.replace("-", " ").capitalize())

    for fact in result.facts:
        entity_id = page_id(*fact.page)
        links = [p for ref in fact.links if (p := ref_page(ref)) is not None]
        try:
            unit.add(
                entity_id, fact.text, voice="said", source_kind="migration", layer=fact.layer, status=fact.status,
                policy=fact.policy, override=fact.override, confirmed=fact.confirmed, valid_from=fact.valid_from,
                valid_until=fact.valid_until, kind=fact.kind, excerpt=fact.file, links=links,
                created_at=fact.created_at, reason=f"From {fact.file}" + (f" (pinned by Dom: {fact.why})" if fact.why else ""),
            )
        except engine.Refused:
            unit.inbox_create("unfiled", fact.text[:1000], f"Could not be filed from {fact.file}",
                              payload=json.dumps({"file": fact.file}))
    for rel, line in result.unfiled:
        unit.inbox_create("unfiled", line[:1000] or "(empty line)",
                          f"This line in {rel} isn't a list item, so Dom couldn't tell what it is",
                          payload=json.dumps({"file": rel}))
    for rel, text in result.reflections:
        conn.execute(
            "INSERT INTO dom_reflections (text, journal_file, journal_date, created_at) VALUES (?, ?, '', ?)",
            (text, rel, db.now()),
        )
    for item in result.imports:
        disputed = "disputed" in item
        unit.inbox_create(
            "disputed" if disputed else "import_fact", item["text"].strip()[:1000],
            str(item.get("reason") or ("Dom's note may already hold this" if disputed else "Waiting to be filed")),
            state="needs_owner" if disputed or int(item.get("attempts") or 0) >= 3 else "waiting",
            import_batch_id=str(item.get("source") or "import:other"),
            attempts=int(item.get("attempts") or 0), errors=int(item.get("errors") or 0),
            retry_at=item.get("retry_at") if isinstance(item.get("retry_at"), str) else None,
            payload=json.dumps({"legacy": True, "staged_at": item.get("staged_at", ""),
                                "disputed_line": item.get("disputed", "")}),
        )
    conn.execute(
        "INSERT INTO kv (key, value, updated_at) VALUES (?, ?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value, "
        "updated_at = excluded.updated_at",
        (MIGRATED_KEY, stamp, db.now()),
    )
    if result.imports:  # the queue now lives in the Inbox; the old organizer is off in layered mode
        conn.execute("UPDATE kv SET value = '[]', updated_at = ? WHERE key = ?", (db.now(), _STAGED_KEY))
    return unit.id


def run(home: Path, store: Any, owner_id: int, *, today: date, hot_budget: int) -> dict[str, Any]:
    """Back up, then migrate, once. Synchronous: callers hold the store's lock or run it from the CLI with Dom
    stopped. Returns the plan's counts and where the backup went ({} when already migrated)."""
    conn = store._conn
    if migrated(conn):
        return {}
    result = plan(home, conn, owner_id, today=today, hot_budget=hot_budget)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    folder = backup(home, result.files, stamp)
    with store._tx() as tx:
        apply(tx, result, owner_id, stamp=stamp)
    return {**result.counts(), "backup": str(folder.relative_to(home))}


def remove_backup(home: Path, stamp: str) -> None:
    shutil.rmtree(home / BACKUP_DIR / stamp, ignore_errors=True)
