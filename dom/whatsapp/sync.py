"""Reconcile the window with what the other end has acknowledged. WhatsApp's database is the queue.

The manifest holds keys, times and keyed hashes, never text. Slice 1 only previews batches; nothing is sent.
"""

from __future__ import annotations

import copy
import hashlib
import hmac
import secrets
from dataclasses import dataclass
from datetime import datetime, timezone

from dom.whatsapp import protocol
from dom.whatsapp.settings import AllowedChat

READER_VERSION = "1"


def new_manifest() -> dict:
    return {"v": 1, "seq": 0, "store_uuid": "", "chats": {}}


def version_hash(key: bytes, record: dict) -> str:
    return hmac.new(key, protocol.encode(record), hashlib.sha256).hexdigest()


@dataclass(frozen=True)
class Found:
    """One allowed chat as this run saw it."""

    chat: AllowedChat
    records: list[dict]
    members: int
    numbers: dict[str, int]


@dataclass(frozen=True)
class Run:
    state: str = "ok"
    found: tuple[Found, ...] = ()
    allowed: tuple[AllowedChat, ...] = ()
    store_uuid: str = ""
    schema: int = 0
    skipped_types: int = 0
    missing: tuple[str, ...] = ()


def _stamp(unix: float) -> str:
    return datetime.fromtimestamp(unix, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def plan(manifest: dict, run: Run, key: bytes, window_start: float, now: float) -> tuple[list[dict], dict]:
    """The batches that would bring the other end up to date, and the manifest that remembers they were made.

    A chat the other end has not approved is announced without messages. A failed run changes nothing but the
    status. A rebuilt store holds deletions until a batch that says so has been acknowledged.
    """
    manifest = copy.deepcopy(manifest)
    changed = bool(manifest["store_uuid"] and run.store_uuid and run.store_uuid != manifest["store_uuid"])
    start = _stamp(window_start)
    chats, upserts, deletes = [], [], []
    for entry in manifest["chats"].values():  # aged-out rows are simply forgotten: the other end expires them
        entry["messages"] = {k: v for k, v in entry["messages"].items() if v["at"] >= start}
    allowed = {chat.id for chat in run.allowed}
    for found in run.found if run.state == "ok" else ():
        chat = found.chat
        entry = manifest["chats"].setdefault(chat.id, {"approved": False, "members": {}, "messages": {}})
        entry["members"] = dict(found.numbers)
        chats.append({
            "chat_key": chat.id, "label": chat.label, "kind": chat.kind, "level": chat.level, "members": found.members,
        })
        if not entry["approved"]:
            continue
        current = set()
        for record in found.records:
            current.add(record["msg_key"])
            known = entry["messages"].setdefault(record["msg_key"], {"at": record["at"], "acked": ""})
            known["at"] = record["at"]
            if known["acked"] != version_hash(key, record):
                upserts.append(record)
        if not changed:
            deletes += [{"chat_key": chat.id, "msg_key": k} for k in entry["messages"] if k not in current]
    forget = sorted(set(manifest["chats"]) - allowed)
    status = {
        "state": run.state,
        "newest_message_at": max((r["at"] for f in run.found for r in f.records), default=""),
        "reader": READER_VERSION, "schema": run.schema, "skipped_types": run.skipped_types,
        "store_changed": changed, "missing_chats": list(run.missing),
    }
    base = {
        "v": protocol.VERSION, "device": hmac.new(key, b"device", hashlib.sha256).hexdigest()[:24],
        "seq": 0, "batch_id": "0" * 32, "generated_at": _stamp(now), "status": status, "chats": chats,
        "upserts": [], "deletes": [], "forget": forget,
    }
    batches = []
    for chunk_upserts, chunk_deletes in protocol.split(upserts, deletes, len(protocol.encode(base)) + 64):
        manifest["seq"] += 1
        batch = {**base, "seq": manifest["seq"], "batch_id": secrets.token_hex(16),
                 "upserts": chunk_upserts, "deletes": chunk_deletes}
        batches.append(protocol.validate_batch(batch))
    manifest["pending_uuid"] = run.store_uuid
    return batches, manifest


def apply_ack(manifest: dict, batch: dict, ack: dict, key: bytes) -> dict:
    """The manifest after the other end said what it applied. An ack for any other batch changes nothing."""
    protocol.validate_ack(ack)
    if ack["batch_id"] != batch["batch_id"] or ack["seq"] != batch["seq"]:
        return manifest
    manifest = copy.deepcopy(manifest)
    if ack["store_empty"]:  # it held nothing when this arrived, so earlier acknowledgements are void
        for entry in manifest["chats"].values():
            entry["messages"] = {k: {**v, "acked": ""} for k, v in entry["messages"].items()}
    held = set(ack["held"])
    for record in batch["upserts"]:
        known = manifest["chats"].get(record["chat_key"], {}).get("messages", {}).get(record["msg_key"])
        if known is not None and record["chat_key"] not in held:
            known["acked"] = version_hash(key, record)
    for item in batch["deletes"]:
        if item["chat_key"] not in held and item["chat_key"] in manifest["chats"]:
            manifest["chats"][item["chat_key"]]["messages"].pop(item["msg_key"], None)
    for chat_key in batch["forget"]:
        if chat_key not in held:
            manifest["chats"].pop(chat_key, None)
    for chat_key, entry in manifest["chats"].items():
        entry["approved"] = chat_key in ack["approved"]
    if batch["status"]["state"] == "ok" and manifest.get("pending_uuid"):
        manifest["store_uuid"] = manifest["pending_uuid"]
    return manifest
