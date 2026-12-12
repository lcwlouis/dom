"""Memory edits and the memory doctor with layered memory on (MEM1): the doctor reads the facts Dom uses, its fixes and
Dom's own `propose_memory_edit` cards name a fact, and the owner's Approve changes that fact through the engine, so a
removed fact is gone from the prompt and search, after a restart too. Note edits waiting from before the move are
closed as moved, never applied to the frozen notes."""

import json

from dom.memory import db, engine, service
from dom.memory import prompt as layered_prompt
from dom.memory_checkup import MEMORY_CHECKUP_TOOL
from dom.memory_edit import CHAT_SOURCE, PROPOSE_MEMORY_EDIT_TOOL
from dom.telegram.handlers import handle_callback
from dom.review import SERVER
from test_memory_doctor import DoctorJev, body, doctor_app, doctor_rows, online_and_quiet, private, question_cards
from test_memory_edit import _ctx
from test_owner_controls import callback
from test_traits import put
from tghelpers import FRIEND, OWNER, tg

CAPABILITY = "can read photos and short videos"
USER_MD = f"# Me\n- Likes green tea\n- Walks the dog daily\n## About Dom\n- {CAPABILITY}\n"


async def layered(app):
    """Layered memory switched on, the notes moved on its first start (as `dom.cli` does)."""
    app.config = app.config.model_copy(update={"memory": app.config.memory.model_copy(update={"layered": True})})
    await service.start(app)
    assert await service.ready(app)
    return app


def facts(app, *, statuses=("current",)):
    return {f["text"]: f for f in db.facts(app.store._conn, statuses=statuses)}


def owner_prompt(app) -> str:
    views = layered_prompt.render(app.store._conn, OWNER, "owner_dm", OWNER, [OWNER])
    return "\n".join([views.shared, *views.notes.values()])


async def searched(app, words, *, refresh=True):
    if refresh:
        await app.knowledge.refresh()
    return [hit.text for hit in await app.knowledge.search(words, requester_chat_id=OWNER, owner=True)]


# ---- the doctor, end to end ---------------------------------------------------------------------------------------


async def test_an_approved_doctor_fix_takes_the_fact_out_of_the_prompt_and_search_for_good(make_app):
    jev = DoctorJev(lines={CAPABILITY: "capability"})
    app = doctor_app(make_app, jev)
    put(app.home, "private/USER.md", USER_MD)
    await layered(app)
    assert CAPABILITY in owner_prompt(app) and await searched(app, "photos")

    counts = await app.memory_doctor.run()
    (row,) = await doctor_rows(app)
    card = body(row)
    assert counts["filed"] == 1 and card["op"] == "retire" and card["fact"] == facts(app)[CAPABILITY]["id"]
    assert card["file"] == "Your page" and card["old"] == CAPABILITY and card["new"] == ""
    assert "capability sheet" in card["reason"]
    assert any("<heading>About Dom</heading>" in state for state in jev.states)  # the note's heading came along
    assert private(app).read("private/USER.md") == USER_MD  # the frozen notes are never the doctor's to change
    (notice,) = [call for call in app.bot.of("send", OWNER) if "Memory check" in call[2]]
    assert "Your page: 1" in notice[2]

    assert await app.proposals.decide(row["id"], True, revision=SERVER) == "Approved"
    gone = facts(app, statuses=db.STATUSES)[CAPABILITY]
    assert (gone["status"], gone["layer"]) == ("past", "cold")  # out of use, kept in Archive only with its History
    assert CAPABILITY not in owner_prompt(app) and "Likes green tea" in owner_prompt(app)
    assert not await searched(app, "photos", refresh=False)  # at once, before the index catches up
    assert not await searched(app, "photos")
    unit = app.store._conn.execute(
        "SELECT u.actor, e.op FROM memory_events e JOIN memory_change_units u ON u.id = e.unit_id WHERE e.fact_id = ? "
        "ORDER BY e.id DESC LIMIT 1", (gone["id"],)).fetchone()
    assert tuple(unit) == ("owner", "remove")  # the owner's own change, which Recent changes can undo

    await service.start(app)  # a restart: the catch-up from the old notes never brings it back
    assert CAPABILITY not in facts(app) and CAPABILITY not in owner_prompt(app)


async def test_a_copy_merges_into_the_fact_that_says_it_all(make_app):
    first, second = "Keeps three ferrets named after composers", "Has three ferrets, each named after a composer"
    jev = DoctorJev(pairs={frozenset({first, second}): f"holds:{second}"})
    app = doctor_app(make_app, jev)
    put(app.home, "private/USER.md", f"- {first}\n- {second}\n")
    await layered(app)
    await app.memory_doctor.run()
    (row,) = await doctor_rows(app)
    kept, copy = facts(app)[second], facts(app)[first]
    assert (body(row)["op"], body(row)["fact"], body(row)["into"]) == ("merge", copy["id"], kept["id"])
    assert await app.proposals.decide(row["id"], True, revision=SERVER) == "Approved"
    merged = facts(app, statuses=db.STATUSES)[first]
    assert merged["status"] == "replaced" and merged["superseded_by_fact_id"] == kept["id"]
    assert first not in owner_prompt(app) and second in owner_prompt(app)


async def test_a_plan_whose_day_passed_moves_to_the_past(make_app):
    plan = "Trip to Lisbon on 3 May 2026 for the conference"
    app = doctor_app(make_app, DoctorJev(expired={plan}))
    put(app.home, "private/NOTES.md", f"- {plan}\n- Likes tea\n")
    await layered(app)
    await app.memory_doctor.run()
    (row,) = await doctor_rows(app)
    assert body(row)["op"] == "age_out"
    assert await app.proposals.decide(row["id"], True, revision=SERVER) == "Approved"
    assert facts(app, statuses=db.STATUSES)[plan]["status"] == "past" and plan not in owner_prompt(app)


async def test_a_card_on_a_fact_that_changed_since_is_closed_not_applied(make_app):
    app = doctor_app(make_app, DoctorJev(lines={CAPABILITY: "capability"}))
    put(app.home, "private/USER.md", USER_MD)
    await layered(app)
    await app.memory_doctor.run()
    (row,) = await doctor_rows(app)
    fact = facts(app)[CAPABILITY]["id"]
    app.store._conn.execute("UPDATE memory_facts SET text = 'Sees photos now', content_hash = 'x' WHERE id = ?", (fact,))
    assert await app.proposals.close_stale() == [row["id"]]  # never listed (the dashboard closes it first): it could only fail
    assert (await app.proposals.settled())[0]["status"] == "expired"
    assert facts(app)["Sees photos now"]["status"] == "current"


async def test_the_doctor_files_one_card_per_fact_and_never_a_second(make_app):
    app = doctor_app(make_app, DoctorJev(lines={CAPABILITY: "capability"}))
    put(app.home, "private/USER.md", USER_MD)
    await layered(app)
    await app.memory_doctor.run()
    await app.memory_doctor.run()
    assert len(await doctor_rows(app)) == 1


# ---- contradictions -----------------------------------------------------------------------------------------------

BIRTHDAY_A, BIRTHDAY_B = "Birthday is 13 Jul", "Birthday in Sep"


async def test_a_contradiction_between_facts_is_asked_and_a_tap_retires_the_wrong_one(make_app):
    app = doctor_app(make_app, DoctorJev(pairs={frozenset({BIRTHDAY_A, BIRTHDAY_B}): "contradict"}))
    put(app.home, "private/USER.md", f"- {BIRTHDAY_A}\n- Likes tea\n- {BIRTHDAY_B}\n")
    await layered(app)
    assert (await app.memory_doctor.run())["questions"] == 1
    await online_and_quiet(app)
    assert await app.memory_doctor.ask_due() is True
    (card,) = question_cards(app)
    assert f"1. {BIRTHDAY_A} (Your page)" in card[2] and f"2. {BIRTHDAY_B} (Your page)" in card[2]
    finding = card[3]["reply_markup"].inline_keyboard[0][0].callback_data.rsplit(":", 1)[1]
    message = tg(chat_id=OWNER, sender=OWNER, msg_id=app.bot._next_id)
    await handle_callback(app, callback(app, OWNER, f"mdoc:first:{finding}", message))
    assert facts(app, statuses=db.STATUSES)[BIRTHDAY_B]["status"] == "past"
    assert BIRTHDAY_A in owner_prompt(app) and BIRTHDAY_B not in owner_prompt(app)
    assert (await app.proposals.settled())[0]["status"] == "approved"


async def test_a_question_whose_fact_moved_to_archive_only_closes_as_gone(make_app):
    """A fact moved to Archive only since the question is out of Dom's sight: the answer changes nothing."""
    app = doctor_app(make_app, DoctorJev(pairs={frozenset({BIRTHDAY_A, BIRTHDAY_B}): "contradict"}))
    put(app.home, "private/USER.md", f"- {BIRTHDAY_A}\n- Likes tea\n- {BIRTHDAY_B}\n")
    await layered(app)
    assert (await app.memory_doctor.run())["questions"] == 1
    await online_and_quiet(app)
    assert await app.memory_doctor.ask_due() is True
    (card,) = question_cards(app)
    finding = int(card[3]["reply_markup"].inline_keyboard[0][0].callback_data.rsplit(":", 1)[1])
    with app.store._tx() as conn:
        engine.open_unit(conn, "owner", "Moved").set_layer(facts(app)[BIRTHDAY_A]["id"], "cold", reason="archived")
    answer = await app.memory_doctor.answer(finding, "first", app.bot._next_id)
    assert "nothing was changed" in answer
    assert (await app.store.doctor_finding(finding))["status"] == "gone"
    assert facts(app)[BIRTHDAY_B]["status"] == "current"


async def test_a_question_about_note_lines_from_before_the_move_is_closed(make_app):
    app = doctor_app(make_app, DoctorJev(pairs={frozenset({BIRTHDAY_A, BIRTHDAY_B}): "contradict"}))
    put(app.home, "private/USER.md", f"- {BIRTHDAY_A}\n- Likes tea\n- {BIRTHDAY_B}\n")
    await app.memory_doctor.run()  # notes mode: the question is about two note lines
    await online_and_quiet(app)
    assert await app.memory_doctor.ask_due() is True
    (card,) = question_cards(app)
    finding = int(card[3]["reply_markup"].inline_keyboard[0][0].callback_data.rsplit(":", 1)[1])
    await layered(app)
    answer = await app.memory_doctor.answer(finding, "first", app.bot._next_id)
    assert "moved to layered memory" in answer
    assert (await app.store.doctor_finding(finding))["status"] == "gone"
    assert private(app).read("private/USER.md").count("Birthday") == 2  # the frozen note is left alone
    assert BIRTHDAY_B in owner_prompt(app)


# ---- cards waiting from before the move ---------------------------------------------------------------------------


async def test_note_edits_waiting_from_before_the_move_are_closed_as_moved(make_app):
    app = doctor_app(make_app)
    put(app.home, "private/USER.md", "- Likes tea\n- - Walks the dog\n")
    await app.memory_doctor.run()  # notes mode: a note edit to USER.md
    ctx = _ctx(app)
    own = json.loads(await PROPOSE_MEMORY_EDIT_TOOL.handler(
        {"file": "private/USER.md", "op": "replace", "old": "tea", "text": "coffee", "reason": "He switched"}, ctx))
    journal = json.loads(await PROPOSE_MEMORY_EDIT_TOOL.handler(
        {"file": "private/JOURNAL.md", "op": "add", "text": "A quiet day.", "reason": "Journal"}, ctx))
    assert "id" in own and "id" in journal
    before = {row["id"]: row for row in await app.proposals.pending()}
    assert len(before) == 3
    await layered(app)

    (left,) = await app.proposals.pending()  # the journal is still a note: its edit still waits
    assert body(left)["file"] == "private/JOURNAL.md"
    statuses = await app.store.proposal_statuses(list(before))
    assert sorted(statuses.values()) == ["moved", "moved", "pending"]
    events = [row[0] for row in app.store._conn.execute("SELECT text FROM messages WHERE role = 'event'")]
    assert sum("the note moved to layered memory" in text for text in events) == 2
    assert private(app).read("private/USER.md") == "- Likes tea\n- - Walks the dog\n"
    assert await app.proposals.decide(left["id"], True, revision=SERVER) == "Approved"


async def test_approving_a_note_edit_after_the_move_closes_it_and_changes_nothing(make_app, monkeypatch):
    app = doctor_app(make_app)
    put(app.home, "private/USER.md", "- Likes tea\n")
    ctx = _ctx(app)
    json.loads(await PROPOSE_MEMORY_EDIT_TOOL.handler(
        {"file": "private/USER.md", "op": "replace", "old": "tea", "text": "coffee", "reason": "He switched"}, ctx))
    (row,) = await app.proposals.pending()

    async def kept() -> list[int]:  # the start-up close didn't reach it (a card tapped before it ran)
        return []

    monkeypatch.setattr(app.proposals, "close_stale", kept)
    await layered(app)
    outcome = await app.proposals.decide(row["id"], True, revision=SERVER)
    assert outcome.startswith("Closed, not applied") and "layered memory" in outcome
    assert private(app).read("private/USER.md") == "- Likes tea\n"
    assert "Likes tea" in facts(app) and "Likes coffee" not in facts(app)


# ---- Dom's own edits ----------------------------------------------------------------------------------------------


async def propose(app, **args):
    return await PROPOSE_MEMORY_EDIT_TOOL.handler({"reason": "He told me", **args}, _ctx(app))


async def test_doms_own_edits_change_facts(make_app):
    app = doctor_app(make_app)
    put(app.home, "private/USER.md", "- Likes green tea\n- Walks the dog daily\n")
    put(app.home, "memory/people/%d.md" % FRIEND, "- Plays the cello {any}\n")
    await layered(app)

    answer = json.loads(await propose(app, file="private/USER.md", op="replace", old="green tea", text="black coffee"))
    assert answer["status"] == "waiting for the owner's approval"
    remove = json.loads(await propose(app, file="private/USER.md", op="remove", old="Walks the dog"))
    add = json.loads(await propose(app, file="private/USER.md", op="add", text="Allergic to peanuts"))
    assert "id" in remove and "id" in add
    rows = {body(row)["op"]: row for row in await app.proposals.pending()}
    assert set(rows) == {"correct", "retire", "add"}
    assert body(rows["correct"])["new"] == "Likes black coffee"
    assert all(row["source"] == CHAT_SOURCE for row in rows.values())
    for row in rows.values():
        assert await app.proposals.decide(row["id"], True, revision=SERVER) == "Approved"
    now = facts(app)
    assert "Likes black coffee" in now and "Likes green tea" not in now and "Walks the dog daily" not in now
    assert now["Allergic to peanuts"]["about_entity_id"] == db.owner_entity(app.store._conn, OWNER)
    assert now["Allergic to peanuts"]["confirmed_by_owner"] == 1
    text = owner_prompt(app)
    assert "Likes black coffee" in text and "green tea" not in text and "Walks the dog" not in text
    assert private(app).read("private/USER.md") == "- Likes green tea\n- Walks the dog daily\n"
    await service.start(app)  # a restart brings none of the old wordings back
    assert "Likes green tea" not in facts(app) and "Walks the dog daily" not in facts(app)


async def test_a_second_edit_to_one_fact_replaces_the_waiting_card(make_app):
    app = doctor_app(make_app)
    put(app.home, "private/USER.md", "- Likes green tea\n")
    await layered(app)
    await propose(app, file="private/USER.md", op="replace", old="green", text="black")
    answer = json.loads(await propose(app, file="private/USER.md", op="replace", old="green tea", text="oolong"))
    assert len(answer["replaced"]) == 1
    (row,) = await app.proposals.pending()
    assert body(row)["new"] == "Likes oolong"


async def test_a_copy_in_archive_only_is_not_a_second_match(make_app):
    """Dom reads Always in mind and Recalled when needed: words he quotes from there match the fact he saw, not an old
    copy kept in Archive only, and a card can't be made on an archived fact."""
    app = doctor_app(make_app)
    put(app.home, "private/USER.md", "- Likes green tea\n")
    await layered(app)
    with app.store._tx() as conn:
        unit = engine.open_unit(conn, "owner", "seed")
        old = unit.add(db.owner_entity(conn, OWNER), "Likes green tea in the morning", voice="said", source_kind="owner",
                       layer="cold")
    answer = json.loads(await propose(app, file="private/USER.md", op="remove", old="green tea"))
    assert "id" in answer
    assert body((await app.proposals.pending())[0])["fact"] == facts(app)["Likes green tea"]["id"]
    assert "error:" in await propose(app, file="private/USER.md", op="remove", old="green", fact=old)


async def test_an_edit_whose_words_are_in_several_facts_asks_for_more(make_app):
    app = doctor_app(make_app)
    put(app.home, "private/USER.md", "- Likes green tea\n- Grows green beans\n")
    await layered(app)
    answer = await propose(app, file="private/USER.md", op="remove", old="green")
    assert answer.startswith("error:") and "found 2" in answer
    fact = facts(app)["Grows green beans"]["id"]
    assert "id" in json.loads(await propose(app, file="private/USER.md", op="remove", old="green", fact=fact))
    assert "error:" in await propose(app, file="private/USER.md", op="set", text="- all new")


async def test_a_shared_fact_never_takes_in_words_only_the_owners_dm_sees(make_app):
    app = doctor_app(make_app)
    put(app.home, "private/USER.md", "- Salary is ninety thousand a year\n")
    put(app.home, "memory/MEMORY.md", "- The climbing group meets on Thursdays {any}\n")
    await layered(app)
    answer = await propose(app, file="memory/MEMORY.md", op="replace", old="on Thursdays",
                           text="on Thursdays; salary is ninety thousand a year")
    assert answer.startswith("error:") and "only your DM" in answer


async def test_with_layered_memory_off_a_fact_edit_is_refused(make_app):
    app = doctor_app(make_app)
    put(app.home, "private/USER.md", "- Likes tea\n")
    answer = await propose(app, file="private/USER.md", op="remove", old="tea", fact=1)
    assert answer.startswith("error:") and "layered memory is off" in answer


# ---- the check-up -------------------------------------------------------------------------------------------------


async def test_the_checkup_shows_facts_with_their_ids(make_app):
    app = doctor_app(make_app, DoctorJev(jokes={"Thinks he is the best driver in town": "bit"}))
    put(app.home, "private/USER.md", "- Thinks he is the best driver in town\n- Likes tea\n")
    await layered(app)
    answer = json.loads(await MEMORY_CHECKUP_TOOL.handler({"about": "driver"}, _ctx(app)))
    (entry,) = [e for e in answer["note_lines"] if "driver" in e["line"]]
    assert entry["page"] == "Your page" and entry["fact"] == facts(app)[entry["line"]]["id"]
    assert any("joke" in check for check in entry["checks"])
    assert "id" in json.loads(await propose(app, file="private/USER.md", op="remove", old="x", fact=entry["fact"]))
