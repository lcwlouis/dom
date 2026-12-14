"""Viewer uploads for plugin pages (plugins-as-builds spec §7): where an upload's file lives, and when it goes.

The legacy storage API accepts JPEG, PNG or WebP images and PDFs, checked and rebuilt first
(dom.plugins.page_media.prepare_upload). Each file is kept at `<home>/plugin-uploads/<plugin>/<chat>/<id>.<ext>`, with
a `plugin_uploads` row saying whose chat, which viewer id, what kind and how big. A chat holds CHAT_BYTES per plugin;
a file goes after KEEP_DAYS, when its uploader or the owner deletes it, when the plugin is deleted, or when the chat is
forgotten. A group upgraded to a supergroup takes its files along (`move_chat`). The current shell uses local previews only. Stored files are scoped to the
plugin and chat and unavailable to the generated page: never by Dom, his model, memory, search, the plugin's code or backups (dom.backup leaves
FOLDER out).
"""

from __future__ import annotations

import asyncio
import logging
import os
import secrets
import shutil
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

log = logging.getLogger(__name__)

FOLDER = "plugin-uploads"
CHAT_BYTES = 10 * 1024 * 1024  # per plugin and chat
FILE_BYTES = 5 * 1024 * 1024
KEEP_DAYS = 30
SUFFIXES = {"png": ".png", "jpeg": ".jpg", "webp": ".webp", "pdf": ".pdf"}


def _path(root: Path, row: dict) -> Path:
    return root / FOLDER / row["plugin"] / str(row["chat_id"]) / (row["id"] + SUFFIXES[row["kind"]])


def _write(path: Path, data: bytes) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    staging = path.with_name(f".{path.name}.{secrets.token_hex(4)}")
    try:
        with open(staging, "xb") as file:
            os.fchmod(file.fileno(), 0o600)
            file.write(data)
        os.replace(staging, path)
    finally:
        staging.unlink(missing_ok=True)


def _unlink(root: Path, rows: list[dict]) -> None:
    for row in rows:
        _path(root, row).unlink(missing_ok=True)


async def save(app, plugin: str, chat_id: int, viewer: str, kind: str, data: bytes) -> dict | None:
    """Keep an upload's (already checked) bytes; its row, or None when the chat's CHAT_BYTES would be passed."""
    row = {"id": secrets.token_urlsafe(16), "plugin": plugin, "chat_id": str(chat_id), "viewer": viewer, "kind": kind,
           "size": len(data), "created_at": datetime.now(timezone.utc).isoformat()}
    try:
        if not await app.store.add_plugin_upload(row, CHAT_BYTES):
            return None
    except sqlite3.IntegrityError:  # the plugin was deleted meanwhile
        raise LookupError("plugin gone") from None
    try:
        await asyncio.to_thread(_write, _path(app.home.root, row), data)
    except OSError:
        await app.store.delete_plugin_uploads(upload_id=row["id"])
        raise
    return row


async def read(app, row: dict) -> bytes | None:
    """An upload's bytes; None (and the row gone) when its file is missing, as after a restore."""
    try:
        return await asyncio.to_thread(_path(app.home.root, row).read_bytes)
    except FileNotFoundError:
        await app.store.delete_plugin_uploads(upload_id=row["id"])
        return None


async def delete(app, row: dict) -> None:
    rows = await app.store.delete_plugin_uploads(upload_id=row["id"])
    await asyncio.to_thread(_unlink, app.home.root, rows)


async def expire(app) -> None:
    """Delete every upload older than KEEP_DAYS."""
    before = (datetime.now(timezone.utc) - timedelta(days=KEEP_DAYS)).isoformat()
    rows = await app.store.delete_plugin_uploads(before=before)
    if rows:
        await asyncio.to_thread(_unlink, app.home.root, rows)


async def wipe(app, plugin: str) -> None:
    """Delete all of a plugin's uploads, in every chat."""
    await app.store.delete_plugin_uploads(plugin=plugin)
    await asyncio.to_thread(wipe_folder, app.home.root, plugin)


def move_chat(root: Path, old_chat: str, new_chat: str) -> None:
    """A group became a supergroup: each plugin's files for it move to the new chat id's folder, as its rows did. Safe
    to repeat; a file that fails to move stays put and moves on the next try (the store repeats this at start-up)."""
    folder = root / FOLDER
    if not folder.is_dir():
        return
    for plugin in folder.iterdir():
        old = plugin / old_chat
        if not old.is_dir():
            continue
        try:
            (plugin / new_chat).mkdir(exist_ok=True)
            for path in old.iterdir():
                path.replace(plugin / new_chat / path.name)
            old.rmdir()
        except OSError:
            log.exception("could not move %s's uploads from chat %s to %s", plugin.name, old_chat, new_chat)


def wipe_folder(root: Path, plugin: str) -> None:
    shutil.rmtree(root / FOLDER / plugin, ignore_errors=True)


ORPHAN_SECONDS = 600  # a file this new may be an upload whose row the sweep's list was read too early to see


def _orphans(root: Path, kept: set[str], before: float) -> None:
    folder = root / FOLDER
    if not folder.is_dir():
        return
    for path in folder.rglob("*"):
        if (path.is_file() and not path.name.startswith(".")  # not a file being written
                and path.name.split(".", 1)[0] not in kept and path.stat().st_mtime < before):
            path.unlink(missing_ok=True)


async def sweep(app) -> None:
    """Expire old uploads, and delete any file with no row (its plugin deleted, its chat forgotten)."""
    await expire(app)
    before = time.time() - ORPHAN_SECONDS
    kept = await app.store.plugin_upload_ids()
    await asyncio.to_thread(_orphans, app.home.root, kept, before)


SWEEP_SECONDS = 3600


async def sweeping(app) -> None:
    """Sweep at start and then hourly, for as long as Dom runs."""
    while True:
        try:
            await sweep(app)
        except Exception as error:  # never stops Dom; tried again next hour
            log.warning("plugin uploads: the sweep failed: %s", type(error).__name__)
        await asyncio.sleep(SWEEP_SECONDS)
