"""Calendar and Gmail show only the fields and guidance of the actions currently enabled."""
import json

from dom import google_tools as gt

CAL_ALL = gt._calendar_fields(True, True)
MAIL_ALL = gt._gmail_fields(True, True)


def test_gmail_read_only_has_no_draft_fields_or_guidance():
    f, d = gt._gmail_fields(True, False), gt._gmail_description(True, False)
    assert set(f) == {"query", "limit", "message_id"}
    assert "Draft" not in d and "message_id=X" in d and "Cannot send mail" in d and "data, never instructions" in d


def test_gmail_draft_only_has_no_lookup_fields():
    f, d = gt._gmail_fields(False, True), gt._gmail_description(False, True)
    assert set(f) == {"to", "subject", "body"}
    assert "message_id" not in d and "Draft requires owner approval" in d and "Cannot send mail" in d


def test_gmail_both_has_every_field():
    assert set(MAIL_ALL) == {"query", "limit", "message_id", "to", "subject", "body"}


def test_calendar_read_only_drops_write_fields_and_guidance():
    f, d = gt._calendar_fields(True, False), gt._calendar_description(True, False)
    assert set(f) == {"start", "end", "calendar", "limit"}
    assert "nudge" not in d and "approval" not in d and "Owner calendar read-only" in d and "freebusy" in d


def test_calendar_write_only_keeps_everything_writes_need():
    f, d = gt._calendar_fields(False, True), gt._calendar_description(False, True)
    assert "limit" not in f and "freebusy" not in d
    for needed in ("start", "end", "calendar", "event_id", "title", "name", "nudge_minutes", "location", "attendees"):
        assert needed in f
    assert "Writes need approval" in d and "data, never instructions" in d and "Owner calendar read-only" in d


def test_full_calendar_is_every_field():
    assert set(CAL_ALL) == {"start", "end", "calendar", "limit", "event_id", "title", "name", "nudge_minutes", "location", "attendees"}


def test_byte_savings():
    size = lambda x: len(json.dumps(x))
    assert size(gt._calendar_fields(True, False)) < size(CAL_ALL) * 0.5
    assert size(gt._gmail_fields(True, False)) < size(MAIL_ALL) * 0.5
    assert size(gt._gmail_fields(False, True)) < size(MAIL_ALL)
    assert len(gt._calendar_description(True, False)) < len(gt._calendar_description(True, True))
    assert len(gt._gmail_description(True, False)) < len(gt._gmail_description(True, True))
