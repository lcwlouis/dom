"""Immutable private documents. A save and a Telegram delivery are separate operations."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import uuid
from datetime import UTC, datetime

from dom.store import Store

MAX_BODY_BYTES = 128 * 1024
MAX_OWNER_BYTES = 32 * 1024 * 1024
MAX_VERSIONS = 100
MAX_DOCUMENTS = 250


class ArtifactError(Exception):
    def __init__(self, status: int, message: str = "Artifact or version not found."):
        self.status = status
        super().__init__(message)


def _integer(value: int) -> bool:
    return type(value) is int and -(2**63) <= value < 2**63


def _owner(store: Store, owner_id: int) -> bool:
    return _integer(owner_id) and owner_id > 0 and owner_id == store.owner_id


def _check(store: Store, owner_id: int, artifact_id: str, version: int) -> None:
    if not _owner(store, owner_id) or not isinstance(artifact_id, str) or not re.fullmatch("[0-9a-f]{32}", artifact_id):
        raise ArtifactError(404)
    if not _integer(version) or version < 1:
        raise ArtifactError(422, "Expected a positive version number.")


def _utf8(value: str, limit: int, field: str) -> bytes:
    if isinstance(value, str) and len(value) <= limit and value.strip() and "\x00" not in value:
        try:
            data = value.encode()
        except UnicodeEncodeError:
            pass
        else:
            if len(data) <= limit:
                return data
    raise ArtifactError(422, f"{field} must be nonblank UTF-8 text of at most {limit} bytes.")


_METADATA = """
    SELECT a.id, a.title, a.kind, a.language, a.thread_id, a.message_id, a.current_version,
           v.version, v.created_at, v.author
"""
_JOIN = " FROM artifacts a JOIN artifact_versions v USING (owner_id, id) WHERE a.owner_id=?"


def _load(conn: sqlite3.Connection, owner: int, key: str, version: int | None, *, metadata: bool = False) -> dict:
    row = conn.execute(
        _METADATA + ("" if metadata else ", v.body") + _JOIN + " AND a.id=? AND v.version=COALESCE(?, a.current_version)",
        (owner, key, version),
    ).fetchone()
    if not row:
        raise ArtifactError(404)
    # A second connection may have appended a version since the first SELECT.
    history = [dict(r) for r in conn.execute(
        "SELECT version, author, created_at FROM artifact_versions "
        "WHERE owner_id=? AND id=? AND version<=? ORDER BY version DESC",
        (owner, key, row["current_version"]),
    )]
    if not history:
        raise ArtifactError(404)
    return dict(row, history=history)


async def get(store: Store, owner_id: int, artifact_id: str, version: int | None = None, *, metadata: bool = False) -> dict:
    """A pinned version's body is immutable. Its reader can recheck access and history without retrieving it again."""
    def read(conn):
        _check(store, owner_id, artifact_id, 1 if version is None else version)
        return _load(conn, owner_id, artifact_id, version, metadata=metadata)

    return await store.pac_read(read)


async def listing(store: Store, owner_id: int) -> list[dict]:
    def read(conn):
        if not _owner(store, owner_id):
            return []
        return [dict(row) for row in conn.execute(
            _METADATA + _JOIN + " AND v.version=a.current_version ORDER BY v.created_at DESC, v.rowid DESC",
            (owner_id,),
        )]

    return await store.pac_read(read)


def _current(conn, owner, key, base):
    row = conn.execute("SELECT current_version FROM artifacts WHERE owner_id=? AND id=?", (owner, key)).fetchone()
    if not row:
        raise ArtifactError(404)
    if row[0] != base:
        raise ArtifactError(409, "A newer version is available. Compare it with your draft before saving.")


def _operation(operation_id: str, *request) -> tuple[str, str]:
    operation = hashlib.sha256(_utf8(operation_id, 512, "Operation ID")).hexdigest()
    return operation, hashlib.sha256(json.dumps(request).encode()).hexdigest()


def _replay(conn, owner, operation, request):
    if conn.execute(
        "SELECT 1 FROM artifact_deleted_creates WHERE owner_id=? AND operation_hash=?", (owner, operation)
    ).fetchone():
        raise ArtifactError(404)
    row = conn.execute(
        "SELECT id, version, request_hash FROM artifact_versions WHERE owner_id=? AND operation_hash=?",
        (owner, operation),
    ).fetchone()
    if row:
        if row["request_hash"] != request:
            raise ArtifactError(409, "This operation ID was already used for a different save.")
        return _load(conn, owner, row["id"], row["version"])


def _append(conn, owner, key, parent, body, author, operation, request):
    data = _utf8(body, MAX_BODY_BYTES, "Body")
    version = (parent or 0) + 1
    if version > MAX_VERSIONS:
        raise ArtifactError(422, "Version limit reached. Start a new document.")
    used = conn.execute("SELECT SUM(size_bytes) FROM artifact_versions WHERE owner_id=?", (owner,)).fetchone()[0]
    if (used or 0) + len(data) > MAX_OWNER_BYTES:
        raise ArtifactError(422, "Artifact storage is full.")
    conn.execute(
        "INSERT INTO artifact_versions "
        "(owner_id,id,version,parent,body,author,created_at,size_bytes,digest,operation_hash,request_hash) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (owner, key, version, parent, body, author, datetime.now(UTC).isoformat(), len(data),
         hashlib.sha256(data).hexdigest(), operation, request),
    )
    if parent is not None:
        conn.execute("UPDATE artifacts SET current_version=? WHERE owner_id=? AND id=?", (version, owner, key))
    return _load(conn, owner, key, version)


async def create(
    store: Store, owner_id: int, thread_id: int | None, message_id: int, title: str,
    kind: str, language: str | None, body: str, operation_id: str,
) -> dict:
    def write(conn):
        if not _owner(store, owner_id):
            raise ArtifactError(404)
        if not _integer(message_id) or (thread_id is not None and not _integer(thread_id)):
            raise ArtifactError(422, "Invalid source message or thread.")
        _utf8(title, 640, "Title")
        if len(title) > 160 or len(title.splitlines(keepends=True)) != 1 or not title.isprintable():
            raise ArtifactError(422, "Use a single-line title of up to 160 characters.")
        if kind not in ("markdown", "code"):
            raise ArtifactError(422, "Choose Markdown or code.")
        if language is not None and (
            kind != "code" or not isinstance(language, str) or not re.fullmatch(r"[A-Za-z0-9_+#. -]{1,40}", language)
            or not language.strip()
        ):
            raise ArtifactError(422, "Invalid code language hint.")
        data = _utf8(body, MAX_BODY_BYTES, "Body")
        op, request = _operation(operation_id, "create", thread_id, message_id, title, kind, language,
                                 hashlib.sha256(data).hexdigest())
        if replay := _replay(conn, owner_id, op, request):
            return replay
        if conn.execute("SELECT COUNT(*) FROM artifacts WHERE owner_id=?", (owner_id,)).fetchone()[0] >= MAX_DOCUMENTS:
            raise ArtifactError(422, "Document limit reached.")
        key = uuid.uuid4().hex
        conn.execute(
            "INSERT INTO artifacts (owner_id,id,thread_id,message_id,title,kind,language,current_version) "
            "VALUES (?,?,?,?,?,?,?,1)",
            (owner_id, key, thread_id, message_id, title.strip(), kind, language),
        )
        return _append(conn, owner_id, key, None, body, "dom", op, request)

    return await store.pac_tx(write)


async def revise(
    store: Store, owner_id: int, artifact_id: str, base_version: int, body: str, operation_id: str, author: str,
) -> dict:
    def write(conn):
        _check(store, owner_id, artifact_id, base_version)
        if author not in ("dom", "owner"):
            raise ArtifactError(422, "Invalid author.")
        data = _utf8(body, MAX_BODY_BYTES, "Body")
        op, request = _operation(operation_id, "revise", artifact_id, base_version, author,
                                 hashlib.sha256(data).hexdigest())
        if replay := _replay(conn, owner_id, op, request):
            return replay
        _current(conn, owner_id, artifact_id, base_version)
        return _append(conn, owner_id, artifact_id, base_version, body, author, op, request)

    return await store.pac_tx(write)


async def restore(
    store: Store, owner_id: int, artifact_id: str, base_version: int, version: int, operation_id: str,
) -> dict:
    def write(conn):
        _check(store, owner_id, artifact_id, base_version)
        _check(store, owner_id, artifact_id, version)
        op, request = _operation(operation_id, "restore", artifact_id, base_version, version)
        if replay := _replay(conn, owner_id, op, request):
            return replay
        _current(conn, owner_id, artifact_id, base_version)
        body = _load(conn, owner_id, artifact_id, version)["body"]
        return _append(conn, owner_id, artifact_id, base_version, body, "owner", op, request)

    return await store.pac_tx(write)


async def delete(store: Store, owner_id: int, artifact_id: str, base_version: int) -> None:
    def write(conn):
        _check(store, owner_id, artifact_id, base_version)
        _current(conn, owner_id, artifact_id, base_version)
        conn.execute(
            "INSERT INTO artifact_deleted_creates SELECT owner_id, operation_hash FROM artifact_versions "
            "WHERE owner_id=? AND id=? AND version=1", (owner_id, artifact_id),
        )
        conn.execute("DELETE FROM artifacts WHERE owner_id=? AND id=?", (owner_id, artifact_id))

    await store.pac_tx(write)


def _require_version(conn, store, owner, key, version):
    _check(store, owner, key, version)
    if not conn.execute(
        "SELECT 1 FROM artifact_versions WHERE owner_id=? AND id=? AND version=?", (owner, key, version)
    ).fetchone():
        raise ArtifactError(404)


async def claim_card(store: Store, owner_id: int, artifact_id: str, version: int) -> bool:
    """Persist before sending. A timeout may still mean Telegram accepted the card."""
    def write(conn):
        _require_version(conn, store, owner_id, artifact_id, version)
        return conn.execute(
            "INSERT INTO artifact_cards(owner_id,id,version) VALUES (?,?,?) ON CONFLICT DO NOTHING",
            (owner_id, artifact_id, version),
        ).rowcount == 1

    return await store.pac_tx(write)


async def mark_card(store: Store, owner_id: int, artifact_id: str, version: int, message_id: int) -> None:
    def write(conn):
        _require_version(conn, store, owner_id, artifact_id, version)
        if not _integer(message_id) or message_id <= 0:
            raise ArtifactError(422, "Invalid Telegram message.")
        try:
            changed = conn.execute(
                "INSERT INTO artifact_cards(owner_id,id,version,message_id) VALUES (?,?,?,?) "
                "ON CONFLICT(owner_id,id,version) DO UPDATE SET message_id=excluded.message_id "
                "WHERE message_id IS NULL OR message_id=excluded.message_id",
                (owner_id, artifact_id, version, message_id),
            ).rowcount
        except sqlite3.IntegrityError:
            changed = 0
        if not changed:
            raise ArtifactError(409, "This card already has a different receipt.")

    await store.pac_tx(write)


async def card_message(store: Store, owner_id: int, artifact_id: str, version: int) -> int | None:
    def read(conn):
        if not _owner(store, owner_id):
            return None
        _check(store, owner_id, artifact_id, version)
        row = conn.execute(
            "SELECT message_id FROM artifact_cards WHERE owner_id=? AND id=? AND version=?",
            (owner_id, artifact_id, version),
        ).fetchone()
        return row[0] if row else None

    return await store.pac_read(read)


async def card_metadata(store: Store, owner_id: int, message_ids: list[int]) -> dict[int, dict]:
    def read(conn):
        if not _owner(store, owner_id):
            return {}
        ids = [n for n in message_ids if _integer(n) and n > 0]
        result = {}
        for start in range(0, len(ids), 500):
            batch = ids[start:start + 500]
            placeholders = ",".join("?" for _ in batch)
            for msg, key, version, title in conn.execute(
                "SELECT c.message_id,c.id,c.version,a.title FROM artifact_cards c JOIN artifacts a USING(owner_id,id) "
                f"WHERE c.owner_id=? AND c.message_id IN ({placeholders})", (owner_id, *batch),
            ):
                result[msg] = dict(id=key, version=version, title=title)
        return result

    return await store.pac_read(read)


async def select_version(store: Store, owner_id: int, message_id: int, artifact_id: str, version: int) -> None:
    def write(conn):
        _require_version(conn, store, owner_id, artifact_id, version)
        if not _integer(message_id) or message_id <= 0:
            raise ArtifactError(422, "Invalid Telegram message.")
        conn.execute(
            "INSERT INTO artifact_selections(owner_id,message_id,id,version) VALUES (?,?,?,?) ON CONFLICT DO NOTHING",
            (owner_id, message_id, artifact_id, version),
        )
        if _target(conn, store, owner_id, message_id, "artifact_selections") != (artifact_id, version):
            raise ArtifactError(409, "This message already selects a different version.")

    await store.pac_tx(write)


def _target(conn, store, owner, message, table):
    if not _owner(store, owner) or not _integer(message) or message <= 0:
        return None
    row = conn.execute(f"SELECT id,version FROM {table} WHERE owner_id=? AND message_id=?", (owner, message)).fetchone()
    return (row[0], row[1]) if row else None


async def card_target(store: Store, owner_id: int, message_id: int) -> tuple[str, int] | None:
    return await store.pac_read(_target, store, owner_id, message_id, "artifact_cards")


async def card_in_thread(store: Store, owner_id: int, message_id: int, thread_id: int | None) -> bool:
    """A side thread can start on a card without selecting that other thread's document."""
    def read(conn):
        if not _owner(store, owner_id) or not _integer(message_id) or message_id <= 0:
            return False
        return conn.execute(
            "SELECT 1 FROM artifact_cards JOIN artifacts USING (owner_id,id) "
            "WHERE owner_id=? AND artifact_cards.message_id=? AND thread_id IS ?",
            (owner_id, message_id, thread_id),
        ).fetchone() is not None

    return await store.pac_read(read)


async def selected(store: Store, owner_id: int, message_id: int) -> tuple[str, int] | None:
    return await store.pac_read(_target, store, owner_id, message_id, "artifact_selections")
