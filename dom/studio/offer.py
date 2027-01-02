"""What one turn may send: the media kinds its note offers, the words that say so, and a nudge at a good moment.

Offering a kind only tells the model it exists now. Limits, spend, privacy and the scope's switches are checked again when
the reply is sent (dom.telegram.executor)."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from datetime import datetime, tzinfo
from typing import TYPE_CHECKING, Any, get_args

from dom import turn_log
from dom.models import Scope, StoredMessage
from dom.studio.cloud import keyed_kinds
from dom.studio.moments import NudgeGate, good_moment
from dom.studio.policy import (
    HELD_NAMES, NUDGE_NAMES, UNAVAILABLE_NOTE, Kind, enabled, held_back, nudge_line, outfits, turn_note,
)
from dom.traits import Preset

if TYPE_CHECKING:
    from dom.telegram.handlers import App

# What the turn note calls each studio kind; both video kinds are round videos to Dom.
LABELS = {"voice": "voice notes", "video_note": "round videos", "special": "round videos", "photo": "photos"}


@dataclass(frozen=True)
class MediaOffer:
    kinds: frozenset[str] = frozenset()  # media kinds this turn's note offers
    note: str = ""  # what the turn note says about them, each line on its own, or "" when media never comes up
    nudge: str = ""  # the good-moment nudge inside `note`, when this turn is one (v0.9.5)


NOTHING = MediaOffer()


async def media_offer(
    app: App, chat_id: int, scope: Scope, newest: StoredMessage | None, window: list[StoredMessage], answered: str,
    preset: Preset | None, now: Callable[[], datetime], tz: tzinfo, nudges: NudgeGate,
    spawn: Callable[[Coroutine[Any, Any, Any]], Any], *, opener: bool, allow_media: bool, busy: bool, private_offered: bool,
) -> MediaOffer:
    """`answered` is every unread human message the turn answers. `busy` and `private_offered` rule out a good moment
    (dom.studio.moments.good_moment)."""
    if app.studio is None and app.cloud_studio is None:
        return NOTHING
    config = app.config
    # Kinds switched on for this scope that something could serve: the local studio once set up, else a
    # backup whose key holds a value (the key lookup reads .env). With none, media never comes up.
    switched_on = {kind for kind in get_args(Kind) if enabled(config.studio, scope, kind)}
    local_kinds = {kind for kind in switched_on if app.studio is not None and app.studio.can(kind)}
    needs_backup = switched_on - local_kinds
    keyed = await asyncio.to_thread(
        keyed_kinds, config, needs_backup, app.running_chat_keys(),
    ) if needs_backup and app.cloud_studio is not None else set()
    usable = switched_on if app.studio is not None else keyed
    if not usable:
        return NOTHING
    note = ""
    media_allowed = allow_media and (not opener or config.studio.proactive)
    remaining = {}
    if media_allowed and (local_kinds or keyed):
        remaining = await app.studio_quota.remaining(config.studio, scope, chat_id, now())
        remaining = {kind: count for kind, count in remaining.items() if kind in local_kinds or kind in keyed}
    offered = frozenset(remaining)
    if media_allowed and app.studio is not None and not app.studio.ready and app.studio.away_since and usable - keyed:
        # Away, so the kinds only the studio makes are not offered and nothing would ever ask for them,
        # which is what reaches the executor's early probe. Look in the background instead, so the
        # reply waits for nothing (the client probes at most once every EARLY_PROBE_GAP).
        spawn(app.studio.probe_early())
    if sendable := [label for kind, label in LABELS.items() if kind in offered]:
        note += f"\ncan send: {', '.join(dict.fromkeys(sendable))}"
    # Without a note, Dom sees his past media in the window and may imitate it in text: say it's not now.
    event = await app.event_days.today(now()) if remaining else None
    event_note = ""
    if event:  # the title was declared in the owner DM: only that chat hears it, the rest a generic line
        what = f" you declared ({event['title']})" if scope == "owner_dm" else ""
        event_note = f"Today is an event day{what}: your media limits are raised, so a few more than usual are fine."
    nudge = ""
    # When `studio.proactive` is on, code marks a good moment at any pace and the note says so plainly,
    # only for kinds already on offer, spaced and drawn by pace (dom.studio.policy.NUDGE_PACE).
    if config.studio.proactive and (nudgeable := offered & NUDGE_NAMES.keys()):
        _, delivered = await app.store.studio_usage(chat_id, now())
        moment = good_moment(
            newest, answered, window, now(), tz, opener=opener, busy=busy, private_offered=private_offered,
            last_media=max((stamp for _, stamp in delivered), default=None),
        )
        # The claim starts the chat's spacing before the note carries the nudge (NudgeGate.claim).
        if moment is not None and await nudges.claim(chat_id, scope, now(), config.studio.spontaneity):
            nudge = nudge_line(moment, nudgeable)
            turn_log.step("Media nudge")
            turn_log.event("media_nudge", moment=moment, kinds=sorted(nudgeable))
    said = turn_note(remaining, outfits(config.studio, preset), event_note, config.studio.spontaneity, nudge)
    said = said or UNAVAILABLE_NOTE
    same = {"video_note"} if "special" in offered else set()  # a special is a round video too, so they aren't held back
    # Only kinds that could be made now: an away studio, an opener or a private reply is never explained.
    if media_allowed and not opener and (held := (local_kinds | keyed) - offered - same) & HELD_NAMES.keys():
        where = await app.studio_quota.standing(config.studio, scope, chat_id, now())
        if why := held_back(where, held, now(), sending=app.studio_quota.sending(chat_id)):
            said += f"\n{why}"
    return MediaOffer(offered, f"{note}\n{said}", nudge)
