"""The batch the Mac would send and the ack it would get back. Both ends validate with this, strictly."""

from __future__ import annotations

import json
from collections.abc import Iterator

VERSION = 1
MAX_BYTES = 2 * 1024 * 1024
MAX_MESSAGES = 2000  # upserts and deletes together
MAX_TEXT = 4000
STATES = ("ok", "schema_changed", "no_access", "db_missing", "snapshot_busy", "corrupt_clone")
_BATCH = {"v", "device", "seq", "batch_id", "generated_at", "status", "chats", "upserts", "deletes", "forget"}
_STATUS = {"state", "newest_message_at", "reader", "schema", "skipped_types", "store_changed", "missing_chats"}
_CHAT = {"chat_key", "label", "kind", "level", "members"}
_RECORD = {"chat_key", "msg_key", "at", "from_me", "sender_key", "sender", "kind", "text"}
_ACK = {"v", "batch_id", "seq", "held", "approved", "store_empty"}
_KINDS = ("text", "image", "video", "voice", "contact", "location", "link", "document", "sticker", "poll")


class ProtocolError(ValueError):
    """A batch or ack that does not have the agreed shape. The message never quotes it."""


def encode(value: dict) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def _need(condition: object, what: str) -> None:
    if not condition:
        raise ProtocolError(what)


def _hex(value: object, length: int) -> bool:
    return isinstance(value, str) and len(value) == length and all(c in "0123456789abcdef" for c in value)


def _string(value: object, limit: int) -> bool:
    return isinstance(value, str) and len(value) <= limit


def _count(value: object) -> bool:
    return type(value) is int and 0 <= value < 2**53


def _record(record: object) -> None:
    _need(isinstance(record, dict) and _RECORD <= set(record) <= _RECORD | {"media", "reply_to"}, "message fields")
    _need(_hex(record["chat_key"], 24) and _hex(record["msg_key"], 32), "message keys")
    _need(record["sender_key"] == "" or _hex(record["sender_key"], 24), "sender key")
    _need(_string(record["at"], 20) and _string(record["sender"], 60) and _string(record["text"], MAX_TEXT), "message text")
    _need(type(record["from_me"]) is bool and record["kind"] in _KINDS, "message kind")
    if "reply_to" in record:
        _need(_hex(record["reply_to"], 32), "reply key")
    if "media" in record:
        media = record["media"]
        _need(isinstance(media, dict) and media and set(media) <= {"caption", "duration"}, "media fields")
        _need(_string(media.get("caption", ""), MAX_TEXT) and _count(media.get("duration", 0)), "media values")


def validate_batch(batch: object) -> dict:
    _need(isinstance(batch, dict) and set(batch) == _BATCH, "batch fields")
    _need(batch["v"] == VERSION and _count(batch["seq"]), "version or sequence")
    _need(_hex(batch["device"], 24) and _hex(batch["batch_id"], 32) and _string(batch["generated_at"], 20), "batch header")
    status = batch["status"]
    _need(isinstance(status, dict) and set(status) == _STATUS and status["state"] in STATES, "status")
    _need(_string(status["newest_message_at"], 20) and _string(status["reader"], 20), "status text")
    _need(_count(status["schema"]) and _count(status["skipped_types"]) and type(status["store_changed"]) is bool, "status values")
    _need(all(isinstance(batch[name], list) for name in ("chats", "upserts", "deletes", "forget")), "lists")
    for keys in (status["missing_chats"], batch["forget"]):
        _need(isinstance(keys, list) and len(keys) <= 200 and all(_hex(key, 24) for key in keys), "chat keys")
    _need(len(batch["chats"]) <= 100, "too many chats")
    for chat in batch["chats"]:
        _need(isinstance(chat, dict) and set(chat) == _CHAT, "chat fields")
        _need(_hex(chat["chat_key"], 24) and _string(chat["label"], 40) and chat["kind"] in ("direct", "group"), "chat")
        _need(chat["level"] in ("full", "activity") and _count(chat["members"]), "chat level")
    _need(len(batch["upserts"]) + len(batch["deletes"]) <= MAX_MESSAGES, "too many messages")
    for record in batch["upserts"]:
        _record(record)
    for item in batch["deletes"]:
        _need(isinstance(item, dict) and set(item) == {"chat_key", "msg_key"}, "delete fields")
        _need(_hex(item["chat_key"], 24) and _hex(item["msg_key"], 32), "delete keys")
    if status["state"] != "ok":
        _need(not batch["upserts"] and not batch["deletes"], "a failed run carries no content")
    _need(len(encode(batch)) <= MAX_BYTES, "batch too large")
    return batch


def validate_ack(ack: object) -> dict:
    _need(isinstance(ack, dict) and set(ack) == _ACK, "ack fields")
    _need(ack["v"] == VERSION and _hex(ack["batch_id"], 32) and _count(ack["seq"]), "ack header")
    for name in ("held", "approved"):
        _need(isinstance(ack[name], list) and len(ack[name]) <= 200 and all(_hex(k, 24) for k in ack[name]), name)
    _need(type(ack["store_empty"]) is bool, "store_empty")
    return ack


def split(upserts: list[dict], deletes: list[dict], overhead: int) -> Iterator[tuple[list[dict], list[dict]]]:
    """Cut changes into batches inside both caps. `overhead` is the size of everything else in a batch."""
    chunk: tuple[list[dict], list[dict]] = ([], [])
    size = overhead
    for slot, item in [(1, item) for item in deletes] + [(0, item) for item in upserts]:
        cost = len(encode(item)) + 1
        if len(chunk[0]) + len(chunk[1]) >= MAX_MESSAGES or (size + cost > MAX_BYTES and any(chunk)):
            yield chunk
            chunk, size = ([], []), overhead
        chunk[slot].append(item)
        size += cost
    yield chunk
