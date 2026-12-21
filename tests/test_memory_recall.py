"""Recall from pages absent from the prompt. Separate selection, rendering and use accounting."""

import pytest

from test_memory_prompt import FRIEND, GROUP, OWNER, add, human, tx, view
from dom.memory import db, engine, recall
from dom.store import Store


def recall_and_count(conn, owner, scope, chat, people, texts, loaded):
    """A turn's recall whose reply then reached the chat: the block, with its uses counted."""
    block, uses = recall._recall(conn, owner, scope, chat, people, texts, loaded)
    recall.count_uses(conn, uses, owner, chat)
    return block


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path, owner_id=OWNER)
    yield s
    s.close()


def group_hits(store, texts, loaded=frozenset()):
    return [f["id"] for f in recall.recall(store._conn, OWNER, "group", GROUP, [FRIEND], texts, loaded)]


@pytest.mark.parametrize("query, fact, distractor", [
    ("kayaks", "Kayaks live beside the jetty", "Kayaking lessons on Monday"),
    ("kayak", "Kayaks live beside the jetty", "Kayaking lessons on Monday"),
    ("kayaks", "The red kayak is in the shed", "Kayaking lessons on Monday"),
    ("boxes", "A box in the attic", "A boxer at the gym"),
    ("box", "Boxes in the attic", "Boxing lessons"),
    ("berry", "Berries in the pantry", "Berrywood table"),
    ("berries", "Berry jam", "Berrywood table"),
    ("glass", "Glasses in the cupboard", "Glassware shop"),
    ("glasses", "Reading glass case", "Glassware shop"),
    ("stage", "Stage lights", "Stag party"),
    ("news", "Evening news", "New lamp"),
    ("Robin’s", "Robin keeps a sketchbook", "Robinson likes cycling"),
    ("茶壶", "绿色茶壶放在窗边", "茶杯在窗边"),
    ("図書館", "学校の図書館で会う", "駅で会う"),
    ("violin", "The violin is downstairs", "The violinist is upstairs"),
])
def test_words_in_context(store, query, fact, distractor):
    wanted = add(store, "topic", fact, override="any")
    add(store, "topic", distractor, override="any")
    add(store, "owner", query)
    loaded = view(store, "group", GROUP, [FRIEND]).loaded
    assert wanted not in loaded
    assert group_hits(store, [query], loaded) == [wanted]


@pytest.mark.parametrize("short_first", [True, False])
def test_both_parts_of_a_burst_get_a_share_of_the_word_budget(store, short_first):
    wanted = add(store, "topic", "Cobalt kettle in the pantry", override="any")
    texts = [" ".join(f"sample{i}" for i in range(42)), "Cobalt kettle?"]
    if short_first:
        texts.reverse()
    assert len(recall.query_words(texts)) <= 24
    assert group_hits(store, texts) == [wanted]


@pytest.mark.parametrize("kind", ["private", "owner_chat", "other_group", "archive", "loaded"])
def test_an_eligible_fact_behind_higher_ranked_matches(store, kind):
    wanted = add(store, "topic", "The sailboat leaves from the eastern pier after the weekly rehearsal", override="any")
    loaded = set()
    source = {"owner_chat": OWNER, "other_group": -555}.get(kind)
    with store._tx() as conn:
        page = db.ensure_entity(conn, "topic", "regatta", "Regatta", str(OWNER))
        unit = engine.open_unit(conn, "owner", "Regatta preparations")
        for n in range(1201):
            if n in (0, 59, 60, 61, 100, 1000, 1200):
                assert group_hits(store, ["sailboat"], frozenset(loaded)) == [wanted], (kind, n)
            text = f"Sailboat {n}"
            key = unit.add(page, text, voice="said", layer="cold" if kind == "archive" else "warm",
                           override="any" if kind in ("archive", "loaded") else None,
                           source_kind="chat" if source else "owner", source_chat_id=str(source) if source else None,
                           message_ids=[human(store, source, OWNER, text)] if source else [])
            if kind == "loaded":
                loaded.add(key)


def test_one_turn_shows_only_unloaded_matches_and_counts_only_visible_ones(store):
    visible = add(store, "topic", "Coral orchard", override="any")
    loaded = add(store, "topic", "Coral orchard map", layer="hot", override="any")
    private = add(store, "owner", "Coral orchard locker")
    before = view(store, "group", GROUP, [FRIEND])
    assert before.loaded == {loaded}
    statements = []
    store._conn.set_trace_callback(statements.append)
    try:
        block = tx(store, lambda c: recall_and_count(
            c, OWNER, "group", GROUP, [FRIEND], ["coral orchard"], before.loaded))
    finally:
        store._conn.set_trace_callback(None)
    assert "Coral orchard" in block and "map" not in block and "locker" not in block
    counts = dict(store._conn.execute("SELECT id, use_count FROM memory_facts"))
    assert counts == {visible: 1, loaded: 1, private: 0}
    assert sum("memory_facts_fts MATCH" in q for q in statements) == 1


def test_filler_and_limit(store):
    for n in range(14):
        add(store, "topic", f"Sketchbook in the library {n}", override="any")
    assert group_hits(store, ["the and of", "我的是", "!!!"]) == []
    hits = group_hits(store, ["sketchbook"])
    assert len(set(hits)) == len(hits) == 8
    assert group_hits(store, ["sketchbook"]) == hits


def test_a_common_word_cannot_bury_an_older_rare_term(store, monkeypatch):
    monkeypatch.setattr(recall, "_MAX_CANDIDATES", 24)
    wanted = add(store, "topic", "Saffron from the market", override="any")
    for n in range(10):
        add(store, "owner", f"Saffron {n}")
    for n in range(30):
        add(store, "topic", f"Market opening {n}", override="any")
    assert group_hits(store, ["market saffron"])[0] == wanted


def test_mixed_scripts_count_a_fact_once_and_skip_common_pairs(store):
    tea = add(store, "topic", "白色茶壶 is in the pantry", override="any")
    add(store, "topic", "今天没有时间", override="any")
    assert group_hits(store, ["茶壶 pantry"]) == [tea]
    assert group_hits(store, ["今天", "没有"]) == []


def test_an_outdated_loaded_set_cannot_credit_a_private_fact(store):
    hidden = add(store, "topic", "Private orchard")
    assert not tx(store, lambda c: recall_and_count(
        c, OWNER, "group", GROUP, [FRIEND], ["private orchard"], frozenset([hidden])))
    assert db.fact_row(store._conn, hidden)["use_count"] == 0


@pytest.mark.parametrize("query, distractor, layer", [
    ("茶壶", "Different subject", "warm"),
    ("茶壶", "Different subject", "cold"),
    ("lantern", "Lantern", "cold"),
    ("lantern", "Lantern", "warm"),
])
def test_clutter_beyond_the_ranking_window(store, monkeypatch, query, distractor, layer):
    monkeypatch.setattr(recall, "_MAX_CANDIDATES", 24)
    wanted = add(store, "topic", "白色茶壶 and a lantern", override="any")
    for n in range(30):
        add(store, "owner", f"{distractor} {n}", layer=layer)
    assert group_hits(store, [query]) == [wanted]


@pytest.mark.parametrize("query", ["observatory", "茶壶"])
def test_archived_hits_still_consume_the_scan_budget(store, monkeypatch, query):
    monkeypatch.setattr(recall, "_MAX_CANDIDATES", 20)
    monkeypatch.setattr(recall, "_PAIR_SCAN", 20)
    for n in range(40):
        add(store, "topic", f"{query} {n}", layer="cold", override="any")
    note, uses = recall._recall(store._conn, OWNER, "group", GROUP, [FRIEND], [query], frozenset())
    assert "incomplete" in note and query not in note and uses is None
