"""The unread reads (dom/store/reading.py) against the rule they replaced, `_UNREAD_SQL`, and what they cost.

The rule is kept in dom/store/store.py as the reference: these tests run it directly over random chats and require the
same answer from every read the dashboard and the dispatcher share. SQLite virtual machine steps measure the work
without depending on the speed of the machine running the tests."""

import random
import sqlite3
import threading
from collections import defaultdict

import pytest

from dom.models import VISIBILITY_OWNER_PRIVATE
from dom.store import Store
from dom.store.store import _MESSAGE_COLUMNS_M, _PRIVATE_SCOPES, _UNREAD_SQL, ANSWERED_MOST

OWNER = 111
DM = str(OWNER)
GROUP = "-100"
NOW = "2026-12-21T10:00:00+00:00"
THREADS = (None, 0, 1, 2, 3, -5)  # General both ways, forum topics, a side thread
MEDIA = '{"kind": "photo", "file_id": "f"}'


def add_chat(store, chat_id, cursor=None, topics=None):
    """A chat row (`cursor` None leaves last_read_msg_id NULL) and its topic cursors, {thread_id: last_read_msg_id}."""
    with store._tx() as conn:
        conn.execute(
            "INSERT INTO chats (chat_id, chat_type, visibility_scope, last_read_msg_id, updated_at) VALUES (?, ?, ?, ?, ?)",
            (chat_id, "private" if chat_id == DM else "supergroup", "owner_dm" if chat_id == DM else f"chat:{chat_id}", cursor, NOW),
        )
        for thread, read in (topics or {}).items():
            conn.execute(
                "INSERT INTO chat_topic_reads (chat_id, thread_id, last_read_msg_id, updated_at) VALUES (?, ?, ?, ?)",
                (chat_id, thread, read, NOW),
            )


def add_messages(store, chat_id, rows):
    """rows: (msg_id, thread_id) or (msg_id, thread_id, {column: value}); a plain human message unless overridden."""
    with store._tx() as conn:
        for row in rows:
            msg_id, thread, extra = (*row, {})[:3] if len(row) == 2 else row
            values = {
                "chat_id": chat_id, "msg_id": msg_id, "thread_id": thread, "role": "user", "is_bot": 0,
                "is_deleted": 0, "is_command": 0, "sender_user_id": 7, "text": f"m{msg_id}", "created_at": NOW,
                "visibility_scope": f"chat:{chat_id}", "media_json": None, **extra,
            }
            conn.execute(
                f"INSERT INTO messages ({', '.join(values)}) VALUES ({', '.join('?' * len(values))})", tuple(values.values()),
            )


# ---- the reference: the old rule, run as it was -------------------------------------------------------------------


def legacy_rows(store, chat_id, thread_id=None, filter_thread=False):
    """Every row the old rule calls unread, as dicts, oldest first: nothing else applied but what all the reads share."""
    sql = (
        f"SELECT m.msg_id, m.thread_id, m.is_bot, m.visibility_scope, m.media_json, m.sender_user_id FROM messages m WHERE m.chat_id = ? "
        f"AND m.is_deleted = 0 AND m.is_command = 0 AND m.role = 'user' AND {_UNREAD_SQL} ORDER BY m.msg_id"
    )
    rows = [dict(r) for r in store._conn.execute(sql, (chat_id,))]
    if filter_thread:
        rows = [r for r in rows if r["thread_id"] == thread_id]  # None matches NULL only, as `IS NULL` does
    return rows


def visible(store, chat_id, rows):
    """What a read other than the owner's DM may show: no owner-private row."""
    if store._is_owner_chat(chat_id):
        return rows
    return [r for r in rows if r["visibility_scope"] not in _PRIVATE_SCOPES]


def expected_unread(store, chat_id, thread_id, filter_thread):
    rows = visible(store, chat_id, legacy_rows(store, chat_id, thread_id, filter_thread))
    return len(rows), (rows[-1]["msg_id"] if rows else None)


def check_same(store, chat_id):
    """Every shared read, in every topic it can be asked for and for all of them, against the old rule."""
    for thread, flt in [(None, False)] + [(t, True) for t in THREADS + (99,)]:
        count, newest = store._get_unread(chat_id, thread, flt)
        assert (count, newest.msg_id if newest else None) == expected_unread(store, chat_id, thread, flt), (thread, flt)

        humans = [r for r in legacy_rows(store, chat_id, thread, flt) if not r["is_bot"]]
        assert store._has_unread_human(chat_id, thread, flt) == bool(humans), (thread, flt)

        # `limit` newest unread, oldest first, those with an undescribed attachment (bots only when asked for)
        shown = visible(store, chat_id, legacy_rows(store, chat_id, thread, flt))
        for limit, bots in ((3, False), (50, True)):
            window = shown[-limit:]
            wanted = [r["msg_id"] for r in window if r["media_json"] and (bots or not r["is_bot"])]
            got = store._get_unread_media_to_describe(chat_id, limit, thread, flt, bots)
            assert [msg_id for msg_id, _ in got] == wanted, (thread, flt, limit, bots)

    # a turn answers the newest burst of one topic's humans up to the message that woke it
    for thread in THREADS:
        pool = [r for r in visible(store, chat_id, legacy_rows(store, chat_id, thread, True)) if not r["is_bot"]]
        for through in (-3, 5, 20, 1000):
            upto = [r for r in pool if r["msg_id"] <= through]
            burst = []  # the newest one's sender's run: no one else's in between (all sent at the same moment here)
            for r in reversed(upto):
                if burst and r["sender_user_id"] != burst[-1]["sender_user_id"]:
                    break
                burst.append(r)
            ids = [r["msg_id"] for r in reversed(burst[:ANSWERED_MOST])]
            assert [u.msg_id for u in store._unread_human_turn(chat_id, through, thread)] == ids, (thread, through)

    # unread by topic, the topics oldest first: how many, and the newest message of each
    groups = defaultdict(list)
    for r in visible(store, chat_id, legacy_rows(store, chat_id)):
        groups[r["thread_id"]].append(r["msg_id"])
    wanted = sorted(((ids[0], thread, len(ids), ids[-1]) for thread, ids in groups.items()))
    got = store._get_unread_topics(chat_id)
    assert [(t, n, m.msg_id) for t, n, m in got] == [(thread, n, last) for _, thread, n, last in wanted]


def random_chat(store, rnd, chat_id):
    """A chat in a state the code can reach, and some it can't: missing or NULL cursors, cursors above the newest id,
    topics with no row, ids that are zero, negative (a retired bot's) or arrive late, rows nobody reads."""
    pool = list(range(-6, 40))
    ids = rnd.sample(pool, rnd.randint(0, 30))  # inserted in a random order: some arrive after higher ids
    rows = []
    for msg_id in ids:
        extra = {
            "is_bot": int(rnd.random() < 0.2), "is_deleted": int(rnd.random() < 0.1), "is_command": int(rnd.random() < 0.1),
            "role": rnd.choice(["user"] * 8 + ["assistant", "event"]),
            "visibility_scope": rnd.choice([f"chat:{chat_id}"] * 3 + [VISIBILITY_OWNER_PRIVATE]),
            "media_json": rnd.choice([None, None, MEDIA]),
            "sender_user_id": rnd.choice([7, 7, 8]),
        }
        rows.append((msg_id, rnd.choice(THREADS), extra))
    rows += [(None, rnd.choice(THREADS), {}) for _ in range(rnd.randint(0, 2))]  # a row with no id is never unread
    rnd.shuffle(rows)
    add_messages(store, chat_id, rows)
    cursor = rnd.choice([None, 0, 5, 20, 45])
    topic_style = rnd.choice(["none", "none", "general", "some", "all"])
    topics = {}
    if topic_style != "none":
        chosen = (0,) if topic_style == "general" else THREADS[1:] + (7,)
        topics = {t: rnd.choice([0, 0, 3, 12, 25, 45]) for t in chosen if topic_style == "all" or rnd.random() < 0.5}
        if topic_style == "general":
            topics = {0: rnd.choice([0, 12, 45])}
    if rnd.random() < 0.9:
        add_chat(store, chat_id, cursor, topics)
    else:
        with store._tx() as conn:  # a chat with no row of its own still has messages, and topic rows
            for t, read in topics.items():
                conn.execute(
                    "INSERT INTO chat_topic_reads (chat_id, thread_id, last_read_msg_id, updated_at) VALUES (?, ?, ?, ?)",
                    (chat_id, t, read, NOW),
                )


@pytest.mark.parametrize("seed", range(60))
def test_every_shared_read_matches_the_old_rule(tmp_path, seed):
    rnd = random.Random(seed)
    store = Store(tmp_path, owner_id=OWNER)
    try:
        random_chat(store, rnd, DM if seed % 2 else GROUP)
        check_same(store, DM if seed % 2 else GROUP)
    finally:
        store.close()


# ---- named cases, each a rule the reads must keep ---------------------------------------------------------------------


def unread_ids(store, chat_id, thread=None, flt=False):
    return [r["msg_id"] for r in legacy_rows(store, chat_id, thread, flt)]


def test_a_chat_without_topic_rows_reads_from_its_own_cursor(store):
    add_chat(store, GROUP, 4)
    add_messages(store, GROUP, [(3, None), (4, None), (5, 2), (6, None)])
    assert store._get_unread(GROUP)[0] == 2 and store._get_unread(GROUP)[1].msg_id == 6
    assert store._get_unread(GROUP, 2, True)[0] == 1  # a topic follows the chat's cursor until it has a row
    assert [t for t, _, _ in store._get_unread_topics(GROUP)] == [2, None]
    check_same(store, GROUP)


def test_a_missing_chat_or_cursor_means_everything_after_zero_is_unread(store):
    add_messages(store, GROUP, [(-2, None), (0, None), (1, None), (2, 3)])  # no chats row at all
    assert store._get_unread(GROUP)[0] == 2
    add_chat(store, DM, None)  # NULL cursor
    add_messages(store, DM, [(-1, None), (1, None)])
    assert store._get_unread(DM)[0] == 1
    check_same(store, GROUP)
    check_same(store, DM)


def test_old_bot_ids_are_never_unread_and_never_hide_new_ones(store):
    add_chat(store, DM, 0, {0: 0})
    add_messages(store, DM, [(-400, None), (-399, None), (1, None), (2, None)])
    assert store._get_unread(DM)[0] == 2
    assert store._get_unread_topics(DM)[0][1] == 2
    check_same(store, DM)


def test_a_topic_without_a_row_is_unread_from_the_start_whatever_the_others_read(store):
    add_chat(store, GROUP, 30, {0: 30, 1: 30})
    add_messages(store, GROUP, [(i, 0 if i % 2 else 1) for i in range(1, 31)] + [(2 + 100, 5)])
    add_messages(store, GROUP, [(3 + 100, 5)])
    assert store._get_unread(GROUP)[0] == 2 and store._get_unread(GROUP, 5, True)[0] == 2
    with store._tx() as conn:  # an old message in a topic nobody has read, under every cursor there is
        conn.execute("UPDATE messages SET thread_id = 8 WHERE chat_id = ? AND msg_id = 4", (GROUP,))
    assert unread_ids(store, GROUP) == [4, 102, 103]
    assert store._get_unread(GROUP)[0] == 3 and store._get_unread(GROUP, 8, True)[1].msg_id == 4
    assert [(t, n) for t, n, _ in store._get_unread_topics(GROUP)] == [(8, 1), (5, 2)]
    check_same(store, GROUP)


def test_a_topic_cursor_of_zero_leaves_all_of_it_unread_beside_read_ones(store):
    add_chat(store, GROUP, 20, {0: 20, 1: 0, 2: 20})
    add_messages(store, GROUP, [(i, i % 3) for i in range(1, 21)])
    assert unread_ids(store, GROUP) == [i for i in range(1, 21) if i % 3 == 1]
    assert store._get_unread(GROUP, 1, True)[0] == 7
    assert store._get_unread(GROUP, None, True)[0] == 0 and store._get_unread(GROUP, 2, True)[0] == 0
    check_same(store, GROUP)


def test_late_messages_are_unread_only_past_their_topics_cursor(store):
    add_chat(store, GROUP, 10, {0: 10, 1: 6})
    add_messages(store, GROUP, [(10, None), (11, 1)])  # the newer ones first
    add_messages(store, GROUP, [(8, 1), (9, None)])  # then two that were slow to arrive: one read, one not
    assert unread_ids(store, GROUP) == [8, 11]
    assert (store._get_unread(GROUP)[0], store._get_unread(GROUP)[1].msg_id) == (2, 11)
    assert store._get_unread(GROUP, None, True)[0] == 0
    assert [u.msg_id for u in store._unread_human_turn(GROUP, 11, 1)] == [8, 11]
    check_same(store, GROUP)


def test_deleted_command_and_other_rows_are_not_counted(store):
    add_chat(store, GROUP, 0, {0: 0})
    add_messages(store, GROUP, [
        (1, None, {"is_deleted": 1}), (2, None, {"is_command": 1}), (3, None, {"role": "assistant"}),
        (4, None, {"role": "event"}), (5, None, {"is_bot": 1}), (6, None),
    ])
    assert unread_ids(store, GROUP) == [5, 6]
    assert store._get_unread(GROUP)[0] == 2
    assert store._has_unread_human(GROUP) and not store._has_unread_human(GROUP, 99, True)
    assert [u.msg_id for u in store._unread_human_turn(GROUP, 10, None)] == [6]
    check_same(store, GROUP)


def test_owner_private_rows_are_hidden_everywhere_but_the_owners_dm(store):
    for chat in (DM, GROUP):
        add_chat(store, chat, 0, {0: 0})
        add_messages(store, chat, [(1, None, {"visibility_scope": VISIBILITY_OWNER_PRIVATE}), (2, None, {"visibility_scope": VISIBILITY_OWNER_PRIVATE}), (3, None)])
    assert store._get_unread(DM)[0] == 3 and store._get_unread(GROUP)[0] == 1
    assert store._get_unread(GROUP)[1].msg_id == 3
    assert [u.msg_id for u in store._unread_human_turn(GROUP, 3, None)] == [3]
    assert [u.msg_id for u in store._unread_human_turn(DM, 3, None)] == [1, 2, 3]
    check_same(store, DM)
    check_same(store, GROUP)


def test_the_public_calls_answer_the_same(store):
    import asyncio

    add_chat(store, GROUP, 5, {0: 5, 1: 5})
    add_messages(store, GROUP, [(i, i % 2 or None) for i in range(1, 9)])

    async def ask():
        return (
            await store.get_unread(GROUP), await store.get_unread(GROUP, thread_id=1, filter_thread=True),
            await store.has_unread_human(GROUP), await store.get_unread_topics(GROUP),
            await store.unread_human_turn(GROUP, 8, None), await store.get_unread_media_to_describe(GROUP, 5),
        )

    (total, newest), (one, newest_one), human, topics, texts, media = asyncio.run(ask())
    assert (total, newest.msg_id, one, newest_one.msg_id, human) == (3, 8, 1, 7, True)
    assert [(t, n) for t, n, _ in topics] == [(None, 2), (1, 1)] and [item.text for item in texts] == ["m6", "m8"] and media == []


# ---- one snapshot ------------------------------------------------------------------------------------------------


READS = {
    "all": lambda s, c: s._get_unread(c),
    "topic": lambda s, c: s._get_unread(c, 1, True),
    "general": lambda s, c: s._get_unread(c, None, True),
    "topics": lambda s, c: s._get_unread_topics(c),
    "human": lambda s, c: s._has_unread_human(c),
    "turn": lambda s, c: s._unread_human_turn(c, 50, 1),
    "media": lambda s, c: s._get_unread_media_to_describe(c, 5),
}


@pytest.mark.parametrize("read", READS)
def test_a_read_is_one_statement(store, read):
    """Cursors and messages come out of one statement, so no write can fall between them."""
    add_chat(store, GROUP, 5, {0: 5, 1: 5})
    add_messages(store, GROUP, [(i, i % 2 or None) for i in range(1, 9)])
    seen = []
    store._conn.set_trace_callback(seen.append)
    try:
        READS[read](store, GROUP)
    finally:
        store._conn.set_trace_callback(None)
    assert len([s for s in seen if not s.startswith("--")]) == 1, seen


def test_a_writer_never_shows_a_cursor_that_is_older_than_the_messages_it_arrived_with(store):
    """Each write adds a message and moves the topic's cursor over it in one transaction, so a read, from the same
    database, never counts one unread. A cursor and messages read at different moments would."""
    add_chat(store, GROUP, 0, {0: 0, 1: 0})
    db_path = store.db_path
    stop = threading.Event()
    failures = []

    def write():
        conn = sqlite3.connect(db_path, isolation_level=None, timeout=30)
        try:
            for msg_id in range(1, 301):
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "INSERT INTO messages (chat_id, msg_id, thread_id, role, visibility_scope, text, created_at) "
                    "VALUES (?, ?, 1, 'user', ?, 'x', ?)", (GROUP, msg_id, f"chat:{GROUP}", NOW),
                )
                conn.execute("UPDATE chat_topic_reads SET last_read_msg_id = ? WHERE chat_id = ? AND thread_id = 1", (msg_id, GROUP))
                conn.execute("COMMIT")
        finally:
            stop.set()
            conn.close()

    writer = threading.Thread(target=write)
    writer.start()
    reads = 0
    while not stop.is_set() or reads < 50:
        for count in (store._get_unread(GROUP, 1, True)[0], store._get_unread(GROUP)[0], len(store._get_unread_topics(GROUP))):
            if count:
                failures.append(count)
        reads += 1
    writer.join()
    assert store._conn.execute("SELECT COUNT(*) FROM messages WHERE chat_id = ?", (GROUP,)).fetchone()[0] == 300
    assert not failures and reads >= 50


# ---- what they cost ---------------------------------------------------------------------------------------------


def steps(conn, fn):
    """SQLite virtual machine steps `fn` took, in tens: the same on every machine for the same data and SQLite."""
    ticks = 0

    def tick():
        nonlocal ticks
        ticks += 1
        return 0

    conn.set_progress_handler(tick, 10)
    try:
        fn()
    finally:
        conn.set_progress_handler(None, 0)
    return ticks


def old_get_unread(store, chat_id, thread=None, flt=False):
    where = "" if not flt else (" AND m.thread_id IS NULL" if thread is None else f" AND m.thread_id = {int(thread)}")
    return lambda: store._conn.execute(
        f"SELECT {_MESSAGE_COLUMNS_M}, COUNT(*) OVER () AS unread_count FROM messages m WHERE m.chat_id = ? "
        f"AND m.is_deleted = 0 AND m.is_command = 0 AND m.role = 'user' AND {_UNREAD_SQL}{where} "
        "ORDER BY m.msg_id DESC LIMIT 1", (chat_id,),
    ).fetchone()


def history(store, chat_id, size, topics=(), unread=3, unknown_topic=None):
    """`size` messages, all read but the last `unread`, spread over `topics` (None among them is General)."""
    cursor = size - unread
    add_chat(store, chat_id, cursor, {t or 0: cursor for t in topics} if topics else None)
    rows = [(i, topics[i % len(topics)] if topics else None) for i in range(1, size + 1)]
    if unknown_topic is not None:
        rows[size // 10] = (rows[size // 10][0], unknown_topic)
    add_messages(store, chat_id, rows)


def test_reading_a_chat_with_no_topic_rows_does_not_scale_with_its_history(tmp_path):
    cost = {}
    for size in (300, 3000):
        store = Store(tmp_path / str(size), owner_id=OWNER)
        history(store, DM, size)
        call = lambda: store._get_unread(DM)
        assert call()[0] == 3
        cost[size] = (steps(store._conn, call), steps(store._conn, old_get_unread(store, DM)))
        store.close()
    assert cost[3000][1] > 10 * cost[300][1] * 0.9  # the old rule did look at every row
    assert cost[3000][0] <= cost[300][0] + 5  # the new one looks at the unread ones
    assert cost[3000][0] * 100 < cost[3000][1]


def test_reading_one_topic_does_not_scale_with_the_history_before_its_cursor(tmp_path):
    cost = {}
    for size in (300, 3000):
        store = Store(tmp_path / str(size), owner_id=OWNER)
        history(store, GROUP, size, topics=(None, 1, 2, 3, 4))
        for thread, flt in ((None, True), (2, True), (None, False)):
            assert store._get_unread(GROUP, thread, flt)[0] == expected_unread(store, GROUP, thread, flt)[0]
        cost[size] = tuple(
            steps(store._conn, lambda t=t, f=f: store._get_unread(GROUP, t, f)) for t, f in ((None, True), (2, True))
        ) + (steps(store._conn, old_get_unread(store, GROUP, None, True)),)
        store.close()
    general, topic, old_general = cost[3000]
    assert general <= cost[300][0] + 5 and topic <= cost[300][1] + 5
    # (a topic with an id was already bounded: SQLite folds `thread_id = 2` into the old rule. General was not.)
    assert general * 100 < old_general


def test_reading_every_topic_costs_less_than_the_old_rule_and_stays_exact(tmp_path):
    """With topic rows a topic without one is unread from the start, so every topic at once still has to look under the
    lowest cursor for such a topic; it does so without a lookup per row, and stops at the first one it finds."""
    results = {}
    for name, unknown in (("clean", None), ("rowless topic", 7)):
        store = Store(tmp_path / name.replace(" ", "-"), owner_id=OWNER)
        history(store, GROUP, 3000, topics=(None, 1, 2, 3, 4), unknown_topic=unknown)
        new = steps(store._conn, lambda: store._get_unread(GROUP))
        old = steps(store._conn, old_get_unread(store, GROUP))
        count = store._get_unread(GROUP)[0]
        assert count == len(legacy_rows(store, GROUP)) == (4 if unknown else 3)
        results[name] = (new, old)
        store.close()
    clean, rowless = results["clean"], results["rowless topic"]
    assert clean[0] * 1.5 < clean[1]
    assert rowless[0] * 1.25 < rowless[1]


def test_a_large_backlog_only_needs_the_newest_message_body(store):
    history(store, GROUP, 3000, topics=(None,), unread=2998)
    for filtered in (False, True):
        count, newest = store._get_unread(GROUP, None, filtered)
        assert count == 2998 and newest.msg_id == 3000
        new = steps(store._conn, lambda: store._get_unread(GROUP, None, filtered))
        old = steps(store._conn, old_get_unread(store, GROUP, None, filtered))
        assert new * 1.5 < old


@pytest.mark.parametrize("topics", [(None,), (None, 1, 2, 3, 4)])
def test_reading_a_chat_whose_topics_are_all_read_does_not_scale_with_its_history(tmp_path, topics):
    """Most chats: a row for General and for every topic, and nothing unread below the lowest cursor."""
    cost = {}
    for size in (300, 3000):
        store = Store(tmp_path / str(size), owner_id=OWNER)
        history(store, GROUP, size, topics=topics)
        assert store._get_unread(GROUP)[0] == 3
        cost[size] = steps(store._conn, lambda: store._get_unread(GROUP))
        check_same(store, GROUP)
        store.close()
    assert cost[3000] <= cost[300] + 5


@pytest.mark.parametrize(("topics", "unknown"), [((None, 1, 2, 3, 4), 9), ((None, 1), 9), ((1, 2), None), ((None,), 9)])
def test_looking_for_a_topic_without_a_row_costs_little_beside_the_scan_it_may_save(tmp_path, topics, unknown):
    """Where the scan is still needed (a topic without a row, or no row for General), it is the plain scan and a few steps."""
    from dom.store import reading

    store = Store(tmp_path, owner_id=OWNER)
    history(store, GROUP, 3000, topics=topics, unknown_topic=unknown)
    scan = reading._FIRST_ROWLESS.partition(" THEN ")[2].removesuffix(" END)")
    guarded, plain = (
        steps(store._conn, lambda: store._conn.execute(f"SELECT {sql}", {"chat": GROUP}).fetchone())
        for sql in (reading._FIRST_ROWLESS, scan)
    )
    assert guarded <= plain + 60
    check_same(store, GROUP)
    store.close()
