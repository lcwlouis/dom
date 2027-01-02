"""What someone asked to be kept back holds across a group's upgrade to a supergroup: the message an item rests on stays
in the old chat, and "don't tell the owner what I asked" may be written on either side of the upgrade."""
from datetime import timedelta

import pytest

from dom import pings
from dom.discretion import KEPT_BACK, without_asides
from test_cross_chat import approve_chat
from test_discretion import make, note, said, stored
from tghelpers import FRIEND, GROUP, OWNER

NEW = GROUP - 777
ASIDE = "don't tell the owner what i asked"
LATER = [(None, False), ("who is bringing snacks", False), (ASIDE, True)]  # said in the supergroup, and whether it holds


async def upgrade(app, text: str | None = None) -> None:
    assert (await app.store.migrate_chat(GROUP, NEW, title="Book club"))[0] == "migrated"
    if text is not None:
        await said(app, text, chat=NEW)


async def noted(app, kind: str = "ask", gist: str = "wants to bring a cousin on Sunday") -> int:
    """An item resting on message 1 of the group, as it was before the upgrade."""
    now = app.dispatch.now()
    await said(app, "is he around? can i bring a cousin on sunday", chat=GROUP)
    if kind == "happening":
        return await app.dispatch.mind.add_happening(GROUP, "group", "Book club", gist, now, msg_id=1)
    if kind == "follow_up":
        return await app.store.add_follow_up(GROUP, now, {
            "source_scope": "group", "source_title": "Book club", "source_msg_id": 1, "said_by": FRIEND, "gist": gist,
            "care": "plain", "target_chat_id": FRIEND, "due_at": now + timedelta(days=1),
            "expires_at": now + timedelta(days=3), "why": "test", "shadow": False,
        })
    return await app.store.add_mind_ask(GROUP, now, {
        "source_scope": "group", "source_title": "Book club", "source_msg_id": 1, "said_by": FRIEND, "gist": gist,
        "expires_at": now + timedelta(days=1), "why": "test", "shadow": False,
    })


@pytest.mark.parametrize(("later", "held"), LATER)
async def test_a_ping_keeps_back_what_was_held_after_the_upgrade(make_app, later, held):
    app = await make(make_app, ["Sora wants to bring a cousin."])
    item = await noted(app)
    await upgrade(app, later)
    text = await pings.compose(app.dispatch, [{"mind_id": item, "source_chat_id": NEW, "reason": ""}])
    assert (text is None) is held and bool(app.script.requests) is not held


async def test_a_ping_still_keeps_back_what_was_held_before_the_upgrade(make_app):
    app = await make(make_app, ["Sora wants to bring a cousin."])
    item = await noted(app)
    await said(app, ASIDE, chat=GROUP, start=2)
    await upgrade(app)
    assert await pings.compose(app.dispatch, [{"mind_id": item, "source_chat_id": NEW, "reason": ""}]) is None


@pytest.mark.parametrize("before", [False, True])
@pytest.mark.parametrize("kind", ["ask", "happening"])
async def test_the_owners_dm_no_longer_hears_it(make_app, kind, before):
    app = await make(make_app)
    await noted(app, kind)
    now = app.dispatch.now()
    if before:
        await said(app, "keep the cousin between us", chat=GROUP, start=2)
    await upgrade(app, None if before else ASIDE)
    assert "cousin" not in await app.dispatch.mind.block_for(OWNER, "owner_dm", now)


@pytest.mark.parametrize("kind", ["ask", "happening"])
async def test_an_upgrade_alone_keeps_nothing_back(make_app, kind):
    app = await make(make_app)
    await noted(app, kind)
    await upgrade(app, "who is bringing snacks")
    assert "cousin" in await app.dispatch.mind.block_for(OWNER, "owner_dm", app.dispatch.now())


@pytest.mark.parametrize("before", [False, True])
async def test_a_follow_up_is_dropped_and_listed_without_its_gist(make_app, before):
    app = await make(make_app)
    item = await noted(app, "follow_up")
    if before:
        await said(app, "keep the cousin between us", chat=GROUP, start=2)
    await upgrade(app, None if before else ASIDE)
    assert await app.dispatch.follow_ups._gone(await app.store.mind_item(item)) == KEPT_BACK
    [listed] = await app.dispatch.cross_chat._open_follow_ups()
    assert "cousin" not in listed["gist"]


async def test_a_follow_up_from_an_upgraded_group_is_still_listed_and_due(make_app):
    app = await make(make_app)
    item = await noted(app, "follow_up")
    await upgrade(app, "who is bringing snacks")
    assert await app.dispatch.follow_ups._gone(await app.store.mind_item(item)) is None
    [listed] = await app.dispatch.cross_chat._open_follow_ups()
    assert "cousin" in listed["gist"]


@pytest.mark.parametrize(("when", "status"), [("before", "dropped"), ("after", "dropped"), ("never", "sent")])
async def test_a_note_still_waiting_is_not_sent(make_app, when, status):
    app = await make(make_app)
    await approve_chat(app, GROUP, "Book club")
    await said(app, "can i bring a cousin on sunday", chat=GROUP)
    # a reason with no word of the request in it, or that alone would hold the note
    assert not (await note(app, "Sora wants to bring a cousin on Sunday.", "wants him to know", GROUP)).startswith("error")
    if when == "before":
        await said(app, "keep the cousin between us", chat=GROUP, start=2)
    await upgrade(app, ASIDE if when == "after" else None)
    await app.dispatch.cross_chat.process_one()
    assert [row[2] for row in await stored(app)] == [status]
    assert ("cousin" in repr(app.bot.of("send", OWNER))) is (status == "sent")


# Held in the old group, said again in the supergroup: one conversation, so the request still counts.
ASKED_BEFORE = "keep the cousin between us"


@pytest.mark.parametrize("asked", [True, False])
async def test_what_is_noted_after_the_upgrade_still_keeps_back_what_was_held_before(make_app, asked):
    app = await make(make_app, ["Sora is bringing a cousin."])
    await approve_chat(app, GROUP, "Book club")
    await said(app, ASKED_BEFORE if asked else "who is bringing snacks", chat=GROUP)
    await upgrade(app, "can i bring my cousin on sunday")
    now = app.dispatch.now()
    await app.dispatch.mind.add_happening(NEW, "group", "Book club", "Sora wants to bring a cousin", now, msg_id=1)
    assert ("cousin" in await app.dispatch.mind.block_for(OWNER, "owner_dm", now)) is not asked
    item = await app.store.add_mind_ask(NEW, now, {
        "source_scope": "group", "source_title": "Book club", "source_msg_id": 1, "said_by": FRIEND, "why": "test",
        "gist": "wants to bring a cousin", "expires_at": now + timedelta(days=1), "shadow": False,
    })
    text = await pings.compose(app.dispatch, [{"mind_id": item, "source_chat_id": NEW, "reason": ""}])
    assert (text is None) is asked


@pytest.mark.parametrize("asked", [True, False])
async def test_a_note_written_after_the_upgrade_keeps_back_what_was_held_before(make_app, asked):
    app = await make(make_app)
    await approve_chat(app, GROUP, "Book club")
    await said(app, ASKED_BEFORE if asked else "who is bringing snacks", chat=GROUP)
    await upgrade(app, "see you on sunday")
    answer = await note(app, "Sora wants to bring a cousin on Sunday.", chat=NEW)
    await app.dispatch.cross_chat.process_one()
    assert answer.startswith("error") is asked
    assert ("cousin" in repr(app.bot.of("send", OWNER))) is not asked


@pytest.mark.parametrize("asked", [True, False])
async def test_a_waiting_note_that_rests_on_no_item_is_held_too(make_app, asked):
    app = await make(make_app)
    await approve_chat(app, GROUP, "Book club")
    await said(app, "can i bring a cousin on sunday", chat=GROUP)
    assert not (await note(app, "Sora wants to bring a cousin on Sunday.", chat=GROUP)).startswith("error")
    await app.store._run(lambda: app.store._conn.execute("UPDATE cross_chat SET mind_id = NULL"))
    await said(app, ASKED_BEFORE if asked else "who is bringing snacks", chat=GROUP, start=2)
    await upgrade(app)
    await app.dispatch.cross_chat.process_one()
    assert ("cousin" in repr(app.bot.of("send", OWNER))) is not asked


@pytest.mark.parametrize("asked", [True, False])
async def test_memory_reads_the_old_group_without_what_was_held_after_the_upgrade(make_app, asked):
    app = await make(make_app)
    await said(app, "can i bring a cousin on sunday", chat=GROUP)
    await upgrade(app, ASKED_BEFORE if asked else "who is bringing snacks")
    old, _ = await app.store.get_recent_chat_messages(str(GROUP), 10)
    read = await without_asides(app.store, GROUP, old, app.dispatch.now())
    assert ("cousin" in " ".join(message.text or "" for message in read)) is not asked


async def test_a_request_about_one_thing_holds_nothing_else_after_the_upgrade(make_app):
    app = await make(make_app)
    await noted(app, "follow_up")
    await said(app, "keep the birthday cake between us", chat=GROUP, start=2)
    await upgrade(app, "who is bringing snacks")
    [listed] = await app.dispatch.cross_chat._open_follow_ups()
    assert "cousin" in listed["gist"]


async def test_another_groups_request_holds_nothing_here(make_app):
    app = await make(make_app)
    await noted(app, "happening")
    await said(app, ASKED_BEFORE, chat=GROUP - 5)
    await upgrade(app)
    assert "cousin" in await app.dispatch.mind.block_for(OWNER, "owner_dm", app.dispatch.now())


async def test_a_busy_supergroup_does_not_push_an_old_request_out(make_app):
    app = await make(make_app, ["Sora is bringing a cousin."])
    ask, follow_up = await noted(app), await noted(app, "follow_up")
    await said(app, ASKED_BEFORE, chat=GROUP, start=2)
    await upgrade(app)
    await said(app, *["who is bringing snacks"] * 600, chat=NEW)  # as many as either read takes of one chat
    now = app.dispatch.now()
    assert "cousin" not in await app.dispatch.mind.block_for(OWNER, "owner_dm", now)
    assert await app.dispatch.follow_ups._gone(await app.store.mind_item(follow_up)) == KEPT_BACK
    assert await pings.compose(app.dispatch, [{"mind_id": ask, "source_chat_id": NEW, "reason": ""}]) is None
    old, _ = await app.store.get_recent_chat_messages(str(GROUP), 10)
    assert "cousin" not in " ".join(message.text or "" for message in await without_asides(app.store, GROUP, old, now))
