"""The layered Memory pages' API (spec §9): off unless layered memory is ready, owner-only and same-origin, every
change a unit Recent changes can undo, Forget gone everywhere, widening screened for secrets, the Inbox answered, and
Dom's feelings only on his own page."""

import pytest
from tghelpers import FRIEND, OWNER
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
    (app.home.root / "memory/INTERESTS.md").write_text("# Interests\n- Jazz piano\n- Bouldering\n")
    async with browser(app) as client:
        life = (await client.get(f"{P}/dom")).json()
        assert life["reflections"][0]["text"] == "DOM-FEELING I find Fran tiring"
        assert life["interests"] == ["- Jazz piano", "- Bouldering"]
        assert (await client.post(f"{P}/dom", json={"action": "remove_interest", "text": "- Jazz piano"},
                                  headers=JSON)).status_code == 200
        assert (await client.post(f"{P}/dom", json={"action": "remove_reflection", "id": life["reflections"][0]["id"]},
                                  headers=JSON)).status_code == 200
        copied = await client.post(f"{P}/dom", json={"action": "copy", "text": "Owner started pottery"}, headers=JSON)
        assert copied.status_code == 200
        assert (await client.get(f"{P}/dom")).json()["reflections"] == []
    assert (app.home.root / "memory/INTERESTS.md").read_text() == "# Interests\n- Bouldering\n"
    fact = next(f for f in db.facts(app.store._conn, layers=db.LAYERS) if f["text"] == "Owner started pottery")
    assert fact["entity_kind"] == "owner" and db.audience(fact, str(OWNER)) == "owner_dm"
