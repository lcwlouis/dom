"""Owner-DM-only memory self-edit proposals (opt-in via `memory_self_edit = true`).

Dom proposes a note edit as a unified diff with a one-line reason on an approval card.
Nothing is written until the owner approves. If the file changed since the proposal was
created, approval rebases the proposal's hunks onto the file as it is now (a three-way merge by
line), so several edits to one note can be approved one after another; it refuses only when
the file changed in the very lines the proposal touches.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections import Counter
from datetime import timedelta, timezone
from difflib import SequenceMatcher, unified_diff

from dom import notes
from dom.config import Config
from dom.home import UNBOUNDED, Home, PrivateAccessError, content_version, limit_for
from dom.notice import dashboard_url
from dom.style import DASHES, scrub_dashes
from dom.tools import Tool, TurnCtx

REASON_LIMIT = 200
MAX_JOURNAL_CHARS = 65536
PENDING_LIMIT = 10  # Dom's own waiting edits; the memory doctor's fixes have their own cap (dom/memory_doctor.py)
CHANGES_LIMIT = 20  # memory edits one `memory_changes` answer lists
CHANGES_SINCE = timedelta(days=14)  # how far back it looks for settled ones (a pending edit expires after as long)
DOCTOR_SOURCE = "memory-doctor"  # the memory doctor's proposals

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


def apply_edit_op(rel: str, current: str, op: object, text: object = "", old: object = None) -> str:
    """Compute the proposed file content for an edit operation without writing anything."""
    if op not in _OPS:
        raise ValueError(f"op must be one of {', '.join(_OPS)}")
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
        matched = _dashless_match(current, old_norm)
        count = matched.count(old_norm)
        if count != 1:
            raise ValueError(f"`old` must match exactly once, found {count}")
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
    """Respect each note's character bound (shrinking an already over-limit note stays allowed)."""
    limit = limit_for(rel)
    if limit is not None:
        size = notes.visible_len(new)  # tags are free (D18)
        if size > limit and size >= notes.visible_len(current):
            raise ValueError(f"over limit: {size} > {limit} characters; merge or remove entries first")
        return
    if len(new) > MAX_JOURNAL_CHARS and len(new) >= len(current):
        raise ValueError(f"over limit: {len(new)} > {MAX_JOURNAL_CHARS} characters")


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
    if "op" in body:
        new = apply_edit_op(rel, current, body.get("op"), body.get("text", ""), body.get("old"))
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
    title = f"{rel}: {reason}"
    normalized = {
        "file": rel,
        "reason": reason,
        "old": current,
        "new": new,
        "version": content_version(current),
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


def _approved_write(config: Config, home: Home, body: dict) -> tuple[str, str, str] | None:
    """What approving a `memory_edit` proposal would write now, after re-checking path, version, privacy and bounds:
    (note, its current version, its new text), or None when every hunk is already in the note. Raises ValueError with
    the reason when it can't be applied. Nothing is written."""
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
            return None  # every hunk is already in the file
    check_size_bounds(rel, current, new)
    check_no_private_to_public(config, home, rel, current, new)
    return rel, current_version, new


def apply_proposal(config: Config, home: Home, body: dict) -> None:
    """Apply an approved `memory_edit` proposal after re-checking path, version, privacy and bounds."""
    planned = _approved_write(config, home, body)
    if planned is None:
        return
    rel, current_version, new = planned
    scoped = home.scoped(allow_private=rel.startswith("private/"))
    try:
        result = scoped.save_memory(rel, new, current_version, pin=False)  # an approved proposal is not a hand edit
    except PrivateAccessError:
        raise ValueError(f"{rel} is a link; notes must be regular files") from None
    if not result.ok:
        if result.error and "changed since" in result.error:
            raise ValueError(f"{rel} changed since this proposal was created.")
        raise ValueError(f"{rel}: {result.error}")


def format_summary(heading: str, body: dict) -> str:
    """Format a `memory_edit` proposal for Telegram cards and /proposals."""
    diff = body.get("diff") or "\n".join(memory_diff(body["file"], body["old"], body["new"]))
    return f"{heading}\n\n{diff}" if diff else heading


async def _propose_memory_edit(args: dict, ctx: TurnCtx) -> str:
    app = ctx.app
    if app is None or not ctx.is_owner_dm():
        return "error: memory edits can only be proposed in the owner's DM"
    if not app.config.memory_self_edit:
        return "error: memory self-edit is turned off"
    pending = [row for row in await app.proposals.pending()
               if row["kind"] == "memory_edit" and row["source"] != DOCTOR_SOURCE]
    if len(pending) >= PENDING_LIMIT:
        return f"error: {len(pending)} memory edit proposals already wait for the owner; wait for them to decide"
    payload = {key: args[key] for key in ("file", "op", "text", "old", "reason") if key in args}
    try:
        proposal_id = await app.proposals.create("memory_edit", "", payload, "chat")
    except (OSError, ValueError) as error:
        return f"error: {error}"
    public_id = await app.store.public_id("p", proposal_id)
    return json.dumps({"id": public_id, "status": "waiting for the owner's approval", "review": _review(app, public_id)})


def _review(app, public_id: str) -> str:
    """Where the owner decides a waiting proposal: its dashboard link, or the Telegram command without a dashboard."""
    return dashboard_url(app.config.web.public_url, f"/app/waiting?proposal={public_id}") or "the owner's /proposals command"


def _note_lines(text: str) -> list[str]:
    """A note's lines as an applied edit is compared with it: without tags (a later pass may add them), not blank."""
    return [body for line in text.splitlines() if (body := notes.strip_meta(line).strip())]


def note_shows(home: Home, body: dict) -> str | None:
    """Whether the note shows an approved edit now: None when approving it again would change nothing (each of its
    changes is in the note, in its place: `rebase_edit` finds every hunk already there), else what doesn't match (the
    note was changed since, by hand or by another edit). Lines are compared in order and counted, so a line moved back
    to where it was, or a copy taken out again, no longer shows the edit."""
    rel = body["file"]
    try:
        current = _read_note(home, rel)
    except ValueError as error:
        return str(error)
    if current is None:
        return f"{rel} no longer exists"
    now, old, new = _note_lines(current), _note_lines(body["old"]), _note_lines(body["new"])
    replayed = rebase_edit("\n".join(old), "\n".join(new), "\n".join(now))
    if replayed is not None and replayed.splitlines() == now:
        return None
    # The lines the edit touched, each counted against the copies the edit left.
    touched = {line for start, end, lines in _hunks(old, new) for line in (*old[start:end], *lines)}
    have, after = Counter(now), Counter(new)
    missing = sorted(line for line in touched if have[line] < after[line])
    back = sorted(line for line in touched if have[line] > after[line])
    parts = [f"not in the note now: {missing[0]!r}" + (f" and {len(missing) - 1} more" if len(missing) > 1 else "")] if missing else []
    if back:
        parts.append(f"still in the note: {back[0]!r}" + (f" and {len(back) - 1} more" if len(back) > 1 else ""))
    return f"{rel} changed since: " + ("; ".join(parts) or "its lines are no longer where the edit put them")


async def change_status(app, row: dict) -> dict:
    """One memory edit as it stands, from its recorded decision and the note itself: `applied` (approved, and the note
    shows it), `changed_since` (approved, but the note no longer shows all of it), `rejected`, `expired`, `pending`
    (approving it would apply it) or `blocked` (approving it would fail, with why). A pending or blocked one names
    where the owner reviews it."""
    body = json.loads(row["body_json"])
    public_id = await app.store.public_id("p", row["id"])
    item = {"id": public_id, "file": body.get("file", ""), "reason": body.get("reason", ""), "status": row["status"]}
    home = app.home.scoped(allow_private=True)
    if row["status"] == "approved":
        problem = await asyncio.to_thread(note_shows, home, body)  # reads the note: off the event loop
        item["status"] = "changed_since" if problem else "applied"
        if problem:
            item["detail"] = problem
    elif row["status"] == "pending":
        try:  # the approval's own checks, dry: they read the note and the private notes
            await asyncio.to_thread(_approved_write, app.config, home, body)
        except (OSError, ValueError) as error:
            item["status"], item["detail"] = "blocked", str(error) or "it can't be applied as it stands"
        item["review"] = _review(app, public_id)
    return item


async def _memory_changes(args: dict, ctx: TurnCtx) -> str:
    app = ctx.app
    if app is None or not ctx.is_owner_dm():
        return "error: memory changes can only be checked in the owner's DM"
    ids = args.get("ids")
    if ids is not None and (not isinstance(ids, list) or not all(isinstance(ref, str) for ref in ids)):
        return "error: ids must be a list of proposal ids such as the ones propose_memory_edit returned"
    if ids:
        rows, unknown = [], []
        for ref in dict.fromkeys(ids[:CHANGES_LIMIT]):
            key = await app.store.resolve("p", ref)
            row = await app.store.get_proposal(key) if key is not None else None
            if row is None or row["kind"] != "memory_edit":
                unknown.append(ref)
            else:
                rows.append(row)
    else:
        since = (app.dispatch.now().astimezone(timezone.utc) - CHANGES_SINCE).isoformat()
        rows, unknown = await app.store.recent_proposals("memory_edit", since, CHANGES_LIMIT), []
    changes = [await change_status(app, row) for row in rows]
    counts = Counter(item["status"] for item in changes)
    answer: dict = {"changes": changes, "counts": dict(counts)}
    if unknown:
        answer["not_memory_edits"] = unknown
    imports = await _import_status(app)
    if imports:
        answer["imports"] = imports
    return json.dumps(answer)


async def _import_status(app) -> dict:
    """Imported facts not yet in the notes, by what they wait for: the owner's review of the import, Dom's downtime
    (routine), room in a full note, the owner's Try again after failing, or the owner's answer about a match."""
    to_review = sum(1 for row in await app.proposals.pending()
                    if row["kind"] == "memory_fact" and row["source"].startswith("import:"))
    queued = await app.memory_import.waiting()
    held = sum(note["count"] for note in queued["full"])
    status = {
        "to_review": to_review, "queued_for_downtime": queued["retrying"], "waiting_for_room": held,
        "stopped_after_retries": queued["stuck"], "awaiting_owner_answer": queued["disputed"],
    }
    if not any(status.values()):
        return {}
    status["review"] = dashboard_url(app.config.web.public_url, "/app/memory") or "the Memory page of the dashboard"
    return status


PROPOSE_MEMORY_EDIT_TOOL = Tool(
    name="propose_memory_edit",
    description=(
        "Owner's DM only. Propose an edit to one of your notes (private/USER.md, private/NOTES.md, "
        "private/JOURNAL.md, memory/JOURNAL.md, memory/MEMORY.md, memory/people/<id>.md, memory/chats/<id>.md, or a "
        "place, project or goal note: memory/places/<slug>.md, memory/projects/<slug>.md, memory/goals/<slug>.md) "
        "with a one-line reason. Sends an approval card with a diff; nothing changes until the owner approves. "
        "Never move private notes into public memory/ files. Place, project and goal notes are the owner's alone: "
        "never add {any} or {chat <id>} tags there. SOUL.md, HABITS.md, config, skills and plugins cannot "
        "be edited here."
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
                    "add: append a new entry; replace: replace one unique match of `old` with `text`; "
                    "remove: delete lines matching unique `old`; set: replace the whole file with `text`."
                ),
            },
            "text": {"type": "string", "description": "Entry to add, replacement text, or full file content for `set`."},
            "old": {"type": "string", "description": "Exact unique text in the file (required for `replace` and `remove`)."},
            "reason": {"type": "string", "maxLength": REASON_LIMIT, "description": "One-line reason shown on the approval card."},
        },
        "required": ["file", "op", "reason"],
    },
    handler=_propose_memory_edit,
    scopes={"owner_dm"},
)

MEMORY_CHANGES_TOOL = Tool(
    name="memory_changes",
    description=(
        "Owner's DM only. What became of your memory edits, read from the recorded decisions and the notes "
        "themselves: applied (approved and in the note), changed_since, rejected, expired, pending or blocked "
        "(approving it would fail, with why), and imported facts not yet in the notes. Check it before you tell the "
        "owner a memory change is done; say only what it reports, and for a mix, which applied, which were rejected "
        "and which still wait or are blocked, with the review link for anything the owner can act on."
    ),
    schema={
        "type": "object",
        "properties": {
            "ids": {
                "type": "array", "items": {"type": "string"}, "maxItems": CHANGES_LIMIT,
                "description": "Proposal ids propose_memory_edit returned. Leave out for your recent memory edits.",
            },
        },
        "additionalProperties": False,
    },
    handler=_memory_changes,
    scopes={"owner_dm"},
)
