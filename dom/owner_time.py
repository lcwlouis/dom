"""The owner's local time: the configured `timezone`, applied to the dispatcher's clock.

Anything that needs "now" or "today" for the owner reads it here, so the fake clock in tests and the one zone in the
config are the only inputs. New code uses these; the older `ZoneInfo(config.timezone)` call sites move over later.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

if TYPE_CHECKING:
    from dom.telegram.handlers import App
    from dom.config import Config


def aware(value: str) -> datetime:
    """A stored ISO-8601 stamp as an aware time: one with no zone is UTC. Raises ValueError for anything else."""
    instant = datetime.fromisoformat(value)
    return instant if instant.tzinfo else instant.replace(tzinfo=timezone.utc)


def aware_or_none(value: str | None) -> datetime | None:
    """`aware`, or None for a missing or unreadable stamp."""
    if not value:
        return None
    try:
        return aware(value)
    except (TypeError, ValueError):
        return None


def owner_zone(config: Config) -> ZoneInfo:
    """The configured timezone. An unknown name raises, as `ZoneInfo` does, rather than quietly meaning UTC."""
    return ZoneInfo(config.timezone)


def owner_now(app: App) -> datetime:
    """The dispatcher's clock, in the owner's timezone."""
    return app.dispatch.now().astimezone(owner_zone(app.config))


def owner_today(app: App) -> date:
    """The owner's calendar date right now."""
    return owner_now(app).date()


# The owner's night ends at 06:00: before then the day still going on is yesterday's date (a nightly job run at 01:00
# belongs to it), and "tomorrow" is the day they wake up to, today's calendar date (R3-5). One meaning for the reminder
# check, the reply check and the turn note.
NIGHT_ENDS = time(6)


def tomorrow(now: datetime) -> date:
    """The day the owner's "tomorrow" means at `now` (their local time): after their sleep."""
    return now.date() + timedelta(days=0 if now.time() < NIGHT_ENDS else 1)


def day_words(now: datetime) -> str:
    """The turn note's line on what "today" and "tomorrow" mean at `now` (the owner's local time)."""
    if now.time() >= NIGHT_ENDS:
        return f'"Today" is {day_label(now, year=False)}; "tomorrow" means {day_label(tomorrow(now), year=False)}.'
    return (
        "It is after midnight and the owner's night isn't over: \"tonight\" is the night going on now, "
        f'and "tomorrow" means {day_label(tomorrow(now), year=False)}, the day after their sleep, which is today\'s '
        f"date. Whenever you name a day for a reminder or a plan, name the date too (\"later today, "
        f'{day_label(now, year=False)}"), so it can\'t be read two ways.'
    )


def day_label(value: date | datetime | str, *, clock: bool = False, year: bool = True) -> str:
    """A date as Dom writes it, with its weekday worked out here: "Mon 21 Dec 2026" (", 09:00" with `clock`). A model
    left to name the weekday of a date it was given guesses, and once said Sunday for a Monday. A string is ISO-8601."""
    if isinstance(value, str):
        value = datetime.fromisoformat(value) if clock else date.fromisoformat(value[:10])
    label = f"{value:%a} {value.day} {value:%b}" + (f" {value.year}" if year else "")
    return f"{label}, {value:%H:%M}" if clock and isinstance(value, datetime) else label
