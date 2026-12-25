"""What the chat list, an open chat's poll and a chat's own page read on every request: the same answers as the
room-by-room reads they replaced, for a cost that does not grow with the other rooms. Fictional chats only."""

import math
import random

import pytest

from dom.models import VISIBILITY_OWNER_PRIVATE, StoredMessage
from dom.store import Store
from dom.store.reading import PREVIEW_BATCH
from test_tracer import SAME_SITE, traced  # noqa: F401  (traced is a fixture)
from test_unread_queries import add_chat, add_messages, random_chat
from tghelpers import OWNER

GROUP, FRIEND = -5001, 2002
AT = "2026-12-21T10:00:00+00:00"


async def say(app, chat_id, msg_id, text="hello", **fields):
    await app.store.record_new_message(StoredMessage(**{
        "chat_id": str(chat_id), "role": "user", "text": text, "msg_id": msg_id, "sender_name": "Alex",
        "created_at": AT, "visibility_scope": app.store.visibility_for(chat_id), **fields,
    }))


async def more_rooms(app, start, stop):
    for n in range(start, stop):
        chat = -7000 - n if n % 2 else 7000 + n
        await app.store.set_chat_auth_status(chat, "approved", title=f"Room {n}")
        await say(app, chat, 1, f"room {n}")


@pytest.fixture
async def app(traced):  # noqa: F811
    app, _ = traced()
    await app.store.set_chat_auth_status(OWNER, "approved", title="Owner")
    await app.store.set_chat_auth_status(GROUP, "approved", title="Weekend crew")
    await app.store.set_chat_auth_status(FRIEND, "approved", title="Sam")
    for chat in (OWNER, GROUP, FRIEND):
        await say(app, chat, 1)
    return app


async def statements(app, client, path):
    """The statements one request ran on the store."""
    seen = []
    app.store._conn.set_trace_callback(seen.append)
    try:
        response = await client.get(path, headers=SAME_SITE)
    finally:
        app.store._conn.set_trace_callback(None)
    assert response.status_code == 200, response.text
    return [sql for sql in seen if not sql.startswith("--")]


# ---- cost ------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("path", [
    f"/api/talk?chat={GROUP}&after=0", f"/api/talk?chat={FRIEND}&after=0", "/api/talk?after=0",
    f"/api/chats/{GROUP}/messages", f"/api/chats/{FRIEND}/messages", f"/api/chats/{OWNER}/messages",
    f"/api/chats/{GROUP}/media", f"/api/chats/{OWNER}/media",
])
async def test_other_rooms_add_no_queries(app, browser, path):
    async with browser(app) as client:
        few = await statements(app, client, path)
        await more_rooms(app, 0, 20)
        many = await statements(app, client, path)
    assert len(many) == len(few), (len(few), len(many))


async def test_only_a_first_page_reads_every_room_and_it_does_so_once(app, browser):
    def lists(seen):
        return sum("last_activity" in sql for sql in seen)

    async with browser(app) as client:
        assert lists(await statements(app, client, f"/api/talk?chat={GROUP}")) == 1
        for path in (f"/api/talk?chat={GROUP}&after=0", f"/api/talk?chat={GROUP}&before=9",
                     f"/api/chats/{GROUP}/messages", f"/api/chats/{GROUP}/media"):
            assert lists(await statements(app, client, path)) == 0, path


@pytest.mark.parametrize("extra", [5, 20, 60])
async def test_the_list_reads_rooms_in_batches_that_release_the_store(app, browser, extra):
    async with browser(app) as client:
        few = await statements(app, client, "/api/chats/list?panel=false")
        await more_rooms(app, 0, extra)
        many = await statements(app, client, "/api/chats/list?panel=false")
        rooms = (await client.get("/api/chats/list?panel=false", headers=SAME_SITE)).json()["chats"]
    assert len(rooms) == 3 + extra and all(room["last"] for room in rooms)
    # The first three rooms fit one statement. Two per room would be 2 * extra more.
    assert len(many) - len(few) == math.ceil((3 + extra) / PREVIEW_BATCH) - 1


# ---- the same answers ------------------------------------------------------------------------------------------------


async def test_the_list_answers_what_each_room_answers_alone(app, browser):
    await say(app, OWNER, 2, "mine alone", visibility_scope=VISIBILITY_OWNER_PRIVATE)
    await say(app, GROUP, 2, "a later one", created_at="2026-12-21T11:00:00+00:00")
    await say(app, GROUP, 3, "only the owner may see this", visibility_scope=VISIBILITY_OWNER_PRIVATE)
    await say(app, FRIEND, 2, "taken back")
    app.store._conn.execute("UPDATE messages SET is_deleted = 1 WHERE text = 'taken back'")
    await app.store.record_chat_event(FRIEND, "a note, not a message")
    await app.store.set_chat_auth_status(-5002, "approved", title="Nobody spoke")
    await more_rooms(app, 0, 30)
    async with browser(app) as client:
        chats = (await client.get("/api/chats/list?panel=false", headers=SAME_SITE)).json()["chats"]
    order = {}
    for chat in chats:
        newest, _ = await app.store.get_recent_chat_messages(chat["id"], 1)
        order[chat["id"]] = (newest[0].created_at, newest[0].id) if newest else ("", 0)
        assert (chat["last"] and (chat["last"]["text"], chat["last"]["at"])) == (
            (newest[0].text, newest[0].created_at) if newest else None)
        assert chat["unread"] == (0 if chat["id"] == OWNER else (await app.store.get_unread(chat["id"]))[0])
    lines = {chat["id"]: chat["last"] and chat["last"]["text"] for chat in chats}
    assert (lines[OWNER], lines[GROUP], lines[FRIEND], lines[-5002]) == ("mine alone", "a later one", "hello", None)
    ids = [chat["id"] for chat in chats]
    assert ids[:2] == [OWNER, GROUP] and ids[-1] == -5002
    assert ids[1:] == sorted(ids[1:], key=order.get, reverse=True)


@pytest.mark.parametrize("seed", range(40))
async def test_batched_rooms_match_the_single_room_reads(tmp_path, seed):
    """Random topic cursors, private, deleted, command, event and retired-bot rows, several rooms to a batch."""
    rnd = random.Random(seed)
    store = Store(tmp_path, owner_id=OWNER)
    rooms = [str(OWNER), str(FRIEND), "-100", "-200", "-300"]
    try:
        for room in rooms:
            random_chat(store, rnd, room)
        store._conn.execute("UPDATE messages SET pac_seen = 2 WHERE id % 5 = 0")  # a withdrawn reply stays withdrawn
        rnd.shuffle(rooms)
        found = await store.chat_previews([*rooms, "-999"])
        assert set(found) == {*rooms, "-999"} and found["-999"] == (0, None)
        for room in rooms:
            newest, _ = await store.get_recent_chat_messages(room, 1)
            unread = 0 if room == str(OWNER) else (await store.get_unread(room))[0]
            assert found[room] == (unread, newest[0] if newest else None), room
    finally:
        store.close()


async def test_a_batch_costs_no_more_work_than_the_single_reads(tmp_path):
    """Beyond the single reads, a batch may take a few steps a room to put its statement together, and neither grows with the
    rooms' histories."""
    costs = {}
    for size in (200, 2000):
        store = Store(tmp_path / str(size), owner_id=OWNER)
        rooms = [str(-100 - n) for n in range(12)]
        for n, room in enumerate(rooms):  # half of them with topics, a few messages unread
            add_chat(store, room, size - 3, {0: size - 3, 1: size - 3} if n % 2 else None)
            add_messages(store, room, [(i, i % 2 or None) for i in range(1, size + 1)])
        ticks = 0

        def tick():
            nonlocal ticks
            ticks += 1
            return 0

        async def single():
            return {room: ((await store.get_unread(room))[0], (await store.get_recent_chat_messages(room, 1))[0][0])
                    for room in rooms}

        try:
            cost, answers = [], []
            for read in (single, lambda: store.chat_previews(rooms)):
                ticks = 0
                store._conn.set_progress_handler(tick, 10)
                answers.append(await read())
                store._conn.set_progress_handler(None, 0)
                cost.append(ticks)
            assert answers[0] == answers[1] and answers[0][rooms[0]][0] == 3
            assert cost[1] <= cost[0] + 4 * len(rooms), cost
            costs[size] = cost
        finally:
            store.close()
    assert all(long <= short + 5 for short, long in zip(costs[200], costs[2000])), costs


# ---- who may be read -------------------------------------------------------------------------------------------------


async def codes(client, chat):
    return tuple([(await client.get(path, headers=SAME_SITE)).status_code for path in (
        f"/api/talk?chat={chat}", f"/api/talk?chat={chat}&after=0", f"/api/chats/{chat}/messages", f"/api/chats/{chat}/media",
    )])


async def test_a_room_that_leaves_the_list_leaves_the_poll_at_once(app, browser):
    """Talk refuses anything unlisted; a chat's own page still opens for one Dom can't reach, hidden or not."""
    async with browser(app) as client:
        for chat in (GROUP, FRIEND):
            assert await codes(client, chat) == (200,) * 4
            for status in ("pending_approval", "ignored", "left"):
                await app.store.set_chat_auth_status(chat, status)
                assert await codes(client, chat) == (404,) * 4, status
            await app.store.set_chat_auth_status(chat, "approved")
            await app.store.set_chat_reachable(chat, False, "blocked")
            assert await codes(client, chat) == (404, 404, 200, 200)
            await app.store.hide_chat(chat)
            assert await codes(client, chat) == (404, 404, 200, 200)
            await app.store.set_chat_reachable(chat, True)
        assert await codes(client, -4040) == (404,) * 4


async def test_an_upgraded_groups_old_id_still_opens_the_supergroup_in_talk(app, browser):
    new = -1005001
    await app.store.migrate_chat(GROUP, new)
    await say(app, new, 1, "in the supergroup")
    async with browser(app) as client:
        page = (await client.get(f"/api/talk?chat={GROUP}&after=0", headers=SAME_SITE)).json()
        assert page["chat_id"] == new and page["full"] is False
        assert "in the supergroup" in [message["text"] for message in page["messages"]]
        assert await codes(client, GROUP) == (200, 200, 404, 404)  # the page of a chat takes its current id only
        await app.store.set_chat_auth_status(new, "ignored")
        assert await codes(client, GROUP) == (404,) * 4


async def test_your_dm_opens_in_full_with_or_without_a_row(app, browser):
    async with browser(app) as client:
        assert (await client.get(f"/api/chats/{OWNER}/messages", headers=SAME_SITE)).json()["full"] is True
        app.store._conn.execute("DELETE FROM chats WHERE chat_id = ?", (str(OWNER),))
        assert await codes(client, OWNER) == (200,) * 4
        assert (await client.get(f"/api/chats/{OWNER}/messages", headers=SAME_SITE)).json()["full"] is True
        await app.store.set_chat_auth_status(OWNER, "ignored")
        assert await codes(client, OWNER) == (200, 200, 404, 404)


async def test_a_friends_and_a_groups_page_stay_one_line_and_page_back(app, browser):
    for chat in (GROUP, FRIEND):
        await say(app, chat, 2, "long words " * 40)
        await say(app, chat, 3, "only the owner may see this", visibility_scope=VISIBILITY_OWNER_PRIVATE)
    async with browser(app) as client:
        for chat in (GROUP, FRIEND):
            page = (await client.get(f"/api/chats/{chat}/messages?limit=1", headers=SAME_SITE)).json()
            assert page["full"] is False and page["has_more"] is True and page["messages"][0]["text"].endswith("…")
            older = (await client.get(
                f"/api/chats/{chat}/messages?limit=1&before={page['next_before']}", headers=SAME_SITE)).json()
            assert [m["text"] for m in older["messages"]] == ["hello"] and older["has_more"] is False
