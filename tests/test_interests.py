"""Dom's interests note (#211, slice 2): it grows only from his own stream (his reading, the approved groups and his
journal), every line names its source, only the nightly journal writes it, and the owner may only read and Remove."""

import json
import sqlite3
from datetime import date, timedelta

import pytest

from dom import interests, reflection
from dom.memory_edit import resolve_note_path
from dom.store.store import MIGRATIONS, MIGRATIONS_DIR, TARGET_VERSION, migrate_database
from test_reflection import PUBLIC, finished_reading, record
from test_selfwork import TopicJev
from test_traits import put
from tghelpers import GROUP, OWNER

DAY = "2026-01-01"  # the journal's day at the test clock's noon


def answer(**changes):
    return json.dumps({**PUBLIC, "interests": changes})


def note(*, into=(), opinions=(), moved=()):
    """A note as the journal writes it."""
    return "\n".join([
        "# What Dom's into", "", "## Into lately", *into, "", "## Opinions", *opinions, "", "## Moved on", *moved, "",
    ])


def journal_app(make_app, jev=None):
    app = make_app()
    app.dispatch.jev = jev if jev is not None else TopicJev()
    return app


async def night(app, *replies):
    app.script.contents.extend(replies)
    await reflection.run(app)


async def test_the_journal_writes_sourced_interests_and_drops_any_it_cannot_source(make_app):
    app = journal_app(make_app)
    put(app.home, "memory/INTERESTS.md", note())  # not the first night: no past reading is offered
    ports = await finished_reading(app, "Read how ports schedule ships", "Ports book berths by tide.")
    await night(app, answer(
        into=[
            {"topic": "How ports schedule ships", "from": f"reading:{ports['public_id']}"},
            {"topic": "tide tables", "from": "journal"},
            {"topic": "jazz piano", "from": "group"},  # no group talked today
            {"topic": "knots", "from": "reading:s000000000000000"},  # not a reading he was shown
            {"topic": "bread", "from": "owner"},
            {"topic": "a (sneaky) topic", "from": "journal"},
        ],
        opinions=[{"text": "thinks tide tables are underrated as design", "from": "journal"}],
    ))
    assert app.home.read(interests.REL) == note(
        into=[
            f"- How ports schedule ships (since {DAY}, last {DAY}, reading:{ports['public_id']})",
            f"- tide tables (since {DAY}, last {DAY}, journal:{DAY})",
        ],
        opinions=[f"- thinks tide tables are underrated as design ({DAY}, journal:{DAY})"],
    )
    request = app.script.requests[0]["messages"]
    assert f"[reading:{ports['public_id']}]" in request[1]["content"] and '"interests"' in request[0]["content"]


async def test_a_topic_from_the_groups_counts(make_app):
    app = journal_app(make_app)
    put(app.home, "memory/INTERESTS.md", note())
    await app.store.set_chat_auth_status(GROUP, "approved", title="Weekend Crew")
    await record(app, "anyone else into heat pumps lately?")
    await night(app, answer(into=[{"topic": "heat pumps", "from": "group"}]))
    assert f"- heat pumps (since {DAY}, last {DAY}, chat:group)" in app.home.read(interests.REL)


async def test_a_goal_night_stays_out_of_the_journal_and_the_interests(make_app):
    """#211 decision A: a night spent on the owner's goals was his topic, not Dom's stream."""
    app = journal_app(make_app)
    put(app.home, "memory/INTERESTS.md", note())
    goal = await finished_reading(app, "Compare running shoes", "GOAL-RESULT about cushioning.", origin="owner")
    await night(app, answer(into=[{"topic": "running shoes", "from": f"reading:{goal['public_id']}"}]))
    assert "GOAL-RESULT" not in str(app.script.requests) and goal["public_id"] not in str(app.script.requests)
    assert app.home.read(interests.REL) == note()


async def test_you_should_get_into_knitting_never_becomes_an_interest(make_app):
    """#211 decision C and the amendment's Dev check: a direct ask is a seed, and nothing is written."""
    jev = TopicJev(asked=("knitting",))
    app = journal_app(make_app, jev)
    put(app.home, "memory/INTERESTS.md", note())
    await record(app, "you should get into knitting", OWNER, delta=timedelta(days=3))
    await night(app, answer(into=[{"topic": "knitting", "from": "journal"}, {"topic": "tide tables", "from": "journal"}]))
    sheet = app.home.read(interests.REL)
    assert "knitting" not in sheet and "- tide tables" in sheet
    [lines] = jev.lines  # one decisions call for the night's new lines
    assert lines == ["knitting", "tide tables"]
    assert "you should get into knitting" in jev.states[0].split("<owner_chat>")[1].split("</owner_chat>")[0]


@pytest.mark.parametrize("jev", [None, TopicJev(down=True), TopicJev(private=("tide",)), TopicJev(steers=("tide",))])
async def test_a_new_line_jev_does_not_clear_is_never_written(make_app, jev):
    app = make_app()
    app.dispatch.jev = jev
    put(app.home, "memory/INTERESTS.md", note())
    await night(app, answer(into=[{"topic": "tide tables", "from": "journal"}]))
    assert app.home.read(interests.REL) == note()


async def test_a_line_that_names_someone_dom_knows_is_never_written(make_app):
    app = journal_app(make_app)
    put(app.home, "memory/INTERESTS.md", note())
    await app.store.resolve_person(777, "quill_handle", "Quillon Marsh")
    await night(app, answer(into=[{"topic": "pottery with quillon", "from": "journal"}]))
    assert app.home.read(interests.REL) == note()


async def test_touching_an_interest_moves_its_date_and_moving_on_needs_no_check(make_app):
    old = "2025-12-20"
    app = journal_app(make_app, TopicJev(down=True))  # neither needs a new line cleared
    put(app.home, "memory/INTERESTS.md", note(into=[
        f"- tide tables (since {old}, last {old}, journal:{old})",
        f"- ferries (since {old}, last {old}, chat:group)",
    ]))
    await night(app, answer(into=[{"topic": "Tide tables", "from": "journal"}], moved_on=["ferries"]))
    assert app.home.read(interests.REL) == note(
        into=[f"- tide tables (since {old}, last {DAY}, journal:{old})"],
        moved=["- ferries (2026-01, chat:group)"],
    )


def test_untouched_interests_fade_after_three_weeks_and_the_sections_keep_their_caps(tmp_path):
    today = date(2026, 2, 12)
    sheet = interests.parse(note(
        into=[f"- topic {n} (since 2026-01-0{n}, last 2026-01-{n + 20}, journal:2026-01-0{n})" for n in range(1, 8)],
        opinions=[f"- view {n} (2026-01-{n + 10}, journal:2026-01-{n + 10})" for n in range(1, 10)],
        moved=[f"- gone {n} ({2010 + n}-01, chat:group)" for n in range(1, 15)],
    ))
    interests.settle(sheet, today)
    # topic 1 was untouched for 22 days and faded; then topic 2, the least recently touched, made room for five
    assert [line.text for line in sheet.into] == [f"topic {n}" for n in range(3, 8)]
    assert [line.text for line in sheet.opinions] == [f"view {n}" for n in range(2, 10)]
    assert [line.text for line in sheet.moved] == [*(f"gone {n}" for n in range(2, 15)), "topic 1", "topic 2"]
    assert sheet.moved[-2:] == [
        interests.Line("topic 1", "journal:2026-01-01", date(2026, 2, 1)),
        interests.Line("topic 2", "journal:2026-01-02", date(2026, 2, 1)),
    ]
    assert interests.parse(interests.render(sheet)) == sheet


def test_a_line_without_an_allowed_source_is_dropped_on_the_next_write():
    sheet = interests.parse(note(
        into=["- jazz (since 2026-01-01, last 2026-01-01, owner)", "- bread", "- ok (since 2026-01-01, last 2026-01-01, chat:group)"],
        moved=["- tea (2026-01, removed)"],
    ))
    assert [line.text for line in sheet.into] == ["ok"] and [line.text for line in sheet.moved] == ["tea"]


async def test_removed_lines_go_to_moved_on_and_never_come_back(make_app):
    app = journal_app(make_app)
    put(app.home, "memory/INTERESTS.md", note(
        into=[f"- tide tables (since {DAY}, last {DAY}, journal:{DAY})"],
        opinions=[f"- thinks ferries beat bridges ({DAY}, chat:group)"],
    ))
    assert await interests.remove(app, f"- tide tables (since {DAY}, last {DAY}, journal:{DAY})", date(2026, 1, 1))
    assert await interests.remove(app, f"- thinks ferries beat bridges ({DAY}, chat:group)", date(2026, 1, 1))
    assert not await interests.remove(app, "- not there", date(2026, 1, 1))
    assert app.home.read(interests.REL) == note(
        moved=["- tide tables (2026-01, removed)", "- thinks ferries beat bridges (2026-01, removed)"],
    )
    assert await interests.remove(app, "- tide tables (2026-01, removed)", date(2026, 1, 1))  # gone from the note too
    await night(app, answer(
        into=[{"topic": "tide tables", "from": "journal"}, {"topic": "Tide tables of Europe", "from": "journal"}],
        opinions=[{"text": "thinks ferries beat bridges", "from": "journal"}],
    ))
    assert app.home.read(interests.REL) == note(moved=["- thinks ferries beat bridges (2026-01, removed)"])


async def test_a_removed_long_opinion_stays_listed_in_moved_on(make_app):
    app = journal_app(make_app)
    view = "thinks ferries are better than bridges for short hops across a city river"  # past a topic's 60 characters
    put(app.home, "memory/INTERESTS.md", note(opinions=[f"- {view} ({DAY}, chat:group)"]))
    assert await interests.remove(app, f"- {view} ({DAY}, chat:group)", date(2026, 1, 1))
    assert interests.shown(app.home.scoped(allow_private=False)) == ["## Moved on", f"- {view} (2026-01, removed)"]


async def test_the_first_interests_come_from_his_own_past_reading(make_app):
    """#211 decision B: no note yet, so the journal sees his own earlier reading (never a goal night's) and may take
    interests from it, each held to the same check. After that night the note exists and the offer is gone."""
    app = journal_app(make_app)
    ships = await finished_reading(app, "Read how ports schedule ships", "Ports book berths by tide.", ago=timedelta(days=9))
    await finished_reading(app, "Compare running shoes", "GOAL-RESULT.", ago=timedelta(days=8), origin="owner")
    await finished_reading(app, "Read about knee surgery", "SENSITIVE-RESULT.", ago=timedelta(days=7))
    await night(app, answer(into=[{"topic": "port scheduling", "from": f"reading:{ships['public_id']}"}]))
    content = app.script.requests[0]["messages"][1]["content"]
    past = content.split("<your_past_reading>\n")[1].split("\n</your_past_reading>")[0]
    assert f"[reading:{ships['public_id']}] Read how ports schedule ships" in past
    assert "GOAL-RESULT" not in content and "SENSITIVE-RESULT" not in content and "<last_night_reading>" not in content
    assert app.home.read(interests.REL) == note(
        into=[f"- port scheduling (since {DAY}, last {DAY}, reading:{ships['public_id']})"],
    )
    app.dispatch.now.at += timedelta(days=1)
    await night(app, json.dumps(PUBLIC))
    assert "<your_past_reading>" not in str(app.script.requests[-1])


async def test_with_no_past_reading_the_note_starts_empty(make_app):
    app = journal_app(make_app)
    await night(app, json.dumps(PUBLIC))
    assert "<your_past_reading>" not in str(app.script.requests) and app.home.read(interests.REL) == note()


async def test_the_journal_and_own_work_see_his_interests(make_app):
    app = journal_app(make_app)
    put(app.home, "memory/INTERESTS.md", note(
        into=[f"- tide tables (since {DAY}, last {DAY}, journal:{DAY})"],
        opinions=[f"- thinks ferries beat bridges ({DAY}, chat:group)"],
        moved=["- mechanical keyboards (2025-11, journal:2025-11-02)"],
    ))
    await night(app, json.dumps(PUBLIC))
    journal = app.script.requests[0]["messages"][1]["content"]
    block = journal.split("<interests>\n")[1].split("\n</interests>")[0]
    assert "tide tables" in block and "thinks ferries beat bridges" in block and "mechanical keyboards" in block
    assert interests.plan_context(app.home.scoped(allow_private=False)) == (
        "<into_lately>\n- tide tables\n</into_lately>\n<moved_on>\n- mechanical keyboards\n</moved_on>"
    )


async def test_the_private_journal_never_touches_the_interests(make_app):
    app = journal_app(make_app)
    put(app.home, "memory/INTERESTS.md", note())
    await record(app, "hi there", OWNER)
    await night(app, json.dumps(PUBLIC), json.dumps({"entry": "a quiet one", "interests": {
        "into": [{"topic": "secret topic", "from": "journal"}],
    }}))
    assert app.home.read(interests.REL) == note()
    assert "<interests>" not in str(app.script.requests[1]) and '"interests"' not in app.script.requests[1]["messages"][0]["content"]


async def test_only_the_journal_writes_the_interests_note(make_app):
    """The one-writer rule: every other writer refuses the file, and Dom is told why when he tries."""
    app = make_app()
    home = app.home.scoped(allow_private=False)
    put(app.home, "memory/INTERESTS.md", note())
    assert not home.memory_write(interests.REL, "add", "knitting").ok
    assert not home.save_memory(interests.REL, "- knitting\n", "x").ok
    for name in ("memory/INTERESTS.md", "INTERESTS.md"):
        with pytest.raises(ValueError, match="own reading"):
            resolve_note_path(name)
    with pytest.raises(ValueError):
        await app.proposals.create("memory_edit", "", {
            "file": "memory/INTERESTS.md", "op": "add", "text": "knitting", "reason": "the owner asked",
        }, "chat")
    assert app.home.read(interests.REL) == note()


async def test_the_migration_marks_goal_tasks_from_noticings_as_the_owners(tmp_path):
    db = tmp_path / "dom.db"
    conn = sqlite3.connect(db, isolation_level=None)
    for version, name in MIGRATIONS:
        if version > 67:
            break
        conn.executescript((MIGRATIONS_DIR / name).read_text())
    for goal in ("own idea", "goal idea"):
        conn.execute(
            "INSERT INTO self_tasks (goal, why, tools_json, sites_json, minutes, steps_budget, announced_at, not_before) "
            "VALUES (?, 'w', '[]', '[]', 1, 1, 'x', 'x')", (goal,),
        )
    goal_ref = conn.execute("SELECT public_id FROM self_tasks WHERE goal = 'goal idea'").fetchone()[0]
    conn.execute(
        "INSERT INTO noticings (day, kind, title, body, source_kind, created_at, outcome) "
        "VALUES ('d', 'idea', 't', 'b', 'self_work', 'x', ?)", (f"Planned Own work task #{goal_ref}.",),
    )
    conn.close()
    assert TARGET_VERSION >= 68 and migrate_database(db) == TARGET_VERSION  # 0067 ran; later ones may follow
    conn = sqlite3.connect(db, isolation_level=None)
    assert dict(conn.execute("SELECT goal, origin FROM self_tasks")) == {"own idea": "own", "goal idea": "owner"}
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE self_tasks SET origin = 'friend'")
    conn.close()
