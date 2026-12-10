"""The owner's local time: the configured `timezone`, applied to the dispatcher's clock.

Anything that needs "now" or "today" for the owner reads it here, so the fake clock in tests and the one zone in the
config are the only inputs. New code uses these; the older `ZoneInfo(config.timezone)` call sites move over later.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

if TYPE_CHECKING:
    from dom.telegram.handlers import App
    from dom.config import Config


def owner_zone(config: Config) -> ZoneInfo:
    """The configured timezone. An unknown name raises, as `ZoneInfo` does, rather than quietly meaning UTC."""
    return ZoneInfo(config.timezone)


def owner_now(app: App) -> datetime:
    """The dispatcher's clock, in the owner's timezone."""
    return app.dispatch.now().astimezone(owner_zone(app.config))


def owner_today(app: App) -> date:
    """The owner's calendar date right now."""
    return owner_now(app).date()


def day_label(value: date | datetime | str, *, clock: bool = False, year: bool = True) -> str:
    """A date as Dom writes it, with its weekday worked out here: "Mon 21 Dec 2026" (", 09:00" with `clock`). A model
    left to name the weekday of a date it was given guesses, and once said Sunday for a Monday. A string is ISO-8601."""
    if isinstance(value, str):
        value = datetime.fromisoformat(value) if clock else date.fromisoformat(value[:10])
    label = f"{value:%a} {value.day} {value:%b}" + (f" {value.year}" if year else "")
    return f"{label}, {value:%H:%M}" if clock and isinstance(value, datetime) else label
