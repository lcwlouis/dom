"""Keep the bot's global profile photo in sync with the Everywhere preset."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta
from collections.abc import Callable, Iterable
from typing import TYPE_CHECKING

from aiogram.exceptions import TelegramAPIError
from aiogram.types import BufferedInputFile, InputProfilePhotoStatic

from dom.studio.client import LOST_AFTER, describe_problems
from dom.studio.policy import SWITCH_KINDS, SWITCH_LABELS, local, outfits, switch_servable, unserved
from dom.studio.refusals import tell_owner_if_refusing
from dom.traits import vibe

if TYPE_CHECKING:
    from dom.config import Config
    from dom.telegram.handlers import App

log = logging.getLogger(__name__)
PROFILE_AT = "studio:profile_at"
PROFILE_OUTFIT = "studio:profile_outfit"
PROFILE_RETRY = timedelta(hours=1)
LOST_TOLD = "studio:lost_told"  # the `away_since` (ISO) of the outage the owner was told is lost, until the studio is back


async def maintain(app: App) -> None:
    """One background loop owns health refresh and profile updates."""
    while True:
        try:
            if app.studio is not None and app.config.studio.enabled:
                await app.studio.refresh()
                await tell_owner_if_away(app)
                await tell_owner_if_refusing(app)
                await sync_profile(app)
        except Exception as error:
            log.warning("studio maintenance failed (%s)", type(error).__name__)
        await asyncio.sleep(10)


async def tell_owner_if_away(app: App) -> None:
    """One owner event when the studio has been away for LOST_AFTER, and one when it answers again. They enter Dom's DM
    history like any failure of his own work, so he can say why there are no voice notes. `LOST_TOLD` keeps the start of
    the outage the owner was told about, so a restart in the middle of it neither tells it twice (the restarted client
    finds the studio away again with a new start) nor loses the "back". A restarted client has not probed yet: it is
    back only once a probe has answered."""
    client = app.studio
    if client is None or app.owner_id is None:
        return
    since, told = client.away_since, await app.store.kv_get(LOST_TOLD)
    if since is not None and told is None and client.away_for >= LOST_AFTER:
        zone = app.dispatch.now().tzinfo
        down = await asyncio.to_thread(
            unserved, app.config.studio, _has_key(app.config, app.running_chat_keys()), studio_up=False)
        await app.store.record_owner_event_once(
            f"studio-lost:{since:%Y%m%d%H%M}",
            f"The studio host has not answered since {since.astimezone(zone):%H:%M}: "
            + (f"{_and(down)} can't be made until it does." if down else "nothing Dom sends is held up, since cloud backups cover what is on."),
        )
        await app.store.kv_set(LOST_TOLD, since.isoformat())
    elif since is None and told is not None and client.health is not None:
        await app.store.record_owner_event_once(f"studio-back:{datetime.fromisoformat(told):%Y%m%d%H%M}", "The studio host answers again: voice, video and image notes are back.")
        await app.store.kv_delete(LOST_TOLD)


def _and(labels: list[str]) -> str:
    return labels[0] if len(labels) == 1 else f"{', '.join(labels[:-1])} and {labels[-1]}"


async def sync_profile(app: App) -> None:
    config = app.config.studio
    client = app.studio
    if client is None or not client.ready or not config.enabled or not config.profile_photo_follows_preset:
        return
    now = app.dispatch.now()
    stamp = await app.store.kv_get(PROFILE_AT)
    # The first sync after the switch is turned on may happen at once (the stamp is cleared then); after that the
    # photo changes at most once per the chosen interval, and only when the outfit has changed.
    if stamp and now - datetime.fromisoformat(stamp) < timedelta(days=config.profile_photo_every_days):
        return
    wardrobe = outfits(config, (await vibe(app.home, app.store, now)).preset)
    if not wardrobe or wardrobe[0] == await app.store.kv_get(PROFILE_OUTFIT):
        return
    outfit = wardrobe[0]
    data = await client.portrait(outfit)
    if not data or not app.config.studio.enabled or not app.config.studio.profile_photo_follows_preset:
        return
    current = outfits(app.config.studio, (await vibe(app.home, app.store, app.dispatch.now())).preset)
    if not current or current[0] != outfit:
        return
    # Persist the attempt first. Telegram may apply a photo even if its response is lost.
    await app.store.kv_set(PROFILE_AT, app.dispatch.now().isoformat())
    try:
        await app.bot.set_my_profile_photo(photo=InputProfilePhotoStatic(
            photo=BufferedInputFile(data, filename="portrait.png"),
        ))
    except TelegramAPIError:
        log.warning("studio profile photo update failed")
        # A refused change is tried again after an hour instead of a whole interval.
        retry = app.dispatch.now() - timedelta(days=config.profile_photo_every_days) + PROFILE_RETRY
        await app.store.kv_set(PROFILE_AT, retry.isoformat())
    else:
        await app.store.kv_set(PROFILE_OUTFIT, outfit)


SWITCH_NAMES = {switch: label.removeprefix("the ").capitalize() for switch, label in SWITCH_LABELS.items()}


def _has_key(config: Config, running: Iterable[str] = ()) -> Callable[[str], bool]:
    running = tuple(running)

    def has_key(name: str) -> bool:
        try:  # a backup whose key is also chat's (on disk or still running) never serves, as dispatch decides
            return bool(config.media_secret(name, extra_chat_values=running))
        except (OSError, ValueError):
            return False
    return has_key


def local_switches(app: App) -> set[str]:
    client = app.studio
    if client is None or not client.ready:
        return set()
    return {name for name, kinds in SWITCH_KINDS.items() if not kinds or any(client.can(kind) for kind in kinds)}


def switch_states(config: Config, ready: set[str]) -> dict[str, str]:
    """Each studio switch: off, available, unavailable for now, or on with nothing set up to serve it. A backup counts
    once its key has a value. Reads .env, so run it off the event loop."""
    studio, has_key = config.studio, _has_key(config)
    states = {}
    for switch in SWITCH_NAMES:
        if not getattr(studio, switch):
            state = "off"
        elif switch_servable(studio, switch, has_key, studio_up=switch in ready):
            state = "available"
        elif local(studio):
            state = "unavailable for now"
        else:
            state = "on, but nothing can make them yet"
        states[switch] = state
    return states


def availability(config: Config, ready: set[str]) -> list[str]:
    """One line per studio switch for the owner's status. Reads .env, so run it off the event loop."""
    return [f"{SWITCH_NAMES[switch]}: {state}" for switch, state in switch_states(config, ready).items()]


async def unserved_note(app: App) -> str:
    labels = await asyncio.to_thread(unserved, app.config.studio, _has_key(app.config))
    if not labels:
        return ""
    return (f"On, but nothing can make them: {', '.join(labels)}. Set up the studio or a cloud backup; "
            "Dom sends text instead meanwhile.")


async def status_text(app: App) -> str:
    """The owner's /studio reply: availability per kind and today's counts. Machinery (workers, memory, outage times,
    providers) stays on the dashboard."""
    studio = app.config.studio
    if not any(getattr(studio, switch) for switch in SWITCH_NAMES) and not local(studio) and not studio.fallbacks:
        return "Media generation is off."
    lines = await asyncio.to_thread(availability, app.config, local_switches(app))
    if app.studio is not None and (problems := app.studio.problems):
        lines.append("Last failed: " + ", ".join(f"{what} ({why})" for what, why in describe_problems(problems)))
    count, rows = await app.store.studio_usage(app.owner_id, app.dispatch.now())
    since = app.dispatch.now() - timedelta(days=1)
    owner = sum(stamp > since for _, stamp in rows)
    lines.append(f"Past 24 hours: {owner} in this chat · {count} across chats")
    now = app.dispatch.now()
    for event in await app.event_days.listing(now):
        if event["cancelled_at"] is None and event["day"] >= app.event_days.local_date(now).isoformat():
            lines.append(f"Event day {event['day']}: {event['title']} (limits up to {event['multiplier']:g}×)"
                         + (", on now" if event["active"] else ""))
    return "\n".join(lines)
