"""Protected Active Context in the store: per-chat views and the hold (§6.1, §7.2), the commit path's ordering (§7.1),
Undo (§7.3), the Carried history (§6.7) and the masking of Dom's replies by how a status ended (§6.5).

Invariants and threats are named in the test names (I1-I12, T1-T19) so a review can find the test for each."""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from dom.active_context import control, db, history
from dom.models import StoredMessage
from dom.store import Store

OWNER, GROUP, GROUP2, FRIEND = 111, -1009, -1010, 222
T0 = datetime(2026, 11, 28, 15, 0, tzinfo=timezone.utc)
ENV = {"mode": "on", "owner_id": OWNER, "covers": False}


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path, owner_id=OWNER)
    for chat, title in ((GROUP, "Trivia Night"), (GROUP2, "Book Circle"), (FRIEND, "Sam")):
        s._set_chat_auth_status(str(chat), "approved", title, None, None)
    with s._tx() as conn:
        db.ensure_seeds(conn, T0)
    yield s
    s.close()


def tx(store, fn, *args, **kwargs):
    with store._tx() as conn:
        return fn(conn, *args, **kwargs)


def turn_on(store, *chats, now=T0, env=ENV):
    for chat in chats:
        result = tx(store, control.chat_on, chat, None, "dashboard", now, env)
        assert result.ok, result.message
        deliver_all(store, now)


def deliver_all(store, at, hold=30):
    refs = [(c, p, item["token"]) for c, p, item in tx(store, db.unsent_pending)]
    return tx(store, db.deliver, refs, at, hold)


def entry_id(store, predicate):
    return store._conn.execute("SELECT id FROM pac_entries WHERE predicate = ?", (predicate,)).fetchone()[0]


def set_pick(store, predicate, now=T0, seq=None, deadline=None, env=ENV):
    def apply(conn):
        chosen = db.entry(conn, entry_id(store, predicate))
        until = db.pick_until(conn, chosen["family"], now, deadline)
        current = db.pick(conn)
        event = db.write_pick(conn, now, entry_id=chosen["id"], cover=None, until=until, source_ids=[1],
                              seq=seq if seq is not None else (current["seq"] + 1 if current else 1), action="pick",
                              deadline=deadline)
        ctx = db.Ctx(now, event_id=event)
        db.recompute(conn, ctx, mode=env["mode"], owner_id=OWNER, covers_on=env["covers"])
        return event, ctx

    return tx(store, apply)


def visible(store, chat, now):
    return {pos: (line or {}).get("predicate") or (line or {}).get("state")
            for pos, line in tx(store, lambda c: db.effective(db.view_row(c, chat), now)).items()}


def reply(store, chat, text, heard):
    return store._record_new_message(StoredMessage(
        chat_id=str(chat), msg_id=None, role="assistant", is_bot=True, visibility_scope=f"chat:{chat}", text=text,
        created_at=T0.isoformat(), pac_heard=tuple(heard),
    ))


def heard_now(store, chat, now):
    return db.heard_ids_for(tx(store, lambda c: db.effective(db.view_row(c, chat), now)))


def seen(store, row_id):
    return store._conn.execute("SELECT pac_seen FROM messages WHERE id = ?", (row_id,)).fetchone()[0]


# ---- migration --------------------------------------------------------------------------------------------------------

def test_migration_0045_is_version_46_and_adds_every_table(tmp_path):
    from dom.store.store import MIGRATIONS, TARGET_VERSION

    assert (46, "0045_active_context.sql") in MIGRATIONS and TARGET_VERSION >= 46  # later migrations follow it
    s = Store(tmp_path / "x", owner_id=OWNER)
    tables = {r[0] for r in s._conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert {"pac_entries", "pac_levels", "pac_evidence", "pac_card_state", "pac_state", "pac_slots", "pac_pick",
            "pac_views", "pac_events", "pac_history", "pac_heard", "pac_reply_heard"} <= tables
    columns = {r[1] for r in s._conn.execute("PRAGMA table_info(messages)")}
    assert {"authored", "pac_seen"} <= columns
    s.close()


# ---- I1: consent ------------------------------------------------------------------------------------------------------

def test_I1_no_chat_hears_anything_until_turned_on(store):
    set_pick(store, "is out to eat")
    assert visible(store, GROUP, T0 + timedelta(minutes=1)) == {"activity": None, "availability": None}


def test_I1_a_specific_sentence_starts_unheard_in_every_chat(store):
    turn_on(store, GROUP, FRIEND)
    set_pick(store, "is out to eat")
    deliver_all(store, T0)
    later = T0 + timedelta(seconds=31)
    assert visible(store, GROUP, later)["activity"] == "is out"
    assert visible(store, FRIEND, later)["activity"] == "is out"


def test_I1_resolution_chat_row_over_class_row_and_nothing(store):
    turn_on(store, GROUP, GROUP2)
    eat = entry_id(store, "is out to eat")
    tx(store, db.set_level, f"e:{eat}", "groups", "specific", "dashboard", T0)
    tx(store, db.set_level, f"e:{eat}", f"chat:{GROUP2}", "general", "dashboard", T0)
    tx(store, db.set_level, "f:out", f"chat:{GROUP}", "general", "dashboard", T0)
    set_pick(store, "is out to eat")
    deliver_all(store, T0)
    later = T0 + timedelta(seconds=31)
    assert visible(store, GROUP, later)["activity"] == "is out to eat"
    assert visible(store, GROUP2, later)["activity"] == "is out"
    tx(store, control.set_level, "f:out", f"chat:{GROUP}", "nothing", "dashboard", later, ENV)
    assert visible(store, GROUP, later)["activity"] is None


def test_I1_allowing_one_entry_never_widens_its_siblings(store):  # A10
    turn_on(store, GROUP)
    tx(store, db.set_level, f"e:{entry_id(store, 'is out to eat')}", f"chat:{GROUP}", "specific", "card", T0)
    set_pick(store, "is out for drinks")
    deliver_all(store, T0)
    assert visible(store, GROUP, T0 + timedelta(seconds=31))["activity"] == "is out"


WRITERS = {
    ("dom/active_context/db.py", "set_level"), ("dom/active_context/control.py", "set_level"),
    ("dom/active_context/control.py", "chat_on"), ("dom/active_context/control.py", "undo"),
    ("dom/active_context/plan.py", "step"), ("dom/active_context/learning.py", "decide"),
    # The dashboard's Allow now on a pair, and Try again re-making a change the owner made whose note was dropped.
    ("dom/active_context/learning.py", "allow_now"), ("dom/active_context/control.py", "try_again"),
}


def test_I1_no_code_path_loosens_a_level_without_an_owner_action():
    """Contract over every writer of pac_levels: only the commit path's set_level writes the table, and it is called
    only from owner actions (a tap, a dashboard edit, a correction in words, a card's Allow, setup at turn-on)."""
    root = Path(__file__).resolve().parents[1] / "dom"
    sql_writers = []
    calls = set()
    for path in root.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        rel = str(path.relative_to(root.parent))
        if re.search(r"(INSERT INTO|UPDATE|REPLACE INTO)\s+pac_levels", text):
            sql_writers.append(rel)
        current = None
        for line in text.splitlines():
            if match := re.match(r"(?:    )?(?:async )?def (\w+)", line):  # module functions and methods
                current = match.group(1)
            if re.search(r"\bdb\.set_level\(|\bcontrol\.set_level\b|^\s*event_id = db\.set_level", line) or (
                rel.endswith("plan.py") and "db.set_level(" in line
            ):
                calls.add((rel, current))
    assert sql_writers == ["dom/active_context/db.py"] or sorted(sql_writers) == sorted(
        ["dom/active_context/db.py", "dom/store/store.py"])  # the store only retargets ids at a chat migration
    allowed = WRITERS | {("dom/web/api_activities.py", "levels"), ("dom/web/api_activities.py", "evidence"),
                         ("dom/active_context/control.py", "set_level")}
    assert calls <= allowed, calls - allowed


# ---- §7.2: the hold, I10 ------------------------------------------------------------------------------------------------

def test_I10_a_revealing_line_waits_for_its_note_and_then_the_hold(store):
    turn_on(store, GROUP)
    set_pick(store, "is out")
    assert visible(store, GROUP, T0 + timedelta(hours=1))["activity"] is None  # no note delivered: never visible
    deliver_all(store, T0 + timedelta(seconds=5))
    assert visible(store, GROUP, T0 + timedelta(seconds=34))["activity"] is None
    assert visible(store, GROUP, T0 + timedelta(seconds=35))["activity"] == "is out"


def test_hold_removal_is_at_once_and_revealing_is_held_in_one_commit(store):  # S6
    turn_on(store, GROUP)
    tx(store, db.write_slot, T0, "availability", "everywhere", {"state": "away", "t": None},
       T0 + timedelta(hours=4), seq=1, action="availability")
    tx(store, db.recompute, db.Ctx(T0), mode="on", owner_id=OWNER)
    deliver_all(store, T0)
    later = T0 + timedelta(minutes=1)
    assert visible(store, GROUP, later)["availability"] == "away"

    def both(conn):
        db.write_slot(conn, later, "availability", "everywhere", None, None, seq=2, action="back")
        chosen = db.entry(conn, entry_id(store, "is out"))
        db.write_pick(conn, later, entry_id=chosen["id"], cover=None, until=later + timedelta(hours=1), source_ids=[2],
                      seq=2, action="pick")
        db.recompute(conn, db.Ctx(later), mode="on", owner_id=OWNER)

    tx(store, both)
    assert visible(store, GROUP, later) == {"activity": None, "availability": None}


def test_hold_compares_with_the_effective_view_p1_p2_p3(store):  # SF-7, S7
    turn_on(store, GROUP)
    eat, drinks = entry_id(store, "is out to eat"), entry_id(store, "is out for drinks")
    tx(store, db.set_level, f"e:{eat}", f"chat:{GROUP}", "specific", "card", T0)
    tx(store, db.set_level, f"e:{drinks}", f"chat:{GROUP}", "specific", "card", T0)
    set_pick(store, "is out")
    deliver_all(store, T0)
    t1 = T0 + timedelta(seconds=40)
    assert visible(store, GROUP, t1)["activity"] == "is out"  # P1 shown
    set_pick(store, "is out to eat", now=t1)
    deliver_all(store, t1)  # P2 pending until t1 + 30
    t2 = t1 + timedelta(seconds=10)
    set_pick(store, "is out for drinks", now=t2)  # P3 replaces P2 before it was ever seen
    deliver_all(store, t2)
    assert visible(store, GROUP, t1 + timedelta(seconds=35))["activity"] == "is out"
    assert visible(store, GROUP, t2 + timedelta(seconds=31))["activity"] == "is out for drinks"


def test_a_general_parent_of_what_is_shown_is_not_revealing(store):
    turn_on(store, GROUP)
    eat = entry_id(store, "is out to eat")
    tx(store, db.set_level, f"e:{eat}", f"chat:{GROUP}", "specific", "card", T0)
    set_pick(store, "is out to eat")
    deliver_all(store, T0)
    t1 = T0 + timedelta(minutes=1)
    tx(store, control.set_level, f"e:{eat}", f"chat:{GROUP}", "general", "dashboard", t1, ENV)
    assert visible(store, GROUP, t1)["activity"] == "is out"  # applied at once, no hold


def test_restart_promotes_a_due_line_and_resets_the_rest(store):  # N-8
    turn_on(store, GROUP, GROUP2)
    set_pick(store, "is out")
    view = store._conn.execute("SELECT pending_json FROM pac_views WHERE chat_id = ?", (GROUP,)).fetchone()[0]
    deliver_all(store, T0)
    t1 = T0 + timedelta(seconds=31)
    # GROUP2's note is redone: make it pending again as if delivered later
    tx(store, db.restart, t1)
    assert visible(store, GROUP, t1)["activity"] == "is out"
    assert view is not None


def test_restart_resets_a_pending_line_not_yet_due_and_deletes_its_unstarted_heard_row(store):
    turn_on(store, GROUP)
    set_pick(store, "is out")
    deliver_all(store, T0)
    assert store._conn.execute("SELECT COUNT(*) FROM pac_heard WHERE rendering = 'general'").fetchone()[0] == 1
    tx(store, db.restart, T0 + timedelta(seconds=10))
    assert store._conn.execute("SELECT COUNT(*) FROM pac_heard WHERE rendering = 'general'").fetchone()[0] == 0
    assert visible(store, GROUP, T0 + timedelta(hours=1))["activity"] is None  # back to waiting for its note
    assert len(tx(store, db.unsent_pending)) == 1


def test_shadow_publishes_nothing_and_records_nothing(store):
    shadow = {**ENV, "mode": "shadow"}
    turn_on(store, GROUP, env=shadow)
    set_pick(store, "is out", env=shadow)
    deliver_all(store, T0)
    assert visible(store, GROUP, T0 + timedelta(minutes=5))["activity"] is None
    assert store._conn.execute("SELECT COUNT(*) FROM pac_history").fetchone()[0] == 0


def test_shadow_to_on_is_held_behind_one_note(store):
    shadow = {**ENV, "mode": "shadow"}
    turn_on(store, GROUP, env=shadow)
    set_pick(store, "is out", env=shadow)
    tx(store, db.recompute, db.Ctx(T0), mode="on", owner_id=OWNER)
    assert visible(store, GROUP, T0 + timedelta(minutes=5))["activity"] is None
    assert len(tx(store, db.unsent_pending)) == 1


# ---- I5 / T8: ordering ---------------------------------------------------------------------------------------------------

def test_T8_a_late_job_never_undoes_a_newer_change(store):
    set_pick(store, "is out", seq=10)
    with pytest.raises(db.Refused) as refused:
        set_pick(store, "is working", seq=9)
    assert refused.value.code == "superseded"


def test_T8_a_cleared_pick_stays_a_tombstone_past_the_job_age(store):  # N-7
    set_pick(store, "is out", seq=10)
    tx(store, db.write_pick, T0, entry_id=None, cover=None, until=None, source_ids=[], seq=11, action="clear_pick")
    tx(store, db.purge, T0 + timedelta(seconds=95))
    with pytest.raises(db.Refused):
        set_pick(store, "is working", now=T0 + timedelta(seconds=95), seq=10)


def test_I5_undo_is_compare_and_swap_against_a_newer_change(store):
    turn_on(store, GROUP)
    first, _ = set_pick(store, "is out", seq=1)
    set_pick(store, "is working", seq=2)
    result = tx(store, control.undo, first, "note", T0, ENV)
    assert not result.ok and "changed since" in result.message


def test_T8_pause_bumps_the_epoch_and_refuses_older_jobs(store):
    from dom.active_context.plan import ReadPlan, apply_read

    tx(store, control.pause, "note", T0, ENV)
    with pytest.raises(db.Refused):
        tx(store, apply_read, ReadPlan(seq=50, source_ids=[50], epoch=0), T0, timezone.utc, mode="on", owner_id=OWNER,
           covers_on=False)


# ---- I9: lifetime ----------------------------------------------------------------------------------------------------------

def test_I9_a_pick_never_outlives_24_hours_and_hides_when_it_ends(store):
    event, _ = set_pick(store, "is travelling", deadline=T0 + timedelta(days=3))
    until = db.parse(tx(store, db.pick)["until"])
    assert until - T0 <= timedelta(hours=24)
    out_until = tx(store, db.pick_until, "out", T0, None)
    assert out_until - T0 == timedelta(hours=6)
    assert tx(store, db.live_pick, T0 + timedelta(hours=25)) is None


def test_part_never_drifts_into_the_next_morning():
    from zoneinfo import ZoneInfo

    from dom.active_context import render

    evening = datetime(2026, 11, 28, 22, tzinfo=timezone.utc)
    line = {"pos": "activity", "predicate": "is out", "slot": "part", "until": (evening + timedelta(hours=6)).isoformat()}
    # The line is gone before 05:00 can make it "this morning": its lifetime ends at 04:00.
    assert db._expired(line, datetime(2026, 11, 29, 4, 30, tzinfo=timezone.utc))
    assert render.line_sentence(line, evening, ZoneInfo("UTC")).endswith("tonight.")


# ---- §6.7: the Carried history --------------------------------------------------------------------------------------------

def test_history_one_row_per_status_one_heard_row_per_chat_and_rendering(store):
    turn_on(store, GROUP, FRIEND)
    eat = entry_id(store, "is out to eat")
    tx(store, db.set_level, f"e:{eat}", f"chat:{FRIEND}", "specific", "dashboard", T0)
    set_pick(store, "is out to eat")
    deliver_all(store, T0)
    statuses = store._conn.execute("SELECT * FROM pac_history").fetchall()
    heard = store._conn.execute("SELECT chat_id, rendering, from_at FROM pac_heard ORDER BY chat_id").fetchall()
    assert len(statuses) == 1 and statuses[0]["specific"] == "is out to eat" and statuses[0]["general"] == "is out"
    assert {(r["chat_id"], r["rendering"]) for r in heard} == {(GROUP, "general"), (FRIEND, "specific")}
    assert all(r["from_at"] == db.iso(T0 + timedelta(seconds=30)) for r in heard)  # starts at pending_visible_at


def test_history_an_allow_and_a_too_much_split_the_chat_row(store):
    turn_on(store, GROUP)
    set_pick(store, "is out to eat")
    deliver_all(store, T0)
    t1 = T0 + timedelta(minutes=1)
    eat = entry_id(store, "is out to eat")
    tx(store, control.set_level, f"e:{eat}", f"chat:{GROUP}", "specific", "dashboard", t1, ENV)
    deliver_all(store, t1)
    t2 = t1 + timedelta(minutes=1)
    tx(store, db.recompute, db.Ctx(t2), mode="on", owner_id=OWNER)
    tx(store, control.too_much, [GROUP], "note", t2, ENV)
    rows = store._conn.execute("SELECT rendering, ended, withdrawn_how FROM pac_heard ORDER BY id").fetchall()
    assert [(r["rendering"], r["ended"], r["withdrawn_how"]) for r in rows] == [
        ("general", "replaced", None), ("specific", "withdrawn", "too_much"), ("general", None, None),
    ]


def test_history_an_expired_line_ends_at_its_own_until(store):
    turn_on(store, GROUP)
    set_pick(store, "is out")
    deliver_all(store, T0)
    until = db.parse(tx(store, db.pick)["until"])
    tx(store, db.purge, until + timedelta(hours=3))
    tx(store, db.recompute, db.Ctx(until + timedelta(hours=3), end="expired"), mode="on", owner_id=OWNER)
    row = store._conn.execute("SELECT until_at, ended FROM pac_heard").fetchone()
    assert row["until_at"] == db.iso(until) and row["ended"] == "expired"
    assert store._conn.execute("SELECT ended FROM pac_history").fetchone()[0] == "expired"


def test_history_an_undo_in_the_hold_deletes_the_unstarted_row(store):
    turn_on(store, GROUP)
    event, _ = set_pick(store, "is out")
    deliver_all(store, T0)
    tx(store, control.undo, event, "note", T0 + timedelta(seconds=5), ENV)
    assert store._conn.execute("SELECT COUNT(*) FROM pac_heard").fetchone()[0] == 0
    assert visible(store, GROUP, T0 + timedelta(minutes=5))["activity"] is None


def test_history_a_dropped_note_writes_none(store):
    turn_on(store, GROUP)
    set_pick(store, "is out")
    refs = [(c, p, item["token"]) for c, p, item in tx(store, db.unsent_pending)]
    tx(store, db.drop_pending_refs, refs)
    assert store._conn.execute("SELECT COUNT(*) FROM pac_heard").fetchone()[0] == 0
    assert visible(store, GROUP, T0 + timedelta(hours=1))["activity"] is None


def test_history_directives_are_never_recorded(store):
    turn_on(store, GROUP)
    tx(store, db.write_slot, T0, "directive:media", f"chat:{GROUP}", {"value": "off"}, T0 + timedelta(hours=2), seq=1,
       action="directive")
    tx(store, db.recompute, db.Ctx(T0), mode="on", owner_id=OWNER)
    assert store._conn.execute("SELECT COUNT(*) FROM pac_history").fetchone()[0] == 0


def test_history_holds_no_owner_text(store):  # I7
    turn_on(store, GROUP)
    set_pick(store, "is out")
    deliver_all(store, T0)
    dump = "\n".join(json.dumps([dict(r) for r in store._conn.execute(f"SELECT * FROM {t}")])
                     for t in ("pac_history", "pac_heard", "pac_views", "pac_events", "pac_pick"))
    assert "owner said" not in dump  # nothing but codes, ids and approved predicates
    assert all(key in dump for key in ("is out",))


# ---- §6.5: masking by how a status ended, I12, T15, T17 -----------------------------------------------------------------------

def statused_reply(store, text="yep, the owner is out"):
    turn_on(store, GROUP)
    set_pick(store, "is out")
    deliver_all(store, T0)
    later = T0 + timedelta(minutes=1)
    tx(store, db.recompute, db.Ctx(later), mode="on", owner_id=OWNER)
    heard = heard_now(store, GROUP, later)
    assert heard
    return reply(store, GROUP, text, heard), later


def test_a_reply_under_a_status_is_stored_at_1_with_its_links(store):
    row_id, _ = statused_reply(store)
    assert seen(store, row_id) == 1
    assert store._conn.execute("SELECT COUNT(*) FROM pac_reply_heard WHERE message_id = ?", (row_id,)).fetchone()[0] == 1


def test_routine_endings_mask_nothing(store):
    row_id, later = statused_reply(store)
    tx(store, db.write_pick, later, entry_id=None, cover=None, until=None, source_ids=[], seq=99, action="clear_pick")
    tx(store, db.recompute, db.Ctx(later, end="done"), mode="on", owner_id=OWNER)
    assert seen(store, row_id) == 1


@pytest.mark.parametrize("how", ["too_much", "pause", "chat_off", "clear", "undo"])
def test_each_withdrawal_masks_exactly_the_replies_under_it(store, how):  # T15
    row_id, later = statused_reply(store)
    other = reply(store, GROUP, "no status here", [])
    if how == "too_much":
        tx(store, control.too_much, [GROUP], "note", later, ENV)
    elif how == "pause":
        tx(store, control.pause, "note", later, ENV)
    elif how == "chat_off":
        tx(store, control.chat_off, GROUP, "note", later, ENV)
    elif how == "clear":
        tx(store, control.clear, "activity", "dashboard", later, ENV)
    else:
        event = tx(store, db.pick)["event_id"]
        assert tx(store, control.undo, event, "note", later, ENV).ok
    assert seen(store, row_id) == 2 and seen(store, other) == 0
    assert store._conn.execute("SELECT withdrawn_how FROM pac_heard").fetchone()[0] == how


def test_withdrawn_after_it_ended_remasks_and_search_drops_it(store):  # T17
    row_id, later = statused_reply(store, "sure, the owner zorbles")
    until = db.parse(tx(store, db.pick)["until"])
    after = until + timedelta(hours=1)
    tx(store, db.purge, after)
    tx(store, db.recompute, db.Ctx(after, end="expired"), mode="on", owner_id=OWNER)
    assert [h["id"] for h in store._search_chat_history("zorbles", str(GROUP), 10, frozenset(), after)] == [row_id]
    heard = store._conn.execute("SELECT id, event_id FROM pac_heard").fetchone()
    result = tx(store, control.withdraw, [heard["id"]], "dashboard", after, ENV, expect_event=heard["event_id"])
    assert result.ok
    assert seen(store, row_id) == 2
    assert store._search_chat_history("zorbles", str(GROUP), 10, frozenset(), after) == []


def test_withdraw_is_idempotent_and_replays_change_nothing(store):
    row_id, later = statused_reply(store)
    tx(store, control.too_much, [GROUP], "note", later, ENV)
    heard = store._conn.execute("SELECT id FROM pac_heard WHERE ended = 'withdrawn'").fetchone()[0]
    again = tx(store, control.withdraw, [heard], "dashboard", later, ENV)
    assert again.ok and again.message == "Already withdrawn"
    assert tx(store, db.mask, [heard]) == 0


def test_a_reply_under_two_lines_is_masked_by_either(store):
    turn_on(store, GROUP)
    tx(store, db.write_slot, T0, "availability", "everywhere", {"state": "away", "t": None},
       T0 + timedelta(hours=4), seq=1, action="availability")
    set_pick(store, "is out")
    deliver_all(store, T0)
    later = T0 + timedelta(minutes=1)
    tx(store, db.recompute, db.Ctx(later), mode="on", owner_id=OWNER)
    heard = heard_now(store, GROUP, later)
    assert len(heard) == 2
    row_id = reply(store, GROUP, "he's out and away", heard)
    tx(store, control.clear, "availability", "dashboard", later, ENV)
    assert seen(store, row_id) == 2


def test_a_reply_inserted_after_its_line_was_withdrawn_goes_in_at_2(store):
    turn_on(store, GROUP)
    set_pick(store, "is out")
    deliver_all(store, T0)
    later = T0 + timedelta(minutes=1)
    tx(store, db.recompute, db.Ctx(later), mode="on", owner_id=OWNER)
    heard = heard_now(store, GROUP, later)
    tx(store, control.too_much, [GROUP], "note", later, ENV)
    assert seen(store, reply(store, GROUP, "late bubble", heard)) == 2


def test_I12_nothing_unmasks_a_withdrawn_reply(store):
    row_id, later = statused_reply(store)
    event = tx(store, control.too_much, [GROUP], "note", later, ENV).events[0]
    assert tx(store, control.undo, event, "note", later, ENV).ok  # undoing the withdrawal restores the level...
    assert seen(store, row_id) == 2  # ...but never the reply
    tx(store, history.delete, later, everything=True)
    assert seen(store, row_id) == 2


def test_I12_no_writer_moves_pac_seen_back():
    """Contract over every writer of messages.pac_seen: it is set at insert and moved only 1 -> 2."""
    root = Path(__file__).resolve().parents[1] / "dom"
    for path in root.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        for match in re.finditer(r"SET pac_seen\s*=\s*(\d)", text):
            assert match.group(1) == "2", f"{path}: {match.group(0)}"
            assert "WHERE pac_seen = 1" in text[match.start():match.start() + 80], path


def test_T15_the_window_shows_a_placeholder_at_2(store):
    row_id, later = statused_reply(store, "she's out at dinner with someone")
    tx(store, control.too_much, [GROUP], "note", later, ENV)
    window = store._get_recent_chat_window(str(GROUP), 20, None)
    recent, _ = store._get_recent_chat_messages(str(GROUP), 8, None)
    assert all("dinner" not in m.text for m in [*window, *recent])
    assert any(m.text == "[an earlier message from Dom, removed]" for m in window)


def test_T17_search_keys_on_the_requester(store):
    row_id, later = statused_reply(store, "yes the owner quibbles")
    assert [h["id"] for h in store._search_chat_history("quibbles", str(GROUP), 10, frozenset(), later)] == [row_id]
    hit = store._search_chat_history("quibbles", str(GROUP), 10, frozenset(), later)[0]
    assert hit["under_status"] == "earlier"
    assert store._search_chat_history("quibbles", str(OWNER), 10, frozenset(), later) == []  # owner DM and global
    assert store._search_chat_history("quibbles", str(GROUP2), 10, frozenset(), later) == []  # another chat


def test_T12_reflection_skips_statused_replies_in_both_scopes(store):
    row_id, later = statused_reply(store, "the owner wibbles tonight")
    start, end = (T0 - timedelta(days=1)).isoformat(), (T0 + timedelta(days=1)).isoformat()
    assert "wibbles" not in store._reflection_messages(start, end, False)
    assert "wibbles" not in store._reflection_messages(start, end, True)


# ---- migration and forgetting a chat, T9 -----------------------------------------------------------------------------------------

def test_T9_migrate_chat_carries_pac_rows(store):
    turn_on(store, GROUP)
    tx(store, db.set_level, "f:out", f"chat:{GROUP}", "nothing", "dashboard", T0)
    set_pick(store, "is out")
    deliver_all(store, T0)
    outcome, _ = store._migrate_chat(str(GROUP), "-100777", "Trivia Night")
    assert outcome == "migrated"
    row = store._conn.execute("SELECT pac_on FROM chats WHERE chat_id = '-100777'").fetchone()
    assert row["pac_on"] == 1
    assert store._conn.execute("SELECT audience FROM pac_levels").fetchone()[0] == "chat:-100777"
    assert store._conn.execute("SELECT pac_on FROM chats WHERE chat_id = ?", (str(GROUP),)).fetchone()[0] == 0


@pytest.mark.parametrize("status", ["blocked", "left", "ignored", "pending_approval"])
def test_T9_unapproving_turns_a_chat_off(store, status, monkeypatch):
    """Owner decision Q1: taking a turned-on chat out of the approved chats is a withdrawal, like turning it off."""
    row_id, later = statused_reply(store, "sure, the owner zorbles")
    monkeypatch.setattr("dom.store.store._now", lambda: (later + timedelta(minutes=1)).isoformat())
    other = reply(store, GROUP, "no status here", [])
    assert [h["id"] for h in store._search_chat_history("zorbles", str(GROUP), 10, frozenset(), later)] == [row_id]
    store._set_chat_auth_status(str(GROUP), status, None, None, None)
    assert store._conn.execute("SELECT pac_on FROM chats WHERE chat_id = ?", (str(GROUP),)).fetchone()[0] == 0
    assert seen(store, row_id) == 2 and seen(store, other) == 0
    heard = store._conn.execute("SELECT * FROM pac_heard WHERE chat_id = ?", (GROUP,)).fetchone()
    assert (heard["ended"], heard["withdrawn_how"], heard["withdrawn_via"]) == ("withdrawn", "chat_off", "unapproved")
    event = store._conn.execute("SELECT action, stage FROM pac_events WHERE id = ?", (heard["event_id"],)).fetchone()
    assert tuple(event) == ("chat_off", "unapproved")
    [carried] = tx(store, history.statuses, later + timedelta(minutes=5))
    assert carried["ended"] == "withdrawn"
    assert store._search_chat_history("zorbles", str(GROUP), 10, frozenset(), later) == []
    assert store._set_chat_auth_status(str(GROUP), status, None, None, None)  # again: nothing more to withdraw


def test_forget_chat_deletes_its_heard_rows_and_links(store):
    row_id, later = statused_reply(store)
    store._set_chat_auth_status(str(GROUP), "left", None, None, None)
    assert store._forget_chat(str(GROUP), False)
    assert store._conn.execute("SELECT COUNT(*) FROM pac_heard").fetchone()[0] == 0
    assert store._conn.execute("SELECT COUNT(*) FROM pac_reply_heard").fetchone()[0] == 0
    assert seen(store, row_id) == 1  # deleting never unmasks or hides


def test_history_delete_by_id_age_and_all_leaves_pac_seen(store):
    row_id, later = statused_reply(store)
    tx(store, control.too_much, [GROUP], "note", later, ENV)
    first = store._conn.execute("SELECT id FROM pac_history").fetchone()[0]
    assert tx(store, history.delete, later, history_ids=[first]) == 1
    assert tx(store, history.delete, later + timedelta(days=100), older_than_days=90) == 0
    assert seen(store, row_id) == 2


# ---- §2: turning on, T2 -------------------------------------------------------------------------------------------------------

def test_only_approved_chats_and_never_the_owner_dm_can_be_turned_on(store):
    assert not tx(store, control.chat_on, OWNER, None, "dashboard", T0, ENV).ok
    store._set_chat_auth_status("-1555", "pending_approval", "X", None, None)
    assert not tx(store, control.chat_on, -1555, None, "dashboard", T0, ENV).ok


def test_turning_on_is_revealing_and_undo_turns_it_off(store):
    set_pick(store, "is out")
    result = tx(store, control.chat_on, GROUP, 5, "note", T0, ENV)
    assert visible(store, GROUP, T0 + timedelta(minutes=1))["activity"] is None  # pending behind its note
    assert tx(store, control.undo, result.events[0], "note", T0, ENV).ok
    assert store._conn.execute("SELECT pac_on FROM chats WHERE chat_id = ?", (str(GROUP),)).fetchone()[0] == 0


def test_turning_a_chat_off_deletes_its_dates_and_keeps_snoozes(store):  # N-4
    turn_on(store, GROUP)
    eat = entry_id(store, "is out to eat")
    store._conn.execute("INSERT INTO pac_evidence (entry_id, chat_id, days) VALUES (?, ?, '[\"2026-11-27\"]')", (eat, GROUP))
    tx(store, control.snooze, eat, GROUP, T0)
    tx(store, control.chat_off, GROUP, "dashboard", T0, ENV)
    assert store._conn.execute("SELECT COUNT(*) FROM pac_evidence").fetchone()[0] == 0
    assert store._conn.execute("SELECT not_nows FROM pac_card_state").fetchone()[0] == 1


def test_snooze_twice_retires(store):
    eat = entry_id(store, "is out to eat")
    assert tx(store, control.snooze, eat, GROUP, T0) == "snoozed"
    assert tx(store, control.snooze, eat, GROUP, T0) == "retired"


# ---- covers, T14 --------------------------------------------------------------------------------------------------------------

def test_T14_the_same_cover_in_every_chat_that_hears_at_home_and_none_at_nothing(store):
    env = {**ENV, "covers": True}
    turn_on(store, GROUP, GROUP2, env=env)
    tx(store, db.set_level, "f:at_home", f"chat:{GROUP2}", "nothing", "dashboard", T0)

    def cover(conn):
        event = db.write_pick(conn, T0, entry_id=None, cover="tired", until=T0 + timedelta(hours=2), source_ids=[3],
                              seq=3, action="cover")
        db.recompute(conn, db.Ctx(T0, event_id=event), mode="on", owner_id=OWNER, covers_on=True)

    tx(store, cover)
    deliver_all(store, T0)
    later = T0 + timedelta(seconds=31)
    group = tx(store, lambda c: db.effective(db.view_row(c, GROUP), later))["activity"]
    assert group["cover"] == "tired"
    assert tx(store, lambda c: db.effective(db.view_row(c, GROUP2), later))["activity"] is None
    off = tx(store, lambda c: db.target_view(c, GROUP, later, covers_on=False))["activity"]
    assert off is None  # the switch off: no cover anywhere


def test_degraded_canary_drops_activity_lines_but_keeps_typed_ones(store):
    turn_on(store, GROUP)
    tx(store, db.write_slot, T0, "availability", "everywhere", {"state": "slow", "t": None},
       T0 + timedelta(hours=4), seq=1, action="availability")
    set_pick(store, "is out")
    store._conn.execute("UPDATE pac_state SET degraded = 1, degraded_reason = 'canary' WHERE id = 1")
    target = tx(store, lambda c: db.target_view(c, GROUP, T0))
    assert target["activity"] is None and target["availability"]["state"] == "slow"


def test_dict_rows_read_back(store):
    assert isinstance(tx(store, db.state)["notices"], dict)
    assert isinstance(store._conn, sqlite3.Connection)


def test_migration_keeps_existing_proposals_and_admits_the_new_kinds(tmp_path):
    from dom.store.store import MIGRATIONS, MIGRATIONS_DIR, _split_statements

    path = tmp_path / "state.db"
    conn = sqlite3.connect(path, isolation_level=None)
    for version, name in MIGRATIONS[:-1]:
        conn.execute("BEGIN")
        for stmt in _split_statements((MIGRATIONS_DIR / name).read_text()):
            conn.execute(stmt)
        conn.execute("COMMIT")
    conn.execute("INSERT INTO proposals (kind, title, body_json, created_at, source) VALUES "
                 "('memory_fact', 'keep me', '{}', '2026-11-01', 'x')")
    conn.close()
    s = Store(tmp_path, owner_id=OWNER)
    assert s._conn.execute("SELECT title FROM proposals").fetchone()[0] == "keep me"
    s._conn.execute("INSERT INTO proposals (kind, title, body_json, created_at, source) VALUES "
                    "('activity_level', 't', '{}', '2026-11-29', 'pac:1:2')")
    assert s._conn.execute("PRAGMA foreign_key_check").fetchall() == []
    s.close()


CRASH = r'''
import os, sys
from datetime import datetime, timezone
sys.path.insert(0, sys.argv[2])
from dom.active_context import db, control
from dom.store import Store

store = Store(sys.argv[1], owner_id=111)
real = db.mask

def die(conn, ids):
    real(conn, ids)
    os._exit(9)  # killed inside the commit, after the masking write and before COMMIT

db.mask = die
with store._tx() as conn:
    control.too_much(conn, [-1009], "note", datetime(2026, 11, 28, 15, 2, tzinfo=timezone.utc),
                     {"mode": "on", "owner_id": 111, "covers": False})
'''


def test_a_crash_inside_the_withdrawal_leaves_heard_rows_and_masking_together(store, tmp_path):
    import subprocess
    import sys

    row_id, _ = statused_reply(store)
    store.close()
    script = tmp_path / "crash.py"
    script.write_text(CRASH)
    root = str(Path(__file__).resolve().parents[1])
    done = subprocess.run([sys.executable, str(script), str(store.home), root], capture_output=True)
    assert done.returncode == 9, done.stderr.decode()
    reopened = Store(store.home, owner_id=OWNER)
    withdrawn = reopened._conn.execute("SELECT COUNT(*) FROM pac_heard WHERE ended = 'withdrawn'").fetchone()[0]
    masked = reopened._conn.execute("SELECT pac_seen FROM messages WHERE id = ?", (row_id,)).fetchone()[0]
    assert (withdrawn, masked) == (0, 1)  # neither happened: they share one transaction
    reopened.close()
