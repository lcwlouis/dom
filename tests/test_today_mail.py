"""Travel is read-only and private to the owner dashboard, including on a partial read."""
from datetime import datetime
from unittest.mock import AsyncMock

import pytest

from dom import today_mail
from test_google import database_text, mail, ready, setup

SECRET = "passenger Canary Wren, cabin 4900, contact me at sea"
CLOSES = "Online check-in closes 48 hours before departure."
SAILING = "Departure: 2026-01-04T13:30:00+08:00"


@pytest.mark.parametrize(("text", "expected"), [
    ("Check-in closes at 2026-01-02 05:30Z", "2026-01-02T05:30:00+00:00"),
    ("Boarding starts at 2026-01-02T12:30:00+07:00", "2026-01-02T12:30:00+07:00"),
    (CLOSES + "\n" + SAILING, "2026-01-02T13:30:00+08:00"),
    (SAILING, "2026-01-04T13:30:00+08:00"),
    (CLOSES, None),
    (SAILING + "\n" + SAILING, None),
    ("Check-in closes at 2026-01-02 05:30", None),
    ("Check-in closes at 2026-02-29 05:30Z", None),
    ("Check-in closes at 2026-01-02 05:30-00:00", None),
    (SAILING + "\nSubject to change.", None),
    (CLOSES + "\n" + SAILING + "\nDeparture: 2026-01-05T13:30:00+08:00", None),
    ("Check-in closes at 2026-01-05T13:30+08:00\n" + SAILING, None),
    ("Boarding time: 11:00\n[cut]", None),
])
def test_a_dashboard_time_needs_one_unqualified_anchor(text, expected):
    detail, at = today_mail.timing("Cruise", text)
    assert (at.isoformat() if at else None) == expected
    if text == CLOSES:
        assert detail == CLOSES


async def test_read_only_bounded_travel_results_are_not_written_to_memory(setup):
    app, fake, _ = await ready(setup, "gmail_read")
    subject = "Our January cruise"
    fake.messages = {
        "m1": mail("m1", subject, CLOSES + "\n" + SAILING + "\n" + SECRET, attachments=("passports.pdf",)),
        "m2": mail("m2", "Cruise without a date", CLOSES),
        "m3": mail("m3", "Cruise cancelled", SAILING),
        "m4": mail("m4", "Outside the bound", SAILING),
    }
    before = AsyncMock()
    result = await today_mail.read(app, before)
    assert result["status"] == "ok"
    assert before.await_count == 4  # search and the three bodies
    [query] = fake.sent("GET", "/messages")
    assert query.url.params["q"] == today_mail.QUERY
    assert query.url.params["maxResults"] == "3"
    assert not fake.sent("GET", "/messages/m4") and not fake.sent("POST", "/drafts")
    trip, relative, changed = result["items"]
    assert trip["title"] == subject and trip["href"] == "https://mail.google.com/mail/#all/m1"
    assert datetime.fromisoformat(trip["at"]) == datetime.fromisoformat("2026-01-02T05:30:00Z")
    assert relative["at"] is None and relative["detail"] == CLOSES
    assert changed["at"] is None and "Gmail" in changed["detail"]
    assert SECRET not in repr(result) and "passports" not in repr(result)
    rows = database_text(app)
    assert subject not in rows and SECRET not in rows
    assert not app.bot.of("send")


async def test_revocation_after_listing_prevents_the_first_body(setup):
    app, fake, _ = await ready(setup, "gmail_read")
    fake.messages = {"m1": mail("m1", "Cruise", CLOSES)}

    async def before():
        if fake.sent("GET", "/messages"):
            raise PermissionError("revoked")

    with pytest.raises(PermissionError):
        await today_mail.read(app, before)
    assert not fake.sent("GET", "/messages/m1")
