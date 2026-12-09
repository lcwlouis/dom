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
          (f"{P}/inbox", {"id": 1, "action": "dismiss"}), (f"{P}/dom", {"action": "copy", "text": "x"})]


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
        assert over["budget"] == 2000 and over["used"] > 0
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
        response = await client.post(f"{P}/fact", json={"id": ids["oslo"], "action": "correct", "value": "Moved to Oslo"},
                                     headers=JSON)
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
        widen = await client.post(f"{P}/fact", json={"id": ids["pin"], "action": "visibility", "value": "any"},
                                  headers=JSON)
        assert widen.status_code == 422 and "password or key" in widen.json()["detail"]
        ok = await client.post(f"{P}/fact", json={"id": ids["oslo"], "action": "visibility", "value": "any"},
                               headers=JSON)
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
        me = next(p["id"] for p in (await client.get(f"{P}/inbox")).json()["pages"] if p["label"] == "You")
        assert (await client.post(f"{P}/inbox", json={"id": loose, "action": "file", "page": me}, headers=JSON)).status_code == 200
        assert (await client.post(f"{P}/inbox", json={"id": dispute, "action": "accept"}, headers=JSON)).status_code == 200
        assert (await client.get(f"{P}/inbox")).json()["items"] == []
    texts = {f["text"]: f for f in db.facts(app.store._conn, layers=db.LAYERS, statuses=db.STATUSES)}
    assert texts["Plays the cello"]["about_entity_id"] == me and texts["Plays the cello"]["confirmed_by_owner"] == 1
    assert texts["Moving to Oslo"]["status"] == "replaced" and texts["Moved to Bergen"]["status"] == "current"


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
        moved = await client.post(f"{P}/fact", json={"id": secret, "action": "move", "value": topic}, headers=JSON)
        assert moved.status_code == 422
        reworded = await client.post(f"{P}/fact", json={"id": plain, "action": "correct", "value": "The gate PIN is 4821"},
                                     headers=JSON)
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
        r = await client.post(f"{P}/fact", json={"id": ids["oslo"], "action": "move", "value": value}, headers=JSON)
    assert r.status_code == 422


async def test_an_undo_cant_be_undone_and_keep_is_only_for_overnight_moves(make_app, browser):
    app = await layered(make_app)
    ids = seed(app)
    async with browser(app) as client:
        unit = (await client.post(f"{P}/fact", json={"id": ids["oslo"], "action": "layer", "value": "cold"},
                                  headers=JSON)).json()["unit"]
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
