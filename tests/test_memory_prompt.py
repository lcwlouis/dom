"""What the prompt sees of layered memory (spec §5, §7): owner-DM facts never in a group or a friend's DM, a friend's
DM facts only there, Dom's feelings never as facts, the cache held steady, and a removal or narrowing taking effect
at once."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from tghelpers import FINAL, FRIEND, GROUP, OWNER, drain_dispatch, turn_requests

from dom.memory import db, engine, migrate, recall
from dom.memory import prompt as layered
from dom.models import StoredMessage
from dom.presence import parse_habits
from dom.prompt import FRAME_LAYERED, PromptCache


def recall_and_count(conn, owner, scope, chat, people, texts, loaded):
    """A turn's recall whose reply then reached the chat: the block, with its uses counted."""
    block, uses = recall._recall(conn, owner, scope, chat, people, texts, loaded)
    recall.count_uses(conn, uses, owner, chat)
    return block


BASE = datetime(2025, 12, 1, 10, 0, tzinfo=timezone.utc)
OTHER = 333


def tx(store, fn):
    with store._tx() as conn:
        return fn(conn)


def add(store, page, text, *, layer="warm", override=None, source_chat=None, kind="owner", actor="owner",
        message_ids=(), voice="said"):
    def run(conn):
        unit = engine.open_unit(conn, actor, "test")
        entity = {
            "owner": lambda: db.owner_entity(conn, OWNER),
            "friend": lambda: db.person_entity(conn, OWNER, FRIEND, "Fran"),
            "other": lambda: db.person_entity(conn, OWNER, OTHER, "Ola"),
            "group": lambda: db.group_entity(conn, OWNER, GROUP, "Study Group"),
            "topic": lambda: db.ensure_entity(conn, "topic", "general", "Shared notes", str(OWNER)),
        }[page]()
        source_kind = "chat" if source_chat is not None else kind
        return unit.add(entity, text, voice=voice, source_kind=source_kind, source_chat_id=source_chat, layer=layer,
                        override=override, message_ids=message_ids)
    return tx(store, run)


def human(store, chat_id, sender, text):
    cur = store._conn.execute(
        "INSERT INTO messages (chat_id, msg_id, role, visibility_scope, text, created_at, sender_user_id) VALUES "
        "(?, (SELECT COALESCE(MAX(msg_id), 1000) + 1 FROM messages WHERE chat_id = ?), 'user', 'x', ?, ?, ?)",
        (str(chat_id), str(chat_id), text, BASE.isoformat(), sender))
    return cur.lastrowid


@pytest.fixture
def store(make_app):
    return make_app().store


def view(store, scope, chat_id, participants=()):
    return tx(store, lambda conn: layered.render(conn, OWNER, scope, chat_id, list(participants)))


def everything(v):
    return v.shared + "\n" + "\n".join(f"{k}\n{t}" for k, t in v.notes.items())


def seed(store):
    add(store, "owner", "OWNER-HOT allergic to peanuts", layer="hot")  # owner-DM only by the floor
    add(store, "owner", "OWNER-WARM saving for a flat")
    add(store, "topic", "SHARED-HOT the climbing group meets Thursdays", layer="hot", override="any")
    msg = human(store, FRIEND, FRIEND, "I'm moving to oslo")
    add(store, "friend", "FRIEND-DM moving to Oslo", source_chat=str(FRIEND), actor="memory_pass", message_ids=[msg])
    gmsg = human(store, GROUP, FRIEND, "I'm vegetarian")
    add(store, "friend", "GROUP-SAID vegetarian", source_chat=str(GROUP), actor="memory_pass", message_ids=[gmsg])
    add(store, "friend", "FRIEND-ANY loves cats", override="any")
    add(store, "group", "GROUP-PAGE dinners on Fridays", source_chat=str(GROUP), actor="memory_pass",
        message_ids=[gmsg])
    add(store, "other", "OTHER-ANY plays chess", override="any")
    store._conn.execute("INSERT INTO dom_reflections (about_entity_id, text, created_at) VALUES (NULL, "
                        "'DOM-FEELING I find Fran tiring', 'now')")


def test_the_owner_dm_sees_everything_it_should(store):
    seed(store)
    text = everything(view(store, "owner_dm", OWNER, [OWNER]))
    for marker in ("OWNER-HOT", "OWNER-WARM", "SHARED-HOT"):
        assert marker in text
    assert "DOM-FEELING" not in text


def test_a_group_never_sees_owner_dm_or_friend_dm_facts(store):
    seed(store)
    text = everything(view(store, "group", GROUP, [FRIEND]))
    for marker in ("SHARED-HOT", "GROUP-SAID", "FRIEND-ANY", "GROUP-PAGE"):
        assert marker in text, marker
    for marker in ("OWNER-HOT", "OWNER-WARM", "FRIEND-DM", "OTHER-ANY", "DOM-FEELING"):
        assert marker not in text, marker


def test_a_friends_dm_sees_only_its_own_and_anywhere_facts(store):
    seed(store)
    text = everything(view(store, "friend_dm", FRIEND, [FRIEND]))
    for marker in ("FRIEND-DM", "FRIEND-ANY", "SHARED-HOT"):
        assert marker in text, marker
    for marker in ("OWNER-HOT", "OWNER-WARM", "GROUP-SAID", "GROUP-PAGE", "OTHER-ANY", "DOM-FEELING"):
        assert marker not in text, marker
    other = everything(view(store, "friend_dm", OTHER, [OTHER]))
    assert "OTHER-ANY" in other and "FRIEND" not in other


def test_the_shared_block_is_the_same_in_every_chat(store):
    seed(store)
    assert view(store, "owner_dm", OWNER).shared == view(store, "group", GROUP, [FRIEND]).shared == view(
        store, "friend_dm", OTHER, [OTHER]).shared
    assert "SHARED-HOT" in view(store, "group", GROUP).shared
    assert "OWNER" not in view(store, "group", GROUP).shared


def test_rendering_is_deterministic_and_marks_who_said_it(store):
    seed(store)
    add(store, "owner", "Prefers short replies before 9am", voice="inferred", kind="owner")
    a, b = view(store, "owner_dm", OWNER, [OWNER]), view(store, "owner_dm", OWNER, [OWNER])
    assert a == b
    assert "- [Dom inferred] Prefers short replies before 9am" in everything(a)


def snapshot(cache, store, scope, chat_id, participants, now, app_home):
    return cache.snapshot(app_home, scope, chat_id, participants, now, layered=view(store, scope, chat_id, participants))


def test_the_cache_holds_new_facts_for_the_turn_note_and_reloads_on_removal(make_app):
    app = make_app()
    store = app.store
    seed(store)
    cache, now = PromptCache(), BASE
    first = snapshot(cache, store, "group", GROUP, [FRIEND], now, app.home)
    msg = human(store, GROUP, FRIEND, "we also like board games")
    new = add(store, "group", "GROUP-NEW likes board games", source_chat=str(GROUP), actor="memory_pass",
              message_ids=[msg])
    second = snapshot(cache, store, "group", GROUP, [FRIEND], now + timedelta(minutes=5), app.home)
    assert second.notes_blocks == first.notes_blocks  # held: the prefix bytes stay
    assert "GROUP-NEW" in second.changed_block(timezone.utc)
    # narrowing a held fact to the owner's DM must take effect now, never be held
    vegetarian = store._conn.execute("SELECT id FROM memory_facts WHERE text LIKE 'GROUP-SAID%'").fetchone()[0]
    tx(store, lambda conn: engine.open_unit(conn, "owner", "x").set_visibility(vegetarian, "owner_dm"))
    third = snapshot(cache, store, "group", GROUP, [FRIEND], now + timedelta(minutes=10), app.home)
    held = "\n".join(third.notes_blocks)
    assert "GROUP-SAID" not in held and "GROUP-NEW" in held
    assert not third.changed
    # a demotion out of Always in mind reloads the shared block at once
    shared = store._conn.execute("SELECT id FROM memory_facts WHERE text LIKE 'SHARED-HOT%'").fetchone()[0]
    tx(store, lambda conn: engine.open_unit(conn, "auto_demote", "x").set_layer(shared, "warm"))
    fourth = snapshot(cache, store, "group", GROUP, [FRIEND], now + timedelta(minutes=15), app.home)
    assert "SHARED-HOT" not in fourth.memory_text
    assert new


def test_recall_finds_unloaded_facts_by_word_and_respects_the_floor(store):
    seed(store)
    loaded = view(store, "group", GROUP, [FRIEND]).loaded
    found = tx(store, lambda conn: recall.recall(conn, OWNER, "group", GROUP, [FRIEND], ["saving for a flat?"], loaded))
    assert found == []  # an owner-DM fact never comes back in a group, even when named
    loaded = view(store, "owner_dm", OWNER, [OWNER]).loaded
    add(store, "friend", "FRIEND-OSLO-PLANS flat hunting in Oslo", override="any")
    found = tx(store, lambda conn: recall.recall(conn, OWNER, "owner_dm", OWNER, [OWNER], ["how is oslo going"], loaded))
    assert [f["text"] for f in found][:1] == ["FRIEND-OSLO-PLANS flat hunting in Oslo"] or any(
        "Oslo" in f["text"] for f in found)


def test_recall_ignores_fts_syntax_in_messages(store):
    seed(store)
    found = tx(store, lambda conn: recall.recall(conn, OWNER, "owner_dm", OWNER, [OWNER],
                                                 ['peanuts" OR text:* NEAR(', "AND NOT"], frozenset()))
    assert all("peanuts" in f["text"] for f in found)


# ---- end to end: a turn with layered memory on ------------------------------------------------------


def _msg(n, *, chat_id, sender, text):
    return StoredMessage(
        chat_id=str(chat_id), msg_id=n, sender_user_id=sender, sender_name="Owner" if sender == OWNER else "Fran",
        role="user", visibility_scope=f"chat:{chat_id}", text=text, created_at=(BASE + timedelta(minutes=n)).isoformat(),
    )


async def layered_app(make_app, contents):
    app = make_app(contents=contents)
    app.config = app.config.model_copy(update={"memory": app.config.memory.model_copy(update={"layered": True})})
    from dom.memory import service

    await service.start(app)
    assert migrate.migrated(app.store._conn)
    return app


async def _turn(app, chat_id, sender, n, text="hi", *, minutes=2):
    app.dispatch.now.advance(minutes=minutes)
    await app.store.record_new_message(_msg(n, chat_id=chat_id, sender=sender, text=text))
    await app.dispatch.tick()
    await drain_dispatch(app.dispatch)


async def test_a_turn_reads_layered_memory_and_a_group_turn_leaks_nothing(make_app):
    app = await layered_app(make_app, (FINAL, FINAL, FINAL))
    seed(app.store)
    (app.home.root / "private").mkdir(exist_ok=True)
    (app.home.root / "private/NOTES.md").write_text("- LEGACY-NOTE never read once moved\n")
    await app.store.set_chat_auth_status(OWNER, "approved", title="Owner")
    await app.store.set_chat_auth_status(GROUP, "approved", title="Study Group")
    await app.dispatch.presence.wake(OWNER, parse_habits(""))
    await app.dispatch.presence.wake(GROUP, parse_habits(""))
    await _turn(app, OWNER, OWNER, 1, "saving for a flat, any tips?", minutes=0)
    await _turn(app, GROUP, FRIEND, 2, "anyone up for climbing?")
    requests = turn_requests(app)
    owner_req = next(r for r in requests if f'<chat_window chat_id="{OWNER}"' in r["messages"][1]["content"])
    group_req = next(r for r in requests if f'<chat_window chat_id="{GROUP}"' in r["messages"][1]["content"])
    owner_text = owner_req["messages"][0]["content"] + owner_req["messages"][1]["content"]
    group_text = group_req["messages"][0]["content"] + group_req["messages"][1]["content"]
    assert FRAME_LAYERED in owner_req["messages"][0]["content"]
    assert '<always_in_mind scope="shared">' in owner_text and "OWNER-HOT" in owner_text
    assert "OWNER-WARM" in owner_text
    assert "LEGACY-NOTE" not in owner_text
    def shared(req):
        return req["messages"][0]["content"].partition("</always_in_mind>")[0]

    assert shared(owner_req) == shared(group_req)  # one shared prefix, up to the per-scope capability sheet
    for marker in ("OWNER-HOT", "OWNER-WARM", "FRIEND-DM", "OTHER-ANY", "DOM-FEELING", "LEGACY-NOTE"):
        assert marker not in group_text, marker
    assert "GROUP-PAGE" in group_text and "SHARED-HOT" in group_text


async def test_search_indexes_facts_not_old_notes_and_forget_clears_it(make_app):
    from dom.knowledge import LAYERED_FILE, KnowledgeIndex

    app = make_app()
    (app.home.root / "private").mkdir(exist_ok=True)
    (app.home.root / "private/NOTES.md").write_text("- OLD-NOTE-LINE\n")
    index = KnowledgeIndex(app.store, app.home)
    await index.refresh()
    conn = app.store._conn
    assert conn.execute("SELECT COUNT(*) FROM knowledge_facts WHERE file = 'private/NOTES.md'").fetchone()[0] == 1
    seed(app.store)
    said = human(app.store, OWNER, OWNER, "please forget this later")
    conn.execute("UPDATE messages SET excluded_from_memory = 1 WHERE id = ?", (said,))
    dom_reply = conn.execute(
        "INSERT INTO messages (chat_id, msg_id, role, visibility_scope, text, created_at) VALUES (?, 5000, 'assistant', "
        "'x', 'I had dumplings', ?)", (str(OWNER), BASE.isoformat())).lastrowid
    index.layered_owner = OWNER
    await index.refresh()
    rows = {r[0]: (r[1], r[2], r[3]) for r in conn.execute(
        "SELECT text, private, source_chat, memory_fact_id FROM knowledge_facts WHERE file = ?", (LAYERED_FILE,))}
    assert conn.execute("SELECT COUNT(*) FROM knowledge_facts WHERE file = 'private/NOTES.md'").fetchone()[0] == 0
    assert rows["OWNER-HOT allergic to peanuts"][:2] == (1, None)
    assert rows["FRIEND-DM moving to Oslo"][:2] == (0, str(FRIEND))
    assert rows["SHARED-HOT the climbing group meets Thursdays"][:2] == (0, None)
    assert not any("DOM-FEELING" in text for text in rows)
    assert conn.execute("SELECT COUNT(*) FROM knowledge_facts WHERE message_id = ?", (said,)).fetchone()[0] == 0
    assert conn.execute("SELECT sender_role FROM knowledge_facts WHERE message_id = ?", (dom_reply,)).fetchone()[0] == "assistant"
    hits = await index.search("peanuts", requester_chat_id=GROUP, participants=[FRIEND])
    assert not hits  # an owner-DM fact never comes back to a group's search
    hits = await index.search("peanuts", requester_chat_id=OWNER, owner=True)
    assert any("peanuts" in h.text for h in hits)
    fact_id = rows["OWNER-HOT allergic to peanuts"][2]
    tx(app.store, lambda c: engine.forget_fact(c, fact_id))
    await index.refresh()
    assert not await index.search("peanuts", requester_chat_id=OWNER, owner=True)


# ---- review findings (PR #294) ---------------------------------------------------------------------------------


async def test_search_rechecks_each_fact_so_a_narrowing_or_an_edit_counts_at_once(make_app):
    """The index may lag the tables (it refreshes after a pass): a fact narrowed, edited or moved to Archive since
    must not come back from search, and an Anywhere fact about a person needs them in the chat."""
    from dom.knowledge import KnowledgeIndex

    app = make_app()
    seed(app.store)
    index = KnowledgeIndex(app.store, app.home)
    index.layered_owner = OWNER
    await index.refresh()
    rows = {r[0]: r[1] for r in app.store._conn.execute("SELECT text, id FROM memory_facts")}
    assert await index.search("climbing", requester_chat_id=GROUP, participants=[FRIEND])
    tx(app.store, lambda c: engine.open_unit(c, "owner", "narrow").set_visibility(
        rows["SHARED-HOT the climbing group meets Thursdays"], "owner_dm"))
    assert not await index.search("climbing", requester_chat_id=GROUP, participants=[FRIEND])
    assert await index.search("climbing", requester_chat_id=OWNER, owner=True)
    # An Anywhere fact about Ola: only where Ola is.
    assert not await index.search("chess", requester_chat_id=GROUP, participants=[FRIEND])
    assert await index.search("chess", requester_chat_id=GROUP, participants=[FRIEND, OTHER])
    # An edited fact: the old words no longer find it.
    tx(app.store, lambda c: engine.open_unit(c, "owner", "edit").correct(rows["FRIEND-ANY loves cats"], "FRIEND-ANY loves dogs"))
    assert not await index.search("cats", requester_chat_id=GROUP, participants=[FRIEND])
    assert not await index.search("cats", requester_chat_id=OWNER, owner=True)
    # Archive only is not searched.
    tx(app.store, lambda c: engine.open_unit(c, "owner", "cold").set_layer(rows["GROUP-PAGE dinners on Fridays"], "cold"))
    assert not await index.search("dinners", requester_chat_id=GROUP, participants=[FRIEND])


def test_an_owners_anywhere_fact_is_not_in_the_shared_block_and_needs_the_owner_present(store):
    add(store, "owner", "OWNER-ANY had surgery", layer="hot", override="any")
    assert "OWNER-ANY" not in view(store, "group", GROUP, [FRIEND]).shared
    assert "OWNER-ANY" not in everything(view(store, "friend_dm", FRIEND, [FRIEND]))
    assert "OWNER-ANY" in everything(view(store, "group", GROUP, [FRIEND, OWNER]))


def test_recall_does_not_reshuffle_a_full_page(store):
    """Page membership must not depend on what recall just touched, or each recall would reload the prompt."""
    for n in range(layered.PERSON_PAGE_CAP + 5):
        add(store, "friend", f"FRIEND-FACT {n} wq{n:02d}q", override="any")
    before = view(store, "group", GROUP, [FRIEND])
    shown = before.notes[next(k for k in before.notes if k.startswith(layered.PAGE_PREFIX))]
    hidden = next(n for n in range(layered.PERSON_PAGE_CAP + 5) if f"wq{n:02d}q" not in shown)
    out = tx(store, lambda c: recall_and_count(c, OWNER, "group", GROUP, [FRIEND], [f"wq{hidden:02d}q"], before.loaded))
    assert f"wq{hidden:02d}q" in out
    assert view(store, "group", GROUP, [FRIEND]).notes == before.notes


def test_two_people_with_the_same_name_keep_their_own_pages(store):
    def both(conn):
        a = db.person_entity(conn, OWNER, FRIEND, "Sam")
        b = db.person_entity(conn, OWNER, OTHER, "Sam")
        unit = engine.open_unit(conn, "owner", "t")
        unit.add(a, "SAM-ONE likes tea", voice="said", source_kind="owner", override="any")
        unit.add(b, "SAM-TWO likes coffee", voice="said", source_kind="owner", override="any")
    tx(store, both)
    text = everything(view(store, "group", GROUP, [FRIEND, OTHER]))
    assert "SAM-ONE" in text and "SAM-TWO" in text
    blocks = [layered.format_block(k, v) for k, v in view(store, "group", GROUP, [FRIEND, OTHER]).notes.items()]
    assert sum('<page about="Sam">' in b for b in blocks if b) == 2


async def test_a_reminder_uses_layered_memory_not_the_old_notes(make_app):
    app = await layered_app(make_app, {"memory/MEMORY.md": "- OLD-MEMORY-LINE\n"})
    from dom.memory import prompt as memory_prompt

    context = await memory_prompt.owner_context(app)
    assert context is not None
    memory_text, blocks = context
    assert memory_prompt.is_layered_prefix(memory_text) and "OLD-MEMORY-LINE" not in "\n".join(blocks)


async def test_a_reminder_never_loads_the_old_notes_into_the_shared_prompt_cache(make_app, monkeypatch):
    """The prompt cache's notes snapshot is shared with every chat's turn (and the Context page): with layered memory a
    reminder must not refill it with the frozen MEMORY.md, so its legacy view is never read."""
    from tghelpers import OWNER

    app = await layered_app(make_app, {"memory/MEMORY.md": "- OLD-MEMORY-LINE\n"})
    read: list[str] = []
    cache = app.dispatch.prompt_cache
    monkeypatch.setattr(cache, "memory_text", lambda *args, **kwargs: read.append("legacy") or "")
    seen: list[str] = []

    async def complete(messages, *_args, **_kwargs):
        seen.append(str(messages))
        return {"content": "Water the plants"}

    monkeypatch.setattr(app.client, "complete", complete)
    await app.dispatch.reminders._in_character(OWNER, "Water the plants", app.dispatch.now().isoformat())
    assert seen and read == [] and "OLD-MEMORY-LINE" not in seen[0]


def test_the_layered_frame_replaced_both_sentences():
    from dom.prompt import FRAME

    assert FRAME_LAYERED != FRAME
    assert "Files below are your own notes and memory." not in FRAME_LAYERED
    assert "<recalled_memory> are your memory." in FRAME_LAYERED
