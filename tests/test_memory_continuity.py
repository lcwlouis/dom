"""Fictional correction journeys through layered memory. Check scripted delivery separately from the prompt."""

from __future__ import annotations

from datetime import date, timedelta, timezone

import pytest
from test_memory_prompt import BASE, OTHER, _msg, _turn, add, everything, human, layered_app, tx, view
from tghelpers import FRIEND, GROUP, OWNER, drain_dispatch, turn_requests

from dom import side_threads
from dom.memory import dashboard, db, demotion, edits, engine, recall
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


def test_a_rehearsal_added_to_the_plan_does_not_expire_the_meeting_early(store):
    with store._tx() as conn:
        unit = engine.open_unit(conn, "owner", "Meeting")
        meeting = unit.add(db.owner_entity(conn, OWNER), "Lantern club on 24 Dec 2026", voice="said",
                           source_kind="owner", kind="plan", valid_until="2026-12-24", event_date="2026-12-24")
    correct(store, meeting, "Lantern club on 24 Dec 2026, rehearsal on 22 Dec 2026")
    assert tx(store, lambda c: demotion.age_plans(c, date(2026, 12, 23))) == 0
    assert db.fact_row(store._conn, meeting)["event_date"] == "2026-12-24"
    assert tx(store, lambda c: demotion.age_plans(c, date(2026, 12, 25))) == 1


@pytest.mark.parametrize("new", [
    "Lantern club moved from 22 Dec 2026 to 24 Dec 2026",
    "Lantern club on 24 Dec 2026, moved from 22 Dec",
])
def test_the_old_day_named_as_the_origin_of_a_move_does_not_keep_the_old_end(new):
    assert engine.moved_day("2026-12-22", "Lantern club on 22 Dec 2026", new) == "2026-12-24"


def test_only_live_facts_move_up_and_a_correction_survives_both_moves_and_restart(make_app):
    now = BASE.replace(year=2026, day=23)
    store = make_app().store
    club = add(store, "topic", OLD, override=f"chat:{GROUP}")
    correction = correct(store, club, NEW)
    forgotten = add(store, "topic", "Lantern club parade", override=f"chat:{GROUP}")
    with store._tx() as conn:
        unit = engine.open_unit(conn, "owner", "Opening night")
        expired = unit.add(db.owner_entity(conn, OWNER), "Lantern club rehearsal on 22 Dec 2026", voice="said",
                           source_kind="owner", kind="plan", valid_until="2026-12-22", override=f"chat:{GROUP}")
        for days in (3, 2, 1):
            db.used(conn, [club, forgotten, expired], (now - timedelta(days=days)).isoformat())
        engine.forget_fact(conn, forgotten)
        result = demotion.upkeep(conn, now.date(), 5000, now)
        assert (result["aged"], result["promoted"]) == (1, 1)
        assert db.fact_row(conn, expired)["status"] == "past"
        assert db.fact_row(conn, club)["layer"] == "hot"
        assert forgotten not in db.recent_uses(conn, BASE.isoformat())
    assert_current(store, shown=NEW, hidden=OLD)
    assert NEW not in everything(view(store, "friend_dm", FRIEND, [FRIEND]))
    store.close()

    back = make_app().store
    later = now + demotion.UNUSED
    assert tx(back, lambda c: demotion.upkeep(c, later.date(), 5000, later))["moved"] == 1
    assert club not in view(back, "group", GROUP, [FRIEND]).loaded
    assert recalled(back, "group", GROUP, [FRIEND], "lantern club") == [NEW]
    assert recalled(back, "friend_dm", FRIEND, [FRIEND], "lantern club") == []
    tx(back, lambda c: engine.undo_unit(c, correction))
    assert recalled(back, "group", GROUP, [FRIEND], "lantern club") == [OLD]
    assert db.fact_row(back._conn, club)["layer"] == "warm"


@pytest.mark.parametrize("policy", ["ask", "locked"])
def test_accepting_a_disputed_plan_keeps_the_owners_move_policy(store, policy):
    with store._tx() as conn:
        unit = engine.open_unit(conn, "owner", "Meeting")
        meeting = unit.add(db.owner_entity(conn, OWNER), "Lantern club on 22 Dec 2026", voice="said",
                           source_kind="owner", kind="plan", valid_until="2026-12-22", layer="hot", policy=policy)
        card = unit.inbox_create("disputed", "Lantern club on 24 Dec 2026", "New day", target_fact_id=meeting)
        dashboard.resolve(conn, OWNER, card, "accept", None, BASE)
        replacement = db.fact_row(conn, meeting)["superseded_by_fact_id"]
        assert db.fact_row(conn, replacement)["demote_policy"] == policy
        assert demotion.age_plans(conn, date(2026, 12, 25)) == (0 if policy == "locked" else 1)


@pytest.mark.parametrize("outdated", [False, True])
def test_recall_marks_a_pending_change_only_for_the_owner(store, outdated):
    club = add(store, "topic", OLD, override="any")
    with store._tx() as conn:
        unit = engine.open_unit(conn, "memory_pass", "Venue disputed")
        card = unit.inbox_create("disputed", NEW, "Check venue", target_fact_id=club,
                                 payload='{"op":"outdated"}' if outdated else '{"op":"update"}')

    def block(scope, chat, people):
        loaded = view(store, scope, chat, people).loaded
        assert club not in loaded
        return tx(store, lambda c: recall._recall(c, OWNER, scope, chat, people, ["lantern club"], loaded))[0]

    for scope, chat in (("group", GROUP), ("friend_dm", FRIEND)):
        public = block(scope, chat, [FRIEND])
        assert OLD in public and "Mill Annex" not in public and "pending" not in public
    owner = block("owner_dm", OWNER, [OWNER])
    if outdated:
        assert f"(pending the owner's OK to drop this: {OLD})" in owner
    else:
        assert "(pending the owner's OK: Harbour Hall → Mill Annex)" in owner and OLD not in owner
    tx(store, lambda c: dashboard.resolve(c, OWNER, card, "dismiss", None, BASE))
    settled = block("owner_dm", OWNER, [OWNER])
    assert OLD in settled and "pending" not in settled and "Mill Annex" not in settled


async def test_an_edit_overtaken_by_a_correction_stops_qualifying_the_new_words(store):
    club = add(store, "owner", OLD)
    request = {"op": "replace", "fact": club, "text": "the lantern club meets at Pier Shed", "reason": "New venue"}
    title, body = tx(store, lambda c: edits.prepare(c, OWNER, request))
    await store.create_proposal("memory_edit", title, body, "chat", BASE.isoformat())
    assert "Pier Shed" in everything(view(store, "owner_dm", OWNER))
    correct(store, club, NEW)
    assert tx(store, lambda c: edits.overtaken(c, body)) == "superseded"
    # Between the edit and the next proposal cleanup, the old card cannot be applied.
    prompt = everything(view(store, "owner_dm", OWNER))
    assert NEW in prompt and "Pier Shed" not in prompt and "pending" not in prompt


def test_only_the_actual_owner_dm_sees_disputed_words_on_a_shared_fact(store):
    club = add(store, "topic", OLD, override="any", layer="hot")
    with store._tx() as conn:
        engine.open_unit(conn, "memory_pass", "Venue").inbox_create("disputed", NEW, "Check", target_fact_id=club)
    assert "Mill Annex" in everything(view(store, "owner_dm", OWNER))
    assert "Mill Annex" not in everything(view(store, "owner_dm", FRIEND))


# ---- a real scripted turn -------------------------------------------------------------------------------------------

REPLY = '{"no_response": false, "react": null, "bubbles": [{"text": "Mill Annex, bring the lanterns then."}]}'


OLD_REPLY = REPLY.replace("Mill Annex", "Harbour Hall")


def prompt_of(request):
    return "\n".join(m["content"] for m in request["messages"] if isinstance(m["content"], str))


def recall_block(prompt):
    # The frame also names the tag, before the chat history and the actual turn note.
    _, start, rest = prompt.rpartition("<recalled_memory>\n")
    block, end, _ = rest.partition("</recalled_memory>")
    assert start and end
    return block


async def ready_chats(app):
    for chat, title in ((OWNER, "Owner"), (GROUP, "Study Group")):
        await app.store.set_chat_auth_status(chat, "approved", title=title)
        await app.dispatch.presence.wake(chat, parse_habits(""))


async def test_reopening_a_group_thread_after_a_restart_uses_the_new_day_and_the_right_fran(make_app):
    app = await layered_app(make_app, ())
    await ready_chats(app)
    with app.store._tx() as conn:
        db.person_entity(conn, OWNER, OTHER, "Fran")
    add(app.store, "other", "Fran brings red lanterns", override="any")
    add(app.store, "friend", "Fran brings blue lanterns", voice="inferred", override="any")
    add(app.store, "owner", PRIVATE)
    old = "Lantern club on Tuesday 22 Dec 2026"
    new = "Lantern club on Thursday 24 Dec 2026"
    club = add(app.store, "topic", old, override=f"chat:{GROUP}")
    anchor = _msg(1, chat_id=GROUP, sender=OTHER, text="Packing list for the club")
    await app.store.record_new_message(anchor)
    thread = await side_threads.start(app.store, GROUP, anchor, "telegram")
    earlier = _msg(2, chat_id=GROUP, sender=FRIEND, text=old)
    await app.store.record_new_message(earlier.model_copy(update={"thread_id": thread.thread_id}))
    await app.store.mark_chat_read(GROUP, 2)
    await app.store.advance_memory_cursor(GROUP, 2)
    correct(app.store, club, new)
    app.store.close()

    back = await layered_app(make_app, ('{"bubbles":[{"text":"Thursday 24 Dec."}]}',))
    await ready_chats(back)
    question = _msg(3, chat_id=GROUP, sender=FRIEND, text="When do we bring the lanterns to the club?")
    await back.store.record_new_message(question.model_copy(update={"thread_id": thread.thread_id}))
    await back.dispatch.tick()
    await drain_dispatch(back.dispatch)
    request, = turn_requests(back)
    sent = prompt_of(request)
    assert "This is a side thread here" in sent and "Packing list for the club" in sent
    assert old in sent.partition("<chat_window ")[2].partition("</chat_window>")[0]
    block = recall_block(sent)
    assert new in block and old not in block
    assert "[Dom inferred] Fran brings blue lanterns" in sent
    assert "red lanterns" not in sent and PRIVATE not in sent
    assert [call[2] for call in back.bot.of("send", GROUP)] == ["Thursday 24 Dec."]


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
    assert NEW in recall_block(prompt)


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
    assert OLD not in prompt and NEW in recall_block(prompt)


def test_undo_history_distinguishes_the_inverse_from_the_current_correction(store):
    club = add(store, "topic", OLD)
    correct(store, club, NEW)
    last = correct(store, club, "Lantern club at Ferry Loft")
    tx(store, lambda c: engine.undo_unit(c, last))
    rows = dashboard.fact_detail(store._conn, OWNER, club)["history"]
    assert rows[0]["inverse"] and rows[1]["undone"]
    assert not rows[2]["inverse"] and NEW in rows[2]["summary"]


def test_dispute_does_not_override_a_new_owner_correction(store):
    club = add(store, "topic", OLD)
    with store._tx() as conn:
        card = engine.open_unit(conn, "memory_pass", "Venue").inbox_create(
            "disputed", NEW, "Check venue", target_fact_id=club)
    correct(store, club, "Lantern club at Ferry Loft")
    assert club not in db.waiting_changes(store._conn)
    assert not db.disputed(store._conn, club)
    with pytest.raises(engine.Refused):
        tx(store, lambda c: dashboard.resolve(c, OWNER, card, "accept", None, BASE))
    assert "Ferry Loft" in db.fact_row(store._conn, club)["text"]


def test_many_open_disputes_use_one_version_lookup_and_preserve_order(store):
    ids = [add(store, "topic", f"Club {i} meets in the park") for i in range(12)]
    with store._tx() as conn:
        unit = engine.open_unit(conn, "memory_pass", "Venues")
        for fact in ids:
            unit.inbox_create("disputed", f"Venue {fact}", "Check venue", target_fact_id=fact)
        conn.execute("UPDATE memory_inbox SET payload_json = '{}' WHERE target_fact_id = ?", (ids[0],))
        conn.execute("UPDATE memory_inbox SET payload_json = '{\"op\":\"outdated\"}' WHERE target_fact_id = ?", (ids[1],))
        conn.execute("UPDATE memory_inbox SET payload_json = '{\"version\":null}' WHERE target_fact_id = ?", (ids[2],))
        conn.execute("UPDATE memory_inbox SET state='waiting' WHERE target_fact_id = ?", (ids[3],))
    trace = []
    store._conn.set_trace_callback(trace.append)
    try:
        pending = db.waiting_changes(store._conn)
    finally:
        store._conn.set_trace_callback(None)
    assert pending == {fact: "" if fact == ids[1] else f"Venue {fact}" for fact in ids if fact != ids[2]}
    assert list(pending) == [fact for fact in ids if fact != ids[2]]
    assert all(db.disputed(store._conn, fact) == (fact in pending) for fact in ids)
    assert len([sql for sql in trace if sql.lstrip().upper().startswith("SELECT")]) == 2


@pytest.mark.parametrize("first,existing", [("locked", "auto"), ("auto", "locked"), ("ask", "auto")])
def test_disputed_duplicate_keeps_the_stricter_policy(store, first, existing):
    with store._tx() as conn:
        unit = engine.open_unit(conn, "owner", "Meeting")
        page = db.owner_entity(conn, OWNER)
        club = unit.add(page, OLD, voice="said", source_kind="owner", policy=first)
        duplicate = unit.add(page, NEW, voice="said", source_kind="owner", policy=existing)
        card = unit.inbox_create("disputed", NEW, "Venue", target_fact_id=club)
        dashboard.resolve(conn, OWNER, card, "accept", None, BASE)
        assert db.fact_row(conn, club)["superseded_by_fact_id"] == duplicate
        assert db.fact_row(conn, duplicate)["demote_policy"] == ("locked" if "locked" in (first, existing) else "ask")


def test_postponement_names_the_old_day_but_a_venue_move_does_not_reschedule():
    old = "Lantern club on 24 Dec 2026"
    assert engine.moved_day("2026-12-24", old, "Lantern club postponed from 24 Dec 2026 to 26 Dec 2026") == "2026-12-26"
    assert engine.moved_day("2026-12-24", old, "Lantern club moved from Pier to Hall on 24 Dec 2026, "
                            "rehearsal 26 Dec 2026") == "2026-12-24"
