"""Memory has room (v0.9.5): a place, project or goal note moves its oldest lines to its archive (its former file) to
take a new one, at the shared write path, in one crash-safe change; the archive stays searchable under the note's
rules; USER.md and NOTES.md get the memory doctor's tidy-ups instead."""

import json
from datetime import date, timedelta

import pytest

from dom import home as home_module, memory_edit, notes
from dom.home import RECENT, ROOM_GROWTH, Home, make_room
from dom.memory_import import REJUDGE_KEY
from test_memory_doctor import NOW, doctor_app, doctor_rows, body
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
    result = home.memory_write(NOTE, "add", "Planted a lemon tree", today=TODAY)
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
        home.memory_write(NOTE, "add", "Planted a lemon tree", today=TODAY)
    monkeypatch.setattr(Home, "_write_regular", real)
    assert (tmp_path / notes.pending_rel(NOTE)).exists()

    assert home.settle_changes() == 1  # at start-up
    note, archive = home.read(NOTE), home.read(notes.former_rel(NOTE))
    assert first not in note and "- Planted a lemon tree" in note
    assert archive.count(first) == 1
    assert not (tmp_path / notes.pending_rel(NOTE)).exists()


def test_a_note_edited_by_hand_after_a_crash_keeps_the_edit_and_the_change_is_undone(tmp_path, monkeypatch):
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
        home.memory_write(NOTE, "add", "Planted a lemon tree", today=TODAY)
    monkeypatch.setattr(Home, "_write_regular", real)
    put(home, NOTE, "- Typed by hand while Dom was down")
    # The next write settles first: the hand edit stands, the archive is as it was, then the write goes on.
    assert home.memory_write(NOTE, "add", "Got a cat", today=TODAY).ok
    assert home.read(NOTE) == "- Typed by hand while Dom was down\n- Got a cat"
    assert home.read(notes.former_rel(NOTE)) == ""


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
    assert home.memory_write(NOTE, "add", "Planted a lemon tree", today=TODAY).ok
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


def tight_notes() -> str:
    filler: list[str] = []
    while notes.visible_len("\n".join(filler)) < 1900:  # lines that share no word, so no two look alike
        n = len(filler)
        filler.append(f"- Filler {n}: " + " ".join(f"w{n}k{k}" for k in range(14)))
    lines = ["# Food", "- Likes oat milk in coffee", "- Takes coffee with oat milk most mornings",
             "- Allergic to peanuts and cashews", "- Really prefers a window seat on any of the long-haul flights to Europe",
             "- Pinned {core owner 2026-01-01}", *filler]
    return "\n".join(lines)


async def test_a_nearly_full_notes_md_gets_tidy_up_proposals_once_per_version(make_app):
    app = doctor_app(make_app)
    text = tight_notes()
    assert notes.visible_len(text) >= 0.95 * home_module.limit_for(TIGHT)
    put(app.home, TIGHT, text)
    listed = [raw for raw in text.splitlines() if raw.startswith("- ") and "core" not in raw]
    ids = {notes.fact_text(raw): n for n, raw in enumerate(listed, 1)}
    edits = [
        # a merge that keeps both lines' facts
        {"lines": [ids["Likes oat milk in coffee"], ids["Takes coffee with oat milk most mornings"]],
         "new": "Takes coffee with oat milk most mornings"},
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
    assert merged["new"].count("- Takes coffee with oat milk most mornings") == 1
    assert merged["reason"].startswith("Memory doctor. Tidy-up")
    # Asked once per version of the note, and not while its fixes wait.
    await app.memory_doctor.run()
    assert len(app.script.requests) == 1


async def test_a_notes_md_under_95_percent_is_not_tidied(make_app):
    app = doctor_app(make_app)
    put(app.home, TIGHT, "- Likes oat milk\n- " + "n" * 1500)
    await app.memory_doctor.run()
    assert app.script.requests == []
