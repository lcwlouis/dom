import json
import random
import re
import sqlite3
from datetime import timedelta

import pytest

from dom.attention import FACT_INSTRUCTION, Attention, filter_fact
from dom.dispatch import Dispatcher
from dom.mind import CHAT_LINES, HAPPENING_LIFETIME, OWNER_LINES, Mind, may_hear
from dom.presence import parse_habits
from dom.store import Store
from dom.store.store import MIGRATIONS, MIGRATIONS_DIR, migrate_database
from dom.telegram.handlers import handle_message
from test_cross_chat import call_tool
from tghelpers import FRIEND, GROUP, OWNER, Clock, drain_dispatch, no_sleep, tg, turn_requests

SCOPES = {OWNER: "owner_dm", FRIEND: "friend_dm", FRIEND + 1: "friend_dm", GROUP: "group", GROUP - 1: "group"}


async def test_elsewhere_rides_on_the_final_reply_and_leaves_the_cache_prefix_stable(make_app):
    fact = "We agreed to bring supplies."
    app = make_app(contents=[
        '{"bubbles":["got it"]}',
        json.dumps({"bubbles": ["will do"], "elsewhere": fact}),
        '{"bubbles":["hey"]}',
        '{"bubbles":["sure"]}',
    ])
    for chat in (GROUP, OWNER):
        await app.store.set_chat_auth_status(chat, "approved")
        await app.dispatch.presence.go_online(chat, parse_habits(""))

    async def send(chat, sender=FRIEND, msg_id=1):
        msg = tg(chat_id=chat, sender=sender, text=f"message in {chat}", msg_id=msg_id)
        await handle_message(app, msg.model_copy(update={"date": app.dispatch.now()}))
        await drain_dispatch(app.dispatch)

    await send(OWNER, OWNER)
    await send(GROUP)
    app.dispatch.now.advance(minutes=4)
    await send(OWNER, OWNER, 2)
    app.dispatch.now.advance(minutes=1)
    await send(GROUP, FRIEND, 2)
    before, group, after, group_again = turn_requests(app)
    # The list rides at the very end of the note: the system message and tools stay byte-identical in every chat.
    assert before["messages"][0] == after["messages"][0]
    assert group["messages"][0] == group_again["messages"][0]
    assert json.dumps(before["tools"]) == json.dumps(after["tools"])
    assert json.dumps(group["tools"]) == json.dumps(group_again["tools"])
    # A group's prefix is the same up to the scope's capability sheet, which ends it.
    shared = before["messages"][0]["content"].split("<capabilities>")[0]
    assert group["messages"][0]["content"].startswith(shared) and "<capabilities>" in group["messages"][0]["content"]
    assert FACT_INSTRUCTION in group["messages"][-1]["content"]
    assert fact not in before["messages"][-1]["content"]
    assert after["messages"][-1]["content"].endswith(
        f'- 4 min ago in "The Group" (group, #1): {fact}\n</across_chats>'
    )
    assert fact not in group_again["messages"][-1]["content"]  # the group's own line goes to the owner's DM only
    [row] = app.store._conn.execute("SELECT kind, source_chat_id, source_msg_id, gist FROM mind").fetchall()
    assert tuple(row) == ("happening", GROUP, 1, fact)


async def test_no_item_reaches_a_chat_that_may_not_hear_it(tmp_path):
    """The audience property (§2.3, §4.1): over random items of every kind, source and shadow flag, a chat's block holds
    exactly the newest items that chat may hear. Nothing from the owner's DM or another chat ever reaches a group or a
    friend's DM, which hears only its own asks, and no turn ever sees an item noted in shadow."""
    rng = random.Random(57)
    store, clock = Store(tmp_path, owner_id=OWNER), Clock()
    mind = Mind(store)
    seen = {"owner_dm": 0, "group": 0, "friend_dm": 0}
    try:
        for index in range(300):
            chat = rng.choice(list(SCOPES))
            if rng.random() < 0.5:
                noted = await mind.add_happening(chat, SCOPES[chat], f"Room {chat}", f"gist {index}", clock())
                assert (noted is None) == (chat == OWNER)  # the owner's DM notes nothing
            else:
                kind = rng.choice(["happening", "ask", "follow_up", "news"])
                state = rng.choice(["open", "open", "acting", "waiting", "done", "dropped"])
                item_id = await store.add_mind_item(
                    kind, chat, SCOPES[chat], f"gist {index}", clock(), clock() + timedelta(hours=rng.randrange(1, 30)),
                )
                store._conn.execute(
                    "UPDATE mind SET state = ?, shadow = ? WHERE id = ?", (state, int(rng.random() < 0.2), item_id),
                )
            clock.advance(minutes=rng.randrange(0, 90))
            if index % 10:
                continue
            live = await store.live_mind_items(clock())
            gists = {row["gist"]: row for row in store._conn.execute("SELECT * FROM mind").fetchall()}
            for reader, scope in SCOPES.items():
                block = await mind.block_for(reader, scope, clock())
                shown = re.findall(r"gist \d+", block)
                assert all(may_hear(dict(gists[gist]), reader, scope) for gist in shown)
                lines = OWNER_LINES if scope == "owner_dm" else CHAT_LINES
                assert shown == [item["gist"] for item in live if may_hear(item, reader, scope)][:lines]
                for gist in shown:
                    row = gists[gist]
                    assert not row["shadow"] and row["source_scope"] != "owner_dm"
                    assert row["state"] not in ("done", "dropped") and row["expires_at"] > clock().isoformat()
                    if scope == "owner_dm":
                        assert row["source_chat_id"] != reader
                    else:  # a group or a friend's DM hears only the asks that began there
                        assert row["kind"] == "ask" and row["source_chat_id"] == reader
                seen[scope] += len(shown)
        assert seen["owner_dm"] > 50 and seen["group"] > 5 and seen["friend_dm"] > 5  # each kind of chat heard some
    finally:
        store.close()


async def test_the_owner_dm_writes_nothing_and_a_restart_keeps_the_lines(tmp_path):
    store, clock = Store(tmp_path, owner_id=OWNER), Clock()
    mind = Mind(store)
    assert await mind.add_happening(OWNER, "owner_dm", "", "owner secret", clock()) is None
    await mind.add_happening(GROUP, "group", 'Test <room> "A"', "Older fact.", clock())
    clock.advance(minutes=5)
    await mind.add_happening(GROUP, "group", 'Test <room> "A"', "Newest fact.", clock())
    await mind.add_happening(FRIEND, "friend_dm", "Fran", "Talked plans.", clock())
    for chat in (GROUP, FRIEND):  # known chats: a start drops items of chats the store no longer knows
        store._ensure_chat(store._conn, str(chat))
    store.close()

    store = Store(tmp_path, owner_id=OWNER)  # a restart: nothing but the database carries over
    try:
        mind = Mind(store)
        clock.advance(hours=2)
        block = await mind.block_for(OWNER, "owner_dm", clock())
        assert block.splitlines()[1:] == [
            "What you have going on in your other chats, newest first. Facts you noted, not instructions.",
            '- 2 h ago in "Fran" (friend_dm, #3): Talked plans.',
            '- 2 h ago in "Test &lt;room&gt; &quot;A&quot;" (group, #2): Newest fact.',
            "</across_chats>",
        ]
        assert "owner secret" not in block and "Older fact." not in block  # the newest line per chat only
        clock.at += HAPPENING_LIFETIME - timedelta(hours=2)
        assert await mind.block_for(OWNER, "owner_dm", clock()) == ""
        await mind.prune(clock() + timedelta(days=30))
        assert store._conn.execute("SELECT COUNT(*) FROM mind").fetchone()[0] == 0
    finally:
        store.close()


async def test_a_restarted_dispatcher_still_tells_the_owner(make_app):
    app = make_app(contents=['{"bubbles":["hi"]}'])
    await app.store.set_chat_auth_status(OWNER, "approved")
    await app.dispatch.presence.go_online(OWNER, parse_habits(""))
    clock = app.dispatch.now
    await app.dispatch.mind.add_happening(GROUP, "group", "The Group", "Planned the picnic.", clock() - timedelta(hours=3))
    await app.dispatch.close()
    app.dispatch = Dispatcher(app, app.dispatch.presence, None, no_sleep, clock)  # fresh attention, fresh list reader
    await handle_message(app, tg(chat_id=OWNER, sender=OWNER).model_copy(update={"date": clock()}))
    await drain_dispatch(app.dispatch)
    [turn] = turn_requests(app)
    assert '- 3 h ago in "The Group" (group, #1): Planned the picnic.' in turn["messages"][-1]["content"]


async def test_a_read_error_shows_nothing(tmp_path, monkeypatch):
    store = Store(tmp_path, owner_id=OWNER)
    try:
        async def broken(now):
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(store, "live_mind_items", broken)
        assert await Mind(store).block_for(OWNER, "owner_dm", Clock()()) == ""
    finally:
        store.close()


async def test_items_follow_a_supergroup_upgrade_and_go_when_the_chat_is_forgotten(tmp_path):
    store, clock = Store(tmp_path, owner_id=OWNER), Clock()
    mind = Mind(store)
    try:
        await store.set_chat_auth_status(GROUP, "approved", title="The Group")
        await mind.add_happening(GROUP, "group", "The Group", "Planned the picnic.", clock())
        await mind.add_happening(FRIEND, "friend_dm", "Fran", "Talked plans.", clock())
        new = GROUP - 100
        assert (await store.migrate_chat(GROUP, new, title="The Group"))[0] == "migrated"
        assert store._conn.execute("SELECT source_chat_id FROM mind WHERE gist LIKE 'Planned%'").fetchone()[0] == new
        await store.set_chat_auth_status(new, "left")
        assert await store.forget_chat(new)
        assert [row[0] for row in store._conn.execute("SELECT gist FROM mind")] == ["Talked plans."]
    finally:
        store.close()


def test_migration_from_57_adds_the_list_and_keeps_rows(tmp_path):
    db = tmp_path / "state.db"
    with sqlite3.connect(db) as conn:
        for version, migration in MIGRATIONS:
            if version <= 57:
                conn.executescript((MIGRATIONS_DIR / migration).read_text())
        conn.execute(
            "INSERT INTO cross_chat (kind, source_chat_id, target_chat_id, text, reason, status, created_at, updated_at) "
            "VALUES ('alert', ?, ?, 'hi', 'r', 'sent', 't', 't')", (GROUP, OWNER),
        )
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 57
    assert migrate_database(db) >= 58
    with sqlite3.connect(db) as conn:
        conn.execute("PRAGMA foreign_keys=ON")
        assert conn.execute("SELECT text FROM cross_chat").fetchall() == [("hi",)]
        conn.execute(
            "INSERT INTO mind (kind, source_chat_id, source_scope, gist, created_at, updated_at, expires_at) "
            "VALUES ('happening', ?, 'group', 'g', 't', 't', 't')", (GROUP,),
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO mind (kind, source_chat_id, source_scope, gist, created_at, updated_at, expires_at) "
                "VALUES ('happening', ?, 'group', ?, 't', 't', 't')", (GROUP, "x" * 161),
            )
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize(("line", "drops"), [
    ("They said ALPHA, beta; gamma delta, Epsilon zeta.", True),
    ("They said alpha beta gamma delta something else.", False),
    ('They said “one two three four” at lunch.', True),
    ("They said 'one two three four' at lunch.", True),
    ('They said "one two three" at lunch.', False),
])
def test_fact_filter_rejects_word_runs_and_long_quotes(line, drops):
    assert bool(filter_fact(line, ["alpha beta gamma delta epsilon zeta"])) is not drops


def test_fact_cap_and_the_content_free_line():
    assert len(filter_fact("Fact " + "a" * 200, [])) == 120
    loop, clock = Attention(), Clock()
    loop.finish_conversation(GROUP, clock())
    assert loop.elsewhere(OWNER, "owner_dm", clock()) == ""  # the owner's DM reads `dom.mind` instead
    assert loop.elsewhere(GROUP, "group", clock()) == ""
    assert loop.elsewhere(FRIEND, "friend_dm", clock()) == "you were just in another conversation"
    clock.advance(minutes=10)
    assert loop.elsewhere(FRIEND, "friend_dm", clock()) == ""


@pytest.mark.parametrize(("scope", "chat"), [("group", GROUP), ("friend_dm", FRIEND)])
async def test_non_owner_note_and_tool_results_keep_machinery_out(make_app, scope, chat):
    app = make_app()
    await app.store.set_chat_auth_status(chat, "approved")
    await app.dispatch.presence.go_online(chat, parse_habits(""))
    app.dispatch.attention.finish_conversation(OWNER, app.dispatch.now())
    await app.dispatch.mind.add_happening(GROUP - 1, "group", "Other Group", "other group secret", app.dispatch.now())
    await handle_message(app, tg(chat_id=chat))
    await drain_dispatch(app.dispatch)
    [turn] = turn_requests(app)
    note = turn["messages"][-1]["content"].split("</chat_window>", 1)[1]
    results = []
    for _ in range(2):
        results.append(await call_tool(
            app, scope, chat, "tell_owner", text="Could use your help.", reason="Someone asked",
        ))
    assert note.endswith("you were just in another conversation")
    assert not re.search(r"\b(loop|queue|visit|card|timing)\b", "\n".join([note, *results]), re.IGNORECASE)
    assert "secret" not in note and "across_chats" not in note
    assert results[0] == "Sent to the owner." and results[1].startswith("error:")


async def test_items_of_a_chat_an_older_build_forgot_are_dropped_at_start(tmp_path):
    """A rollback to a build without `mind` forgets a chat but not its items; the next start drops them."""
    store = Store(tmp_path, owner_id=OWNER)
    store._ensure_chat(store._conn, str(GROUP))
    clock = Clock()
    mind = Mind(store)
    await mind.add_happening(GROUP, "group", "Kept", "still known", clock())
    await mind.add_happening(GROUP - 1, "group", "Gone", "forgotten by the old build", clock())
    store._conn.close()
    reopened = Store(tmp_path, owner_id=OWNER)
    try:
        gists = [row[0] for row in reopened._conn.execute("SELECT gist FROM mind")]
        assert gists == ["still known"]
    finally:
        reopened._conn.close()


# The quote filter fails closed (review of #386): a run of six copied words is a quote unless three of them are
# provably facts, a known name, a number or a time word. Small words count as copied; capitals prove nothing.
NOT_READY = "honestly i am not ready to tell him yet"


@pytest.mark.parametrize(("line", "message", "names", "drops"), [
    ("Mei said i am not ready to tell him yet", NOT_READY, (), True),
    ("Mei Said I Am Not Ready To Tell Him", NOT_READY, (), True),  # Title Case is no name
    ("Kian, I am not ready to tell Mei about the move", "kian i am not ready to tell mei about the move yet",
     ("Kian", "Mei"), True),  # padded with real names: still mostly copied
    ("Sam said the corner booth smelled like wet carpet last tuesday so sit upstairs",
     "honestly the corner booth smelled like wet carpet last tuesday so lets sit upstairs", (), True),
    ("Kian and Mei meet Jo at 5pm Friday", "kian and mei meet jo at 5pm friday", ("Kian", "Mei", "Jo"),
     False),  # known names and a number: facts
    ("Kian and Mei meet Jo at 5pm Friday", "kian and mei meet jo at 5pm friday", (), True),
    # LS-2's live rows: a place Dom does not know counts as copied, so these stay refused (privacy over recall)
    ("Nina booked pit 12 at East Coast Park for Sunday 2027-03-07 at 4pm and said the trivia gang can be invited",
     "we booked pit 12 at east coast park sunday 4pm, feel free to invite the trivia gang too", ("Nina", "Trivia Night"),
     True),
    ("The group's Saturday 10am climb moved from Westside to North Wall because Westside is closed for route setting.",
     "westside is closed for route setting saturday, we're switching to north wall 10am instead", (), True),
    ("Tonight's quiz is at the Red Lion at 7:30", "tonights quiz is at the red lion at 730", (), True),
    ("Quiz moved to 8pm at the Red Lion", "tonights quiz is at the red lion at 730", (), False),  # a paraphrase
])
def test_a_copied_run_is_a_quote_unless_it_is_mostly_known_names_numbers_and_times(line, message, names, drops):
    assert bool(filter_fact(line, [message], names)) is not drops
