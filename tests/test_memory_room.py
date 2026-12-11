"""Memory has room (v0.9.5): a place, project or goal note moves its oldest lines to its archive (its former file) to
take a new one, at the shared write path, in one crash-safe change; the archive stays searchable under the note's
rules; USER.md and NOTES.md get the memory doctor's tidy-ups instead."""

import json
import os
from datetime import date, datetime, timedelta, timezone

import pytest

from dom import home as home_module, memory_edit, notes
from dom.home import RECENT, ROOM_GROWTH, Home, make_room
from dom.memory_import import REJUDGE_KEY
from test_memory_doctor import doctor_app, doctor_rows, body
from test_memory_import import downtime, organized_notices, stage_all
from test_traits import put
from tghelpers import GROUP, OWNER

TODAY = date(2026, 12, 1)
OLD = TODAY - RECENT - timedelta(days=1)
NOTE = "memory/places/home.md"
LIMIT = home_module.limit_for(NOTE)


def line(n: int, width: int = 98, tag: str = "") -> str:
    """A note line `width` characters long (its tags apart)."""
    return f"- Line {n:02d} " + "x" * (width - 10) + tag


def dated(days: dict[str, date]):
    """A first-seen lookup: the day of each line by its words, None (new since the doctor looked) otherwise."""
    return lambda rel, raw: days.get(notes.fact_text(raw))


def no_days(rel, raw):
    return None


# ---- which lines move ---------------------------------------------------------------------------------------------


def test_old_lines_move_first_oldest_first_until_the_note_fits():
    current = "\n".join(line(n) for n in range(14))  # 14 lines of 98 plus line breaks: 1,385
    new = current + "\n- A new line about the garden"
    # Lines 5 and 9 are old, 9 the oldest; the rest are recent.
    days = {notes.fact_text(line(5)): OLD, notes.fact_text(line(9)): OLD - timedelta(days=5)}
    kept, moved = make_room(NOTE, current, new, LIMIT, TODAY, dated(days))
    assert moved == [line(9)]  # one old line is enough, and the oldest goes
    assert notes.visible_len(kept) <= LIMIT and "- A new line about the garden" in kept


def test_a_note_of_recent_lines_grows_up_to_twice_its_limit_then_the_oldest_moves():
    current = "\n".join(line(n) for n in range(28))  # 2,771 characters, every line recent
    grown = current + "\n- Another"
    kept, moved = make_room(NOTE, current, grown, LIMIT, TODAY, no_days)
    assert moved == [] and kept == grown  # past 1,400, within 2,800
    past = current + "\n" + line(99, 120)
    kept, moved = make_room(NOTE, current, past, LIMIT, TODAY, no_days)
    assert moved == [line(0)]  # by place in the note: earlier lines are older
    assert LIMIT < notes.visible_len(kept) <= LIMIT * ROOM_GROWTH


def test_a_core_memory_a_heading_and_the_new_line_never_move():
    core = "- Born here {core owner 2026-01-01}"
    current = "# Home\n" + core + "\n" + "\n".join(line(n) for n in range(13))
    new = current + "\n" + line(50, 300)
    kept, moved = make_room(NOTE, current, new, LIMIT, TODAY, lambda rel, raw: OLD)
    assert core in kept and "# Home" in kept and line(50, 300) in kept
    assert moved and all(raw.startswith("- Line") and raw != line(50, 300) for raw in moved)


def test_no_room_when_core_and_new_lines_alone_are_past_twice_the_limit():
    current = "- " + "c" * 2790 + " {core owner 2026-01-01}\n- A plain line"
    assert make_room(NOTE, current, current + "\n- One more line", LIMIT, TODAY, no_days) is None


# ---- the write path -----------------------------------------------------------------------------------------------


def private_home(tmp_path) -> Home:
    return Home(tmp_path, allow_private=True)


def test_a_full_place_note_takes_a_new_line_and_the_old_line_moves_with_its_tags(tmp_path):
    home = private_home(tmp_path)
    first = line(0, tag=f" {{chat {GROUP}}} {{entities place:home|person:7}}")
    put(home, NOTE, "\n".join([first, *(line(n) for n in range(1, 14))]))
    home.dates.replace({notes.seen_key(NOTE, notes.fact_text(first)): OLD.isoformat()})
    result = home.memory_write(NOTE, "add", "Planted a lemon tree", today=TODAY, owner_side=True)
    assert result.ok and result.moved == (first,)
    note = home.read(NOTE)
    assert first not in note and "- Planted a lemon tree" in note and notes.visible_len(note) <= LIMIT
    archive = home.read(notes.former_rel(NOTE))
    assert archive == f"{first} [former {TODAY.isoformat()}: {notes.ARCHIVED}]\n"  # tags move with the line
    assert notes.parse_former(archive.strip()) == (first, TODAY.isoformat(), notes.ARCHIVED)
    # Nothing was lost: every line is in the note or the archive, once.
    lines = [raw for raw in note.splitlines()] + [notes.parse_former(raw)[0] for raw in archive.splitlines()]
    assert len(lines) == len(set(lines)) == 15
    assert not (tmp_path / notes.pending_rel(NOTE)).exists()


def test_other_notes_still_refuse_past_their_limit(tmp_path):
    home = private_home(tmp_path)
    put(home, "private/NOTES.md", "- " + "n" * 2196)
    result = home.memory_write("private/NOTES.md", "add", "One more", today=TODAY)
    assert not result.ok and result.over_limit and not (tmp_path / "private/NOTES.former.md").exists()


def test_an_approved_edit_and_the_owners_save_make_room_the_same_way(tmp_path):
    home = private_home(tmp_path)
    current = "\n".join(line(n) for n in range(14))
    put(home, NOTE, current)
    new = current + "\n- Repainted the porch"
    memory_edit.check_size_bounds(NOTE, current, new)  # the proposal passes: saving it makes room
    with pytest.raises(ValueError, match="over limit"):
        memory_edit.check_size_bounds(NOTE, current, current + "\n- " + "z" * 2900)
    result = home.save_memory(NOTE, new, home_module.content_version(current), pin=False, today=TODAY)
    assert result.ok and notes.visible_len(home.read(NOTE)) <= LIMIT * ROOM_GROWTH


@pytest.mark.parametrize("fail_on", ["former", "note"])
def test_a_crash_midway_leaves_the_line_in_one_place_once_settled(tmp_path, monkeypatch, fail_on):
    home = private_home(tmp_path)
    first = line(0)
    put(home, NOTE, "\n".join(line(n) for n in range(14)))
    home.dates.replace({notes.seen_key(NOTE, notes.fact_text(first)): OLD.isoformat()})
    real = Home._write_regular
    target = notes.former_rel(NOTE) if fail_on == "former" else NOTE

    def crash(self, rel, content):
        if rel == target:
            raise KeyboardInterrupt("power cut")
        real(self, rel, content)

    monkeypatch.setattr(Home, "_write_regular", crash)
    with pytest.raises(KeyboardInterrupt):
        home.memory_write(NOTE, "add", "Planted a lemon tree", today=TODAY, owner_side=True)
    monkeypatch.setattr(Home, "_write_regular", real)
    assert (tmp_path / notes.pending_rel(NOTE)).exists()

    assert home.settle_changes() == 1  # at start-up
    note, archive = home.read(NOTE), home.read(notes.former_rel(NOTE))
    assert first not in note and "- Planted a lemon tree" in note
    assert archive.count(first) == 1
    assert not (tmp_path / notes.pending_rel(NOTE)).exists()


def test_a_note_edited_by_hand_after_a_crash_keeps_the_edit_and_every_line(tmp_path, monkeypatch):
    home = private_home(tmp_path)
    put(home, NOTE, "\n".join(line(n) for n in range(14)))
    home.dates.replace({notes.seen_key(NOTE, notes.fact_text(line(0))): OLD.isoformat()})
    real = Home._write_regular

    def crash(self, rel, content):
        if rel == NOTE:
            raise KeyboardInterrupt
        real(self, rel, content)

    monkeypatch.setattr(Home, "_write_regular", crash)
    with pytest.raises(KeyboardInterrupt):
        home.memory_write(NOTE, "add", "Planted a lemon tree", today=TODAY, owner_side=True)
    monkeypatch.setattr(Home, "_write_regular", real)
    put(home, NOTE, "- Typed by hand while Dom was down")
    # The next write settles first: the hand edit stands, the archive keeps the moved line and the line only the change
    # held, the note waits for the owner's look, and the write goes on.
    assert home.memory_write(NOTE, "add", "Got a cat", today=TODAY, owner_side=True).ok
    assert home.read(NOTE) == "- Typed by hand while Dom was down\n- Got a cat"
    archive = home.read(notes.former_rel(NOTE))
    assert f"{line(0)} [former {TODAY.isoformat()}: {notes.ARCHIVED}]" in archive.splitlines()
    assert f"- Planted a lemon tree [former {date.today().isoformat()}: {notes.KEPT}]" in archive.splitlines()
    assert len(home.needs_look(NOTE)) == 1 and not (tmp_path / notes.pending_rel(NOTE)).exists()


@pytest.mark.parametrize("dashboard", [True, False], ids=["full-file", "multi-line-replace"])
def test_a_save_that_replaces_a_line_and_makes_room_recovers_both_changes(tmp_path, monkeypatch, dashboard):
    home = private_home(tmp_path)
    original = "\n".join(line(n) for n in range(14))
    new = original.replace(line(5), line(50, 150))
    put(home, NOTE, original)
    home.dates.replace({notes.seen_key(NOTE, notes.fact_text(line(0))): OLD.isoformat()})
    write = Home._write_regular

    def crash(self, rel, content):
        if rel == NOTE:
            raise KeyboardInterrupt("power cut")
        write(self, rel, content)

    with monkeypatch.context() as patch:
        patch.setattr(Home, "_write_regular", crash)
        with pytest.raises(KeyboardInterrupt):
            if dashboard:
                home.save_memory(NOTE, new, home_module.content_version(original), pin=False, today=TODAY)
            else:
                old = "\n".join(original.splitlines()[:6])
                replacement = "\n".join(new.splitlines()[:6])
                home.memory_write(NOTE, "replace", replacement, old, today=TODAY, owner_side=True)
    assert home.read(NOTE) == original

    assert home.settle_changes() == 1
    assert not home.needs_look(NOTE)
    assert home.read(NOTE) == new.removeprefix(line(0) + "\n")
    assert set(home.read(notes.former_rel(NOTE)).splitlines()) == {
        notes.former_line(line(5), TODAY, "replaced"),
        notes.former_line(line(0), TODAY, notes.ARCHIVED),
    }


def test_superseded_lines_go_through_the_same_change(tmp_path):
    home = private_home(tmp_path)
    put(home, "memory/people/7.md", "- Likes tea\n- Lives by the sea")
    assert home.memory_write("memory/people/7.md", "remove", "", "- Likes tea", today=TODAY).ok
    assert home.read("memory/people/7.former.md") == f"- Likes tea [former {TODAY.isoformat()}: removed]\n"
    assert not (tmp_path / notes.pending_rel("memory/people/7.md")).exists()


# ---- search -------------------------------------------------------------------------------------------------------


async def test_archived_lines_are_found_under_the_notes_rules_and_superseded_ones_are_not(make_app):
    app = make_app()
    put(app.home, "memory/places/lake.former.md", "\n".join([
        "- Swims at the lake each June {any} [former 2026-12-01: archived]",
        "- Owner's lake cabin key code [former 2026-12-01: archived]",
        f"- Group sailing trip at the lake {{chat {GROUP}}} [former 2026-12-01: archived]",
        "- Lake house was blue [former 2026-11-02: replaced]",
    ]))
    put(app.home, "memory/places/lake.md", "- Still swims there")
    await app.knowledge.rebuild()
    owner = {hit.text for hit in await app.knowledge.search("lake", requester_chat_id=OWNER, owner=True)}
    assert owner == {"- Swims at the lake each June", "- Owner's lake cabin key code", "- Group sailing trip at the lake"}
    group = await app.knowledge.search("lake", requester_chat_id=GROUP)
    assert {hit.text for hit in group} == {"- Swims at the lake each June", "- Group sailing trip at the lake"}
    assert {hit.file for hit in group} == {"memory/places/lake.former.md"}
    other = {hit.text for hit in await app.knowledge.search("lake", requester_chat_id=-2002)}
    assert other == {"- Swims at the lake each June"}  # the untagged line is the owner's; the group's stays there
    assert "place:lake" in {ref for hit in group for ref in hit.entities}


async def test_a_move_keeps_the_index_consistent(make_app):
    app = make_app()
    home = app.home.scoped(allow_private=True)
    put(app.home, NOTE, "\n".join([line(0, tag=" {any}"), *(line(n) for n in range(1, 14))]))
    app.home.dates.replace({notes.seen_key(NOTE, notes.fact_text(line(0))): OLD.isoformat()})
    await app.knowledge.rebuild()
    assert home.memory_write(NOTE, "add", "Planted a lemon tree", today=TODAY, owner_side=True).ok
    await app.knowledge.refresh()
    hits = await app.knowledge.search("Line 00", requester_chat_id=OWNER, owner=True)
    assert [(hit.file, hit.text) for hit in hits if hit.text.startswith("- Line 00")] == [
        (notes.former_rel(NOTE), notes.fact_text(line(0)).join(["- ", ""])),
    ]


# ---- the organizer ------------------------------------------------------------------------------------------------


async def test_facts_for_a_full_entity_note_file_and_the_owner_hears_what_moved(make_app):
    app = make_app()
    await downtime(app)
    put(app.home, NOTE, "\n".join(line(n) for n in range(14)))  # 1,385 of 1,400
    app.home.dates.replace({notes.seen_key(NOTE, notes.fact_text(line(n))): OLD.isoformat() for n in range(14)})
    facts = [f"Grows {plant} in the home garden" for plant in ("basil", "mint", "chillies", "lemons", "thyme")]
    await stage_all(app, *facts)
    plan = {"entities": [{"kind": "places", "slug": "home", "lines": [
        {"text": fact, "facts": [n]} for n, fact in enumerate(facts, 1)]}]}
    app.script.contents = [json.dumps(plan)]
    await app.memory_import.tick()
    assert await app.memory_import.staged() == []
    note = app.home.read(NOTE)
    assert all(fact in note for fact in facts) and notes.visible_len(note) <= LIMIT
    archive = app.home.read(notes.former_rel(NOTE))
    assert archive.count(f": {notes.ARCHIVED}]") == 2 and line(0) in archive and line(1) in archive
    (notice,) = organized_notices(app)
    assert "Filed 5 imported facts" in notice
    assert "Made room by moving 2 older lines to the note's archive, still searchable: places/home.md (2)." in notice
    prompt = app.script.requests[0]["messages"][1]["content"]
    assert f"{NOTE} (limit 1400 chars, 15 left; never full: its oldest lines move to its archive)" in prompt


async def test_facts_held_for_a_full_entity_note_before_the_upgrade_file_at_the_next_downtime(make_app):
    app = make_app()
    await downtime(app)
    put(app.home, NOTE, "\n".join(line(n) for n in range(14)))
    await stage_all(app, "Grows basil in the home garden")
    items = await app.memory_import.staged()
    items[0].update(held=NOTE, held_version=home_module.content_version(app.home.read(NOTE)), replanned="yes",
                    reason=f"{NOTE} is full")
    await app.memory_import._save_staged(items)
    await app.store.kv_set(REJUDGE_KEY, "0.9.1")  # the queue as v0.9.4 left it
    assert await app.memory_import.ready() == []  # held: before the upgrade's fresh try nothing would release it
    app.script.contents = [json.dumps({"entities": [{"kind": "places", "slug": "home", "lines": [
        {"text": "Grows basil in the home garden", "facts": [1]}]}]})]
    await app.memory_import.tick()
    assert await app.memory_import.staged() == []
    assert "Grows basil in the home garden" in app.home.read(NOTE)


# ---- the memory doctor --------------------------------------------------------------------------------------------


async def test_the_doctor_shares_first_seen_days_with_the_write_path(make_app):
    app = doctor_app(make_app)
    put(app.home, NOTE, "- Has a lemon tree\n")
    await app.memory_doctor.run()
    assert app.home.scoped(allow_private=True).dates.first_seen(NOTE, "- Has a lemon tree") is not None
    fresh = type(app.home)(app.home.root, dates=type(app.home.dates)())
    app.home.dates = fresh.dates
    await app.memory_doctor.share_dates()  # at start-up, from the stored record
    assert app.home.dates.first_seen(NOTE, "- Has a lemon tree") is not None


async def test_entity_notes_never_warn_and_the_health_line_counts_what_moved(make_app):
    app = doctor_app(make_app)
    put(app.home, NOTE, "- " + "a" * 1390 + "\n")
    put(app.home, notes.former_rel(NOTE), "\n".join([
        "- Old one [former 2026-11-20: archived]", "- Old two [former 2026-11-30: archived]",
        "- Wrong one [former 2026-11-25: removed]",
    ]))
    await app.memory_doctor.run()
    assert not [call for call in app.bot.of("send", OWNER) if "almost full" in call[2]]
    summary = await app.memory_doctor.summary()
    assert summary["full"] == []
    assert summary["archives"] == [{"file": NOTE, "archive": notes.former_rel(NOTE), "count": 2, "last": "2026-11-30"}]


TIGHT = "private/NOTES.md"


def put_old_note(home, rel, text):
    put(home, rel, text)
    modified = datetime(OLD.year, OLD.month, OLD.day, tzinfo=timezone.utc).timestamp()
    os.utime(home.root / rel, (modified, modified))


def tight_notes() -> str:
    filler: list[str] = []
    while notes.visible_len("\n".join(filler)) < 1900:  # lines that share no word, so no two look alike
        n = len(filler)
        filler.append(f"- Filler {n}: " + " ".join(f"w{n}k{k}" for k in range(14)))
    lines = ["# Food", "- Likes oat milk in coffee", "- Takes oat milk in coffee most mornings",
             "- Allergic to peanuts and cashews", "- Really prefers a window seat on any of the long-haul flights to Europe",
             "- Pinned {core owner 2026-01-01}", *filler]
    return "\n".join(lines)


async def test_a_nearly_full_notes_md_gets_tidy_up_proposals_once_per_version(make_app):
    app = doctor_app(make_app)
    text = tight_notes()
    assert notes.visible_len(text) >= 0.95 * home_module.limit_for(TIGHT)
    put_old_note(app.home, TIGHT, text)
    listed = [raw for raw in text.splitlines() if raw.startswith("- ") and "core" not in raw]
    ids = {notes.fact_text(raw): n for n, raw in enumerate(listed, 1)}
    edits = [
        # a merge that keeps both lines' facts, each in its own order
        {"lines": [ids["Likes oat milk in coffee"], ids["Takes oat milk in coffee most mornings"]],
         "new": "Takes oat milk in coffee mornings"},
        # loses "cashews": refused
        {"lines": [ids["Allergic to peanuts and cashews"]], "new": "Allergic to peanuts"},
        # shorter, same facts
        {"lines": [ids["Really prefers a window seat on any of the long-haul flights to Europe"]],
         "new": "Prefers a window seat on long-haul flights to Europe"},
        # the core line is never offered; an id past the list is ignored
        {"lines": [len(listed) + 1], "new": "Pinned"},
    ]
    app.script.contents = [json.dumps({"edits": edits})]
    await app.memory_doctor.run()
    system = app.script.requests[0]["messages"][0]["content"]
    assert TIGHT in system and "Pinned" not in app.script.requests[0]["messages"][1]["content"]
    rows = [body(row) for row in await doctor_rows(app)]
    assert len(rows) == 2 and all(row["file"] == TIGHT for row in rows)
    merged = next(row for row in rows if "oat milk" in row["diff"])
    assert "- Likes oat milk in coffee" not in merged["new"]
    assert merged["new"].count("- Takes oat milk in coffee mornings") == 1
    assert merged["reason"].startswith("Memory doctor. Tidy-up")
    # Asked once per version of the note, and not while its fixes wait.
    await app.memory_doctor.run()
    assert len(app.script.requests) == 1

    rows = await doctor_rows(app)
    merge = next(row for row in rows if body(row)["new"] == merged["new"])
    assert await app.proposals.decide(merge["id"], True) == "Approved"
    former = app.home.scoped(True).read(notes.former_rel(TIGHT))
    assert [(line, reason) for line, _, reason in map(notes.parse_former, former.splitlines())] == [
        ("- Likes oat milk in coffee", "replaced"),
        ("- Takes oat milk in coffee most mornings", "replaced"),
    ]


async def test_an_oversized_chat_note_gets_a_safe_tidy_proposal(make_app):
    app = doctor_app(make_app)
    rel = f"memory/chats/{GROUP}.md"
    text = "- Really prefers a window seat on any of the long-haul flights to Europe\n" + "\n".join(
        f"- Filler {n}: " + " ".join(f"w{n}k{k}" for k in range(14)) for n in range(18)
    )
    put_old_note(app.home, rel, text)
    app.script.contents = [json.dumps({"edits": [{"lines": [1], "new": "Prefers a window seat on long-haul flights to Europe"}]})]
    await app.memory_doctor.run()
    rows = [row for row in await doctor_rows(app) if body(row)["file"] == rel and "Tidy-up" in body(row)["reason"]]
    assert len(rows) == 1
    assert app.home.scoped(True).read(rel) == text  # owner approval is still required
    assert await app.proposals.decide(rows[0]["id"], True) == "Approved"
    assert len(app.home.scoped(True).read(rel)) < len(text)


async def test_the_doctor_leaves_recently_written_notes_out_of_tidy_up(make_app):
    app = doctor_app(make_app)
    text = tight_notes()
    put(app.home, TIGHT, text)
    await app.memory_doctor.run()
    assert app.home.scoped(allow_private=True).read(TIGHT) == text
    assert not await doctor_rows(app)
    assert not app.script.requests


async def test_a_notes_md_under_95_percent_is_not_tidied(make_app):
    app = doctor_app(make_app)
    put(app.home, TIGHT, "- Likes oat milk\n- " + "n" * 1500)
    await app.memory_doctor.run()
    assert app.script.requests == []


# ---- review of PR #164 ----------------------------------------------------------------------------------------------


def interrupted(home, monkeypatch, *, at: str) -> None:
    """An archival write to NOTE (14 lines, line 0 old) that stops at `at`: "former" (only the record is written),
    "note" (the archive is written, the note isn't) or "unlink" (both are written, the record stays)."""
    put(home, NOTE, "\n".join(line(n) for n in range(14)))
    home.dates.replace({notes.seen_key(NOTE, notes.fact_text(line(0))): OLD.isoformat()})
    real_write, real_unlink = Home._write_regular, type(home.root).unlink

    def write(self, rel, content):
        if (at, rel) in (("note", NOTE), ("former", notes.former_rel(NOTE))):
            raise KeyboardInterrupt("power cut")
        real_write(self, rel, content)

    def unlink(self, missing_ok=False):
        if self.name.endswith(".pending.json"):
            raise KeyboardInterrupt("power cut")
        real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Home, "_write_regular", write)
    if at == "unlink":
        monkeypatch.setattr(type(home.root), "unlink", unlink)
    with pytest.raises(KeyboardInterrupt):
        home.memory_write(NOTE, "add", "Planted a lemon tree", today=TODAY, owner_side=True)
    monkeypatch.setattr(Home, "_write_regular", real_write)
    monkeypatch.setattr(type(home.root), "unlink", real_unlink)


def archived(raw: str) -> str:
    return f"{raw} [former {TODAY.isoformat()}: {notes.ARCHIVED}]"


def test_a_hand_edit_after_the_note_was_written_never_loses_the_moved_line(tmp_path, monkeypatch):
    home = private_home(tmp_path)
    interrupted(home, monkeypatch, at="unlink")
    assert home.read(NOTE).endswith("- Planted a lemon tree") and line(0) not in home.read(NOTE)
    put(home, NOTE, home.read(NOTE) + "\n- Typed by hand while Dom was down")  # the owner edits the written note
    home.settle_changes()
    assert home.read(NOTE).endswith("- Typed by hand while Dom was down")  # his edit stands
    assert archived(line(0)) in home.read(notes.former_rel(NOTE)).splitlines()  # the moved line's only copy stays
    assert home.needs_look(NOTE) and home.notes_needing_look() == [NOTE]


def test_a_hand_edit_of_the_archive_is_never_overwritten(tmp_path, monkeypatch):
    home = private_home(tmp_path)
    interrupted(home, monkeypatch, at="note")
    before = home.read(NOTE)
    assert line(0) in before  # the note still holds its old contents
    edited = home.read(notes.former_rel(NOTE)) + "- A line the owner typed into the archive\n"
    put(home, notes.former_rel(NOTE), edited)
    home.settle_changes()
    archive = home.read(notes.former_rel(NOTE))
    assert archive.startswith(edited)  # his edit is still there, whole
    assert home.read(NOTE) == before  # the note is left as it is: line 0 is in both, a duplicate, never lost
    # The line only the change held is kept too.
    assert f"- Planted a lemon tree [former {date.today().isoformat()}: {notes.KEPT}]" in archive.splitlines()
    assert home.needs_look(NOTE)


async def test_a_damaged_record_is_kept_and_blocks_archiving_until_the_owner_saves_the_note(make_app, monkeypatch):
    app = make_app()
    home = app.home.scoped(allow_private=True)
    interrupted(home, monkeypatch, at="note")
    pending = app.home.root / notes.pending_rel(NOTE)
    pending.write_text('{"note": "memory/places/home.md", "bef')
    note, archive = home.read(NOTE), home.read(notes.former_rel(NOTE))

    home.settle_changes()
    assert home.read(NOTE) == note and home.read(notes.former_rel(NOTE)) == archive  # neither file touched
    (kept,) = home.needs_look(NOTE)
    assert kept.read_text() == '{"note": "memory/places/home.md", "bef' and not pending.exists()
    # The next archival write waits: no more lines move, and the damaged record is never replaced.
    blocked = home.memory_write(NOTE, "add", line(60), today=TODAY, owner_side=True)
    assert not blocked.ok and blocked.over_limit and "needs a look" in blocked.error
    assert home.read(NOTE) == note and home.read(notes.former_rel(NOTE)) == archive
    assert kept.read_text() == '{"note": "memory/places/home.md", "bef'
    assert (await app.memory_doctor.summary())["needs_look"] == [NOTE]

    # The owner's dashboard save of the note settles it: the record is kept, the note stops waiting.
    saved = home.save_memory(NOTE, note + "\n" + line(60), home_module.content_version(note), today=TODAY,
                             reconcile=True)
    assert saved.ok and saved.moved and home.needs_look(NOTE) == ()
    assert [path.name for path in kept.parent.glob(f"home{notes.SETTLED}*.json")] == [
        kept.name.replace(notes.UNSETTLED, notes.SETTLED)]
    assert (await app.memory_doctor.summary())["needs_look"] == []


def test_acknowledging_an_unchanged_note_keeps_its_text_and_archive(tmp_path):
    home = private_home(tmp_path)
    original = "\n".join(line(n) for n in range(16))
    put(home, NOTE, original)
    home.dates.replace({notes.seen_key(NOTE, notes.fact_text(line(0))): OLD.isoformat()})
    record = tmp_path / notes.unsettled_rel(NOTE, "20261201T000000000000Z")
    record.write_text("{}")
    archive = notes.former_rel(NOTE)
    put(home, archive, notes.former_line(line(99), OLD, notes.ARCHIVED) + "\n")
    former = home.read(archive)

    saved = home.save_memory(NOTE, original, home_module.content_version(original), today=TODAY, reconcile=True)

    assert saved.ok and not saved.moved and not home.needs_look(NOTE)
    assert home.read(NOTE) == original and home.read(archive) == former
    assert record.with_name(record.name.replace(notes.UNSETTLED, notes.SETTLED)).read_text() == "{}"


def test_only_the_owners_own_writes_move_lines_to_an_archive(tmp_path):
    home = private_home(tmp_path)
    full = "\n".join(line(n) for n in range(14))
    put(home, NOTE, full)
    home.dates.replace({notes.seen_key(NOTE, notes.fact_text(line(n))): OLD.isoformat() for n in range(14)})
    group = home.memory_write(NOTE, "add", "Has a new shed", source=str(GROUP), today=TODAY)
    assert not group.ok and group.over_limit and home.read(NOTE) == full
    assert not (tmp_path / notes.former_rel(NOTE)).exists()
    owner = home.memory_write(NOTE, "add", "Has a new shed", today=TODAY, owner_side=True)
    assert owner.ok and owner.moved


async def test_a_group_memory_pass_never_moves_the_owners_lines(make_app, tmp_path):
    from test_memory_pass import add, approve, ops, put as say

    full = "\n".join(line(n) for n in range(14))
    app = make_app(contents=(ops(add("places/home.md", "Has a new shed")), ops()))
    put(app.home, NOTE, full)
    app.home.dates.replace({notes.seen_key(NOTE, notes.fact_text(line(n))): OLD.isoformat() for n in range(14)})
    await approve(app, GROUP)
    await say(app, GROUP, 1, "we built a shed")
    from dom.memory_pass import MemoryPass

    await MemoryPass(app).run(GROUP)
    assert app.home.read(NOTE) == full and not (tmp_path / notes.former_rel(NOTE)).exists()
    assert "over limit" in app.script.requests[1]["messages"][-1]["content"]  # refused for size, as before


async def test_an_archived_line_expires_like_any_other(make_app):
    app = make_app()
    put(app.home, "memory/places/lake.md", "- Still swims there")
    put(app.home, "memory/places/lake.former.md", "\n".join([
        "- Lake regatta tickets on sale (until 2026-11-20) [former 2026-11-01: archived]",
        "- Lake swim club meets Sundays [former 2026-11-01: archived]",
    ]) + "\n")
    await app.knowledge.rebuild()
    assert app.home.scoped(allow_private=True).sweep_expired(TODAY) == 1
    archive = app.home.read("memory/places/lake.former.md").splitlines()
    assert archive == [
        f"- Lake regatta tickets on sale (until 2026-11-20) [former {TODAY.isoformat()}: expired]",
        "- Lake swim club meets Sundays [former 2026-11-01: archived]",
    ]
    await app.knowledge.refresh()
    found = {hit.text for hit in await app.knowledge.search("lake", requester_chat_id=OWNER, owner=True)}
    assert found == {"- Lake swim club meets Sundays"}  # the expired line is gone


ALLERGY = "Allergic to peanuts, cashews, almonds, walnuts, pecans, hazelnuts and pistachios"


async def test_a_tidy_up_that_drops_one_detail_is_never_filed(make_app):
    app = doctor_app(make_app)
    text = tight_notes().replace("- Allergic to peanuts and cashews", f"- {ALLERGY}")
    put_old_note(app.home, TIGHT, text)
    listed = [raw for raw in text.splitlines() if raw.startswith("- ") and "core" not in raw]
    number = next(n for n, raw in enumerate(listed, 1) if ALLERGY in raw)
    dropped = "Allergic to peanuts, cashews, almonds, walnuts, hazelnuts, pistachios"  # no pecans
    app.script.contents = [json.dumps({"edits": [{"lines": [number], "new": dropped}]})]
    await app.memory_doctor.run()
    assert await doctor_rows(app) == []


def tight_user() -> str:
    filler: list[str] = []
    while notes.visible_len("\n".join(filler)) < 1320:
        n = len(filler)
        filler.append(f"- Filler {n}: " + " ".join(f"u{n}k{k}" for k in range(14)))
    return "\n".join(["- Really prefers a window seat on any of the long-haul flights to Europe", *filler])


WINDOW = {"lines": [1], "new": "Prefers a window seat on long-haul flights to Europe"}


async def test_a_spend_hold_after_one_tidy_up_keeps_its_paid_fixes(make_app, monkeypatch):
    from dom.usage import ModelCallSkipped

    app = doctor_app(make_app)
    put_old_note(app.home, "private/USER.md", tight_user())
    put_old_note(app.home, TIGHT, tight_notes())
    asked: list[str] = []

    async def ask(system, user):
        asked.append(system)
        if len(asked) > 1:
            raise ModelCallSkipped  # the spend cap is reached after USER.md's answer
        return {"edits": [WINDOW]}

    monkeypatch.setattr(app.memory_import, "ask", ask)
    await app.memory_doctor.run()
    rows = [body(row) for row in await doctor_rows(app)]
    tidy = [row["file"] for row in rows if "Tidy-up" in row["reason"]]
    assert tidy == ["private/USER.md"]  # the paid fix is filed, not thrown away
    assert "private/USER.md" in asked[0] and "private/NOTES.md" in asked[1]


async def test_a_tidy_up_the_days_room_leaves_unfiled_is_filed_later_without_asking_again(make_app, monkeypatch):
    from dom import memory_doctor

    app = doctor_app(make_app)
    put_old_note(app.home, "private/USER.md", tight_user())
    asked: list[str] = []

    async def ask(system, user):
        asked.append(system)
        return {"edits": [WINDOW]}

    monkeypatch.setattr(app.memory_import, "ask", ask)
    monkeypatch.setattr(memory_doctor, "MAX_FILED_PER_DAY", 0)
    await app.memory_doctor.run()
    await app.memory_doctor.run()
    assert len(asked) == 1 and await doctor_rows(app) == []
    monkeypatch.setattr(memory_doctor, "MAX_FILED_PER_DAY", 12)
    await app.memory_doctor.run()
    assert len(asked) == 1  # the same version's answer, never paid for again
    assert [body(row)["file"] for row in await doctor_rows(app)] == ["private/USER.md"]


# ---- review of PR #164, second round ---------------------------------------------------------------------------------

ARCHIVE = notes.former_rel(NOTE)
EARLIER = f"- Swept the chimney [former 2026-10-01: {notes.ARCHIVED}]\n"  # in the archive before the change
FIELDS = ("note", "archive", "before", "text", "former_before", "former")


def _without(name):
    return lambda record: {key: value for key, value in record.items() if key != name}


def _with(name, value):
    return lambda record: {**record, name: value}


def _record_cases():
    cases = {f"{name} missing": _without(name) for name in FIELDS}
    for name in FIELDS:
        for label, bad in (("empty", ""), ("a number", 7), ("null", None), ("a list", [""])):
            cases[f"{name} {label}"] = _with(name, bad)
    cases.update({
        "another note": _with("note", "memory/places/office.md"),
        "another archive": _with("archive", "memory/places/office.former.md"),
        "the note as its archive": _with("archive", NOTE),
        "a path outside the home": _with("archive", "../home.former.md"),
        "not an object": lambda record: [record],
        "a bare string": lambda record: "memory/places/home.md",
        "an extra field": lambda record: {**record, "also": "memory/places/office.md"},
        "archives a line the note never held": lambda record: {
            **record, "former": record["former"] + f"- Invented [former {TODAY.isoformat()}: {notes.ARCHIVED}]\n"},
        "archives a plain line": lambda record: {**record, "former": record["former"] + "- Not a former line\n"},
        "drops a line it doesn't archive": lambda record: {
            **record, "text": record["text"].replace(line(5) + "\n", "")},
        "cuts the archive it found": lambda record: {
            **record, "former_before": record["former_before"], "former": record["former"].replace(EARLIER, "")},
        "a note it never held": lambda record: {**record, "before": record["before"].replace(line(0), line(40))},
    })
    return cases


RECORD_CASES = _record_cases()


@pytest.mark.parametrize("at", ["former", "note"])
@pytest.mark.parametrize("case", sorted(RECORD_CASES))
def test_a_record_that_does_not_hold_together_is_set_aside_and_never_written_from(tmp_path, monkeypatch, at, case):
    """Second review of PR #164: valid JSON that isn't a change of this note (an empty `former` erased the archive and
    the moved line). Every field is checked against the files before recovery writes anything."""
    home = private_home(tmp_path)
    put(home, ARCHIVE, EARLIER)
    interrupted(home, monkeypatch, at=at)
    pending = tmp_path / notes.pending_rel(NOTE)
    damaged = json.dumps(RECORD_CASES[case](json.loads(pending.read_text())))
    pending.write_text(damaged)
    note, archive = home.read(NOTE), home.read(ARCHIVE)

    assert home.settle_changes() == 1
    assert home.read(NOTE) == note and home.read(ARCHIVE) == archive  # neither file touched
    (kept,) = home.needs_look(NOTE)
    assert kept.read_text() == damaged and not pending.exists()  # kept as it was, and the note is flagged
    blocked = home.memory_write(NOTE, "add", line(60), today=TODAY, owner_side=True)
    assert not blocked.ok and "needs a look" in blocked.error  # no more lines move until the owner looks


@pytest.mark.parametrize("at", ["former", "note", "unlink"])
def test_a_record_that_holds_together_still_finishes_the_change(tmp_path, monkeypatch, at):
    home = private_home(tmp_path)
    put(home, ARCHIVE, EARLIER)
    interrupted(home, monkeypatch, at=at)
    assert home.settle_changes() == 1 and home.needs_look(NOTE) == ()
    assert line(0) not in home.read(NOTE) and home.read(NOTE).endswith("- Planted a lemon tree")
    assert home.read(ARCHIVE) == EARLIER + archived(line(0)) + "\n"


@pytest.mark.parametrize("at", ["former", "note"])
def test_a_stale_record_that_holds_together_keeps_every_line_and_cuts_nothing(tmp_path, monkeypatch, at):
    """A record of a change made before the archive's last line: whole in itself, but not of these files any more."""
    home = private_home(tmp_path)
    put(home, ARCHIVE, EARLIER)
    interrupted(home, monkeypatch, at=at)
    pending = tmp_path / notes.pending_rel(NOTE)
    record = json.loads(pending.read_text())
    pending.write_text(json.dumps({**record, "former_before": "", "former": record["former"].replace(EARLIER, "")}))
    note, archive = home.read(NOTE), home.read(ARCHIVE)

    home.settle_changes()
    assert home.read(NOTE) == note and home.read(ARCHIVE).startswith(archive)  # nothing overwritten or cut
    every = set(home.read(NOTE).splitlines()) | {notes.parse_former(raw)[0] for raw in home.read(ARCHIVE).splitlines()}
    assert {line(0), "- Planted a lemon tree", "- Swept the chimney"} <= every
    assert len(home.needs_look(NOTE)) == 1 and not pending.exists()


async def test_a_groups_size_limit_follow_up_never_removes_or_rewrites_the_owners_shared_lines(make_app, tmp_path):
    """Second review of PR #164: a group's consolidation follow-up removed an owner-written `{any}` line from a full
    entity note. A chat's pass rewrites or removes only lines tagged to that chat."""
    from test_memory_pass import add, approve, ops, put as say

    shared = [line(n, tag=" {any}") for n in range(14)]  # the owner's lines, shared with every chat
    full = "\n".join(shared)
    remove = {"file": "places/home.md", "op": "remove", "old": shared[3]}
    merge = {"file": "places/home.md", "op": "replace", "old": shared[4], "text": "Line 04 and the new shed"}
    app = make_app(contents=(ops(add("places/home.md", "Has a new shed")), ops(remove, merge, add("places/home.md", "Has a new shed"))))
    put(app.home, NOTE, full)
    await approve(app, GROUP)
    await say(app, GROUP, 1, "we built a shed")
    from dom.memory_pass import MemoryPass

    await MemoryPass(app).run(GROUP)
    assert len(app.script.requests) == 2  # the follow-up was asked
    assert app.home.read(NOTE) == full and not (tmp_path / notes.former_rel(NOTE)).exists()


OWES = "ben owes anna 40 for the concert tickets"


@pytest.mark.parametrize(("new", "filed"), [
    ("anna owes ben 40 for concert tickets", False),  # the roles swap: every word kept, never filed
    ("ben owes anna 40 for concert tickets", True),  # only a function word dropped
])
async def test_a_tidy_up_that_swaps_lower_case_roles_is_never_filed(make_app, monkeypatch, new, filed):
    """Second review of PR #164: both names lower case, so the capitalised-name order check never saw the swap."""
    from dom import memory_doctor

    monkeypatch.setattr(memory_doctor, "TIDY_MIN_SHARE", 0)  # this is about the word check, not the saving
    app = doctor_app(make_app)
    text = tight_notes().replace("- Allergic to peanuts and cashews", f"- {OWES}")
    put_old_note(app.home, TIGHT, text)
    listed = [raw for raw in text.splitlines() if raw.startswith("- ") and "core" not in raw]
    number = next(n for n, raw in enumerate(listed, 1) if OWES in raw)
    app.script.contents = [json.dumps({"edits": [{"lines": [number], "new": new}]})]
    await app.memory_doctor.run()
    rows = [body(row) for row in await doctor_rows(app)]
    assert [f"- {new}" in row["new"].splitlines() for row in rows if "Tidy-up" in row["reason"]] == ([True] if filed else [])


@pytest.mark.parametrize(("first", "second", "swapped", "kept"), [
    ("There is $500 owed to Ben", "There is $50 owed to Jay",
     "$500 owed to Jay and $50 owed to Ben", "$500 owed to Ben and $50 owed to Jay"),
    ("The appointment for Ben is on July 5", "The appointment for Jay is on July 9",
     "Appointment for Ben on July 9 and appointment for Jay on July 5",
     "Appointment for Ben on July 5 and appointment for Jay on July 9"),
    ("Ben currently has $500 available", "Ben really wants $50 for tickets",
     "Ben wants $500 for tickets and Ben has $50 available",
     "Ben has $500 available and Ben wants $50 for tickets"),
])
def test_a_tidy_up_keeps_each_amount_and_date_with_its_original_line(first, second, swapped, kept):
    from dom.memory_doctor import parse_lines, tidy_fixes

    lines = parse_lines(TIGHT, f"- {first}\n- {second}")
    assert tidy_fixes(lines, [{"lines": [1, 2], "new": swapped}]) == []
    assert tidy_fixes(lines, [{"lines": [1, 2], "new": kept}])
