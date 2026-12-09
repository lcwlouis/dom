"""The structured memory commit path (spec §6): atomic units, Undo that refuses to clobber, Keep in mind (M3), and
Forget that leaves no wording behind (M6)."""

import json
import sqlite3

import pytest

from dom.memory import db, engine
from dom.memory.engine import Refused, UndoConflict
from dom.store import Store

OWNER = 7
GROUP = "-1001"
FRIEND = 42


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path, owner_id=OWNER)
    yield s
    s.close()


def tx(store, fn):
    """Run `fn(conn)` in one transaction, synchronously (the async `pac_tx` does the same on a thread)."""
    with store._tx() as conn:
        return fn(conn)


def message(store, chat_id, text, *, role="user", is_bot=0, sender=FRIEND, pac_seen=0):
    cur = store._conn.execute(
        "INSERT INTO messages (chat_id, msg_id, role, visibility_scope, text, created_at, is_bot, sender_user_id, "
        "pac_seen) VALUES (?, (SELECT COALESCE(MAX(msg_id), 0) + 1 FROM messages WHERE chat_id = ?), ?, 'x', ?, "
        "'2026-12-08T00:00:00+00:00', ?, ?, ?)",
        (str(chat_id), str(chat_id), role, text, is_bot, sender, pac_seen),
    )
    return cur.lastrowid


def owner_page(conn):
    return db.owner_entity(conn, OWNER)


def friend_page(conn):
    return db.person_entity(conn, OWNER, FRIEND, "Mei")


def add_owner_fact(store, text="Allergic to peanuts", layer="hot", actor="owner"):
    def run(conn):
        unit = engine.open_unit(conn, actor, "test")
        return unit.add(owner_page(conn), text, voice="said", source_kind="owner", layer=layer), unit.id
    return tx(store, run)


def units(store):
    return store._conn.execute("SELECT id, actor, undone_by_unit_id FROM memory_change_units ORDER BY id").fetchall()


def test_the_migration_adds_the_tables_and_columns(store):
    tables = {r[0] for r in store._conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert {"memory_entities", "memory_facts", "memory_fact_sources", "memory_fact_links", "memory_change_units",
            "memory_events", "memory_inbox", "dom_reflections", "memory_facts_fts"} <= tables
    columns = {r[1] for r in store._conn.execute("PRAGMA table_info(messages)")}
    assert "excluded_from_memory" in columns
    columns = {r[1] for r in store._conn.execute("PRAGMA table_info(knowledge_facts)")}
    assert {"memory_fact_id", "sender_role"} <= columns
    assert store._conn.execute("PRAGMA user_version").fetchone()[0] >= 67  # 0066 ran; later ones may follow


def test_new_pages_take_the_m1_defaults(store):
    def run(conn):
        return (db.entity_row(conn, owner_page(conn)), db.entity_row(conn, friend_page(conn)),
                db.entity_row(conn, db.group_entity(conn, OWNER, GROUP, "Climbers")))
    owner, friend, group = tx(store, run)
    assert owner["default_visibility"] == "owner_dm"
    assert friend["default_visibility"] == "source_chat"
    assert group["default_visibility"] == "this_group" and group["telegram_chat_id"] == GROUP


def test_add_logs_one_event_with_the_row(store):
    fact_id, unit_id = add_owner_fact(store)
    events = store._conn.execute("SELECT op, fact_id, before_json, after_json FROM memory_events").fetchall()
    assert [(op, fid, before) for op, fid, before, _ in events] == [("add", fact_id, None)]
    assert json.loads(events[0][3])["text"] == "Allergic to peanuts"


def test_text_is_stored_plain(store):
    fact_id, _ = add_owner_fact(store, "- • Loves tea {any} {core owner 2026-01-01}")
    assert db.fact_row(store._conn, fact_id)["text"] == "Loves tea"


def test_an_identical_fact_is_corroborated_not_written_twice(store):
    first, _ = add_owner_fact(store)
    second, _ = add_owner_fact(store)
    assert first == second
    assert store._conn.execute("SELECT COUNT(*) FROM memory_facts").fetchone()[0] == 1
    assert db.fact_row(store._conn, first)["use_count"] == 1


def test_a_said_chat_fact_must_rest_on_a_human_message(store):
    dom_reply = message(store, OWNER, "I had dumplings today", role="assistant", sender=None)
    owner_says = message(store, OWNER, "I had laksa today", sender=OWNER)

    def add(message_ids):
        def run(conn):
            unit = engine.open_unit(conn, "memory_pass", "After your DM")
            return unit.add(owner_page(conn), "Had dumplings", voice="said", source_kind="chat",
                            source_chat_id=str(OWNER), message_ids=message_ids)
        return run

    for ids, code in (([], "said_needs_message"), ([dom_reply], "not_a_human_message")):
        with pytest.raises(Refused) as caught:
            tx(store, add(ids))
        assert caught.value.code == code
    assert store._conn.execute("SELECT COUNT(*) FROM memory_change_units").fetchone()[0] == 0  # rolled back
    bot = message(store, GROUP, "beep", is_bot=1)
    pac = message(store, GROUP, "busy", pac_seen=1)
    for bad in (bot, pac):
        with pytest.raises(Refused):
            tx(store, add([bad]))
    assert tx(store, add([owner_says]))


def test_a_unit_is_all_or_nothing(store):
    keep, _ = add_owner_fact(store, "Walks after lunch")

    def run(conn):
        unit = engine.open_unit(conn, "memory_pass", "After your DM")
        unit.correct(keep, "Walks after dinner")
        unit.replace(keep, 99999)  # no such fact: refused, so the correction must not stand either

    with pytest.raises(Refused):
        tx(store, run)
    assert db.fact_row(store._conn, keep)["text"] == "Walks after lunch"
    assert len(units(store)) == 1


def test_merge_replaces_the_others_and_moves_their_sources(store):
    a_msg, b_msg = message(store, OWNER, "a", sender=OWNER), message(store, OWNER, "b", sender=OWNER)

    def run(conn):
        unit = engine.open_unit(conn, "memory_pass", "After your DM")
        page = owner_page(conn)
        a = unit.add(page, "Likes tea", voice="said", source_kind="chat", source_chat_id=str(OWNER), message_ids=[a_msg])
        b = unit.add(page, "Drinks tea", voice="said", source_kind="chat", source_chat_id=str(OWNER), message_ids=[b_msg])
        unit.merge(a, [b], "Likes and drinks tea daily")
        return a, b

    a, b = tx(store, run)
    assert db.fact_row(store._conn, a)["text"] == "Likes and drinks tea daily"
    assert db.fact_row(store._conn, b)["status"] == "replaced"
    assert db.fact_row(store._conn, b)["superseded_by_fact_id"] == a
    assert {s["message_id"] for s in db.sources(store._conn, a)} == {a_msg, b_msg}


def test_undo_reverses_a_whole_unit(store):
    keep, _ = add_owner_fact(store, "Walks after lunch")

    def run(conn):
        unit = engine.open_unit(conn, "memory_pass", "After your DM")
        new = unit.add(owner_page(conn), "Walks after dinner", voice="inferred", source_kind="chat",
                       source_chat_id=str(OWNER))
        unit.replace(keep, new)
        return unit.id, new

    unit_id, new = tx(store, run)
    undo_id = tx(store, lambda conn: engine.undo_unit(conn, unit_id))
    assert db.fact_row(store._conn, new) is None
    assert db.fact_row(store._conn, keep)["status"] == "current"
    assert tuple(units(store)[1]) == (unit_id, "memory_pass", undo_id)
    assert not tx(store, lambda conn: engine.undoable(conn, unit_id))
    # an accidental Undo is itself undoable
    tx(store, lambda conn: engine.undo_unit(conn, undo_id))
    assert db.fact_row(store._conn, new)["text"] == "Walks after dinner"
    assert db.fact_row(store._conn, keep)["status"] == "replaced"


def test_undo_refuses_to_clobber_a_later_edit(store):
    fact_id, unit_id = add_owner_fact(store, "Walks after lunch", actor="memory_pass")

    def later(conn):
        engine.open_unit(conn, "owner", "Corrected").correct(fact_id, "Walks after breakfast")

    tx(store, later)
    with pytest.raises(UndoConflict) as caught:
        tx(store, lambda conn: engine.undo_unit(conn, unit_id))
    assert caught.value.fact_ids == (fact_id,)
    assert db.fact_row(store._conn, fact_id)["text"] == "Walks after breakfast"


def test_undo_checks_every_column_a_unit_changed_not_only_its_last_op(store):
    """A unit that moved a fact and then changed another column of it: a later edit of the moved column blocks Undo,
    though the unit's last op on the fact still stands."""
    fact_id, _ = add_owner_fact(store, "Walks after lunch", layer="warm")

    def run(conn):
        unit = engine.open_unit(conn, "memory_pass", "Two ops")
        unit.set_layer(fact_id, "hot")
        unit.set_policy(fact_id, "ask")
        return unit.id

    unit_id = tx(store, run)
    tx(store, lambda conn: engine.open_unit(conn, "owner", "Moved down").set_layer(fact_id, "cold"))
    with pytest.raises(UndoConflict):
        tx(store, lambda conn: engine.undo_unit(conn, unit_id))
    assert db.fact_row(store._conn, fact_id)["layer"] == "cold"


def test_partial_undo_leaves_the_changed_fact(store):
    def run(conn):
        unit = engine.open_unit(conn, "memory_pass", "After your DM")
        a = unit.add(owner_page(conn), "Fact A", voice="said", source_kind="owner")
        b = unit.add(owner_page(conn), "Fact B", voice="said", source_kind="owner")
        return unit.id, a, b

    unit_id, a, b = tx(store, run)
    tx(store, lambda conn: engine.open_unit(conn, "owner", "edit").correct(a, "Fact A, corrected"))
    tx(store, lambda conn: engine.undo_unit(conn, unit_id, partial=True))
    assert db.fact_row(store._conn, a)["text"] == "Fact A, corrected"
    assert db.fact_row(store._conn, b) is None
    assert units(store)[0][2] is None  # not wholly undone: still listed as undoable for what is left
    assert tx(store, lambda conn: engine.undoable(conn, unit_id))


def test_recall_does_not_block_undo(store):
    fact_id, unit_id = add_owner_fact(store, actor="memory_pass")
    tx(store, lambda conn: engine.open_unit(conn, "owner", "x").touch([fact_id]))
    tx(store, lambda conn: engine.undo_unit(conn, unit_id))
    assert db.fact_row(store._conn, fact_id) is None


def test_migration_units_are_not_undoable(store):
    _, unit_id = add_owner_fact(store, actor="migration")
    with pytest.raises(Refused):
        tx(store, lambda conn: engine.undo_unit(conn, unit_id))


def demote(store, fact_id):
    def run(conn):
        unit = engine.open_unit(conn, "auto_demote", "Nightly upkeep")
        unit.set_layer(fact_id, "warm", reason="Not mentioned since 9 November; still recalled when relevant")
        return unit.id
    unit_id = tx(store, run)
    event_id = store._conn.execute("SELECT id FROM memory_events WHERE unit_id = ? AND op = 'demote'",
                                   (unit_id,)).fetchone()[0]
    return unit_id, event_id


def test_keep_in_mind_moves_it_back_and_dom_asks_next_time(store):
    fact_id, _ = add_owner_fact(store)
    unit_id, event_id = demote(store, fact_id)
    assert db.fact_row(store._conn, fact_id)["layer"] == "warm"
    tx(store, lambda conn: engine.undo_demotion(conn, event_id))
    row = db.fact_row(store._conn, fact_id)
    assert (row["layer"], row["demote_policy"]) == ("hot", "ask")
    history = [r[0] for r in store._conn.execute("SELECT reason FROM memory_events WHERE fact_id = ? ORDER BY id",
                                                 (fact_id,))]
    assert engine.KEEP_IN_MIND_REASON in history
    with pytest.raises(Refused):
        tx(store, lambda conn: engine.undo_demotion(conn, event_id))
    assert units(store)[1][2] is not None  # the upkeep unit had one move, now undone


def test_undoing_a_whole_upkeep_unit_also_makes_dom_ask(store):
    fact_id, _ = add_owner_fact(store)
    unit_id, _ = demote(store, fact_id)
    tx(store, lambda conn: engine.undo_unit(conn, unit_id))
    row = db.fact_row(store._conn, fact_id)
    assert (row["layer"], row["demote_policy"]) == ("hot", "ask")


def test_widening_needs_the_owner(store):
    fact_id, _ = add_owner_fact(store)
    with pytest.raises(Refused):
        tx(store, lambda conn: engine.open_unit(conn, "memory_pass", "x").set_visibility(fact_id, "any"))
    tx(store, lambda conn: engine.open_unit(conn, "memory_pass", "x").set_visibility(fact_id, "owner_dm"))
    tx(store, lambda conn: engine.open_unit(conn, "owner", "x").set_visibility(fact_id, "any"))
    assert db.fact_row(store._conn, fact_id)["visibility_override"] == "any"


def test_default_visibility_change_is_logged_and_undoable(store):
    page = tx(store, friend_page)
    unit_id = tx(store, lambda conn: (u := engine.open_unit(conn, "owner", "x")).set_default_visibility(page, "owner_dm") or u.id)
    assert db.entity_row(store._conn, page)["default_visibility"] == "owner_dm"
    tx(store, lambda conn: engine.undo_unit(conn, unit_id))
    assert db.entity_row(store._conn, page)["default_visibility"] == "source_chat"


def test_inbox_items_are_logged_and_undoable(store):
    def run(conn):
        unit = engine.open_unit(conn, "memory_pass", "x")
        return unit.id, unit.inbox_create("unfiled", "She moved to Oslo", "Dom couldn't tell who 'she' is")
    unit_id, inbox_id = tx(store, run)
    assert db.inbox_row(store._conn, inbox_id)["state"] == "needs_owner"
    tx(store, lambda conn: engine.undo_unit(conn, unit_id))
    assert db.inbox_row(store._conn, inbox_id) is None


def test_forget_deletes_and_scrubs_every_trace_of_the_wording(store, tmp_path):
    secret = "Sees a therapist on Tuesdays"
    said = message(store, OWNER, "fyi I see a therapist on tuesdays", sender=OWNER)

    def run(conn):
        unit = engine.open_unit(conn, "memory_pass", "After your DM")
        fact_id = unit.add(owner_page(conn), secret, voice="said", source_kind="chat", source_chat_id=str(OWNER),
                           message_ids=[said], layer="hot")
        unit.set_layer(fact_id, "warm", reason="test")
        return fact_id

    fact_id = tx(store, run)
    tx(store, lambda conn: engine.open_unit(conn, "owner", "c").correct(fact_id, secret + " at 6pm"))
    store._conn.execute(
        "INSERT INTO knowledge_facts (source_key, source_kind, text, content_hash, memory_fact_id) "
        "VALUES ('m1', 'note', ?, 'h', ?)", (secret, fact_id))
    store._conn.execute(
        "INSERT INTO knowledge_facts (source_key, source_kind, text, content_hash, message_id) "
        "VALUES ('msg1', 'message', 'fyi I see a therapist', 'h2', ?)", (said,))
    preview = tx(store, lambda conn: engine.forget_preview(conn, fact_id))
    assert preview.text == secret + " at 6pm" and preview.history == 3 and preview.messages == 1
    tx(store, lambda conn: engine.forget_fact(conn, fact_id, exclude_messages=True))
    conn = store._conn
    assert db.fact_row(conn, fact_id) is None
    assert conn.execute("SELECT COUNT(*) FROM memory_fact_sources").fetchone()[0] == 0
    for table in ("memory_events", "memory_change_units", "memory_inbox", "knowledge_facts"):
        for row in conn.execute(f"SELECT * FROM {table}"):
            assert "therapist" not in json.dumps(tuple(row)).lower(), (table, tuple(row))
    assert conn.execute("SELECT COUNT(*) FROM memory_facts_fts WHERE memory_facts_fts MATCH 'therapist'").fetchone()[0] == 0
    log = conn.execute("SELECT op, summary FROM memory_events ORDER BY id").fetchall()
    assert tuple(log[-1]) == ("forget", engine.FORGOTTEN)
    assert all(summary == engine.FORGOTTEN for _, summary in log)
    assert tuple(conn.execute("SELECT excluded_from_memory, text FROM messages WHERE id = ?", (said,)).fetchone()) == (
        1, "fyi I see a therapist on tuesdays")  # still in the chat, out of Dom's search
    # the earlier units can no longer bring it back
    for unit_id, actor, _ in units(store):
        if actor != "owner":
            with pytest.raises((Refused, UndoConflict)):
                tx(store, lambda c: engine.undo_unit(c, unit_id))


def test_forget_without_the_checkbox_keeps_the_message_searchable(store):
    said = message(store, OWNER, "I like jazz", sender=OWNER)

    def run(conn):
        return engine.open_unit(conn, "memory_pass", "x").add(
            owner_page(conn), "Likes jazz", voice="said", source_kind="chat", source_chat_id=str(OWNER),
            message_ids=[said])

    fact_id = tx(store, run)
    tx(store, lambda conn: engine.forget_fact(conn, fact_id))
    assert store._conn.execute("SELECT excluded_from_memory FROM messages WHERE id = ?", (said,)).fetchone()[0] == 0


def test_a_merged_page_takes_no_new_facts_and_finds_its_target(store):
    def run(conn):
        a = db.ensure_entity(conn, "topic", "climbing", "Climbing", str(OWNER))
        b = db.ensure_entity(conn, "topic", "bouldering", "Bouldering", str(OWNER))
        conn.execute("UPDATE memory_entities SET merged_into_id = ? WHERE id = ?", (a, b))
        return a, b
    a, b = tx(store, run)
    assert tx(store, lambda conn: db.ensure_entity(conn, "topic", "bouldering", "x", str(OWNER))) == a
    with pytest.raises(Refused):
        tx(store, lambda conn: engine.open_unit(conn, "owner", "x").add(b, "x", voice="said", source_kind="owner"))


def test_reflections_are_a_separate_table_no_fact_read_touches(store):
    """Dom's feelings about people live on his own page only: the fact reads never join `dom_reflections`."""
    import inspect

    from dom.memory import db as memory_db

    assert "dom_reflections" not in inspect.getsource(memory_db)
    with pytest.raises(sqlite3.IntegrityError):
        store._conn.execute("INSERT INTO memory_facts (about_entity_id, text, voice, source_kind, layer, content_hash, "
                            "created_at, updated_at) VALUES (1, 'x', 'dom_own', 'owner', 'hot', 'h', 'n', 'n')")


# ---- review findings (PR #292) -----------------------------------------------------------------------


def test_no_writer_but_the_owner_can_add_a_fact_wider_than_its_floor(store):
    def run(conn):
        return engine.open_unit(conn, "memory_pass", "x").add(
            owner_page(conn), "Owner secret", voice="said", source_kind="owner", override="any")
    with pytest.raises(Refused) as caught:
        tx(store, run)
    assert caught.value.code == "widen_needs_owner"
    with pytest.raises(ValueError):
        tx(store, lambda conn: db.ensure_entity(conn, "person", "9", "Nine", str(OWNER), default_visibility="any"))


def test_undo_keeps_sources_and_links_added_later(store):
    said = [message(store, OWNER, f"m{n}", sender=OWNER) for n in range(3)]

    def run(conn):
        unit = engine.open_unit(conn, "memory_pass", "x")
        return unit.add(owner_page(conn), "Likes tea", voice="said", source_kind="chat", source_chat_id=str(OWNER),
                        message_ids=[said[0]], layer="hot")

    fact_id = tx(store, run)
    unit_id, _ = demote(store, fact_id)
    tx(store, lambda conn: engine.open_unit(conn, "memory_pass", "y").add_source(fact_id, message_ids=said[1:]))
    e1 = tx(store, friend_page)
    e2 = tx(store, lambda conn: db.group_entity(conn, OWNER, GROUP, "G"))
    link1 = tx(store, lambda conn: (u := engine.open_unit(conn, "owner", "l1")).link(fact_id, e1) or u.id)
    tx(store, lambda conn: engine.open_unit(conn, "owner", "l2").link(fact_id, e2))
    tx(store, lambda conn: engine.undo_unit(conn, unit_id))
    assert {s["message_id"] for s in db.sources(store._conn, fact_id)} == set(said)
    tx(store, lambda conn: engine.undo_unit(conn, link1))
    assert db.links(store._conn, fact_id) == [e2]


def test_forget_scrubs_the_inbox_card_it_came_from(store):
    def run(conn):
        unit = engine.open_unit(conn, "import", "Import")
        card = unit.inbox_create("import_fact", "Has a rare condition", "Waiting to be filed")
        fact_id = unit.add(owner_page(conn), "Has a rare condition", voice="said", source_kind="import")
        unit.inbox_resolve(card, fact_id=fact_id)
        dispute = unit.inbox_create("disputed", "Has a rarer condition", "New wording", target_fact_id=fact_id)
        return fact_id, card, dispute

    fact_id, card, dispute = tx(store, run)
    tx(store, lambda conn: engine.forget_fact(conn, fact_id))
    for table in ("memory_inbox", "memory_events"):
        for row in store._conn.execute(f"SELECT * FROM {table}"):
            assert "condition" not in json.dumps(tuple(row)).lower(), (table, tuple(row))


def test_ids_are_never_reused_after_forget(store):
    first, _ = add_owner_fact(store, "First")
    tx(store, lambda conn: engine.forget_fact(conn, first))
    second, _ = add_owner_fact(store, "Second")
    assert second != first
    assert tx(store, lambda conn: engine.forget_preview(conn, second)).history == 1


def test_undoing_an_undo_after_a_source_id_was_reused_does_not_crash(store):
    said = message(store, OWNER, "z", sender=OWNER)

    def run(conn):
        unit = engine.open_unit(conn, "memory_pass", "x")
        return unit.id, unit.add(owner_page(conn), "Fact Z", voice="said", source_kind="chat",
                                 source_chat_id=str(OWNER), message_ids=[said])
    unit_id, _ = tx(store, run)
    undo = tx(store, lambda conn: engine.undo_unit(conn, unit_id))
    other, _ = add_owner_fact(store, "Other")
    tx(store, lambda conn: engine.open_unit(conn, "memory_pass", "y").add_source(other, message_ids=[said]))
    tx(store, lambda conn: engine.undo_unit(conn, undo))
    assert store._conn.execute("SELECT COUNT(*) FROM memory_facts WHERE text = 'Fact Z'").fetchone()[0] == 1


def test_undoing_any_move_down_by_dom_makes_him_ask(store):
    fact_id, _ = add_owner_fact(store)
    unit_id = tx(store, lambda conn: (u := engine.open_unit(conn, "memory_pass", "x")).set_layer(fact_id, "warm") or u.id)
    tx(store, lambda conn: engine.undo_unit(conn, unit_id))
    assert db.fact_row(store._conn, fact_id)["demote_policy"] == "ask"


def test_keep_in_mind_restores_the_layer_it_came_from(store):
    fact_id, _ = add_owner_fact(store, layer="warm")

    def run(conn):
        unit = engine.open_unit(conn, "auto_demote", "x")
        unit.set_layer(fact_id, "cold")
        return conn.execute("SELECT id FROM memory_events WHERE unit_id = ? AND op = 'demote'", (unit.id,)).fetchone()[0]
    event = tx(store, run)
    tx(store, lambda conn: engine.undo_demotion(conn, event))
    assert db.fact_row(store._conn, fact_id)["layer"] == "warm"


def test_merge_checks_first_and_its_undo_takes_the_copied_sources_back(store):
    a_msg, b_msg = message(store, OWNER, "a", sender=OWNER), message(store, OWNER, "b", sender=OWNER)

    def seed(conn):
        unit = engine.open_unit(conn, "memory_pass", "seed")
        page = owner_page(conn)
        a = unit.add(page, "Tea", voice="said", source_kind="chat", source_chat_id=str(OWNER), message_ids=[a_msg])
        b = unit.add(page, "Drinks tea", voice="said", source_kind="chat", source_chat_id=str(OWNER), message_ids=[b_msg])
        return a, b
    a, b = tx(store, seed)
    with pytest.raises(Refused):
        tx(store, lambda conn: engine.open_unit(conn, "memory_pass", "m").merge(99999, [b], "x"))
    with pytest.raises(Refused):
        tx(store, lambda conn: engine.open_unit(conn, "memory_pass", "m").merge(a, [99999], "x"))
    unit_id = tx(store, lambda conn: (u := engine.open_unit(conn, "memory_pass", "m")).merge(a, [b], "Likes tea") or u.id)
    tx(store, lambda conn: engine.undo_unit(conn, unit_id))
    assert {s["message_id"] for s in db.sources(store._conn, a)} == {a_msg}
    assert db.fact_row(store._conn, a)["text"] == "Tea"
    assert db.fact_row(store._conn, b)["status"] == "current"


def test_a_partial_undo_that_can_undo_nothing_refuses(store):
    fact_id, unit_id = add_owner_fact(store, actor="memory_pass")
    tx(store, lambda conn: engine.open_unit(conn, "owner", "c").correct(fact_id, "Changed"))
    with pytest.raises(UndoConflict):
        tx(store, lambda conn: engine.undo_unit(conn, unit_id, partial=True))
    assert store._conn.execute("SELECT COUNT(*) FROM memory_change_units WHERE actor = 'undo'").fetchone()[0] == 0


def test_undoing_an_add_that_another_fact_points_at_is_a_conflict(store):
    old, _ = add_owner_fact(store, "Walks after lunch")

    def run(conn):
        unit = engine.open_unit(conn, "memory_pass", "x")
        return unit.id, unit.add(owner_page(conn), "Walks after dinner", voice="said", source_kind="owner")
    unit_id, new = tx(store, run)
    tx(store, lambda conn: engine.open_unit(conn, "owner", "r").replace(old, new))
    with pytest.raises(UndoConflict):
        tx(store, lambda conn: engine.undo_unit(conn, unit_id))


def test_a_unit_must_be_inside_a_transaction(store):
    with pytest.raises(AssertionError):
        engine.open_unit(store._conn, "owner", "x")


def test_owner_dm_scope_needs_the_owners_chat():
    from dom.memory import visibility as vis

    fake = {"id": 1, "about_entity_id": 1, "source_chat_id": None, "source_kind": "owner", "visibility_override": None,
            "entity_default": "owner_dm", "entity_chat": None, "entity_kind": "owner"}
    assert db.visible_facts([fake], vis.Where(str(OWNER), "owner_dm"), str(OWNER)) == [fake]
    assert db.visible_facts([fake], vis.Where("999", "owner_dm"), str(OWNER)) == []
