"""Travel on Today. Bounded, read-only and independent of Dom's chat or memory.

Keep the subject and a link built from Gmail's own id. A time gets a spot on
the calendar only if the message supplies the date, time and UTC offset.
"""
from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import datetime, timedelta
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from dom import google_tools, mail_facts
from dom.google import FOREGROUND_SECONDS, GMAIL_API, TODAY_TTL, GoogleError, GoogleIntegration, Ticket
from dom.review import digest
from dom.secret_guard import masker

if TYPE_CHECKING:
    from dom.telegram.handlers import App

MAX_MESSAGES = 3
MAX_HEADERS = 6
MAX_BODY = 2_000_000
_IGNORE = {"CATEGORY_PROMOTIONS", "TRASH", "DRAFT", "SENT", "SPAM"}
_OFFERS = re.compile(r"\b(?:deals?|offers?|sale|giveaway|save up to|discount|book now|last.minute)\b", re.I)
_BOOKED = re.compile(r"\b(?:booked|booking|confirm(?:ed|ation)|itinerary|check[ -]?in|reservation|tickets?|pass)\b", re.I)
QUERY = (
    'newer_than:90d {subject:"booking confirmation" subject:itinerary subject:cruise subject:"boarding pass" '
    'subject:"flight confirmation" subject:"online check-in" subject:"hotel reservation" subject:"train ticket"} '
    '-category:promotions -in:trash -in:spam -in:drafts -in:sent'
)
_STAMP = re.compile(
    r"(?P<kind>(?:online )?check[ -]?in (?:closes|deadline)|departure(?: time)?|boarding (?:starts|time))"
    r"(?:: ?| (?:at |is )?)(?P<stamp>\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2})?(?:Z|[+-](?:0\d|1[0-4]):[0-5]\d))\.?",
    re.ASCII | re.I,
)
_RELATIVE = re.compile(r"(?:Online )?Check-in closes ([1-9][0-9]{0,2}) hours? before departure\.", re.I)


def timing(subject: str, text: str) -> tuple[str, datetime | None]:
    """A definite time, a non-scheduled line from the email, or a pointer to check the source."""
    check = "Check the latest details in Gmail"
    if mail_facts.uncertain(subject, text):
        return check, None
    stamps = {}
    for line in text.splitlines():
        found = _STAMP.fullmatch(line.strip())
        if not found:
            continue
        kind = found["kind"].lower()
        field = "departure" if kind.startswith("departure") else "boarding" if kind.startswith("boarding") else "checkin"
        if field in stamps or found["stamp"].endswith("-00:00"):
            return check, None
        try:
            stamp = datetime.fromisoformat(found["stamp"].upper())
        except (ValueError, OverflowError):
            return check, None
        if abs(stamp.utcoffset()) > timedelta(hours=14) or not 1970 <= stamp.year <= 9998:
            return check, None
        stamps[field] = stamp
    # Never treat a second check-in statement or a condition as part of a single deadline.
    checks = [line for line in text.splitlines() if mail_facts._FIELDS["checkin"].search(line)]
    relative = mail_facts.fact("checkin", subject, text)
    if "checkin" in stamps:
        if len(checks) != 1 or ("departure" in stamps and stamps["checkin"] > stamps["departure"]):
            return check, None
        return "Check-in closes", stamps["checkin"]
    if relative:
        duration = _RELATIVE.fullmatch(relative)
        if duration and "departure" in stamps and len([
            line for line in text.splitlines() if mail_facts._FIELDS["departure"].search(line)
        ]) == 2:
            return "Check-in closes · from departure time", stamps["departure"] - timedelta(hours=int(duration[1]))
        return relative, None
    if checks:
        return check, None
    for field, label in (("boarding", "Boarding starts"), ("departure", "Departure")):
        if field in stamps:
            if sum(bool(mail_facts._FIELDS[field].search(line)) for line in text.splitlines()) != 1:
                return check, None
            return label, stamps[field]
        if statement := mail_facts.fact(field, subject, text):
            return statement, None
    return check, None


async def read(app: App, before_read: Callable[[], Awaitable[None]]) -> dict:
    """Open tabs share the reduced records for one minute. Never cache a mail body or a request callback."""
    g = app.google
    async with g.today_locks.setdefault("travel", asyncio.Lock()):
        await before_read()
        ticket = await g.ticket("gmail_read")
        if await g.permits(ticket):
            g.forget_today("travel")
            return {"status": "off", "items": [], "detail": "Gmail reading is off."}
        now = app.dispatch.now().astimezone(ZoneInfo(app.config.timezone))
        stamp = (app.owner_id, ticket, now.date(), app.config.timezone)
        cached = g.today_cache.get("travel")
        if cached and cached[0] == stamp and g.clock() - cached[1] < TODAY_TTL:
            return cached[2]
        result = await _fetch(app, replace(ticket, before_read=before_read), now)
        await before_read()
        if await g.permits(ticket) or g.stale(ticket) or app.owner_id != stamp[0]:
            g.forget_today("travel")
            return {"status": "off", "items": [], "detail": "Gmail access changed. Refresh to try again."}
        if result["status"] == "ok":
            g.keep_today("travel", stamp, result)
        return result


def _eligible(message: dict, mail_id: str) -> bool:
    return (message.get("id") == mail_id and not _IGNORE.intersection(message.get("labelIds", ()))
            and not _OFFERS.search(google_tools._headers(message).get("subject", "")))


async def _shortlist(g: GoogleIntegration, ticket: Ticket, ids: list[str]) -> tuple[list[str], bool]:
    """When more than three match, rank the subjects before spending the three body reads."""
    if len(ids) <= MAX_MESSAGES:
        return ids, False
    candidates = []
    partial = False
    for mail_id in ids:
        try:
            headers = await g.call("GET", f"{GMAIL_API}/users/me/messages/{mail_id}", params={
                "format": "metadata", "metadataHeaders": ["Subject"], "fields": "id,labelIds,payload(headers)",
            }, ticket=ticket, max_bytes=32_000)
            if _eligible(headers, mail_id):
                candidates.append((mail_id, bool(_BOOKED.search(google_tools._headers(headers).get("subject", "")))))
        except (GoogleError, TypeError, ValueError, AttributeError):
            partial = True
    candidates.sort(key=lambda pair: not pair[1])
    return [mail_id for mail_id, _ in candidates[:MAX_MESSAGES]], partial


async def _fetch(app: App, ticket: Ticket, now: datetime) -> dict:
    g = app.google
    mask = await masker(app)
    items = []
    with g.budget(FOREGROUND_SECONDS, dashboard=True):
        ids, more = await google_tools.mail_ids(g, QUERY, MAX_HEADERS, ticket=ticket)
        selected, partial = await _shortlist(g, ticket, list(dict.fromkeys(ids)))
        more |= len(ids) > MAX_MESSAGES
        for mail_id in selected:
            try:
                document = await google_tools.mail_document(g, mail_id, ticket=ticket, max_bytes=MAX_BODY)
                if not _eligible(document, mail_id):
                    continue
                subject = google_tools._headers(document).get("subject", "")
                text = google_tools.mail_time_text(document)
                detail, at = timing(subject, text)
            except (GoogleError, TypeError, ValueError, AttributeError, RecursionError):
                partial = True
                continue
            title = " ".join("".join(c if c.isprintable() else " " for c in mask(subject)).split())
            if at:
                at = at.astimezone(now.tzinfo)
                if at < now - timedelta(days=1):
                    continue
            items.append({
                "id": digest("travel", mail_id), "title": title[:160] or "Travel email", "detail": detail,
                "at": at.isoformat() if at else None, "end": None, "all_day": False,
                "href": f"https://mail.google.com/mail/#all/{mail_id}",
                "state": "normal" if not at else "overdue" if at < now else "upcoming",
            })
    detail = "Some messages couldn't be read." if partial else "Checked up to 3 of the latest matches." if more else ""
    return {"status": "partial" if partial else "ok", "items": items, "detail": detail}
