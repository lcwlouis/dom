"""Invites per recipient (stage 5 safety spec §4.3 and §4.1, PR S4): "Always allow invites to this address" on a guest
card, and an event whose guests are all allowed, in a reply that read nothing from outside, follows the kind's policy."""

from __future__ import annotations

import pytest

from dom import allowances, google_tools
from dom.desktop.permissions import ACTION_META
from dom.desktop.tools import untrusted
from dom.google_tools import _calendar
from test_google import HEADERS, OWNER, event, owner_ctx, pending, ready, settle, setup, tap  # noqa: F401  (setup is a fixture)


def add_args(title: str, *guests: str, day: int = 3) -> dict:
    return {"action": "add", "title": title, "start": f"2099-03-{day:02d}T15:00", "attendees": list(guests)}


async def allow(app, *addresses: str) -> None:
    for address in addresses:
        await app.store.pac_tx(allowances.add, "calendar_invite", "", address, via="card")


def card_buttons(app) -> list[tuple[str, str]]:
    card = app.bot.of("send", OWNER)[-1]
    return [(b.text, b.callback_data) for row in card[3]["reply_markup"].inline_keyboard for b in row if b.callback_data]


async def asked(app, out: str) -> bool:
    return "Asked the owner" in out and bool(await app.desktop_permissions.pending_requests())


async def test_an_event_whose_guests_are_all_allowed_follows_the_policy(setup):
    app, fake, _ = await ready(setup, "calendar_write")
    await app.desktop_permissions.set_policy("calendar_add", "allow")
    await allow(app, "pat@example.org", "sam@example.org")
    out = await _calendar(add_args("Lunch", "pat@example.org", "sam@example.org"), owner_ctx(app))
    assert not await asked(app, out) and len(fake.sent("POST", "/events")) == 1
    history = await app.desktop_permissions.history(action="calendar_add")
    assert history[0]["status"] == "auto_allowed"


async def test_allowed_guests_still_follow_ask(setup):
    """An allowance lifts only the forced card: a kind left on Ask still asks."""
    app, fake, _ = await ready(setup, "calendar_write")
    await allow(app, "pat@example.org")
    assert await asked(app, await _calendar(add_args("Lunch", "pat@example.org"), owner_ctx(app)))


async def test_one_unknown_guest_asks(setup):
    app, fake, _ = await ready(setup, "calendar_write")
    await app.desktop_permissions.set_policy("calendar_add", "allow")
    await allow(app, "pat@example.org")
    out = await _calendar(add_args("Lunch", "pat@example.org", "new@example.org"), owner_ctx(app))
    assert await asked(app, out) and not fake.sent("POST", "/events")


async def test_a_tainted_reply_still_asks(setup):
    app, fake, _ = await ready(setup, "calendar_write")
    await app.desktop_permissions.set_policy("calendar_add", "allow")
    await allow(app, "pat@example.org")
    ctx = owner_ctx(app)
    ctx.mark_untrusted()
    assert await asked(app, await _calendar(add_args("Lunch", "pat@example.org"), ctx))
    assert not fake.sent("POST", "/events")


@pytest.mark.parametrize(("allowed", "guest", "card"), [
    ("Pat@Example.ORG", "pat@example.org", False),
    ("pat@example.org", "PAT@EXAMPLE.org", False),
    ("pat@example.org", "xpat@example.org", True),
    ("pat@example.org", "pat@example.org.example.net", True),
    ("pat@example.org", "pat@sub.example.org", True),
])
async def test_an_address_is_matched_exactly_lower_cased(setup, allowed, guest, card):
    app, fake, _ = await ready(setup, "calendar_write")
    await app.desktop_permissions.set_policy("calendar_add", "allow")
    await allow(app, allowed)
    assert await asked(app, await _calendar(add_args("Lunch", guest), owner_ctx(app))) == card


@pytest.mark.parametrize("action", ["move", "delete"])
async def test_moving_or_deleting_follows_the_policy_when_every_guest_is_allowed(setup, action):
    app, fake, _ = await ready(setup, "calendar_write")
    await app.desktop_permissions.set_policy(f"calendar_{action}", "allow")
    fake.events = [
        event("duo", "Duo", "2099-03-05T10:00:00+00:00", "2099-03-05T11:00:00+00:00", ["pat@example.org"]),
        event("trio", "Trio", "2099-03-05T12:00:00+00:00", "2099-03-05T13:00:00+00:00", ["pat@example.org", "new@example.org"]),
        event("again", "Again", "2099-03-05T14:00:00+00:00", "2099-03-05T15:00:00+00:00", ["pat@example.org"]),
    ]
    await allow(app, "pat@example.org")
    verb = "PATCH" if action == "move" else "DELETE"
    extra = {"start": "2099-03-06T14:00"} if action == "move" else {}
    out = await _calendar({"action": action, "event_id": "duo", **extra}, owner_ctx(app))
    assert not await asked(app, out) and len(fake.sent(verb, "/duo")) == 1
    out = await _calendar({"action": action, "event_id": "trio", **extra}, owner_ctx(app))
    assert await asked(app, out) and not fake.sent(verb, "/trio")
    tainted = owner_ctx(app)
    tainted.mark_untrusted()
    await tap(app, "reject")
    assert await asked(app, await _calendar({"action": action, "event_id": "again", **extra}, tainted))


async def test_the_guest_card_offers_always_allow_invites_and_the_dev_check_flow(setup):
    """The spec's Dev check: allow one address from a card, invite it again with no card, a second address gets a
    card, and removing the allowance brings the card back."""
    app, fake, client = await ready(setup, "calendar_write")
    await app.desktop_permissions.set_policy("calendar_add", "allow")

    await _calendar(add_args("First", "Pat@Example.org", day=2), owner_ctx(app))
    await pending(app)
    labels = [text for text, _ in card_buttons(app)]
    assert "Always allow invites to this address" in labels and "Allow always" not in labels
    await tap(app, "invites")
    assert len(fake.sent("POST", "/events")) == 1  # it ran once
    assert (await app.desktop_permissions.get_policies())["calendar_add"] == "allow"  # the kind is unchanged
    rows = await app.store.pac_read(allowances.list_all)
    assert [(r["kind"], r["target"], r["made_via"]) for r in rows] == [("calendar_invite", "pat@example.org", "card")]
    assert (await app.desktop_permissions.history(action="calendar_add"))[0]["status"] == "allowed_once"

    again = await _calendar(add_args("Second", "pat@example.org", day=3), owner_ctx(app))
    assert not await asked(app, again) and len(fake.sent("POST", "/events")) == 2

    other = await _calendar(add_args("Third", "sam@example.org", day=4), owner_ctx(app))
    assert await asked(app, other)
    await tap(app, "reject")

    removed = await client.post("/api/access/allowances/remove", headers=HEADERS, json={"id": rows[0]["id"]})
    assert removed.status_code == 200
    assert await asked(app, await _calendar(add_args("Fourth", "pat@example.org", day=5), owner_ctx(app)))


async def test_several_guests_are_allowed_together_and_a_card_without_guests_offers_nothing(setup):
    app, fake, _ = await ready(setup, "calendar_write")
    await _calendar(add_args("Team", "pat@example.org", "sam@example.org"), owner_ctx(app))
    await pending(app)
    assert "Always allow invites to these 2 addresses" in [text for text, _ in card_buttons(app)]
    await tap(app, "invites")
    assert sorted(r["target"] for r in await app.store.pac_read(allowances.list_all)) == ["pat@example.org", "sam@example.org"]

    await _calendar(add_args("Alone", day=6), owner_ctx(app))
    await pending(app)
    assert not any(":invites:" in data for _, data in card_buttons(app))


@pytest.mark.parametrize("policy", ["ask", "allow"])
async def test_a_card_that_asks_whatever_the_policy_offers_no_allow_always(setup, policy):
    """Allow always sets the kind to Allow, which never stops a guest event asking: the guest card offers only "Always
    allow invites" (which does), here and on the dashboard, and an Allow always sent anyway is refused (BS4)."""
    app, fake, client = await ready(setup, "calendar_write")
    await app.desktop_permissions.set_policy("calendar_add", policy)
    await _calendar(add_args("Lunch", "pat@example.org"), owner_ctx(app))
    row = await pending(app)
    assert row["can_allow_always"] is False and row["invitees"] == ["pat@example.org"]
    assert [text for text, _ in card_buttons(app)] == ["Allow once", "Reject", "Always allow invites to this address"]
    ok, why = await app.desktop_permissions.decide(row["id"], "always", via="dashboard")
    assert (ok, why) == (False, "this one is always asked") and await app.desktop_permissions.pending_requests()
    assert (await app.desktop_permissions.get_policies())["calendar_add"] == policy

    await tap(app, "reject")
    await _calendar(add_args("Alone", day=7), owner_ctx(app))  # no guests: Allow always does stop it asking
    if policy == "ask":
        row = await pending(app)
        assert row["can_allow_always"] is True and "Allow always" in [text for text, _ in card_buttons(app)]


async def test_invites_are_only_allowed_once_the_event_really_ran(setup):
    app, fake, _ = await ready(setup, "calendar_write")
    await _calendar(add_args("Lunch", "pat@example.org"), owner_ctx(app))
    await pending(app)
    fake.statuses = [400]  # Google refuses the insert, and the check after it finds no event
    await tap(app, "invites")
    assert len(fake.sent("POST", "/events")) == 1  # it was tried, and failed
    assert await app.store.pac_read(allowances.list_all) == []


async def test_the_invites_decision_needs_guests_on_the_card(setup):
    app, fake, client = await ready(setup, "calendar_write")
    await _calendar(add_args("Alone"), owner_ctx(app))
    row = await pending(app)
    assert row["invitees"] == []
    ok, label = await app.desktop_permissions.decide(row["id"], "invites", via="dashboard")
    assert not ok and await app.desktop_permissions.pending_requests()
    await tap(app, "reject")

    await _calendar(add_args("Guests", "pat@example.org", day=8), owner_ctx(app))
    row = await pending(app)
    assert row["invitees"] == ["pat@example.org"]
    done = await client.post("/api/access/decide", headers=HEADERS, json={"id": row["id"], "decision": "invites"})
    assert done.status_code == 200 and done.json()["ok"] is True
    await settle(app)
    assert [r["made_via"] for r in await app.store.pac_read(allowances.list_all)] == ["card"]


@pytest.mark.parametrize("kind", ["calendar_add", "calendar_move", "calendar_delete"])
def test_the_access_page_says_allowed_guests_follow_the_policy(kind):
    text = ACTION_META[kind]["description"]
    assert "An event with guests asks unless you allowed invites to every guest's address." in text


@pytest.mark.parametrize("action", ["add", "move", "delete"])
async def test_a_tainted_card_offers_no_invites_allowance(setup, action):
    """A reply that read outside content may have been steered to its guests: its card allows once or rejects, never
    "Always allow invites"."""
    app, fake, _ = await ready(setup, "calendar_write")
    fake.events = [event("duo", "Duo", "2099-03-05T10:00:00+00:00", "2099-03-05T11:00:00+00:00", ["pat@example.org"])]
    tainted = owner_ctx(app)
    tainted.mark_untrusted()
    args = {
        "add": add_args("Lunch", "pat@example.org"),
        "move": {"action": "move", "event_id": "duo", "start": "2099-03-06T14:00"},
        "delete": {"action": "delete", "event_id": "duo"},
    }[action]
    await _calendar(args, tainted)
    row = await pending(app)
    assert row["invitees"] == []
    assert not any(":invites:" in data for _, data in card_buttons(app))
    ok, _ = await app.desktop_permissions.decide(row["id"], "invites", via="dashboard")
    assert not ok and await app.desktop_permissions.pending_requests()
    await tap(app, "reject")
    assert await app.store.pac_read(allowances.list_all) == []


async def test_invites_are_not_allowed_when_google_disconnected_while_it_ran(setup, monkeypatch):
    """Disconnecting clears invite allowances; one written after the disconnect would outlive it."""
    app, fake, _ = await ready(setup, "calendar_write")
    original = google_tools.insert_event

    async def insert_then_disconnect(g, *args, **kwargs):
        problem = await original(g, *args, **kwargs)
        await g.disconnect()
        return problem

    monkeypatch.setattr(google_tools, "insert_event", insert_then_disconnect)
    await _calendar(add_args("Lunch", "pat@example.org"), owner_ctx(app))
    await pending(app)
    await tap(app, "invites")
    assert len(fake.sent("POST", "/events")) == 1  # it ran
    assert await app.store.pac_read(allowances.list_all) == []


async def test_the_allowed_addresses_are_fenced_in_the_owner_history(setup):
    app, fake, _ = await ready(setup, "calendar_write")
    await _calendar(add_args("Lunch", "pat@example.org"), owner_ctx(app))
    await pending(app)
    await tap(app, "invites")
    notes = [row[0] for row in app.store._conn.execute("SELECT text FROM messages WHERE chat_id = ? AND role = 'event'", (str(OWNER),))]
    record = next(text for text in notes if "Allowed invites" in text)
    assert untrusted("pat@example.org") in record


async def test_a_card_with_an_address_that_cannot_be_allowed_offers_no_invites_allowance(setup):
    app, fake, _ = await ready(setup, "calendar_write")
    await _calendar(add_args("Lunch", "pat@example.org", "sam@Kelvin.example.org"), owner_ctx(app))
    row = await pending(app)
    assert row["invitees"] == [] and not any(":invites:" in data for _, data in card_buttons(app))
