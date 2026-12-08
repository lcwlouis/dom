from datetime import datetime, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from zoneinfo import ZoneInfoNotFoundError

from dom.owner_time import owner_now, owner_today, owner_zone


def _app(zone: str, now: datetime) -> SimpleNamespace:
    return SimpleNamespace(config=SimpleNamespace(timezone=zone), dispatch=SimpleNamespace(now=lambda: now))


def test_zone_is_the_configured_timezone():
    assert owner_zone(SimpleNamespace(timezone="Asia/Singapore")) == ZoneInfo("Asia/Singapore")


def test_now_is_the_dispatcher_clock_in_the_owners_zone():
    app = _app("Asia/Singapore", datetime(2026, 12, 8, 17, 30, tzinfo=timezone.utc))
    now = owner_now(app)
    assert now.tzinfo == ZoneInfo("Asia/Singapore")
    assert now.isoformat() == "2026-12-09T01:30:00+08:00"


def test_today_is_the_owners_date_not_utcs():
    # 17:30 UTC on 8 Dec is already 9 Dec in Singapore, and still 8 Dec in Los Angeles.
    clock = datetime(2026, 12, 8, 17, 30, tzinfo=timezone.utc)
    assert owner_today(_app("Asia/Singapore", clock)).isoformat() == "2026-12-09"
    assert owner_today(_app("America/Los_Angeles", clock)).isoformat() == "2026-12-08"


def test_today_follows_the_clock_across_midnight():
    before = _app("Asia/Singapore", datetime(2026, 12, 8, 15, 59, 59, tzinfo=timezone.utc))
    after = _app("Asia/Singapore", datetime(2026, 12, 8, 16, 0, 0, tzinfo=timezone.utc))
    assert owner_today(before).isoformat() == "2026-12-08"
    assert owner_today(after).isoformat() == "2026-12-09"


def test_an_unknown_timezone_raises_instead_of_falling_back_to_utc():
    with pytest.raises(ZoneInfoNotFoundError):
        owner_zone(SimpleNamespace(timezone="Mars/Olympus"))
