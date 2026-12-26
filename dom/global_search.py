"""One search over everything the owner can open: chats (FTS5), memory files, briefs, reminders, desktop tasks, skills
and plugins. The dashboard's search box and Dom's `search` tool (owner DM only) both call it.

Privacy: the owner's DM shows in full. A message from any other chat is cut to a one-line preview here, so no caller
can pass more than the page shows. Dom's per-chat `search_history` never comes through this module.

The owner's private drafts (dom/artifacts.py) are the dashboard's alone, by title: `search_artifacts`, apart from
`search_all`, which Dom's tool calls too.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from datetime import date, datetime, timezone

from dom import artifacts, briefs, discretion, notes, skills
from dom.home import Home, _split_journal
from dom.knowledge import LAYERED_FILE, KnowledgeIndex
from dom.memory import migrate
from dom.models import media_label
from dom.notice import one_line
from dom.store import Store
from dom.store.store import recency_weight

KINDS = ("chat", "memory", "brief", "reminder", "task", "skill", "plugin")
PER_KIND = 8
PREVIEW = 120
SNIPPET = 160
FIRST_MAX = 2000  # a single line longer than this is skipped rather than flooding the context
WHOLE = 1200  # whole note lines one memory hit may carry to Dom (the first matching line always comes whole)
MAX_FILE = 256 * 1024
MAX_QUERY = 200


@dataclass(frozen=True)
class Hit:
    kind: str
    title: str  # what the hit is: a chat's title, a file, a skill name
    text: str  # the matching line, with a little around it
    ref: str  # chat id, file path, filename, name or id: what the page opens
    at: str = ""
    full: bool = True  # False: a one-line preview of another chat's message
    score: float | None = None  # a meaning-search hit's blended score, best 1 (None where there is no such score)
    match: str = ""  # that score as a label: strong, good or weak


def _line(role: str, media_json: str | None, text: str) -> str:
    """A message from a chat that isn't the owner's DM: media Dom made shows only its kind, as on Talk, Chats and
    Home; anything else is one short line."""
    return media_label(role, media_json) or one_line(text, PREVIEW)


def _tokens(query: str) -> list[str]:
    return [token.lower() for token in query.split()[:8] if token]


def _matches(tokens: list[str], *fields: str) -> bool:
    haystack = " ".join(fields).lower()
    return bool(tokens) and all(token in haystack for token in tokens)


def snippet(text: str, tokens: list[str]) -> str:
    """The text around the first matching token, as one line."""
    flat = " ".join((text or "").split())
    lower = flat.lower()
    start = min((i for token in tokens if (i := lower.find(token)) >= 0), default=0)
    start = max(0, start - SNIPPET // 3)
    piece = flat[start:start + SNIPPET]
    return ("…" if start else "") + piece + ("…" if start + SNIPPET < len(flat) else "")


def whole_lines(text: str, tokens: list[str]) -> str:
    """The note lines that match, each one whole: the lines holding the most query words first, in the note's order,
    as many as fit WHOLE. Dom quotes these when he edits a note, so a line is never cut: a cut one, copied back into
    an edit, cuts the note."""
    lines = [line.rstrip() for line in (text or "").splitlines() if line.strip()]
    scored = [(sum(token in line.lower() for token in tokens), number) for number, line in enumerate(lines)]
    matching = [item for item in scored if item[0]] or scored  # only the file's name matched: its first lines
    picked: list[int] = []
    size = 0
    for _, number in sorted(matching, key=lambda item: (-item[0], item[1])):
        if (picked or len(lines[number]) > FIRST_MAX) and size + len(lines[number]) > WHOLE:
            continue
        picked.append(number)
        size += len(lines[number])
    shown = "\n".join(lines[number] for number in sorted(picked))
    return f"{shown}\n[more matching lines not shown]" if len(picked) < len(matching) else shown


def _memory_paths(home: Path) -> list[str]:
    found = ["SOUL.md"]
    for folder in (
        "memory", "memory/people", "memory/chats", "memory/places", "memory/projects", "memory/goals", "private",
    ):
        base = home / folder
        if base.is_dir() and not base.is_symlink():
            found.extend(f"{folder}/{p.name}" for p in sorted(base.glob("*.md")) if p.is_file() and not p.is_symlink())
    return [rel for rel in found if (home / rel).is_file()]


def _search_memory(
    home: Home, tokens: list[str], excerpt: Callable[[str, list[str]], str], layered: bool = False,
) -> list[Hit]:
    """Note hits. With layered memory on, the notes the move read are frozen copies of what its pages now hold, so
    they are left out; Dom's own files (soul, WORLD.md, INTERESTS.md, journal) stay."""
    private = home.scoped(allow_private=True)
    moved = set(migrate.legacy_files(private.root)[0]) if layered else set()
    hits = []
    for rel in _memory_paths(private.root):
        if rel in moved:
            continue
        try:
            text = notes.strip_tags(private.read_memory_file(rel)[:MAX_FILE])  # source and core marks are not memory
        except (OSError, ValueError):
            continue
        if _matches(tokens, rel, text):
            hits.append(Hit("memory", rel, excerpt(text, tokens), rel))
    return hits


def _search_archive(
    home: Home, tokens: list[str], keep_days: frozenset[str], excerpt: Callable[[str, list[str]], str],
) -> list[Hit]:
    """Journal archive hits, one per matching entry (and per summary block), newest first. Both archives are
    owner-only: this module is, and the private one needs the private scope. Entries from a day a core memory was
    pinned do not fade in the order."""
    today = datetime.now(timezone.utc).date()
    scored: list[tuple[float, str, Hit]] = []
    for private in (False, True):
        for rel in home.journal_archive_files(private):
            try:
                preamble, entries = _split_journal(home.read(rel)[:MAX_FILE])
            except (OSError, ValueError):
                continue
            if _matches(tokens, preamble):
                scored.append((2.0, rel, Hit("memory", rel, excerpt(preamble, tokens), rel)))  # summaries first
            for entry in entries:
                if not _matches(tokens, entry):
                    continue
                day = entry.splitlines()[0][3:13]
                try:
                    weight = 1.0 if day in keep_days else recency_weight((today - date.fromisoformat(day)).days)
                except ValueError:
                    weight = 0.5
                scored.append((weight, day, Hit("memory", f"{rel} · {day}", excerpt(entry, tokens), rel, day)))
    scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return [hit for _, _, hit in scored]


def _search_files(
    home: Home, tokens: list[str], keep_days: frozenset[str] | None, whole: bool, layered: bool,
) -> tuple[list[Hit], list[Hit], list[Hit]]:
    excerpt = whole_lines if whole else snippet
    found_briefs = [
        Hit("brief", item.title, snippet(item.markdown, tokens), item.filename)
        for item in briefs.list_briefs(home) if _matches(tokens, item.markdown)
    ]
    found_skills = [
        Hit("skill", str(item["name"]), snippet(f"{item['description']} {item['body']}", tokens), str(item["name"]))
        for item in skills.skills_inventory(home) if _matches(tokens, str(item["name"]), str(item["description"]), str(item["body"]))
    ]
    if keep_days is None:
        return [], found_briefs, found_skills
    memory = [
        *_search_memory(home, tokens, excerpt, layered),
        *_search_archive(home.scoped(allow_private=True), tokens, keep_days, snippet),  # never edit targets
    ]
    return memory, found_briefs, found_skills


FACT_REF = "page:"  # a layered fact's ref: `page:<page id>:<fact id>` (a file path never starts with it)


def fact_ref(page_id: int, fact_id: int) -> str:
    return f"{FACT_REF}{page_id}:{fact_id}"


async def _fact_pages(store: Store, indexed: list) -> dict[int, tuple[int, str]]:
    from dom.memory import dashboard

    ids = sorted({hit.memory_fact_id for hit in indexed if hit.file == LAYERED_FILE and hit.memory_fact_id is not None})
    return await store.pac_read(dashboard.fact_pages, ids) if ids else {}


async def search_all(
    store: Store, home: Home, query: str, chat_titles: dict[str, str] | None = None, *,
    mode: str = "keyword", knowledge: KnowledgeIndex | None = None, whole_notes: bool = False, layered: bool = False,
    discreet: bool = False,
) -> dict[str, list[Hit]]:
    """Hits by kind (every kind present, maybe empty), at most PER_KIND each. Owner-only: callers check that first.
    `whole_notes` (Dom's own search) gives memory hits as whole note lines rather than the page's short snippets.
    `layered`: layered memory is on and the notes have moved (`dom.memory.service.ready`), so the moved notes stay out
    (owner decision E). `discreet` (Dom's own search, never the page): another chat's messages come without what
    someone there asked to keep back (dom.discretion)."""
    query = " ".join(query.split())[:MAX_QUERY]
    tokens = _tokens(query)
    result: dict[str, list[Hit]] = {kind: [] for kind in KINDS}
    owner = store.owner_id
    if not tokens or owner is None:
        return result
    titles = chat_titles or {}
    now = datetime.now(timezone.utc)

    async def left(chat_id: str, message_id: int | None, at: str) -> str | None:
        """What is left of another chat's message, or None when it reads as written."""
        if not discreet or message_id is None or chat_id == str(owner):
            return None
        return (await discretion.withheld_in(store, int(chat_id), [at], now)).get(message_id)

    # Meaning and entity searches take chat and memory hits solely from the index. It handles its own
    # keyword fallback. Briefs and skills still come from files in every mode.
    keep_days = None
    if knowledge is None or mode == "keyword":
        keep_days = await asyncio.to_thread(home.scoped(allow_private=True).core_days)
        for row in await store.search_chat_history(query, str(owner), PER_KIND, keep_days):
            chat_id = str(row["chat_id"])
            mine = chat_id == str(owner)
            text = row["text"] or ""
            if (kept := await left(chat_id, row["id"], row["created_at"])) is not None:
                if not kept:
                    continue
                text, row = kept, {**row, "media_json": None}
            result["chat"].append(Hit(
                "chat", "Your DM" if mine else titles.get(chat_id, chat_id),
                text if mine else _line(row["role"], row["media_json"], text), chat_id, row["created_at"], full=mine,
            ))

    memory, found_briefs, found_skills = await asyncio.to_thread(_search_files, home, tokens, keep_days, whole_notes, layered)
    result["memory"] = memory

    if knowledge is not None:
        indexed = await knowledge.search(query, requester_chat_id=owner, owner=True, mode=mode, limit=PER_KIND * 2)
        seen = {(hit.kind, hit.ref, hit.text, hit.at) for hit in (*result["chat"], *result["memory"])}
        media = await store.message_media([
            hit.message_id for hit in indexed
            if hit.message_id is not None and hit.source_chat is not None and hit.source_chat != str(owner)
        ])
        pages = await _fact_pages(store, indexed) if layered else {}
        for hit in indexed:
            # Only a meaning search's blended score means the same from one search to the next.
            scored = {"score": round(hit.score, 3), "match": hit.match} if mode == "meaning" else {}
            if hit.file == LAYERED_FILE:  # a layered fact: shown under its page, never the index's own file name
                if (page := pages.get(hit.memory_fact_id)) is None:
                    continue  # gone since the index refreshed, or layered memory is off
                text = hit.text if whole_notes else one_line(hit.text, SNIPPET)
                item = Hit("memory", page[1], text, fact_ref(page[0], hit.memory_fact_id), hit.at, **scored)
            elif hit.file:
                text = hit.text if whole_notes else one_line(hit.text, SNIPPET)
                item = Hit("memory", hit.file, text, hit.file, hit.at, **scored)
            elif hit.source_chat is not None:
                mine = hit.source_chat == str(owner)
                kept = await left(hit.source_chat, hit.message_id, hit.at)
                if kept == "":
                    continue
                said = media.get(hit.message_id, ("", None)) if kept is None else ("", None)
                item = Hit(
                    "chat", "Your DM" if mine else titles.get(hit.source_chat, hit.source_chat),
                    hit.text if mine else _line(*said, hit.text if kept is None else kept),
                    hit.source_chat, hit.at, full=mine, **scored,
                )
            else:
                continue
            key = (item.kind, item.ref, item.text, item.at)
            if key not in seen:
                result[item.kind].append(item)
                seen.add(key)
    result["brief"], result["skill"] = found_briefs, found_skills

    result["reminder"] = [
        Hit("reminder", one_line(row["text"], 80), row["text"], row["public_id"], row["due_at"])
        for row in await store.list_reminders(owner, limit=200) if _matches(tokens, row["text"])
    ]
    result["task"] = [
        Hit("task", one_line(row["brief"], 80), snippet(f"{row['brief']} {row.get('result') or ''}", tokens), row["public_id"], row["created_at"])
        for row in await store.desktop_tasks(owner, limit=200) if _matches(tokens, row["brief"], row.get("result") or "")
    ]
    for row in await store.list_plugins():
        description = ""
        try:
            description = str(json.loads(row["manifest_json"]).get("description") or "")
        except (ValueError, AttributeError):
            pass
        if _matches(tokens, row["name"], description):
            result["plugin"].append(Hit("plugin", row["name"], one_line(description, SNIPPET), row["name"]))

    return {kind: hits[:PER_KIND] for kind, hits in result.items()}


async def search_artifacts(store: Store, owner_id: int, query: str) -> list[Hit]:
    """The owner's private drafts whose title holds every word, last saved first, at most PER_KIND. For the dashboard
    only: Dom opens a draft through his `artifact` tool, which keeps to the draft's own chat or thread and needs a
    fresh request, so his search doesn't list them. Reads the Library's own list, which holds no bodies."""
    tokens = _tokens(" ".join(query.split())[:MAX_QUERY])
    if not tokens:
        return []
    return [
        Hit("artifact", row["title"], _draft_kind(row), row["id"], row["created_at"])
        for row in await artifacts.listing(store, owner_id) if _matches(tokens, row["title"])
    ][:PER_KIND]


def _draft_kind(row: dict) -> str:
    if row["kind"] == "markdown":
        return "Markdown document"
    return f"Code draft · {row['language']}" if row["language"] else "Code draft"


# Every kind the dashboard shows, in its order.
LABELS = {
    "chat": "Chats", "memory": "Memory", "brief": "Briefs", "artifact": "Artifacts", "reminder": "Reminders",
    "task": "Desktop tasks", "skill": "Skills", "plugin": "Plugins",
}
