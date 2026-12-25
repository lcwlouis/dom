"""Files viewers uploaded to plugin pages before the template shell (plugins-as-builds spec §7): where they live, and
when they go. Nothing adds one any more (the shell only previews a file locally), and nothing serves one.

Each is at `<home>/plugin-uploads/<plugin>/<chat>/<id>.<ext>`, with a `plugin_uploads` row saying whose chat, which
viewer id, what kind and how big. It goes after KEEP_DAYS, when the owner wipes the plugin's uploads, when the plugin is
deleted, or when the chat is forgotten. A group upgraded to a supergroup takes its files along (`move_chat`). No page,
Dom, his model, memory, search, plugin code or backup reads them (dom.backup leaves FOLDER out).
"""

from __future__ import annotations

import asyncio
import logging
import re
import shutil
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

log = logging.getLogger(__name__)

FOLDER = "plugin-uploads"
KEEP_DAYS = 30
SUFFIXES = {"png": ".png", "jpeg": ".jpg", "webp": ".webp", "pdf": ".pdf"}


def _path(root: Path, row: dict) -> Path:
    parts = (row["plugin"], str(row["chat_id"]), row["id"] + SUFFIXES[row["kind"]])
    if any(part in ("", "..") or Path(part).name != part for part in parts):
        raise ValueError("an upload path would leave its folder")
    return root.joinpath(FOLDER, *parts)


def unlink(root: Path, rows: list) -> None:
    """Delete these rows' files; one already gone is fine. A linked root that leads nowhere is not: its files are only
    out of reach."""
    folder = root / FOLDER
    if rows and folder.is_symlink() and not folder.exists():
        raise FileNotFoundError(f"{FOLDER} is a link to nowhere")
    for path in [_path(root, row) for row in rows]:  # every name checked before any file goes
        path.unlink(missing_ok=True)


async def expire(app) -> None:
    """Delete every upload older than KEEP_DAYS."""
    before = (datetime.now(timezone.utc) - timedelta(days=KEEP_DAYS)).isoformat()
    await app.store.expire_plugin_uploads(before)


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
    """Remove a plugin's whole folder, stray files too. Never through a linked root, where only recorded files go."""
    if not (root / FOLDER).is_symlink():
        shutil.rmtree(root / FOLDER / plugin, ignore_errors=True)


ORPHAN_SECONDS = 600  # a file this new may have a row the sweep's list was read too early to see


# What an old upload write left when Dom stopped mid-write: .<id>.<ext>.<token>, beside where the file was to be.
_STAGING = re.compile(r"\.[A-Za-z0-9_-]{22}\.(?:jpg|png|webp|pdf)\.[0-9a-f]{8}")


def _orphans(root: Path, kept: set[str], before: float) -> None:
    folder = root / FOLDER
    if folder.is_symlink() or not folder.is_dir():  # nothing found by looking is deleted through a link
        return
    for path in folder.rglob("*"):  # which doesn't go into symlinked folders
        if path.name.startswith("."):  # only an abandoned staging file in a chat's folder, whatever its row says
            left = (_STAGING.fullmatch(path.name) is not None and len(path.relative_to(folder).parts) == 3
                    and not path.is_symlink())
        else:
            left = path.name.split(".", 1)[0] not in kept
        if left and path.is_file() and path.stat().st_mtime < before:
            path.unlink(missing_ok=True)


async def sweep(app) -> None:
    """Expire old uploads, and delete any file with no row (its plugin deleted, its chat forgotten) and any staging
    file an old write abandoned. An upload that won't expire doesn't stop the rest, but the sweep still fails."""
    failed = None
    try:
        await expire(app)
    except (OSError, ValueError) as error:  # its file or recorded name; never a database error or a cancel
        failed = error
    before = time.time() - ORPHAN_SECONDS
    kept = await app.store.plugin_upload_ids()
    await asyncio.to_thread(_orphans, app.home.root, kept, before)
    if failed:
        raise failed


SWEEP_SECONDS = 3600


async def sweeping(app) -> None:
    """Sweep at start and then hourly, for as long as Dom runs."""
    while True:
        try:
            await sweep(app)
        except Exception as error:  # never stops Dom; tried again next hour
            log.warning("plugin uploads: the sweep failed: %s", type(error).__name__)
        await asyncio.sleep(SWEEP_SECONDS)
