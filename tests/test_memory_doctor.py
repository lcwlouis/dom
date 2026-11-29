"""The memory doctor (dom/memory_doctor.py): fixes filed as memory-edit proposals, never written; contradictions asked
of the owner in the DM; incremental, capped and outage-safe Jev use; and the audit's false positives kept quiet."""

import json
import re
from datetime import datetime, timedelta, timezone

import pytest

from dom import memory_doctor
from dom.jev import JevUnavailable
from dom.memory_doctor import SOURCE, STATE_KEY, MemoryDoctor, parse_lines
from dom.memory_edit import resolve_note_path
from dom.models import StoredMessage
from dom.telegram.handlers import handle_callback
from dom.usage import ModelCallSkipped
from test_owner_controls import callback
from test_traits import put
from tghelpers import OWNER, tg

NOW = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)
_ITEM = re.compile(r'<(line|pair) id="(q\d+)">(.*?)</\1>', re.DOTALL)
_TEXT = re.compile(r"<(?:text|first[^>]*|second[^>]*)>(.*?)</(?:text|first|second)>")


class DoctorJev:
    """Answers by the text it is shown: `lines` maps a line's text, `pairs` a frozenset of two texts, to a choice
    (confident); anything else gets the safe answer. `forbid` lines must never be asked about."""

    def __init__(self, lines=None, pairs=None, expired=(), forbid=(), error=None):
        self.lines, self.pairs, self.expired = dict(lines or {}), dict(pairs or {}), set(expired)
        self.forbid, self.error = set(forbid), error
        self.calls: list[list[str]] = []

    async def decide(self, state, questions):
        items = {key: _TEXT.findall(body) for _, key, body in _ITEM.findall(state)}
        assert set(items) == set(questions)
        self.calls.append([text for texts in items.values() for text in texts])
        for texts in items.values():
            assert not set(texts) & self.forbid, f"asked about {texts}"
        if self.error:
            raise self.error
        answers = {}
        for key, texts in items.items():
            criteria = questions[key]["criteria"]
            if "contradict" in criteria:
                choice = self.pairs.get(frozenset(texts), "different")
                if choice.startswith("holds:"):  # the line that holds everything the other says, wherever it stands
                    choice = "first_covers" if texts[0] == choice.removeprefix("holds:") else "second_covers"
            elif "expired" in criteria:
                choice = "expired" if texts[0] in self.expired else "holds"
            else:
                choice = self.lines.get(texts[0], "keep")
            answers[key] = {"type": "choice", "choice": choice, "confidence": 0.95}
        return answers


def doctor_app(make_app, jev=None, *, self_edit=True):
    app = make_app()
    app.config = app.config.model_copy(update={"memory_self_edit": self_edit})
    app.dispatch.now.at = NOW
    app.dispatch.jev = jev
    return app


def private(app):
    return app.home.scoped(allow_private=True)


async def doctor_rows(app):
    return [row for row in await app.proposals.pending() if row["source"] == SOURCE]


def body(row):
    return json.loads(row["body_json"])


async def downtime(app):
    await app.store.set_presence(
        OWNER, is_sleeping=False, sleep_until=None, is_offline=True,
        offline_until=(NOW + timedelta(hours=1)).isoformat(), online_until=None,
    )


async def online_and_quiet(app, quiet=timedelta(hours=1)):
    """Dom online in the owner's DM, its last message long enough ago."""
    until = (NOW + timedelta(hours=1)).isoformat()
    await app.store.set_presence(OWNER, is_sleeping=False, sleep_until=until, is_offline=False, offline_until=None,
                                 online_until=until)
    await app.store.record_new_message(StoredMessage(
        chat_id=str(OWNER), msg_id=1, role="assistant", is_bot=True, visibility_scope=app.store.visibility_for(OWNER),
        text="Talk later!", created_at=(NOW - quiet).isoformat(),
    ))


# ---- proposals only ----------------------------------------------------------------------------------------------


async def test_a_double_bullet_is_filed_as_a_memory_edit_and_the_note_is_untouched(make_app):
    app = doctor_app(make_app)
    note = "- Likes tea\n- - Walks the dog\n"
    put(app.home, "private/USER.md", note)
    counts = await app.memory_doctor.run()
    (row,) = await doctor_rows(app)
    assert row["kind"] == "memory_edit" and body(row)["file"] == "private/USER.md"
    assert body(row)["new"] == "- Likes tea\n- Walks the dog\n"
    assert body(row)["reason"].startswith("Memory doctor. Double bullet")
    assert private(app).read("private/USER.md") == note  # proposals only
    assert counts["filed"] == 1
    # One summary notice for the run, pointing at the Memory page; the proposal itself sends no card.
    (notice,) = [call for call in app.bot.of("send", OWNER) if "Memory check" in call[2]]
    assert "1 fix wait for you" in notice[2] and "USER.md: 1" in notice[2]


async def test_a_fix_is_filed_once_and_a_rejected_one_never_again(make_app):
    app = doctor_app(make_app)
    put(app.home, "private/NOTES.md", "- - Walks the dog\n")
    await app.memory_doctor.run()
    (row,) = await doctor_rows(app)
    await app.memory_doctor.run()
    assert len(await doctor_rows(app)) == 1
    await app.proposals.decide(row["id"], False)
    await app.store.kv_set(STATE_KEY, "{}")  # forget what was checked: the note is looked at afresh
    await app.memory_doctor.run()
    assert await doctor_rows(app) == []


async def test_an_approved_fix_edits_the_note_through_the_proposal(make_app):
    app = doctor_app(make_app)
    put(app.home, "memory/projects/garden.md", "- Grows basil\n- - Waters the herbs\n")
    await app.memory_doctor.run()
    (row,) = await doctor_rows(app)
    assert await app.proposals.decide(row["id"], True) == "Approved"
    assert app.home.read("memory/projects/garden.md") == "- Grows basil\n- Waters the herbs\n"


async def test_the_doctor_is_off_without_memory_self_edit(make_app):
    app = doctor_app(make_app, self_edit=False)
    await downtime(app)
    put(app.home, "private/USER.md", "- - Walks the dog\n")
    await app.memory_doctor.tick()
    assert await doctor_rows(app) == [] and await app.store.kv_get(STATE_KEY) is None
    assert app.memory_doctor.run_now() is False


async def test_it_runs_only_in_downtime_and_after_the_organizer(make_app):
    app = doctor_app(make_app)
    put(app.home, "private/USER.md", "- - Walks the dog\n")
    await online_and_quiet(app)
    await app.memory_doctor.tick()  # Dom is online: not his downtime
    assert await doctor_rows(app) == []
    await downtime(app)
    assert await app.memory_import.stage("Likes tea", "import:claude")
    await app.memory_doctor.tick()  # the organizer has a fact to try first
    assert await doctor_rows(app) == []
    await app.store.kv_set("import:staged", "[]")
    await app.memory_doctor.tick()
    assert len(await doctor_rows(app)) == 1
    await app.memory_doctor.tick()  # not again before RUN_EVERY
    assert json.loads(await app.store.kv_get(STATE_KEY))["last_run"] == NOW.isoformat()


async def test_journals_former_files_and_world_are_never_read(make_app):
    app = doctor_app(make_app)
    for rel in ("private/JOURNAL.md", "memory/JOURNAL.md", "private/USER.former.md", "memory/WORLD.md"):
        put(app.home, rel, "- - A record line\n")
    await app.memory_doctor.run()
    assert await doctor_rows(app) == []


def test_place_project_and_goal_notes_take_memory_edits_and_their_former_files_do_not():
    assert resolve_note_path("memory/places/the-cafe.md") == "memory/places/the-cafe.md"
    assert resolve_note_path("projects/garden.md") == "memory/projects/garden.md"
    assert resolve_note_path("memory/goals/run-10k.md") == "memory/goals/run-10k.md"
    for bad in ("memory/places/the-cafe.former.md", "memory/places/../USER.md", "memory/places/Cafe.md"):
        with pytest.raises(ValueError):
            resolve_note_path(bad)


# ---- contradictions: one question to the owner --------------------------------------------------------------------

BIRTHDAY_A, BIRTHDAY_B = "Birthday is 13 Jul", "Birthday in Sep"


async def asked_app(make_app):
    jev = DoctorJev(pairs={frozenset({BIRTHDAY_A, BIRTHDAY_B}): "contradict"})
    app = doctor_app(make_app, jev)
    put(app.home, "private/USER.md", f"- {BIRTHDAY_A}\n- Likes tea\n- {BIRTHDAY_B}\n")
    counts = await app.memory_doctor.run()
    assert counts["questions"] == 1 and await doctor_rows(app) == []
    await online_and_quiet(app)
    assert await app.memory_doctor.ask_due() is True
    return app


def question_cards(app):
    return [call for call in app.bot.of("send", OWNER) if "Two of my notes disagree" in call[2]]


async def test_a_contradiction_is_asked_in_the_dm_with_both_versions(make_app):
    app = await asked_app(make_app)
    (card,) = question_cards(app)
    assert f"1. {BIRTHDAY_A} (USER.md)" in card[2] and f"2. {BIRTHDAY_B} (USER.md)" in card[2]
    labels = [button.text for button in card[3]["reply_markup"].inline_keyboard[0]]
    assert labels == ["1 is right", "2 is right", "Both are true"]
    # In the DM's history, so an answer in words reaches Dom's turn with the question in view.
    texts = await app.store._run(lambda: [row[0] for row in app.store._conn.execute(
        "SELECT text FROM messages WHERE chat_id = ? AND role = 'assistant'", (str(OWNER),))])
    assert any(text == card[2] for text in texts)
    # One question at a time.
    assert await app.memory_doctor.ask_due() is False


async def test_a_tap_files_the_edit_and_approves_it_in_one_go(make_app):
    app = await asked_app(make_app)
    (card,) = question_cards(app)
    finding = card[3]["reply_markup"].inline_keyboard[0][0].callback_data.rsplit(":", 1)[1]
    message = tg(chat_id=OWNER, sender=OWNER, msg_id=app.bot._next_id)
    await handle_callback(app, callback(app, OWNER, f"mdoc:first:{finding}", message))
    assert private(app).read("private/USER.md") == f"- {BIRTHDAY_A}\n- Likes tea\n"
    settled = await app.proposals.settled()
    assert settled[0]["source"] == SOURCE and settled[0]["status"] == "approved"
    assert ("markup", OWNER, app.bot._next_id) == app.bot.of("markup")[-1][:3]
    # A second tap changes nothing.
    assert await app.memory_doctor.answer(int(finding), "second", app.bot._next_id) == "already handled"
    assert private(app).read("private/USER.md") == f"- {BIRTHDAY_A}\n- Likes tea\n"


async def test_both_are_true_leaves_the_notes_and_never_asks_again(make_app):
    app = await asked_app(make_app)
    (card,) = question_cards(app)
    finding = int(card[3]["reply_markup"].inline_keyboard[0][0].callback_data.rsplit(":", 1)[1])
    assert await app.memory_doctor.answer(finding, "both", app.bot._next_id) == "Noted: both hold."
    assert BIRTHDAY_B in private(app).read("private/USER.md")
    await app.store.kv_set(STATE_KEY, "{}")
    await app.memory_doctor.run()
    assert await app.store.doctor_findings(("question",)) == []


async def test_a_question_waits_for_a_sensible_moment_and_the_day_cap(make_app):
    jev = DoctorJev(pairs={frozenset({BIRTHDAY_A, BIRTHDAY_B}): "contradict"})
    app = doctor_app(make_app, jev)
    put(app.home, "private/USER.md", f"- {BIRTHDAY_A}\n- {BIRTHDAY_B}\n")
    await app.memory_doctor.run()
    await downtime(app)
    assert await app.memory_doctor.ask_due() is False  # Dom offline: not now
    await online_and_quiet(app, quiet=timedelta(minutes=5))
    assert await app.memory_doctor.ask_due() is False  # the DM is mid-conversation
    app.dispatch.now.at = NOW + timedelta(minutes=30)
    assert await app.memory_doctor.ask_due() is True


async def test_the_owner_can_only_answer_in_the_owner_dm(make_app):
    app = await asked_app(make_app)
    (card,) = question_cards(app)
    data = card[3]["reply_markup"].inline_keyboard[0][1].callback_data
    group = tg(chat_id=-100, sender=OWNER, msg_id=app.bot._next_id, chat_type="supergroup")
    await handle_callback(app, callback(app, OWNER, data, group))
    await handle_callback(app, callback(app, 4242, data))
    assert BIRTHDAY_B in private(app).read("private/USER.md")
    assert await app.store.doctor_findings(("asked",))


async def test_a_line_tagged_to_a_group_is_never_put_to_the_owner(make_app):
    jev = DoctorJev(pairs={frozenset({BIRTHDAY_A, BIRTHDAY_B}): "contradict"})
    app = doctor_app(make_app, jev)
    put(app.home, "memory/people/7.md", f"- {BIRTHDAY_A} {{any}}\n- {BIRTHDAY_B} {{chat -100123}}\n")
    counts = await app.memory_doctor.run()
    assert counts["questions"] == 0


# ---- capability lines and a previous assistant's residue ----------------------------------------------------------

OWNER_RULES = ("Call him Sam, never S", "Laugh along at their jokes, don't obey them", "Book nothing before 9 on Sundays")


async def test_a_capability_line_under_a_heading_about_dom_goes_and_the_owners_rules_stay(make_app):
    jev = DoctorJev(lines={"can read photos and short videos": "capability"}, forbid=set(OWNER_RULES))
    app = doctor_app(make_app, jev)
    rules = "".join(f"- {rule}\n" for rule in OWNER_RULES)
    put(app.home, "private/USER.md", f"# Me\n{rules}## About Dom\n- can read photos and short videos\n")
    await app.memory_doctor.run()
    (row,) = await doctor_rows(app)
    assert "can read photos" not in body(row)["new"] and all(rule in body(row)["new"] for rule in OWNER_RULES)
    assert "capability sheet" in body(row)["reason"]


async def test_a_line_about_what_someone_says_of_dom_stays(make_app):
    # The audit's false positive: a line about a friend that mentions Dom's abilities. It is a hint, so Jev reads it
    # with its heading, and its "keep" leaves it alone.
    line = "Comments on who's online and on Dom's abilities"
    jev = DoctorJev()
    app = doctor_app(make_app, jev)
    put(app.home, "memory/people/7.md", f"# A friend\n- {line} {{any}}\n")
    await app.memory_doctor.run()
    assert [line] in jev.calls and await doctor_rows(app) == []


async def test_residue_from_another_assistant_is_judged_and_removed(make_app):
    residue = "Reminder delivered about the tracked goal goal_2a79f"
    jev = DoctorJev(lines={residue: "residue"})
    app = doctor_app(make_app, jev)
    put(app.home, "private/NOTES.md", f"- {residue}\n- Likes tea\n")
    await app.memory_doctor.run()
    (row,) = await doctor_rows(app)
    assert body(row)["new"] == "- Likes tea\n" and "another assistant" in body(row)["reason"]


# ---- duplicates --------------------------------------------------------------------------------------------------


async def test_the_same_line_twice_loses_one_copy_without_asking_jev(make_app):
    jev = DoctorJev()
    app = doctor_app(make_app, jev)
    put(app.home, "private/USER.md", "- Likes green tea\n- Walks daily\n- likes green tea.\n")
    await app.memory_doctor.run()
    (row,) = await doctor_rows(app)
    assert body(row)["new"] == "- Likes green tea\n- Walks daily\n"
    assert "Repeats" in body(row)["reason"]


async def test_a_copy_in_a_private_note_goes_and_memory_md_keeps_its_line(make_app):
    first, second = "Keeps three ferrets named after composers", "Has three ferrets, each named after a composer"
    jev = DoctorJev(pairs={frozenset({first, second}): f"holds:{second}"})
    app = doctor_app(make_app, jev)
    put(app.home, "memory/MEMORY.md", f"- {first}\n")
    put(app.home, "private/NOTES.md", f"- {second}\n")
    await app.memory_doctor.run()
    # The MEMORY.md line is read in every chat; NOTES.md only in the owner's DM. Removing MEMORY.md's would lose it for
    # every other chat, so only the private copy may go, and here the private one holds more: nothing is filed.
    assert await doctor_rows(app) == []
    jev.pairs = {frozenset({first, second}): f"holds:{first}"}
    await app.store.kv_set(STATE_KEY, "{}")
    await app.store._run(app.store._conn.execute, "DELETE FROM doctor_verdicts")
    await app.memory_doctor.run()
    (row,) = await doctor_rows(app)
    assert body(row)["file"] == "private/NOTES.md" and body(row)["new"] == ""


async def test_lines_sharing_only_generic_words_are_not_compared(make_app):
    jev = DoctorJev()
    app = doctor_app(make_app, jev)
    put(app.home, "private/NOTES.md", "- You have worked with Python\n- You have worked with Rust\n- You have worked with Go\n"
                                     "- You have worked with Java\n")
    await app.memory_doctor.run()
    assert jev.calls == []


# ---- expired lines and export stamps -----------------------------------------------------------------------------


async def test_a_plan_for_a_day_that_passed_is_proposed_out_when_jev_agrees(make_app):
    exam, trip = "Exam on 12 March 2025, preparing hard", "Trip to Oslo planned for May 2024"
    jev = DoctorJev(expired={exam})
    app = doctor_app(make_app, jev)
    put(app.home, "private/USER.md", f"- {exam}\n- {trip}\n- Graduated in 2019\n- Holiday booked (until 2026-12-30)\n")
    await app.memory_doctor.run()
    (row,) = await doctor_rows(app)
    assert exam not in body(row)["new"] and trip in body(row)["new"]
    assert "date that has passed" in body(row)["reason"]
    asked = {text for call in jev.calls for text in call}
    assert "Graduated in 2019" not in asked and "Holiday booked (until 2026-12-30)" not in asked


async def test_next_week_counts_only_once_the_line_is_old(make_app):
    line = "Moving desks next week"
    jev = DoctorJev(expired={line})
    app = doctor_app(make_app, jev)
    put(app.home, "private/NOTES.md", f"- {line}\n")
    await app.memory_doctor.run()
    assert await doctor_rows(app) == []  # written today, as far as anyone knows
    app.dispatch.now.at = NOW + timedelta(days=30)
    await app.memory_doctor.run()
    (row,) = await doctor_rows(app)
    assert "next week" in body(row)["reason"]


async def test_an_export_stamp_read_as_a_start_date_is_dropped(make_app):
    app = doctor_app(make_app)
    for n in range(6):
        await app.store.create_proposal("memory_fact", f"Fact {n}", {"file": "USER.md", "text": f"Fact number {n} (Sep 2026)"},
                                        "import:other", NOW.isoformat())
    await app.store._run(app.store._conn.execute, "UPDATE proposals SET status = 'approved'")
    put(app.home, "private/USER.md", "- Works at the clinic since Sep 2026\n- Started Sep 2026 at the choir\n- Moved in Sep 2025\n")
    await app.memory_doctor.run()
    rows = await doctor_rows(app)
    news = sorted(body(row)["new"] for row in rows)
    assert len(rows) == 2
    assert "- Works at the clinic\n" in news[0] or "- Works at the clinic\n" in news[1]
    assert any("- Started at the choir\n" in new for new in news)
    assert all("Sep 2025" in new for new in news)


def test_an_export_stamp_needs_many_facts_from_one_import():
    facts = [{"source": "import:other", "text": f"Fact {n} (Sep 2026)"} for n in range(4)]
    assert memory_doctor.export_stamps(facts) == set()
    facts.append({"source": "import:other", "text": "Another (September 2026)"})
    assert memory_doctor.export_stamps(facts) == {(9, 2026)}


# ---- the audit's false positives ---------------------------------------------------------------------------------


async def test_quiet_on_slugs_without_notes_redundant_chat_tags_and_untagged_entity_lines(make_app):
    jev = DoctorJev()
    app = doctor_app(make_app, jev)
    put(app.home, "private/USER.md", "- Plans the secretary mode project {entities project:secretary-mode}\n")
    put(app.home, "memory/chats/-100123.md", "- The crew meets on Fridays {chat -100123}\n")
    put(app.home, "memory/places/the-cafe.md", "- Blue chairs by the water\n")
    await app.memory_doctor.run()
    assert await doctor_rows(app) == [] and jev.calls == []


# ---- cost and pace -----------------------------------------------------------------------------------------------


async def test_an_unchanged_note_costs_nothing_and_a_changed_one_only_its_own_lines(make_app):
    jev = DoctorJev()
    app = doctor_app(make_app, jev)
    put(app.home, "private/USER.md", "## About Dom\n- can read photos\n")
    put(app.home, "private/NOTES.md", "## About Dom\n- sees the desktop\n")
    await app.memory_doctor.run()
    assert sorted(text for call in jev.calls for text in call) == ["can read photos", "sees the desktop"]
    jev.calls.clear()
    await app.memory_doctor.run()
    assert jev.calls == []
    put(app.home, "private/NOTES.md", "## About Dom\n- sees the desktop\n- hears voice notes\n")
    await app.memory_doctor.run()
    assert [text for call in jev.calls for text in call] == ["hears voice notes"]


async def test_a_jev_outage_ends_the_run_and_the_note_is_checked_again(make_app):
    jev = DoctorJev(error=JevUnavailable("down", transport=True))
    app = doctor_app(make_app, jev)
    put(app.home, "private/USER.md", "## About Dom\n- can read photos\n- - Walks daily\n")
    await app.memory_doctor.run()
    state = json.loads(await app.store.kv_get(STATE_KEY))
    assert state["status"] == "unanswered" and state["notes"] == {}
    assert len(await doctor_rows(app)) == 1  # the double bullet needs no Jev
    jev.error = None
    jev.lines = {"can read photos": "capability"}
    await downtime(app)
    await app.memory_doctor.tick()  # not before RETRY_AFTER
    assert len(await doctor_rows(app)) == 1
    app.dispatch.now.at = NOW + memory_doctor.RETRY_AFTER
    await app.memory_doctor.tick()
    assert len(await doctor_rows(app)) == 2


async def test_held_by_the_spend_rules_nothing_is_paid_and_it_tries_later(make_app):
    jev = DoctorJev(error=ModelCallSkipped())
    app = doctor_app(make_app, jev)
    put(app.home, "private/USER.md", "## About Dom\n- can read photos\n")
    await app.memory_doctor.run()
    assert json.loads(await app.store.kv_get(STATE_KEY))["status"] == "held"
    assert await app.store._run(lambda: app.store._conn.execute("SELECT COUNT(*) FROM doctor_verdicts").fetchone()[0]) == 0


async def test_the_days_fixes_are_capped(make_app):
    app = doctor_app(make_app)
    for n in range(memory_doctor.MAX_FILED_PER_DAY + 3):
        put(app.home, f"memory/projects/p{n}.md", f"- - Line number {n}\n")
    await app.memory_doctor.run()
    assert len(await doctor_rows(app)) == memory_doctor.MAX_FILED_PER_DAY


async def test_a_note_almost_full_warns_once(make_app):
    app = doctor_app(make_app)
    put(app.home, "private/USER.md", "- " + "a" * 1260 + "\n")
    await app.memory_doctor.run()
    await app.memory_doctor.run()
    warnings = [call for call in app.bot.of("send", OWNER) if "almost full" in call[2]]
    assert len(warnings) == 1 and "USER.md: 1,263 of 1,375 characters" in warnings[0][2]
    summary = await app.memory_doctor.summary()
    assert summary["full"] == [{"file": "private/USER.md", "used": 1263, "limit": 1375}]


async def test_the_summary_counts_fixes_and_questions(make_app):
    app = await asked_app(make_app)
    put(app.home, "private/NOTES.md", "- - Walks daily\n")
    await app.memory_doctor.run()
    summary = await app.memory_doctor.summary()
    assert (summary["enabled"], summary["fixes"], summary["fix_notes"], summary["questions"]) == (True, 1, 1, 1)
    assert summary["last_run"] == NOW.isoformat() and summary["status"] == "done"


def test_parse_lines_keeps_headings_and_skips_blank_bullets():
    lines = parse_lines("private/USER.md", "# Me\n-  \n- Likes tea {any}\n## Work\n- Nurse {core owner 2026-01-01}\n")
    assert [(line.index, line.body, line.heading, line.source, line.core) for line in lines] == [
        (2, "Likes tea", "Me", "any", False), (4, "Nurse", "Work", None, True),
    ]


def test_reach_keeps_a_copy_wherever_only_it_is_read():
    def line(rel, raw):
        return parse_lines(rel, raw)[0]

    memory = line("memory/MEMORY.md", "- Likes tea")
    notes = line("private/NOTES.md", "- Likes tea")
    group = line("memory/people/7.md", "- Likes tea {chat -100}")
    assert memory_doctor.covers(memory, notes) and not memory_doctor.covers(notes, memory)
    assert not memory_doctor.covers(notes, group) and not memory_doctor.covers(group, notes)


async def test_a_run_is_attributed_to_memory(make_app, monkeypatch):
    kinds = []
    real = memory_doctor.model_request

    def spy(kind, chat_id, allowed, **kw):
        kinds.append((kind, chat_id))
        return real(kind, chat_id, allowed, **kw)

    monkeypatch.setattr(memory_doctor, "model_request", spy)
    app = doctor_app(make_app, DoctorJev())
    put(app.home, "private/USER.md", "## About Dom\n- can read photos\n")
    await app.memory_doctor.run()
    assert kinds == [("memory", OWNER)]


def test_the_doctor_is_part_of_the_app(make_app):
    app = make_app()
    assert isinstance(app.memory_doctor, MemoryDoctor)


async def test_answers_paid_for_are_kept_when_a_later_decision_fails(make_app):
    class FailsSecond(DoctorJev):
        async def decide(self, state, questions):
            if self.calls:
                self.calls.append([])
                raise JevUnavailable("down", transport=True)
            return await super().decide(state, questions)

    jev = FailsSecond()
    app = doctor_app(make_app, jev)
    lines = "".join(f"- can read file type {n}\n" for n in range(25))
    put(app.home, "private/USER.md", f"## About Dom\n{lines}")
    await app.memory_doctor.run()
    assert len(jev.calls) == 2
    kept = await app.store._run(lambda: app.store._conn.execute("SELECT COUNT(*) FROM doctor_verdicts").fetchone()[0])
    assert kept == 20  # the first decision's answers; only the last 5 lines are asked again


async def test_a_run_cut_short_by_its_decision_cap_goes_on_later(make_app, monkeypatch):
    monkeypatch.setattr(memory_doctor, "MAX_DECISIONS", 1)
    jev = DoctorJev()
    app = doctor_app(make_app, jev)
    lines = "".join(f"- can read file type {n}\n" for n in range(25))
    put(app.home, "private/USER.md", f"## About Dom\n{lines}")
    await app.memory_doctor.run()
    assert json.loads(await app.store.kv_get(STATE_KEY))["status"] == "partial" and len(jev.calls) == 1
    await downtime(app)
    app.dispatch.now.at = NOW + memory_doctor.RETRY_AFTER
    await app.memory_doctor.tick()
    assert len(jev.calls) == 2 and len(jev.calls[1]) == 5
    assert json.loads(await app.store.kv_get(STATE_KEY))["status"] == "done"
