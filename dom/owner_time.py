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
