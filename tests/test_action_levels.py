"""Desktop and Google actions as Settings levels, saved against a per-action revision (K2 design §7.3, §9.1)."""

from __future__ import annotations

import asyncio

import pytest

from dom.desktop.permissions import ACTIONS, NO_ALLOW_POLICY, NEVER_LABEL
from dom.review import ReviewChanged
from test_never_beats_old_cards import owner_events, request_status, settled_labels


async def ask_for(app, action):
    """Open a card for `action` and return the waiting task and its own pending request."""
    waiting = asyncio.create_task(app.desktop_permissions.request_approval(action=action, site="", detail="test"))
    async with asyncio.timeout(30):
        while not (rows := [
            row for row in await app.store.pending_desktop_permission_requests()
            if row["action"] == action and row["card_message_id"]
        ]):
            await asyncio.sleep(0.005)
    return waiting, rows[0]


async def levels(app) -> dict[str, dict]:
    return {row["id"]: row for row in await app.desktop_permissions.action_levels()}


async def test_every_action_is_listed_with_only_the_levels_it_supports(make_app):
    app = make_app()
    listed = await levels(app)
    assert list(listed) == list(ACTIONS)
    for action, row in listed.items():
        assert row["levels"] == (["off", "ask"] if action in NO_ALLOW_POLICY else ["off", "ask", "allow"])
        assert row["level"] in row["levels"]
        assert row["area"] in ("google", "desktop", "guests")
    assert listed["calendar_add"]["area"] == "google" and listed["calendar_add"]["level"] == "ask"
    assert listed["visit_site"]["area"] == "desktop" and listed["visit_site"]["level"] == "allow"
    assert listed["guest_desktop"]["area"] == "guests"


async def test_a_level_is_saved_and_read_back_as_its_policy(make_app):
    app = make_app()
    before = await levels(app)
    await app.desktop_permissions.set_level("calendar_add", "allow", before["calendar_add"]["level_revision"])
    await app.desktop_permissions.set_level("doc_create", "off", before["doc_create"]["level_revision"])
    policies = await app.desktop_permissions.get_policies()
    assert (policies["calendar_add"], policies["doc_create"]) == ("allow", "never")
    after = await levels(app)
    assert (after["calendar_add"]["level"], after["doc_create"]["level"]) == ("allow", "off")
    assert after["calendar_add"]["level_revision"] != before["calendar_add"]["level_revision"]
    events = await owner_events(app)
    assert "Set 'Create a Google Doc' to Off" in events and "Set 'Add a calendar event' to Allow" in events


async def test_a_stale_revision_is_refused_and_nothing_changes(make_app):
    """The barrier: another save lands between reading the level and writing it."""
    app = make_app()
    seen = (await levels(app))["calendar_add"]["level_revision"]
    await app.desktop_permissions.set_policy("calendar_add", "never")  # the Access page, meanwhile
    with pytest.raises(ReviewChanged):
        await app.desktop_permissions.set_level("calendar_add", "allow", seen)
    assert (await app.desktop_permissions.get_policies())["calendar_add"] == "never"


async def test_a_stale_revision_from_a_second_settings_tab_is_refused(make_app):
    app = make_app()
    seen = (await levels(app))["gmail_draft"]["level_revision"]
    await app.desktop_permissions.set_level("gmail_draft", "allow", seen)
    with pytest.raises(ReviewChanged):
        await app.desktop_permissions.set_level("gmail_draft", "off", seen)
    assert (await app.desktop_permissions.get_policies())["gmail_draft"] == "allow"


async def test_saves_to_two_different_actions_never_conflict(make_app):
    app = make_app()
    seen = await levels(app)
    await app.desktop_permissions.set_level("calendar_add", "allow", seen["calendar_add"]["level_revision"])
    await app.desktop_permissions.set_level("gmail_draft", "off", seen["gmail_draft"]["level_revision"])
    policies = await app.desktop_permissions.get_policies()
    assert (policies["calendar_add"], policies["gmail_draft"]) == ("allow", "never")


@pytest.mark.parametrize("action", sorted(NO_ALLOW_POLICY))
async def test_allow_is_refused_where_the_action_is_always_asked(make_app, action):
    app = make_app()
    seen = (await levels(app))[action]["level_revision"]
    with pytest.raises(ValueError):
        await app.desktop_permissions.set_level(action, "allow", seen)
    assert (await levels(app))[action]["level_revision"] == seen


async def test_an_unknown_level_or_action_is_refused(make_app):
    app = make_app()
    seen = (await levels(app))["calendar_add"]["level_revision"]
    for action, level in (("calendar_add", "never"), ("nope", "off")):
        with pytest.raises(ValueError):
            await app.desktop_permissions.set_level(action, level, seen)


async def test_off_closes_that_actions_open_cards(make_app):
    app = make_app()
    waiting, row = await ask_for(app, "background_work")
    other, other_row = await ask_for(app, "download")
    await app.desktop_permissions.set_level(
        "background_work", "off", (await levels(app))["background_work"]["level_revision"],
    )
    assert await waiting == "cancelled"
    assert await request_status(app, row["id"]) == "cancelled"
    assert NEVER_LABEL in settled_labels(app)
    assert await request_status(app, other_row["id"]) == "pending"  # another action's card is left alone
    await app.desktop_permissions.decide(other_row["id"], "reject", via="dashboard")
    assert await other == "rejected"


async def test_moving_between_ask_first_and_allow_never_approves_an_open_card(make_app):
    app = make_app()
    waiting, row = await ask_for(app, "download")
    await app.desktop_permissions.set_level("download", "allow", (await levels(app))["download"]["level_revision"])
    assert await request_status(app, row["id"]) == "pending"
    assert not waiting.done()
    await app.desktop_permissions.decide(row["id"], "reject", via="dashboard")
    assert await waiting == "rejected"
