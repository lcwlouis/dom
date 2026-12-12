"""The memory doctor (dom/memory_doctor.py): fixes filed as memory-edit proposals, never written; contradictions asked
of the owner in the DM; incremental, capped and outage-safe Jev use; and the audit's false positives kept quiet."""

import asyncio
import json
import os
import re
from datetime import datetime, timedelta, timezone

import pytest

from dom import memory_doctor, memory_edit
from dom.jev import JevUnavailable
from dom.memory_doctor import SOURCE, STATE_KEY, MemoryDoctor, parse_lines
from dom.memory_edit import PROPOSE_MEMORY_EDIT_TOOL, NoteUnreadable, resolve_note_path
from dom.models import StoredMessage
from dom.telegram.handlers import handle_callback
from dom.usage import ModelCallSkipped, check_model_allowed
from dom.review import SERVER
from test_memory_edit import _ctx
from test_owner_controls import callback
from test_traits import put
from tghelpers import OWNER, tg

NOW = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)
_ITEM = re.compile(r'<(line|pair) id="(q\d+)">(.*?)</\1>', re.DOTALL)
_TEXT = re.compile(r"<(?:text|first[^>]*|second[^>]*)>(.*?)</(?:text|first|second)>")


class DoctorJev:
    """Answers by the text it is shown: `lines` maps a line's text, `pairs` a frozenset of two texts, to a choice
    (confident); anything else gets the safe answer. `forbid` lines must never be asked about. The joke check reads
    every line, so its decisions are kept apart (`jokes_asked`) and answered from `jokes`."""

    def __init__(self, lines=None, pairs=None, expired=(), forbid=(), error=None, jokes=None):
        self.lines, self.pairs, self.expired = dict(lines or {}), dict(pairs or {}), set(expired)
        self.forbid, self.error, self.jokes = set(forbid), error, dict(jokes or {})
        self.calls: list[list[str]] = []
        self.jokes_asked: list[list[str]] = []
        self.states: list[str] = []

    async def decide(self, state, questions):
        self.states.append(state)
        items = {key: _TEXT.findall(body) for _, key, body in _ITEM.findall(state)}
        assert set(items) == set(questions)
        joking = "fact_in_bit" in next(iter(questions.values()))["criteria"]
        (self.jokes_asked if joking else self.calls).append([text for texts in items.values() for text in texts])
        for texts in items.values():
            assert joking or not set(texts) & self.forbid, f"asked about {texts}"
        if self.error:
            raise self.error
        answers = {}
        for key, texts in items.items():
            criteria = questions[key]["criteria"]
            if joking:
                choice = self.jokes.get(texts[0], "fact")
            elif "contradict" in criteria:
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


def put_dated(home, rel, text):
    """`put`, with the note's modification time on the test clock: the doctor dates a line from the file's real mtime,
    so a note written "today" has to agree with `NOW` or its age drifts with the day the suite runs."""
    put(home, rel, text)
    os.utime(home.root / rel, (NOW.timestamp(), NOW.timestamp()))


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
    await app.proposals.decide(row["id"], False, revision=SERVER)
    await app.store.kv_set(STATE_KEY, "{}")  # forget what was checked: the note is looked at afresh
    await app.memory_doctor.run()
    assert await doctor_rows(app) == []


async def test_an_approved_fix_edits_the_note_through_the_proposal(make_app):
    app = doctor_app(make_app)
    put(app.home, "memory/projects/garden.md", "- Grows basil\n- - Waters the herbs\n")
    await app.memory_doctor.run()
    (row,) = await doctor_rows(app)
    assert await app.proposals.decide(row["id"], True, revision=SERVER) == "Approved"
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


async def test_a_failed_run_reaches_dom_once_shows_on_the_health_line_and_tries_again(make_app, monkeypatch):
    from test_owner_events import events

    app = doctor_app(make_app)
    await downtime(app)
    put(app.home, "private/USER.md", "- - Walks the dog\n")
    calls = 0

    def broken():
        nonlocal calls
        calls += 1
        raise OSError("the notes folder is\nnot readable")

    monkeypatch.setattr(app.memory_doctor, "_read", broken)
    await app.memory_doctor.tick()
    failures = [row["text"] for row in await events(app) if "memory check" in row["text"]]
    assert failures == ["The memory check failed: the notes folder is not readable; it will try again."]
    summary = await app.memory_doctor.summary()
    assert summary["failed_at"] == NOW.isoformat() and summary["failure"] == "the notes folder is not readable"
    assert summary["last_run"] is None

    await app.memory_doctor.tick()  # not again before RETRY_AFTER
    assert calls == 1
    app.dispatch.now.at = NOW + memory_doctor.RETRY_AFTER
    await downtime(app)
    app.memory_doctor.run_now()  # Run now fails the same way: no second event
    for _ in range(200):  # the run reads the notes in a worker thread: wait for it, not for a number of loop turns
        if calls >= 2 and not app.memory_doctor.running:
            break
        await asyncio.sleep(0.01)
    await app.memory_doctor.tick()
    assert calls >= 2
    assert len([row for row in await events(app) if "memory check" in row["text"]]) == 1

    monkeypatch.undo()
    app.dispatch.now.at = NOW + 3 * memory_doctor.RETRY_AFTER
    await downtime(app)
    await app.memory_doctor.tick()
    summary = await app.memory_doctor.summary()
    assert summary["failed_at"] is None and summary["failure"] is None and summary["last_run"]
    assert len(await doctor_rows(app)) == 1


async def test_a_run_failing_after_its_state_is_saved_still_reaches_dom_once(make_app, monkeypatch):
    from test_owner_events import events

    app = doctor_app(make_app)
    put(app.home, "private/USER.md", "- - Walks the dog\n")

    async def broken(*_):
        raise RuntimeError("the store is locked")

    monkeypatch.setattr(app.store, "settle_doctor_findings", broken)
    for step in range(3):
        app.dispatch.now.at = NOW + step * memory_doctor.RETRY_AFTER
        await downtime(app)
        await app.memory_doctor.tick()
    failures = [row["text"] for row in await events(app) if "memory check" in row["text"]]
    assert failures == ["The memory check failed: the store is locked; it will try again."]
    assert (await app.memory_doctor.summary())["failed_at"] == (NOW + 2 * memory_doctor.RETRY_AFTER).isoformat()

    monkeypatch.undo()
    app.dispatch.now.at = NOW + 3 * memory_doctor.RETRY_AFTER
    await downtime(app)
    await app.memory_doctor.tick()
    summary = await app.memory_doctor.summary()
    assert summary["failed_at"] is None and summary["failure"] is None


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


@pytest.mark.parametrize(("line", "dated"), [
    ("- dentist on 3 May", True), ("- dentist May 3", True), ("- moving in May", True), ("- trip on 2026-12-05", True),
    ("- 3 may be 4 cats", False), ("- the cats may be 4 by now", False),
    ("- dentist on 5 may with my dentist", True), ("- trip in may with friends", True),
    ("- may be going", False), ("- 3 may leave early", False),
    ("- after may be ready", False), ("- she said in may be careful", False), ("- 2 may in fact come", False),
    ("- 3 may by then have left", False), ("- 5 may for all i know be wrong", False),
    ("- trip in may", True), ("- dentist may 5", True),
    ("- likes oat milk (until 2026-12-05)", False), ("- likes oat milk (as of 2026-12-01)", False),
])
def test_a_dated_plan_needs_a_date_of_its_own(line, dated):
    """v0.9.6 review (Fable): an end date or "may" the verb made a line a dated plan."""
    from dom import notes

    assert notes.dated_plan(line) is dated


@pytest.mark.parametrize("choice", ["first", "second", "stale"])
async def test_memory_pass_queues_a_dated_plan_question_for_the_owner(make_app, choice):
    from dom.memory_pass import MemoryPass

    plan = "- Sample meetup is planned for 5 Dec (until 2026-12-05) {entities project:sample}"
    alternative = "Sample meetup happened on 28 Nov 2026"
    question = {"file": "NOTES.md", "op": "question", "old": plan, "text": alternative}
    responses = tuple(json.dumps({"ops": [{**question, "message": mid}], "summary": ""}) for mid in (2, 3))
    app = make_app(contents=responses)
    app.config = app.config.model_copy(update={"memory_self_edit": True})
    app.dispatch.now.at = NOW
    put(app.home, "private/NOTES.md", plan + "\n")
    await online_and_quiet(app)
    for message_id in (2, 3):
        await app.store.record_new_message(StoredMessage(
            chat_id=str(OWNER), msg_id=message_id, role="user", sender_user_id=OWNER, authored=True,
            visibility_scope=app.store.visibility_for(OWNER), text="nope, that was last Saturday",
            created_at=(NOW - timedelta(hours=1)).isoformat(),
        ))
        assert await MemoryPass(app).run(OWNER)
    await app.store.mark_chat_read(OWNER, 3)

    assert private(app).read("private/NOTES.md") == plan + "\n"
    assert await doctor_rows(app) == []
    (finding,) = await app.store.doctor_findings(("question",))
    assert finding["line"] == plan and finding["other_line"] == alternative
    assert "dated plan" in app.script.requests[0]["messages"][0]["content"].lower()
    assert await app.memory_doctor.ask_due() is True
    (card,) = app.bot.of("send", OWNER)
    assert "5 Dec" in card[2] and "28 Nov 2026" in card[2]
    if choice == "stale":
        changed = plan.replace("5 Dec", "6 Dec").replace("12-05", "12-06") + "\n"
        put(app.home, "private/NOTES.md", changed)
        await app.memory_doctor.answer(finding["id"], "second", app.bot._next_id)
        assert private(app).read("private/NOTES.md") == changed
        assert await app.proposals.settled() == []
        return
    await app.memory_doctor.answer(finding["id"], choice, app.bot._next_id)

    if choice == "first":
        assert private(app).read("private/NOTES.md") == plan + "\n"
        assert await app.proposals.settled() == []
    else:
        # The old line's end date stays, so the plan still leaves the note when it passes.
        assert private(app).read("private/NOTES.md") == f"- {alternative} (until 2026-12-05) {{entities project:sample}}\n"
        assert (await app.proposals.settled())[0]["status"] == "approved"


@pytest.mark.parametrize("mode", ["deleted_file_first", "deleted_file_second", "deleted_line_second"])
async def test_dated_plan_answer_never_resurrects_a_deleted_note_or_line(make_app, mode):
    from dom.memory_pass import MemoryPass

    plan = "- Sample meetup is planned for 5 Dec (until 2026-12-05)"
    alternative = "Sample meetup happened on 28 Nov 2026"
    response = json.dumps({"ops": [{"file": "NOTES.md", "op": "question", "old": plan, "text": alternative, "message": 2}], "summary": ""})
    app = make_app(contents=(response,))
    app.config = app.config.model_copy(update={"memory_self_edit": True})
    app.dispatch.now.at = NOW
    put(app.home, "private/NOTES.md", plan + "\n")
    await online_and_quiet(app)
    await app.store.record_new_message(StoredMessage(
        chat_id=str(OWNER), msg_id=2, role="user", sender_user_id=OWNER, authored=True,
        visibility_scope=app.store.visibility_for(OWNER), text="nope, that was last Saturday",
        created_at=(NOW - timedelta(hours=1)).isoformat(),
    ))
    assert await MemoryPass(app).run(OWNER)
    await app.store.mark_chat_read(OWNER, 2)
    assert await app.memory_doctor.ask_due() is True
    (finding,) = await app.store.doctor_findings(("asked",))

    choice = "first" if mode == "deleted_file_first" else "second"
    if mode == "deleted_line_second":
        newer = "- Dentist booked for 9 Dec (until 2026-12-09)\n"
        put(app.home, "private/NOTES.md", newer)
        outcome = await app.memory_doctor.answer(finding["id"], choice, app.bot._next_id)
        assert outcome == "That line changed since I asked; nothing was changed."
        assert private(app).read("private/NOTES.md") == newer
    else:
        (app.home.root / "private/NOTES.md").unlink()
        outcome = await app.memory_doctor.answer(finding["id"], choice, app.bot._next_id)
        assert outcome == "That line changed since I asked; nothing was changed."
        assert not (app.home.root / "private/NOTES.md").exists()
    assert (await app.store.doctor_finding(finding["id"]))["status"] == "gone"
    assert await app.proposals.pending() == [] and await app.proposals.settled() == []


async def test_dated_plan_answer_keeps_newer_lines_in_same_note(make_app):
    from dom.memory_pass import MemoryPass

    plan = "- Sample meetup is planned for 5 Dec (until 2026-12-05)"
    alternative = "Sample meetup happened on 28 Nov 2026"
    response = json.dumps({"ops": [{"file": "NOTES.md", "op": "question", "old": plan, "text": alternative, "message": 2}], "summary": ""})
    app = make_app(contents=(response,))
    app.config = app.config.model_copy(update={"memory_self_edit": True})
    app.dispatch.now.at = NOW
    put(app.home, "private/NOTES.md", plan + "\n")
    await online_and_quiet(app)
    await app.store.record_new_message(StoredMessage(
        chat_id=str(OWNER), msg_id=2, role="user", sender_user_id=OWNER, authored=True,
        visibility_scope=app.store.visibility_for(OWNER), text="nope, that was last Saturday",
        created_at=(NOW - timedelta(hours=1)).isoformat(),
    ))
    assert await MemoryPass(app).run(OWNER)
    await app.store.mark_chat_read(OWNER, 2)
    assert await app.memory_doctor.ask_due() is True
    (finding,) = await app.store.doctor_findings(("asked",))

    # Another line is added to NOTES.md before the owner answers "2 is right": newer text stays intact.
    newer = "- Dentist booked for 9 Dec (until 2026-12-09)"
    put(app.home, "private/NOTES.md", f"{plan}\n{newer}\n")
    outcome = await app.memory_doctor.answer(finding["id"], "second", app.bot._next_id)
    assert outcome == "Updated the plan in NOTES.md."
    assert private(app).read("private/NOTES.md") == f"- {alternative} (until 2026-12-05)\n{newer}\n"


@pytest.mark.parametrize("mid_change", ["edited", "deleted"])
async def test_dated_plan_answer_mid_answer_change_never_overwrites_or_resurrects(make_app, monkeypatch, mid_change):
    from dom.memory_pass import MemoryPass

    plan = "- Sample meetup is planned for 5 Dec (until 2026-12-05)"
    alternative = "Sample meetup happened on 28 Nov 2026"
    response = json.dumps({"ops": [{"file": "NOTES.md", "op": "question", "old": plan, "text": alternative, "message": 2}], "summary": ""})
    app = make_app(contents=(response,))
    app.config = app.config.model_copy(update={"memory_self_edit": True})
    app.dispatch.now.at = NOW
    put(app.home, "private/NOTES.md", plan + "\n")
    await online_and_quiet(app)
    await app.store.record_new_message(StoredMessage(
        chat_id=str(OWNER), msg_id=2, role="user", sender_user_id=OWNER, authored=True,
        visibility_scope=app.store.visibility_for(OWNER), text="nope, that was last Saturday",
        created_at=(NOW - timedelta(hours=1)).isoformat(),
    ))
    assert await MemoryPass(app).run(OWNER)
    await app.store.mark_chat_read(OWNER, 2)
    assert await app.memory_doctor.ask_due() is True
    (finding,) = await app.store.doctor_findings(("asked",))

    real_decide = app.proposals.decide
    replaced_text = "- Sample meetup moved to 12 Dec (until 2026-12-12)\n"

    async def change_before_decide(proposal_id, approve, *, revision):
        if mid_change == "deleted":
            (app.home.root / "private/NOTES.md").unlink()
        else:
            put(app.home, "private/NOTES.md", replaced_text)
        return await real_decide(proposal_id, approve, revision=revision)

    monkeypatch.setattr(app.proposals, "decide", change_before_decide)
    outcome = await app.memory_doctor.answer(finding["id"], "second", app.bot._next_id)
    assert outcome == "That line changed since I asked; nothing was changed."
    if mid_change == "deleted":
        assert not (app.home.root / "private/NOTES.md").exists()
    else:
        assert private(app).read("private/NOTES.md") == replaced_text
    assert (await app.store.doctor_finding(finding["id"]))["status"] == "gone"
    assert await app.proposals.pending() == []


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


async def test_run_now_preserves_question_spacing_when_it_saves_an_older_snapshot(make_app, monkeypatch):
    app = doctor_app(make_app)
    rel = "private/USER.md"
    put(app.home, rel, "- Meetup on 14 Dec\n- Train on 16 Dec\n")
    doctor = app.memory_doctor
    await doctor.queue_dated_plan(rel, "- Meetup on 14 Dec", "Meetup on 15 Dec")
    await doctor.queue_dated_plan(rel, "- Train on 16 Dec", "Train on 17 Dec")
    await online_and_quiet(app)

    read_snapshot = asyncio.Event()
    finish_run = asyncio.Event()
    tidy = doctor._tidy

    async def hold_after_read(*args):
        read_snapshot.set()
        await finish_run.wait()
        return await tidy(*args)

    monkeypatch.setattr(doctor, "_tidy", hold_after_read)
    assert doctor.run_now()
    (run,) = app.dispatch._tasks
    try:
        await asyncio.wait_for(read_snapshot.wait(), 5)
        assert await doctor.ask_due()
    finally:
        finish_run.set()
        await run

    (finding,) = await app.store.doctor_findings(("asked",))
    assert await doctor.answer(finding["id"], "both", finding["message_id"]) == "Noted: both hold."
    app.dispatch.now.at = NOW + memory_doctor.QUESTION_QUIET + timedelta(minutes=1)
    assert not await doctor.ask_due()  # quiet again, but the first question was too recent
    assert len(await app.store.doctor_findings(("question",))) == 1
    state = await doctor._state()
    assert state["last_asked"] == state["last_run"] == NOW.isoformat()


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
    put_dated(app.home, "private/NOTES.md", f"- {line}\n")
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


class CheckedJev(DoctorJev):
    """DoctorJev under the spend rules, as the real client is: each decision checks them before it is paid for."""

    async def decide(self, state, questions):
        await check_model_allowed()
        return await super().decide(state, questions)


@pytest.mark.parametrize("limit", [{"monthly_spend_cap_usd": 0.01}, {"area_spend_caps_usd": {"memory": 0.01}}])
async def test_a_monthly_or_memory_limit_holds_the_doctor_back_despite_the_owner_dm_exemption(make_app, limit):
    jev = CheckedJev(lines={"can read photos": "capability"})
    app = doctor_app(make_app, jev)
    assert not app.config.cap_owner_dm  # the owner DM's daily exemption is no pass for background work
    app.config = app.config.model_copy(update=limit)
    await app.dispatch.usage.record("memory", "mock", "example.org", {"cost": 1.0})
    put(app.home, "private/USER.md", "## About Dom\n- can read photos\n")
    await app.memory_doctor.run()
    assert jev.calls == []
    assert json.loads(await app.store.kv_get(STATE_KEY))["status"] == "held"  # it tries again later
    assert await doctor_rows(app) == []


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


async def test_home_sees_a_nearly_full_note_before_the_doctor_sends_a_warning(make_app):
    app = doctor_app(make_app)
    put(app.home, "private/USER.md", "- " + "a" * 1180 + "\n")
    await app.memory_doctor.run()
    summary = await app.memory_doctor.summary(include_archives=False)
    assert summary["near_full"] == [{"file": "private/USER.md", "used": 1183, "limit": 1375}]
    assert not summary["full"] and not any("almost full" in call[2] for call in app.bot.of("send", OWNER))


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
    assert kinds == [("memory", OWNER)] * 2  # the check of the line about Dom, and the joke check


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
    for run in (1, 2, 3):  # the rest of the lines, then the joke check's two decisions
        app.dispatch.now.at = NOW + run * memory_doctor.RETRY_AFTER
        await downtime(app)
        await app.memory_doctor.tick()
    assert len(jev.calls) == 2 and len(jev.calls[1]) == 5
    assert [len(call) for call in jev.jokes_asked] == [20, 5]
    assert json.loads(await app.store.kv_get(STATE_KEY))["status"] == "done"


# ---- review fixes ----------------------------------------------------------------------------------------------


async def test_the_doctors_waiting_fixes_leave_dom_room_for_his_own_edits(make_app):
    app = doctor_app(make_app)
    for n in range(memory_doctor.MAX_FILED_PER_DAY):
        put(app.home, f"memory/projects/p{n}.md", f"- - Line number {n}\n")
    await app.memory_doctor.run()
    assert len(await doctor_rows(app)) == memory_doctor.MAX_FILED_PER_DAY > memory_edit.PENDING_LIMIT
    # The owner answers a question in words: Dom's own edit is not held back by the doctor's fixes.
    for n in range(memory_edit.PENDING_LIMIT):
        raw = await PROPOSE_MEMORY_EDIT_TOOL.handler(
            {"file": "private/USER.md", "op": "add", "text": f"Fact {n}", "reason": "The owner said so"}, _ctx(app))
        assert json.loads(raw)["status"] == "waiting for the owner's approval"
    # Dom's own limit still counts his own proposals.
    raw = await PROPOSE_MEMORY_EDIT_TOOL.handler(
        {"file": "private/USER.md", "op": "add", "text": "One more", "reason": "The owner said so"}, _ctx(app))
    assert raw.startswith(f"error: {memory_edit.PENDING_LIMIT} memory edit proposals already wait")


def test_a_handle_note_is_read_wherever_that_person_is():
    def line(rel, raw):
        return parse_lines(rel, raw)[0]

    user = line("private/USER.md", "- Likes tea")
    handle = line("memory/people/handle_sam_k.md", "- Likes tea")
    assert memory_doctor.reach(handle) == {"person:handle_sam_k"}
    assert not memory_doctor.covers(user, handle) and not memory_doctor.covers(handle, user)
    # A note the doctor does not know is never covered by a narrower line.
    odd = line("memory/odd.md", "- Likes tea")
    assert not memory_doctor.covers(user, odd)


async def test_a_handle_notes_copy_of_a_user_md_line_stays(make_app):
    app = doctor_app(make_app, DoctorJev())
    put(app.home, "private/USER.md", "- Likes green tea\n")
    put(app.home, "memory/people/handle_sam_k.md", "- Likes green tea\n")
    await app.memory_doctor.run()
    assert await doctor_rows(app) == []


async def test_a_run_without_jev_leaves_the_notes_for_jev_to_check_later(make_app):
    app = doctor_app(make_app)  # no Jev yet
    put(app.home, "private/USER.md", "## About Dom\n- can read photos\n")
    await app.memory_doctor.run()
    state = json.loads(await app.store.kv_get(STATE_KEY))
    assert state["status"] == "no-jev" and state["notes"] == {}
    app.dispatch.jev = DoctorJev(lines={"can read photos": "capability"})  # a config reload adds Jev
    await app.memory_doctor.run()
    (row,) = await doctor_rows(app)
    assert body(row)["new"] == "## About Dom\n"


async def test_a_tap_after_the_kept_line_changed_changes_nothing_and_closes_the_question(make_app):
    app = await asked_app(make_app)
    (card,) = question_cards(app)
    finding = int(card[3]["reply_markup"].inline_keyboard[0][0].callback_data.rsplit(":", 1)[1])
    changed = f"- Birthday is 14 Jul\n- Likes tea\n- {BIRTHDAY_B}\n"
    put(app.home, "private/USER.md", changed)
    outcome = await app.memory_doctor.answer(finding, "first", app.bot._next_id)
    assert outcome == "That line changed since I asked; nothing was changed."
    assert private(app).read("private/USER.md") == changed
    assert await app.proposals.pending() == [] and await app.proposals.settled() == []
    row = await app.store.doctor_finding(finding)
    assert row["status"] == "gone" and row["settled_at"]
    assert await app.memory_doctor.answer(finding, "second", app.bot._next_id) == "already handled"


def test_in_an_export_month_is_not_a_start_date():
    lines = parse_lines("private/USER.md", "- Trip to Japan in Sep 2026\n- As of Sep 2026 lives by the sea\n"
                                           "- Took on the choir since Sep 2026\n- Taken on Sep 2026 at the clinic\n")
    fixes = memory_doctor.stamp_fixes(lines, {(9, 2026)})
    assert sorted(fix.new for fix in fixes) == ["- Taken on at the clinic", "- Took on the choir"]


async def test_a_decided_fix_is_settled_and_its_text_forgotten_after_30_days(make_app):
    app = doctor_app(make_app)
    put(app.home, "private/NOTES.md", "- - Walks the dog\n")
    await app.memory_doctor.run()
    (row,) = await doctor_rows(app)
    await app.proposals.decide(row["id"], False, revision=SERVER)
    await app.memory_doctor.run()
    (finding,) = await app.store.doctor_findings(("rejected",))
    assert finding["settled_at"] and finding["line"] == "- - Walks the dog"
    app.dispatch.now.at = NOW + memory_doctor.TEXT_KEPT + timedelta(days=1)
    await app.memory_doctor.run()
    (finding,) = await app.store.doctor_findings(("rejected",))
    assert finding["line"] == "" and finding["reason"] == ""


async def test_the_out_of_date_question_shows_each_lines_age(make_app):
    line = "Moving desks next week"
    jev = DoctorJev()
    app = doctor_app(make_app, jev)
    put_dated(app.home, "private/NOTES.md", f"- {line}\n")
    await app.memory_doctor.run()
    app.dispatch.now.at = NOW + timedelta(days=30)
    await app.memory_doctor.run()
    (state,) = [state for state in jev.states if "Today is" in state]
    seen = json.loads(await app.store.kv_get(STATE_KEY))["seen"]
    (since,) = seen.values()  # the day the line was first seen (the note's date on the first run)
    assert f"<since>{since}</since>\n<text>{line}</text>" in state


async def test_a_note_that_cannot_be_read_now_is_asked_about_later_not_dropped(make_app, monkeypatch):
    jev = DoctorJev(pairs={frozenset({BIRTHDAY_A, BIRTHDAY_B}): "contradict"})
    app = doctor_app(make_app, jev)
    put(app.home, "private/USER.md", f"- {BIRTHDAY_A}\n- {BIRTHDAY_B}\n")
    await app.memory_doctor.run()
    await online_and_quiet(app)
    real = memory_doctor.read_regular_note

    def unreadable(home, rel):
        raise OSError("disk busy")

    monkeypatch.setattr(memory_doctor, "read_regular_note", unreadable)
    assert await app.memory_doctor.ask_due() is False
    (row,) = await app.store.doctor_findings(("question",))
    assert row["settled_at"] is None
    monkeypatch.setattr(memory_doctor, "read_regular_note", real)
    assert await app.memory_doctor.ask_due() is True


async def test_a_tap_when_the_note_cannot_be_read_leaves_the_question_open(make_app, monkeypatch):
    app = await asked_app(make_app)
    (card,) = question_cards(app)
    finding = int(card[3]["reply_markup"].inline_keyboard[0][0].callback_data.rsplit(":", 1)[1])
    real = memory_doctor.read_regular_note

    def unreadable(home, rel):
        raise OSError("disk busy")

    monkeypatch.setattr(memory_doctor, "read_regular_note", unreadable)
    assert await app.memory_doctor.answer(finding, "first", app.bot._next_id) == "That note can't be read now; try again."
    assert (await app.store.doctor_finding(finding))["status"] == "asked"
    monkeypatch.setattr(memory_doctor, "read_regular_note", real)
    assert await app.memory_doctor.answer(finding, "first", app.bot._next_id) == "Removed it from USER.md."


@pytest.mark.parametrize("error", [OSError("disk busy"), NoteUnreadable("Cannot check private/NOTES.md")])
async def test_a_fix_that_could_not_be_filed_now_is_filed_next_run(make_app, monkeypatch, error):
    app = doctor_app(make_app)
    put(app.home, "memory/projects/garden.md", "- - Waters the herbs\n")
    real = app.proposals.create

    async def failing(*args, **kwargs):
        raise error

    monkeypatch.setattr(app.proposals, "create", failing)
    await app.memory_doctor.run()
    assert await app.store.doctor_findings(("refused",)) == []
    monkeypatch.setattr(app.proposals, "create", real)
    await app.memory_doctor.run()
    assert len(await doctor_rows(app)) == 1


async def test_a_fix_the_proposal_rules_refuse_is_settled_as_refused(make_app, monkeypatch):
    app = doctor_app(make_app)
    put(app.home, "memory/projects/garden.md", "- - Waters the herbs\n")

    async def refusing(*args, **kwargs):
        raise ValueError("over limit")

    monkeypatch.setattr(app.proposals, "create", refusing)
    await app.memory_doctor.run()
    (row,) = await app.store.doctor_findings(("refused",))
    assert row["settled_at"]


async def test_fixes_past_the_days_cap_are_filed_the_next_day(make_app):
    app = doctor_app(make_app)
    for n in range(memory_doctor.MAX_FILED_PER_DAY + 3):
        put(app.home, f"memory/projects/p{n}.md", f"- - Line number {n}\n")
    await app.memory_doctor.run()
    for row in await doctor_rows(app):
        await app.proposals.decide(row["id"], True, revision=SERVER)
    app.dispatch.now.at = NOW + timedelta(days=1)
    await app.memory_doctor.run()
    assert len(await doctor_rows(app)) == 3


async def test_dom_cannot_share_a_place_project_or_goal_line_with_other_chats(make_app):
    app = doctor_app(make_app)
    put(app.home, "memory/places/the-cafe.md", "- Blue chairs by the water\n- Opens at 9 {any}\n")
    refused = [
        {"op": "add", "text": "Quiet on Mondays {any}"},
        {"op": "add", "text": "Quiet on Mondays {chat -100}"},
        {"op": "replace", "old": "- Blue chairs by the water", "text": "- Blue chairs by the water {any}"},
        {"op": "replace", "old": "- Blue chairs by the water", "text": "- Blue chairs by the water {chat -100}"},
    ]
    for args in refused:
        raw = await PROPOSE_MEMORY_EDIT_TOOL.handler(
            {"file": "memory/places/the-cafe.md", "reason": "Share it", **args}, _ctx(app))
        assert raw.startswith("error:") and "yours alone" in raw, args
    # Editing a line already shared keeps its tag, and an untagged line is fine.
    for args in ({"op": "replace", "old": "Opens at 9", "text": "Opens at 10"}, {"op": "add", "text": "Quiet on Mondays"}):
        raw = await PROPOSE_MEMORY_EDIT_TOOL.handler(
            {"file": "memory/places/the-cafe.md", "reason": "Update", **args}, _ctx(app))
        assert json.loads(raw)["status"] == "waiting for the owner's approval", args


# ---- jokes and digs saved as facts -------------------------------------------------------------------------------

JOKE = "Sam is banned from every kitchen for crimes against toast"
DRESSED = "Robin, world champion of being late, works the night shift at the bakery"
PLAIN = "Robin works the night shift at the bakery"
CHAT_NOTE = "memory/chats/-100123.md"


async def test_a_joke_saved_as_a_fact_is_offered_for_removal_and_the_note_is_untouched(make_app):
    jev = DoctorJev(jokes={JOKE: "bit"})
    app = doctor_app(make_app, jev)
    note = f"- {JOKE} {{any}}\n- Plays badminton on Fridays\n"
    put(app.home, CHAT_NOTE, note)
    await app.memory_doctor.run()
    (row,) = await doctor_rows(app)
    assert body(row)["new"] == "- Plays badminton on Fridays\n" and "joke or dig" in body(row)["reason"]
    assert app.home.read(CHAT_NOTE) == note  # offered, never done
    assert await app.proposals.decide(row["id"], True, revision=SERVER) == "Approved"
    assert JOKE not in app.home.read(CHAT_NOTE)
    assert JOKE in app.home.read(CHAT_NOTE.replace(".md", ".former.md"))


async def test_a_fact_inside_a_joke_is_offered_for_removal_with_a_card_that_says_what_it_may_hold(make_app, monkeypatch):
    app = doctor_app(make_app, DoctorJev(jokes={DRESSED: "fact_in_bit"}))

    async def never(system, user):
        raise AssertionError("no model words the fact: the owner says what to keep")

    monkeypatch.setattr(app.memory_import, "ask", never)
    put(app.home, CHAT_NOTE, f"- {DRESSED} {{chat -100123}}\n- Plays badminton on Fridays\n")
    await app.memory_doctor.run()
    (row,) = await doctor_rows(app)
    assert body(row)["new"] == "- Plays badminton on Fridays\n"
    assert "may be a real fact" in body(row)["reason"] and "tell me in DM what to keep" in body(row)["reason"]
    assert DRESSED in app.home.read(CHAT_NOTE)  # offered, never done


async def test_state_an_older_build_kept_for_plain_wordings_is_ignored(make_app):
    app = doctor_app(make_app, DoctorJev(jokes={DRESSED: "fact_in_bit"}))
    put(app.home, CHAT_NOTE, f"- {DRESSED}\n")
    await app.store.kv_set(STATE_KEY, json.dumps({"reworded": {"somehash": "Robin works at the bakery"}}))
    await app.memory_doctor.run()
    (row,) = await doctor_rows(app)
    assert body(row)["new"] == ""


async def test_without_jev_no_line_is_flagged_as_a_joke(make_app):
    app = doctor_app(make_app)
    put(app.home, CHAT_NOTE, f"- {JOKE}\n- {DRESSED}\n- running joke: Sam and the toaster, lol\n")
    await app.memory_doctor.run()
    assert await doctor_rows(app) == []


async def test_an_unsure_jev_flags_nothing(make_app):
    class Unsure(DoctorJev):
        async def decide(self, state, questions):
            return {key: {**answer, "confidence": 0.5}
                    for key, answer in (await super().decide(state, questions)).items()}

    app = doctor_app(make_app, Unsure(jokes={JOKE: "bit"}))
    put(app.home, CHAT_NOTE, f"- {JOKE}\n")
    await app.memory_doctor.run()
    assert await doctor_rows(app) == []


async def test_notes_checked_before_get_the_joke_check_and_a_rejected_fix_stays_rejected(make_app):
    jev = DoctorJev(jokes={JOKE: "bit"})
    app = doctor_app(make_app, jev)
    note = f"- {JOKE}\n"
    put(app.home, CHAT_NOTE, note)
    await app.store.kv_set(STATE_KEY, json.dumps({"notes": {CHAT_NOTE: memory_doctor.content_version(note)}}))
    await app.memory_doctor.run()
    (row,) = await doctor_rows(app)
    await app.proposals.decide(row["id"], False, revision=SERVER)
    jev.jokes_asked.clear()
    await app.memory_doctor.run()
    assert await doctor_rows(app) == [] and jev.jokes_asked == []  # judged once, and never proposed again


async def test_a_core_memory_is_never_judged_for_jokes(make_app):
    jev = DoctorJev(jokes={JOKE: "bit"})
    app = doctor_app(make_app, jev)
    put(app.home, "private/USER.md", f"- {JOKE} {{core owner 2026-11-01: kept}}\n")
    await app.memory_doctor.run()
    assert jev.jokes_asked == [] and await doctor_rows(app) == []


async def test_no_question_is_asked_about_a_line_that_is_a_joke(make_app):
    jev = DoctorJev(pairs={frozenset({BIRTHDAY_A, BIRTHDAY_B}): "contradict"}, jokes={BIRTHDAY_B: "bit"})
    app = doctor_app(make_app, jev)
    put(app.home, "private/USER.md", f"- {BIRTHDAY_A}\n- {BIRTHDAY_B}\n")
    counts = await app.memory_doctor.run()
    assert counts["questions"] == 0 and len(await doctor_rows(app)) == 1


async def test_a_question_about_a_line_whose_joke_card_was_rejected_is_still_asked(make_app):
    jev = DoctorJev(pairs={frozenset({BIRTHDAY_A, BIRTHDAY_B}): "contradict"}, jokes={BIRTHDAY_B: "bit"})
    app = doctor_app(make_app, jev)
    put(app.home, "private/USER.md", f"- {BIRTHDAY_A}\n- {BIRTHDAY_B}\n")
    assert (await app.memory_doctor.run())["questions"] == 0  # waits while the joke card is open
    (row,) = await doctor_rows(app)
    await app.proposals.decide(row["id"], False, revision=SERVER)  # the owner keeps the line
    assert (await app.memory_doctor.run())["questions"] == 1
    assert await doctor_rows(app) == []


@pytest.mark.parametrize("jokes, removed", [({DRESSED: "bit"}, DRESSED), ({}, PLAIN)])
async def test_a_joke_never_covers_a_real_line(make_app, jokes, removed):
    jev = DoctorJev(pairs={frozenset({DRESSED, PLAIN}): f"holds:{DRESSED}"}, jokes=jokes)
    app = doctor_app(make_app, jev)
    put(app.home, CHAT_NOTE, f"- {DRESSED}\n- {PLAIN}\n")
    await app.memory_doctor.run()
    (row,) = await doctor_rows(app)  # as a copy, the plain line would go: not when the line that covers it is a joke
    assert body(row)["new"] == f"- {PLAIN if removed == DRESSED else DRESSED}\n"
