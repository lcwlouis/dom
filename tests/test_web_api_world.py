"""The World API: auth and same-origin on every route, the sheet and its last change, places and their photos."""

import base64
import io
import json

import pytest
from PIL import Image

from dom import world_change
from dom.home import WORLD, content_version
from test_traits import put
from test_web_auth import ORIGIN

JSON = {"Origin": ORIGIN, "Content-Type": "application/json"}


def image(color=(10, 120, 40)):
    out = io.BytesIO()
    Image.new("RGB", (64, 48), color).save(out, "PNG")
    return base64.b64encode(out.getvalue()).decode()


WRITES = [
    ("/api/world/place", {"name": "Gym", "note": "Climbing"}),
    ("/api/world/photo", {"slug": "gym", "data": ""}),
    ("/api/world/photo/remove", {"slug": "gym"}),
]


@pytest.mark.parametrize(("path", "body"), WRITES)
async def test_every_write_needs_auth_a_same_origin_json_request(make_app, browser, path, body):
    async with browser(make_app()) as client:
        assert (await client.post(path, json=body, headers={"Authorization": "", **JSON})).status_code == 403
        assert (await client.post(path, json=body)).status_code == 403  # no Origin
        assert (await client.post(path, json=body, headers={"Origin": "https://evil.example.org"})).status_code == 403
        assert (await client.post(path, content="{}", headers={"Origin": ORIGIN, "Content-Type": "text/plain"})).status_code == 403


async def test_reads_need_the_dashboard_auth_and_a_same_site_browser(make_app, browser):
    app = make_app()
    put(app.home, "memory/places/gym.md", "- Climbing {any}\n")
    await app.place_photos.save("gym", base64.b64decode(image()))
    async with browser(app) as client:
        for path in ("/api/world", "/api/world/places/gym/photo"):
            assert (await client.get(path, headers={"Authorization": ""})).status_code == 403
            assert (await client.get(path)).status_code == 200
        assert (await client.get("/api/world/places/gym/photo", headers={"Sec-Fetch-Site": "cross-site"})).status_code == 403


async def test_the_world_holds_the_sheet_the_last_change_and_every_place(make_app, browser):
    app = make_app()
    put(app.home, WORLD, "- Works from home\n")
    put(app.home, "memory/places/the-gym.md", "- Climbing gym with a blue door {chat -1001} {entities place:the-gym}\n- Open late {any}\n")
    put(app.home, "memory/projects/book.md", "- A book {any}\n")  # a project is not a place
    put(app.home, "private/USER.md", "Owner only")
    await world_change.apply(app, {"reason": "took up climbing", "ops": [{"op": "add", "text": "Climbs on Thursdays"}]}, app.dispatch.now().date())
    async with browser(app) as client:
        world = (await client.get("/api/world")).json()
    assert world["sheet"]["file"] == WORLD and "Climbs on Thursdays" in world["sheet"]["content"]
    assert world["sheet"]["version"] == content_version(world["sheet"]["content"]) and world["sheet"]["limit"] == 2400
    assert world["last_change"] == {"day": app.dispatch.now().date().isoformat(), "reason": "took up climbing"}
    assert world["interval_days"] == 7
    assert world["places"] == [{
        "slug": "the-gym", "name": "the gym", "note": "Climbing gym with a blue door Open late", "photo": False,
    }]
    assert "Owner only" not in json.dumps(world)


async def test_the_sheet_opens_and_saves_through_the_memory_api_with_the_owners_edit_pinned(make_app, browser):
    app = make_app()
    put(app.home, WORLD, "- Works from home\n")
    async with browser(app) as client:
        listed = (await client.get("/api/memory")).json()
        assert "memory/WORLD.md" in [f["path"] for s in listed["sections"] for f in s["files"]]
        opened = (await client.get("/api/memory/file", params={"file": WORLD})).json()
        assert opened["label"] == "WORLD.md" and not opened["readonly"]
        saved = await client.post("/api/memory/save", headers=JSON, json={
            "file": WORLD, "version": opened["version"], "content": opened["content"] + "- Lives by the sea\n",
        })
    assert saved.status_code == 200 and "- Lives by the sea {core owner" in saved.json()["content"]


async def test_the_owner_adds_a_place_and_its_line_is_pinned(make_app, browser):
    app = make_app()
    async with browser(app) as client:
        made = await client.post("/api/world/place", headers=JSON, json={"name": "The Blue-Door Gym!", "note": "Small {climbing} gym"})
        assert made.status_code == 200
        assert [p["slug"] for p in made.json()["places"]] == ["the-blue-door-gym"]
        assert (await client.post("/api/world/place", headers=JSON, json={"name": "the blue door gym", "note": "again"})).status_code == 409
        for bad in ({"name": "???", "note": "x"}, {"name": "x", "note": ""}, {"name": "x", "note": "y", "extra": 1}):
            assert (await client.post("/api/world/place", headers=JSON, json=bad)).status_code == 422
    text = app.home.read("memory/places/the-blue-door-gym.md")
    assert text.startswith("- Small (climbing) gym {any} {entities place:the-blue-door-gym} {core owner")


async def test_a_photo_is_added_served_replaced_and_removed(make_app, browser):
    app = make_app()
    put(app.home, "memory/places/gym.md", "- Climbing {any}\n")
    async with browser(app) as client:
        added = await client.post("/api/world/photo", headers=JSON, json={"slug": "gym", "data": image()})
        assert added.status_code == 200 and added.json()["places"][0]["photo"] is True
        served = await client.get("/api/world/places/gym/photo")
        assert served.headers["content-type"] == "image/jpeg" and served.content.startswith(b"\xff\xd8\xff")
        assert (await client.post("/api/world/photo", headers=JSON, json={"slug": "gym", "data": image((0, 0, 0))})).status_code == 200
        assert (await client.post("/api/world/photo/remove", headers=JSON, json={"slug": "gym"})).json()["places"][0]["photo"] is False
        assert (await client.get("/api/world/places/gym/photo")).status_code == 404
        assert (await client.post("/api/world/photo/remove", headers=JSON, json={"slug": "gym"})).status_code == 404


async def test_a_bad_photo_or_place_is_refused_with_a_sentence(make_app, browser):
    app = make_app()
    put(app.home, "memory/places/gym.md", "- Climbing {any}\n")
    async with browser(app) as client:
        post = lambda slug, data: client.post("/api/world/photo", headers=JSON, json={"slug": slug, "data": data})  # noqa: E731
        assert (await post("gym", base64.b64encode(b"not a picture").decode())).status_code == 422
        assert (await post("gym", "!!! not base64")).status_code == 422
        for slug in ("nowhere", "../../private/USER", "Gym", ""):
            assert (await post(slug, image())).status_code in (404, 422)
        assert (await client.get("/api/world/places/nowhere/photo")).status_code == 404
        assert (await client.get("/api/world/places/..%2Fx/photo")).status_code in (404, 422)
    assert not app.place_photos.has("gym")


async def layered(make_app):
    from dom.memory import service

    app = make_app()
    app.config = app.config.model_copy(update={"memory": app.config.memory.model_copy(update={"layered": True})})
    await service.start(app)
    return app


def homes(app):
    """Dom's place (his sheet names it), a place with his photo, and the owner's own home (neither)."""
    put(app.home, WORLD, "## Routine\n- Thursday evening: climbing {entities place:the-gym}\n")
    put(app.home, "memory/places/the-gym.md", "- Climbing gym with a blue door {any}\n")
    put(app.home, "memory/places/harbour.md", "- Quiet pier {any}\n")
    put(app.home, "memory/places/owners-home.md", "- 12 Example Street, flat 3\n")


async def test_with_layered_memory_his_life_page_lists_only_his_own_places(make_app, browser):
    app = make_app()
    homes(app)
    await app.place_photos.save("harbour", base64.b64decode(image()))
    app = await layered(lambda: app)
    async with browser(app) as client:
        world = (await client.get("/api/world")).json()
    assert [p["slug"] for p in world["places"]] == ["harbour", "the-gym"]
    assert "Example Street" not in json.dumps(world)


async def test_with_layered_memory_a_photo_cannot_make_the_owners_place_his(make_app, browser):
    """A photo is what makes a place Dom's (`migrate.dom_places`): on the owner's place it would move their page away."""
    app = make_app()
    homes(app)
    app = await layered(lambda: app)
    async with browser(app) as client:
        refused = await client.post("/api/world/photo", headers=JSON, json={"slug": "owners-home", "data": image()})
        assert refused.status_code == 404
        assert (await client.post("/api/world/photo", headers=JSON, json={"slug": "the-gym", "data": image()})).status_code == 200
    assert not app.place_photos.has("owners-home")


async def test_with_layered_memory_a_place_added_on_his_page_is_his_and_told_to_no_chat(make_app, browser):
    """Added on his life page, a place is his (`migrate.dom_places`), so no restart files it as the owner's page. It is
    recorded beside the sheet, not on it: no chat's world block is told it, on any turn."""
    from datetime import datetime, timezone

    from dom.memory.migrate import ADDED_PLACES, dom_places
    from dom.world import sheet_block
    from tghelpers import GROUP, OWNER

    app = await layered(make_app)
    put(app.home, WORLD, "## Routine\n- Monday morning: a run by the river\n- Tuesday evening: dinner at home\n")
    sheet = app.home.read(WORLD)
    async with browser(app) as client:
        made = await client.post("/api/world/place", headers=JSON, json={"name": "Blue Door Gym", "note": "Small gym"})
        assert made.status_code == 200 and [p["slug"] for p in made.json()["places"]] == ["blue-door-gym"]
        assert (await client.post("/api/world/place", headers=JSON, json={"name": "blue door gym", "note": "x"})).status_code == 409
    assert "blue-door-gym" in dom_places(app.home.root)
    assert json.loads((app.home.root / ADDED_PLACES).read_text()) == ["blue-door-gym"]  # once
    assert app.home.read(WORLD) == sheet  # the sheet every chat is told is unchanged
    for day in range(7):  # every part of every day: never in a world block, the owner's DM's or a group's
        for hour in (8, 12, 15, 19, 23):
            now = datetime(2026, 12, 7 + day, hour, tzinfo=timezone.utc)
            for scope, chat in (("owner_dm", OWNER), ("group", GROUP)):
                block = sheet_block(app.home, scope, chat, [], now, now)
                assert "Blue Door" not in block and "blue-door-gym" not in block and "Small gym" not in block
