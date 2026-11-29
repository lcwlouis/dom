"""v0.9.2 W7: the local pack. `memory/LOCAL.md` is read in every scope's prefix after HABITS.md, seeded once from the
shipped pack for `[world] country`, edited by the owner on the Memory page, and checked for private text on save."""

from importlib import resources

import pytest

from dom.home import LIMITS, LOCAL
from dom.packs import SEEDED_KEY, pack_text, seed_local_pack
from dom.prompt import prefix_blocks

from test_prompt import build, home  # noqa: F401  (the prompt tests' home fixture)
from test_web_api_memory_chats import JSON, version

SCOPES = (("owner_dm", 111), ("group", -1009), ("friend_dm", 222))


def put_local(home, text):
    (home.root / LOCAL).parent.mkdir(parents=True, exist_ok=True)
    (home.root / LOCAL).write_text(text)


@pytest.mark.parametrize(("scope", "chat_id"), SCOPES)
def test_the_pack_renders_in_every_scope_after_habits(home, scope, chat_id):
    put_local(home, "# Local\n- the pack text")
    prefix = build(home, scope=scope, chat_id=chat_id, participants=[chat_id])[0]["content"]
    habits, local = prefix.index('<file path="memory/HABITS.md">'), prefix.index('<file path="memory/LOCAL.md">')
    assert habits < local and "- the pack text" in prefix


def test_no_pack_means_no_block_and_no_change_to_the_prefix(home):
    before = build(home)[0]["content"]
    assert "LOCAL.md" not in before
    put_local(home, "  \n")
    assert build(home)[0]["content"] == before
    assert [name for name, _ in prefix_blocks(home)] == ["Frame", "SOUL.md", "MEMORY.md", "HABITS.md"]


def test_the_block_changes_only_when_the_file_does_and_is_the_same_for_every_chat(home):
    put_local(home, "one")
    a = build(home, scope="group", chat_id=-1009)[0]["content"]
    b = build(home, scope="group", chat_id=-1010, participants=[222])[0]["content"]
    assert a == b
    put_local(home, "two")
    assert build(home, scope="group", chat_id=-1009)[0]["content"] != a


def test_the_limit_is_8000_characters():
    assert LIMITS[LOCAL] == 8000
    assert len(pack_text("SG")) < LIMITS[LOCAL]


def test_the_shipped_sg_pack_keeps_its_rules_and_the_prompt_style():
    text = pack_text("sg")
    assert pack_text(" SG ") == text and pack_text("XX") is None and pack_text("") is None and pack_text("S") is None
    assert "## Rules for Dom" in text and "Don't imitate any one community's speech." in text
    assert "—" not in text and "–" not in text  # the prompt carries no em or en dash (W1, P1)
    assert "@" not in text  # the public scan reads it as a Telegram handle
    assert (resources.files("dom") / "packs" / "SG.md").is_file()


async def test_seeding_only_for_a_country_with_a_pack_and_only_once(make_app):
    app = make_app()
    assert await seed_local_pack(app.home, app.store, "") is False
    assert await seed_local_pack(app.home, app.store, "ID") is False
    assert not (app.home.root / LOCAL).exists() and await app.store.kv_get(SEEDED_KEY) is None
    assert await seed_local_pack(app.home, app.store, "sg") is True
    assert (app.home.root / LOCAL).read_text() == pack_text("SG") and await app.store.kv_get(SEEDED_KEY) == "SG"
    (app.home.root / LOCAL).unlink()  # the owner turned it off: it does not come back
    assert await seed_local_pack(app.home, app.store, "SG") is False
    assert not (app.home.root / LOCAL).exists()


async def test_seeding_never_overwrites_a_file_and_counts_it_as_seeded(make_app):
    app = make_app()
    put_local(app.home, "my own local notes")
    assert await seed_local_pack(app.home, app.store, "SG") is False
    assert (app.home.root / LOCAL).read_text() == "my own local notes"
    (app.home.root / LOCAL).unlink()
    assert await seed_local_pack(app.home, app.store, "SG") is False  # deleting it later is still the owner's choice


async def test_seeding_refuses_a_link(make_app, tmp_path):
    app = make_app()
    (app.home.root / "private").mkdir(exist_ok=True)
    (app.home.root / "private" / "USER.md").write_text("x")
    (app.home.root / "memory").mkdir(exist_ok=True)
    (app.home.root / LOCAL).symlink_to(app.home.root / "private" / "USER.md")
    assert await seed_local_pack(app.home, app.store, "SG") is False
    assert (app.home.root / "private" / "USER.md").read_text() == "x" and await app.store.kv_get(SEEDED_KEY) is None


async def test_the_memory_page_lists_the_file_and_saves_it_within_the_limit(make_app, browser):
    app = make_app()
    async with browser(app) as client:
        index = (await client.get("/api/memory")).json()
        shared = next(section for section in index["sections"] if section["heading"] == "Shared memory")
        assert (LOCAL, "LOCAL.md") in [(f["path"], f["label"]) for f in shared["files"]]
        opened = (await client.get("/api/memory/file", params={"file": LOCAL})).json()
        assert opened["limit"] == 8000 and opened["readonly"] is False and opened["content"] == ""
        save = lambda content, ver: client.post("/api/memory/save", headers=JSON, json={"file": LOCAL, "version": ver, "content": content})  # noqa: E731
        assert (await save("x" * 8001, opened["version"])).status_code == 422
        ok = await save("- lah is casual\r\n", opened["version"])
        assert ok.status_code == 200 and app.home.read(LOCAL) == "- lah is casual\n"  # no core pin: it is not a note file


async def test_saving_refuses_private_text_and_credentials(make_app, browser):
    app = make_app()
    app.home.scoped(allow_private=True)._write_regular("private/NOTES.md", "- Quietly saving for a surprise trip abroad\n")
    async with browser(app) as client:
        save = lambda content: client.post("/api/memory/save", headers=JSON, json={"file": LOCAL, "version": version(""), "content": content})  # noqa: E731
        refused = await save("Quietly saving for a surprise trip abroad, lah")
        assert refused.status_code == 422 and "private notes" in refused.json()["detail"] and not (app.home.root / LOCAL).exists()
        assert (await save("Fine, local text")).status_code == 200
