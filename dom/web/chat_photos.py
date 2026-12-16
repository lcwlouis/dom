"""Small, transient Telegram chat portraits for the owner's dashboard."""

from __future__ import annotations

import asyncio
import io

from aiogram.exceptions import TelegramRetryAfter
from PIL import Image


def _portrait(source: bytes) -> bytes:
    # Return only pixels from the small chat image, never a file id, metadata or a Telegram URL.
    with Image.open(io.BytesIO(source)) as photo:
        if max(photo.size) > 512:
            return b""
        photo.thumbnail((96, 96))
        output = io.BytesIO()
        rgb = photo.convert("RGB")
        rgb.info.clear()  # Pillow otherwise copies the JPEG comment across conversions.
        rgb.save(output, format="JPEG", quality=85)
        return output.getvalue()


class ChatPhotos:
    """Cache hits and misses briefly in this dashboard process only. Honour bot backoff."""

    def __init__(self) -> None:
        self._photos: dict[int, bytes] = {}
        self._locks = [asyncio.Lock() for _ in range(3)]
        self._retry_at = 0.0

    async def read(self, bot, chat_id: int) -> bytes:
        loop = asyncio.get_running_loop()
        # Limit simultaneous lookups and coalesce the header and list for the same chat.
        async with self._locks[chat_id % len(self._locks)]:
            if chat_id in self._photos:
                return self._photos[chat_id]
            if loop.time() < self._retry_at or len(self._photos) >= 128:
                return b""
            image = b""
            try:
                async with asyncio.timeout(5):
                    chat = await bot.get_chat(chat_id)
                    if chat.photo:
                        stream = await bot.download(chat.photo.small_file_id)
                        if stream:
                            raw = stream.read(256 * 1024 + 1)
                            if len(raw) <= 256 * 1024:
                                image = await asyncio.to_thread(_portrait, raw)
            except TelegramRetryAfter as exc:
                self._retry_at = loop.time() + exc.retry_after
            except Exception:
                # Telegram may not expose a picture. Never interrupt Chat or log a file URL.
                pass
            self._photos[chat_id] = image
            loop.call_later(300 if image else 60, self._photos.pop, chat_id, None)
            return image
