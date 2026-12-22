"""Progress, ordering and work bounds for embedding backfills, with no remote provider."""

from dom.config import ProviderEndpoint
from dom.embedding import EmbeddingBatch, EmbeddingRouter
from dom.knowledge import BATCH_SIZE, PROBE_TEXT, KnowledgeIndex, _hash


class Embeddings:
    endpoint = ProviderEndpoint(base_url="https://embed.test/v1", model="fixture")
    model_key = "batch-test"
    available = True

    def __init__(self, on_call=None):
        self.calls = []
        self.on_call = on_call

    async def embed(self, texts):
        self.calls.append(texts)
        if self.on_call:
            await self.on_call(len(self.calls))
        return EmbeddingBatch(self.model_key, self.endpoint.model, tuple((1.0, 0.0) for _ in texts))


def seed(conn, texts):
    conn.executemany(
        "INSERT INTO knowledge_facts(source_key,source_kind,text,content_hash) VALUES (?, 'note', ?, ?)",
        [(f"note:{i}", text, _hash(text)) for i, text in enumerate(texts)],
    )


async def test_indexing_more_facts_does_not_scan_the_whole_graph_for_each_batch(make_app, tmp_path):
    async def steps(size):
        app = make_app(home=tmp_path / str(size))
        provider = Embeddings()
        index = KnowledgeIndex(app.store, app.home, EmbeddingRouter(provider))
        texts = [f"item-{i}" for i in range(size)]
        with app.store._tx() as conn:
            seed(conn, [text for text in texts for _ in range(2)])
        ticks = 0

        def tick():
            nonlocal ticks
            ticks += 1
            return 0

        conn.set_progress_handler(tick, 100)
        try:
            assert await index._index_provider(provider, rebuild=False)
            assert index._ready(provider.model_key, provider.endpoint.model)
        finally:
            conn.set_progress_handler(None, 0)
        assert [t for batch in provider.calls for t in batch] == [PROBE_TEXT, *texts]
        assert (await index.progress())["done"] == size
        return 100 * ticks

    small, large = await steps(128), await steps(512)
    # Count SQLite instructions rather than elapsed time. Leave room for planner and version differences.
    assert 0 < large < 6 * small, (small, large)


async def test_deleted_and_reused_ids_during_embedding_are_reconciled(make_app):
    app = make_app()
    conn = app.store._conn
    texts = [f"item-{i}" for i in range(BATCH_SIZE * 2)]
    seed(conn, texts)

    async def edit(number):
        if number == 1:
            # A note was forgotten and the remaining file rewritten with lower row ids during the call.
            with app.store._tx() as db:
                db.execute("DELETE FROM knowledge_facts")
                seed(db, ["new", texts[1], "new", texts[3]])
        elif number == 2:
            progress = await index.progress()
            assert (progress["done"], progress["left"], progress["state"]) == (2, 1, "running")

    provider = Embeddings(edit)
    index = KnowledgeIndex(app.store, app.home, EmbeddingRouter(provider))
    assert await index._index_provider(provider, rebuild=False)
    assert provider.calls == [[PROBE_TEXT, *texts[:BATCH_SIZE]], ["new"]]
    assert {row[0] for row in conn.execute("SELECT content_hash FROM knowledge_vectors")} == {
        _hash(t) for t in ("new", texts[1], texts[3])
    }
    assert index._ready(provider.model_key, provider.endpoint.model)
    assert (await index.progress())["done"] == 3


async def test_active_complete_index_needs_no_state_rewrites(make_app):
    app = make_app()
    provider = Embeddings()
    index = KnowledgeIndex(app.store, app.home, EmbeddingRouter(provider))
    seed(app.store._conn, ["same", "same"])
    assert await index._index_provider(provider, rebuild=False)
    index._activate([provider], False)
    changes = app.store._conn.total_changes
    assert await index._index_provider(provider, rebuild=False)
    index._activate([provider], False)
    assert app.store._conn.total_changes == changes
    assert provider.calls == [[PROBE_TEXT, "same"]]


async def test_wrong_model_vectors_never_count_as_ready_or_skip_embedding(make_app):
    app = make_app()
    provider = Embeddings()
    index = KnowledgeIndex(app.store, app.home, EmbeddingRouter(provider))
    seed(app.store._conn, ["updated"])
    assert await index._index_provider(provider, rebuild=False)
    app.store._conn.execute("UPDATE knowledge_vectors SET model_id='other'")
    assert not index._ready(provider.model_key, provider.endpoint.model)
    assert await index._index_provider(provider, rebuild=False)
    assert index._ready(provider.model_key, provider.endpoint.model)
    assert provider.calls == [[PROBE_TEXT, "updated"]] * 2


async def test_unswept_ineligible_messages_never_go_to_an_embedding_provider(make_app):
    from dom.models import StoredMessage

    app = make_app()
    provider = Embeddings()
    index = KnowledgeIndex(app.store, app.home, EmbeddingRouter(provider))
    for number, text in enumerate(("no longer here", "private status", "forgotten", "still here"), 1):
        await app.store.record_new_message(StoredMessage(
            chat_id="-2001", msg_id=number, role="user", text=text, visibility_scope="chat:-2001",
            created_at="2026-11-26T01:00:00+00:00",
        ))
    await index.refresh()
    conn = app.store._conn
    # The backing rows changed outside normal deletion hooks after synchronization.
    conn.execute("UPDATE messages SET is_deleted=1 WHERE msg_id=1")
    conn.execute("UPDATE messages SET pac_seen=1 WHERE msg_id=2")
    conn.execute("UPDATE messages SET excluded_from_memory=1 WHERE msg_id=3")
    assert await index._index_provider(provider, rebuild=False)
    assert provider.calls == [[PROBE_TEXT, "still here"]]
    assert index._ready(provider.model_key, provider.endpoint.model)
    assert (await index.progress())["done"] == 1


def named_router(name, on_call=None):
    provider = Embeddings(on_call)
    provider.model_key = name
    provider.endpoint = provider.endpoint.model_copy(update={"model": name})
    return EmbeddingRouter(provider)


async def test_switch_rechecks_all_completed_indexes_after_another_provider_runs(make_app):
    app = make_app()
    original = named_router("serving")
    index = KnowledgeIndex(app.store, app.home, original)
    seed(app.store._conn, ["original"])
    assert await index._index_provider(original.providers[0], rebuild=False)

    async def changed(number):
        app.store._conn.execute(
            "INSERT INTO knowledge_facts(source_key, source_kind, text, content_hash) VALUES('extra','note','extra',?)",
            (_hash("extra"),),
        )
        raise ValueError("offline")

    first = named_router("first").providers[0]
    second = named_router("second", changed).providers[0]
    assert index.stage(EmbeddingRouter(first, second))
    assert not await index.reindex()
    assert index.router is original and index.staged_router is not None
    assert app.store._conn.execute("SELECT COUNT(*) FROM knowledge_vectors WHERE model_key='serving'").fetchone()[0] == 1


async def test_replacing_a_staged_model_stops_its_old_build_and_keeps_the_new_choice(make_app):
    app = make_app()
    original, newest = named_router("serving"), named_router("newest")
    index = KnowledgeIndex(app.store, app.home, original)
    seed(app.store._conn, [f"item-{i}" for i in range(2 * BATCH_SIZE)])

    async def changed(number):
        if number == 1:
            index.stage(newest)

    prior = named_router("prior", changed)
    assert index.stage(prior)
    assert not await index.reindex()
    assert index.router is original and index.staged_router is newest
    assert len(prior.providers[0].calls) == 1 and not newest.providers[0].calls
    assert not app.store._conn.execute("SELECT 1 FROM knowledge_vectors WHERE model_key='prior'").fetchone()


async def test_stale_index_buttons_and_queued_confirm_cannot_target_another_model(make_app, browser, monkeypatch):
    from test_web_auth import ORIGIN

    app = make_app()
    queued = []
    monkeypatch.setattr(app.dispatch, "_spawn", queued.append)
    previous, current = named_router("previous"), named_router("current")
    index = app.knowledge
    assert index.stage(previous)
    async with browser(app) as client:
        url = "/api/memory/index/"
        old = (await client.get(url + "estimate")).json()
        headers = {"Origin": ORIGIN}
        action = {"revision": old["revision"]}
        assert (await client.post(url + "confirm", json=action, headers=headers)).status_code == 200
        assert len(queued) == 1
        index.stage(current)
        assert not await queued.pop()
        for verb in ("confirm", "cancel"):
            assert (await client.post(url + verb, json=action, headers=headers)).status_code == 409
        assert index.staged_router is current and not queued
        fresh = (await client.get(url + "estimate")).json()
        assert fresh["revision"] != old["revision"]
        action = {"revision": fresh["revision"]}
        assert (await client.post(url + "cancel", json=action, headers=headers)).status_code == 200
        assert index.staged_router is None
    assert not current.providers[0].calls and not previous.providers[0].calls


async def test_polling_a_running_index_reads_counters_without_rescanning_sources(make_app):
    app = make_app()
    conn = app.store._conn
    seed(conn, [f"item-{i}" for i in range(2 * BATCH_SIZE)])
    reads = []

    async def poll(number):
        if number == 2:
            conn.set_trace_callback(reads.append)
            try:
                progress = await index.progress()
            finally:
                conn.set_trace_callback(None)
            assert progress["done"] == progress["left"] == BATCH_SIZE

    provider = Embeddings(poll)
    index = KnowledgeIndex(app.store, app.home, EmbeddingRouter(provider))
    assert await index._index_provider(provider, rebuild=False)
    assert reads and not any("knowledge_facts" in q or "knowledge_vectors" in q for q in reads)


async def test_refresh_ignores_heard_history_and_picks_up_pin_and_date_only_changes(make_app):
    from test_memory_layered_edits import layered
    from test_traits import put

    app = make_app()
    put(app.home, "private/USER.md", "# Me\n- Likes green tea\n- Walks the dog daily\n")
    await layered(app)
    conn = app.store._conn
    await app.knowledge.refresh()
    fact = conn.execute("SELECT id, demote_policy FROM memory_facts WHERE text='Likes green tea'").fetchone()
    assert fact is not None
    old = conn.execute("SELECT id FROM knowledge_facts WHERE text='Walks the dog daily'").fetchone()[0]
    new_pin = "auto" if fact["demote_policy"] == "ask" else "ask"
    conn.execute("UPDATE memory_facts SET demote_policy=?, valid_from=? WHERE id=?",
                 (new_pin, "2026-10-31", fact["id"]))
    queries = []
    conn.set_trace_callback(queries.append)
    try:
        await app.knowledge.refresh()
    finally:
        conn.set_trace_callback(None)
    updated = conn.execute("SELECT pinned, valid_from FROM knowledge_facts WHERE memory_fact_id=?", (fact["id"],)).fetchone()
    assert tuple(updated) == (int(new_pin == "ask"), "2026-10-31")
    assert not any("memory_fact_sources" in q or "memory_events" in q for q in queries)
    assert conn.execute("SELECT id FROM knowledge_facts WHERE text='Walks the dog daily'").fetchone()[0] == old
    assert not any(f"DELETE FROM knowledge_facts WHERE id = {old}" in q for q in queries)
