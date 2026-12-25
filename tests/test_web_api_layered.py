"""The layered Memory pages' API (spec §9): off unless layered memory is ready, owner-only and same-origin, every
change a unit Recent changes can undo, Forget gone everywhere, widening screened for secrets, the Inbox answered, and
Dom's feelings only on his own page."""

import pytest
from tghelpers import FRIEND, GROUP, OWNER
from test_web_auth import ORIGIN

from dom.memory import db, engine, service

JSON = {"Origin": ORIGIN, "Content-Type": "application/json"}
P = "/api/memory/layered"


async def layered(make_app):
    app = make_app()
    app.config = app.config.model_copy(update={"memory": app.config.memory.model_copy(update={"layered": True})})
    await service.start(app)
    return app


def seed(app):
    with app.store._tx() as conn:
        unit = engine.open_unit(conn, "owner", "seed")
        me = db.owner_entity(conn, OWNER)
        fran = db.person_entity(conn, OWNER, FRIEND, "Fran")
        ids = {
            "peanuts": unit.add(me, "Allergic to peanuts", voice="said", source_kind="owner", layer="hot"),
            "oslo": unit.add(fran, "Moving to Oslo", voice="said", source_kind="owner"),
            "pin": unit.add(me, "PIN is 4821 for the bank card 4111 1111 1111 1111", voice="said", source_kind="owner"),
        }
        conn.execute("INSERT INTO dom_reflections (about_entity_id, text, created_at) VALUES (?, ?, 'now')",
                     (fran, "DOM-FEELING I find Fran tiring"))
    return ids


WRITES = [(f"{P}/fact", {"id": 1, "action": "confirm"}), (f"{P}/forget", {"id": 1}), (f"{P}/undo", {"unit": 1}),
          (f"{P}/inbox", {"id": 1, "action": "dismiss"}), (f"{P}/dom", {"action": "copy", "text": "x"}),
          (f"{P}/page/add", {"id": 1, "text": "x"}), (f"{P}/page/merge", {"id": 1, "other": 2})]


@pytest.mark.parametrize(("path", "body"), WRITES)
async def test_every_write_needs_auth_and_a_same_origin_json_request(make_app, browser, path, body):
    async with browser(await layered(make_app)) as client:
        assert (await client.post(path, json=body, headers={"Authorization": "", **JSON})).status_code == 403
        assert (await client.post(path, json=body)).status_code == 403
        assert (await client.post(path, json=body, headers={"Origin": "https://evil.example.org"})).status_code == 403


async def test_off_until_layered_memory_is_ready(make_app, browser):
    async with browser(make_app()) as client:
        assert (await client.get(P)).status_code == 404
        assert (await client.get("/api/shell")).json()["memory_layered"] is False
    app = await layered(make_app)
    async with browser(app) as client:
        assert (await client.get(P)).status_code == 200
        assert (await client.get(P, headers={"Sec-Fetch-Site": "cross-site"})).status_code == 403
        assert (await client.get("/api/shell")).json()["memory_layered"] is True


async def test_overview_page_and_drawer(make_app, browser):
    app = await layered(make_app)
    ids = seed(app)
    async with browser(app) as client:
        over = (await client.get(P)).json()
        assert [f["text"] for f in over["always_in_mind"]] == ["Allergic to peanuts"]
        assert over["budget"] == 2000 and over["target"] == 1300 and over["used"] > 0
        assert {p["label"] for p in over["pages"]} >= {"You", "Fran"}
        fran = next(p for p in over["pages"] if p["label"] == "Fran")
        page = (await client.get(f"{P}/page", params={"id": fran["id"]})).json()
        assert [f["text"] for f in page["layers"]["warm"]] == ["Moving to Oslo"]
        assert "DOM-FEELING" not in str(page)  # his feelings live on his own page only
        drawer = (await client.get(f"{P}/fact", params={"id": ids["oslo"]})).json()
        assert drawer["fact"]["audience_label"] == "Only your DM"
        assert drawer["history"][0]["op"] == "add"
        assert drawer["forget"]["history"] >= 1


async def test_an_owner_change_is_a_unit_recent_changes_can_undo(make_app, browser):
    app = await layered(make_app)
    ids = seed(app)
    async with browser(app) as client:
        response = await change(client, ids["oslo"], "correct", "Moved to Oslo")
        assert response.status_code == 200
        unit = response.json()["unit"]
        recent = (await client.get(P)).json()["recent"]
        assert recent[0]["id"] == unit and recent[0]["who"] == "You" and recent[0]["can_undo"]
        assert (await client.post(f"{P}/undo", json={"unit": unit}, headers=JSON)).status_code == 200
    assert db.fact_row(app.store._conn, ids["oslo"])["text"] == "Moving to Oslo"


async def test_widening_a_secret_is_refused_and_narrowing_is_fine(make_app, browser):
    app = await layered(make_app)
    ids = seed(app)
    async with browser(app) as client:
        widen = await change(client, ids["pin"], "visibility", "any")
        assert widen.status_code == 422 and "password or key" in widen.json()["detail"]
        ok = await change(client, ids["oslo"], "visibility", "any")
        assert ok.status_code == 200
    assert db.fact_row(app.store._conn, ids["pin"])["visibility_override"] is None


async def test_forget_removes_the_fact(make_app, browser):
    app = await layered(make_app)
    ids = seed(app)
    async with browser(app) as client:
        assert (await client.post(f"{P}/forget", json={"id": ids["oslo"]}, headers=JSON)).status_code == 200
        assert (await client.get(f"{P}/fact", params={"id": ids["oslo"]})).status_code == 422
    assert db.fact_row(app.store._conn, ids["oslo"]) is None
    assert "Oslo" not in str([tuple(r) for r in app.store._conn.execute("SELECT summary, before_json, after_json FROM memory_events")])


async def test_a_request_to_forget_is_answered_by_the_owner(make_app, browser):
    app = await layered(make_app)
    ids = seed(app)
    with app.store._tx() as conn:
        card = engine.open_unit(conn, "memory_pass", "t").inbox_create(
            "disputed", "Moving to Oslo", "Fran asked Dom to forget this.", target_fact_id=ids["oslo"],
            payload='{"op": "forget"}')
    async with browser(app) as client:
        [item] = (await client.get(f"{P}/inbox")).json()["items"]
        assert (item["kind"], item["kind_label"], item["fact"]["id"]) == ("forget_ask", "Asked to forget", ids["oslo"])
        for wrong in ("accept", "file"):
            assert (await client.post(f"{P}/inbox", json={"id": card, "action": wrong}, headers=JSON)).status_code == 422
        assert (await client.post(f"{P}/inbox", json={"id": card, "action": "forget"}, headers=JSON)).status_code == 200
        assert (await client.get(f"{P}/inbox")).json()["items"] == []
        assert (await client.post(f"{P}/inbox", json={"id": card, "action": "forget"}, headers=JSON)).status_code == 422
    assert db.fact_row(app.store._conn, ids["oslo"]) is None


async def test_inbox_cards_are_answered(make_app, browser):
    app = await layered(make_app)
    ids = seed(app)
    with app.store._tx() as conn:
        unit = engine.open_unit(conn, "memory_pass", "t")
        loose = unit.inbox_create("unfiled", "Plays the cello", "Dom couldn't tell who said this")
        dispute = unit.inbox_create("disputed", "Moved to Bergen", "Someone said something different",
                                    target_fact_id=ids["oslo"], payload='{"op": "update"}')
    async with browser(app) as client:
        items = (await client.get(f"{P}/inbox")).json()["items"]
        assert {i["kind"] for i in items} == {"unfiled", "disputed"}
        assert (await client.get("/api/memory/badges")).json()["inbox"] == len(items)
        me = next(p["id"] for p in (await client.get(f"{P}/inbox")).json()["pages"] if p["label"] == "You")
        assert (await client.post(f"{P}/inbox", json={"id": loose, "action": "file", "page": me}, headers=JSON)).status_code == 200
        assert (await client.post(f"{P}/inbox", json={"id": dispute, "action": "accept"}, headers=JSON)).status_code == 200
        assert (await client.get(f"{P}/inbox")).json()["items"] == []
        assert (await client.get("/api/memory/badges")).json()["inbox"] == 0
    texts = {f["text"]: f for f in db.facts(app.store._conn, layers=db.LAYERS, statuses=db.STATUSES)}
    assert texts["Plays the cello"]["about_entity_id"] == me and texts["Plays the cello"]["confirmed_by_owner"] == 1
    assert texts["Moving to Oslo"]["status"] == "replaced" and texts["Moved to Bergen"]["status"] == "current"


async def test_doms_journal_is_shown_as_dated_entries_without_the_bookkeeping_lines(make_app, browser):
    app = await layered(make_app)
    (app.home.root / "memory").mkdir(exist_ok=True)
    (app.home.root / "memory/JOURNAL.md").write_text(
        "## 2026-12-08\nmood: tired\nentry: Quiet day, mostly reading.\ntopics: reading, rain\nnudges: {\"empathy\": 0.05}\n\n"
        "## 2026-12-09\nmood: curious\nentry: The book chat got lively.\nnudges: {}\n"
    )
    async with browser(app) as client:
        journal = (await client.get(f"{P}/dom")).json()["journal"]
    assert journal == [  # newest first, one item per entry, with its date
        {"date": "2026-12-09", "mood": "curious", "entry": "The book chat got lively."},
        {"date": "2026-12-08", "mood": "tired", "entry": "Quiet day, mostly reading."},
    ]


async def test_doms_own_life_feelings_interests_and_copy_to_my_page(make_app, browser):
    app = await layered(make_app)
    seed(app)
    (app.home.root / "memory").mkdir(exist_ok=True)
    jazz, climb = ("- Jazz piano (since 2026-01-01, last 2026-01-01, chat:group)",
                   "- Bouldering (since 2026-01-01, last 2026-01-01, journal:2026-01-01)")
    (app.home.root / "memory/INTERESTS.md").write_text(
        f"# What Dom's into\n\n## Into lately\n{jazz}\n{climb}\n\n## Opinions\n\n## Moved on\n"
    )
    async with browser(app) as client:
        life = (await client.get(f"{P}/dom")).json()
        assert life["reflections"][0]["text"] == "DOM-FEELING I find Fran tiring"
        assert life["interests"] == ["## Into lately", jazz, climb]  # empty sections are left out
        assert (await client.post(f"{P}/dom", json={"action": "remove_interest", "text": jazz},
                                  headers=JSON)).status_code == 200
        assert (await client.post(f"{P}/dom", json={"action": "remove_interest", "text": jazz},
                                  headers=JSON)).status_code == 409
        assert (await client.post(f"{P}/dom", json={"action": "remove_reflection", "id": life["reflections"][0]["id"]},
                                  headers=JSON)).status_code == 200
        copied = await client.post(f"{P}/dom", json={"action": "copy", "text": "Owner started pottery"}, headers=JSON)
        assert copied.status_code == 200
        assert (await client.get(f"{P}/dom")).json()["reflections"] == []
    # A removed interest goes to "Moved on", marked so it doesn't come back (#211 decision D)
    assert (app.home.root / "memory/INTERESTS.md").read_text() == (
        f"# What Dom's into\n\n## Into lately\n{climb}\n\n## Opinions\n\n## Moved on\n- Jazz piano (2026-01, removed)\n"
    )
    fact = next(f for f in db.facts(app.store._conn, layers=db.LAYERS) if f["text"] == "Owner started pottery")
    assert fact["entity_kind"] == "owner" and db.audience(fact, str(OWNER)) == "owner_dm"


def seed_group(app, text):
    """A fact Dom picked up in a group, on Fran's page and on a topic page."""
    with app.store._tx() as conn:
        unit = engine.open_unit(conn, "memory_pass", "seed", chat_id=str(GROUP))
        fran = db.person_entity(conn, OWNER, FRIEND, "Fran")
        topic = db.ensure_entity(conn, "topic", "boat", "The boat", str(OWNER), source_chat_id=str(GROUP))
        said = unit.add(fran, text, voice="inferred", source_kind="chat", source_chat_id=str(GROUP))
        plain = unit.add(topic, "Moored at the north pier", voice="inferred", source_kind="chat", source_chat_id=str(GROUP))
    return fran, topic, said, plain


async def test_every_way_of_widening_passes_the_secret_screen(make_app, browser):
    """A page set to Anywhere, a fact moved onto such a page, and a widened fact reworded into a secret are all
    widenings: each is refused for anything shaped like a secret, and nothing changes."""
    app = await layered(make_app)
    fran, topic, secret, plain = seed_group(app, "Fran's door code is 4821")
    async with browser(app) as client:
        page = await client.post(f"{P}/page", json={"id": fran, "default_visibility": "any"}, headers=JSON)
        assert page.status_code == 422 and "password or key" in page.json()["detail"]
        assert (await client.post(f"{P}/page", json={"id": topic, "default_visibility": "any"}, headers=JSON)).status_code == 200
        moved = await change(client, secret, "move", topic)
        assert moved.status_code == 422
        reworded = await change(client, plain, "correct", "The gate PIN is 4821")
        assert reworded.status_code == 422
    conn = app.store._conn
    assert db.entity_row(conn, fran)["default_visibility"] == "source_chat"
    assert db.fact_row(conn, secret)["about_entity_id"] == fran
    assert db.fact_row(conn, plain)["text"] == "Moored at the north pier"


async def test_a_topic_pages_anywhere_says_what_it_does(make_app, browser):
    app = await layered(make_app)
    _, topic, _, _ = seed_group(app, "Likes sailing")
    async with browser(app) as client:
        defaults = (await client.get(f"{P}/page", params={"id": topic})).json()["page"]["defaults"]
    label = next(d["label"] for d in defaults if d["value"] == "any")
    assert "at most" not in label and "every chat" in label.lower()


@pytest.mark.parametrize("value", ["abc", None, 10**30])
async def test_a_bad_page_id_is_a_422_not_a_crash(make_app, browser, value):
    app = await layered(make_app)
    ids = seed(app)
    async with browser(app) as client:
        r = await change(client, ids["oslo"], "move", value)
    assert r.status_code == 422


async def test_an_undo_cant_be_undone_and_keep_is_only_for_overnight_moves(make_app, browser):
    app = await layered(make_app)
    ids = seed(app)
    async with browser(app) as client:
        unit = (await change(client, ids["oslo"], "layer", "cold")).json()["unit"]
        undo = (await client.post(f"{P}/undo", json={"unit": unit}, headers=JSON)).json()["unit"]
        assert (await client.post(f"{P}/undo", json={"unit": undo}, headers=JSON)).status_code == 422
        with app.store._tx() as conn:
            mine = engine.open_unit(conn, "owner", "moved down by hand")
            mine.set_layer(ids["peanuts"], "warm", reason="you moved it")
            event = conn.execute("SELECT id FROM memory_events WHERE unit_id = ? AND op = 'demote'", (mine.id,)).fetchone()[0]
        assert (await client.post(f"{P}/keep", json={"event": event}, headers=JSON)).status_code == 422


async def test_who_can_see_it_always_offers_what_is_saved(make_app, browser):
    """A fact you added to a group's page and shared with that group was never said there: the drawer's select still
    offers that group, marked wider, so it never shows blank."""
    app = await layered(make_app)
    with app.store._tx() as conn:
        unit = engine.open_unit(conn, "owner", "seed")
        crew = db.group_entity(conn, OWNER, GROUP, "Crew")
        fact = unit.add(crew, "Meets on Saturdays", voice="said", source_kind="owner", override=f"chat:{GROUP}")
        mine = unit.add(db.owner_entity(conn, OWNER), "Likes tea", voice="said", source_kind="owner")
    async with browser(app) as client:
        drawer = (await client.get(f"{P}/fact", params={"id": fact})).json()
        values = [a["value"] for a in drawer["audiences"]]
        assert drawer["fact"]["audience"] == f"chat:{GROUP}" and drawer["fact"]["audience"] in values
        assert values == ["owner_dm", f"chat:{GROUP}", "any"]
        assert [a["wider"] for a in drawer["audiences"]] == [False, True, True]
        own = (await client.get(f"{P}/fact", params={"id": mine})).json()
        assert [a["value"] for a in own["audiences"]] == ["owner_dm", "any"]


async def test_the_search_box_finds_pages_and_facts(make_app, browser):
    """The dashboard's search box: a page by its name, and a fact by its words or its page's name, each opening where
    it lives. Dom's feelings are never a hit."""
    app = await layered(make_app)
    ids = seed(app)
    async with browser(app) as client:
        found = (await client.get("/api/search", params={"q": "fran"})).json()["groups"]
        memory = next(g for g in found if g["kind"] == "memory")["hits"]
        assert memory[0]["title"] == "Fran" and memory[0]["text"] == "A page in Dom's memory"
        assert memory[0]["href"].startswith("/app/memory?page=") and "&fact=" not in memory[0]["href"]
        assert any(h["text"] == "Moving to Oslo" and h["href"].endswith(f"&fact={ids['oslo']}") for h in memory)
        assert "DOM-FEELING" not in str(found)
        oslo = (await client.get("/api/search", params={"q": "oslo moving"})).json()["groups"]
        assert [h["text"] for h in next(g for g in oslo if g["kind"] == "memory")["hits"]][:1] == ["Moving to Oslo"]
        # The moved notes are frozen copies of these pages: only their pages and facts answer (owner decision E).
        app.home._write_regular("memory/people/4002.former.md", "- Fran is moving to Oslo")
        hits = next(g for g in (await client.get("/api/search", params={"q": "oslo"})).json()["groups"]
                    if g["kind"] == "memory")["hits"]
        assert hits and not any("memory/people" in h["title"] for h in hits)
    async with browser(make_app()) as client:  # layered memory off: no such hits, no error
        assert (await client.get("/api/search", params={"q": "oslo"})).status_code == 200


async def test_recent_changes_say_whose_page(make_app, browser):
    app = await layered(make_app)
    seed(app)
    async with browser(app) as client:
        changes = next(u for u in (await client.get(P)).json()["recent"] if u["label"] == "seed")["changes"]
    assert {c["summary"]: c["page"] for c in changes}["Added: Moving to Oslo"] == "Fran"
    assert {c["summary"]: c["page"] for c in changes}["Added: Allergic to peanuts"] == "You"


# ---- Add a fact and Merge with… (owner decision B, 9 Dec) ---------------------------------------------------------


def seed_cafes(app):
    """The move's near-duplicates: two pages for one cafe, a fact on each, a friend's fact linking to the second, and
    an Inbox card suggesting it."""
    with app.store._tx() as conn:
        unit = engine.open_unit(conn, "memory_pass", "seed", chat_id=str(GROUP))
        keep = db.ensure_entity(conn, "place", "harbour-cafe", "Harbour Café", str(OWNER))
        other = db.ensure_entity(conn, "place", "the-harbour-cafe", "The harbour cafe", str(OWNER))
        conn.execute("UPDATE memory_entities SET default_visibility = 'any' WHERE id = ?", (keep,))
        fran = db.person_entity(conn, OWNER, FRIEND, "Fran")
        ids = {
            "buns": unit.add(keep, "Has the best cardamom buns", voice="said", source_kind="owner"),
            "monday": unit.add(other, "Closes early on Mondays", voice="said", source_kind="owner"),
            "brunch": unit.add(fran, "Has brunch there on Saturdays", voice="said", source_kind="owner", links=[other]),
            # said in the group: Your DM only on its own page, but the kept page's Anywhere would widen it
            "window": unit.add(other, "Has seats by the window", voice="inferred", source_kind="chat",
                               source_chat_id=str(GROUP)),
        }
        card = unit.inbox_create("unfiled", "Serves oat milk", "Dom couldn't tell which page", candidate_entity_id=other)
    return keep, other, fran, ids, card


async def test_a_page_suggests_merging_a_near_twin(make_app, browser):
    app = await layered(make_app)
    keep, other, fran, _, _ = seed_cafes(app)
    async with browser(app) as client:
        page = (await client.get(f"{P}/page", params={"id": keep})).json()["page"]
        friend = (await client.get(f"{P}/page", params={"id": fran})).json()["page"]
    assert page["merge"]["suggested"] == [{"id": other, "label": "The harbour cafe", "stays": False}]
    assert {"id": other, "label": "The harbour cafe", "stays": False} in page["merge"]["pages"]
    assert all(p["id"] != fran for p in page["merge"]["pages"])  # only pages of the same kind
    assert friend["merge"]["suggested"] == []


async def test_merge_keeps_every_fact_who_sees_it_and_can_be_undone(make_app, browser):
    app = await layered(make_app)
    keep, other, fran, ids, card = seed_cafes(app)
    conn = app.store._conn
    reach = lambda key: db.audience(db.facts(conn, ids=[ids[key]])[0], str(OWNER))  # noqa: E731
    before = {key: reach(key) for key in ("monday", "window")}
    assert before["window"] == "owner_dm"
    async with browser(app) as client:
        merged = await client.post(f"{P}/page/merge", json={"id": keep, "other": other}, headers=JSON)
        assert merged.status_code == 200
        unit = merged.json()["unit"]
        page = (await client.get(f"{P}/page", params={"id": keep})).json()
        texts = {f["text"] for layer in page["layers"].values() for f in layer}
        assert texts == {"Has the best cardamom buns", "Closes early on Mondays", "Has seats by the window"}
        assert [f["text"] for f in page["linked"]] == ["Has brunch there on Saturdays"]
        # The old page's address opens the page it went into; it leaves the lists.
        assert (await client.get(f"{P}/page", params={"id": other})).json()["page"]["id"] == keep
        assert other not in {p["id"] for p in (await client.get(P)).json()["pages"]}
        # Its History says where it came from, and the Inbox card still files.
        history = (await client.get(f"{P}/fact", params={"id": ids["monday"]})).json()["history"]
        assert history[0]["op"] == "move_entity"
        window = (await client.get(f"{P}/fact", params={"id": ids["window"]})).json()["history"]
        assert [h["op"] for h in window[:2]] == ["set_visibility", "move_entity"]  # kept to who saw it
        assert (await client.post(f"{P}/inbox", json={"id": card, "action": "file"}, headers=JSON)).status_code == 200
        oat = next(f for f in db.facts(conn) if f["text"] == "Serves oat milk")
        assert oat["about_entity_id"] == keep
        recent = (await client.get(P)).json()["recent"]
        assert any(u["id"] == unit and u["can_undo"] for u in recent)
    assert {key: reach(key) for key in before} == before  # the Anywhere page widened neither
    assert db.find_entity(conn, "place", "the-harbour-cafe")["id"] == keep  # writers land on the kept page

    # Undo puts both pages back as they were.
    async with browser(app) as client:
        assert (await client.post(f"{P}/undo", json={"unit": unit}, headers=JSON)).status_code == 200
    assert db.entity_row(conn, other)["merged_into_id"] is None
    assert db.fact_row(conn, ids["monday"])["about_entity_id"] == other
    assert db.fact_row(conn, ids["monday"])["visibility_override"] is None
    assert db.fact_row(conn, ids["window"])["about_entity_id"] == other
    assert db.fact_row(conn, ids["window"])["visibility_override"] is None
    assert db.links(conn, ids["brunch"]) == [other]


async def test_undoing_a_merge_never_clobbers_a_later_move(make_app, browser):
    """A merge moved a fact and kept who sees it (two changes to it); you moved it again since. Undo refuses, and a
    partial Undo leaves that fact where you put it."""
    app = await layered(make_app)
    keep, other, fran, ids, _ = seed_cafes(app)
    async with browser(app) as client:
        unit = (await client.post(f"{P}/page/merge", json={"id": keep, "other": other}, headers=JSON)).json()["unit"]
    with app.store._tx() as conn:
        engine.open_unit(conn, "owner", "Moved").move_entity(ids["window"], fran)
    async with browser(app) as client:
        assert (await client.post(f"{P}/undo", json={"unit": unit}, headers=JSON)).status_code == 409
    with app.store._tx() as conn:
        engine.undo_unit(conn, unit, partial=True)
    fact = db.fact_row(app.store._conn, ids["window"])
    assert fact["about_entity_id"] == fran and fact["visibility_override"] == "owner_dm"
    assert db.fact_row(app.store._conn, ids["monday"])["about_entity_id"] == other


def test_near_twins_are_names_not_near_misses():
    from dom.memory.dashboard import _name, _twins
    twin = lambda a, b: _twins(_name(a), _name(b))  # noqa: E731
    assert twin("Harbour Café", "The harbour cafe") and twin("Boulder Barn", "The boulder barn")
    assert twin("Harbour Cafe", "Harbor Cafe")
    assert not twin("Room 10", "Room 11") and not twin("Phase 1", "Phase 2")
    assert not twin("Sam", "Sami")
    assert not twin("Mr. 王", "Mr. 李") and twin("王小明", "王小明")


@pytest.mark.parametrize("case", ["same", "kinds", "owner", "group", "two_accounts", "merged", "missing"])
async def test_merge_refuses_what_isnt_one_thing(make_app, browser, case):
    app = await layered(make_app)
    keep, other, fran, _, _ = seed_cafes(app)
    with app.store._tx() as conn:
        me = db.owner_entity(conn, OWNER)
        crew = db.group_entity(conn, OWNER, GROUP, "Crew")
        crew2 = db.group_entity(conn, OWNER, -1010, "Crew two")
        sam = db.person_entity(conn, OWNER, 333, "Sam")
        gone = db.ensure_entity(conn, "place", "gone", "Gone", str(OWNER))
        conn.execute("UPDATE memory_entities SET merged_into_id = ? WHERE id = ?", (keep, gone))
    pair = {"same": (keep, keep), "kinds": (keep, fran), "owner": (me, fran), "group": (crew, crew2),
            "two_accounts": (fran, sam), "merged": (keep, gone), "missing": (keep, 99999)}[case]
    async with browser(app) as client:
        r = await client.post(f"{P}/page/merge", json={"id": pair[0], "other": pair[1]}, headers=JSON)
    assert r.status_code == 422
    assert db.entity_row(app.store._conn, other)["merged_into_id"] is None


async def test_a_named_person_merges_into_their_telegram_page(make_app, browser):
    """"Fran" typed in a note and Fran's Telegram account are one person: the named page folds into the account's,
    whichever page you merge from, so writers and who's-in-the-chat still find it."""
    app = await layered(make_app)
    with app.store._tx() as conn:
        fran = db.person_entity(conn, OWNER, FRIEND, "Fran")
        named = db.ensure_entity(conn, "person", "named_fran", "Fran", str(OWNER))
        unit = engine.open_unit(conn, "owner", "seed")
        fact = unit.add(named, "Plays the cello", voice="said", source_kind="owner")
        # You let this reach anywhere, but a page with no account is never in a chat: it reached only your DM
        anywhere = unit.add(named, "Sings in a choir", voice="inferred", source_kind="chat", source_chat_id=str(GROUP),
                            override="any")
    async with browser(app) as client:
        page = (await client.get(f"{P}/page", params={"id": named})).json()["page"]
        assert page["merge"]["suggested"] == [{"id": fran, "label": "Fran", "stays": True}]
        merged = await client.post(f"{P}/page/merge", json={"id": named, "other": fran}, headers=JSON)
        assert merged.status_code == 200 and merged.json()["page"] == fran
    assert db.fact_row(app.store._conn, fact)["about_entity_id"] == fran
    assert db.entity_row(app.store._conn, named)["merged_into_id"] == fran
    # On Fran's account page "Anywhere" would follow her into chats: it stays in your DM, as it was.
    assert db.audience(db.facts(app.store._conn, ids=[anywhere])[0], str(OWNER)) == "owner_dm"


async def test_add_a_fact_on_a_page(make_app, browser):
    app = await layered(make_app)
    keep, _, fran, _, _ = seed_cafes(app)
    async with browser(app) as client:
        r = await client.post(f"{P}/page/add", json={"id": fran, "text": "  Learning Portuguese ", "layer": "hot"},
                              headers=JSON)
        assert r.status_code == 200
        unit = r.json()["unit"]
        page = (await client.get(f"{P}/page", params={"id": fran})).json()
        added = next(f for f in page["layers"]["hot"] if f["text"] == "Learning Portuguese")
        assert added["confirmed"] and added["source_kind"] == "owner" and added["policy"] == "ask"
        assert (await client.get(P)).json()["recent"][0]["id"] == unit
        # Your own fact is for your DM only, even on a page shared Anywhere (you can widen it in its drawer).
        assert (await client.post(f"{P}/page/add", json={"id": keep, "text": "Has a quiet back room"},
                                  headers=JSON)).status_code == 200
        room = next(f for f in (await client.get(f"{P}/page", params={"id": keep})).json()["layers"]["warm"]
                    if f["text"] == "Has a quiet back room")
        assert room["audience"] == "owner_dm" and room["confirmed"]
        empty = await client.post(f"{P}/page/add", json={"id": fran, "text": "   "}, headers=JSON)
        assert empty.status_code == 422
        # The same words again: the page already says it, so nothing is added and nothing claims it was.
        units = len((await client.get(P)).json()["recent"])
        again = await client.post(f"{P}/page/add", json={"id": fran, "text": "Learning Portuguese"}, headers=JSON)
        assert again.status_code == 422 and "already" in again.json()["detail"]
        assert len((await client.get(P)).json()["recent"]) == units


@pytest.mark.parametrize("mode", ["keyword", "meaning"])
async def test_the_search_box_shows_each_fact_once_opening_its_page(make_app, browser, mode):
    """The search index holds layered facts under an internal file name (`knowledge.LAYERED_FILE`): its hits are the
    same facts the pages answer with, so each shows once, under its page's name, opening that page and fact."""
    from dom.knowledge import KnowledgeIndex

    app = make_app()
    app.knowledge = KnowledgeIndex(app.store, app.home)
    app = await layered(lambda: app)
    ids = seed(app)
    await app.knowledge.refresh()
    async with browser(app) as client:
        found = (await client.get("/api/search", params={"q": "oslo", "mode": mode})).json()["groups"]
    hits = next(g for g in found if g["kind"] == "memory")["hits"]
    assert [(h["title"], h["text"]) for h in hits] == [("Fran", "Moving to Oslo")]
    assert hits[0]["href"].endswith(f"?page={hits[0]['href'].split('page=')[1].split('&')[0]}&fact={ids['oslo']}")


async def test_with_layered_memory_no_old_note_is_reported_full(make_app, browser):
    """The notes are frozen copies once they moved, and facts don't live in them: their size is no warning (Today's
    "A note is nearly full", the Inbox's "Almost full")."""
    import json

    from dom.memory_doctor import STATE_KEY

    app = await layered(make_app)
    full = [{"file": "private/USER.md", "used": 99, "limit": 100}]
    await app.store.kv_set(STATE_KEY, json.dumps({"full": full, "near_full": full}))
    summary = await app.memory_doctor.summary()
    assert summary["full"] == [] and summary["near_full"] == []
    async with browser(app) as client:
        assert "memory" not in [item["id"] for item in (await client.get("/api/home")).json()["surfacing"]]


async def test_the_files_view_lists_only_the_files_dom_still_reads(make_app, browser):
    """R2-6 / MEM1: once the notes moved to the pages, MEMORY.md, USER.md, NOTES.md and the people, chat and place notes
    are no longer listed, so none offers an Edit or fails to open; SOUL.md, WORLD.md and the journals still are."""
    async with browser(make_app()) as client:  # before layered memory: every note, as before
        listed = {f["path"] for s in (await client.get("/api/memory")).json()["sections"] for f in s["files"]}
        assert {"memory/MEMORY.md", "private/USER.md"} <= listed
    app = await layered(make_app)
    async with browser(app) as client:
        sections = (await client.get("/api/memory")).json()["sections"]
        listed = {f["path"] for s in sections for f in s["files"]}
        assert {"SOUL.md", "memory/WORLD.md", "memory/JOURNAL.md", "private/JOURNAL.md"} <= listed
        assert not listed & {"memory/MEMORY.md", "private/USER.md", "private/NOTES.md"}
        for path in listed:
            assert (await client.get("/api/memory/file", params={"file": path})).status_code == 200, path
        assert (await client.get("/api/memory/file", params={"file": "memory/MEMORY.md"})).status_code == 404


def test_the_between_chats_log_reads_in_plain_words():
    """R2-7 / LU15: the log's turn-log wording ("the owner", Jev's answer and its confidence, "limit") reads plainly."""
    from dom.web.api_between import plain

    assert plain("mentioned the owner; Jev: asking (0.79); the owner wrote in the chat himself") == (
        "mentioned you; someone seemed to be asking for you; you wrote in the chat yourself")
    assert plain("limit") == "too many alerts already today"
    assert plain("not news worth passing on (Jev: no 0.81)") == "not news worth passing on"
    assert plain("Jev: still open 0.90, fits 0.80, ordinary") == "still open and a good time; ordinary"
    assert plain("Jev gave no answer") == "Dom couldn't judge it" and plain(None) == ""


def test_waiting_sources_and_context_notes_have_names():
    """LU25 and LU18: the Waiting filter names where a card came from, and Context names layered memory's blocks."""
    from dom.context_view import _note_name
    from dom.web.shared import source_label

    assert source_label("message_chat_undo") == "Sent with an undo"
    assert source_label("start_desktop_task") == "Desktop tasks Dom started"
    assert source_label("import:chatgpt") == "Imported from ChatGPT" and source_label("odd_one") == "Odd one"
    assert source_label("pac:2:-4001") == "Activity sharing"
    assert _note_name("always_in_mind") == "Always in mind, this chat only"
    assert _note_name("page:1:You") == "Page: You" and _note_name("memory/HABITS.md") == "memory/HABITS.md"


async def test_library_shelves_and_whole_unit_preview(make_app, browser):
    app = await layered(make_app)
    with app.store._tx() as conn:
        unit = engine.open_unit(conn, "owner", "Batch")
        one = db.person_entity(conn, OWNER, FRIEND, "Test Finch")
        two = db.person_entity(conn, OWNER, FRIEND + 1, "Test Finches")
        private = unit.add(one, "Reads maps", voice="said", source_kind="owner", layer="cold")
        shared = unit.add(two, "Draws maps", voice="said", source_kind="owner")
        unit.set_visibility(shared, f"chat:{GROUP}")
        for i in range(51):
            unit.add(one, f"Notebook number {i}", voice="said", source_kind="owner")
    async with browser(app) as client:
        assert "shelf" not in (await client.get(P)).json()
        view = (await client.get(P + "?library=true")).json()
        facts = {f["id"]: f for f in view["shelf"]}
        assert facts[private]["audience"] == "owner_dm"
        assert facts[shared]["audience"] == f"chat:{GROUP}"
        assert facts[shared]["group"] and not facts[private]["group"]
        batch = view["recent"][0]
        assert len(batch["changes"]) == batch["events"] > 50
        assert len({c["fact_id"] for c in batch["changes"] if c["reverts"]}) == 53
        edit = await change(client, shared, "correct", "Draws charts")
        undo = {"unit": edit.json()["unit"], "expected": []}
        assert (await client.post(P + "/undo", headers=JSON, json=undo)).status_code == 409
        assert db.fact_row(app.store._conn, shared)["text"] == "Draws charts"
        latest = (await client.get(P + "?library=true")).json()["recent"][0]
        undo["expected"] = [c["id"] for c in latest["changes"] if c["reverts"]]
        assert (await client.post(P + "/undo", headers=JSON, json=undo)).is_success
        after = (await client.get(P + "?library=true")).json()
        assert {f["id"]: (f["text"], f["audience"]) for f in after["shelf"]} == {
            i: (f["text"], f["audience"]) for i, f in facts.items()}


async def test_library_cannot_copy_journal_wording(make_app, browser):
    app = await layered(make_app)
    (app.home.root / "memory").mkdir(exist_ok=True)
    (app.home.root / "memory/JOURNAL.md").write_text("## 2026-12-08\nentry: I painted a kite.\nnudges: {}\n")
    async with browser(app) as client:
        result = await client.post(P + "/dom", headers=JSON, json={"action": "copy", "text": " i PAINTED a kite! "})
        assert result.status_code == 422
        assert "kite" not in str(db.facts(app.store._conn))


async def test_library_decision_updates_inbox_shelf_and_search(make_app, browser):
    app = await layered(make_app)
    ids = seed(app)
    with app.store._tx() as conn:
        unit = engine.open_unit(conn, "memory_pass", "Review")
        dispute = unit.inbox_create("disputed", "Moved to Tartu", "New address",
                                    target_fact_id=ids["oslo"], payload='{"op": "update"}')
    async with browser(app) as client:
        before = (await client.get(P + "?library=true")).json()
        answer = await client.post(P + "/inbox", headers=JSON, json={"id": dispute, "action": "accept"})
        assert answer.is_success
        view = (await client.get(P + "?library=true")).json()
        assert view["inbox"] == before["inbox"] - 1
        assert not any(f["id"] == ids["oslo"] for f in view["shelf"])
        saved = next(f for f in view["shelf"] if f["text"] == "Moved to Tartu")
        groups = (await client.get("/api/search?q=Tartu")).json()["groups"]
        hits = next(g for g in groups if g["kind"] == "memory")["hits"]
        assert hits[0]["href"] == f"/app/memory?page={saved['page_id']}&fact={saved['id']}"


async def test_library_journal_check_cannot_be_filed_as_a_person_fact(make_app, browser):
    app = await layered(make_app)
    with app.store._tx() as conn:
        unit = engine.open_unit(conn, "memory_pass", "Review")
        card = unit.inbox_create("journal_check", "I watched a comet", "Fiction")
        page = db.person_entity(conn, OWNER, FRIEND, "Test Finch")
    async with browser(app) as client:
        answer = await client.post(P + "/inbox", headers=JSON, json={"id": card, "action": "file", "page": page})
        assert answer.status_code == 422
        assert "comet" not in str(db.facts(app.store._conn))


async def drawer(client, fact):
    return (await client.get(P + "/fact", params={"id": fact})).json()


async def change(client, fact, action, value, *, seen=None):
    detail = seen or await drawer(client, fact)
    body = {"id": fact, "action": action, "value": value}
    body["version"] = detail["version"]
    return await client.post(P + "/fact", headers=JSON, json=body)


async def test_move_preserves_inherited_private_audience(make_app, browser):
    app = await layered(make_app)
    page, target, fact, _ = seed_group(app, "Collects maps")
    async with browser(app) as client:
        await client.post(P + "/page", headers=JSON, json={"id": page, "default_visibility": "owner_dm"})
        assert (await drawer(client, fact))["fact"]["audience"] == "owner_dm"
        assert (await change(client, fact, "move", target)).is_success
        row = db.fact_row(app.store._conn, fact)
        assert row["about_entity_id"] == target and row["visibility_override"] == "owner_dm"
        assert (await drawer(client, fact))["fact"]["audience"] == "owner_dm"


@pytest.mark.parametrize("page_default", [False, True])
async def test_undo_cannot_share_later_private_wording(make_app, browser, page_default):
    app = await layered(make_app)
    page, _, fact, _ = seed_group(app, "Collects maps")
    async with browser(app) as client:
        narrow = (await client.post(P + "/page", headers=JSON, json={"id": page, "default_visibility": "owner_dm"})
                  if page_default else await change(client, fact, "visibility", "owner_dm"))
        assert (await change(client, fact, "correct", "Private wording")).is_success
        result = await client.post(P + "/undo", headers=JSON, json={"unit": narrow.json()["unit"]})
        assert result.status_code == 409
        saved = (await drawer(client, fact))["fact"]
        assert saved["audience"] == "owner_dm" and saved["text"] == "Private wording"


async def test_undo_previews_and_screens_restored_audience(make_app, browser):
    app = await layered(make_app)
    fact = seed(app)["oslo"]
    async with browser(app) as client:
        assert (await change(client, fact, "visibility", "any")).is_success
        narrow = await change(client, fact, "visibility", "owner_dm")
        preview = (await client.get(P + "?library=true")).json()["recent"][0]
        assert preview["changes"][0]["undo_audience"] == "Anywhere"
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr("dom.memory.screen.looks_secret", lambda text, config: True)
            result = await client.post(P + "/undo", headers=JSON, json={"unit": narrow.json()["unit"]})
            assert result.status_code == 422
        assert (await drawer(client, fact))["fact"]["audience"] == "owner_dm"


@pytest.mark.parametrize("action,value", [("correct", "Concurrent edit"), ("visibility", "any")])
async def test_stale_drawer_cannot_overwrite_fact(make_app, browser, action, value):
    app = await layered(make_app)
    fact = seed(app)["oslo"]
    async with browser(app) as client:
        stale = await drawer(client, fact)
        assert (await change(client, fact, action, value)).is_success
        current = await drawer(client, fact)
        result = await change(client, fact, "correct", "Private wording", seen=stale)
        assert result.status_code == 409
        assert await drawer(client, fact) == current


async def test_undo_refuses_changed_inherited_audience(make_app, browser):
    app = await layered(make_app)
    page, _, fact, _ = seed_group(app, "Draws charts")
    async with browser(app) as client:
        narrow = await change(client, fact, "visibility", "owner_dm")
        preview = (await client.get(P + "?library=true")).json()["recent"][0]
        assert (await client.post(P + "/page", headers=JSON, json={"id": page, "default_visibility": "any"})).is_success
        undo = {"unit": narrow.json()["unit"], "expected": [c["id"] for c in preview["changes"]]}
        assert (await client.post(P + "/undo", headers=JSON, json=undo)).status_code == 409
        assert (await drawer(client, fact))["fact"]["audience"] == "owner_dm"


async def test_move_preserves_person_presence_restriction(make_app, browser):
    app = await layered(make_app)
    page, topic, fact, _ = seed_group(app, "Collects maps")
    async with browser(app) as client:
        assert (await client.post(P + "/page", headers=JSON, json={"id": page, "default_visibility": "any"})).is_success
        assert (await drawer(client, fact))["fact"]["audience"] == "any"
        moved = await change(client, fact, "move", topic)
        assert moved.is_success
        saved = db.fact_row(app.store._conn, fact)
        assert saved["about_entity_id"] == topic and saved["visibility_override"] == "owner_dm"
        assert (await client.post(P + "/undo", headers=JSON, json={"unit": moved.json()["unit"]})).is_success
        assert (await drawer(client, fact))["fact"]["audience"] == "any"


@pytest.mark.parametrize("inherited", [False, True])
async def test_undo_correction_refuses_later_sharing(make_app, browser, inherited):
    app = await layered(make_app)
    page, _, fact, _ = seed_group(app, "Private wording")
    async with browser(app) as client:
        async def audience(default, override):
            if inherited:
                return await client.post(P + "/page", headers=JSON, json={"id": page, "default_visibility": default})
            return await change(client, fact, "visibility", override)

        assert (await audience("owner_dm", "owner_dm")).is_success
        edit = await change(client, fact, "correct", "Collects maps")
        assert (await audience("source_chat", f"chat:{GROUP}")).is_success
        unit = edit.json()["unit"]
        result = await client.post(P + "/undo", headers=JSON, json={"unit": unit})
        assert result.status_code == 409
        detail = await drawer(client, fact)
        assert detail["fact"]["text"] == "Collects maps" and detail["fact"]["audience"] == f"chat:{GROUP}"
        recent = (await client.get(P + "?library=true")).json()["recent"]
        preview = next(u for u in recent if u["id"] == unit)
        label = next(a["label"] for a in detail["audiences"] if a["value"] == f"chat:{GROUP}")
        assert preview["changes"][0]["undo_audience"] == label


async def test_undo_correction_screens_shared_wording(make_app, browser):
    app = await layered(make_app)
    fact = seed(app)["oslo"]
    async with browser(app) as client:
        assert (await change(client, fact, "visibility", "any")).is_success
        edit = await change(client, fact, "correct", "Collects maps")
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr("dom.memory.screen.looks_secret", lambda text, config: text != "Collects maps")
            result = await client.post(P + "/undo", headers=JSON, json={"unit": edit.json()["unit"]})
        assert result.status_code == 422
        assert (await drawer(client, fact))["fact"]["text"] == "Collects maps"


async def test_losing_presence_is_a_widening_for_edits_and_undo(make_app, browser, monkeypatch):
    app = await layered(make_app)
    page, _, fact, _ = seed_group(app, "Collects maps")
    async with browser(app) as client:
        edit = await client.post(P + "/page", headers=JSON, json={"id": page, "default_visibility": "any"})
        detail = await drawer(client, fact)
        assert next(a["wider"] for a in detail["audiences"] if a["value"] == f"chat:{GROUP}")
        monkeypatch.setattr("dom.memory.screen.looks_secret", lambda text, config: True)
        assert (await change(client, fact, "visibility", f"chat:{GROUP}")).status_code == 422
        assert (await client.post(P + "/undo", headers=JSON, json={"unit": edit.json()["unit"]})).status_code == 422
        assert (await drawer(client, fact))["fact"]["audience"] == "any"


async def test_undo_correction_allows_narrower_audience(make_app, browser):
    app = await layered(make_app)
    _, _, fact, _ = seed_group(app, "Collects maps")
    async with browser(app) as client:
        edit = await change(client, fact, "correct", "Collects charts")
        assert (await change(client, fact, "visibility", "owner_dm")).is_success
        preview = (await client.get(P + "?library=true")).json()["recent"][1]
        assert preview["changes"][0]["undo_audience"] == "Only your DM"
        assert (await client.post(P + "/undo", headers=JSON, json={"unit": edit.json()["unit"]})).is_success
        saved = (await drawer(client, fact))["fact"]
        assert saved["text"] == "Collects maps" and saved["audience"] == "owner_dm"


@pytest.mark.parametrize("from_inbox", [False, True])
async def test_forget_reports_when_old_notes_could_not_be_scrubbed(make_app, browser, monkeypatch, from_inbox):
    from pathlib import Path

    app = await layered(make_app)
    ids = seed(app)
    (app.home.root / "private").mkdir(exist_ok=True)
    (app.home.root / "memory").mkdir(exist_ok=True)
    bad = app.home.root / "private/USER.md"
    good = app.home.root / "memory/MEMORY.md"
    bad.write_text("- Moving to Oslo\n", encoding="utf-8")
    good.write_text("- Moving to Oslo\n- Likes tea\n", encoding="utf-8")
    real_read_text = Path.read_text

    def failing_read(self, *args, **kwargs):
        if self == bad:
            raise PermissionError("denied")
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", failing_read)
    path, payload = f"{P}/forget", {"id": ids["oslo"]}
    if from_inbox:
        with app.store._tx() as conn:
            card = engine.open_unit(conn, "memory_pass", "t").inbox_create(
                "disputed", "Moving to Oslo", "Fran asked Dom to forget this.", target_fact_id=ids["oslo"],
                payload='{"op": "forget"}')
        path, payload = f"{P}/inbox", {"id": card, "action": "forget"}
    async with browser(app) as client:
        res = await client.post(path, json=payload, headers=JSON)
    assert res.status_code == 200
    body = res.json()
    assert body["failed_files"] == ["private/USER.md"]
    assert body["message"] != "Forgotten." and "private/USER.md" in body["message"]
    assert db.fact_row(app.store._conn, ids["oslo"]) is None
    assert "Oslo" not in good.read_text(encoding="utf-8")
    assert "Likes tea" in good.read_text(encoding="utf-8")
