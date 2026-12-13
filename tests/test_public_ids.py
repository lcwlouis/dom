"""Opaque public ids (v0.9.2 W8): the migration, the resolver, every edge that names a row, and the upgrade path.

A button, link or folder made before the update names a row by its plain integer: it keeps working for rows that
existed then (up to `id_cutover`) and is refused for any number this code never issued."""

import json
import re
import sqlite3
from pathlib import Path

import pytest

from dom import public_id
from dom.store.store import MIGRATIONS, MIGRATIONS_DIR, TARGET_VERSION, migrate_database
from dom.review import SERVER
from test_owner_events import press
from tghelpers import OWNER, ref, rev, update_happened

TABLES = public_id.KINDS  # letter -> table
FORMAT = re.compile(r"^[pdsrgnk][0-9a-f]{15}$")
BEFORE = 47  # v0.9.1's schema version

ROWS = {
    "proposals": "INSERT INTO proposals (kind, title, body_json, source, created_at) VALUES ('skill', 't', '{}', 'chat', '2026-01-01T00:00:00+00:00')",
    "desktop_tasks": "INSERT INTO desktop_tasks (chat_id, brief, status, created_at) VALUES (111, 'b', 'done', '2026-01-01T00:00:00+00:00')",
    "self_tasks": "INSERT INTO self_tasks (goal, why, tools_json, sites_json, minutes, steps_budget, announced_at, not_before) "
                  "VALUES ('g', 'w', '[]', '[]', 5, 5, '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00')",
    "reminders": "INSERT INTO reminders (chat_id, text, due_at, importance, repeat, created_at) "
                 "VALUES ('111', 'x', '2026-02-01T00:00:00+00:00', 'normal', '', '2026-01-01T00:00:00+00:00')",
    "goals": "INSERT INTO goals (text, created_at, updated_at) VALUES ('g', '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00')",
    "noticings": "INSERT INTO noticings (day, kind, title, body, source_kind, created_at) "
                 "VALUES ('2026-01-01', 'idea', 't', 'b', 'memory', '2026-01-01T00:00:00+00:00')",
    "secret_requests": "INSERT INTO secret_requests (label, reason, target, target_key, token_hash, status, created_at, expires_at) "
                       "VALUES ('l', 'r', 'secret', 'k', 'h{n}', 'pending', '2026-01-01T00:00:00+00:00', '2026-01-02T00:00:00+00:00')",
}


def v091_database(path: Path, per_table: int = 3) -> None:
    """A database as v0.9.1 left it: every migration up to version 47, with rows in the seven tables."""
    with sqlite3.connect(path) as conn:
        for version, name in MIGRATIONS:
            if version <= BEFORE:
                conn.executescript((MIGRATIONS_DIR / name).read_text())
        for table, sql in ROWS.items():
            for n in range(per_table):
                conn.execute(sql.replace("{n}", str(n)))


# ---- the migration ------------------------------------------------------------------------------------------------

def test_the_migration_is_the_next_version():
    assert (BEFORE + 1, "0047_public_ids.sql") in MIGRATIONS and TARGET_VERSION >= BEFORE + 1


def test_every_existing_row_gets_a_unique_well_formed_id_of_its_kind_and_the_cutover_holds_the_maxima(tmp_path):
    db = tmp_path / "state.db"
    v091_database(db)
    with sqlite3.connect(db) as conn:
        conn.execute("DELETE FROM reminders WHERE id = 3")  # a gap: the cutover is the largest id, not a count
    assert migrate_database(db) >= BEFORE + 1
    with sqlite3.connect(db) as conn:
        for letter, table in TABLES.items():
            ids = [row[0] for row in conn.execute(f"SELECT public_id FROM {table}")]
            assert len(ids) == len(set(ids)) >= 2 and all(FORMAT.match(item) and item[0] == letter for item in ids), table
            largest = conn.execute(f"SELECT MAX(id) FROM {table}").fetchone()[0]
            assert conn.execute("SELECT max_id FROM id_cutover WHERE tbl = ?", (table,)).fetchone()[0] == largest
        assert dict(conn.execute("SELECT tbl, max_id FROM id_cutover")) == {
            table: conn.execute(f"SELECT MAX(id) FROM {table}").fetchone()[0] for table in TABLES.values()}


def test_a_migrated_copy_keeps_every_row_and_a_second_run_changes_nothing(tmp_path):
    db = tmp_path / "state.db"
    v091_database(db, per_table=5)
    counts = lambda: {t: sqlite3.connect(db).execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in TABLES.values()}
    before = counts()
    migrate_database(db)
    first = sqlite3.connect(db).execute("SELECT public_id FROM proposals ORDER BY id").fetchall()
    assert counts() == before and (tmp_path / f"state.db.v{BEFORE}.bak").exists()  # the rollback snapshot
    migrate_database(db)
    assert counts() == before and sqlite3.connect(db).execute("SELECT public_id FROM proposals ORDER BY id").fetchall() == first


def test_reminder_proposal_upgrade_preserves_proposal_public_ids_and_cross_chat_links(tmp_path):
    from dom.memory_import import STAGED_KEY

    db = tmp_path / "state.db"
    v091_database(db)
    queued = json.dumps([{"text": "Stretching at 20:10 daily", "source": "import:chatgpt", "at": "2026-11-30T00:00:00+00:00"}])
    with sqlite3.connect(db) as conn:
        conn.executescript((MIGRATIONS_DIR / "0047_public_ids.sql").read_text())
        public_id = conn.execute("SELECT public_id FROM proposals WHERE id = 1").fetchone()[0]
        conn.execute("DELETE FROM proposals WHERE id = 3")
        conn.execute(
            "INSERT INTO cross_chat (kind, source_chat_id, target_chat_id, text, status, proposal_id, created_at, updated_at) "
            "VALUES ('message', 1, 2, 'Hello', 'awaiting_approval', 1, 't', 't')",
        )
        conn.execute("UPDATE reminders SET text = 'Water the fern', repeat = 'daily', status = 'cancelled' WHERE id = 2")
        conn.execute("INSERT OR REPLACE INTO kv (key, value, updated_at) VALUES (?, ?, 't')", (STAGED_KEY, queued))
        reminders_before = conn.execute(
            "SELECT id, chat_id, text, due_at, importance, repeat, status, public_id FROM reminders ORDER BY id",
        ).fetchall()
    assert migrate_database(db) == TARGET_VERSION
    with sqlite3.connect(db) as conn:
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert conn.execute("SELECT proposal_id FROM cross_chat").fetchone() == (1,)
        assert conn.execute("SELECT public_id FROM proposals WHERE id = 1").fetchone() == (public_id,)
        reminders_after = conn.execute(
            "SELECT id, chat_id, text, due_at, importance, repeat, status, public_id FROM reminders ORDER BY id",
        ).fetchall()
        assert reminders_after == reminders_before
        assert conn.execute("SELECT cancelled_by_owner FROM reminders WHERE id = 2").fetchone() == (None,)
        assert conn.execute("SELECT value FROM kv WHERE key = ?", (STAGED_KEY,)).fetchone() == (queued,)
        proposal = conn.execute(
            "INSERT INTO proposals (kind, title, body_json, source, created_at) VALUES ('reminder', 'Reminder', '{}', 'import:other', 't')",
        ).lastrowid
        assert proposal == 4
        assert FORMAT.fullmatch(conn.execute("SELECT public_id FROM proposals WHERE id = 4").fetchone()[0])


def test_an_empty_table_gets_a_zero_cutover(tmp_path):
    db = tmp_path / "state.db"
    v091_database(db, per_table=0)
    migrate_database(db)
    assert set(dict(sqlite3.connect(db).execute("SELECT tbl, max_id FROM id_cutover")).values()) == {0}


def test_older_code_inserting_after_the_migration_still_leaves_every_row_a_handle(tmp_path):
    """The rollback to v0.9.1: its inserts know no public_id column. The trigger gives the row one, and the integer
    it was issued sits above the cutover, so a button v0.9.1 sent for it is refused if v0.9.2 returns."""
    db = tmp_path / "state.db"
    v091_database(db)
    migrate_database(db)
    with sqlite3.connect(db) as conn:
        for table, sql in ROWS.items():
            conn.execute(sql.replace("{n}", "late"))
        for letter, table in TABLES.items():
            rows = conn.execute(f"SELECT id, public_id FROM {table} ORDER BY id DESC LIMIT 1").fetchone()
            assert FORMAT.match(rows[1]) and rows[1][0] == letter
            assert rows[0] > conn.execute("SELECT max_id FROM id_cutover WHERE tbl = ?", (table,)).fetchone()[0]


def test_v091_queries_run_against_the_migrated_database(tmp_path):
    """v0.9.1's store reads rows by key and column name and accepts a newer schema version: the extra column,
    index and trigger change none of its statements."""
    db = tmp_path / "state.db"
    v091_database(db)
    migrate_database(db)
    with sqlite3.connect(db) as conn:
        conn.row_factory = sqlite3.Row
        assert conn.execute("SELECT * FROM proposals WHERE id = 1").fetchone()["title"] == "t"
        assert conn.execute("SELECT id, status FROM proposals WHERE id IN (1, 2)").fetchall()
        conn.execute("UPDATE reminders SET status = 'cancelled' WHERE id = 1")
        conn.execute("DELETE FROM proposals WHERE id = 1")
        assert conn.execute("SELECT COUNT(*) FROM goals").fetchone()[0] == 3


# ---- parse and resolve --------------------------------------------------------------------------------------------

def test_parse_tells_a_public_id_a_legacy_integer_and_junk_apart():
    assert public_id.parse("r", "r3f9a0c71b2e4d58") == "r3f9a0c71b2e4d58"
    assert public_id.parse("r", "12") == 12 and public_id.parse("r", 12) == 12
    for junk in ("p3f9a0c71b2e4d58", "r3f9a0c71b2e4d5", "r3f9a0c71b2e4d58a", "R3F9A0C71B2E4D58", "0", "-1", "", " 12", "12\n",
                 "1" * 20, str(2**63), "r3f9a0c71b2e4d5g", None, True, 1.5, [1], {"a": 1}):
        assert public_id.parse("r", junk) is None, junk
    assert public_id.kind_of("k3f9a0c71b2e4d58") == "k" and public_id.kind_of("z3f9a0c71b2e4d58") is None
    assert public_id.kind_of("12") is None  # never all digits: a number is always a legacy one


async def test_resolve_honours_a_legacy_integer_only_up_to_the_cutover(make_app):
    app = make_app()
    store = app.store
    old = await store.create_reminder(OWNER, "old", "2099-01-01T00:00:00+00:00", "normal", "", "2026-01-01T00:00:00+00:00", 10, "")
    store._conn.execute("UPDATE id_cutover SET max_id = ? WHERE tbl = 'reminders'", (old[0],))  # the update happened here
    new = await store.create_reminder(OWNER, "new", "2099-01-01T00:00:00+00:00", "normal", "", "2026-01-01T00:00:00+00:00", 10, "")
    old_ref, new_ref = await store.public_id("r", old[0]), await store.public_id("r", new[0])
    assert FORMAT.match(old_ref) and FORMAT.match(new_ref) and old_ref != new_ref
    assert await store.resolve("r", old_ref) == old[0] and await store.resolve("r", new_ref) == new[0]
    assert await store.resolve("r", str(old[0])) == old[0] and await store.resolve("r", old[0]) == old[0]  # an old button
    assert await store.resolve("r", str(new[0])) is None  # a number this code never issued
    assert await store.resolve("r", str(new[0] + 50)) is None
    assert await store.resolve("g", old_ref) is None and await store.resolve("p", new_ref) is None  # another kind
    assert await store.resolve("r", "r" + "0" * 15) is None  # well-formed, names nothing
    assert await store.resolve("r", "nonsense") is None
    assert await store.public_ids("r", [old[0], new[0], 999]) == {old[0]: old_ref, new[0]: new_ref}
    assert await store.public_id("r", 999) == public_id.GONE  # a row that is gone: never its integer


# ---- every builder ------------------------------------------------------------------------------------------------

SRC = Path(__file__).resolve().parent.parent / "dom"
OPAQUE_PREFIXES = ("prop:", "desktop:", "own:", "rem:", "notice:", "sreq:")


def callback_builders():
    found = []
    for path in sorted(SRC.rglob("*.py")):
        if "static" in path.parts:
            continue
        for match in re.finditer(r'callback_data=(f?)"([^"]*)"', path.read_text()):
            found.append((path.name, match.group(2) if match.group(1) else None, match.group(2)))
    return found


def test_every_callback_data_fits_telegrams_64_bytes_with_the_longest_ids():
    seen = 0
    for name, template, _ in callback_builders():
        if template is None:
            continue
        seen += 1
        built = re.sub(r"\{[^}]*\}", "x" * 16, template)  # a public id, a token or a stamp: 16 characters each
        assert len(built.encode()) <= 64, (name, template, built)
    assert seen > 20


def test_no_button_for_an_opaque_kind_carries_an_integer_key():
    """Anything the inventory missed would keep issuing integers: an interpolation in these buttons is a public id,
    a token, a step count or a page number, never `row['id']` or a bare `*_id`."""
    for name, template, _ in callback_builders():
        if template is None or not template.startswith(OPAQUE_PREFIXES):
            continue
        for expression in re.findall(r"\{([^}]*)\}", template):
            assert not re.search(r"""\bid\b|\[.id.\]|_id\b""", expression) or "public_id" in expression, (name, template)


def test_no_link_to_the_dashboard_carries_an_integer_key():
    links = re.compile(r"""[?&](proposal|task|own|id)=\{([^}]*)\}""")
    for path in sorted(SRC.rglob("*.py")):
        if "static" in path.parts:
            continue
        for match in links.finditer(path.read_text()):
            expression = match.group(2)
            assert not re.search(r"""\[.id.\]|\btask_id\b|\breminder_id\b|\bproposal_id\b""", expression), (path.name, match.group(0))


async def test_buttons_sent_for_new_rows_carry_public_ids_that_their_handlers_parse(make_app):
    app = make_app()
    proposal = await app.proposals.create("skill", "Skill: x", {"name": "x", "description": "d", "body": "b", "old": "", "new": "b"}, "chat", draft=False)
    ref = await app.store.public_id("p", proposal)
    (sent,) = [call for call in app.bot.of("send") if call[1] == OWNER and call[3].get("reply_markup")]
    data = [button.callback_data for row in sent[3]["reply_markup"].inline_keyboard for button in row]
    revision = rev(app, proposal)
    assert data == [f"prop:yes:{ref}:{revision}", f"prop:no:{ref}:{revision}"] and all(len(item.encode()) <= 64 for item in data)
    await press(app, f"prop:yes:{ref}:{revision}")
    assert (await app.store.get_proposal(proposal))["status"] == "approved"


async def test_an_old_integer_button_still_names_a_row_from_before_the_update(make_app):
    app = make_app()
    proposal = await app.proposals.create("skill", "Skill: x", {"name": "x", "description": "d", "body": "b", "old": "", "new": "b"}, "chat", draft=False)
    app.store._conn.execute("UPDATE id_cutover SET max_id = ? WHERE tbl = 'proposals'", (proposal,))
    app.bot.calls.clear()
    # It names the row, but carries no revision: the owner gets the card again, with buttons that name this version.
    await press(app, f"prop:yes:{proposal}")
    assert (await app.store.get_proposal(proposal))["status"] == "pending"
    (sent,) = [call for call in app.bot.of("send") if call[1] == OWNER and call[3].get("reply_markup")]
    approve = sent[3]["reply_markup"].inline_keyboard[0][0].callback_data
    assert approve == f"prop:yes:{await app.store.public_id('p', proposal)}:{rev(app, proposal)}"
    await press(app, approve)
    assert (await app.store.get_proposal(proposal))["status"] == "approved"


async def test_an_integer_this_code_never_issued_is_refused(make_app):
    app = make_app()
    proposal = await app.proposals.create("skill", "Skill: x", {"name": "x", "description": "d", "body": "b", "old": "", "new": "b"}, "chat", draft=False)
    app.store._conn.execute("UPDATE id_cutover SET max_id = 0")  # a new home
    await press(app, f"prop:yes:{proposal}")  # a number a restored database might reuse
    assert (await app.store.get_proposal(proposal))["status"] == "pending"


async def test_a_button_of_another_kind_names_nothing(make_app):
    app = make_app()
    proposal = await app.proposals.create("skill", "Skill: x", {"name": "x", "description": "d", "body": "b", "old": "", "new": "b"}, "chat", draft=False)
    ref = await app.store.public_id("p", proposal)
    await press(app, "prop:yes:r" + ref[1:])
    await press(app, f"rem:cancel:{ref}")
    assert (await app.store.get_proposal(proposal))["status"] == "pending"


async def test_the_reminder_card_round_trips_in_both_forms(make_app):
    app = make_app()
    for text in ("a", "b"):
        await app.store.create_reminder(OWNER, text, "2099-01-01T00:00:00+00:00", "normal", "", "2026-01-01T00:00:00+00:00", 10, "")
    rows = await app.dispatch.reminders.active()
    old, new = rows[0], rows[1]
    app.store._conn.execute("UPDATE id_cutover SET max_id = ? WHERE tbl = 'reminders'", (old["id"],))
    await press(app, f"rem:cancel:{old['id']}")  # an old button
    await press(app, f"rem:cancel:{new['public_id']}")
    assert await app.dispatch.reminders.active() == []


async def test_delete_confirmations_carry_the_public_id_both_ways(make_app):
    app = make_app()
    await app.store.create_reminder(OWNER, "a", "2099-01-01T00:00:00+00:00", "normal", "", "2026-01-01T00:00:00+00:00", 10, "")
    [row] = await app.dispatch.reminders.active()
    await app.dispatch.reminders.cancel(row["id"])
    from dom.telegram import handlers
    assert await handlers._confirm_delete_reminder(app, row["id"]) is None
    sent = app.bot.of("send")[-1][3]["reply_markup"].inline_keyboard[0]
    assert sent[0].callback_data.startswith(f"rem:delyes:{row['public_id']}:") and sent[1].callback_data == f"rem:delno:{row['public_id']}"
    assert all(len(button.callback_data.encode()) <= 64 for button in sent)
    await press(app, sent[0].callback_data)
    assert await app.store.get_reminder(OWNER, row["id"]) is None


# ---- the model's tools ---------------------------------------------------------------------------------------------

async def tool_context(app):
    from dom.tools import TurnCtx
    return TurnCtx(
        store=app.store, home=app.home, chat_id=OWNER, owner_id=OWNER, scope="owner_dm", sender_id=OWNER,
        reminders=app.dispatch.reminders, app=app,
    )


async def test_remind_and_goals_take_and_return_public_ids(make_app):
    from dom.tools import GOALS_TOOL, REMIND_TOOL
    app = make_app()
    ctx = await tool_context(app)
    goal = json.loads(await GOALS_TOOL.handler({"action": "create", "text": "Run a 10k"}, ctx))
    assert FORMAT.match(goal["id"]) and goal["id"][0] == "g"
    reminder = json.loads(await REMIND_TOOL.handler(
        {"when": "2099-01-01T09:00:00+00:00", "text": "Run", "goal_id": goal["id"]}, ctx))
    assert FORMAT.match(reminder["id"]) and reminder["id"][0] == "r" and reminder["goal_id"] == goal["id"]
    listed = json.loads(await GOALS_TOOL.handler({"action": "list"}, ctx))
    assert listed[0]["id"] == goal["id"] and listed[0]["reminders"][0]["id"] == reminder["id"]
    noted = json.loads(await GOALS_TOOL.handler({"action": "note", "goal_id": goal["id"], "note": "5k done"}, ctx))
    assert noted["id"] == goal["id"]
    unlinked = json.loads(await GOALS_TOOL.handler(
        {"action": "unlink_reminder", "goal_id": goal["id"], "reminder_id": reminder["id"]}, ctx))
    assert unlinked == {"goal_id": goal["id"], "reminder_id": reminder["id"], "text": "Run a 10k", "linked": False}
    # Junk, an integer this code never issued, and the wrong kind of id are errors the model can read.
    for bad in (7, "7", "r" + goal["id"][1:], "nonsense"):
        assert (await GOALS_TOOL.handler({"action": "note", "goal_id": bad, "note": "x"}, ctx)).startswith("error")
        assert (await REMIND_TOOL.handler({"when": "2099-01-01T09:00:00+00:00", "text": "x", "goal_id": bad}, ctx)).startswith("error")


async def test_an_invented_goal_id_is_refused_the_same_way_and_says_to_leave_it_out(make_app):
    from dom.tools import REMIND_TOOL
    app = make_app()
    ctx = await tool_context(app)
    refusals = {
        await REMIND_TOOL.handler({"when": "2099-01-01T09:00:00+00:00", "text": "x", "goal_id": bad}, ctx)
        for bad in ("weekdays", "g7", "goal-1")
    }
    [refusal] = refusals  # no echo of the invented id, so a repeat is recognisably the same refusal
    assert refusal.startswith("error:") and "left out" in refusal and "optional" in refusal
    assert await app.dispatch.reminders.active() == []
    ok = json.loads(await REMIND_TOOL.handler({"when": "2099-01-01T09:00:00+00:00", "text": "x"}, ctx))
    assert ok["action"] == "create" and "goal_id" not in ok


@pytest.mark.parametrize("placeholder", ["", "auto", "None", " 0 ", "null"])
async def test_a_placeholder_goal_id_means_no_goal(make_app, placeholder):
    from dom.tools import REMIND_TOOL
    app = make_app()
    ctx = await tool_context(app)
    saved = json.loads(await REMIND_TOOL.handler(
        {"action": "create", "text": "Move the laundry", "importance": "normal", "goal_id": placeholder,
         "when": "2099-01-01T09:00"}, ctx))
    assert saved["text"] == "Move the laundry" and "goal_id" not in saved
    assert saved["day"] == "Thu 1 Jan 2099, 09:00"


@pytest.mark.parametrize("args,missing", [
    ({"text": "Move the laundry", "goal_id": ""}, "when is missing"),
    ({"when": "2099-01-01T09:00"}, "text is missing"),
    ({"text": " ", "when": ""}, "text and when are missing"),
])
async def test_a_reminder_without_text_or_when_names_the_missing_field(make_app, args, missing):
    from dom.tools import REMIND_TOOL
    app = make_app()
    ctx = await tool_context(app)
    refusal = await REMIND_TOOL.handler({"action": "create", **args}, ctx)
    assert refusal.startswith(f"error: {missing}, so nothing was saved") and "2026-12-10T21:30" in refusal
    assert await app.dispatch.reminders.active() == []


def test_the_remind_schema_marks_goal_id_optional_and_says_not_to_invent_it():
    from dom.tools import REMIND_TOOL
    assert "goal_id" not in REMIND_TOOL.schema["required"]
    text = REMIND_TOOL.schema["properties"]["goal_id"]["description"]
    assert "Optional" in text and "never invent" in text
    assert "never make one up" in REMIND_TOOL.description and "turned off" in REMIND_TOOL.description


async def test_an_instruction_reminder_says_jobs_are_off_when_they_are(make_app):
    from dom.tools import INSTRUCTION_TEXT_JOBS_OFF, INSTRUCTION_TEXT_REFUSED, REMIND_TOOL
    app = make_app()
    ctx = await tool_context(app)
    args = {"when": "2099-01-01T09:00:00+00:00", "text": "Summarize the top tech headlines", "repeat": "weekdays"}
    from dom.config import JobsConfig
    app.config = app.config.model_copy(update={"jobs": JobsConfig(enabled=False)})
    off = await REMIND_TOOL.handler(args, ctx)
    assert off == INSTRUCTION_TEXT_JOBS_OFF and "turned off" in off and "plain note" in off
    app.config = app.config.model_copy(update={"jobs": JobsConfig(enabled=True)})
    assert await REMIND_TOOL.handler(args, ctx) == INSTRUCTION_TEXT_REFUSED


def test_the_tool_schemas_ask_for_string_ids():
    from dom.tools import GOALS_TOOL, REMIND_TOOL
    assert REMIND_TOOL.schema["properties"]["goal_id"]["type"] == "string"
    assert GOALS_TOOL.schema["properties"]["goal_id"]["type"] == "string"
    assert GOALS_TOOL.schema["properties"]["reminder_id"]["type"] == "string"


# ---- disk ----------------------------------------------------------------------------------------------------------

def test_a_folder_named_by_the_old_integer_still_serves_its_files_and_the_new_one_wins(tmp_path):
    from dom import selfwork
    legacy = tmp_path / selfwork.FILES_DIR / "7"
    legacy.mkdir(parents=True)
    (legacy / "a.png").write_bytes(b"old")
    assert selfwork.read_task_file(tmp_path, "s0123456789abcde", "a.png", 7) == b"old"
    with pytest.raises(FileNotFoundError):  # another row's integer folder is not this row's
        selfwork.read_task_file(tmp_path, "s0123456789abcde", "a.png", 8)
    fresh = tmp_path / selfwork.FILES_DIR / "s0123456789abcde"
    fresh.mkdir()
    (fresh / "a.png").write_bytes(b"new")
    assert selfwork.read_task_file(tmp_path, "s0123456789abcde", "a.png", 7) == b"new"


# ---- the other buttons, in both forms --------------------------------------------------------------------------------

async def a_noticing(app, title="Compare grinders"):
    now = app.dispatch.now()
    [item] = await app.store.create_noticings(now.date().isoformat(), [{
        "kind": "idea", "title": title, "body": "Want me to look?", "action_kind": "chat", "action_payload_json": "{}",
        "source_kind": "memory", "source_chat_id": None, "source_msg_id": None, "source_label": "Memory",
    }], now.isoformat(), daily_cap=5)
    return item


@pytest.mark.parametrize("form", ["public", "number"])
async def test_a_noticing_card_button_answers_in_both_forms(make_app, form):
    app = make_app()
    item = await a_noticing(app)
    if form == "number":
        update_happened(app)
    data = f"notice:no:{item['public_id'] if form == 'public' else item['id']}"
    await press(app, data)
    assert (await app.store.get_noticing(item["id"]))["status"] == "dismissed"


@pytest.mark.parametrize("form", ["public", "number"])
async def test_an_own_work_cancel_button_answers_in_both_forms(make_app, form):
    app = make_app()
    now = app.dispatch.now()
    [task] = await app.store.add_self_tasks(
        [{"goal": "Look at tide pools", "why": "w", "tools": [], "sites": [], "minutes": 5, "steps": 5}], now, now)
    if form == "number":
        update_happened(app)
    await press(app, f"own:cancel:{task['public_id'] if form == 'public' else task['id']}")
    assert (await app.store.get_self_task(task["id"]))["status"] == "cancelled"


@pytest.mark.parametrize("form", ["public", "number"])
async def test_a_secret_request_cancel_button_answers_in_both_forms(make_app, form):
    app = make_app()
    created = await app.secret_requests.create(label="Weather", reason="forecast", target="secret", key="weather")
    ref = await app.store.public_id("k", created["request_id"])
    assert FORMAT.match(ref)
    (sent,) = [call for call in app.bot.of("send", OWNER) if call[3].get("reply_markup")]
    assert sent[3]["reply_markup"].inline_keyboard[0][-1].callback_data == f"sreq:cancel:{ref}"
    if form == "number":
        update_happened(app)
    await press(app, f"sreq:cancel:{ref if form == 'public' else created['request_id']}")
    assert (await app.store.get_secret_request(created["request_id"]))["status"] == "cancelled"


@pytest.mark.parametrize("form", ["public", "number"])
async def test_a_desktop_task_delete_button_answers_in_both_forms(make_app, form):
    from dom.deletion import stamp_token
    app = make_app()
    task = await app.store.enqueue_desktop_task(OWNER, "look it up")
    await app.store.update_desktop_task(task, OWNER, ("queued",), "done", result="ok")
    row = await app.store.get_desktop_task(OWNER, task)
    if form == "number":
        update_happened(app)
    key = row["public_id"] if form == "public" else task
    await press(app, f"desktop:del:{key}:{stamp_token(row['created_at'])}")
    sent = app.bot.of("send", OWNER)[-1][3]["reply_markup"].inline_keyboard[0]
    assert sent[0].callback_data.startswith(f"desktop:delyes:{row['public_id']}:") and sent[1].callback_data == f"desktop:delno:{row['public_id']}"
    await press(app, sent[0].callback_data)
    assert await app.store.get_desktop_task(OWNER, task) is None


# ---- the API: a body, a path or a query takes either form -------------------------------------------------------------

async def test_the_goal_routes_take_a_public_id_a_plain_number_and_refuse_junk(make_app, browser):
    from test_web_auth import POST_HEADERS
    app = make_app()
    goal = await app.goals.create("Read more")
    update_happened(app)
    async with browser(app) as client:
        for key in (goal["public_id"], str(goal["id"]), goal["id"]):  # a tab opened before the update sends a number
            done = await client.post("/api/goals/update", headers=POST_HEADERS, json={"id": key, "text": "Read more books"})
            assert done.status_code == 200 and done.json()["goal"]["id"] == goal["public_id"]
        for junk in (0, -1, 2**63, "r" + goal["public_id"][1:], "", "7; drop", 1.5, None):
            response = await client.post("/api/goals/status", headers=POST_HEADERS, json={"id": junk, "status": "paused"})
            assert response.status_code in (404, 422), junk
        paused = await client.post("/api/goals/status", headers=POST_HEADERS, json={"id": goal["id"], "status": "paused"})
        assert paused.status_code == 200 and paused.json()["goal"]["id"] == goal["public_id"]


async def test_an_old_number_above_the_cutover_is_not_found_over_the_api(make_app, browser):
    from test_web_auth import POST_HEADERS
    app = make_app()
    goal = await app.goals.create("Read more")  # a new home: the cutover is 0
    async with browser(app) as client:
        assert (await client.post("/api/goals/status", headers=POST_HEADERS, json={"id": goal["id"], "status": "paused"})).status_code == 404
        assert (await client.post("/api/goals/status", headers=POST_HEADERS, json={"id": goal["public_id"], "status": "paused"})).status_code == 200


# ---- a button whose id names nothing answers -----------------------------------------------------------------------------

NOTHING = {"p": "p", "d": "d", "s": "s", "r": "r", "g": "g", "n": "n", "k": "k"}


def toasts(app):
    return [call[2] for call in app.bot.calls if call[0] == "answer"]


@pytest.mark.parametrize("data", [
    "prop:yes:{p}", "prop:no:{p}", "prop:show:{p}", "prop:del:{p}", "prop:delyes:{p}:tok", "prop:all:{p}:{p}",
    "desktop:cancel:{d}", "desktop:del:{d}:tok", "desktop:delyes:{d}:tok",
    "own:cancel:{s}", "own:del:{s}:tok", "own:delyes:{s}:tok",
    "notice:do:{n}", "notice:no:{n}", "sreq:cancel:{k}",
    "rem:cancel:{r}", "rem:del:{r}:tok", "rem:delyes:{r}:tok",
    "pac:card:{p}:allow", "pac:card:{p}:notnow",
    "rem:cancel:7", "own:cancel:7", "prop:yes:7",  # a number from before the update, on a home with no such row
])
async def test_a_button_that_names_nothing_answers_that_it_is_out_of_date(make_app, data):
    app = make_app()
    nothing = {kind: kind + "0" * 15 for kind in NOTHING}
    await press(app, data.format(**nothing))
    assert toasts(app) == [public_id.OUT_OF_DATE] == ["This button is out of date"]


async def test_a_button_pressed_by_a_stranger_gets_no_out_of_date_answer(make_app):
    app = make_app()
    await press(app, "rem:cancel:r" + "0" * 15, sender=4242)
    assert toasts(app) == []


async def test_the_learning_card_buttons_carry_the_proposal_public_id_in_both_forms(make_app):
    app = make_app()
    proposal = await app.store.create_proposal("activity_level", "Let them hear it?", {"entry_id": 1, "chat_id": 5, "snapshot": None, "predicate": "p"}, "pac:1:5", "2026-01-01T00:00:00+00:00")
    ref = await app.store.public_id("p", proposal)
    learning = app.active_context.learning
    assert await learning.callback(f"{ref}:bogus") == "Unknown button"
    assert await learning.callback(f"{'p' + '0' * 15}:allow") == public_id.OUT_OF_DATE
    assert await learning.callback(f"{proposal}:allow") == public_id.OUT_OF_DATE  # a number a new home never issued
    update_happened(app)
    assert await learning.callback(f"{proposal}:notnow") != public_id.OUT_OF_DATE  # an old card still answers
    assert await learning.callback(f"{ref}:notnow") == "Already handled"  # by its public id, now settled


# ---- no integer key reaches the model or the owner ---------------------------------------------------------------------------

BARE_NUMBER = re.compile(r"#\d")


async def owner_event_texts(app):
    rows = await app.store._run(
        app.store._conn.execute, "SELECT text FROM messages WHERE chat_id = ? AND role = 'event' ORDER BY id", (str(OWNER),))
    return [row["text"] for row in rows.fetchall()]


async def test_owner_events_and_notes_for_the_seven_kinds_never_carry_an_integer_key(make_app):
    from datetime import datetime, timedelta, timezone

    app = make_app()
    group = -2002
    await app.store.set_chat_auth_status(str(group), "approved", title="Book Club")
    at = datetime.now(timezone.utc)
    when = (at + timedelta(days=3)).isoformat()

    goal = await app.goals.create("Run a 10k")
    await app.goals.update(goal["id"], text="Run a 10k by June")
    await app.goals.add_progress(goal["id"], "5k done")
    reminder = await app.dispatch.reminders.create(when, "Run", "normal", "")
    await app.goals.link_reminder(goal["id"], reminder)
    await app.goals.unlink_reminder(goal["id"], reminder)
    await app.goals.set_status(goal["id"], "done")
    await app.dispatch.reminders.cancel(reminder)

    body = {"source_chat_id": OWNER, "target_chat_id": group, "text": "hi", "reason": "r", "target_title": "Book Club"}
    day = at.replace(hour=0, minute=0, second=0).isoformat()
    for flags in ({"undo_seconds": 30, "auto_approved": True}, {"auto_approved": True}, {}):
        await app.store.create_cross_chat_card(dict(body), at.isoformat(), day, **flags)
    pending = next(row for row in await app.store.pending_proposals() if row["kind"] == "cross_chat")
    await app.store.decide_proposal(pending["id"], "approved", at.isoformat(), lambda kind, body: None, revision=SERVER)
    queued = (await app.store.pending_cross_chat_sends())[0]
    await app.store.demote_cross_chat_send(queued["id"], at.isoformat(), "test")

    texts = await owner_event_texts(app)
    history = [row["note"] for row in app.store._conn.execute("SELECT note FROM goal_history")]
    filed = [text for text in texts if text.startswith(("Queued #", "Proposed #"))]
    assert filed and all(re.match(r"(Queued|Proposed) #p[0-9a-f]{15}\b", text) for text in filed), filed  # never #None
    assert any("waits for your OK as #p" in text for text in texts)
    assert any(note.startswith("reminder #r") for note in history)
    leaks = [text for text in [*texts, *history] if BARE_NUMBER.search(text)]
    assert not leaks, leaks


async def test_a_device_proposal_names_its_proposal_by_public_id(make_app):
    from dom import devices

    app = make_app()
    device = devices.Device(address="192.0.2.9", macs={"aa:bb"})
    made = await devices._propose(app, "192.0.2.5", device, ["config.toml"])
    again = await devices._propose(app, "192.0.2.5", device, ["config.toml"])
    (row,) = await app.proposals.pending()
    assert f"#{row['public_id']}" in made and f"#{row['public_id']}" in again
    assert not BARE_NUMBER.search(made + again)


async def test_a_row_that_is_gone_reads_gone_never_its_integer(make_app):
    app = make_app()
    assert await app.store.public_id("p", 31337) == "(gone)"
    assert await app.store.public_ids("p", [31337]) == {}


# ---- the dashboard -----------------------------------------------------------------------------------------------------------

async def test_the_approve_all_answer_reports_an_unresolved_id_as_the_page_sent_it(make_app, browser):
    from test_web_auth import POST_HEADERS
    app = make_app()
    nothing = "p" + "0" * 15
    async with browser(app) as client:
        data = (await client.post("/api/waiting/approve-all", json={"ids": [nothing, "12"]}, headers=POST_HEADERS)).json()
    assert {item["id"] for item in data["skipped"]} == {nothing, "12"}
    assert "0" not in [item["id"] for item in data["skipped"]]


async def test_the_desktop_permission_answers_carry_no_task_keys(make_app):
    app = make_app()
    assert all("task_id" not in row and "self_task_id" not in row for row in await app.desktop_permissions.pending_requests())
    assert all("task_id" not in row and "self_task_id" not in row for row in await app.desktop_permissions.history())


async def test_a_self_work_row_above_the_cutover_still_finds_and_archives_its_integer_folder(make_app, browser):
    """v0.9.1 after a rollback makes rows past the cutover and names their folder by the integer key."""
    from dom import selfwork
    from dom.deletion import stamp_token
    app = make_app()
    now = app.dispatch.now()
    [task] = await app.store.add_self_tasks(
        [{"goal": "Look at tide pools", "why": "w", "tools": [], "sites": [], "minutes": 5, "steps": 5}], now, now)
    await app.store.update_self_task(task["id"], ("planned",), "done", result="ok", files=["shot.png"])
    assert await app.store.resolve("s", task["id"]) is None  # past the cutover: the number alone names nothing
    folder = app.home.root / selfwork.FILES_DIR / str(task["id"])
    folder.mkdir(parents=True)
    (folder / "shot.png").write_bytes(b"\x89PNG\r\n\x1a\nold")
    async with browser(app) as client:
        image = await client.get(f"/api/work/own/{task['public_id']}/files/shot.png")
    assert image.status_code == 200 and image.content.endswith(b"old")
    row = await app.store.get_self_task(task["id"])
    ok, message = await app.self_work.delete(task["id"], stamp_token(row["announced_at"]))
    assert ok, message
    assert not folder.exists()  # moved to the deletion archive with the row


async def test_an_answer_names_the_row_by_its_public_id_even_when_an_old_tab_sent_its_number(make_app, browser):
    from test_web_auth import POST_HEADERS
    app = make_app()
    reminder = await app.dispatch.reminders.create("2099-01-01T09:00:00", "Water the plants")
    update_happened(app)
    async with browser(app) as client:
        cancelled = (await client.post("/api/work/reminders/cancel", headers=POST_HEADERS, json={"id": reminder})).json()
    assert cancelled["message"] == f"Cancelled reminder #{ref(app, 'r', reminder)}."


async def test_a_reused_key_never_lets_an_old_number_reach_the_newcomer(make_app):
    """Re-check (Sol): `self_tasks` has a plain INTEGER PRIMARY KEY, so SQLite reuses a number once every row from it
    up is deleted; the old button that carried it names a task that is gone and must not reach the new one."""
    from tghelpers import update_happened

    app = make_app()
    store, now = app.store, app.dispatch.now()
    plan = [{"goal": f"Look at tide pools {n}", "why": "w", "tools": [], "sites": [], "minutes": 5, "steps": 5} for n in range(3)]
    made = await store.add_self_tasks(plan, now, now)
    update_happened(app)
    last = made[-1]["id"]
    assert await store.resolve("s", last) == last
    store._conn.execute("DELETE FROM self_tasks WHERE id = ?", (last,))
    [newcomer] = await store.add_self_tasks(plan[:1], now, now)
    assert newcomer["id"] == last  # SQLite reused the number
    assert await store.resolve("s", last) is None and await store.resolve("s", str(last)) is None
    assert await store.resolve("s", newcomer["public_id"]) == last
    assert await store.resolve("s", made[0]["id"]) == made[0]["id"]  # the tasks still there keep their old numbers


async def test_settling_an_old_integer_keyboard_hides_its_ids(make_app):
    """A keyboard sent before the update carries integer ids. Settling it still rebuilds both kinds of rows."""
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

    app = make_app()
    body = {"name": "x", "description": "d", "body": "b", "old": "", "new": "b"}
    first = await app.proposals.create("skill", "Skill: x", body, "chat", draft=False)
    second = await app.proposals.create("skill", "Skill: y", {**body, "name": "y"}, "chat", draft=False)
    reminder = await app.dispatch.reminders.create("2026-01-01T12:01", "Check the kettle", "normal", "")
    for table, top in (("proposals", second), ("reminders", reminder)):
        app.store._conn.execute("UPDATE id_cutover SET max_id = ? WHERE tbl = ?", (top, table))
    old = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Approve #1", callback_data=f"prop:yes:{first}")],
        [InlineKeyboardButton(text="Approve #2", callback_data=f"prop:yes:{second}")],
        [InlineKeyboardButton(text="Cancel", callback_data=f"rem:cancel:{reminder}")],
    ])
    await press(app, f"prop:yes:{first}:{rev(app, first)}", markup=old)
    await press(app, f"rem:cancel:{reminder}", markup=old)
    _, _, _, edited = app.bot.of("markup")[-1]
    labels = [button.text for row in edited.inline_keyboard for button in row]
    assert "✅ Approved" in labels and "Cancelled" in labels
    assert not any(re.search(r"#\d+\b", label) for label in labels if label.startswith(("✅", "Cancelled")))
