"""Owner-selected Telegram sticker sets, their emoji index, and cached previews."""

from __future__ import annotations

import asyncio
import io
import json
import logging
import re
import tomllib
from collections.abc import Callable, Coroutine
from contextlib import nullcontext
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from hashlib import sha256
from itertools import zip_longest
from typing import TYPE_CHECKING, Any, AsyncContextManager

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from PIL import Image

from dom import notes
from dom.home import Home
from dom.media import MAX_BYTES, PermanentMediaSkip, download
from dom.usage import ModelCallSkipped

if TYPE_CHECKING:
    from dom.media import MediaDescriber

log = logging.getLogger(__name__)
MAX_SETS = 10
MAX_STICKERS = 120
MAX_EMOJI = 40  # emoji offered in the turn note
NOTE_PICKS = 6  # described stickers the turn note spells out: listing every one cost about 1,700 tokens a turn
NOTE_PICK_CHARS = 56  # of each description
PICK_ROTATION = timedelta(minutes=10)  # how long one choice of picks lasts
MAX_DESCRIPTIONS_PER_PASS = 40  # media-model calls in one background pass; the rest wait for the next pass
MAX_DESCRIPTION_CHARS = 80
MAX_CONSECUTIVE_DESC_FAILURES = 3
DESCRIPTIONS_FILE = "sticker_descriptions.json"
PREVIEW_DIR = "sticker_previews"
PREVIEW_COUNT = 3
PREVIEW_SIDE = 96
PREVIEW_SOURCE_BYTES = 256 * 1024
PREVIEW_CACHE_BYTES = 64 * 1024  # at most one strip per listed set, up to 640 KiB total
PREVIEW_TIMEOUT = 8
THUMBNAIL_DIR = "sticker_thumbnails"
THUMBNAIL_CACHE_BYTES = 16 * 1024  # at most MAX_STICKERS per set (~19 MiB across all sets)
PERMANENT_SKIP = ""  # cached sentinel for stickers that cannot be described (oversize or no preview)
RETRY_AFTER = timedelta(hours=1)  # before a set or transient description failure is tried again
SET_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,63}")
SHARE_LINK = re.compile(r"(?:https?://)?(?:t|telegram)\.me/addstickers/([^/?#\s]*)/?(?:[?#]\S*)?", re.IGNORECASE)


def set_name(value: str) -> str:
    """A sticker set's short name, given either the name or its addstickers share link."""
    text = value.strip()
    if (link := SHARE_LINK.fullmatch(text)) is not None:
        text = link.group(1)
    if not SET_NAME.fullmatch(text):
        raise ValueError("Use a sticker set's short name or its addstickers share link.")
    return text


def _clean_description(text: object) -> str | None:
    if not isinstance(text, str):
        return None
    line = " ".join(text.split()).strip(" \"'`-•*")
    if not line:
        return None
    if len(line) > MAX_DESCRIPTION_CHARS:
        line = line[:MAX_DESCRIPTION_CHARS - 1].rstrip(" ,;:-") + "…"
    return line


@dataclass(frozen=True)
class StickerItem:
    emoji: str | None
    file_id: str
    key: str
    mime: str = "image/webp"
    preview_file_id: str | None = None
    file_size: int | None = None
    thumbnail_source: dict | None = None

    def media_dict(self) -> dict:
        media: dict = {
            "kind": "sticker",
            "file_id": self.file_id,
            "file_size": self.file_size,
            "mime": self.mime,
            "emoji": self.emoji,
        }
        if self.preview_file_id:
            media["preview_file_id"] = self.preview_file_id
        return media

    def permanent_skip_reason(self) -> str | None:
        if self.mime != "image/webp" and not self.preview_file_id:
            return "animated or video sticker has no thumbnail"
        if self.file_size is not None and self.file_size > MAX_BYTES["sticker"]:
            return "sticker exceeds size limit"
        return None


def _sticker_item(sticker: object) -> StickerItem:
    is_animated = bool(getattr(sticker, "is_animated", False))
    is_video = bool(getattr(sticker, "is_video", False))
    thumb = getattr(sticker, "thumbnail", None)
    mime = "application/x-tgsticker" if is_animated else "video/webm" if is_video else "image/webp"
    preview_file_id = getattr(thumb, "file_id", None) if (is_animated or is_video) and thumb else None
    file_id = getattr(sticker, "file_id")
    key = getattr(sticker, "file_unique_id", None) or file_id
    return StickerItem(
        emoji=getattr(sticker, "emoji"),
        file_id=file_id,
        key=key,
        mime=mime,
        preview_file_id=preview_file_id,
        file_size=getattr(sticker, "file_size", None),
        thumbnail_source=_preview_source(sticker),
    )


def _preview_source(sticker: object) -> dict | None:
    thumbnail = getattr(sticker, "thumbnail", None)
    if thumbnail is not None:
        return {"kind": "photo", "file_id": thumbnail.file_id, "file_size": getattr(thumbnail, "file_size", None)}
    if getattr(sticker, "is_animated", False) or getattr(sticker, "is_video", False):
        return None
    return {"kind": "sticker", "file_id": sticker.file_id, "file_size": getattr(sticker, "file_size", None)}


def _preview_image(data: bytes) -> Image.Image:
    with Image.open(io.BytesIO(data), formats=("WEBP", "JPEG", "PNG")) as image:
        if max(image.size) > 512:  # Telegram stickers and their thumbnails are at most 512 px
            raise ValueError("sticker preview dimensions exceed limit")
        thumbnail = image.convert("RGBA")
    thumbnail.thumbnail((PREVIEW_SIDE, PREVIEW_SIDE), Image.Resampling.LANCZOS)
    return thumbnail


def _preview_strip(images: list[Image.Image]) -> bytes:
    strip = Image.new("RGBA", (PREVIEW_SIDE * len(images), PREVIEW_SIDE))
    for index, image in enumerate(images):
        x = PREVIEW_SIDE * index + (PREVIEW_SIDE - image.width) // 2
        y = (PREVIEW_SIDE - image.height) // 2
        strip.paste(image, (x, y))
    out = io.BytesIO()
    strip.save(out, "WEBP", quality=80)
    return out.getvalue()


def _preview_filename(name: str) -> str:
    # Different spellings must stay distinct on case-insensitive volumes too.
    return f"{sha256(name.encode()).hexdigest()}.webp"


@dataclass(frozen=True)
class LoadedSet:
    stickers: list[StickerItem]
    thumbnail: dict | None
    previews: list[dict]


class Stickers:
    def __init__(
        self,
        home: Home,
        bot: Bot,
        now: Callable[[], datetime],
        describer: Callable[[], MediaDescriber | None] | None = None,
        spawn: Callable[[Coroutine[Any, Any, None]], asyncio.Task] | None = None,
        request_context: Callable[[], AsyncContextManager[None]] | None = None,
    ):
        self.home, self.bot, self._now = home.scoped(allow_private=False), bot, now
        self._describer = describer
        self._spawn = spawn or asyncio.create_task
        self._request_context = request_context
        self._retry_at: dict[str, datetime] = {}
        self._desc_retry_at: dict[str, datetime] = {}
        self._describer_retry_at: datetime | None = None
        self.by_emoji: dict[str, list[str]] = {}
        self._loaded: dict[str, LoadedSet] = {}
        self._variants: dict[str, list[StickerItem]] = {}  # every loaded sticker under its emoji
        self._descriptions: dict[str, str] = {}  # key -> description, or "" for permanent skip
        self._descriptions_loaded = False
        self._describe_task: asyncio.Task | None = None
        self._preview_task: asyncio.Task | None = None
        self._preview_retry_at: dict[str, datetime] = {}
        self._thumbnail_tasks: dict[str, asyncio.Task] = {}
        self._opened: set[str] = set()  # sets the owner opened on the dashboard: their other stickers get described too
        self._thumbnail_retry_at: dict[str, datetime] = {}
        self._thumbnail_downloads = asyncio.Semaphore(3)
        self._lock = asyncio.Lock()

    def names(self) -> list[str]:
        try:
            return self._names()
        except (OSError, ValueError):
            return []

    def _names(self) -> list[str]:
        sets = tomllib.loads(self.home.read("stickers.toml")).get("sets", [])
        if not isinstance(sets, list) or any(not isinstance(name, str) or not SET_NAME.fullmatch(name) for name in sets):
            raise ValueError("stickers.toml needs a sets list of sticker set names")
        return list(dict.fromkeys(sets))

    def _load_descriptions(self) -> None:
        self._descriptions_loaded = True
        try:
            raw = self.home.read(DESCRIPTIONS_FILE)
            data = json.loads(raw) if raw.strip() else {}
        except (OSError, ValueError):
            log.warning("could not read %s; starting with empty sticker descriptions", DESCRIPTIONS_FILE)
            data = {}
        if not isinstance(data, dict):
            log.warning("invalid %s; starting with empty sticker descriptions", DESCRIPTIONS_FILE)
            data = {}
        loaded: dict[str, str] = {}
        for key, value in data.items():
            if not isinstance(key, str):
                continue
            if value == PERMANENT_SKIP:
                loaded[key] = PERMANENT_SKIP
            elif (desc := _clean_description(value)):
                loaded[key] = desc
        self._descriptions = loaded

    def _save_descriptions(self) -> None:
        try:
            self.home.write_sticker_descriptions(self._descriptions)
        except OSError:
            log.warning("could not write %s", DESCRIPTIONS_FILE)

    def _rebuild_index(self) -> None:
        variants: dict[str, list[StickerItem]] = {}
        for loaded in self._loaded.values():
            for item in loaded.stickers:
                if item.emoji:
                    variants.setdefault(item.emoji, []).append(item)
        self.by_emoji = {emoji: [item.file_id for item in items] for emoji, items in variants.items()}
        self._variants = variants

    async def _fetch(self, name: str) -> LoadedSet | None:
        try:
            result = await self.bot.get_sticker_set(name)
        except TelegramAPIError as error:
            log.warning("could not load sticker set %s (%s)", name, type(error).__name__)
            return None
        stickers = [_sticker_item(sticker) for sticker in result.stickers[:MAX_STICKERS]]
        thumbnail = getattr(result, "thumbnail", None)
        cover = {"kind": "photo", "file_id": thumbnail.file_id,
                 "file_size": getattr(thumbnail, "file_size", None)} if thumbnail else None
        previews = []
        for sticker in stickers:
            source = sticker.thumbnail_source
            if source is not None and source not in previews:
                previews.append(source)
                if len(previews) == PREVIEW_COUNT:
                    break
        return LoadedSet(stickers, cover, previews)

    async def _refresh(self, names: list[str]) -> None:
        names = names[:MAX_SETS]
        async with self._lock:
            now = self._now()
            missing = [name for name in names if name not in self._loaded and self._retry_at.get(name, now) <= now]
        fetched = await asyncio.gather(*(self._fetch(name) for name in missing)) if missing else []
        async with self._lock:
            # The owner can add or remove a set while Telegram is answering.
            names = self._names()[:MAX_SETS]
            now = self._now()
            for name, items in zip(missing, fetched):
                if name not in names or name in self._loaded:
                    continue
                if items is not None:
                    self._retry_at.pop(name, None)
                    self._loaded[name] = items
                else:
                    self._retry_at[name] = now + RETRY_AFTER
            self._loaded = {name: self._loaded[name] for name in names if name in self._loaded}
            self._rebuild_index()
            self._prune_previews(names)
            if not self._descriptions_loaded:
                self._load_descriptions()

    def _preview_rel(self, name: str) -> str:
        return f"{PREVIEW_DIR}/{_preview_filename(name)}"

    def _thumbnail_filename(self, name: str, item: StickerItem) -> str:
        return f"{sha256(name.encode()).hexdigest()}-{_preview_filename(item.key)}"

    def _thumbnail_rel(self, name: str, item: StickerItem) -> str:
        return f"{THUMBNAIL_DIR}/{self._thumbnail_filename(name, item)}"

    def _prune_previews(self, names: list[str]) -> None:
        self._preview_retry_at = {name: retry for name, retry in self._preview_retry_at.items() if name in names}
        self._thumbnail_retry_at = {name: retry for name, retry in self._thumbnail_retry_at.items() if name in names}
        try:
            folder = self.home._regular_path(PREVIEW_DIR)
            keep = {_preview_filename(name) for name in names}
            for path in folder.glob("*.webp"):
                if path.name not in keep:
                    path.unlink(missing_ok=True)
        except (OSError, ValueError) as error:
            log.warning("could not prune sticker previews (%s)", type(error).__name__)

        # A listed set may still be loading. Keep its disk cache until its membership is known.
        unloaded = {sha256(name.encode()).hexdigest() for name in names if name not in self._loaded}
        thumbnails = {
            self._thumbnail_filename(name, item) for name in names if name in self._loaded
            for item in self._loaded[name].stickers if item.thumbnail_source is not None
        }
        try:
            folder = self.home._regular_path(THUMBNAIL_DIR)
            for path in folder.glob("*.webp"):
                if path.name not in thumbnails and path.name.partition("-")[0] not in unloaded:
                    path.unlink(missing_ok=True)
        except (OSError, ValueError) as error:
            log.warning("could not prune sticker thumbnails (%s)", type(error).__name__)

    def _cached_image_exists(self, rel: str, limit: int) -> bool:
        try:
            path = self.home._regular_path(rel)
            return path.is_file() and 0 < path.stat().st_size <= limit
        except (OSError, ValueError):
            return False

    def _cached_image(self, rel: str, limit: int) -> bytes | None:
        try:
            path = self.home._regular_path(rel)
            if path.is_file():
                with path.open("rb") as cached:
                    data = cached.read(limit + 1)
                if 0 < len(data) <= limit:
                    return data
        except (OSError, ValueError) as error:
            log.warning("could not read cached sticker image (%s)", type(error).__name__)
        return None

    def preview(self, name: str) -> bytes | None:
        """Read an existing preview of a listed set. Never contacts Telegram."""
        if name not in self.names()[:MAX_SETS]:
            return None
        return self._cached_image(self._preview_rel(name), PREVIEW_CACHE_BYTES)

    def dashboard_previews(self) -> tuple[list[str], bool]:
        """Return cached sets and schedule missing images when the owner opens Chats."""
        names = self.names()[:MAX_SETS]
        available = [name for name in names if self._cached_image_exists(self._preview_rel(name), PREVIEW_CACHE_BYTES)]
        now = self._now()
        missing = [name for name in names if name not in available and name in self._loaded
                   and self._preview_retry_at.get(name, now) <= now]
        if self._preview_task is None or self._preview_task.done():
            if not missing:
                return available, False
            self._preview_task = self._spawn(self._build_previews(missing))
        return available, True

    async def _download_preview(self, name: str, source: dict) -> Image.Image | None:
        try:
            async with asyncio.timeout(PREVIEW_TIMEOUT):
                _, data = await download(self.bot, source, limit=PREVIEW_SOURCE_BYTES)
            return await asyncio.to_thread(_preview_image, data)
        except Exception as error:
            log.warning("could not fetch sticker preview for %s (%s)", name, type(error).__name__)
            return None

    async def _build_previews(self, names: list[str]) -> None:
        for name in names:
            loaded = self._loaded.get(name)
            if loaded is None:
                continue
            cover = await self._download_preview(name, loaded.thumbnail) if loaded.thumbnail else None
            images = [cover] if cover is not None else []
            if not images:
                for source in loaded.previews:
                    if (image := await self._download_preview(name, source)) is not None:
                        images.append(image)
            # Check again after the downloads. The set might have been removed or replaced meanwhile.
            if self._loaded.get(name) is not loaded or name not in self.names()[:MAX_SETS]:
                continue
            self._preview_retry_at[name] = self._now() + RETRY_AFTER
            if images:
                try:
                    data = _preview_strip(images)
                    if len(data) <= PREVIEW_CACHE_BYTES:
                        self.home.write_file(self._preview_rel(name), data)
                except (OSError, ValueError) as error:
                    log.warning("could not save sticker preview for %s (%s)", name, type(error).__name__)

    def dashboard_set(self, name: str) -> tuple[list[dict] | None, bool] | None:
        """List the set's cards, and queue missing thumbnails only once the owner opens it."""
        if name not in self.names()[:MAX_SETS]:
            return None
        if name not in self._opened:
            self._opened.add(name)
            self.schedule_descriptions()  # describe the rest of this set now that the owner wants to browse it
        loaded = self._loaded.get(name)
        now = self._now()
        rows = None
        if loaded is None:
            missing = self._retry_at.get(name, now) <= now
        else:
            if not self._descriptions_loaded:
                self._load_descriptions()
            rows = [
                {
                    "emoji": item.emoji,
                    "description": self._descriptions.get(item.key) or None,
                    "thumbnail": item.thumbnail_source is not None
                    and self._cached_image_exists(self._thumbnail_rel(name, item), THUMBNAIL_CACHE_BYTES),
                }
                for item in loaded.stickers
            ]
            missing = self._thumbnail_retry_at.get(name, now) <= now and any(
                item.thumbnail_source is not None and not row["thumbnail"]
                for item, row in zip(loaded.stickers, rows)
            )
        if missing and name not in self._thumbnail_tasks:
            self._thumbnail_tasks[name] = self._spawn(self._build_thumbnails(name))
        describing = self._describe_task is not None and not self._describe_task.done()
        return rows, name in self._thumbnail_tasks or bool(describing and rows and any(not row["description"] for row in rows))

    def thumbnail(self, name: str, index: int) -> bytes | None:
        """Read only cached images of current, listed members, without queuing work."""
        loaded = self._loaded.get(name)
        if loaded is None or not 0 <= index < len(loaded.stickers) or name not in self.names()[:MAX_SETS]:
            return None
        item = loaded.stickers[index]
        if item.thumbnail_source is None:
            return None
        return self._cached_image(self._thumbnail_rel(name, item), THUMBNAIL_CACHE_BYTES)

    async def _build_thumbnails(self, name: str) -> None:
        try:
            if name not in self._loaded:
                await self._refresh([name])
                if name in self._loaded:
                    self.schedule_descriptions()
            loaded = self._loaded.get(name)
            if loaded is None:
                return
            for item in loaded.stickers:
                if item.thumbnail_source is None:
                    continue
                async with self._thumbnail_downloads:
                    if self._loaded.get(name) is not loaded:
                        return
                    rel = self._thumbnail_rel(name, item)
                    if self._cached_image_exists(rel, THUMBNAIL_CACHE_BYTES):
                        continue
                    image = await self._download_preview(name, item.thumbnail_source)
                if self._loaded.get(name) is not loaded or name not in self.names()[:MAX_SETS]:
                    return
                if image is not None:
                    try:
                        data = _preview_strip([image])
                        if len(data) <= THUMBNAIL_CACHE_BYTES:
                            self.home.write_file(rel, data)
                    except (OSError, ValueError) as error:
                        log.warning("could not save sticker thumbnail for %s (%s)", name, type(error).__name__)
            self._thumbnail_retry_at[name] = self._now() + RETRY_AFTER
        except asyncio.CancelledError:
            raise
        except Exception as error:
            log.warning("could not prepare sticker set %s (%s)", name, type(error).__name__)
            if name in self.names()[:MAX_SETS]:
                retries = self._retry_at if name not in self._loaded else self._thumbnail_retry_at
                retries[name] = self._now() + RETRY_AFTER
        finally:
            self._thumbnail_tasks.pop(name, None)

    def _described_candidates(self) -> list[StickerItem]:
        """Prioritize the turn note's offered emoji, one sticker per emoji before their variants, then the rest of the
        sets the owner opened on the dashboard (only those: describing stickers Dom can't send costs a media-model call
        each, worth it only for a set the owner wants to browse)."""
        rows = list(self._variants.values())[:MAX_EMOJI]
        offered = [item for rank in zip_longest(*rows) for item in rank if item is not None]
        seen = {item.key for item in offered}
        opened = [self._loaded[name] for name in self.names()[:MAX_SETS] if name in self._opened and name in self._loaded]
        return offered + [item for loaded in opened for item in loaded.stickers if item.key not in seen]

    def _pending(self) -> list[StickerItem]:
        if not self._descriptions_loaded:
            self._load_descriptions()
        now = self._now()
        if self._describer_retry_at is not None and self._describer_retry_at > now:
            return []
        seen: set[str] = set()
        pending: list[StickerItem] = []
        for item in self._described_candidates():
            if item.key in seen or item.key in self._descriptions:
                continue
            seen.add(item.key)
            if self._desc_retry_at.get(item.key, now) > now:
                continue
            pending.append(item)
        return pending

    def schedule_descriptions(self) -> int:
        """Start the single background description task if needed. Returns the count of stickers still to describe."""
        describer = self._describer() if self._describer is not None else None
        if describer is None:
            return 0
        pending = self._pending()
        if not pending:
            return 0
        if self._describe_task is None or self._describe_task.done():
            self._describe_task = self._spawn(self._run_descriptions())
        return len(pending)

    async def _run_descriptions(self) -> None:
        consecutive_failures = 0
        calls = 0
        dirty = False
        try:
            while calls < MAX_DESCRIPTIONS_PER_PASS:
                describer = self._describer() if self._describer is not None else None
                if describer is None:
                    return
                async with self._lock:
                    pending = self._pending()
                    item = pending[0] if pending else None
                if item is None:
                    return

                if item.permanent_skip_reason() is not None:
                    async with self._lock:
                        self._descriptions[item.key] = PERMANENT_SKIP
                        self._desc_retry_at.pop(item.key, None)
                        dirty = True
                        self._save_descriptions()
                        dirty = False
                    continue

                calls += 1
                permanent_skip = False
                spend_capped = False
                raw: str | None = None
                try:
                    req = self._request_context() if self._request_context is not None else nullcontext()
                    async with req:
                        raw = await describer.describe_sticker(item.media_dict())
                except PermanentMediaSkip:
                    permanent_skip = True
                except ModelCallSkipped:
                    spend_capped = True
                except Exception as error:
                    log.warning("sticker description failed for %s (%s)", item.key, type(error).__name__)
                    raw = None

                if spend_capped:
                    log.info("stopping sticker description pass: spend cap reached")
                    return

                desc = _clean_description(raw)
                async with self._lock:
                    now = self._now()
                    if permanent_skip:
                        self._descriptions[item.key] = PERMANENT_SKIP
                        self._desc_retry_at.pop(item.key, None)
                        dirty = True
                        self._save_descriptions()
                        dirty = False
                    elif desc:
                        self._descriptions[item.key] = desc
                        self._desc_retry_at.pop(item.key, None)
                        self._describer_retry_at = None
                        consecutive_failures = 0
                        dirty = True
                        self._save_descriptions()
                        dirty = False
                    else:
                        self._desc_retry_at[item.key] = now + RETRY_AFTER
                        consecutive_failures += 1
                        if consecutive_failures >= MAX_CONSECUTIVE_DESC_FAILURES:
                            self._describer_retry_at = now + RETRY_AFTER
                            return
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("background sticker description pass failed")
        finally:
            if dirty:
                self._save_descriptions()

    async def refresh(self) -> None:
        """Load the listed sets and schedule background descriptions. Never raises."""
        try:
            async with self._lock:
                try:
                    names = self._names()
                except (OSError, ValueError) as error:
                    log.warning("could not read sticker sets: %s", type(error).__name__)
                    return
            await self._refresh(names)
            async with self._lock:
                self.schedule_descriptions()
        except Exception:
            log.exception("could not refresh stickers")

    async def refresh_descriptions(self) -> int:
        """Clear cached descriptions of listed stickers and schedule a background refresh."""
        async with self._lock:
            names = self._names()
        await self._refresh(names)
        async with self._lock:
            if not self._descriptions_loaded:
                self._load_descriptions()
            removed = False
            for item in self._described_candidates():
                if self._descriptions.pop(item.key, None) is not None:
                    removed = True
                self._desc_retry_at.pop(item.key, None)
            self._describer_retry_at = None
            if removed:
                self._save_descriptions()
            return self.schedule_descriptions()

    async def change(self, action: str, name: str) -> str:
        name = set_name(name)
        if action == "add":
            async with self._lock:
                names = self._names()
                if name in names:
                    return f"Sticker set already listed: {name}"
                if len(names) >= MAX_SETS:
                    raise ValueError(f"At most {MAX_SETS} sticker sets can be listed.")
            items = await self._fetch(name)
            async with self._lock:
                if items is None:
                    self._retry_at[name] = self._now() + RETRY_AFTER
                    raise ValueError("Could not load that sticker set from Telegram.")
                names = self._names()
                if name in names:
                    return f"Sticker set already listed: {name}"
                if len(names) >= MAX_SETS:
                    raise ValueError(f"At most {MAX_SETS} sticker sets can be listed.")
                self._retry_at.pop(name, None)
                updated = [*names, name]
                self.home.write_sticker_sets(updated)
                self._loaded[name] = items
                self._loaded = {set_id: self._loaded[set_id] for set_id in updated[:MAX_SETS] if set_id in self._loaded}
                self._rebuild_index()
                pending = self.schedule_descriptions()
            if pending:
                noun = "sticker" if pending == 1 else "stickers"
                return f"Added sticker set {name} (describing {pending} {noun} in the background)"
            return f"Added sticker set {name}"

        async with self._lock:
            names = self._names()
            if name not in names:
                return f"Sticker set is absent: {name}"
            names.remove(name)
            self.home.write_sticker_sets(names)
            self._loaded = {set_id: self._loaded[set_id] for set_id in names[:MAX_SETS] if set_id in self._loaded}
            self._rebuild_index()
            self._prune_previews(names[:MAX_SETS])
            return f"Removed sticker set {name}"

    def sendable(self) -> dict[str, list[str]]:  # see resolve_sticker for how a pick is looked up
        """Sticker choices: every loaded sticker of an emoji under the emoji itself, and each described one of an emoji
        with several stickers also alone under the emoji plus its number (📚2), which is how Dom picks the one whose
        description he read."""
        if not self._descriptions_loaded:
            self._load_descriptions()
        result: dict[str, list[str]] = {}
        for emoji, items in self._variants.items():
            result[emoji] = [item.file_id for item in items]
            if len(items) > 1:
                for number, item in enumerate(items, 1):
                    if self._descriptions.get(item.key):
                        result[f"{emoji}{number}"] = [item.file_id]
        return result

    def _picks(self, emojis: list[str], about: str) -> set[tuple[str, int]]:
        """The (emoji, number) of the few described stickers the note spells out: those whose description shares the
        most words with `about` (the message being answered), the rest drawn afresh every PICK_ROTATION so each one
        comes round. Every sticker stays sendable whether or not it is spelt out."""
        words = notes.topic_words(about)
        turn = int(self._now().timestamp() // PICK_ROTATION.total_seconds())
        ranked = sorted(
            (-len(words & notes.topic_words(desc)), sha256(f"{turn}:{item.key}".encode()).digest(), emoji, number)
            for emoji in emojis
            for number, item in enumerate(self._variants[emoji], 1)
            if (desc := self._descriptions.get(item.key))
        )
        return {(emoji, number) for _, _, emoji, number in ranked[:NOTE_PICKS]}

    def turn_note(self, about: str = "") -> str:
        """The stickers on offer: every emoji and a few descriptions, with how many more an emoji holds beside them."""
        if not self._descriptions_loaded:
            self._load_descriptions()
        emojis = list(self._variants)[:MAX_EMOJI]
        if not emojis:
            return ""
        picks = self._picks(emojis, about)
        offered, described_any, numbered = [], False, False
        for emoji in emojis:
            items = self._variants[emoji]
            shown = [
                (n, _short(desc)) for n, item in enumerate(items, 1)
                if (emoji, n) in picks and (desc := self._descriptions.get(item.key))
            ]
            if not shown:
                offered.append(emoji)
                continue
            described_any = True
            if len(items) == 1:
                offered.append(f"{emoji} ({shown[0][1]})")
                continue
            numbered = True
            listed = [f"{emoji}{n} {desc}" for n, desc in shown]
            if len(items) > len(shown):
                listed.append(f"{len(items) - len(shown)} more")
            offered.append(f"{emoji} ({'; '.join(listed)})")
        note = (
            'Optional action "sticker": choose one of these emoji to send after the bubbles: '
            + ("; " if described_any else ", ").join(offered)
        )
        if numbered:
            note += ('. Put the emoji alone in "sticker" for any of its stickers, or the emoji with its number in "sticker" '
                     "for that exact one; never write these in a bubble")
        return note


def _short(description: str) -> str:
    """A description cut at a word to fit the turn note."""
    if len(description) > NOTE_PICK_CHARS:
        description = description[:NOTE_PICK_CHARS + 1].rsplit(" ", 1)[0][:NOTE_PICK_CHARS]
    return description.rstrip(" .,;:")


_NUMBERED = re.compile(r"^(?P<emoji>\D+?)\s*\d+$")


def plain_emoji(text: str) -> bool:
    """Short text with no letters, digits or spaces: safe to send on its own when a sticker cannot be."""
    return 0 < len(text) <= 8 and not any(ch.isalnum() or ch.isspace() for ch in text)


def resolve_sticker(stickers: Mapping[str, Sequence[str]] | None, raw: str | None) -> tuple[Sequence[str], str] | None:
    """What Dom wrote in "sticker" -> (stickers to pick from, the plain emoji), or None when nothing matches.

    A numbered pick (📚2) that is not on offer (out of range, not described yet) falls back to any sticker of that
    emoji. The emoji returned never carries the number, so it is what gets stored and, failing everything, sent."""
    key = (raw or "").strip()
    if not key:
        return None
    table = stickers or {}
    match = _NUMBERED.match(key)
    base = match["emoji"].strip() if match else key
    if key in table:
        return table[key], base
    if base in table:
        return table[base], base
    return None


def sticker_fallback(raw: str | None) -> str | None:
    """The text to send when a sticker could not be: the bare emoji, never a number or words."""
    key = (raw or "").strip()
    match = _NUMBERED.match(key)
    base = match["emoji"].strip() if match else key
    return base if plain_emoji(base) else None
