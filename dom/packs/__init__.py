"""Local-knowledge packs: everyday facts and usage rules for a country, shipped as `<COUNTRY>.md` beside this file.

A pack is copied once into `memory/LOCAL.md` (owner-editable, read in every chat after HABITS.md). Deleting that file
turns it off; nothing in code depends on it.
"""

from __future__ import annotations

import asyncio
import logging
from importlib import resources
from typing import TYPE_CHECKING

from dom.home import LOCAL, Home, PrivateAccessError
if TYPE_CHECKING:
    from dom.store import Store

log = logging.getLogger(__name__)
SEEDED_KEY = "local:seeded"


def pack_text(country: str) -> str | None:
    """The shipped pack for a two-letter country code, or None when there is none."""
    code = country.strip().upper()
    if len(code) != 2 or not code.isalpha():
        return None
    path = resources.files("dom") / "packs" / f"{code}.md"
    return path.read_text(encoding="utf-8") if path.is_file() else None


async def seed_local_pack(home: Home, store: Store, country: str) -> bool:
    """Copy the pack for `country` into memory/LOCAL.md, once. Returns True when it was written.

    Nothing is written over an existing file, and a pack that was seeded before is never put back (the owner may
    have deleted it). A file already in place counts as seeded, so deleting it later does not bring the pack back."""
    text = pack_text(country)
    if text is None or await store.kv_get(SEEDED_KEY):
        return False
    scoped = home.scoped(allow_private=False)
    try:
        exists = await asyncio.to_thread(scoped._regular_path(LOCAL).exists)
        if not exists:
            await asyncio.to_thread(scoped._write_regular, LOCAL, text)
    except (OSError, PrivateAccessError, ValueError) as error:
        log.warning("could not seed %s: %s", LOCAL, error)
        return False
    await store.kv_set(SEEDED_KEY, country.strip().upper())
    return not exists
