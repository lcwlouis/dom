"""The process that gets Full Disk Access. It has no network code, starts no other program and takes no arguments.

It answers one request left by `dom-wa` in its own folder, then exits. Its import graph is checked by a test.
"""

from __future__ import annotations

import fcntl
import json
import os
import sqlite3
import time
from collections import Counter

from dom.whatsapp import extract, schema, sync
from dom.whatsapp.paths import Paths
from dom.whatsapp.settings import (
    SettingsError, ensure_dir, load_allowlist, load_config, load_key, read_private, write_private,
)
from dom.whatsapp.snapshot import Cloner, Snapshot, SnapshotError, clonefile, remove_leftovers, snapshot

COMMANDS = ("chats", "doctor", "dry-run")
REQUEST_SECONDS = 300
MAX_ANSWER = 4 * 1024 * 1024


class SchemaChanged(Exception):
    def __init__(self, problems: list[str]) -> None:
        super().__init__("schema_changed")
        self.problems = problems


def _metadata(connection: sqlite3.Connection) -> tuple[int, str]:
    row = connection.execute("SELECT Z_VERSION, Z_UUID FROM Z_METADATA LIMIT 1").fetchone()
    if not row or not isinstance(row[0], int) or not isinstance(row[1], str) or row[0] < 0:
        raise SchemaChanged(["Z_METADATA: no version or store id"])
    return row[0], row[1]


def _gate(connection: sqlite3.Connection) -> None:
    if problems := schema.structure_problems(connection):
        raise SchemaChanged(problems)


def _collect(taken: Snapshot, paths: Paths, window_days: int, now: float) -> tuple[sync.Run, int]:
    """Pass the whole gate, then read the allowed chats. Nothing is read when any part of it fails."""
    connection = taken.connection
    _gate(connection)
    version, store = _metadata(connection)
    key = load_key(paths)
    allowed = load_allowlist(paths)
    window_start = now - window_days * 86_400
    index = extract.sessions(connection, key)
    matched, missing = [], []
    for chat in allowed:
        matches = index.get(chat.id, [])
        if len(matches) != 1:
            missing.append(chat.id)
        elif matches[0].kind != chat.kind:
            raise SchemaChanged(["ZWACHATSESSION.ZSESSIONTYPE: an allowed chat's type no longer matches its address"])
        else:
            matched.append((chat, matches[0]))
    problems = schema.meaning_problems(connection, [(s.pk, s.kind) for _, s in matched], window_start, now)
    if problems:
        raise SchemaChanged(problems)
    found, skipped, redactions = [], 0, 0
    for chat, session in matched:
        numbers: dict[str, int] = {}
        result = extract.messages(connection, key, chat, session, window_start, numbers)
        members = extract.member_count(connection, session.pk) if chat.kind == "group" else 0
        found.append(sync.Found(chat, result.records, members, numbers))
        skipped += result.skipped_types
        redactions += result.redactions
    return sync.Run("ok", tuple(found), allowed, store, version, skipped, tuple(missing)), redactions


def _dry_run(taken: Snapshot, paths: Paths, window_days: int, now: float) -> dict:
    """What a first sync would carry, as counts. Message text and sender names are never part of the answer."""
    run, redactions = _collect(taken, paths, window_days, now)
    key = load_key(paths)
    # Preview as though every chat had been approved on the other end.
    manifest = sync.new_manifest()
    for found in run.found:
        manifest["chats"][found.chat.id] = {"approved": True, "members": {}, "messages": {}}
    batches, _ = sync.plan(manifest, run, key, now - window_days * 86_400, now)
    chats = [{
        "label": f.chat.label, "kind": f.chat.kind, "level": f.chat.level, "found": True, "messages": len(f.records),
        "by_kind": dict(Counter(r["kind"] for r in f.records)),
        "with_text": sum(1 for r in f.records if r["text"] or r.get("media", {}).get("caption")),
        "oldest": min((r["at"] for r in f.records), default=""),
        "newest": max((r["at"] for r in f.records), default=""),
    } for f in run.found]
    chats += [{"label": c.label, "kind": c.kind, "level": c.level, "found": False} for c in run.allowed if c.id in run.missing]
    return {
        "chats": chats, "window_days": window_days, "skipped_types": run.skipped_types, "redactions": redactions,
        "batches": len(batches), "bytes": sum(len(sync.protocol.encode(b)) for b in batches),
        "schema_version": run.schema,
    }


def _safe_name(name: str) -> bool:
    return 0 < len(name) <= 64 and all(c.isascii() and (c.isalnum() or c == "_") for c in name)


def _doctor(taken: Snapshot, paths: Paths, window_days: int, now: float) -> dict:
    """Table and column names, type-code counts and clone timings. Never content or names of people or chats."""
    connection = taken.connection
    tables = {}
    for (name,) in connection.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"):
        if _safe_name(name) and name.startswith("Z"):
            tables[name] = sorted(c for c in schema.columns(connection, name) if _safe_name(c))
    report = {
        "clone": {"seconds": round(taken.seconds, 3), "attempts": taken.attempts,
                  "database_bytes": taken.db_bytes, "log_bytes": taken.wal_bytes},
        "sqlite": sqlite3.sqlite_version, "reader": sync.READER_VERSION, "tables": tables,
        "problems": schema.structure_problems(connection),
    }
    if report["problems"]:
        return report

    def counts(query: str, values: tuple = ()) -> dict:
        return {str(code) if isinstance(code, int) else "other": n for code, n in connection.execute(query, values)}

    report["schema_version"] = _metadata(connection)[0]
    report["message_types"] = counts("SELECT ZMESSAGETYPE, COUNT(*) FROM ZWAMESSAGE GROUP BY ZMESSAGETYPE")
    report["session_types"] = counts("SELECT ZSESSIONTYPE, COUNT(*) FROM ZWACHATSESSION GROUP BY ZSESSIONTYPE")
    index = extract.sessions(connection, load_key(paths))
    window_start = now - window_days * 86_400
    report["allowed"] = []
    for chat in load_allowlist(paths):
        matches = index.get(chat.id, [])
        entry = {"label": chat.label, "found": len(matches) == 1}
        if len(matches) == 1:
            entry["message_types"] = counts(
                "SELECT ZMESSAGETYPE, COUNT(*) FROM ZWAMESSAGE WHERE ZCHATSESSION = ? GROUP BY ZMESSAGETYPE",
                (matches[0].pk,),
            )
            entry["problems"] = schema.meaning_problems(
                connection, [(matches[0].pk, matches[0].kind)], window_start, now)
        report["allowed"].append(entry)
    return report


def answer(command: str, paths: Paths, cloner: Cloner = clonefile, now: float | None = None) -> dict:
    """Run one command. Failures are codes and, for the schema, table and column names: never content."""
    now = time.time() if now is None else now
    try:
        config = load_config(paths)
        if not config.enabled:
            return {"ok": False, "error": "disabled"}  # before anything of WhatsApp's is touched
        if command not in COMMANDS:
            return {"ok": False, "error": "unknown_command"}
        with snapshot(paths, cloner) as taken:
            if command == "doctor":
                body = _doctor(taken, paths, config.window_days, now)
            elif command == "dry-run":
                body = _dry_run(taken, paths, config.window_days, now)
            else:
                _gate(taken.connection)
                key = load_key(paths)
                body = {"chats": extract.listing(taken.connection, key)}
        return {"ok": True, **body}
    except SnapshotError as error:
        return {"ok": False, "error": error.code}
    except SchemaChanged as error:
        return {"ok": False, "error": "schema_changed", "problems": error.problems}
    except SettingsError as error:
        return {"ok": False, "error": "settings", "detail": str(error)}
    except PermissionError:
        return {"ok": False, "error": "no_access"}
    except Exception as error:  # an exception's message can quote a row, so only its type is kept
        return {"ok": False, "error": "failed", "detail": type(error).__name__}


def _take_request(paths: Paths, now: float) -> dict | None:
    data = read_private(paths.request, 4096)
    if data is None:
        return None
    paths.request.unlink(missing_ok=True)
    try:
        request = json.loads(data)
        fresh = 0 <= now - float(request["at"]) <= REQUEST_SECONDS
        return request if fresh and isinstance(request["id"], str) and len(request["id"]) == 32 else None
    except (ValueError, KeyError, TypeError):
        return None


def run(paths: Paths, cloner: Cloner = clonefile) -> None:
    ensure_dir(paths.support)
    lock = os.open(paths.lock, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        remove_leftovers(paths.clones)
        paths.answer.unlink(missing_ok=True)  # an answer nobody collected can name chats
        request = _take_request(paths, time.time())
        if request is None:
            return
        body = {**answer(request.get("command"), paths, cloner), "id": request["id"]}
        data = json.dumps(body, ensure_ascii=False).encode()
        if len(data) > MAX_ANSWER:
            data = json.dumps({"ok": False, "error": "too_large", "id": request["id"]}).encode()
        write_private(paths.answer, data)
    finally:
        os.close(lock)


def main() -> int:
    """The bundle's entry point. Arguments are ignored, and nothing is ever printed."""
    try:
        run(Paths.for_user())
    except Exception:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
