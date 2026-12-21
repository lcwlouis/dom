"""Fictional correction journeys through layered memory. Check scripted delivery separately from the prompt."""

from __future__ import annotations

from datetime import date, timedelta, timezone

import pytest
from test_memory_prompt import BASE, OTHER, _msg, _turn, add, everything, human, layered_app, tx, view
from tghelpers import FRIEND, GROUP, OWNER, turn_requests

from dom.memory import db, demotion, engine, recall
from dom.presence import parse_habits
from dom.prompt import PromptCache

OLD, NEW = "the lantern club meets at Harbour Hall", "the lantern club meets at Mill Annex"
PRIVATE = "OWNER-ONLY the owner is funding the lantern budget privately"
FRIEND_DM = "FRIEND-ONLY Fran prefers oolong at the lantern club"


@pytest.fixture
def store(make_app):
    return make_app().store


def seed(store, *, layer="hot"):
    """The club's venue (group-visible), the owner's private arrangement, and a friend's DM preference."""
    gmsg = human(store, GROUP, FRIEND, "see you all at the usual place")
    club = add(store, "group", OLD, layer=layer, source_chat=str(GROUP), actor="memory_pass", message_ids=[gmsg])
    add(store, "owner", PRIVATE, layer=layer)
    fmsg = human(store, FRIEND, FRIEND, "I prefer oolong at the lantern club")
    add(store, "friend", FRIEND_DM, layer=layer, source_chat=str(FRIEND), actor="memory_pass", message_ids=[fmsg])
    return club


def correct(store, fact_id, text):
    with store._tx() as conn:
        unit = engine.open_unit(conn, "owner", "Meeting update")
        unit.correct(fact_id, text)
        return unit.id


def group_text(store):
    return everything(view(store, "group", GROUP, [FRIEND]))


def recalled(store, scope, chat_id, participants, words):
    found = tx(store, lambda c: recall.recall(c, OWNER, scope, chat_id, participants, [words], frozenset()))
    return [f["text"] for f in found]


def history(store, fact_id):
    return [r[0] for r in store._conn.execute(
        "SELECT summary FROM memory_events WHERE fact_id = ? ORDER BY id", (fact_id,))]


def assert_current(store, *, shown, hidden):
    """The club's chat says `shown`, and neither it nor the owner's DM ever says `hidden`."""
    text = group_text(store)
    assert shown in text and hidden not in text
    assert hidden not in everything(view(store, "owner_dm", OWNER, [OWNER]))


@pytest.mark.parametrize("layer", ["hot", "warm"])
def test_a_correction_is_current_in_every_prompt_and_recall_at_once(store, layer):
    club = seed(store, layer=layer)
    unit = correct(store, club, NEW)
    assert unit
    assert_current(store, shown=NEW, hidden=OLD)
    assert club in view(store, "group", GROUP, [FRIEND]).loaded  # a small page loads the fact itself, new wording
    assert not any("Harbour" in t for t in recalled(store, "group", GROUP, [FRIEND], "meets at Harbour Hall"))
    assert any("Corrected" in line and NEW in line for line in history(store, club))
    assert tx(store, lambda c: db.fact_row(c, club))["status"] == "current"


def test_the_earlier_wording_stays_in_history_only(store):
    club = seed(store)
    correct(store, club, NEW)
    events = store._conn.execute(
        "SELECT op, before_json, after_json FROM memory_events WHERE fact_id = ? AND op = 'correct'", (club,)).fetchall()
    assert len(events) == 1 and "Harbour" in events[0][1] and "Mill" in events[0][2]
    assert "Harbour" not in group_text(store)
    assert "Harbour" not in store._conn.execute("SELECT text FROM memory_facts WHERE id = ?", (club,)).fetchone()[0]


def test_a_held_prompt_never_presents_the_old_venue_as_current(make_app):
    """The cache holds the prefix bytes between refreshes: after a correction the turn note must carry the new day, and
    the held block must not keep stating the old one once it reloads on its own."""
    app = make_app()
    store = app.store
    club = seed(store)
    cache = PromptCache()

    def snap(minutes):
        return cache.snapshot(app.home, "group", GROUP, [FRIEND], BASE + timedelta(minutes=minutes),
                              layered=view(store, "group", GROUP, [FRIEND]))

    first = snap(0)
    assert "Harbour" in first.memory_text + "".join(first.notes_blocks)
    correct(store, club, NEW)
    second = snap(5)
    held = second.memory_text + "".join(second.notes_blocks)
    note = second.changed_block(timezone.utc) if second.changed else ""
    assert "Mill" in held + note  # the new venue reaches the model this turn, held block or turn note
    if "Harbour" in held:  # a held prefix may lag, but only if the turn note says what replaced it
        assert "Mill" in note
    later = snap(120)  # after the hourly refresh the held block reloads from the store
    assert "Harbour" not in later.memory_text + "".join(later.notes_blocks) and "Mill" in later.memory_text + "".join(
        later.notes_blocks)


def test_undo_brings_back_exactly_the_old_wording_and_nothing_else(store):
    club = seed(store)
    unit = correct(store, club, NEW)
    tx(store, lambda c: engine.undo_unit(c, unit))
    assert_current(store, shown=OLD, hidden=NEW)
    assert recalled(store, "group", GROUP, [FRIEND], "Mill Annex") == []
    # the owner-only and friend-only facts were not touched by the undo
    assert PRIVATE in everything(view(store, "owner_dm", OWNER, [OWNER]))
    assert PRIVATE not in group_text(store) and FRIEND_DM not in group_text(store)


def test_an_undo_after_a_newer_correction_is_refused_and_leaves_the_newer_wording(store):
    club = seed(store)
    first = correct(store, club, NEW)
    correct(store, club, "the lantern club meets at Pier Shed")
    with pytest.raises(engine.UndoConflict):
        tx(store, lambda c: engine.undo_unit(c, first))
    assert_current(store, shown="Pier Shed", hidden="Harbour Hall")
    assert "Mill Annex" not in group_text(store)


def test_removal_clears_prompt_recall_search_and_history_wording(store):
    club = seed(store, layer="warm")
    correct(store, club, NEW)
    tx(store, lambda c: engine.forget_fact(c, club))
    text = group_text(store) + everything(view(store, "owner_dm", OWNER, [OWNER]))
    assert "lantern club meets" not in text
    for scope, chat, people in (("group", GROUP, [FRIEND]), ("owner_dm", OWNER, [OWNER])):
        for words in ("lantern club meets at Mill Annex", "lantern club meets at Harbour Hall"):
            assert not any("meets at" in t for t in recalled(store, scope, chat, people, words))
    assert tx(store, lambda c: db.fact_row(c, club)) is None
    stored = " ".join(r[0] or "" for r in store._conn.execute("SELECT summary || COALESCE(before_json,'') || "
                                                              "COALESCE(after_json,'') FROM memory_events"))
    assert "Harbour" not in stored and "Mill" not in stored
    assert store._conn.execute("SELECT COUNT(*) FROM memory_facts_fts WHERE memory_facts_fts MATCH 'Harbour OR Mill'"
                               ).fetchone()[0] == 0  # the search index forgot both wordings as well


def test_another_chats_facts_stay_out_through_correction_undo_and_removal(store):
    club = seed(store, layer="warm")
    unit = correct(store, club, NEW)
    for step in ("corrected", "undone", "forgotten"):
        if step == "undone":
            tx(store, lambda c: engine.undo_unit(c, unit))
        elif step == "forgotten":
            tx(store, lambda c: engine.forget_fact(c, club))
        for scope, chat, people in (("group", GROUP, [FRIEND]), ("friend_dm", OTHER, [OTHER])):
            text = everything(view(store, scope, chat, people))
            assert PRIVATE not in text and FRIEND_DM not in text
        assert PRIVATE not in " ".join(recalled(store, "group", GROUP, [FRIEND], "lantern budget privately owner"))
        assert FRIEND_DM not in " ".join(recalled(store, "group", GROUP, [FRIEND], "oolong lantern club Fran prefers"))
    # a friend-DM correction reaches only that DM, whatever the group is told
    fdm = store._conn.execute("SELECT id FROM memory_facts WHERE text = ?", (FRIEND_DM,)).fetchone()[0]
    correct(store, fdm, "FRIEND-ONLY Fran prefers jasmine at the lantern club")
    assert "jasmine" in everything(view(store, "friend_dm", FRIEND, [FRIEND]))
    assert "oolong" not in everything(view(store, "friend_dm", FRIEND, [FRIEND]))
    assert "jasmine" not in group_text(store) and "oolong" not in group_text(store)


def test_a_friends_conflicting_preference_never_replaces_the_owners(store):
    add(store, "owner", "The owner takes coffee with the lantern club", layer="hot")
    add(store, "friend", "Fran takes tea with the lantern club", layer="hot", source_chat=str(FRIEND), actor="memory_pass",
        message_ids=[human(store, FRIEND, FRIEND, "tea for me")])
    friend = everything(view(store, "friend_dm", FRIEND, [FRIEND]))
    assert "Fran takes tea" in friend and "owner takes coffee" not in friend
    owner = everything(view(store, "owner_dm", OWNER, [OWNER]))
    assert "owner takes coffee" in owner and "Fran takes tea" in owner  # both, each attributed to its page


def test_correction_survives_a_restart_and_nightly_upkeep(make_app):
    app = make_app()
    club = seed(app.store, layer="warm")
    correct(app.store, club, NEW)
    day = date(2026, 12, 21)
    tx(app.store, lambda c: demotion.upkeep(c, day, 5000, BASE))
    assert_current(app.store, shown=NEW, hidden=OLD)
    undone = correct(app.store, club, "the lantern club meets at Dock Yard")
    tx(app.store, lambda c: engine.undo_unit(c, undone))
    app.store.close()
    back = make_app()  # same home: a restart
    assert_current(back.store, shown=NEW, hidden=OLD)
    assert "Dock Yard" not in group_text(back.store)
    assert PRIVATE not in group_text(back.store)
    tx(back.store, lambda c: demotion.upkeep(c, day, 5000, BASE + timedelta(days=1)))
    assert_current(back.store, shown=NEW, hidden=OLD)
    tx(back.store, lambda c: engine.forget_fact(c, club))
    back.store.close()
    again = make_app()
    assert "lantern club meets" not in group_text(again.store)


def test_a_moved_day_moves_the_plans_end_so_ageing_keeps_it(store):
    def plan(conn):
        unit = engine.open_unit(conn, "owner", "plan")
        entity = db.group_entity(conn, OWNER, GROUP, "Study Group")
        fact = unit.add(entity, "Lantern walk on Tuesday 22 Dec 2026", voice="said", source_kind="owner", layer="hot",
                        override="any", kind="plan", valid_until="2026-12-22")
        return fact
    plan_id = tx(store, plan)
    correct(store, plan_id, "Lantern walk on Thursday 24 Dec 2026")
    tx(store, lambda c: demotion.age_plans(c, date(2026, 12, 23)))
    assert "Thursday 24 Dec" in group_text(store)  # not aged out on the old end day
    tx(store, lambda c: demotion.age_plans(c, date(2026, 12, 25)))
    assert "Thursday 24 Dec" not in group_text(store)


# ---- a real scripted turn -------------------------------------------------------------------------------------------

REPLY = '{"no_response": false, "react": null, "bubbles": [{"text": "Mill Annex, bring the lanterns then."}]}'


OLD_REPLY = REPLY.replace("Mill Annex", "Harbour Hall")


def prompt_of(request):
    return "\n".join(m["content"] for m in request["messages"] if isinstance(m["content"], str))


async def ready_chats(app):
    for chat, title in ((OWNER, "Owner"), (GROUP, "Study Group")):
        await app.store.set_chat_auth_status(chat, "approved", title=title)
        await app.dispatch.presence.wake(chat, parse_habits(""))


async def test_a_scripted_turn_sends_the_corrected_venue_to_the_model_and_the_reply_stays_out_of_memory(make_app):
    app = await layered_app(make_app, (REPLY,))
    club = seed(app.store, layer="warm")
    correct(app.store, club, NEW)
    await ready_chats(app)
    await _turn(app, GROUP, FRIEND, 1, "When do we bring the lanterns to the club?")
    request, = turn_requests(app)
    sent = prompt_of(request)
    assert NEW in sent and "Harbour" not in sent  # the correction is in the prompt, the earlier wording is not
    assert PRIVATE not in sent and FRIEND_DM not in sent and "lantern budget" not in sent
    replies = [call[2] for call in app.bot.of("send", GROUP)]
    assert replies == ["Mill Annex, bring the lanterns then."]
    assert "bring the lanterns then" not in sent  # the scripted answer is output, never part of this turn's input
    # the reply is not stored as a fact: the fact table is exactly what the test put there
    assert db_texts(app.store) == {NEW, PRIVATE, FRIEND_DM}


def db_texts(store):
    return {r[0] for r in store._conn.execute("SELECT text FROM memory_facts")}


async def test_a_turn_after_a_restart_and_an_undo_uses_the_restored_wording(make_app):
    app = await layered_app(make_app, (REPLY,))
    club = seed(app.store, layer="warm")
    unit = correct(app.store, club, NEW)
    tx(app.store, lambda c: engine.undo_unit(c, unit))
    app.store.close()
    back = await layered_app(make_app, (OLD_REPLY,))
    await ready_chats(back)
    await _turn(back, GROUP, FRIEND, 1, "When do we bring the lanterns to the club?")
    sent = prompt_of(turn_requests(back)[0])
    assert OLD in sent and "Mill" not in sent
    assert [call[2] for call in back.bot.of("send", GROUP)] == ["Harbour Hall, bring the lanterns then."]
    assert PRIVATE not in sent and FRIEND_DM not in sent


async def test_a_correction_between_two_turns_reaches_the_second_prompt(make_app):
    """The prompt cache holds the first turn's memory for the hour: after a correction, the second turn must carry the
    new wording, and the old one only where the turn note says what replaced it, never as a standing fact."""
    app = await layered_app(make_app, (OLD_REPLY, REPLY))
    add(app.store, "owner", PRIVATE, layer="hot")
    mine = add(app.store, "owner", "the owner's lantern club meets at Harbour Hall", layer="hot")
    await ready_chats(app)
    await _turn(app, OWNER, OWNER, 1, "Where is my club tonight?")
    first = prompt_of(turn_requests(app)[0])
    assert "meets at Harbour Hall" in first and "Mill Annex" not in first
    correct(app.store, mine, "the owner's lantern club meets at Mill Annex")
    await _turn(app, OWNER, OWNER, 2, "Remind me where it meets?")
    _, latest = turn_requests(app)
    text = prompt_of(latest)
    assert "lantern club meets at Mill Annex" in text
    standing = [line for line in text.splitlines() if "meets at Harbour Hall" in line and "Mill Annex" not in line]
    assert not standing, standing  # the earlier wording appears only on a line that also names its replacement
    assert PRIVATE in text  # the owner's own DM still reads its private fact


async def test_a_short_follow_up_after_a_long_message_reaches_the_recall_block(make_app):
    app = await layered_app(make_app, (REPLY,))
    await ready_chats(app)
    add(app.store, "topic", NEW, override="any")
    paste = " ".join(f"sample{n}" for n in range(42))
    await app.store.record_new_message(_msg(1, chat_id=OWNER, sender=OWNER, text=paste))
    await _turn(app, OWNER, OWNER, 2, "Where do we bring the lanterns?", minutes=0)
    request, = turn_requests(app)
    prompt = prompt_of(request)
    assert paste in prompt and "Where do we bring the lanterns?" in prompt
    block = prompt.partition("<recalled_memory>")[2].partition("</recalled_memory>")[0]
    assert NEW in block


async def test_when_the_conversation_trims_recall_still_supplies_the_correction(make_app):
    app = await layered_app(make_app, (REPLY,))
    app.config = app.config.model_copy(update={"window_size": 10})
    await ready_chats(app)
    club = add(app.store, "topic", OLD)
    correct(app.store, club, NEW)
    for n in range(1, 21):
        text = OLD if n == 1 else NEW if n == 2 else f"Different subject {n}"
        await app.store.record_new_message(_msg(n, chat_id=OWNER, sender=OWNER, text=text))
    await app.store.mark_chat_read(OWNER, 20)
    await app.store.advance_memory_cursor(OWNER, 20)
    await _turn(app, OWNER, OWNER, 21, "Where do we bring the lanterns?")
    request, = turn_requests(app)
    prompt = prompt_of(request)
    window = prompt.partition("<chat_window ")[2].partition("</chat_window>")[0]
    assert "Different subject 20" in window and OLD not in window and NEW not in window
    assert OLD not in prompt and NEW in prompt.partition("<recalled_memory>")[2].partition("</recalled_memory>")[0]
